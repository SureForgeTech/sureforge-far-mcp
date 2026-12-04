"""Deviation PDF extraction: bounded retries, honest shapes, URL changes.

Round-5 review found that a transient "200 but not a PDF" response marked the
row ``extraction_attempted = 1`` on its FIRST failure. Because the pending
predicate keys on that flag and ``--force`` does not bypass it, the row was
silently and irrecoverably abandoned -- no in-product recovery existed.
"""

from __future__ import annotations

import pytest

from far_mcp.http import FetchError
from far_mcp.ingest.deviations import NonPdfPayload, extract_pdf_text
from far_mcp.ingest.runner import MAX_EXTRACTION_ATTEMPTS, Runner
from far_mcp.provenance import utcnow


def _runner(tmp_path) -> Runner:
    return Runner(str(tmp_path / "dev.db"), force=False, pause=0.0)


def _insert_pending(runner: Runner, agency: str = "Example Agency", url: str = "https://x/p.pdf") -> dict:
    runner.conn.execute(
        """
        INSERT INTO agency_deviation (agency, agency_code, part, regulation, pdf_url,
                                      extracted_text, extraction_attempted, extraction_attempts,
                                      retrieved_at)
        VALUES (?, ?, '9', 'FAR', ?, NULL, 0, 0, ?)
        """,
        (agency, "EX", url, utcnow()),
    )
    runner.conn.commit()
    return {"regulation": "FAR", "agency": agency, "part": "9", "pdf_url": url}


def _state(runner: Runner, agency: str = "Example Agency") -> tuple[int, int]:
    row = runner.conn.execute(
        "SELECT extraction_attempted AS a, extraction_attempts AS n "
        "FROM agency_deviation WHERE regulation='FAR' AND agency = ?",
        (agency,),
    ).fetchone()
    return row["a"], row["n"]


# ----------------------------------------------------------------------
# Bounded transient retries
# ----------------------------------------------------------------------
def test_first_transient_failure_does_not_abandon_the_row(tmp_path) -> None:
    runner = _runner(tmp_path)
    row = _insert_pending(runner)

    runner._record_transient_failure(row)
    attempted, attempts = _state(runner)
    assert attempted == 0, "a single transient failure must not permanently abandon the row"
    assert attempts == 1


def test_transient_failures_are_bounded(tmp_path) -> None:
    runner = _runner(tmp_path)
    row = _insert_pending(runner)

    for i in range(1, MAX_EXTRACTION_ATTEMPTS):
        runner._record_transient_failure(row)
        attempted, attempts = _state(runner)
        assert attempts == i
        assert attempted == 0, f"must stay pending before the limit (attempt {i})"

    runner._record_transient_failure(row)
    attempted, attempts = _state(runner)
    assert attempts == MAX_EXTRACTION_ATTEMPTS
    assert attempted == 1, "at the limit the row must stop retrying"


def test_dead_link_is_abandoned_immediately(tmp_path) -> None:
    """A 4xx that will not heal may be marked at once (unlike a 429)."""
    runner = _runner(tmp_path)
    row = _insert_pending(runner)
    runner._mark_attempted(row)
    attempted, attempts = _state(runner)
    assert attempted == 1
    assert attempts == 0


def test_pending_predicate_uses_the_attempt_flag(tmp_path) -> None:
    runner = _runner(tmp_path)
    _insert_pending(runner, agency="Still Pending")
    _insert_pending(runner, agency="Given Up", url="https://x/q.pdf")
    runner.conn.execute(
        "UPDATE agency_deviation SET extraction_attempted = 1 WHERE agency = 'Given Up'"
    )
    runner.conn.commit()

    pending = runner.conn.execute(
        "SELECT agency FROM agency_deviation WHERE extraction_attempted = 0"
    ).fetchall()
    assert [r["agency"] for r in pending] == ["Still Pending"]


# ----------------------------------------------------------------------
# Non-PDF payloads are transient, real PDFs still parse
# ----------------------------------------------------------------------
def test_non_pdf_body_raises_non_pdf_payload() -> None:
    with pytest.raises(NonPdfPayload):
        extract_pdf_text(b"<!DOCTYPE html><html>maintenance</html>")


