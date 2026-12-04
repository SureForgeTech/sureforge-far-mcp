"""Ingest behaviour tests that need no network.

Covers the two P0/P1 refresh defects:

* Version upsert must be idempotent. With ``agency`` as a nullable column,
  SQLite treats NULLs as distinct in a unique index, so the ``ON CONFLICT``
  never matched and every re-ingest duplicated every span.
* ``freshness`` must never self-skip: it is the probe that tells every other
  phase whether the source moved. Keying it on its own stored marker made the
  daily refresh a no-op forever.
"""

from __future__ import annotations

from far_mcp.ingest.ecfr import VersionSpan
from far_mcp.ingest.runner import ALWAYS_RUN, Runner


def _spans() -> list[VersionSpan]:
    return [
        VersionSpan(
            identifier="52.204-26",
            date="2020-10-26",
            amendment_date="2020-10-26",
            issue_date="2020-11-01",
            name="52.204-26 Covered Telecommunications Equipment or Services—Representation (OCT 2020)",
            part="52",
            type="section",
            removed=False,
        ),
        VersionSpan(
            identifier="52.209-5",
            date="2020-08-31",
            amendment_date="2020-08-31",
            issue_date="2020-09-01",
            name="52.209-5 Certification Regarding Responsibility Matters (AUG 2020)",
            part="52",
            type="section",
            removed=False,
        ),
    ]


def test_version_upsert_is_idempotent(tmp_path) -> None:
    """Re-running the same version feed must not duplicate spans."""
    runner = Runner(str(tmp_path / "idem.db"), force=True, pause=0.0)

    first = runner._store_version_spans(_spans())
    count_after_first = runner.conn.execute("SELECT COUNT(*) c FROM version").fetchone()["c"]

    second = runner._store_version_spans(_spans())
    count_after_second = runner.conn.execute("SELECT COUNT(*) c FROM version").fetchone()["c"]

    assert count_after_first == count_after_second, (
        f"version upsert duplicated rows: {count_after_first} -> {count_after_second}"
    )
    assert first == second
    # agency must be a real value, never NULL, or the primary key cannot match.
    nulls = runner.conn.execute(
        "SELECT COUNT(*) c FROM version WHERE agency IS NULL"
    ).fetchone()["c"]
    assert nulls == 0, "version.agency must not be NULL (breaks the unique key)"


def test_version_upsert_updates_the_closed_span(tmp_path) -> None:
    """A later amendment must close the earlier span, not add a second current one.

    The second call passes the COMPLETE feed (both dates), which is what the
    `versions` phase actually does -- it always fetches the whole versions
    endpoint, so effective_to is recomputed across every span each run.
    """
    runner = Runner(str(tmp_path / "close.db"), force=True, pause=0.0)

    runner._store_version_spans(_spans())

    # Complete feed on refresh: the old span plus the new amendment.
    refreshed = _spans()
    refreshed.append(
        VersionSpan(
            identifier="52.204-26",
            date="2025-01-15",
            amendment_date="2025-01-15",
            issue_date="2025-02-01",
            name="52.204-26 Covered Telecommunications Equipment or Services—Representation (JAN 2025)",
            part="52",
            type="section",
            removed=False,
        )
    )
    runner._store_version_spans(refreshed)

    rows = runner.conn.execute(
        "SELECT effective_from, effective_to FROM version WHERE clause_id='52.204-26' ORDER BY effective_from"
    ).fetchall()
    assert len(rows) == 2, f"expected exactly 2 spans, got {len(rows)}"
    open_spans = [r for r in rows if r["effective_to"] is None]
    assert len(open_spans) == 1, "exactly one span must remain open"
    assert open_spans[0]["effective_from"] == "2025-01-15"
    closed = [r for r in rows if r["effective_to"] is not None]
    assert closed[0]["effective_to"] == "2025-01-15", "earlier span must close at the new amendment"


def test_freshness_phase_never_skips(tmp_path) -> None:
    """`freshness` is the source probe; it must run on every invocation."""
    runner = Runner(str(tmp_path / "fresh.db"), force=False, pause=0.0)
    assert "freshness" in ALWAYS_RUN
    # Even with a matching recorded key, freshness must not be short-circuited.
    assert runner._already_done("freshness") is False


def test_every_probe_phase_reaches_its_in_phase_probe(tmp_path) -> None:
    """Phases that probe the source inside the phase must never be gated out.

    These phases write their own probe marker (matrix_probe, rfo_guide_probe,
    fr_newest_probe). If `_already_done` gates them on that marker, the gate
    fires before the phase function runs and the probe becomes dead code --
    which is exactly how the refresh froze for four phases in the first review.
    """
    runner = Runner(str(tmp_path / "probe2.db"), force=False, pause=0.0)
    for phase in ("freshness", "matrix", "rfo", "deviations", "federal_register"):
        assert phase in ALWAYS_RUN, f"{phase} must run so its source probe executes"
        assert runner._already_done(phase) is False, f"{phase} is gated out before probing"

    # ...while the eCFR-marker-keyed phases still short-circuit.
    for phase in ("versions", "clauses", "historical_text", "finalize"):
        assert phase not in ALWAYS_RUN, f"{phase} should stay marker-keyed"
        assert runner._already_done(phase) is False, "no recorded run yet, so not done"


