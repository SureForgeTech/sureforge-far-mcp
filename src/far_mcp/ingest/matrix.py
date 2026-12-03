"""Smart Matrix ingest (acquisition.gov/smart-matrix).

This is the source of the `matrix` entity. Verified structure:

    <table id="clause-matrix-far-view">
      <thead><th>Provision or Clause (P or C)</th>
             <th>Effective Date</th>
             <th>Prescribed In</th>
             <th>P or C</th></thead>
      <tr>
        <td data-order="1.201-1" data-search="far 52.201-1 ..." class="far">
          <a href="/far/52.201-1">52.201-1 Acquisition 360: Voluntary Survey.</a>
        </td>
        <td>Sep 2023</td>
        <td><a href="/far/1.102-3">1.102-3(b)</a></td>
        <td>P</td>
      </tr> ...

Contract-type applicability is expressed as Drupal Views exposed filters:
each ``<select name="field_*_value">`` offers R / A / O, and adding it as a
query parameter narrows the table (verified: the unfiltered table has 810
rows; ``field_simplified_acquisition_pro_value=R`` returns 18).

Limits, confirmed against the live page rather than assumed:
  * There is NO dollar-threshold column. The words "threshold" and "dollar"
    do not occur anywhere in the page. FAR 52.301 itself states the matrix
    "is not carried in the CFR" and defers to this page.
  * Only ``clause-matrix-far-view`` exists: FAR only, no DFARS matrix.
  * There is no separate RFO matrix -- the RFO pages link back here.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from bs4 import BeautifulSoup

from ..http import SourceClient

MATRIX_URL = "https://www.acquisition.gov/smart-matrix"
APPLICABILITY = ("R", "A", "O")


@dataclass
class MatrixRow:
    clause_id: str
    title: str
    effective_date: str
    prescribed_at: str
    kind: str  # 'P' | 'C'
    contract_type: str | None
    applicability: str | None
    source_url: str
    # Set when the row describes an alternate rather than the base clause.
    # The table renders these as "52.203-6_Alternate I" and they carry their
    # own effective date / prescription (199 of the 810 rows).
    alternate: str | None = None


@dataclass
class ContractTypeFilter:
    """A Drupal Views exposed filter, e.g. field_simplified_acquisition_pro_value."""

    param: str
    label: str


_CLAUSE_ID_RE = re.compile(r"^(\d{1,3}\.\d{1,3}(?:-\d+)?)\s+(.*)$")
# Alternate rows embed the designation after an underscore: "52.203-6_Alternate I".
_ALTERNATE_ROW_RE = re.compile(r"^(\d{1,3}\.\d{1,3}(?:-\d+)?)_(.+)$")


def _soup(html: str) -> BeautifulSoup:
    return BeautifulSoup(html, "lxml")


def discover_contract_type_filters(html: str) -> list[ContractTypeFilter]:
    """Find every contract-type filter the page exposes.

    The friendly label (SAP, FP SUP, T&M LH, ...) sits in the <label>
    immediately preceding each <select name="field_*_value">.
    """
    soup = _soup(html)
    filters: list[ContractTypeFilter] = []
    for select in soup.select('select[name^="field_"][name$="_value"]'):
        param = select.get("name", "")
        if not param:
            continue
        label_text = ""
        label = select.find_previous("label")
        if label:
            label_text = re.sub(r"\s+", " ", label.get_text(" ", strip=True)).strip()
        # Skip filter sets whose options are not applicability codes.
        options = {o.get("value", "") for o in select.find_all("option")}
        if not options.issubset({"All", *APPLICABILITY}):
            continue
        filters.append(ContractTypeFilter(param=param, label=label_text or param))
    return filters


def _parse_row(tr, contract_type: str | None, applicability: str | None, source_url: str) -> MatrixRow | None:
    cells = tr.find_all("td")
    if len(cells) < 4:
        return None  # the <thead> row
    first = cells[0]
    raw = re.sub(r"\s+", " ", first.get_text(" ", strip=True))

    alternate = None
    clause_id = None
    title = ""

    alt = _ALTERNATE_ROW_RE.match(raw)
    if alt:
        clause_id, alternate = alt.group(1), alt.group(2).strip()
        title = ""
    else:
        m = _CLAUSE_ID_RE.match(raw)
        if not m:
            return None
        clause_id, title = m.group(1), m.group(2).strip().rstrip(".")

    # Alternate rows link to unstable derived anchors such as /far/52.203-61,
    # so cite the parent clause's canonical URL instead.
    if alternate:
        url = f"https://www.acquisition.gov/far/{clause_id}"
    else:
        link = first.find("a")
        href = link.get("href") if link else None
        url = f"https://www.acquisition.gov{href}" if href and href.startswith("/") else source_url

    prescribed_link = cells[2].find("a")
    prescribed = prescribed_link.get_text(strip=True) if prescribed_link else cells[2].get_text(strip=True)

    kind_raw = cells[3].get_text(strip=True).upper()
    kind = "P" if kind_raw.startswith("P") else "C" if kind_raw.startswith("C") else None

    return MatrixRow(
        clause_id=clause_id,
        title=title,
        effective_date=cells[1].get_text(strip=True),
        prescribed_at=prescribed,
        kind=kind,
        contract_type=contract_type,
        applicability=applicability,
        source_url=url,
        alternate=alternate,
    )


def parse_matrix(html: str, contract_type: str | None = None, applicability: str | None = None) -> list[MatrixRow]:
    soup = _soup(html)
    table = soup.find("table", id="clause-matrix-far-view")
    if table is None:
        return []
    rows: list[MatrixRow] = []
    for tr in table.find_all("tr"):
        parsed = _parse_row(tr, contract_type, applicability, MATRIX_URL)
        if parsed:
            rows.append(parsed)
    return rows


def fetch_matrix(
    client: SourceClient, baseline_html: str | None = None
) -> tuple[list[MatrixRow], list[ContractTypeFilter]]:
    """Fetch the baseline matrix plus every contract-type slice.

    ``baseline_html`` may be supplied by a caller that already fetched the page
    for probe purposes, so the baseline is requested exactly once.

    Returns the union of all rows. Baseline rows carry contract_type=None;
    filtered rows carry the slice label and its R/A/O applicability.
    """
    html = baseline_html if baseline_html is not None else client.get_text(MATRIX_URL)
    filters = discover_contract_type_filters(html)
    rows = parse_matrix(html)

    for f in filters:
        for code in APPLICABILITY:
            sliced = client.get_text(MATRIX_URL, params={f.param: code})
            for row in parse_matrix(sliced, contract_type=f.label, applicability=code):
                rows.append(row)

    return rows, filters