def test_empty_body_raises_non_pdf_payload() -> None:
    with pytest.raises(NonPdfPayload):
        extract_pdf_text(b"")


def test_real_pdf_is_recognised_by_magic_bytes() -> None:
    """The magic is scanned within the first 1024 bytes, not just byte 0."""
    payload = b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\ntrailer\n%%EOF"
    with pytest.raises(Exception) as exc:  # real parse error, but NOT NonPdfPayload
        extract_pdf_text(payload)
    assert not isinstance(exc.value, NonPdfPayload)


# ----------------------------------------------------------------------
# Result shape parity (round-4 P2: skipped omitted keys -> KeyError)
# ----------------------------------------------------------------------
def test_skipped_deviation_result_matches_completed_shape(tmp_path) -> None:
    """Both paths must emit the same counters.

    A counter added to only one path makes ``ingest_run.detail`` a KeyError
    waiting to happen for anything reading it -- the defect class an earlier
    round fixed, so it is pinned on BOTH paths here.
    """
    runner = _runner(tmp_path)  # empty store -> nothing pending
    skipped = runner.phase_deviations(client=None)
    assert skipped["skipped"] is True

    counters = {
        "attempted",
        "extracted",
        "no_text",
        "failed",
        "failed_permanent_4xx",
        "failed_transient",
        "failed_unparseable",
        "recovered_by_force",
    }
    assert counters <= set(skipped), f"skipped path missing {counters - set(skipped)}"

    # Now drive a COMPLETED run: one pending row that fails transiently.
    _pending_row(runner, agency="Shape Check")
    client = _StubClient(FetchError("... -> HTTP 503", status_code=503))
    completed = runner.phase_deviations(client=client)
    assert completed.get("skipped") is not True, "expected the completed path"

    assert set(completed) == counters, (
        "completed path counters drifted: "
        f"missing={counters - set(completed)} extra={set(completed) - counters}"
    )
    assert set(skipped) - {"skipped", "reason"} == set(completed), (
        "skipped and completed paths disagree: "
        f"only-skipped={set(skipped) - {'skipped', 'reason'} - set(completed)} "
        f"only-completed={set(completed) - set(skipped)}"
    )


# ----------------------------------------------------------------------
# A changed pdf_url must be re-fetched
# ----------------------------------------------------------------------
def test_changed_pdf_url_resets_attempt_bookkeeping(tmp_path) -> None:
    runner = _runner(tmp_path)
    _insert_pending(runner, url="https://x/old.pdf")
    runner.conn.execute(
        "UPDATE agency_deviation SET extraction_attempted = 1, extraction_attempts = 3 "
        "WHERE regulation='FAR' AND agency='Example Agency'"
    )
    runner.conn.commit()

    runner._record_agency_deviation(
        agency="Example Agency",
        agency_code="EX",
        part="9",
        pdf_url="https://x/new.pdf",
    )
    runner.conn.commit()

    row = runner.conn.execute(
        "SELECT pdf_url, extraction_attempted, extraction_attempts FROM agency_deviation "
        "WHERE regulation='FAR' AND agency='Example Agency'"
    ).fetchone()
    assert row["pdf_url"] == "https://x/new.pdf"
    assert row["extraction_attempted"] == 0, "a new URL must be fetched"
    assert row["extraction_attempts"] == 0


def test_unchanged_pdf_url_keeps_attempt_bookkeeping(tmp_path) -> None:
    runner = _runner(tmp_path)
    _insert_pending(runner, url="https://x/same.pdf")
    runner.conn.execute(
        "UPDATE agency_deviation SET extraction_attempted = 1, extraction_attempts = 2 "
        "WHERE regulation='FAR' AND agency='Example Agency'"
    )
    runner.conn.commit()

    runner._record_agency_deviation(
        agency="Example Agency", agency_code="EX", part="9", pdf_url="https://x/same.pdf"
    )
    runner.conn.commit()

    attempted, attempts = _state(runner)
    assert (attempted, attempts) == (1, 2), "an unchanged URL must not be re-fetched"


