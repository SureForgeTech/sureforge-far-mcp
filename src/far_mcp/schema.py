"""SQLite schema for far-mcp.

Design rule that drives everything: every row a tool can surface carries a
``source_url`` and an effective date. That makes the "never answer from memory"
guarantee structural rather than a prompt instruction -- a row without a source
cannot be returned because the column is NOT NULL.

Sources are restricted to official publishers:
  * eCFR          (Title 48, Chapter 1 = FAR, Chapter 2 = DFARS)
  * acquisition.gov (Smart Matrix, RFO part pages, agency deviation PDFs)
  * federalregister.gov (proposed/final FAR and DFARS rules; pdf_url -> govinfo)

SAM.gov is deliberately never ingested. Nothing here stores entity registration
answers or any other CUI: only published regulation text.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

# Every version span must name where it came from. `agency_deviation` is the
# only source that may carry a non-NULL agency.
SOURCES = ("ecfr", "rfo_model_deviation", "agency_deviation")

SCHEMA = """
-- ---------------------------------------------------------------------
-- clause: the current identity of a clause (id, title, date, prescription)
-- Text is NOT here; text is versioned on `version`.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS clause (
    regulation     TEXT NOT NULL CHECK (regulation IN ('FAR', 'DFARS')),
    id             TEXT NOT NULL,              -- '52.204-26'
    title          TEXT NOT NULL,
    clause_date    TEXT,                       -- 'OCT 2020' (from the heading)
    type           TEXT CHECK (type IN ('provision', 'clause')),
    prescribed_at  TEXT,                       -- '4.2105(c)'
    alternates     TEXT NOT NULL DEFAULT '[]', -- JSON array ['I','II']
    source_url     TEXT NOT NULL,
    retrieved_at   TEXT NOT NULL,
    PRIMARY KEY (regulation, id)
);

-- ---------------------------------------------------------------------
-- version: effective-dated spans. This is the `version` entity and the
-- only place regulation text lives, so `as_of_date` is a range query.
--
-- effective_to IS NULL means "currently in force".
-- source='rfo_model_deviation' uses the PART issuance date as
-- effective_from, because the RFO model text prints a "(Deviation Date)"
-- placeholder instead of a real date (verified on FAR 52.209-5).
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS version (
    regulation      TEXT NOT NULL,
    clause_id       TEXT NOT NULL,
    effective_from  TEXT NOT NULL,
    effective_to    TEXT,
    source          TEXT NOT NULL CHECK (source IN ('ecfr','rfo_model_deviation','agency_deviation')),
    -- NOT NULL DEFAULT '' rather than NULL: SQLite treats NULLs as distinct in
    -- a unique index, so a NULL agency would make the PRIMARY KEY below never
    -- match and every re-ingest would insert duplicate spans instead of
    -- updating them. '' is the sentinel for "not an agency deviation".
    agency          TEXT NOT NULL DEFAULT '',
    -- First date on which eCFR actually SERVES this version's text. It is not
    -- always effective_from: eCFR's point-in-time endpoint 404s on the
    -- amendment date (e.g. 252.203-7001 is amended 2016-12-22 but only served
    -- from 2017-01-01). Point-in-time fetches must use this.
    issue_date      TEXT,
    text            TEXT NOT NULL,
    source_url      TEXT NOT NULL,
    retrieved_at    TEXT NOT NULL,
    PRIMARY KEY (regulation, clause_id, effective_from, source, agency),
    CHECK (source <> 'agency_deviation' OR agency <> ''),
    CHECK (effective_to IS NULL OR effective_to > effective_from)
);
CREATE INDEX IF NOT EXISTS version_by_clause ON version (regulation, clause_id, effective_from);
CREATE INDEX IF NOT EXISTS version_as_of     ON version (regulation, effective_from, effective_to);

-- ---------------------------------------------------------------------
-- section: part/subpart/section hierarchy for full-text browsing.
-- `citation' is the bare cite ('9.104-1'); `path' carries the full
-- hierarchy (title/chapter/subchapter/part/subpart).
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS section (
    regulation      TEXT NOT NULL,
    citation        TEXT NOT NULL,
    level           TEXT NOT NULL,             -- part|subpart|section|appendix
    path            TEXT NOT NULL,
    heading         TEXT NOT NULL,
    text            TEXT NOT NULL,
    effective_from  TEXT,
    effective_to    TEXT,
    source_url      TEXT NOT NULL,
    retrieved_at    TEXT NOT NULL,
    PRIMARY KEY (regulation, citation, effective_from)
);
CREATE INDEX IF NOT EXISTS section_lookup ON section (regulation, citation);

