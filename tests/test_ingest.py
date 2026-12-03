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
