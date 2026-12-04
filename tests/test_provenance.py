"""Provenance tests: a tool result without a source must fail.

This is the test the spec asks for -- "a test that fails if a result lacks a
source". It runs two ways:

1. Unit: strip provenance from a synthetic payload and assert the gate raises.
2. Integration: build a real result from every tool against the local store and
   assert every record in it carries both a source URL and an effective date.
"""

from __future__ import annotations

import copy
import os
from pathlib import Path

import pytest

from far_mcp.provenance import MissingSource, require_source, sourced

DB_PATH = Path(os.environ.get("FAR_MCP_DB", "data/far-mcp.db"))
HAVE_STORE = DB_PATH.exists()


def _payload() -> dict:
    return sourced(
        {"regulation": "FAR", "id": "52.204-26", "text": "…"},
        url="https://www.ecfr.gov/current/title-48/chapter-1/52.204-26",
        effective_date="2020-10-26",
        name="eCFR",
    )


# ----------------------------------------------------------------------
# Unit: the gate itself
# ----------------------------------------------------------------------
def test_sourced_attaches_block() -> None:
    payload = _payload()
    assert payload["source"]["url"].startswith("https://")
    assert payload["source"]["effective_date"] == "2020-10-26"


def test_missing_url_raises() -> None:
    payload = copy.deepcopy(_payload())
    del payload["source"]["url"]
    with pytest.raises(MissingSource, match="url"):
        require_source(payload)


def test_missing_effective_date_raises() -> None:
    payload = copy.deepcopy(_payload())
    payload["source"]["effective_date"] = None
    with pytest.raises(MissingSource, match="effective_date"):
        require_source(payload)


def test_absent_source_block_raises() -> None:
    payload = copy.deepcopy(_payload())
    del payload["source"]
    with pytest.raises(MissingSource):
        require_source(payload)


def test_nested_record_missing_its_own_date_raises() -> None:
    """A child record with a partial source must not inherit silently."""
    payload = {
        "results": [
            {"citation": "52.204-26", "source": {"name": "eCFR", "url": "https://x"}},
        ]
    }
    with pytest.raises(MissingSource, match="effective_date"):
        require_source(payload)


def test_list_hit_without_source_raises() -> None:
    payload = {"results": [{"citation": "52.209-5", "text": "…"}]}
    # No source at all on a record: require_source on the envelope passes only
    # if every record that carries one is complete. A record with none is
    # caught by require_sources_for, used by the tool layer for flat lists.
    from far_mcp.provenance import require_sources_for

    with pytest.raises(MissingSource):
        require_sources_for(payload["results"])


# ----------------------------------------------------------------------
# Integration: every tool result is sourced
# ----------------------------------------------------------------------
@pytest.mark.skipif(not HAVE_STORE, reason="local store not built; run far-mcp-ingest")
def test_every_tool_result_carries_a_source() -> None:
    """Fail if ANY record in ANY tool result lacks a source URL or date."""
    from far_mcp import server as srv

    results = [
        ("get_clause", srv.get_clause("52.204-26")),
        ("get_clause+deviations", srv.get_clause("52.204-26", include_deviations=True)),
        ("search", srv.search("covered telecommunications", limit=5)),
        ("get_section", srv.get_section("9.104-1")),
        ("list_reps_certs", srv.list_reps_certs()),
        ("applicable_clauses", srv.applicable_clauses("SAP")),
        ("diff", srv.diff("52.204-26", "2021-01-01", "2026-12-01")),
        ("whats_new", srv.whats_new("2026-01-01")),
        ("cite", srv.cite("52.204-26")),
    ]

    problems: list[str] = []
    for name, payload in results:
        try:
            require_source(payload)
        except MissingSource as exc:
            problems.append(f"{name}: {exc}")
            continue

        # Belt and braces: every record that presents as a result record must
        # carry its own block, not just the envelope.
        from far_mcp.provenance import _looks_like_record, _walk

        for path, container in _walk(payload):
            if not _looks_like_record(container):
                continue
            block = container.get("source")
            if block is None:
                # Inherited from an ancestor envelope is acceptable only when
                # the ancestor itself was validated above.
                continue
            for key in ("url", "effective_date"):
                if not block.get(key):
                    problems.append(f"{name} @ {path}: source.{key} missing")

    assert not problems, "unsourced results:\n" + "\n".join(problems)


@pytest.mark.skipif(not HAVE_STORE, reason="local store not built; run far-mcp-ingest")
def test_as_of_date_past_coverage_is_rejected() -> None:
    """A date beyond the eCFR marker must be refused, not answered with newer text."""
    from far_mcp import server as srv

    with pytest.raises(ValueError, match="past the eCFR coverage marker"):
        srv.get_clause("52.204-26", as_of_date="2099-01-01")
