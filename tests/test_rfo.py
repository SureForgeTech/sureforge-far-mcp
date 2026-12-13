"""RFO parser tests.

These pin two live bugs that were only found by inspecting acquisition.gov:

* **Agency deviations were attributed to the wrong part.** The
  ``<details class="agency-deviation">`` block sits OUTSIDE its part's card, and
  there are fewer details blocks than parts (parts with no filings have none).
  A ``find_next`` walk therefore shifted every later association -- Part 52 was
  receiving Part 53's PDFs. The reliable rule is document order: each details
  block belongs to the nearest *preceding* far-header.
* **``[Reserved]`` was over-applied.** A clause whose *alternate* is reserved
  (52.219-1: "Alternate I [Reserved] Alternate II (Mar 2023)") is itself live.
  Flagging any occurrence of "[Reserved]" mislabelled it.

Fixtures are trimmed from the live pages.
"""

from __future__ import annotations

from far_mcp.ingest.rfo import anchor_to_citation, parse_guide, parse_part_page

GUIDE_HTML = """
<html><body>
<div class="acquisition-wrapper">
  <h1>FAR Parts and Agency Deviations</h1>

  <div class="content-card far-card">
    <div class="far-header">
      <h3 class="far-title"><a href="/far-overhaul/far-part-deviation-guide/far-overhaul-part-1"
        >Part 1 - Federal Acquisition Regulations System</a></h3>
      <div class="far-meta"><span>Issuance Date: May 2, 2025</span>
        <span class="update-badge">UPDATE: March 16, 2026</span></div>
    </div>
  </div>
  <details class="agency-deviations">
    <a href="/sites/default/files/NSF_RFO_Deviation_Part-1.pdf">National Science Foundation (NSF)</a>
    <a href="/sites/default/files/DoD_RFO_Deviation_Part-1.pdf">Department of Defense (DoD)</a>
  </details>

  <!-- Part 2 genuinely has NO agency deviations: the shift starts here. -->
  <div class="content-card far-card">
    <div class="far-header">
      <h3 class="far-title"><a href="/far-overhaul/far-part-deviation-guide/far-overhaul-part-2"
        >Part 2 - Definitions of Words and Terms</a></h3>
      <div class="far-meta"><span>Issuance Date: October 28, 2025</span></div>
    </div>
  </div>

  <div class="content-card far-card">
    <div class="far-header">
      <h3 class="far-title"><a href="/far-overhaul/far-part-deviation-guide/far-overhaul-part-53"
        >Part 53 - Forms</a></h3>
      <div class="far-meta"><span>Issuance Date: September 30, 2025</span></div>
    </div>
  </div>
  <details class="agency-deviations">
    <a href="/sites/default/files/CFPB_RFO_Deviation_Part-53.pdf">Consumer Financial Protection Bureau (CFPB)</a>
  </details>
</div>
</body></html>
"""

PART_PAGE_HTML = """
<html><body>
<article id="FAR_52_204_26" class="topic concept">
  <h2>52.204-26 [Reserved] (Deviation Date)</h2>
</article>

<article id="FAR_52_219_1" class="topic concept nested2">
  <p>52.219-1 Small Business Program Representations. As prescribed in 19.309(a)(1),
     insert the following provision:</p>
  <p>(a) Definitions. ... (End of provision)
     Alternate I [Reserved] Alternate II (Mar 2023).</p>
</article>
<article id="FAR_52_219_1__d3040e12"><p>inline fragment, not a unit</p></article>

<article id="FAR_52_209_5" class="topic concept">
  <p>52.209-5 Certification Regarding Responsibility Matters. As prescribed in 9.104-7(a),
     insert the following provision: Certification Regarding Responsibility Matters
     (Deviation Date) (a)(1) The Offeror certifies ...</p>
</article>
</body></html>
"""


# ----------------------------------------------------------------------
# Guide: document-order attribution
# ----------------------------------------------------------------------
def test_parts_are_discovered() -> None:
    parts = parse_guide(GUIDE_HTML)
    assert [p.part for p in parts] == ["1", "2", "53"]


def test_part_with_deviations_gets_its_own() -> None:
    parts = {p.part: p for p in parse_guide(GUIDE_HTML)}
    assert len(parts["1"].deviations) == 2


def test_part_without_a_details_block_gets_none() -> None:
    """Regression: a missing block must not borrow the NEXT part's filings."""
    parts = {p.part: p for p in parse_guide(GUIDE_HTML)}
    assert parts["2"].deviations == [], "part 2 has no Agency Deviations block"


def test_details_attach_to_the_preceding_part_not_the_next() -> None:
    """The core misalignment regression: part 53 keeps its own PDF."""
    parts = {p.part: p for p in parse_guide(GUIDE_HTML)}
    urls = [u for _, u in parts["53"].deviations]
    assert urls == ["https://www.acquisition.gov/sites/default/files/CFPB_RFO_Deviation_Part-53.pdf"]
    assert not any("Part-1" in u for u in urls), "part 53 must not receive part 1's PDFs"


