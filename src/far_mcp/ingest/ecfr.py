"""eCFR ingest: Title 48 (Chapter 1 = FAR, Chapter 2 = DFARS).

Endpoints used (all verified live):

  /api/versioner/v1/titles.json
      Title-level freshness: up_to_date_as_of, latest_amendment_date.
      These two values drive the daily refresh decision.

  /api/versioner/v1/structure/{date}/title-48.json
      Full hierarchy (chapter/subchapter/part/subpart/section), ~3.9 MB.

  /api/versioner/v1/versions/title-48.json?page=N
      Every content version (27,680 records over 28 pages of 1000). Fields:
      date, amendment_date, issue_date, identifier, name, part, subpart,
      type, substantive, removed. This is the spine for as_of_date queries.

  /api/versioner/v1/full/{date}/title-48.xml?chapter=&part=&section=
      Point-in-time section text. Requires Accept-Encoding (see http.py).

  /api/search/v1/results?query=
      Keyword search returning hierarchy + starts_on/ends_on/change_types.
"""

from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import date

from ..http import SourceClient

BASE = "https://www.ecfr.gov/api"
TITLE = "48"
CHAPTERS = {"FAR": "1", "DFARS": "2"}

# eCFR returns sections as <DIV8 ...><HEAD>...</HEAD><P>...</P></DIV8>.
# The HEAD carries the citation and the clause date, e.g.
# "52.204-26 Covered Telecommunications Equipment or Services--Representation."
# A section citation is "<part>.<section>" optionally with "-<sub>".
# The second component needs up to FOUR digits: DFARS has 204.7304 and FAR has
# 4.2105 (the prescription for 52.204-26). An earlier \d{1,3} silently dropped
# every such section, so this bound is load-bearing.
_HEAD_RE = re.compile(r"^(\d{1,4}\.\d{1,4}(?:-\d+)?)\s+(.*)$")
# Clause date as printed in the heading: "(OCT 2020)" / "(MAY 2024)".
_CLAUSE_DATE_RE = re.compile(r"\(([A-Z]{3})\s+(\d{4})\)\s*$")
# "As prescribed in 4.2105(c), insert the following provision:"   (FAR)
# "As prescribed in 16.105, complete and insert the following provision:"  (FAR)
# "As prescribed in 204.7304(c), use the following clause:"       (DFARS)
# DFARS uses "use the following", so matching only "insert" silently dropped
# type and prescribed_at for every DFARS clause.
_PRESCRIBED_RE = re.compile(
    r"As prescribed in\s+([^,]+?),\s*(?:complete and\s+)?(?:insert|use)\s+the following\s+(provision|clause)",
    re.I,
)
_ALTERNATE_RE = re.compile(r"\bAlternate\s+([IVX]+|\d+)\b")


@dataclass
class TitleInfo:
    up_to_date_as_of: str
    latest_amendment_date: str
    latest_issue_date: str


@dataclass
class VersionSpan:
    identifier: str
    date: str
    amendment_date: str
    issue_date: str
    name: str
    part: str | None
    type: str
    removed: bool


def regulation_for_chapter(chapter: str | None) -> str | None:
    for name, num in CHAPTERS.items():
        if chapter == num:
            return name
    return None


def parts_for_chapter(structure: dict, chapter: str) -> list[str]:
    """Collect part identifiers nested under ``chapter`` in the structure tree.

    The tree is title -> chapter -> subchapter -> part. Traversal is defensive
    about shape: any node whose ``type`` is 'part' and whose identifier is
    numeric is collected, regardless of how deep it sits.
    """
    parts: list[str] = []

    def walk(node: dict, in_target: bool) -> None:
        node_type = str(node.get("type") or "").lower()
        identifier = str(node.get("identifier") or "")

        if node_type == "chapter":
            in_target = identifier == chapter

        if in_target and node_type == "part" and identifier.isdigit():
            parts.append(identifier)

        for child in node.get("children") or []:
            walk(child, in_target)

    walk(structure, False)
    # Deduplicate while preserving document order.
    seen: set[str] = set()
    ordered: list[str] = []
    for p in parts:
        if p not in seen:
            seen.add(p)
            ordered.append(p)
    return ordered


