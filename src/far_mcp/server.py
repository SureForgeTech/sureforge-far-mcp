"""far-mcp server: 8 tools over the local regulation store.

Guarantees enforced here rather than promised in prose:

* Every tool result passes :func:`far_mcp.provenance.require_source` before it
  is returned. A result without a source URL and effective date raises instead
  of being returned, so "never answer from memory" cannot be violated.
* ``as_of_date`` past the eCFR coverage marker is rejected rather than silently
  answered with newer text.
* ``applicable_clauses(value=...)`` reports the parameter as unapplied instead
  of inventing a dollar threshold no official source publishes.
* Plain-English summaries are returned only when a human authored them, always
  under ``summary_kind: "plain_english_summary"`` with
  ``summary_is_not_legal_text: true``.

Run:  far-mcp            (stdio transport)
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer

from . import __version__
from .citations import clause_citation
from .provenance import require_source, require_sources_for
from .schema import connect
from .store import Store

DEFAULT_DB = Path(os.environ.get("FAR_MCP_DB", "data/far-mcp.db"))

server = MCPServer(
    name="far-mcp",
    version=__version__,
    description=(
        "US federal acquisition regulations with dated, cited access to FAR and "
        "DFARS text and Revolutionary FAR Overhaul deviations. Every result "
        "carries its source URL and effective date."
    ),
    instructions=(
        "Every tool result includes a `source` block with the origin URL and the "
        "date the cited text was in force. Quote those when answering. "
        "Summaries labelled plain_english_summary are not legal text. "
        "This server is not legal advice."
    ),
)

_store: Store | None = None


def get_store() -> Store:
    """Open (and memoise) the store, creating the schema on first use."""
    global _store
    if _store is None:
        DEFAULT_DB.parent.mkdir(parents=True, exist_ok=True)
        _store = Store(connect(str(DEFAULT_DB)))
        # Fail on an empty store rather than fabricating freshness dates.
        _store.assert_ingested()
    return _store


def _regulation(value: str | None, default: str = "FAR") -> str:
    if not value:
        return default
    normalised = value.strip().upper()
    if normalised not in ("FAR", "DFARS"):
        raise ValueError(f"regulation must be FAR or DFARS, got {value!r}")
    return normalised


def _finish(payload: dict[str, Any]) -> dict[str, Any]:
    """Final gate: refuse to return anything without provenance.

    The envelope must be sourced, AND every entry of EVERY flat list of records
    must carry its own source -- a list of hits can span different effective
    dates, so inheriting the envelope's date would misdate individual rows.
    Checking only the literal ``results`` key would miss whats_new's
    federal_register_rules / ecfr_clause_amendments / rfo_part_updates lists.
    """
    require_source(payload)
    for value in payload.values():
        if (
            isinstance(value, list)
            and value
            and all(isinstance(item, dict) for item in value)
        ):
            require_sources_for(value)
    return payload


# ----------------------------------------------------------------------
# Tools
# ----------------------------------------------------------------------
@server.tool(
    description=(
        "Return one clause's text as of an optional date, with source URL and "
        "effective date. Set include_deviations=true to also return the RFO "
        "model deviation text and any agency deviation filings for its part."
    )
)
def get_clause(
    id: str,
    as_of_date: str | None = None,
    include_deviations: bool = False,
    regulation: str = "FAR",
) -> dict[str, Any]:
    """Look up FAR/DFARS clause `id` (e.g. '52.204-26' or '252.204-7012')."""
    return _finish(
        get_store().get_clause(
            clause_id=id,
            regulation=_regulation(regulation),
            as_of_date=as_of_date,
            include_deviations=include_deviations,
        )
    )


@server.tool(
    description=(
        "Keyword search across FAR and DFARS clause and section text. Results "
        "are date-stamped and individually sourced. Note: this is a keyword "
        "index; vector search is not enabled in this build."
    )
)
def search(
    query: str,
    regulation: str | None = None,
    part: str | None = None,
    as_of_date: str | None = None,
    limit: int = 10,
) -> dict[str, Any]:
    """Search regulation text. `regulation` is FAR|DFARS; `part` e.g. '52'."""
    return _finish(
        get_store().search(
            query=query,
            regulation=_regulation(regulation) if regulation else None,
            part=part,
            as_of_date=as_of_date,
            limit=limit,
        )
    )


@server.tool(
    description=(
        "Return a full section by citation, e.g. get_section('9.104-1'). Use "
        "get_clause for Part 52/252 clauses; use this for substantive sections."
    )
)
def get_section(citation: str, regulation: str = "FAR") -> dict[str, Any]:
    """Look up a section such as '9.104-1' or '4.2105'."""
    return _finish(get_store().get_section(citation=citation, regulation=_regulation(regulation)))


@server.tool(
    description=(
        "List the representations and certifications set (the FAR 52.204-8 / "
        "52.212-3 family). Each entry may carry a plain-English summary and a "
        "note on what an answer commits you to. Summaries are always labelled "
        "plain_english_summary and are never regulation text; entries without "
        "an authored summary return summary=null rather than invented prose."
    )
)
def list_reps_certs(regulation: str = "FAR") -> dict[str, Any]:
    """Enumerate FAR representations & certifications clauses."""
    return _finish(get_store().list_reps_certs(regulation=_regulation(regulation)))


@server.tool(
    description=(
        "Clauses applicable to a contract type, from the official Smart Matrix. "
        "`contract_type` uses the matrix's own labels (FP SUP, CR SUP, FP R&D, "
        "CR R&D, FP SVC, CR SVC, FP CON, CR CON, T&M LH, LMV, COM SVC, DDR, "
        "A&E, FAC, IND DEL, TRN, SAP, UTL SVC, FSS, STOCK, LEASE) with "
        "applicability R|required, A|allowed, O|optional. "
        "`value`, `commercial` and `agency` are accepted for compatibility but "
        "are NOT applied: no official source publishes dollar thresholds, a "
        "commercial flag, or agency rows. The response reports each under "
        "unsupported_parameters with the reason."
    )
)
def applicable_clauses(
    contract_type: str,
    value: float | None = None,
    commercial: bool | None = None,
    agency: str | None = None,
) -> dict[str, Any]:
    """Applicable clauses for a contract type (thresholds are not available)."""
    return _finish(
        get_store().applicable_clauses(
            contract_type=contract_type, value=value, commercial=commercial, agency=agency
        )
    )


@server.tool(
    description=(
        "Compare a clause between two dates, including FAR text versus RFO "
        "deviation text. Reports line changes, whether the clause became "
        "[Reserved], and which agencies filed a deviation for its part."
    )
)
def diff(id: str, from_date: str, to_date: str, regulation: str = "FAR") -> dict[str, Any]:
    """Diff clause `id` between from_date and to_date (YYYY-MM-DD)."""
    return _finish(
        get_store().diff(
            clause_id=id, from_date=from_date, to_date=to_date, regulation=_regulation(regulation)
        )
    )


@server.tool(
    description=(
        "What changed since a date, from the Federal Register (FAR case "
        "rules), eCFR clause amendments, and RFO part update notices. Each "
        "item carries its own source and effective date."
    )
)
def whats_new(since_date: str) -> dict[str, Any]:
    """Regulatory changes on or after since_date (YYYY-MM-DD)."""
    return _finish(get_store().whats_new(since_date=since_date))


@server.tool(
    description=(
        "A formatted citation for a clause: CFR form, short form, and full "
        "form, each with the source URL and effective date. Use this to cite "
        "in an answer."
    )
)
def cite(id: str, regulation: str = "FAR") -> dict[str, Any]:
    """Format a citable reference for clause `id`."""
    store = get_store()
    reg = _regulation(regulation)
    result = store.get_clause(clause_id=id, regulation=reg)
    freshness = store.source_freshness()

    year = None
    effective = result.get("source", {}).get("effective_date")
    if effective:
        year = str(effective)[:4]

    payload = clause_citation(
        regulation=reg,
        clause_id=id,
        title=result.get("title"),
        clause_date=result.get("clause_date"),
        effective_date=result.get("source", {}).get("effective_date") or "",
        source_url=result.get("source", {}).get("url", ""),
        prescribed_at=result.get("prescribed_at"),
        kind=result.get("type"),
        year=year,
    )
    payload["store_freshness"] = {
        "ecfr_up_to_date_as_of": freshness.get("ecfr_up_to_date_as_of"),
    }
    return _finish(payload)


def main() -> None:
    """Entry point for the `far-mcp` console script (stdio transport)."""
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
