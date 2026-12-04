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

# Short, stable phrases drawn from the clause BODY. Anchors must appear in the
# stored `text`, which starts at the "As prescribed in ..." line: the clause
# title lives in eCFR's <HD1> and is stored separately as `title`, so title
# strings are deliberately not used as anchors here. Each anchor is chosen so a
# failure points at the right place instead of just "digest differs".
ANCHORS = {
    ("FAR", "52.204-26"): ["4.2105(c)", "reasonable inquiry", "system for award management"],
    ("FAR", "52.209-5"): ["9.104-7(a)", "presently debarred, suspended, proposed for debarment"],
    ("FAR", "52.212-3"): ["12.301(b)(2)", "annual representations and certification"],
    ("FAR", "52.219-1"): [
        "19.309(a)(1)",
        "Economically disadvantaged women-owned small business (EDWOSB)",
    ],
    ("DFARS", "252.204-7012"): [
        "204.7304(c)",
        "Adequate security means protective measures",
        "cyber incident",
    ],
    ("DFARS", "252.204-7016"): [
        "204.2105(a)",
        "covered defense telecommunications equipment or services",
    ],
    ("FAR", "52.204-8"): ["4.1202(a)", "representations and certifications"],
    ("FAR", "52.216-1"): ["16.105", "contemplates award"],
    ("FAR", "52.222-50"): ["22.1705(a)(1)", "Agent means any individual"],
    ("DFARS", "252.204-7008"): [
        "204.7304(a)",
        "Controlled technical information, covered contractor information system",
    ],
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
        expected_anchors = ANCHORS.get((regulation, clause_id), [])
        # Match case-insensitively: a clause title is Title Case while the body
        # repeats the term in running prose ("Covered Telecommunications" vs
        # "covered telecommunications equipment"). Fail loudly rather than
        # silently dropping an anchor -- filtering out missing anchors would
        # let a regeneration re-bless a parse regression without complaint.
        lowered = text.lower()
        missing = [a for a in expected_anchors if a.lower() not in lowered]
        if missing:
            raise SystemExit(
                f"{regulation} {clause_id}: expected anchor(s) not present in text: {missing}"
            )
        anchors = list(expected_anchors)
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
