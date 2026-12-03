"""Golden fixtures: ten clauses asserted on text, date and URL.

The fixture records, per clause, the expected clause date, the effective date
of the in-force span, the canonical source URL, and a SHA-256 of the exact text
plus a few readable anchor phrases. Asserting the digest means any drift in the
stored text fails the test; asserting the anchors means a failure is diagnosable
without diffing 46 KB of prose.

Regenerate deliberately (only when the source genuinely changed) with:

    python tests/generate_golden.py
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from far_mcp.schema import connect
from far_mcp.store import Store

FIXTURE = Path(__file__).parent / "fixtures" / "clauses.json"
DB_PATH = Path(os.environ.get("FAR_MCP_DB", "data/far-mcp.db"))
HAVE_STORE = DB_PATH.exists()

if not FIXTURE.exists():
    pytest.skip("golden fixture not generated", allow_module_level=True)


def _load() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@pytest.mark.skipif(not HAVE_STORE, reason="local store not built; run far-mcp-ingest")
def test_fixture_covers_ten_clauses() -> None:
    data = _load()
    assert len(data["clauses"]) == 10, "golden fixture must cover exactly ten clauses"
    required = {
        ("FAR", "52.204-26"),
        ("FAR", "52.209-5"),
        ("FAR", "52.212-3"),
        ("FAR", "52.219-1"),
        ("DFARS", "252.204-7012"),
        ("DFARS", "252.204-7016"),
    }
    present = {(c["regulation"], c["id"]) for c in data["clauses"]}
    missing = required - present
    assert not missing, f"fixture is missing required clauses: {sorted(missing)}"


@pytest.mark.skipif(not HAVE_STORE, reason="local store not built; run far-mcp-ingest")
@pytest.mark.parametrize(
    "regulation,clause_id",
    [
        (c["regulation"], c["id"]) for c in _load()["clauses"]
    ],
)
def test_golden_clause(regulation: str, clause_id: str) -> None:
    expected = next(
        c for c in _load()["clauses"] if c["regulation"] == regulation and c["id"] == clause_id
    )
    store = Store(connect(str(DB_PATH)))
    conn = store.conn

    row = conn.execute(
        """
        SELECT c.clause_date, c.type, c.prescribed_at, c.source_url,
               v.text, v.effective_from, v.effective_to
        FROM clause c
        JOIN version v ON v.regulation = c.regulation AND v.clause_id = c.id
        WHERE c.regulation = ? AND c.id = ?
          AND v.source = 'ecfr' AND v.effective_to IS NULL
        """,
        (regulation, clause_id),
    ).fetchone()
    assert row is not None, f"{regulation} {clause_id} missing from the store"

    # --- date ---
    assert row["effective_from"] == expected["effective_from"], (
        f"{clause_id}: effective_from drifted"
    )
    if expected["clause_date"] is not None:
        assert row["clause_date"] == expected["clause_date"], (
            f"{clause_id}: clause_date drifted"
        )

    # --- URL ---
    assert row["source_url"] == expected["source_url"], f"{clause_id}: source_url drifted"
    assert row["source_url"].startswith("https://"), f"{clause_id}: source_url not https"
    assert expected["source_url"] in row["source_url"] or row["source_url"] in expected["source_url"]

    # --- text ---
    text = row["text"]
    assert text, f"{clause_id}: empty text"
    assert len(text) == expected["text_length"], f"{clause_id}: text length drifted"
    assert _digest(text) == expected["text_sha256"], (
        f"{clause_id}: text digest drifted -- the stored regulation text changed"
    )
    for fragment in expected["text_contains"]:
        assert fragment.lower() in text.lower(), (
            f"{clause_id}: expected {fragment!r} in text"
        )


@pytest.mark.skipif(not HAVE_STORE, reason="local store not built; run far-mcp-ingest")
def test_every_golden_clause_is_sourced_through_the_tool() -> None:
    """The golden set must also satisfy the tool-level provenance gate."""
    from far_mcp import server as srv
    from far_mcp.provenance import require_source

    for entry in _load()["clauses"]:
        result = srv.get_clause(entry["id"], regulation=entry["regulation"])
        require_source(result)
        assert result["source"]["url"] == entry["source_url"]
        assert result["source"]["effective_date"] == entry["effective_from"]
