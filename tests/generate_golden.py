"""Regenerate tests/fixtures/clauses.json from the local store.

Run only when the source has genuinely changed and the new text has been
reviewed -- the digest assertion exists to catch accidental drift:

    python tests/generate_golden.py
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from far_mcp.schema import connect

DB_PATH = Path(os.environ.get("FAR_MCP_DB", "data/far-mcp.db"))
OUT = Path(__file__).parent / "fixtures" / "clauses.json"

# Ten clauses: the six the spec names, plus four chosen to cover an RFO-reserved
# clause, a very short clause, a long one, and a DFARS provision.
CLAUSES = [
    ("FAR", "52.204-26"),
    ("FAR", "52.209-5"),
    ("FAR", "52.212-3"),
    ("FAR", "52.219-1"),
    ("DFARS", "252.204-7012"),
    ("DFARS", "252.204-7016"),
    ("FAR", "52.204-8"),
    ("FAR", "52.216-1"),
    ("FAR", "52.222-50"),
    ("DFARS", "252.204-7008"),
]

# Short, stable phrases near the start of each clause, chosen so a failure
# points at the right place instead of just "digest differs".
ANCHORS = {
    ("FAR", "52.204-26"): ["Covered Telecommunications", "4.2105(c)", "reasonable inquiry"],
    ("FAR", "52.209-5"): ["Certification Regarding Responsibility Matters", "debarred, suspended"],
    ("FAR", "52.212-3"): ["Offeror Representations and Certifications", "annual representations"],
    ("FAR", "52.219-1"): ["Small Business Program Representations"],
    ("DFARS", "252.204-7012"): ["Safeguarding Covered Defense Information", "204.7304(c)"],
    ("DFARS", "252.204-7016"): ["Contractor Verification of the Security of Controlled Unclassified"],
    ("FAR", "52.204-8"): ["Representations and Certifications"],
    ("FAR", "52.216-1"): ["Type of contract"],
    ("FAR", "52.222-50"): ["Combating Trafficking in Persons"],
    ("DFARS", "252.204-7008"): ["Compliance with Safeguarding Covered Defense Information Controls"],
}


def main() -> None:
    if not DB_PATH.exists():
        raise SystemExit(f"store not found at {DB_PATH}; run far-mcp-ingest first")

    conn = connect(str(DB_PATH))
    entries = []

    for regulation, clause_id in CLAUSES:
        row = conn.execute(
            """
            SELECT c.clause_date, c.type, c.prescribed_at, c.source_url,
                   v.text, v.effective_from
            FROM clause c
            JOIN version v ON v.regulation = c.regulation AND v.clause_id = c.id
            WHERE c.regulation = ? AND c.id = ?
              AND v.source = 'ecfr' AND v.effective_to IS NULL
            """,
            (regulation, clause_id),
        ).fetchone()
        if row is None:
            raise SystemExit(f"missing {regulation} {clause_id}; run ingest first")

        text = row["text"]
        anchors = [a for a in ANCHORS.get((regulation, clause_id), []) if a in text]
        entries.append(
            {
                "regulation": regulation,
                "id": clause_id,
                "clause_date": row["clause_date"],
                "type": row["type"],
                "prescribed_at": row["prescribed_at"],
                "effective_from": row["effective_from"],
                "source_url": row["source_url"],
                "text_length": len(text),
                "text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                "text_contains": anchors,
            }
        )

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(
        json.dumps({"generated_from": str(DB_PATH), "clauses": entries}, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"wrote {OUT} with {len(entries)} clauses")
    for e in entries:
        print(f"  {e['regulation']:5s} {e['id']:16s} {e['effective_from']}  len={e['text_length']}")


if __name__ == "__main__":
    main()
