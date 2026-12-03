"""Ingest runner: resumable phased refresh of the local store.

Phases run in dependency order and each one checkpoints into ``ingest_run``.
A phase already recorded as ``ok`` for the current source freshness key is
skipped, so an interrupted daily refresh resumes where it stopped instead of
re-fetching everything. ``--force`` re-runs regardless.

    far-mcp-ingest                 # everything (skips completed phases)
    far-mcp-ingest --phase matrix  # one phase
    far-mcp-ingest --force         # ignore checkpoints

Change logging: each phase writes its counts into ``ingest_run.detail`` as
JSON, and ``meta`` records the source freshness markers, so ``whats_new`` and
the README's freshness section read from measured state rather than claims.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import date
from pathlib import Path
from typing import Any, Callable

from ..http import SourceClient
from ..provenance import utcnow
from ..schema import connect, rebuild_search_index, set_meta
from ..store import Store
from . import deviations as deviations_mod
from . import ecfr as ecfr_mod
from . import federal_register as fr_mod
from . import matrix as matrix_mod
from . import rfo as rfo_mod

# Same default as far_mcp.server, resolved independently to avoid importing the
# MCP server (and its SDK dependency) from the ingest entry point.
DEFAULT_DB = Path(os.environ.get("FAR_MCP_DB", "data/far-mcp.db"))

# A clause citation carries a second dash: 52.204-26, 252.204-7012.
# Sections like 52.101 or 9.104-1 do not (9.104-1 is a section number with a
# sub-number, so we key clause-ness off being in Part 52 / Part 252 subpart .2).
_CLAUSE_ID_RE = re.compile(r"^\d{1,3}\.\d{1,3}-\d+$")

# Parts that hold the text of clauses.
CLAUSE_PARTS = {"FAR": "52", "DFARS": "252"}

PHASES = (
    "freshness",
    "versions",
    "clauses",
    "matrix",
    "rfo",
    "deviations",
    "federal_register",
    "finalize",
)


class Runner:
    def __init__(self, db_path: str, force: bool = False, pause: float = 0.15) -> None:
        self.db_path = db_path
        self.force = force
        self.pause = pause
        self.conn = connect(db_path)
        self.store = Store(self.conn)

    # ------------------------------------------------------------------
    # checkpointing
    # ------------------------------------------------------------------
    def _freshness_key(self, phase: str) -> str:
        if phase in ("freshness", "versions", "clauses", "finalize"):
            return self.store.meta("ecfr_up_to_date_as_of") or "unknown"
        if phase == "matrix":
            return self.store.meta("matrix_effective_date") or "unknown"
        if phase in ("rfo", "deviations"):
            return self.store.meta("rfo_guide_retrieved_at") or "unknown"
        if phase == "federal_register":
            return self.store.meta("last_fr_run") or "unknown"
        return "unknown"

    def _already_done(self, phase: str) -> bool:
        if self.force:
            return False
        key = self._freshness_key(phase)
        row = self.conn.execute(
            """
            SELECT detail FROM ingest_run
            WHERE kind = ? AND status = 'ok'
            ORDER BY id DESC LIMIT 1
            """,
            (phase,),
        ).fetchone()
        if not row or not row["detail"]:
            return False
        try:
            return json.loads(row["detail"]).get("freshness_key") == key and key != "unknown"
        except (json.JSONDecodeError, TypeError):
            return False

    def _record(self, phase: str, status: str, started: str, detail: dict[str, Any]) -> None:
        self.conn.execute(
            """
            INSERT INTO ingest_run (kind, status, started_at, finished_at, detail)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                phase,
                status,
                started,
                utcnow() if status != "running" else None,
                json.dumps(detail, default=str),
            ),
        )
        self.conn.commit()

    def run_phase(self, phase: str, fn: Callable[[SourceClient], dict[str, Any]]) -> dict[str, Any]:
        if self._already_done(phase):
            return {"phase": phase, "skipped": True, "reason": "already complete for current freshness"}

        started = utcnow()
        self._record(phase, "running", started, {})
        try:
            with SourceClient(pause=self.pause) as client:
                detail = fn(client)
        except Exception as exc:
            self._record(phase, "failed", started, {"error": str(exc)})
            raise

        detail = dict(detail)
        detail["freshness_key"] = self._freshness_key(phase)
        self._record(phase, "ok", started, detail)
        return {"phase": phase, "skipped": False, **detail}

    # ------------------------------------------------------------------
    # phases
    # ------------------------------------------------------------------
    def phase_freshness(self, client: SourceClient) -> dict[str, Any]:
        info = ecfr_mod.EcfRClient(client).title_info()
        set_meta(self.conn, "ecfr_up_to_date_as_of", info.up_to_date_as_of)
        set_meta(self.conn, "ecfr_latest_amendment_date", info.latest_amendment_date)
        set_meta(self.conn, "ecfr_latest_issue_date", info.latest_issue_date)
        return {
            "up_to_date_as_of": info.up_to_date_as_of,
            "latest_amendment_date": info.latest_amendment_date,
        }

    def phase_versions(self, client: SourceClient) -> dict[str, Any]:
        spans = ecfr_mod.EcfRClient(client).versions()
        built = self._store_version_spans(spans)
        return {"source_records": len(spans), "spans_written": built}

    def _store_version_spans(self, spans: list[ecfr_mod.VersionSpan]) -> int:
        """Turn the flat versions feed into effective-dated spans.

        The feed gives one row per amendment of an identifier. Grouping by
        identifier and ordering by date yields spans where each row's
        ``effective_to`` is the next row's date (NULL for the latest).
        """
        by_identifier: dict[str, list[ecfr_mod.VersionSpan]] = {}
        for s in spans:
            if not s.date:
                continue
            by_identifier.setdefault(s.identifier, []).append(s)

        count = 0
        for identifier, rows in by_identifier.items():
            # Only sections become clause/version rows; parts and subparts are
            # captured as sections in the clauses phase.
            if not _CLAUSE_ID_RE.match(identifier):
                continue
            rows.sort(key=lambda r: r.date)
            regulation = self._regulation_for_identifier(identifier)
            if regulation is None:
                continue
            for idx, row in enumerate(rows):
                effective_to = rows[idx + 1].date if idx + 1 < len(rows) else None
                if effective_to == row.date:
                    continue
                clause_date = self._clause_date_from_name(row.name)
                url = ecfr_mod.ecfr_section_url(regulation, identifier)
                self.conn.execute(
                    """
                    INSERT INTO clause (regulation, id, title, clause_date, type,
                                        prescribed_at, alternates, source_url, retrieved_at)
                    VALUES (?, ?, ?, ?, NULL, NULL, '[]', ?, ?)
                    ON CONFLICT(regulation, id) DO UPDATE SET
                        title = excluded.title,
                        clause_date = COALESCE(excluded.clause_date, clause.clause_date),
                        source_url = excluded.source_url
                    """,
                    (
                        regulation,
                        identifier,
                        row.name.replace(f"{identifier} ", "", 1) if row.name else identifier,
                        clause_date,
                        url,
                        utcnow(),
                    ),
                )
                self.conn.execute(
                    """
                    INSERT INTO version (regulation, clause_id, effective_from, effective_to,
                                         source, agency, text, source_url, retrieved_at)
                    VALUES (?, ?, ?, ?, 'ecfr', NULL, '', ?, ?)
                    ON CONFLICT(regulation, clause_id, effective_from, source, agency)
                    DO UPDATE SET effective_to = excluded.effective_to
                    """,
                    (regulation, identifier, row.date, effective_to, url, utcnow()),
                )
                count += 1
        self.conn.commit()
        return count

    @staticmethod
    def _regulation_for_identifier(identifier: str) -> str | None:
        if identifier.startswith("52."):
            return "FAR"
        if identifier.startswith("252."):
            return "DFARS"
        return None

    @staticmethod
    def _clause_date_from_name(name: str) -> str | None:
        m = re.search(r"\(([A-Z]{3})\s+(\d{4})\)\s*$", name or "")
        return f"{m.group(1)} {m.group(2)}" if m else None

    def phase_clauses(self, client: SourceClient) -> dict[str, Any]:
        """Fetch every FAR and DFARS part and load sections plus clause records.

        Part-by-part because the ``full`` endpoint ignores a bare ``chapter``
        filter. Progress is resumable at part level: a part whose sections are
        already stored for this as-of date is skipped, so an interrupted run
        continues rather than restarting all ~300 requests.
        """
        ecfr = ecfr_mod.EcfRClient(client)
        info = ecfr.title_info()
        on = info.up_to_date_as_of or date.today().isoformat()

        plan: list[tuple[str, str]] = []
        for regulation, chapter in ecfr_mod.CHAPTERS.items():
            for part in ecfr.parts_for_chapter(on, chapter):
                plan.append((regulation, part))

        sections_written = 0
        clauses_written = 0
        parts_fetched = 0
        parts_skipped = 0

        for regulation, part in plan:
            already = self.conn.execute(
                "SELECT COUNT(*) c FROM section WHERE path LIKE ? AND effective_from = ?",
                (f"%/part-{part}", on),
            ).fetchone()["c"]
            if already:
                parts_skipped += 1
                continue

            xml_text = ecfr.section_xml(on, regulation, part=part)
            parsed = ecfr_mod.parse_section_xml(xml_text, regulation)
            if not parsed:
                # Reserved or absent parts legitimately return nothing.
                parts_fetched += 1
                continue

            path = f"title-48/chapter-{ecfr_mod.CHAPTERS[regulation]}/part-{part}"
            for sec in parsed:
                url = ecfr_mod.ecfr_section_url(regulation, sec["citation"])
                self.conn.execute(
                    """
                    INSERT INTO section (regulation, citation, level, path, heading, text,
                                         effective_from, effective_to, source_url, retrieved_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)
                    ON CONFLICT(regulation, citation, effective_from) DO UPDATE SET
                        heading = excluded.heading, text = excluded.text,
                        source_url = excluded.source_url
                    """,
                    (
                        regulation,
                        sec["citation"],
                        sec["level"],
                        path,
                        sec["heading"],
                        sec["text"],
                        on,
                        url,
                        utcnow(),
                    ),
                )
                sections_written += 1

                # Only Part 52 / Part 252 carry clause text.
                if part not in CLAUSE_PARTS.values() or not _CLAUSE_ID_RE.match(sec["citation"]):
                    continue

                fields = ecfr_mod.extract_clause_fields(
                    sec["text"], sec["heading"], sec["clause_date"]
                )
                self.conn.execute(
                    """
                    INSERT INTO clause (regulation, id, title, clause_date, type,
                                        prescribed_at, alternates, source_url, retrieved_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(regulation, id) DO UPDATE SET
                        title = excluded.title,
                        clause_date = COALESCE(excluded.clause_date, clause.clause_date),
                        type = COALESCE(excluded.type, clause.type),
                        prescribed_at = COALESCE(excluded.prescribed_at, clause.prescribed_at),
                        source_url = excluded.source_url
                    """,
                    (
                        regulation,
                        sec["citation"],
                        sec.get("clause_title") or sec["heading"],
                        sec["clause_date"],
                        fields["type"],
                        fields["prescribed_at"],
                        fields["alternates"],
                        url,
                        utcnow(),
                    ),
                )
                # Fill the text of the span currently in force.
                self.conn.execute(
                    """
                    UPDATE version SET text = ?, retrieved_at = ?
                    WHERE regulation = ? AND clause_id = ? AND source = 'ecfr'
                      AND effective_to IS NULL AND text = ''
                    """,
                    (sec["text"], utcnow(), regulation, sec["citation"]),
                )
                clauses_written += 1

            parts_fetched += 1
            self.conn.commit()

        self.conn.commit()
        set_meta(self.conn, "clauses_ingested_at", utcnow())
        return {
            "as_of": on,
            "parts_planned": len(plan),
            "parts_fetched": parts_fetched,
            "parts_skipped_resumed": parts_skipped,
            "sections_written": sections_written,
            "clauses_written": clauses_written,
        }

    def phase_matrix(self, client: SourceClient) -> dict[str, Any]:
        rows, filters = matrix_mod.fetch_matrix(client)
        self.conn.execute("DELETE FROM matrix_entry")
        for row in rows:
            self.conn.execute(
                """
                INSERT INTO matrix_entry (regulation, clause_id, alternate, effective_date,
                                          prescribed_at, kind, contract_type, applicability, source_url)
                VALUES ('FAR', ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(regulation, clause_id, alternate, contract_type, applicability)
                DO UPDATE SET effective_date = excluded.effective_date,
                              prescribed_at = excluded.prescribed_at,
                              kind = excluded.kind,
                              source_url = excluded.source_url
                """,
                (
                    row.clause_id,
                    row.alternate,
                    row.effective_date,
                    row.prescribed_at,
                    row.kind,
                    row.contract_type,
                    row.applicability,
                    row.source_url,
                ),
            )
        self.conn.commit()
        # Matrix rows carry their own "Sep 2023"-style date; record the fetch
        # date separately so freshness reporting is honest about it.
        set_meta(self.conn, "matrix_effective_date", date.today().isoformat())
        set_meta(self.conn, "matrix_filters", json.dumps([f.label for f in filters]))
        return {
            "rows_written": len(rows),
            "contract_types": len(filters),
            "baseline_rows": sum(1 for r in rows if r.contract_type is None),
        }

    def phase_rfo(self, client: SourceClient) -> dict[str, Any]:
        rfo = rfo_mod.RfoClient(client)
        parts = rfo.guide()

        parts_written = 0
        clauses_written = 0
        reserved_count = 0

        for part in parts:
            self.conn.execute(
                """
                INSERT INTO rfo_part (regulation, part, title, issuance_date, updated_on,
                                      source_url, retrieved_at)
                VALUES ('FAR', ?, ?, ?, ?, ?, ?)
                ON CONFLICT(regulation, part) DO UPDATE SET
                    title = excluded.title,
                    issuance_date = excluded.issuance_date,
                    updated_on = excluded.updated_on,
                    source_url = excluded.source_url
                """,
                (
                    part.part,
                    part.title,
                    part.issuance_date,
                    part.updated_on,
                    part.source_url,
                    utcnow(),
                ),
            )
            if part.issuance_date:
                set_meta(self.conn, f"rfo_part_issuance_{part.part}", part.issuance_date)
            parts_written += 1

            for agency, pdf in part.deviations:
                self.conn.execute(
                    """
                    INSERT INTO agency_deviation (agency, agency_code, part, regulation,
                                                  pdf_url, retrieved_at)
                    VALUES (?, ?, ?, 'FAR', ?, ?)
                    ON CONFLICT(regulation, agency, part) DO UPDATE SET pdf_url = excluded.pdf_url
                    """,
                    (
                        deviations_mod.normalise_agency(agency),
                        deviations_mod.agency_code(agency),
                        part.part,
                        pdf,
                        utcnow(),
                    ),
                )

        # Part pages carry the overhauled text; record reservations.
        for part in parts:
            try:
                clauses = rfo.part_page(part.part)
            except Exception:  # a missing page must not abort the whole phase
                continue
            for clause in clauses:
                if clause.reserved:
                    reserved_count += 1
                clauses_written += 1
                # The RFO model text has no clause-level date (it prints a
                # '(Deviation Date)' placeholder), so the part issuance date is
                # the earliest defensible effective_from.
                effective_from = part.issuance_date or date.today().isoformat()
                self.conn.execute(
                    """
                    INSERT INTO version (regulation, clause_id, effective_from, effective_to,
                                         source, agency, text, source_url, retrieved_at)
                    VALUES (?, ?, ?, NULL, 'rfo_model_deviation', NULL, ?, ?, ?)
                    ON CONFLICT(regulation, clause_id, effective_from, source, agency)
                    DO UPDATE SET text = excluded.text, source_url = excluded.source_url
                    """,
                    (
                        clause.regulation,
                        clause.citation,
                        effective_from,
                        clause.text,
                        clause.source_url,
                        utcnow(),
                    ),
                )

        set_meta(self.conn, "rfo_guide_retrieved_at", utcnow())
        self.conn.commit()
        return {
            "parts_written": parts_written,
            "clauses_seen": clauses_written,
            "reserved_clauses": reserved_count,
            "agency_deviation_links": sum(len(p.deviations) for p in parts),
        }

    def phase_deviations(self, client: SourceClient) -> dict[str, Any]:
        rows = self.conn.execute(
            """
            SELECT agency, agency_code, part, pdf_url FROM agency_deviation
            WHERE extracted_text IS NULL OR extracted_text = ''
            ORDER BY part, agency
            """
        ).fetchall()

        extracted = 0
        failed = 0
        for row in rows:
            try:
                result = deviations_mod.fetch_deviation(
                    client, row["agency"], row["part"], row["pdf_url"]
                )
            except Exception:
                failed += 1
                continue
            self.conn.execute(
                """
                UPDATE agency_deviation
                SET extracted_text = ?, retrieved_at = ?
                WHERE regulation = 'FAR' AND agency = ? AND part = ?
                """,
                (result.text, utcnow(), row["agency"], row["part"]),
            )
            extracted += 1
            if extracted % 25 == 0:
                self.conn.commit()

        self.conn.commit()
        return {"attempted": len(rows), "extracted": extracted, "failed": failed}

    def phase_federal_register(self, client: SourceClient) -> dict[str, Any]:
        fr = fr_mod.FederalRegisterClient(client)
        rules = fr.rules_for_agencies()

        written = 0
        for rule in rules:
            if not rule.document_number:
                continue
            self.conn.execute(
                """
                INSERT INTO rule (document_number, far_case, title, type, publication_date,
                                  effective_on, citation, docket_ids, regulation_id_number,
                                  cfr_parts, pdf_url, raw_text_url, html_url, retrieved_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(document_number) DO UPDATE SET
                    far_case = excluded.far_case,
                    title = excluded.title,
                    type = excluded.type,
                    publication_date = excluded.publication_date,
                    effective_on = excluded.effective_on,
                    citation = excluded.citation,
                    docket_ids = excluded.docket_ids,
                    regulation_id_number = excluded.regulation_id_number,
                    cfr_parts = excluded.cfr_parts,
                    pdf_url = excluded.pdf_url
                """,
                (
                    rule.document_number,
                    rule.far_case,
                    rule.title,
                    rule.type,
                    rule.publication_date,
                    rule.effective_on,
                    rule.citation,
                    json.dumps(rule.docket_ids),
                    rule.regulation_id_number,
                    json.dumps(rule.cfr_parts),
                    rule.pdf_url,
                    rule.raw_text_url,
                    rule.html_url,
                    utcnow(),
                ),
            )
            written += 1

        self.conn.commit()
        set_meta(self.conn, "last_fr_run", utcnow())
        return {"documents_seen": len(rules), "written": written}

    def phase_finalize(self, client: SourceClient) -> dict[str, Any]:
        indexed = rebuild_search_index(self.conn)
        set_meta(self.conn, "last_ingest_at", utcnow())
        self.conn.commit()
        freshness = self.store.source_freshness()
        return {"indexed_documents": indexed, **freshness}

    # ------------------------------------------------------------------
    def run(self, only: str | None = None) -> list[dict[str, Any]]:
        plan: list[tuple[str, Callable[[SourceClient], dict[str, Any]]]] = [
            ("freshness", self.phase_freshness),
            ("versions", self.phase_versions),
            ("clauses", self.phase_clauses),
            ("matrix", self.phase_matrix),
            ("rfo", self.phase_rfo),
            ("deviations", self.phase_deviations),
            ("federal_register", self.phase_federal_register),
            ("finalize", self.phase_finalize),
        ]
        if only:
            if only not in PHASES:
                raise SystemExit(f"unknown phase {only!r}; choose from {', '.join(PHASES)}")
            plan = [(name, fn) for name, fn in plan if name == only]

        results = []
        for name, fn in plan:
            print(f"[ingest] {name} ...", flush=True)
            try:
                outcome = self.run_phase(name, fn)
            except Exception as exc:
                print(f"[ingest] {name} FAILED: {exc}", file=sys.stderr, flush=True)
                raise SystemExit(1) from exc
            results.append(outcome)
            state = "skipped" if outcome.get("skipped") else "ok"
            print(f"[ingest] {name} {state}: {json.dumps({k: v for k, v in outcome.items() if k != 'phase'}, default=str)}", flush=True)
        return results


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Ingest official FAR/DFARS sources into the local store.")
    parser.add_argument("--db", default=str(DEFAULT_DB), help="path to the SQLite store")
    parser.add_argument("--phase", choices=list(PHASES), help="run a single phase")
    parser.add_argument("--force", action="store_true", help="ignore phase checkpoints")
    parser.add_argument("--pause", type=float, default=0.15, help="seconds between source requests")
    args = parser.parse_args(argv)

    runner = Runner(args.db, force=args.force, pause=args.pause)
    runner.run(only=args.phase)


if __name__ == "__main__":
    main()