-- ---------------------------------------------------------------------
-- matrix: applicability by contract type. Columns are exactly what the
-- official Smart Matrix publishes: clause, effective date, prescribed-in,
-- P/C. There is NO dollar-threshold column in any official source -- FAR
-- 52.301 states the matrix "is not carried in the CFR" and points at
-- acquisition.gov/smart-matrix, whose table has four columns and no
-- threshold data. contract_type x applicability comes from the Drupal
-- Views filters (field_*_value in R/A/O). FAR only; no DFARS matrix exists.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS matrix_entry (
    regulation      TEXT NOT NULL DEFAULT 'FAR',
    clause_id       TEXT NOT NULL,
    -- Set for the 199 alternate rows ("52.203-6_Alternate I"), which carry
    -- their own effective date and prescription distinct from the base clause.
    alternate       TEXT,
    effective_date  TEXT,                       -- 'Sep 2023'
    prescribed_at   TEXT,                       -- '1.102-3(b)'
    kind            TEXT CHECK (kind IN ('P','C')),
    contract_type   TEXT,                       -- NULL = baseline row
    applicability   TEXT CHECK (applicability IN ('R','A','O')),
    source_url      TEXT NOT NULL,
    PRIMARY KEY (regulation, clause_id, alternate, contract_type, applicability)
);