class EcfRClient:
    def __init__(self, client: SourceClient) -> None:
        self._c = client

    def title_info(self) -> TitleInfo:
        data = self._c.get_json(f"{BASE}/versioner/v1/titles.json")
        for t in data.get("titles", []):
            if str(t.get("number")) == TITLE:
                return TitleInfo(
                    up_to_date_as_of=str(t.get("up_to_date_as_of") or ""),
                    latest_amendment_date=str(t.get("latest_amended_on") or t.get("latest_issue_date") or ""),
                    latest_issue_date=str(t.get("latest_issue_date") or ""),
                )
        raise RuntimeError(f"Title {TITLE} not present in eCFR titles feed")

    def structure(self, on: str) -> dict:
        return self._c.get_json(f"{BASE}/versioner/v1/structure/{on}/title-{TITLE}.json")

    def parts_for_chapter(self, on: str, chapter: str) -> list[str]:
        """Part identifiers under a chapter, e.g. chapter 1 -> FAR parts 1..53.

        The ``full`` endpoint ignores a bare ``chapter`` parameter (chapter=1
        and chapter=2 both return the entire 20 MB title), so the reliable way
        to fetch a regulation is part by part. ``part`` IS honoured, returning
        ~46 KB for FAR part 9.
        """
        return parts_for_chapter(self.structure(on), chapter)

    def versions(self) -> list[VersionSpan]:
        """All content versions for Title 48, following pagination."""
        out: list[VersionSpan] = []
        page = 1
        while True:
            data = self._c.get_json(f"{BASE}/versioner/v1/versions/title-{TITLE}.json", params={"page": page})
            batch = data.get("content_versions", [])
            if not batch:
                break
            for row in batch:
                out.append(
                    VersionSpan(
                        identifier=str(row.get("identifier") or ""),
                        date=str(row.get("date") or ""),
                        amendment_date=str(row.get("amendment_date") or ""),
                        issue_date=str(row.get("issue_date") or ""),
                        name=str(row.get("name") or ""),
                        part=row.get("part"),
                        type=str(row.get("type") or ""),
                        removed=bool(row.get("removed")),
                    )
                )
            total_pages = int(data.get("meta", {}).get("total_pages") or 0)
            if page >= total_pages:
                break
            page += 1
        return out

    def section_xml(self, on: str, regulation: str, section: str | None = None, part: str | None = None) -> str:
        params: dict[str, str] = {"chapter": CHAPTERS[regulation]}
        if part:
            params["part"] = part
        if section:
            params["section"] = section
        return self._c.get_text(f"{BASE}/versioner/v1/full/{on}/title-{TITLE}.xml", params=params)

    def search(self, query: str, per_page: int = 25) -> list[dict]:
        data = self._c.get_json(
            f"{BASE}/search/v1/results",
            params={"query": query, "per_page": per_page},
        )
        return list(data.get("results", []))


def _text_of(element: ET.Element) -> str:
    return "".join(element.itertext())


# The clause date is NOT in <HEAD>; it is printed in <HD1> inside <EXTRACT>,
# which is the clause's own title line: e.g.
#   <HD1>Covered Telecommunications Equipment or Services--Representation (OCT 2020)</HD1>
def _find_clause_heading(div: ET.Element) -> str | None:
    for el in div.iter():
        if el.tag.upper() in {"HD1", "HD2"}:
            text = re.sub(r"\s+", " ", _text_of(el)).strip()
            if _CLAUSE_DATE_RE.search(text):
                return text
    return None