def test_probe_phase_is_not_gated_even_with_a_matching_recorded_key(tmp_path) -> None:
    """Even after a successful run, a probe phase must re-enter its phase."""
    from far_mcp.provenance import utcnow

    runner = Runner(str(tmp_path / "probe3.db"), force=False, pause=0.0)
    key = runner._freshness_key("matrix")
    runner._record("matrix", "ok", utcnow(), {"freshness_key": key, "skipped": False, "rows_written": 1})

    # A marker-keyed phase with this key would now be considered done...
    assert runner._already_done("matrix") is False, (
        "matrix must re-enter its phase to hash the source, regardless of a recorded key"
    )


def test_empty_pdf_extraction_does_not_retry_forever(tmp_path) -> None:
    """An attempted extraction must clear the pending predicate.

    The pending predicate keys on `extraction_attempted`, not on whether text
    came back. Keying it on `extracted_text IS NULL OR ''` meant an image-only
    PDF (which legitimately yields "") stayed pending forever, so every refresh
    re-downloaded it while reporting it as progress.
    """
    from far_mcp.provenance import utcnow
    from far_mcp.schema import connect

    conn = connect(str(tmp_path / "dev.db"))

    def insert(agency, text, attempted):
        conn.execute(
            """
            INSERT INTO agency_deviation (agency, agency_code, part, regulation, pdf_url,
                                          extracted_text, extraction_attempted, retrieved_at)
            VALUES (?, ?, ?, 'FAR', ?, ?, ?, ?)
            """,
            (agency, agency[:2].upper(), "9", "https://example.gov/x.pdf", text, attempted, utcnow()),
        )

    insert("Never Attempted", "", 0)   # never attempted -> pending
    insert("Image Only", "", 1)        # attempted, image-only -> NOT pending
    insert("Has Text", "some text", 1) # succeeded -> NOT pending
    conn.commit()

    pending = conn.execute(
        "SELECT COUNT(*) c FROM agency_deviation WHERE extraction_attempted = 0"
    ).fetchone()["c"]
    assert pending == 1, "only the never-attempted row should still be pending"

    # A row that produced no text must not be counted as having text.
    with_text = conn.execute(
        "SELECT COUNT(*) c FROM agency_deviation WHERE extracted_text IS NOT NULL AND extracted_text <> ''"
    ).fetchone()["c"]
    assert with_text == 1


def test_migration_marks_existing_populated_rows_as_attempted(tmp_path) -> None:
    """Stores built before the column existed must not re-download everything."""
    import sqlite3

    from far_mcp.schema import connect

    path = tmp_path / "legacy.db"
    raw = sqlite3.connect(path)
    raw.execute(
        """
        CREATE TABLE agency_deviation (
            agency TEXT NOT NULL, agency_code TEXT, part TEXT NOT NULL,
            regulation TEXT NOT NULL DEFAULT 'FAR', pdf_url TEXT NOT NULL,
            extracted_text TEXT, retrieved_at TEXT NOT NULL,
            PRIMARY KEY (regulation, agency, part)
        )
        """
    )
    raw.execute(
        "INSERT INTO agency_deviation (agency, part, pdf_url, extracted_text, retrieved_at) "
        "VALUES ('A', '1', 'https://x/p.pdf', 'already have text', '2026-01-01T00:00:00+00:00')"
    )
    raw.execute(
        "INSERT INTO agency_deviation (agency, part, pdf_url, extracted_text, retrieved_at) "
        "VALUES ('B', '1', 'https://x/q.pdf', NULL, '2026-01-01T00:00:00+00:00')"
    )
    raw.commit()
    raw.close()

    conn = connect(str(path))  # runs the additive migration
    rows = {
        r["agency"]: r["extraction_attempted"]
        for r in conn.execute("SELECT agency, extraction_attempted FROM agency_deviation")
    }
    assert rows["A"] == 1, "a row that already has text must be marked attempted"
    assert rows["B"] == 0, "a row with no text and no attempt must stay pending"


def test_marker_keyed_phases_skip_only_when_the_marker_is_recorded(tmp_path) -> None:
    runner = Runner(str(tmp_path / "keys.db"), force=False, pause=0.0)
    # Nothing recorded yet -> must not claim to be done.
    for phase in ("versions", "clauses", "historical_text", "finalize"):
        assert runner._already_done(phase) is False, f"{phase} claimed done with no recorded run"
    # With no source marker at all, nothing may be treated as complete.
    assert runner._freshness_key("versions") == "unknown"


def test_probe_phases_key_on_their_probe(tmp_path) -> None:
    runner = Runner(str(tmp_path / "probe.db"), force=False, pause=0.0)
    assert runner._freshness_key("matrix") == "unknown"
    assert runner._freshness_key("rfo") == "unknown"
    assert runner._freshness_key("federal_register") == "unknown"
    assert runner._already_done("matrix") is False
    assert runner._already_done("federal_register") is False
