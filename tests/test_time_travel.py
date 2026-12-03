"""Date-correctness tests: the three P0s from review, guarded by regression tests.

1. ``as_of_date`` must return the text actually in force then -- not "".
2. ``search(as_of_date=...)`` must stamp the span's own date, never the
   caller's requested date (stamping requested-date onto current text
   attributes wording to a date it never had) and must not return clauses that
   did not yet exist.
3. ``diff`` must not fabricate changes by diffing two empty strings.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

DB_PATH = Path(os.environ.get("FAR_MCP_DB", "data/far-mcp.db"))
HAVE_STORE = DB_PATH.exists()

pytestmark = pytest.mark.skipif(not HAVE_STORE, reason="local store not built; run far-mcp-ingest")


def test_as_of_returns_non_empty_text() -> None:
    from far_mcp import server as srv

    result = srv.get_clause("52.204-26", as_of_date="2021-06-01")
    assert result["text"], "as_of query returned empty text -- historical spans were not backfilled"
    assert result["effective_from"] <= "2021-06-01"
    assert result["effective_to"] is None or result["effective_to"] > "2021-06-01"


def test_as_of_matches_the_span_in_force() -> None:
    from far_mcp import server as srv

    a = srv.get_clause("52.204-26", as_of_date="2021-06-01")
    b = srv.get_clause("52.204-26", as_of_date="2024-06-01")
    # Different dates may legitimately yield the same span, but each must be a
    # real, non-empty span with its own provenance.
    for r in (a, b):
        assert r["text"]
        assert r["source"]["effective_date"]
        assert r["source"]["url"]


def test_diff_does_not_fabricate_from_empty_sides() -> None:
    from far_mcp import server as srv

    result = srv.diff("52.204-26", "2019-12-20", "2021-01-01")
    # A change claim requires both sides to have text. Diffing "" against text
    # would report fabricated line changes; diffing "" against "" would assert
    # "no change" across a real amendment.
    if result["from"]["text"] or result["to"]["text"]:
        assert result["from"]["text"], "from-side empty while claiming a diff"
        assert result["to"]["text"], "to-side empty while claiming a diff"


def test_diff_refuses_a_date_before_the_clauses_first_span() -> None:
    """Diffing a date the clause was not in force must raise, not fabricate.

    `diff` calls get_clause with include_deviations=True, which tolerates a
    missing span so deviations can still be returned. That returns text=None,
    and coercing None to "" and diffing it produces fabricated line changes
    while stamping the from-block with a date the clause was not in force.
    """
    from far_mcp import server as srv

    with pytest.raises(ValueError, match="was not in force"):
        srv.diff("52.204-26", "2010-01-01", "2021-06-01")


def test_diff_reports_the_earliest_recorded_version_when_refusing() -> None:
    from far_mcp import server as srv

    with pytest.raises(ValueError, match="earliest recorded version"):
        srv.diff("52.204-26", "2010-01-01", "2021-06-01")


def test_search_as_of_stamps_the_span_date_not_the_requested_date() -> None:
    from far_mcp import server as srv

    requested = "2021-06-01"
    result = srv.search("covered telecommunications", as_of_date=requested, limit=5)
    assert result["count"] > 0, "expected historical hits"
    for hit in result["results"]:
        effective = hit["source"]["effective_date"]
        # The stamp must be the span's own date, and it must pre-date the
        # requested moment (the span was in force then).
        assert effective != requested or hit["kind"] == "section", (
            f"hit {hit['citation']} stamped with the requested date {requested}"
        )
        assert effective <= requested, (
            f"hit {hit['citation']} stamped {effective}, which is after the requested {requested}"
        )


def test_search_excludes_clauses_not_yet_in_force() -> None:
    from far_mcp import server as srv

    early = srv.search("covered telecommunications", as_of_date="2015-01-01", limit=10)
    # 52.204-26 first became effective 2020-10-26, so it must not appear for 2015.
    citations = {h["citation"] for h in early["results"]}
    assert "52.204-26" not in citations, "returned a clause that did not exist on the requested date"


def test_search_without_as_of_returns_current_spans() -> None:
    from far_mcp import server as srv

    result = srv.search("covered telecommunications", limit=5)
    for hit in result["results"]:
        assert hit["source"]["effective_date"], "hit missing an effective date"
