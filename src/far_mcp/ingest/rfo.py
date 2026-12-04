"""Revolutionary FAR Overhaul (RFO) ingest from acquisition.gov.

Two page types:

1. The deviation guide index, ``/far-overhaul/far-part-deviation-guide``:
   per-part issuance dates, ``UPDATE:`` badges, and a
   ``<details class="agency-deviations">`` block listing which agencies filed
   a deviation for that part -- each linking to a PDF.

2. Per-part pages, ``/far-overhaul/far-part-deviation-guide/far-overhaul-part-{N}``:
   the overhauled text itself, keyed by anchor ids such as ``FAR_52_204_26``.

Two facts about the RFO text that drive the data model:

* It prints ``[Reserved]`` for clauses that are live in the current FAR
  (verified: 52.204-26, 52.212-3, 52.204-8 are all reserved under RFO).
  The MCP `diff` tool must return both texts and say which is which.
* The model deviation text carries a ``(Deviation Date)`` placeholder rather
  than a real date (verified on 52.209-5). There is therefore no clause-level
  effective date to record; we fall back to the part issuance date.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from bs4 import BeautifulSoup, Tag

from ..http import SourceClient

GUIDE_URL = "https://www.acquisition.gov/far-overhaul/far-part-deviation-guide"
PART_URL_TEMPLATE = "https://www.acquisition.gov/far-overhaul/far-part-deviation-guide/far-overhaul-part-{part}"

# Anchor ids look like FAR_52_204_26, FAR_52_100, FAR_Subpart_52_1, FAR_Part_52.
# Sub-anchors append a __dNNNNeNN suffix; those are inline fragments, not units.
_SECTION_ID_RE = re.compile(r"^FAR_(\d+)_(\d+)_(\d+)$")
_SUBSECTION_ID_RE = re.compile(r"^FAR_(\d+)_(\d+)$")
_ISSUANCE_RE = re.compile(r"Issuance Date:\s*([A-Za-z]+ \d{1,2}, \d{4})")
_UPDATE_RE = re.compile(r"UPDATE:\s*([A-Za-z]+ \d{1,2}, \d{4})")
_DEVIATION_DATE_PLACEHOLDER = "(Deviation Date)"


@dataclass
class RfoPart:
    part: str
    title: str
    issuance_date: str | None
    updated_on: str | None
    source_url: str
    # (agency_code, pdf_url) pairs discovered in the <details> block.
    deviations: list[tuple[str, str]] = field(default_factory=list)


@dataclass
class RfoClause:
    regulation: str
    citation: str
    text: str
    reserved: bool
    has_deviation_date_placeholder: bool
    source_url: str
    # Per-alternate status. A clause can be live while one of its alternates
    # is reserved -- verified on 52.219-1, whose text contains
    # "Alternate I [Reserved] Alternate II (Mar 2023)". Collapsing that into a
    # single reserved flag would be wrong.
    alternates: list[dict] = field(default_factory=list)


# "Alternate I [Reserved]" / "Alternate II (Mar 2023)" / "Alternate III"
_ALTERNATE_RE = re.compile(
    r"Alternate\s+([IVX]+|\d+)\s*(\[\s*Reserved\s*\]|\(([A-Za-z]{3}\s+\d{4})\))?"
)


def _soup(html: str) -> BeautifulSoup:
    return BeautifulSoup(html, "lxml")


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def anchor_to_citation(anchor_id: str) -> tuple[str | None, str | None]:
    """Map a page anchor id to (level, citation).

    ``FAR_52_204_26`` -> ('section', '52.204-26')
    ``FAR_52_100``     -> ('section', '52.100')
    ``FAR_Subpart_52_1`` / ``FAR_Part_52`` -> (level, None)  [structural]
    Anything with a ``__dNNNN`` suffix is an inline fragment -> (None, None)
    """
    if "__" in anchor_id:
        return None, None
    if anchor_id.startswith("FAR_Part_") or anchor_id.startswith("FAR_Subpart_"):
        return "structural", None
    m = _SECTION_ID_RE.match(anchor_id)
    if m:
        return "section", f"{m.group(1)}.{m.group(2)}-{m.group(3)}"
    m = _SUBSECTION_ID_RE.match(anchor_id)
    if m:
        return "section", f"{m.group(1)}.{m.group(2)}"
    return None, None


def parse_guide(html: str) -> list[RfoPart]:
    """Parse the deviation guide index into per-part records.

    The ``<details class="agency-deviations">`` block for a part sits OUTSIDE
    that part's ``.far-card``, so a naive ``find_next`` misaligns: there are 49
    details blocks for 51 parts (parts with no deviations have none, e.g. part
    2), which shifts every later association. The reliable rule is document
    order -- each details block belongs to the nearest *preceding* far-header.
    """
    soup = _soup(html)

    parts: list[RfoPart] = []
    by_part: dict[str, RfoPart] = {}
    current: RfoPart | None = None

    for el in soup.find_all(True):
        classes = el.get("class") or []

        if "far-header" in classes:
            link = el.select_one("h3.far-title a")
            if link is None:
                current = None
                continue
            href = link.get("href", "")
            m = re.search(r"far-overhaul-part-(\d+)$", href.rstrip("/"))
            if not m:
                current = None
                continue
            part = m.group(1)
            title = _clean(link.get_text(" ", strip=True))
            title = re.sub(rf"^Part\s+{re.escape(part)}\s*-\s*", "", title)

            meta = _clean(el.get_text(" ", strip=True))
            issuance = _to_iso(im.group(1)) if (im := _ISSUANCE_RE.search(meta)) else None
            updated = _to_iso(um.group(1)) if (um := _UPDATE_RE.search(meta)) else None

            source_url = href if href.startswith("http") else f"https://www.acquisition.gov{href}"
            current = RfoPart(
                part=part,
                title=title,
                issuance_date=issuance,
                updated_on=updated,
                source_url=source_url,
            )
            parts.append(current)
            by_part[part] = current
            continue

        if el.name == "details" and "agency-deviations" in classes and current is not None:
            for a in el.find_all("a", href=True):
                agency = _clean(a.get_text(" ", strip=True))
                pdf = a["href"]
                if agency and pdf.lower().endswith(".pdf"):
                    if not pdf.startswith("http"):
                        pdf = f"https://www.acquisition.gov{pdf}"
                    current.deviations.append((agency, pdf))

    # Keep declaration order stable for callers.
    return [p for p in parts if p.part in by_part]


def _to_iso(month_day_year: str) -> str | None:
    """'May 2, 2025' -> '2025-05-02'."""
    from datetime import datetime

    for fmt in ("%B %d, %Y", "%b %d, %Y"):
        try:
            return datetime.strptime(month_day_year, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def parse_part_page(html: str, part: str, regulation: str = "FAR") -> list[RfoClause]:
    """Extract per-clause RFO text from a part page.

    Each unit is the element carrying an id like ``FAR_52_204_26``; its text
    runs until the next unit's element. ``[Reserved]`` units and the
    ``(Deviation Date)`` placeholder are flagged rather than normalised away,
    because they are the substantive finding.
    """
    soup = _soup(html)
    source_url = PART_URL_TEMPLATE.format(part=part)

    units: list[tuple[str, Tag]] = []
    for tag in soup.find_all(id=True):
        level, citation = anchor_to_citation(tag["id"])
        if level == "section" and citation:
            units.append((citation, tag))

    clauses: list[RfoClause] = []
    for idx, (citation, tag) in enumerate(units):
        # Text of this unit: its own subtree, stopping at the next unit.
        chunks: list[str] = []
        for node in tag.descendants:
            if isinstance(node, str):
                chunks.append(node)
                continue
            if isinstance(node, Tag) and node is not tag:
                # Stop if we have walked into the next anchor unit.
                node_id = node.get("id")
                if node_id and anchor_to_citation(str(node_id))[1]:
                    break
        text = _clean(" ".join(chunks))
        if not text:
            text = _clean(tag.get_text(" ", strip=True))

        if not text:
            continue

        # A clause is reserved only when the clause itself reads
        # "<citation> [Reserved]". Finding "[Reserved]" anywhere in the body
        # is not sufficient: the string also occurs for individual alternates
        # inside otherwise-live clauses.
        reserved = bool(
            re.match(rf"^{re.escape(citation)}\s*\[\s*Reserved\s*\]", text, re.I)
            or text.strip().lower().startswith("[reserved]")
        )

        alternates = [
            {
                "name": f"Alternate {m.group(1)}",
                "reserved": m.group(2) is not None and "Reserved" in (m.group(2) or ""),
                "date": m.group(3),
            }
            for m in _ALTERNATE_RE.finditer(text)
        ]

        clauses.append(
            RfoClause(
                regulation=regulation,
                citation=citation,
                text=text,
                reserved=reserved,
                has_deviation_date_placeholder=_DEVIATION_DATE_PLACEHOLDER in text,
                source_url=source_url,
                alternates=alternates,
            )
        )
    return clauses


class RfoClient:
    def __init__(self, client: SourceClient) -> None:
        self._c = client

    def guide(self) -> list[RfoPart]:
        return parse_guide(self._c.get_text(GUIDE_URL))

    def part_page(self, part: str, regulation: str = "FAR") -> list[RfoClause]:
        html = self._c.get_text(PART_URL_TEMPLATE.format(part=part))
        return parse_part_page(html, part, regulation)