-- ---------------------------------------------------------------------
-- rule: Federal Register documents that amend the FAR/DFARS.
-- FAR Case numbers are NOT a first-class FR field; they are parsed out of
-- docket_ids (e.g. "FAR Case 2026-011, Docket No. FAR-2026-0011").
-- pdf_url resolves to govinfo.gov, the official PDF of record.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS rule (
    document_number       TEXT PRIMARY KEY,
    far_case              TEXT,                 -- '2026-011' or 'DFARS 2026-011'
    title                 TEXT NOT NULL,
    type                  TEXT NOT NULL,        -- Proposed Rule|Final Rule|Notice
    publication_date      TEXT NOT NULL,
    effective_on          TEXT,
    citation              TEXT,                 -- '91 FR 60420'
    docket_ids            TEXT NOT NULL DEFAULT '[]', -- JSON array
    regulation_id_number  TEXT,                 -- RIN, e.g. '9000-AO84'
    cfr_parts             TEXT NOT NULL DEFAULT '[]', -- JSON array
    pdf_url               TEXT,                 -- govinfo.gov
    raw_text_url          TEXT,
    html_url              TEXT,
    retrieved_at          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS rule_by_case    ON rule (far_case);
CREATE INDEX IF NOT EXISTS rule_by_pubdate ON rule (publication_date);

-- ---------------------------------------------------------------------
-- rfo_part: issuance date per overhauled FAR part, plus UPDATE badges.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS rfo_part (
    regulation    TEXT NOT NULL DEFAULT 'FAR',
    part          TEXT NOT NULL,
    title         TEXT,
    issuance_date TEXT,
    updated_on    TEXT,
    source_url    TEXT NOT NULL,
    retrieved_at  TEXT NOT NULL,
    PRIMARY KEY (regulation, part)
);

-- ---------------------------------------------------------------------
-- agency_deviation: which agency adopted a deviation for which part.
-- The deviation TEXT arrives as a PDF (verified: DoD_RFO_Deviation_Part-1.pdf),
-- so extracted_text is filled by the PDF extraction step.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS agency_deviation (
    agency         TEXT NOT NULL,
    agency_code    TEXT,                        -- 'DoD', 'NSF', ...
    part           TEXT NOT NULL,
    regulation     TEXT NOT NULL DEFAULT 'FAR',
    pdf_url        TEXT NOT NULL,
    extracted_text TEXT,
    -- 1 once the row has reached the attempt limit (or succeeded). Kept
    -- separate from `extraction_attempts` so a row can be retried a bounded
    -- number of times before giving up: marking a row attempted on its FIRST
    -- failure would silently and permanently abandon it, because the pending
    -- predicate keys on this flag and `--force` does not bypass it.
    extraction_attempted INTEGER NOT NULL DEFAULT 0,
    -- Bounded retry counter for transient failures (rate limits, 5xx, a 200
    -- interstitial that is not a PDF). Reset when pdf_url changes.
    extraction_attempts INTEGER NOT NULL DEFAULT 0,
    retrieved_at   TEXT NOT NULL,
    PRIMARY KEY (regulation, agency, part)
);

-- ---------------------------------------------------------------------
-- summary: curated plain-English summaries.
--
-- These are AUTHORED, not derived. A row may only be inserted by a human
-- review pass; the ingest job never writes here. `list_reps_certs` returns
-- summary=null for any clause without one rather than inventing text, and
-- every non-null summary is returned under `summary_kind: "plain_english_summary"`
-- so a consumer can never mistake it for regulation text.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS summary (
    regulation   TEXT NOT NULL,
    clause_id    TEXT NOT NULL,
    summary      TEXT NOT NULL,
    commits_to   TEXT,                      -- what an answer commits you to
    author       TEXT,
    reviewed_at  TEXT,
    source_url   TEXT NOT NULL,             -- the text this summary describes
    PRIMARY KEY (regulation, clause_id)
);

-- ---------------------------------------------------------------------
-- meta: source freshness markers used by the resumable daily refresh.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS meta (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- ---------------------------------------------------------------------
-- ingest_run: checkpoint so an interrupted refresh resumes rather than
-- restarts. kind identifies the phase; status is running|ok|failed.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ingest_run (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL,
    status      TEXT NOT NULL CHECK (status IN ('running','ok','failed')),
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    detail      TEXT
);
CREATE INDEX IF NOT EXISTS ingest_run_by_kind ON ingest_run (kind, status);

-- ---------------------------------------------------------------------
-- search_fts: hybrid keyword index. Rebuilt wholesale at the end of an
-- ingest run, which keeps it trivially consistent with the base tables.
--
-- effective_from / effective_to are stored (UNINDEXED) so a search with
-- as_of_date can select the span actually in force on that date and stamp the
-- hit with THAT date. Indexing only current text while stamping the caller's
-- requested date would attribute today's wording to a date it never had.
-- Vector search is a later, optional extension.
-- ---------------------------------------------------------------------
CREATE VIRTUAL TABLE IF NOT EXISTS search_fts USING fts5(
    doc_key UNINDEXED,
    regulation UNINDEXED,
    citation,
    heading,
    text,
    kind UNINDEXED,
    effective_from UNINDEXED,
    effective_to UNINDEXED,
    tokenize = 'porter unicode61'
);
"""


def connect(path: str) -> sqlite3.Connection:
    """Open the store with the schema applied and sane defaults."""
    parent = Path(path).parent
    if str(parent) not in ("", "."):
        parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.executescript(SCHEMA)
    _migrate(conn)
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    """Additive, idempotent migrations for stores created by earlier builds.

    Only additive column additions live here: the store is derived data, so a
    breaking change may instead be resolved by re-running ingest, but a cheap
    ALTER keeps an existing checkout usable without a 25-minute rebuild.
    """
    cols = {row["name"] for row in conn.execute("PRAGMA table_info(version)")}
    if "issue_date" not in cols:
        conn.execute("ALTER TABLE version ADD COLUMN issue_date TEXT")
        conn.commit()

    dev_cols = {row["name"] for row in conn.execute("PRAGMA table_info(agency_deviation)")}
    if "extraction_attempted" not in dev_cols:
        conn.execute(
            "ALTER TABLE agency_deviation ADD COLUMN extraction_attempted INTEGER NOT NULL DEFAULT 0"
        )
        # Rows that already hold text are, self-evidently, already attempted.
        conn.execute(
            "UPDATE agency_deviation SET extraction_attempted = 1 "
            "WHERE extracted_text IS NOT NULL AND extracted_text <> ''"
        )
        conn.commit()
    if "extraction_attempts" not in dev_cols:
        conn.execute(
            "ALTER TABLE agency_deviation ADD COLUMN extraction_attempts INTEGER NOT NULL DEFAULT 0"
        )
        conn.commit()


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        """
        INSERT INTO meta (key, value, updated_at) VALUES (?, ?, datetime('now'))
        ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
        """,
        (key, value),
    )


def get_meta(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def rebuild_search_index(conn: sqlite3.Connection) -> int:
    """Rebuild search_fts from clause versions and sections.

    Every eCFR clause span that has text is indexed -- not just the current
    one -- so a historical ``as_of_date`` search can both filter to the span in
    force and stamp the hit with that span's real effective date. Spans with
    no text are skipped rather than indexed empty.

    Returns the number of documents indexed.
    """
    conn.execute("DELETE FROM search_fts")
    count = 0

    rows = conn.execute(
        """
        SELECT v.regulation, v.clause_id, v.text, v.effective_from, v.effective_to,
               c.title, c.clause_date
        FROM version v
        LEFT JOIN clause c ON c.regulation = v.regulation AND c.id = v.clause_id
        WHERE v.source = 'ecfr' AND v.text IS NOT NULL AND v.text <> ''
        """
    ).fetchall()
    for r in rows:
        heading = f"{r['clause_id']} {r['title'] or ''}".strip()
        if r["clause_date"]:
            heading += f" ({r['clause_date']})"
        conn.execute(
            """
            INSERT INTO search_fts (doc_key, regulation, citation, heading, text, kind,
                                    effective_from, effective_to)
            VALUES (?,?,?,?,?,'clause',?,?)
            """,
            (
                f"clause:{r['regulation']}:{r['clause_id']}:{r['effective_from']}",
                r["regulation"],
                r["clause_id"],
                heading,
                r["text"],
                r["effective_from"],
                r["effective_to"],
            ),
        )
        count += 1

    rows = conn.execute(
        """
        SELECT regulation, citation, heading, text, effective_from, effective_to
        FROM section
        WHERE text IS NOT NULL AND text <> ''
        """
    ).fetchall()
    for r in rows:
        conn.execute(
            """
            INSERT INTO search_fts (doc_key, regulation, citation, heading, text, kind,
                                    effective_from, effective_to)
            VALUES (?,?,?,?,?,'section',?,?)
            """,
            (
                f"section:{r['regulation']}:{r['citation']}:{r['effective_from'] or ''}",
                r["regulation"],
                r["citation"],
                r["heading"],
                r["text"],
                r["effective_from"],
                r["effective_to"],
            ),
        )
        count += 1

    return count