def test_changed_pdf_url_clears_stale_extracted_text(tmp_path) -> None:
    """A new URL is a NEW document: the old text must not survive under it.

    Otherwise the store serves the previous document's text with
    ``source.url`` pointing at the new PDF -- a permanent misattribution that
    survives even if the new URL then 404s.
    """
    runner = _runner(tmp_path)
    _insert_pending(runner, url="https://x/old.pdf")
    runner.conn.execute(
        "UPDATE agency_deviation SET extracted_text = 'OLD DOC TEXT', extraction_attempted = 1 "
        "WHERE regulation='FAR' AND agency='Example Agency'"
    )
    runner.conn.commit()

    runner._record_agency_deviation(
        agency="Example Agency", agency_code="EX", part="9", pdf_url="https://x/new.pdf"
    )
    runner.conn.commit()

    row = runner.conn.execute(
        "SELECT pdf_url, extracted_text, extraction_attempted FROM agency_deviation "
        "WHERE regulation='FAR' AND agency='Example Agency'"
    ).fetchone()
    assert row["pdf_url"] == "https://x/new.pdf"
    assert row["extracted_text"] is None, "stale text must not be cited under the new URL"
    assert row["extraction_attempted"] == 0


def test_force_leaves_image_only_successes_alone(tmp_path) -> None:
    """A completed image-only extraction must NOT be re-downloaded by --force.

    This is the regression lock for the force predicate: the two states look
    alike only if you conflate "" with NULL. A successful image-only
    extraction writes the empty STRING; a failure leaves NULL. Restoring
    `OR extracted_text = ''` would silently re-download all 13 image-only PDFs
    on every --force run, undoing the earlier "stop retrying PDFs that yield no
    text" fix.
    """
    runner = _runner(tmp_path)
    _insert_pending(runner, agency="Image Only", url="https://x/img.pdf")
    _insert_pending(runner, agency="Dead Link", url="https://x/dead.pdf")
    runner.conn.execute(
        "UPDATE agency_deviation SET extracted_text = '', extraction_attempted = 1, "
        "extraction_attempts = 0 WHERE agency = 'Image Only'"
    )
    runner.conn.execute(
        "UPDATE agency_deviation SET extracted_text = NULL, extraction_attempted = 1, "
        "extraction_attempts = 3 WHERE agency = 'Dead Link'"
    )
    runner.conn.commit()

    runner.force = True
    result = runner.phase_deviations(client=None)
    runner.force = False

    assert result["recovered_by_force"] == 1, "only the NULL-text failure may be re-opened"
    rows = {
        r["agency"]: (r["extraction_attempted"], r["extracted_text"])
        for r in runner.conn.execute(
            "SELECT agency, extraction_attempted, extracted_text FROM agency_deviation"
        )
    }
    assert rows["Image Only"][0] == 1, "an image-only success must stay put"
    assert rows["Dead Link"][0] == 0, "a failure must be re-opened for --force"


def test_force_recovers_rows_that_exhausted_their_retries(tmp_path) -> None:
    """--force must be a real recovery lever, not a no-op.

    Rows at the attempt limit are excluded by the pending predicate, so without
    this an operator had no in-product way back after a rate-limit storm healed.
    """
    from far_mcp.http import FetchError

    runner = _runner(tmp_path)
    _insert_pending(runner, agency="Gave Up With No Text")
    _insert_pending(runner, agency="Gave Up But Has Text", url="https://x/q.pdf")
    runner.conn.execute(
        "UPDATE agency_deviation SET extraction_attempted = 1, extraction_attempts = 3 "
        "WHERE agency = 'Gave Up With No Text'"
    )
    runner.conn.execute(
        "UPDATE agency_deviation SET extraction_attempted = 1, extraction_attempts = 3, "
        "extracted_text = 'real text' WHERE agency = 'Gave Up But Has Text'"
    )
    runner.conn.commit()

    # Recovery re-opens the row, so the phase immediately retries it. A
    # transient failure here proves the counter was reset: 3 -> 0 -> 1, not 4.
    client = _StubClient(FetchError("... -> HTTP 503", status_code=503))
    runner.force = True
    result = runner.phase_deviations(client=client)
    runner.force = False

    assert result["recovered_by_force"] == 1, "only the textless row should be re-opened"
    rows = {
        r["agency"]: (r["extraction_attempted"], r["extraction_attempts"])
        for r in runner.conn.execute(
            "SELECT agency, extraction_attempted, extraction_attempts FROM agency_deviation"
        )
    }
    assert rows["Gave Up With No Text"] == (0, 1), (
        "counter must have been reset by --force (3 -> 0) and then incremented once"
    )
    assert rows["Gave Up But Has Text"] == (1, 3), "a row holding text must stay put"


