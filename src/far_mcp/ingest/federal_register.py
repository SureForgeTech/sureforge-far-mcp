"""Federal Register ingest for proposed and final FAR/DFARS rules.

Official endpoint: https://www.federalregister.gov/api/v1

Two behaviours that matter and are verified rather than assumed:

* **FAR Case numbers are not a first-class field.** They appear inside
  ``docket_ids`` as "FAR Case 2026-011, Docket No. FAR-2026-0011, Sequence
  No. 1", so they are parsed out with a regex.

* **``conditions[docket_id]`` is a loose substring match and must not be
  used as a FAR-case filter.** ``conditions[docket_id]=2026-011`` returned 18
  unrelated SEC self-regulatory filings. ``conditions[term]="FAR Case
  2026-011"`` returns exactly the 2 matching documents. We therefore query by
  term and then confirm the case client-side against docket_ids.

``pdf_url`` resolves to govinfo.gov, which is the official PDF of record --
that is why govinfo is a source here even though it has no query API of its
own we need: Federal Register hands us the link.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from ..http import SourceClient

BASE = "https://www.federalregister.gov/api/v1"

# Agencies that publish FAR/DFARS rules. Slugs verified against
# /api/v1/agencies.json -- note the FAR council's slug is
# "federal-acquisition-regulation-system", not "...-council".
FAR_AGENCIES = (
    "federal-procurement-policy-office",
    "federal-acquisition-regulation-system",
    "defense-acquisition-regulations-system",
)

# "FAR Case 2026-011" or "DFARS Case 2026-011" or "FAR Case 2026-011 (Deviation)"
_FAR_CASE_RE = re.compile(r"\b(FAR|DFARS)\s+Case\s+(\d{4}-\d{1,3})\b", re.I)

FIELDS = (
    "document_number",
    "title",
    "type",
    "publication_date",
    "effective_on",
    "citation",
    "docket_ids",
    "regulation_id_numbers",
    "cfr_references",
    "pdf_url",
    "raw_text_url",
    "html_url",
    "agencies",
    "action",
)


@dataclass
class Rule:
    document_number: str
    far_case: str | None
    case_regulation: str | None
    title: str
    type: str
    publication_date: str
    effective_on: str | None
    citation: str | None
    docket_ids: list[str]
    regulation_id_number: str | None
    cfr_parts: list[int]
    pdf_url: str | None
    raw_text_url: str | None
    html_url: str | None


def parse_far_case(docket_ids: list[str], title: str) -> tuple[str | None, str | None]:
    """Extract (case_number, regulation) from docket ids, falling back to the title.

    docket_ids is authoritative when present; the title is only a fallback
    because Information Collection notices mention FAR Cases in prose without
    carrying them in docket_ids.
    """
    for text in list(docket_ids) + [title]:
        m = _FAR_CASE_RE.search(text)
        if m:
            return m.group(2), m.group(1).upper()
    return None, None


def _rule_from(doc: dict) -> Rule:
    docket_ids = [str(d) for d in (doc.get("docket_ids") or [])]
    title = str(doc.get("title") or "")
    case, regulation = parse_far_case(docket_ids, title)

    cfr_parts: list[int] = []
    for ref in doc.get("cfr_references") or []:
        part = ref.get("part")
        if part is not None:
            try:
                cfr_parts.append(int(part))
            except (TypeError, ValueError):
                continue

    rins = doc.get("regulation_id_numbers") or []

    return Rule(
        document_number=str(doc.get("document_number") or ""),
        far_case=case,
        case_regulation=regulation,
        title=title,
        type=str(doc.get("type") or ""),
        publication_date=str(doc.get("publication_date") or ""),
        effective_on=doc.get("effective_on"),
        citation=doc.get("citation"),
        docket_ids=docket_ids,
        regulation_id_number=str(rins[0]) if rins else None,
        cfr_parts=cfr_parts,
        pdf_url=doc.get("pdf_url"),
        raw_text_url=doc.get("raw_text_url"),
        html_url=doc.get("html_url"),
    )


class FederalRegisterClient:
    def __init__(self, client: SourceClient) -> None:
        self._c = client
        # Set by _paged: True when the page limit stopped us before the source's
        # total_pages, so callers can disclose that the set is partial rather
        # than presenting a capped result as complete.
        self.last_query_capped = False

    def rules_for_agencies(self, since: str | None = None, agencies: tuple[str, ...] = FAR_AGENCIES) -> list[Rule]:
        """All FAR/DFARS rule documents from the issuing agencies."""
        params: list[tuple[str, str]] = [("conditions[agencies][]", a) for a in agencies]
        if since:
            params.append(("conditions[publication_date][gte]", since))
        return self._paged(params)

    def search_far_case(self, case: str, regulation: str = "FAR") -> list[Rule]:
        """Exact FAR-case lookup.

        Uses conditions[term] (precise) rather than conditions[docket_id]
        (substring: returned 18 unrelated SEC filings for '2026-011').
        """
        phrase = f"{regulation} Case {case}"
        params: list[tuple[str, str]] = [
            ("conditions[term]", f'"{phrase}"'),
        ]
        rules = self._paged(params, pages=3)
        # Confirm client-side: term search can match prose that is not this case.
        return [r for r in rules if r.far_case == case and (r.case_regulation or "FAR") == regulation]

    def _paged(self, params: list[tuple[str, str]], pages: int = 10) -> list[Rule]:
        rules: list[Rule] = []
        page = 1
        self.last_query_capped = False
        while page <= pages:
            query: list[tuple[str, str]] = [
                ("per_page", "100"),
                ("order", "newest"),
                ("page", str(page)),
            ]
            query.extend(params)
            query.extend(("fields[]", f) for f in FIELDS)
            data = self._c.get_json(f"{BASE}/documents.json", params=query)
            results = data.get("results") or []
            if not results:
                break
            rules.extend(_rule_from(doc) for doc in results)
            total_pages = int(data.get("total_pages") or 1)
            if page >= total_pages:
                break
            page += 1
        else:
            # Exhausted the page budget without reaching the source's last page.
            self.last_query_capped = True
        return rules


def to_json(rule: Rule) -> str:
    return json.dumps(
        {
            "document_number": rule.document_number,
            "far_case": rule.far_case,
            "title": rule.title,
            "type": rule.type,
            "publication_date": rule.publication_date,
            "effective_on": rule.effective_on,
            "citation": rule.citation,
            "docket_ids": rule.docket_ids,
            "regulation_id_number": rule.regulation_id_number,
            "cfr_parts": rule.cfr_parts,
            "pdf_url": rule.pdf_url,
            "raw_text_url": rule.raw_text_url,
            "html_url": rule.html_url,
        },
        indent=2,
    )