def test_issuance_date_and_update_badge() -> None:
    parts = {p.part: p for p in parse_guide(GUIDE_HTML)}
    assert parts["1"].issuance_date == "2025-05-02"
    assert parts["1"].updated_on == "2026-03-16"
    assert parts["2"].issuance_date == "2025-10-28"
    assert parts["2"].updated_on is None, "no UPDATE badge means no updated_on"


def test_part_title_strips_the_number_prefix() -> None:
    parts = {p.part: p for p in parse_guide(GUIDE_HTML)}
    assert parts["1"].title == "Federal Acquisition Regulations System"


def test_agency_names_keep_the_parenthesised_code() -> None:
    """parse_guide stores the raw label; code stripping happens in deviations."""
    parts = {p.part: p for p in parse_guide(GUIDE_HTML)}
    names = [a for a, _ in parts["1"].deviations]
    assert names == ["National Science Foundation (NSF)", "Department of Defense (DoD)"]


def test_agency_code_is_derived_downstream() -> None:
    from far_mcp.ingest.deviations import agency_code, normalise_agency

    raw = "Department of Defense (DoD)"
    assert agency_code(raw) == "DoD"
    assert normalise_agency(raw) == "Department of Defense"
    # A label with no code must not invent one.
    assert agency_code("United States Department of the Treasury") is None


def test_guide_url_is_absolute() -> None:
    parts = {p.part: p for p in parse_guide(GUIDE_HTML)}
    assert parts["1"].source_url.startswith("https://www.acquisition.gov/")
    assert parts["1"].source_url.endswith("far-overhaul-part-1")


def test_empty_page_returns_no_parts() -> None:
    assert parse_guide("<html><body><p>redesigned</p></body></html>") == []


# ----------------------------------------------------------------------
# Anchor mapping
# ----------------------------------------------------------------------
def test_anchor_to_citation_maps_section_ids() -> None:
    assert anchor_to_citation("FAR_52_204_26") == ("section", "52.204-26")
    assert anchor_to_citation("FAR_52_100") == ("section", "52.100")


def test_structural_anchors_are_not_sections() -> None:
    assert anchor_to_citation("FAR_Part_52")[0] == "structural"
    assert anchor_to_citation("FAR_Subpart_52_1")[0] == "structural"


def test_inline_sub_anchors_are_skipped() -> None:
    """`FAR_52_219_1__d3040e12` is a fragment inside a unit, not its own unit."""
    assert anchor_to_citation("FAR_52_219_1__d3040e12") == (None, None)


def test_unknown_anchor_shape_is_rejected() -> None:
    assert anchor_to_citation("something_else") == (None, None)


# ----------------------------------------------------------------------
# Part page: reserved vs alternate-reserved
# ----------------------------------------------------------------------
def test_reserved_clause_is_flagged() -> None:
    clauses = {c.citation: c for c in parse_part_page(PART_PAGE_HTML, "52")}
    assert clauses["52.204-26"].reserved is True
    assert clauses["52.204-26"].text.startswith("52.204-26 [Reserved]")


def test_live_clause_is_not_flagged_by_a_reserved_alternate() -> None:
    """Regression: 52.219-1 is live; only its Alternate I is reserved."""
    clauses = {c.citation: c for c in parse_part_page(PART_PAGE_HTML, "52")}
    assert clauses["52.219-1"].reserved is False, (
        "a reserved ALTERNATE must not mark the whole clause reserved"
    )


def test_alternate_status_is_reported_individually() -> None:
    clauses = {c.citation: c for c in parse_part_page(PART_PAGE_HTML, "52")}
    alts = {a["name"]: a for a in clauses["52.219-1"].alternates}
    assert alts["Alternate I"]["reserved"] is True
    assert alts["Alternate II"]["reserved"] is False
    assert alts["Alternate II"]["date"] == "Mar 2023"


def test_deviation_date_placeholder_is_detected() -> None:
    clauses = {c.citation: c for c in parse_part_page(PART_PAGE_HTML, "52")}
    assert clauses["52.204-26"].has_deviation_date_placeholder is True
    assert clauses["52.209-5"].has_deviation_date_placeholder is True


def test_inline_sub_anchor_is_not_a_clause() -> None:
    citations = [c.citation for c in parse_part_page(PART_PAGE_HTML, "52")]
    assert citations.count("52.219_1") == 0
    assert len(citations) == len(set(citations)), "each citation appears once"


def test_clause_text_is_extracted_per_unit() -> None:
    clauses = {c.citation: c for c in parse_part_page(PART_PAGE_HTML, "52")}
    assert "As prescribed in 9.104-7(a)" in clauses["52.209-5"].text
    # and it must NOT bleed into the neighbouring unit
    assert "Alternate I [Reserved]" not in clauses["52.209-5"].text


def test_source_url_is_the_part_page() -> None:
    clauses = parse_part_page(PART_PAGE_HTML, "52")
    for c in clauses:
        assert c.source_url.endswith("far-overhaul-part-52")


def test_regulation_is_carried() -> None:
    for c in parse_part_page(PART_PAGE_HTML, "52"):
        assert c.regulation == "FAR"
