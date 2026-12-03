"""Citation formatting for the ``cite`` tool.

Produces a structured citation plus rendered styles. Every rendering carries
the source URL and the effective date, so a citation produced here can be
pasted into an answer without losing provenance.

Style notes:
  * CFR cites use the 48 C.F.R. section form (Title 48 is the FAR/DFARS title).
  * The clause date (OCT 2020) is part of how practitioners identify a clause,
    so it is rendered alongside the cite rather than omitted.
  * Federal Register cites use the "91 FR 60420" form supplied by the source.
"""

from __future__ import annotations

from typing import Any

CFR_TITLE = 48


def cfr_cite(regulation: str, citation: str, year: str | None = None) -> str:
    """'48 C.F.R. § 52.204-26'.

    ``year`` is accepted but deliberately NOT rendered. Practitioners read a
    parenthetical year as the CFR *annual edition*, which is published as of
    January 1 -- so a clause amended 2020-10-26 is not in the 2020 edition, and
    rendering ``(2020)`` would cite an edition that does not contain it. The
    date the text was in force is carried separately as ``text_in_force_on``.
    """
    del year  # see docstring
    return f"{CFR_TITLE} C.F.R. § {citation}"


def clause_citation(
    *,
    regulation: str,
    clause_id: str,
    title: str | None,
    clause_date: str | None,
    effective_date: str,
    source_url: str,
    prescribed_at: str | None = None,
    kind: str | None = None,
    year: str | None = None,
) -> dict[str, Any]:
    """Build the structured citation returned by ``cite``."""
    heading = title or ""
    if clause_date:
        heading = f"{heading} ({clause_date})" if heading else f"({clause_date})"

    parts = [f"{regulation} {clause_id}"]
    if heading:
        parts.append(heading)

    rendered = {
        "cfr": cfr_cite(regulation, clause_id, year),
        "short": f"{regulation} {clause_id}",
        "full": f"{regulation} {clause_id}" + (f", {heading}" if heading else ""),
    }

    return {
        "regulation": regulation,
        "id": clause_id,
        "title": title,
        "clause_date": clause_date,
        "type": kind,
        "prescribed_at": prescribed_at,
        "citations": rendered,
        # Not an annual-edition year: the date this exact text was in force.
        "text_in_force_on": effective_date,
        "source": {
            "name": "eCFR" if regulation in ("FAR", "DFARS") else "acquisition.gov",
            "url": source_url,
            "effective_date": effective_date,
        },
    }


def rule_citation(
    *,
    far_case: str | None,
    title: str,
    citation: str | None,
    publication_date: str,
    document_type: str,
    html_url: str | None,
    pdf_url: str | None,
) -> dict[str, Any]:
    """Citation for a Federal Register rule (whats_new / diff context)."""
    rendered = {
        "short": citation or publication_date,
        "full": f"{citation}, {publication_date}" if citation else f"{publication_date}",
    }
    if far_case:
        rendered["case"] = f"FAR Case {far_case}"

    url = html_url or pdf_url
    return {
        "far_case": far_case,
        "title": title,
        "type": document_type,
        "publication_date": publication_date,
        "citations": rendered,
        "source": {
            "name": "Federal Register",
            "url": url or "",
            "effective_date": publication_date,
            **({"pdf_url": pdf_url} if pdf_url else {}),
        },
    }
