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
import hashlib
import json
import os
import re
import sys
from datetime import date
from pathlib import Path
from typing import Any, Callable

from ..http import FetchError, SourceClient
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
    "historical_text",
    "matrix",
    "rfo",
    "deviations",
    "federal_register",
    "finalize",
)

# These phases must run on every invocation, because each one performs its own
# cheap source probe INSIDE the phase and decides there whether to do the
# expensive work. Skipping them here -- as an earlier version did, by keying
# `_already_done` on a marker the phase itself writes -- made the in-phase
# probes unreachable dead code and the daily refresh a no-op for 4 of 9 phases:
# a new FAR rule published tomorrow would never enter the store.
#
#   freshness         -> one request to titles.json (the eCFR coverage probe)
#   matrix            -> hashes the baseline Smart Matrix page
#   rfo               -> hashes the RFO deviation guide
#   deviations        -> SELECTs only rows still missing extracted text
#   federal_register  -> reads the newest publication date
#
# The marker-keyed phases (versions, clauses, historical_text, finalize) still
# short-circuit via _already_done: they re-run when the eCFR marker advances.
ALWAYS_RUN = frozenset({"freshness", "matrix", "rfo", "deviations", "federal_register"})

# How many times a deviation PDF may fail transiently before the row is given
# up on. Bounded so a systematic soft-200 episode cannot pin the whole batch in
# pending forever, and so a single transient failure does not silently and
# irrecoverably abandon the row (the pending predicate keys on
# extraction_attempted, and --force does not bypass it).
MAX_EXTRACTION_ATTEMPTS = 3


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
        if phase in ("freshness", "versions", "clauses", "historical_text", "finalize"):
            return self.store.meta("ecfr_up_to_date_as_of") or "unknown"
        if phase == "matrix":
            return self.store.meta("matrix_probe") or "unknown"
        if phase in ("rfo", "deviations"):
            return self.store.meta("rfo_guide_probe") or "unknown"
        if phase == "federal_register":
            return self.store.meta("fr_newest_probe") or "unknown"
        return "unknown"

    def _already_done(self, phase: str) -> bool:
        if self.force or phase in ALWAYS_RUN:
            return False
        key = self._freshness_key(phase)
        if key == "unknown":
            return False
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
            recorded = json.loads(row["detail"])
        except (json.JSONDecodeError, TypeError):
            return False
        # A previously-skipped run does not count as having done the work.
        if recorded.get("skipped"):
            return False
        return recorded.get("freshness_key") == key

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
        skipped = bool(detail.get("skipped"))
        # Probe phases decide for themselves after a cheap source read; a skip
        # is a completed run, not a failure, so it is recorded as ok (carrying
        # the probe) and simply reported as skipped.
        detail["freshness_key"] = self._freshness_key(phase)
        detail["skipped"] = skipped
        self._record(phase, "ok", started, detail)
        return {"phase": phase, **detail}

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
                                         source, agency, issue_date, text, source_url, retrieved_at)
                    VALUES (?, ?, ?, ?, 'ecfr', '', ?, '', ?, ?)
                    ON CONFLICT(regulation, clause_id, effective_from, source, agency)
                    DO UPDATE SET effective_to = excluded.effective_to,
                                  issue_date = excluded.issue_date
                    """,
                    (regulation, identifier, row.date, effective_to, row.issue_date or None, url, utcnow()),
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
                # Close any previous open row for this citation first. Without
                # this, re-ingesting at a newer date leaves the old row with
                # effective_to NULL and stacks two "current" rows per section.
                self.conn.execute(
                    """
                    UPDATE section SET effective_to = ?
                    WHERE regulation = ? AND citation = ? AND effective_to IS NULL
                      AND effective_from <> ?
                    """,
                    (on, regulation, sec["citation"], on),
                )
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

    def phase_historical_text(self, client: SourceClient) -> dict[str, Any]:
        """Backfill point-in-time text for historical version spans.

        Without this, an ``as_of_date`` query returned the span's date with an
        EMPTY string for text: worse than a miss, because an agent would report
        "the clause was empty" and ``diff`` would fabricate line changes by
        diffing against "". The eCFR versioner supports arbitrary past dates, so
        we fetch each distinct amendment date once per affected part and fill
        only the spans that are still empty (which makes the phase resumable).

        Text in force during a span is the text on the span's ``effective_from``
        date, so fetching at that date is exactly right.
        """
        ecfr = ecfr_mod.EcfRClient(client)

        dates = [
            row["fetch_on"]
            for row in self.conn.execute(
                """
                SELECT DISTINCT COALESCE(issue_date, effective_from) AS fetch_on FROM version
                WHERE source = 'ecfr' AND (text IS NULL OR text = '')
                ORDER BY fetch_on
                """
            ).fetchall()
        ]
        if not dates:
            return {"skipped": True, "reason": "no historical spans awaiting text"}

        # fetch_on -> [(regulation, clause_id, effective_from), ...]
        pending_by_date: dict[str, list[tuple[str, str, str]]] = {}
        for row in self.conn.execute(
            """
            SELECT regulation, clause_id, effective_from, issue_date FROM version
            WHERE source = 'ecfr' AND (text IS NULL OR text = '')
            """
        ).fetchall():
            # Fetch on the date eCFR actually serves this version, which is
            # issue_date -- the amendment date itself often 404s.
            fetch_on = row["issue_date"] or row["effective_from"]
            pending_by_date.setdefault(fetch_on, []).append(
                (row["regulation"], row["clause_id"], row["effective_from"])
            )

        dates_requested = 0
        spans_filled = 0

        for on in dates:
            pending = pending_by_date.get(on, [])
            if not pending:
                continue
            wanted: dict[tuple[str, str], list[str]] = {}
            for regulation, clause_id, effective_from in pending:
                wanted[(regulation, clause_id)] = [effective_from]

            for regulation, part in CLAUSE_PARTS.items():
                needed = [cid for (reg, cid) in wanted if reg == regulation]
                if not needed:
                    continue
                try:
                    xml_text = ecfr.section_xml(on, regulation, part=part)
                except Exception:
                    # A date eCFR will not serve is left empty rather than
                    # aborting the whole backfill.
                    continue
                dates_requested += 1
                by_citation = {
                    s["citation"]: s["text"]
                    for s in ecfr_mod.parse_section_xml(xml_text, regulation)
                }
                for clause_id in needed:
                    text = by_citation.get(clause_id)
                    if not text:
                        continue
                    effective_from = wanted[(regulation, clause_id)][0]
                    cur = self.conn.execute(
                        """
                        UPDATE version SET text = ?, retrieved_at = ?
                        WHERE regulation = ? AND clause_id = ? AND effective_from = ?
                          AND source = 'ecfr' AND (text IS NULL OR text = '')
                        """,
                        (text, utcnow(), regulation, clause_id, effective_from),
                    )
                    spans_filled += cur.rowcount
                    wanted.pop((regulation, clause_id), None)
            self.conn.commit()

        spans_still_missing = self.conn.execute(
            "SELECT COUNT(*) c FROM version WHERE source='ecfr' AND (text IS NULL OR text='')"
        ).fetchone()["c"]

        set_meta(self.conn, "historical_text_filled_at", utcnow())
        return {
            "dates_pending": len(dates),
            "dates_requested": dates_requested,
            "spans_filled": spans_filled,
            "spans_still_missing": spans_still_missing,
        }

    def phase_matrix(self, client: SourceClient) -> dict[str, Any]:
        # Probe: one request to the baseline page. Only if it changed do we pay
        # for the ~60 filtered slices.
        baseline = client.get_text(matrix_mod.MATRIX_URL)
        probe = hashlib.sha256(baseline.encode("utf-8")).hexdigest()
        if not self.force and self.store.meta("matrix_probe") == probe:
            return {"skipped": True, "reason": "smart matrix unchanged since last run"}

        rows, filters = matrix_mod.fetch_matrix(client, baseline_html=baseline)
        if not rows:
            # Never wipe the table on an empty parse: acquisition.gov markup
            # changing must degrade to the existing data, not to an
            # authoritative-looking empty result set.
            return {
                "skipped": True,
                "reason": "parsed 0 rows; refusing to replace existing matrix data",
            }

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
        set_meta(self.conn, "matrix_probe", probe)
        set_meta(self.conn, "matrix_filters", json.dumps([f.label for f in filters]))
        return {
            "rows_written": len(rows),
            "contract_types": len(filters),
            "baseline_rows": sum(1 for r in rows if r.contract_type is None),
        }

    def phase_rfo(self, client: SourceClient) -> dict[str, Any]:
        # Probe: one request to the deviation guide. Part pages are ~3 MB each,
        # so we only walk all 51 when the guide actually changed.
        guide_html = client.get_text(rfo_mod.GUIDE_URL)
        probe = hashlib.sha256(guide_html.encode("utf-8")).hexdigest()
        if not self.force and self.store.meta("rfo_guide_probe") == probe:
            return {"skipped": True, "reason": "RFO deviation guide unchanged since last run"}

        parts = rfo_mod.parse_guide(guide_html)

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
                self._record_agency_deviation(
                    agency=deviations_mod.normalise_agency(agency),
                    agency_code=deviations_mod.agency_code(agency),
                    part=part.part,
                    pdf_url=pdf,
                )

        # Part pages carry the overhauled text; record reservations.
        part_client = rfo_mod.RfoClient(client)
        for part in parts:
            try:
                clauses = part_client.part_page(part.part)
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
                    VALUES (?, ?, ?, NULL, 'rfo_model_deviation', '', ?, ?, ?)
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
        set_meta(self.conn, "rfo_guide_probe", probe)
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
            SELECT regulation, agency, agency_code, part, pdf_url FROM agency_deviation
            WHERE extraction_attempted = 0
            ORDER BY part, agency
            """
        ).fetchall()

        # Recovery lever: rows that exhausted their bounded retries, or hit a
        # dead link, are excluded by the predicate above, so without this an
        # operator had no in-product way back after a rate-limit storm or a CDN
        # outage healed.
        #
        # `extracted_text IS NULL` (not `IS NULL OR = ''`) is deliberate: a
        # successful image-only extraction writes the empty STRING, while a
        # failure leaves NULL. Adding `OR = ''` would additionally re-download
        # every image-only PDF on each --force run, undoing the earlier "stop
        # retrying PDFs that yield no text" fix. The two predicates differ ONLY
        # on image-only rows: dead links are NULL, so they are re-requested
        # either way -- which is intended, since a dead link may since have been
        # corrected and --force is the operator explicitly asking to retry
        # failures.
        recovered = 0
        if self.force:
            recovered = self.conn.execute(
                """
                UPDATE agency_deviation
                SET extraction_attempted = 0, extraction_attempts = 0, retrieved_at = ?
                WHERE extraction_attempted = 1 AND extracted_text IS NULL
                """,
                (utcnow(),),
            ).rowcount
            self.conn.commit()
            if recovered:
                rows = self.conn.execute(
                    """
                    SELECT regulation, agency, agency_code, part, pdf_url FROM agency_deviation
                    WHERE extraction_attempted = 0
                    ORDER BY part, agency
                    """
                ).fetchall()

        extracted = 0
        no_text = 0
        failed_permanent = 0
        failed_transient = 0
        failed_unparseable = 0

        if not rows:
            # Nothing pending: report as skipped so a no-op refresh reads as one
            # rather than as work performed. Keys match the completed-run shape
            # so consumers of ingest_run.detail never hit a KeyError.
            return {
                "skipped": True,
                "reason": "no deviation PDFs awaiting extraction",
                "attempted": 0,
                "extracted": 0,
                "no_text": 0,
                "failed": 0,
                "failed_permanent_4xx": 0,
                "failed_transient": 0,
                "failed_unparseable": 0,
                "recovered_by_force": recovered,
            }

        for row in rows:
            try:
                result = deviations_mod.fetch_deviation(
                    client, row["agency"], row["part"], row["pdf_url"]
                )
            except FetchError as exc:
                # Branch on the status CODE, not the message: matching
                # "HTTP 4" swept up 429 (rate-limited, retryable) and would
                # permanently abandon those rows during a rate-limit storm.
                if exc.is_permanent_client_error:
                    self._mark_attempted(row)
                    failed_permanent += 1
                else:
                    self._record_transient_failure(row)
                    failed_transient += 1
                continue
            except deviations_mod.NonPdfPayload:
                # 200 with an interstitial/empty body: the document never
                # arrived, so keep retrying -- but only a bounded number of
                # times, or a systematic soft-200 episode would pin the whole
                # batch in pending forever.
                self._record_transient_failure(row)
                failed_transient += 1
                continue
            except Exception:
                # A genuine parse failure on bytes that ARE a PDF (or a code
                # bug). Bounded retry, same as above: the first failure must
                # not silently and irrecoverably abandon the row.
                self._record_transient_failure(row)
                failed_unparseable += 1
                continue

            # Mark attempted unconditionally: an image-only PDF yields "" and
            # must not be re-downloaded on every refresh while being reported
            # as progress.
            self.conn.execute(
                """
                UPDATE agency_deviation
                SET extracted_text = ?, extraction_attempted = 1, extraction_attempts = 0,
                    retrieved_at = ?
                WHERE regulation = ? AND agency = ? AND part = ?
                """,
                (result.text, utcnow(), row["regulation"], row["agency"], row["part"]),
            )
            if result.text.strip():
                extracted += 1
            else:
                no_text += 1
            if (extracted + no_text) % 25 == 0:
                self.conn.commit()

        self.conn.commit()
        return {
            "attempted": len(rows),
            "extracted": extracted,
            "no_text": no_text,
            "failed": failed_permanent + failed_transient + failed_unparseable,
            "failed_permanent_4xx": failed_permanent,
            "failed_transient": failed_transient,
            "failed_unparseable": failed_unparseable,
            "recovered_by_force": recovered,
        }

    def _record_agency_deviation(
        self, *, agency: str, agency_code: str | None, part: str, pdf_url: str
    ) -> None:
        """Upsert an agency deviation filing.

        A changed ``pdf_url`` is a NEW document, so the attempt bookkeeping AND
        the previously extracted text are reset. Without that, a row that 404'd
        at an old path would stay ``extraction_attempted = 1`` forever and the
        agency's deviation at the corrected URL would never be fetched -- and
        worse, the OLD document's text would keep being served under the NEW
        url, permanently misattributed.
        """
        self.conn.execute(
            """
            INSERT INTO agency_deviation (agency, agency_code, part, regulation,
                                          pdf_url, extracted_text, retrieved_at)
            VALUES (?, ?, ?, 'FAR', ?, NULL, ?)
            ON CONFLICT(regulation, agency, part) DO UPDATE SET
                pdf_url = excluded.pdf_url,
                extracted_text = CASE
                    WHEN agency_deviation.pdf_url <> excluded.pdf_url THEN NULL
                    ELSE agency_deviation.extracted_text END,
                extraction_attempted = CASE
                    WHEN agency_deviation.pdf_url <> excluded.pdf_url THEN 0
                    ELSE agency_deviation.extraction_attempted END,
                extraction_attempts = CASE
                    WHEN agency_deviation.pdf_url <> excluded.pdf_url THEN 0
                    ELSE agency_deviation.extraction_attempts END
            """,
            (agency, agency_code, part, pdf_url, utcnow()),
        )

    def _mark_attempted(self, row: Any) -> None:
        """Give up on a row whose failure cannot heal (a dead link)."""
        self.conn.execute(
            """
            UPDATE agency_deviation SET extraction_attempted = 1, retrieved_at = ?
            WHERE regulation = ? AND agency = ? AND part = ?
            """,
            (utcnow(), row["regulation"], row["agency"], row["part"]),
        )

    def _record_transient_failure(self, row: Any) -> None:
        """Count a retryable failure; give up only at the attempt limit.

        Without a bound this would retry forever; with an immediate
        ``attempted = 1`` it would silently and irrecoverably abandon a row on
        its first transient failure. `--force` does not bypass the pending
        predicate, so a premature mark is unrecoverable in-product.
        """
        self.conn.execute(
            """
            UPDATE agency_deviation
            SET extraction_attempts = extraction_attempts + 1, retrieved_at = ?
            WHERE regulation = ? AND agency = ? AND part = ?
            """,
            (utcnow(), row["regulation"], row["agency"], row["part"]),
        )
        attempts = self.conn.execute(
            """
            SELECT extraction_attempts AS n FROM agency_deviation
            WHERE regulation = ? AND agency = ? AND part = ?
            """,
            (row["regulation"], row["agency"], row["part"]),
        ).fetchone()["n"]
        if attempts is not None and attempts >= MAX_EXTRACTION_ATTEMPTS:
            self._mark_attempted(row)

    def phase_federal_register(self, client: SourceClient) -> dict[str, Any]:
        # Probe: the newest publication date from page 1 (one request). If it
        # has not moved, the ~10-page pull is skipped.
        probe_payload = client.get_json(
            f"{fr_mod.BASE}/documents.json",
            params=[
                ("per_page", "1"),
                ("order", "newest"),
                ("conditions[agencies][]", fr_mod.FAR_AGENCIES[0]),
                ("fields[]", "publication_date"),
            ],
        )
        results = probe_payload.get("results") or []
        newest = results[0].get("publication_date") if results else None
        if not newest:
            return {"skipped": True, "reason": "Federal Register returned no documents"}
        if not self.force and self.store.meta("fr_newest_probe") == newest:
            return {"skipped": True, "reason": "no new Federal Register documents since last run"}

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
        set_meta(self.conn, "fr_newest_probe", newest)
        set_meta(self.conn, "fr_query_capped", "1" if fr.last_query_capped else "0")
        return {
            "documents_seen": len(rules),
            "written": written,
            "query_capped_by_page_limit": fr.last_query_capped,
        }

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
            ("historical_text", self.phase_historical_text),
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
