"""Deviation PDF extraction: bounded retries, honest shapes, URL changes.

Round-5 review found that a transient "200 but not a PDF" response marked the
row ``extraction_attempted = 1`` on its FIRST failure. Because the pending
predicate keys on that flag and ``--force`` does not bypass it, the row was
silently and irrecoverably abandoned -- no in-product recovery existed.
"""

from __future__ import annotations

import pytest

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
    runner = _runner(tmp_path)  # empty store -> nothing pending
    skipped = runner.phase_deviations(client=None)

    assert skipped["skipped"] is True
    expected = {
        "attempted",
        "extracted",
        "no_text",
        "failed",
        "failed_permanent_4xx",
        "failed_transient",
        "failed_unparseable",
    }
    assert expected <= set(skipped), f"skipped shape missing {expected - set(skipped)}"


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
