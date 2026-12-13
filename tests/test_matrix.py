"""Smart Matrix parser tests.

These pin two live bugs that were only caught by inspecting the real page:

* **Alternate rows were silently dropped.** The first parser required
  ``"<digits>.<digits>"`` at the start of the cell, but 199 of the 810 rows are
  rendered as ``52.203-6_Alternate I``. They carry their own effective date and
  prescription, so dropping them loses real matrix data.
* **Alternate rows link to unstable derived anchors** (``/far/52.203-61``), so
  citing the parent clause's canonical URL is deliberate, not an oversight.

Fixtures below are trimmed from the live acquisition.gov markup.
"""

from __future__ import annotations

from far_mcp.ingest.matrix import discover_contract_type_filters, parse_matrix

BASELINE_HTML = """
<html><body>
<label class="control-label">Simplified Acquisitions</label>
<select data-drupal-selector="edit-field-simplified-acquisition-pro-value"
        id="edit-field-simplified-acquisition-pro-value"
        name="field_simplified_acquisition_pro_value" class="form-select usa-select">
  <option value="All" selected="selected">- Any -</option>
  <option value="R">R</option>
  <option value="A">A</option>
  <option value="O">O</option>
</select>

<select name="field_fixed_price_supply_value" class="form-select usa-select">
  <option value="All" selected="selected">- Any -</option>
  <option value="R">R</option>
  <option value="A">A</option>
  <option value="O">O</option>
</select>

<!-- Not an applicability filter: must NOT be discovered. -->
<label class="control-label">Regulation</label>
<select name="field_regulation_value">
  <option value="far">FAR</option>
  <option value="dfars">DFARS</option>
</select>

<table id="clause-matrix-far-view" class="responsive-enabled usa-table">
  <caption>Smart Matrix Table</caption>
  <thead>
    <tr>
      <th scope="col">Provision or Clause (P or C)</th>
      <th scope="col">Effective Date</th>
      <th scope="col">Prescribed In</th>
      <th scope="col">P or C</th>
    </tr>
  </thead>
  <tr>
    <td data-order="1.201-1" data-search="far 52.201-1 Acquisition 360: Voluntary Survey." class="far">
      <a target="_blank" href="/far/52.201-1">52.201-1 Acquisition 360: Voluntary Survey.</a>
    </td>
    <td>Sep 2023</td>
    <td><a href="/far/1.102-3" target="_blank">1.102-3(b)</a></td>
    <td>P</td>
  </tr>
  <tr>
    <td data-order="1.202-1" data-search="far 52.202-1 Definitions." class="far">
      <a target="_blank" href="/far/52.202-1">52.202-1 Definitions.</a>
    </td>
    <td>Jun 2020</td>
    <td><a href="/far/2.201" target="_blank">2.201</a></td>
    <td>C</td>
  </tr>
  <tr>
    <td class="far" data-order="1.203-6" data-search="far 52.203-6_Alternate I">
      <a href="/far/52.203-61" target="_blank">52.203-6_Alternate I</a>
    </td>
    <td>Nov 2021</td>
    <td><a href="/far/3.503-2" target="_blank">3.503-2</a></td>
    <td>C</td>
  </tr>
  <tr>
    <td class="far" data-order="1.204-2" data-search="far 52.204-2_Alternate II">
      <a href="/far/52.204-22-0" target="_blank">52.204-2_Alternate II</a>
    </td>
    <td>Apr 1984</td>
    <td><a href="/far/4.404" target="_blank">4.404(a)</a></td>
    <td>C</td>
  </tr>
</table>
</body></html>
"""


def test_header_row_is_not_parsed_as_a_clause() -> None:
    rows = parse_matrix(BASELINE_HTML)
    # 4 data rows + 1 header; the header must be excluded.
    assert len(rows) == 4, [r.clause_id for r in rows]


def test_alternate_rows_are_parsed() -> None:
    """Regression: 199 live rows are '52.203-6_Alternate I' shaped."""
    rows = parse_matrix(BASELINE_HTML)
    alternates = [r for r in rows if r.alternate]
    assert len(alternates) == 2
    assert {(r.clause_id, r.alternate) for r in alternates} == {
        ("52.203-6", "Alternate I"),
        ("52.204-2", "Alternate II"),
    }


def test_alternate_rows_keep_their_own_date_and_prescription() -> None:
    row = next(r for r in parse_matrix(BASELINE_HTML) if r.alternate == "Alternate I")
    assert row.clause_id == "52.203-6"
    assert row.effective_date == "Nov 2021"
    assert row.prescribed_at == "3.503-2"
    assert row.kind == "C"


def test_alternate_rows_cite_the_parent_clause_url() -> None:
    """The live href is an unstable derived anchor (/far/52.203-61)."""
    row = next(r for r in parse_matrix(BASELINE_HTML) if r.alternate == "Alternate I")
    assert row.source_url == "https://www.acquisition.gov/far/52.203-6"
    assert "52.203-61" not in row.source_url, "must not cite the derived anchor"


def test_base_rows_cite_their_own_href() -> None:
    row = next(r for r in parse_matrix(BASELINE_HTML) if r.clause_id == "52.201-1" and not r.alternate)
    assert row.source_url == "https://www.acquisition.gov/far/52.201-1"
    assert row.kind == "P"
    assert row.effective_date == "Sep 2023"
    assert row.prescribed_at == "1.102-3(b)"


def test_contract_type_filters_are_discovered() -> None:
    filters = discover_contract_type_filters(BASELINE_HTML)
    params = {f.param for f in filters}
    assert params == {
        "field_simplified_acquisition_pro_value",
        "field_fixed_price_supply_value",
    }, "only R/A/O applicability selects qualify"


def test_non_applicability_filter_is_skipped() -> None:
    """A select whose options are not R/A/O must not become a contract type."""
    filters = discover_contract_type_filters(BASELINE_HTML)
    assert all("regulation" not in f.param for f in filters)


def test_filter_label_is_captured() -> None:
    filters = discover_contract_type_filters(BASELINE_HTML)
    by_param = {f.param: f.label for f in filters}
    assert by_param["field_simplified_acquisition_pro_value"] == "Simplified Acquisitions"


def test_missing_table_returns_empty_not_a_crash() -> None:
    """acquisition.gov markup changing must degrade, not raise."""
    assert parse_matrix("<html><body><p>redesigned</p></body></html>") == []


def test_malformed_row_is_skipped() -> None:
    html = """
    <table id="clause-matrix-far-view">
      <tr><td>just one cell</td></tr>
      <tr><td>not a citation</td><td>Sep 2023</td><td>1.1</td><td>C</td></tr>
    </table>
    """
    assert parse_matrix(html) == []


def test_p_and_c_kind_classification() -> None:
    rows = parse_matrix(BASELINE_HTML)
    kinds = {(r.clause_id, r.kind) for r in rows}
    assert ("52.201-1", "P") in kinds
    assert ("52.202-1", "C") in kinds
