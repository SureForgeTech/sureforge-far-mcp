"""Read layer: every query the MCP tools need.

All reads are date-aware. The central rule: a version span is "in force" on
date D when ``effective_from <= D AND (effective_to IS NULL OR effective_to > D)``.
Text is never selected without that predicate, so an ``as_of_date`` query can
never silently return today's text for a historical question.

Every function returns dicts that already carry ``source`` blocks; the server
re-validates them through :mod:`far_mcp.provenance` before returning.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import date, datetime, timezone
from typing import Any

from .provenance import utcnow

# A clause title that marks it as part of the representations & certifications
# set (FAR 52.204-8 / 52.212-3 family).
#
# The plurals are load-bearing: without `representations?`/`certifications?`
# the regex fails to match "Annual Representations and Certifications"
# (52.204-8), "Offeror Representations and Certifications" (52.212-3) and
# "Small Business Program Representations" (52.219-1) -- i.e. it omitted the
# exact clauses this tool exists to enumerate.
_REPS_CERTS_RE = re.compile(
    r"\b(representations?|certifications?|rerepresentations?|certify|certifies|certified|certificate)\b",
    re.I,
)


def _today() -> str:
    return date.today().isoformat()


def _snippet(text: str, query: str, width: int = 240) -> str:
    """Return a window of ``text`` centred on the first query term found.

    Falls back to the head of the text so a hit with no literal term match
    (e.g. a stemmed match) still returns something useful.
    """
    if not text:
        return ""
    terms = [t for t in re.split(r"\W+", query) if len(t) > 2]
    lowered = text.lower()
    pos = -1
    for term in terms:
        found = lowered.find(term.lower())
        if found != -1 and (pos == -1 or found < pos):
            pos = found
    if pos == -1:
        return text[:width]
    start = max(0, pos - width // 3)
    end = min(len(text), start + width)
    fragment = text[start:end]
    if start > 0:
        fragment = "…" + fragment
    if end < len(text):
        fragment = fragment + "…"
    return fragment


def _parse_date(value: str | None) -> str | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError as exc:
        raise ValueError(f"invalid date {value!r}; expected YYYY-MM-DD") from exc


class Store:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    # ------------------------------------------------------------------
    # freshness
    # ------------------------------------------------------------------
    def meta(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def assert_ingested(self) -> None:
        """Refuse to answer from an empty or un-ingested store.

        Without this, every freshness fallback degenerates to "today's date",
        so an empty store would report today as the source's coverage date and
        return authoritative-looking empty results. Failing loudly is the only
        honest option.
        """
        if self.meta("ecfr_up_to_date_as_of"):
            return
        clauses = self.conn.execute("SELECT COUNT(*) c FROM clause").fetchone()["c"]
        if not clauses:
            raise ValueError(
                "the local store is empty; run `python -m far_mcp.ingest.runner` before "
                "querying (far-mcp answers from the store, never from memory or the network)"
            )

    def source_freshness(self) -> dict[str, Any]:
        return {
            "ecfr_up_to_date_as_of": self.meta("ecfr_up_to_date_as_of"),
            "ecfr_latest_amendment_date": self.meta("ecfr_latest_amendment_date"),
            "last_ingest_at": self.meta("last_ingest_at"),
            "matrix_rows": self.conn.execute("SELECT COUNT(*) c FROM matrix_entry").fetchone()["c"],
            "clauses": self.conn.execute("SELECT COUNT(*) c FROM clause").fetchone()["c"],
            "version_spans": self.conn.execute("SELECT COUNT(*) c FROM version").fetchone()["c"],
            "sections": self.conn.execute("SELECT COUNT(*) c FROM section").fetchone()["c"],
            "rules": self.conn.execute("SELECT COUNT(*) c FROM rule").fetchone()["c"],
            "rfo_parts": self.conn.execute("SELECT COUNT(*) c FROM rfo_part").fetchone()["c"],
            "agency_deviations": self.conn.execute("SELECT COUNT(*) c FROM agency_deviation").fetchone()["c"],
            # Spans the source lists but serves no text for; get_clause refuses
            # these rather than returning an empty string.
            "spans_without_source_text": self.conn.execute(
                "SELECT COUNT(*) c FROM version WHERE source='ecfr' AND (text IS NULL OR text='')"
            ).fetchone()["c"],
        }

    # ------------------------------------------------------------------
    # as_of resolution
    # ------------------------------------------------------------------
    def _assert_date_covered(self, as_of: str | None) -> str | None:
        """Refuse to answer for a date past the source's published coverage."""
        if not as_of:
            return None
        cutoff = self.meta("ecfr_up_to_date_as_of")
        if cutoff and as_of > cutoff:
            raise ValueError(
                f"as_of_date {as_of} is past the eCFR coverage marker {cutoff}; "
                "refusing to answer rather than substituting newer text"
            )
        return as_of

    def _active_clause_text(
        self, regulation: str, clause_id: str, as_of: str | None, source: str = "ecfr"
    ) -> dict[str, Any] | None:
        if as_of:
            row = self.conn.execute(
                """
                SELECT * FROM version
                WHERE regulation = ? AND clause_id = ? AND source = ?
                  AND effective_from <= ?
                  AND (effective_to IS NULL OR effective_to > ?)
                ORDER BY effective_from DESC LIMIT 1
                """,
                (regulation, clause_id, source, as_of, as_of),
            ).fetchone()
        else:
            row = self.conn.execute(
                """
                SELECT * FROM version
                WHERE regulation = ? AND clause_id = ? AND source = ?
                  AND effective_to IS NULL
                ORDER BY effective_from DESC LIMIT 1
                """,
                (regulation, clause_id, source),
            ).fetchone()
        return dict(row) if row else None

    # ------------------------------------------------------------------
    # get_clause
    # ------------------------------------------------------------------
    def get_clause(
        self,
        clause_id: str,
        regulation: str = "FAR",
        as_of_date: str | None = None,
        include_deviations: bool = False,
    ) -> dict[str, Any]:
        as_of = self._assert_date_covered(_parse_date(as_of_date))
        retrieved = utcnow()

        clause = self.conn.execute(
            "SELECT * FROM clause WHERE regulation = ? AND id = ?", (regulation, clause_id)
        ).fetchone()
        if clause is None:
            raise KeyError(f"no {regulation} clause {clause_id} in the local store; run ingest first")
        clause = dict(clause)

        span = self._active_clause_text(regulation, clause_id, as_of)
        if span is None and not include_deviations:
            raise KeyError(
                f"{regulation} {clause_id} has no version in force"
                + (f" on {as_of}" if as_of else "")
            )

        # A span can exist in the versions feed while eCFR serves no text for
        # it (46 of 2,741: the identifier is listed but the section is absent
        # from that date's part -- e.g. 52.224-3 did not exist at 2017-01-01).
        # Returning "" would tell an agent the clause was empty, which is
        # false; refusing is the only honest option.
        if span is not None and not (span["text"] or "").strip():
            window = f"{span['effective_from']}..{span['effective_to'] or 'current'}"
            raise ValueError(
                f"{regulation} {clause_id}: eCFR serves no text for the version in force "
                f"on {'the requested date' if as_of else 'the current date'} "
                f"(span {window}). The source has no content for that date, so this "
                f"query cannot be answered rather than answered with empty text."
            )

        effective_date = (span or {}).get("effective_from") or as_of or self.meta("ecfr_up_to_date_as_of")
        if not effective_date:
            raise ValueError("cannot determine an effective date for this clause")

        result: dict[str, Any] = {
            "regulation": regulation,
            "id": clause_id,
            "title": clause["title"],
            "clause_date": clause["clause_date"],
            "type": clause["type"],
            "prescribed_at": clause["prescribed_at"],
            "alternates": json.loads(clause["alternates"] or "[]"),
            "as_of_date": as_of,
            "text": span["text"] if span else None,
            "effective_from": span["effective_from"] if span else None,
            "effective_to": span["effective_to"] if span else None,
        }

        if include_deviations:
            result["deviations"] = self._deviations(regulation, clause_id, as_of, retrieved)

        result["source"] = {
            "name": "eCFR",
            "url": clause["source_url"],
            "effective_date": effective_date,
            "retrieved_at": retrieved,
            **({"as_of_date": as_of} if as_of else {}),
        }
        return result

    def _deviations(
        self, regulation: str, clause_id: str, as_of: str | None, retrieved: str
    ) -> list[dict[str, Any]]:
        """RFO model text plus any agency deviation text for this clause."""
        out: list[dict[str, Any]] = []

        rfo = self._active_clause_text(regulation, clause_id, as_of, source="rfo_model_deviation")
        if rfo:
            out.append(
                {
                    "source_kind": "rfo_model_deviation",
                    "agency": None,
                    "text": rfo["text"],
                    "effective_from": rfo["effective_from"],
                    "effective_to": rfo["effective_to"],
                    "source": {
                        "name": "acquisition.gov (RFO model deviation)",
                        "url": rfo["source_url"],
                        "effective_date": rfo["effective_from"],
                        "retrieved_at": retrieved,
                        "note": (
                            "RFO model text prints a '(Deviation Date)' placeholder, so the "
                            "effective date is the FAR part issuance date, not a clause date."
                        ),
                    },
                }
            )

        # Agency-level deviations are keyed by part, not clause; surface the
        # ones for the part this clause belongs to.
        part = clause_id.split("-")[0].split(".")[0] if "." in clause_id else clause_id.split("-")[0]
        rows = self.conn.execute(
            """
            SELECT agency, agency_code, part, pdf_url, extracted_text, retrieved_at
            FROM agency_deviation
            WHERE regulation = ? AND part = ?
            """,
            (regulation, part),
        ).fetchall()
        for row in rows:
            row = dict(row)
            out.append(
                {
                    "source_kind": "agency_deviation",
                    "agency": row["agency"],
                    "agency_code": row["agency_code"],
                    "part": row["part"],
                    "text": row["extracted_text"],
                    "text_available": bool(row["extracted_text"]),
                    "source": {
                        "name": "acquisition.gov (agency deviation PDF)",
                        "url": row["pdf_url"],
                        "effective_date": self.meta("rfo_part_issuance_" + row["part"])
                        or self.meta("ecfr_up_to_date_as_of")
                        or retrieved[:10],
                        "retrieved_at": row["retrieved_at"],
                        "note": "Agency deviation text is published only as a PDF.",
                    },
                }
            )
        return out

    # ------------------------------------------------------------------
    # search
    # ------------------------------------------------------------------
    def search(
        self,
        query: str,
        regulation: str | None = None,
        part: str | None = None,
        as_of_date: str | None = None,
        limit: int = 10,
    ) -> dict[str, Any]:
        as_of = self._assert_date_covered(_parse_date(as_of_date))
        if not query or not query.strip():
            raise ValueError("query must be a non-empty string")

        # FTS5: quote the user input so it is treated as a literal phrase and
        # cannot inject FTS operators (a bare '*' or 'NEAR' would error).
        match = '"' + query.strip().replace('"', '""') + '"'

        # Date semantics:
        #   as_of given -> the span in force on that date (range predicate)
        #   as_of null  -> only spans still in force (effective_to IS NULL)
        # The hit is stamped with the span's OWN effective_from, never with the
        # caller's as_of: stamping requested-date onto text fetched from a
        # different date would attribute wording to a date it never had.
        sql = """
            SELECT f.doc_key, f.regulation, f.citation, f.heading, f.text,
                   f.effective_from, f.effective_to,
                   bm25(search_fts) AS rank
            FROM search_fts f
            WHERE search_fts MATCH ?
        """
        params: list[Any] = [match]

        if as_of:
            sql += " AND f.effective_from <= ? AND (f.effective_to IS NULL OR f.effective_to > ?)"
            params.extend([as_of, as_of])
        else:
            sql += " AND f.effective_to IS NULL"

        if regulation:
            sql += " AND f.regulation = ?"
            params.append(regulation)
        if part:
            # 'part' is the leading component of a citation, e.g. 52 -> 52.x
            sql += " AND (f.citation = ? OR f.citation LIKE ?)"
            params.extend([part, f"{part}.%"])

        sql += " ORDER BY rank LIMIT ?"
        # Over-fetch: Part 52/252 citations appear as both a clause and a
        # section row, which dedup collapses below. Fetching extra keeps the
        # caller's `limit` honest after dedup.
        params.append(int(limit) * 3 + 5)

        try:
            rows = self.conn.execute(sql, params).fetchall()
        except sqlite3.OperationalError as exc:
            raise ValueError(f"could not parse search query: {query!r}") from exc

        retrieved = utcnow()
        hits: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for row in rows:
            row = dict(row)
            citation = row["citation"]
            is_clause = row["doc_key"].startswith("clause:")

            # Part 52/252 citations are stored twice -- once as a browsable
            # section, once as a clause entity. Returning both is noise for a
            # search, so keep the clause view when both are present.
            key = (row["regulation"], citation)
            if key in seen and not is_clause:
                continue
            if key in seen and is_clause:
                # Replace the section entry already appended for this key.
                hits[:] = [h for h in hits if (h["regulation"], h["citation"]) != key]
            seen.add(key)

            # The span's own date is the only defensible stamp. Fall back to the
            # coverage marker only when the index row somehow lacks one.
            effective = row["effective_from"] or self.meta("ecfr_up_to_date_as_of") or retrieved[:10]
            hits.append(
                {
                    "regulation": row["regulation"],
                    "citation": citation,
                    "kind": "clause" if is_clause else "section",
                    "heading": row["heading"],
                    "snippet": _snippet(row["text"], query),
                    "source": {
                        "name": "eCFR",
                        "url": self._url_for(row["regulation"], citation),
                        "effective_date": effective,
                        "retrieved_at": retrieved,
                        **({"as_of_date": as_of} if as_of else {}),
                    },
                }
            )

        return {
            "query": query,
            "regulation": regulation,
            "part": part,
            "as_of_date": as_of,
            "count": len(hits[:limit]),
            "results": hits[:limit],
            "source": {
                "name": "eCFR",
                "url": "https://www.ecfr.gov/search",
                # For a point-in-time query the envelope's date is the date
                # asked about, not today's coverage marker.
                "effective_date": as_of or self.meta("ecfr_up_to_date_as_of") or retrieved[:10],
                "retrieved_at": retrieved,
                "note": (
                    "Keyword index over the local store; vector search is not enabled. "
                    "Each hit carries the date of the span it was matched against."
                ),
            },
        }

    @staticmethod
    def _url_for(regulation: str, citation: str) -> str:
        chapter = "1" if regulation == "FAR" else "2"
        return f"https://www.ecfr.gov/current/title-48/chapter-{chapter}/{citation}"

    # ------------------------------------------------------------------
    # get_section
    # ------------------------------------------------------------------
    def get_section(self, citation: str, regulation: str = "FAR") -> dict[str, Any]:
        row = self.conn.execute(
            """
            SELECT * FROM section
            WHERE regulation = ? AND citation = ? AND effective_to IS NULL
            ORDER BY effective_from DESC LIMIT 1
            """,
            (regulation, citation),
        ).fetchone()
        if row is None:
            # Fall back to any historical span so the caller gets a dated
            # answer plus an explicit note rather than a bare miss.
            row = self.conn.execute(
                """
                SELECT * FROM section
                WHERE regulation = ? AND citation = ?
                ORDER BY effective_from DESC LIMIT 1
                """,
                (regulation, citation),
            ).fetchone()
        if row is None:
            raise KeyError(f"no {regulation} section {citation} in the local store; run ingest first")

        row = dict(row)
        retrieved = utcnow()
        return {
            "regulation": regulation,
            "citation": citation,
            "level": row["level"],
            "path": row["path"],
            "heading": row["heading"],
            "text": row["text"],
            "effective_from": row["effective_from"],
            "effective_to": row["effective_to"],
            "historical": row["effective_to"] is not None,
            "source": {
                "name": "eCFR",
                "url": row["source_url"],
                "effective_date": row["effective_from"]
                or self.meta("ecfr_up_to_date_as_of")
                or retrieved[:10],
                "retrieved_at": retrieved,
            },
        }

    # ------------------------------------------------------------------
    # list_reps_certs
    # ------------------------------------------------------------------
    def list_reps_certs(self, regulation: str = "FAR") -> dict[str, Any]:
        """The representations & certifications set (FAR 52.204-8 / 52.212-3 family).

        Identified as Part 52 clauses whose title names a representation or
        certification. Summaries are only ever returned when a human has
        authored one; otherwise ``summary`` is null and ``summary_kind`` says
        so. A summary is never synthesised and never presented as legal text.
        """
        rows = self.conn.execute(
            """
            SELECT c.*, v.text AS current_text, v.effective_from
            FROM clause c
            LEFT JOIN version v
              ON v.regulation = c.regulation AND v.clause_id = c.id
             AND v.effective_to IS NULL AND v.source = 'ecfr'
            WHERE c.regulation = ?
              AND (c.id LIKE '52.%' OR c.id LIKE '252.%')
            ORDER BY c.id
            """,
            (regulation,),
        ).fetchall()

        retrieved = utcnow()
        items: list[dict[str, Any]] = []
        for row in rows:
            row = dict(row)
            if not _REPS_CERTS_RE.search(row["title"] or ""):
                continue

            summary = self.conn.execute(
                "SELECT * FROM summary WHERE regulation = ? AND clause_id = ?",
                (row["regulation"], row["id"]),
            ).fetchone()

            item: dict[str, Any] = {
                "regulation": row["regulation"],
                "id": row["id"],
                "title": row["title"],
                "clause_date": row["clause_date"],
                "type": row["type"],
                "prescribed_at": row["prescribed_at"],
                "summary_kind": "plain_english_summary" if summary else "none_authored",
                "summary": summary["summary"] if summary else None,
                "commits_to": summary["commits_to"] if summary else None,
                "summary_is_not_legal_text": True,
                "source": {
                    "name": "eCFR",
                    "url": row["source_url"],
                    "effective_date": row["effective_from"]
                    or self.meta("ecfr_up_to_date_as_of")
                    or retrieved[:10],
                    "retrieved_at": retrieved,
                },
            }
            if summary:
                item["summary_source"] = {
                    "name": "curated summary (not regulation text)",
                    "url": summary["source_url"],
                    "effective_date": summary["reviewed_at"] or retrieved[:10],
                    "retrieved_at": retrieved,
                }
            items.append(item)

        return {
            "count": len(items),
            "regulation": regulation,
            "note": (
                "Summaries are plain-English aids authored by a reviewer. They are "
                "labelled plain_english_summary and are never regulation text."
            ),
            "results": items,
            "source": {
                "name": "eCFR",
                "url": f"https://www.ecfr.gov/current/title-48/chapter-{1 if regulation == 'FAR' else 2}/part-"
                + ("52" if regulation == "FAR" else "252"),
                "effective_date": self.meta("ecfr_up_to_date_as_of") or retrieved[:10],
                "retrieved_at": retrieved,
            },
        }

    # ------------------------------------------------------------------
    # applicable_clauses
    # ------------------------------------------------------------------
    def applicable_clauses(
        self,
        contract_type: str,
        value: float | None = None,
        commercial: bool | None = None,
        agency: str | None = None,
    ) -> dict[str, Any]:
        """Clause applicability by contract type.

        Contract type is honoured exactly, using the official Smart Matrix
        filters (R/A/O). ``value`` is accepted for API compatibility but is
        NOT applied: no official source publishes a dollar threshold (FAR
        52.301 defers to acquisition.gov/smart-matrix, whose table has four
        columns and no threshold data). The result says so explicitly rather
        than pretending to have filtered on it.
        """
        rows = self.conn.execute(
            """
            SELECT * FROM matrix_entry
            WHERE contract_type = ? AND applicability IS NOT NULL
            ORDER BY clause_id, alternate
            """,
            (contract_type.upper() if len(contract_type) <= 8 else contract_type,),
        ).fetchall()

        if not rows:
            # Retry case-insensitively against the stored label.
            rows = self.conn.execute(
                """
                SELECT * FROM matrix_entry
                WHERE upper(contract_type) = upper(?) AND applicability IS NOT NULL
                ORDER BY clause_id, alternate
                """,
                (contract_type,),
            ).fetchall()

        if not rows:
            # Distinguish "unknown contract type" from "nothing applies".
            # Returning an empty, fully-sourced result for a typo would look
            # exactly like a real answer. This must also fire when the matrix
            # has never been ingested, or a store without matrix data would
            # silently return count: 0 for any input.
            import json as _json

            known: list[str] = []
            raw = self.meta("matrix_filters")
            if raw:
                try:
                    known = _json.loads(raw)
                except (ValueError, TypeError):
                    known = []
            if known:
                raise ValueError(
                    f"unknown contract_type {contract_type!r}; the Smart Matrix publishes "
                    f"these labels: {', '.join(known)}"
                )
            raise ValueError(
                f"no Smart Matrix data matches contract_type {contract_type!r} and this store "
                "has no recorded matrix filter labels; run `python -m far_mcp.ingest.runner "
                "--phase matrix` before relying on this result"
            )

        retrieved = utcnow()
        applicability_note = {
            "R": "required for this contract type",
            "A": "allowed for this contract type",
            "O": "optional for this contract type",
        }

        items = []
        for row in rows:
            row = dict(row)
            items.append(
                {
                    "regulation": row["regulation"],
                    "id": row["clause_id"],
                    "alternate": row["alternate"],
                    "kind": "provision" if row["kind"] == "P" else "clause",
                    "applicability": row["applicability"],
                    "applicability_meaning": applicability_note.get(row["applicability"]),
                    "effective_date": row["effective_date"],
                    "prescribed_at": row["prescribed_at"],
                    "source": {
                        "name": "acquisition.gov Smart Matrix",
                        "url": row["source_url"],
                        "effective_date": row["effective_date"] or retrieved[:10],
                        "retrieved_at": retrieved,
                    },
                }
            )

        unsupported: dict[str, Any] = {}
        if value is not None:
            unsupported["value"] = {
                "requested": value,
                "applied": False,
                "reason": (
                    "No official source publishes dollar thresholds. FAR 52.301 states the "
                    "matrix 'is not carried in the CFR' and points to acquisition.gov/smart-matrix, "
                    "whose table has only clause, effective date, prescribed-in and P/C columns."
                ),
            }
        if commercial is not None:
            unsupported["commercial"] = {
                "requested": commercial,
                "applied": False,
                "reason": "The Smart Matrix exposes contract type, not a commercial-products flag.",
            }
        if agency is not None:
            unsupported["agency"] = {
                "requested": agency,
                "applied": False,
                "reason": (
                    "Agency deviations are filed per FAR part as PDFs and are not expressed as "
                    "matrix rows; use get_clause(include_deviations=true) for agency text."
                ),
            }

        return {
            "contract_type": contract_type,
            "count": len(items),
            "unsupported_parameters": unsupported,
            "results": items,
            "source": {
                "name": "acquisition.gov Smart Matrix",
                "url": "https://www.acquisition.gov/smart-matrix",
                "effective_date": self.meta("matrix_effective_date") or retrieved[:10],
                "retrieved_at": retrieved,
                "note": "FAR only; no DFARS matrix is published.",
            },
        }

    # ------------------------------------------------------------------
    # diff
    # ------------------------------------------------------------------
    def diff(
        self, clause_id: str, from_date: str, to_date: str, regulation: str = "FAR"
    ) -> dict[str, Any]:
        frm = _parse_date(from_date)
        to = _parse_date(to_date)
        if not frm or not to:
            raise ValueError("from_date and to_date are required (YYYY-MM-DD)")
        if to < frm:
            raise ValueError(f"to_date {to} is before from_date {frm}")

        a = self.get_clause(clause_id, regulation=regulation, as_of_date=frm, include_deviations=True)
        b = self.get_clause(clause_id, regulation=regulation, as_of_date=to, include_deviations=True)

        # get_clause(..., include_deviations=True) deliberately tolerates a
        # missing span so deviations can still be returned. That makes it return
        # text=None for a date before the clause's first version, and diffing
        # None against real text fabricates line changes while stamping the
        # from-block with a date the clause was not in force. Refuse instead.
        missing = []
        if not (a.get("text") or "").strip():
            missing.append(f"{regulation} {clause_id} was not in force on {frm}")
        if not (b.get("text") or "").strip():
            missing.append(f"{regulation} {clause_id} was not in force on {to}")
        if missing:
            first = self.conn.execute(
                """
                SELECT MIN(effective_from) AS d FROM version
                WHERE regulation = ? AND clause_id = ? AND source = 'ecfr'
                """,
                (regulation, clause_id),
            ).fetchone()["d"]
            raise ValueError(
                "; ".join(missing)
                + (f". The clause's earliest recorded version is {first}." if first else ".")
                + " Diffing an absent text would fabricate changes, so this is refused."
            )

        text_a = a.get("text") or ""
        text_b = b.get("text") or ""

        import difflib

        changes = [
            line
            for line in difflib.unified_diff(
                text_a.splitlines(), text_b.splitlines(), lineterm="", n=2
            )
            if line.startswith(("+", "-")) and not line.startswith(("+++", "---"))
            and line.strip() not in ("+", "-")
        ]

        reserved_a = "[Reserved]" in text_a[:120]
        reserved_b = "[Reserved]" in text_b[:120]

        # FAR text vs RFO deviation text, when both are present.
        far_vs_rfo = None
        rfo = next((d for d in b.get("deviations", []) if d.get("source_kind") == "rfo_model_deviation"), None)
        if rfo and b.get("text"):
            far_vs_rfo = {
                "far_text": b["text"],
                "rfo_deviation_text": rfo["text"],
                "they_differ": b["text"].strip() != (rfo["text"] or "").strip(),
                "agencies_that_adopted": self._adopting_agencies(regulation, clause_id),
                "explanation": (
                    "Both texts are returned because the official FAR text and the RFO "
                    "model deviation text differ. Agency adoption is listed where filed."
                ),
                "source": rfo["source"],
            }

        return {
            "regulation": regulation,
            "id": clause_id,
            "from_date": frm,
            "to_date": to,
            "changed": bool(changes),
            "line_changes": changes[:200],
            "was_reserved_at_from": reserved_a,
            "is_reserved_at_to": reserved_b,
            "became_reserved": (not reserved_a) and reserved_b,
            "from": {"text": text_a, "source": a.get("source")},
            "to": {"text": text_b, "source": b.get("source")},
            "far_vs_rfo_deviation": far_vs_rfo,
            "source": {
                "name": "eCFR",
                "url": b.get("source", {}).get("url", ""),
                "effective_date": to,
                "retrieved_at": utcnow(),
            },
        }

    def _adopting_agencies(self, regulation: str, clause_id: str) -> list[str]:
        part = clause_id.split("-")[0].split(".")[0] if "." in clause_id else clause_id.split("-")[0]
        rows = self.conn.execute(
            "SELECT agency FROM agency_deviation WHERE regulation = ? AND part = ? ORDER BY agency",
            (regulation, part),
        ).fetchall()
        return [r["agency"] for r in rows]

    # ------------------------------------------------------------------
    # whats_new
    # ------------------------------------------------------------------
    def whats_new(self, since_date: str) -> dict[str, Any]:
        since = _parse_date(since_date)
        if not since:
            raise ValueError("since_date is required (YYYY-MM-DD)")
        retrieved = utcnow()

        rules = self.conn.execute(
            """
            SELECT * FROM rule WHERE publication_date >= ? ORDER BY publication_date DESC
            """,
            (since,),
        ).fetchall()

        amended = self.conn.execute(
            """
            SELECT regulation, clause_id, effective_from, effective_to, source_url
            FROM version
            WHERE effective_from >= ? AND source = 'ecfr'
            ORDER BY effective_from DESC
            LIMIT 200
            """,
            (since,),
        ).fetchall()

        rfo_updates = self.conn.execute(
            """
            SELECT part, title, issuance_date, updated_on, source_url
            FROM rfo_part WHERE updated_on >= ? OR issuance_date >= ?
            ORDER BY COALESCE(updated_on, issuance_date) DESC
            """,
            (since, since),
        ).fetchall()

        rule_items = []
        for row in rules:
            row = dict(row)
            rule_items.append(
                {
                    "far_case": row["far_case"],
                    "title": row["title"],
                    "type": row["type"],
                    "publication_date": row["publication_date"],
                    "effective_on": row["effective_on"],
                    "citation": row["citation"],
                    "cfr_parts": json.loads(row["cfr_parts"] or "[]"),
                    "source": {
                        "name": "Federal Register",
                        "url": row["html_url"] or row["pdf_url"] or "",
                        "effective_date": row["effective_on"] or row["publication_date"],
                        "retrieved_at": retrieved,
                        **({"pdf_url": row["pdf_url"]} if row["pdf_url"] else {}),
                    },
                }
            )

        amended_items = [
            {
                "regulation": r["regulation"],
                "id": r["clause_id"],
                "effective_from": r["effective_from"],
                "effective_to": r["effective_to"],
                "source": {
                    "name": "eCFR",
                    "url": r["source_url"],
                    "effective_date": r["effective_from"],
                    "retrieved_at": retrieved,
                },
            }
            for r in amended
        ]

        rfo_items = [
            {
                "part": r["part"],
                "title": r["title"],
                "issuance_date": r["issuance_date"],
                "updated_on": r["updated_on"],
                "source": {
                    "name": "acquisition.gov RFO",
                    "url": r["source_url"],
                    "effective_date": r["updated_on"] or r["issuance_date"] or retrieved[:10],
                    "retrieved_at": retrieved,
                },
            }
            for r in rfo_updates
        ]

        # Agency deviation filings, indexed by FAR part. They are reachable
        # here because clause-level lookup only covers Parts 52/252, and Part
        # 52 in particular has no agency filings at all -- so without this
        # index the ingested deviation texts would be unreachable. Agencies do
        # not publish a filing date, so effective_date is our retrieval date
        # and the note says so.
        dev_rows = self.conn.execute(
            """
            SELECT part, agency, agency_code, pdf_url, extracted_text, retrieved_at
            FROM agency_deviation
            WHERE regulation = 'FAR'
            ORDER BY CAST(part AS INTEGER), agency
            """
        ).fetchall()
        by_part: dict[str, list[str]] = {}
        for r in dev_rows:
            by_part.setdefault(r["part"], []).append(r["agency"])

        agency_deviations = {
            "total_filings": len(dev_rows),
            "with_extracted_text": sum(1 for r in dev_rows if r["extracted_text"]),
            "filtered_by_since_date": False,
            "filtered_by_since_date_reason": (
                "Agencies publish no filing date for a deviation, so this is an index of "
                "all known filings rather than a delta since the requested date."
            ),
            "parts": {
                part: {
                    "agencies": agencies,
                    "count": len(agencies),
                    "source": {
                        "name": "acquisition.gov RFO deviation guide",
                        "url": "https://www.acquisition.gov/far-overhaul/far-part-deviation-guide",
                        "effective_date": self.meta(f"rfo_part_issuance_{part}") or retrieved[:10],
                        "retrieved_at": retrieved,
                        "note": "Agencies do not publish a filing date; this is the retrieval date.",
                    },
                }
                for part, agencies in sorted(by_part.items(), key=lambda kv: int(kv[0]))
            },
        }

        last_ingest = self.meta("last_ingest_at")
        # None means "unknown": the marker only exists once an ingest has run
        # under code that writes it. Reporting absent-as-False would claim the
        # set is complete when we simply do not know.
        raw_capped = self.meta("fr_query_capped")
        fr_capped = True if raw_capped == "1" else (False if raw_capped == "0" else None)
        return {
            "since_date": since,
            "counts": {
                "federal_register_rules": len(rule_items),
                "ecfr_clause_amendments": len(amended_items),
                "rfo_part_updates": len(rfo_items),
                "agency_deviation_filings": len(dev_rows),
            },
            "federal_register_rules_truncated": fr_capped,
            "federal_register_rules_truncated_reason": (
                "The Federal Register pull hit its page limit; the store holds the most "
                "recent documents only, not every document since since_date."
            )
            if fr_capped is True
            else (
                "Not recorded: this store has not been ingested by a build that tracks "
                "the Federal Register page limit."
                if fr_capped is None
                else None
            ),
            "federal_register_rules": rule_items,
            "ecfr_clause_amendments": amended_items,
            "rfo_part_updates": rfo_items,
            "agency_deviations": agency_deviations,
            "source": {
                "name": "Federal Register / eCFR / acquisition.gov",
                "url": "https://www.federalregister.gov/api/v1/documents.json",
                "effective_date": last_ingest or retrieved[:10],
                "retrieved_at": retrieved,
                "note": "Effective date is the last successful ingest, not the query time.",
            },
        }