def parse_section_xml(xml_text: str, regulation: str) -> list[dict]:
    """Parse eCFR section XML into section dicts.

    Structure observed on Title 48::

        <DIV8 N="52.204-26" TYPE="SECTION" hierarchy_metadata="...">
          <HEAD>52.204-26 Covered Telecommunications ... --Representation.</HEAD>
          <P>As prescribed in 4.2105(c), insert the following provision:</P>
          <EXTRACT>
            <HD1>Covered Telecommunications ... --Representation (OCT 2020)</HD1>
            <P>(a) Definitions. ...</P>
            ...
          </EXTRACT>
        </DIV8>

    So: citation comes from <HEAD>, the clause date and clause title from
    <HD1> inside <EXTRACT>, and body paragraphs are collected in document
    order from anywhere under the DIV8 (they are nested inside EXTRACT).
    """
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        # eCFR sometimes returns a bare fragment; wrap it.
        root = ET.fromstring(f"<root>{xml_text}</root>")

    sections: list[dict] = []
    for div in root.iter():
        if not div.tag.upper().startswith("DIV"):
            continue
        head = div.find("HEAD")
        if head is None:
            continue
        heading = re.sub(r"\s+", " ", _text_of(head)).strip()
        if not heading:
            continue

        m = _HEAD_RE.match(heading)
        if not m:
            continue
        citation, title_part = m.group(1), m.group(2).strip()

        clause_heading = _find_clause_heading(div)
        clause_title = clause_heading
        clause_date = None
        if clause_heading:
            clause_title = _CLAUSE_DATE_RE.sub("", clause_heading).strip()
            dm = _CLAUSE_DATE_RE.search(clause_heading)
            if dm:
                clause_date = f"{dm.group(1)} {dm.group(2)}"

        # Document-order paragraphs: direct <P> children and those nested in
        # <EXTRACT>. iter() preserves order, so the "As prescribed in ..." line
        # stays first, which is what extract_clause_fields expects.
        body_parts: list[str] = []
        for p in div.iter("P"):
            text = re.sub(r"\s+", " ", _text_of(p)).strip()
            if text:
                body_parts.append(text)
        body = "\n".join(body_parts)
        if not body:
            body = re.sub(r"\s+", " ", _text_of(div)).strip()

        level = "section" if "-" in citation else "part"
        sections.append(
            {
                "regulation": regulation,
                "citation": citation,
                "level": level,
                "heading": title_part or heading,
                "clause_title": clause_title,
                "clause_date": clause_date,
                "text": body,
            }
        )
    return sections


def extract_clause_fields(text: str, heading: str, clause_date: str | None) -> dict:
    """Derive type, prescribed_at and alternates from clause text.

    * type: "insert the following provision" vs "... clause"
    * prescribed_at: "As prescribed in 4.2105(c), insert the following ..."
    * alternates: "Alternate I", "Alternate II" markers in the body
    """
    kind = None
    prescribed = None

    m = _PRESCRIBED_RE.search(text) or _PRESCRIBED_RE.search(heading)
    if m:
        prescribed = m.group(1).strip().rstrip(".")
        kind = m.group(2).lower()

    if kind is None:
        lowered = text[:600].lower()
        if "insert the following provision" in lowered or "use the following provision" in lowered:
            kind = "provision"
        elif "insert the following clause" in lowered or "use the following clause" in lowered:
            kind = "clause"

    alternates = sorted(set(_ALTERNATE_RE.findall(text)), key=_alternate_sort_key)

    return {
        "type": kind,
        "prescribed_at": prescribed,
        "clause_date": clause_date,
        "alternates": json.dumps(alternates),
    }


def _alternate_sort_key(value: str) -> tuple[int, int | str]:
    roman = {"I": 1, "II": 2, "III": 3, "IV": 4, "V": 5, "VI": 6, "VII": 7, "VIII": 8}
    if value in roman:
        return (0, roman[value])
    return (1, value)


def current_clause_url(regulation: str, citation: str) -> str:
    """Canonical acquisition.gov citation URL (verified 200 for /far/52.204-26)."""
    chapter = CHAPTERS[regulation]
    return f"https://www.ecfr.gov/current/title-48/chapter-{chapter}/subject-group-ECFR{''}/{citation}"


def ecfr_section_url(regulation: str, citation: str) -> str:
    return f"https://www.ecfr.gov/current/title-{TITLE}/chapter-{CHAPTERS[regulation]}/{citation}"


def as_of_is_available(on: str, up_to_date_as_of: str) -> bool:
    """Guard against silently answering for a date past the source's coverage."""
    try:
        return date.fromisoformat(on) <= date.fromisoformat(up_to_date_as_of)
    except ValueError:
        return False