# ----------------------------------------------------------------------
# Exception ROUTING through phase_deviations -- locks the round-5 P1 fix.
# Exercising _record_transient_failure directly would stay green even if a
# refactor swapped it back for _mark_attempted at the call site.
# ----------------------------------------------------------------------
class _StubClient:
    """Stands in for SourceClient; only get_bytes is used."""

    def __init__(self, outcome) -> None:
        self._outcome = outcome
        self.calls = 0

    def get_bytes(self, url: str) -> bytes:
        self.calls += 1
        if isinstance(self._outcome, Exception):
            raise self._outcome
        return self._outcome


def _pending_row(runner: Runner, agency: str = "Routed") -> None:
    runner.conn.execute(
        """
        INSERT INTO agency_deviation (agency, agency_code, part, regulation, pdf_url,
                                      extracted_text, extraction_attempted, extraction_attempts,
                                      retrieved_at)
        VALUES (?, ?, '9', 'FAR', 'https://x/r.pdf', NULL, 0, 0, ?)
        """,
        (agency, "RO", utcnow()),
    )
    runner.conn.commit()


def test_html_200_routes_to_transient_and_stays_pending(tmp_path) -> None:
    """The P1 regression lock: an HTML interstitial must NOT mark the row."""
    runner = _runner(tmp_path)
    _pending_row(runner)
    client = _StubClient(b"<html>under maintenance</html>")

    result = runner.phase_deviations(client=client)

    assert result["failed_transient"] == 1
    assert result["failed_unparseable"] == 0, "NonPdfPayload must not land in the parse bucket"
    attempted, attempts = _state(runner, agency="Routed")
    assert attempted == 0, "a transient soft-200 must not abandon the row"
    assert attempts == 1


def test_dead_link_routes_to_permanent(tmp_path) -> None:
    from far_mcp.http import FetchError

    runner = _runner(tmp_path)
    _pending_row(runner, agency="Dead Link")
    client = _StubClient(FetchError("https://x/r.pdf -> HTTP 404", status_code=404))

    result = runner.phase_deviations(client=client)

    assert result["failed_permanent_4xx"] == 1
    attempted, _ = _state(runner, agency="Dead Link")
    assert attempted == 1, "a dead link may be abandoned immediately"


def test_rate_limit_routes_to_transient(tmp_path) -> None:
    from far_mcp.http import FetchError

    runner = _runner(tmp_path)
    _pending_row(runner, agency="Rate Limited")
    client = _StubClient(FetchError("... -> HTTP 429", status_code=429))

    result = runner.phase_deviations(client=client)

    assert result["failed_transient"] == 1, "429 must never be treated as a dead link"
    attempted, _ = _state(runner, agency="Rate Limited")
    assert attempted == 0


def test_valid_pdf_routes_to_extracted(tmp_path) -> None:
    import io

    from pypdf import PdfWriter

    buf = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.write(buf)

    runner = _runner(tmp_path)
    _pending_row(runner, agency="Good Pdf")
    client = _StubClient(buf.getvalue())

    result = runner.phase_deviations(client=client)

    assert result["extracted"] + result["no_text"] == 1
    attempted, _ = _state(runner, agency="Good Pdf")
    assert attempted == 1, "a completed extraction must not be retried"
    assert result["failed"] == 0
