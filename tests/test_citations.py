"""Citation formatting tests.

Pins the fix for a real defect: ``cfr_cite`` used to append the first four
characters of the effective date as ``(2020)``, which practitioners read as the
CFR *annual edition*. The 2020 edition is published as of 1 January 2020, so a
clause amended 2020-10-26 is not in it -- the citation named an edition that
does not contain the text. The date the text was in force is carried separately
as ``text_in_force_on``.
"""

from __future__ import annotations

from far_mcp.citations import cfr_cite, clause_citation

SOURCE_URL = "https://www.ecfr.gov/current/title-48/chapter-1/52.204-26"


def _cite(**overrides):
    base = dict(
        regulation="FAR",
        clause_id="52.204-26",
        title="Covered Telecommunications Equipment or Services—Representation",
        clause_date="OCT 2020",
        effective_date="2020-10-26",
        source_url=SOURCE_URL,
        prescribed_at="4.2105(c)",
        kind="provision",
    )
    base.update(overrides)
    return clause_citation(**base)


# ----------------------------------------------------------------------
# No fabricated annual-edition year
# ----------------------------------------------------------------------
def test_cfr_form_has_no_parenthetical_year() -> None:
    assert cfr_cite("FAR", "52.204-26") == "48 C.F.R. § 52.204-26"


def test_year_argument_is_not_rendered() -> None:
    """Even when passed, a year must not become an implied annual edition."""
    assert "(" not in cfr_cite("FAR", "52.204-26", "2020")
    assert cfr_cite("FAR", "52.204-26", "2020") == "48 C.F.R. § 52.204-26"


def test_citation_does_not_claim_an_edition_the_text_is_not_in() -> None:
    result = _cite()
    assert "2020)" not in result["citations"]["cfr"], "must not imply the 2020 annual edition"
    assert result["citations"]["cfr"] == "48 C.F.R. § 52.204-26"


def test_in_force_date_is_carried_separately() -> None:
    result = _cite()
    assert result["text_in_force_on"] == "2020-10-26"
    assert result["source"]["effective_date"] == "2020-10-26"


def test_in_force_date_differs_from_a_reckless_year() -> None:
    """A clause amended late in a year must still cite the full date."""
    result = _cite(effective_date="2025-11-17")
    assert result["text_in_force_on"] == "2025-11-17"
    assert "2025)" not in result["citations"]["cfr"]


# ----------------------------------------------------------------------
# Rendered forms
# ----------------------------------------------------------------------
def test_short_form() -> None:
    assert _cite()["citations"]["short"] == "FAR 52.204-26"


def test_full_form_includes_title_and_clause_date() -> None:
    full = _cite()["citations"]["full"]
    assert full.startswith("FAR 52.204-26, ")
    assert "(OCT 2020)" in full
    assert "Covered Telecommunications" in full


def test_full_form_omits_a_missing_clause_date() -> None:
    full = _cite(clause_date=None)["citations"]["full"]
    assert "(" not in full.split(",", 1)[1]


def test_dfars_short_form_uses_the_regulation_name() -> None:
    result = _cite(regulation="DFARS", clause_id="252.204-7012", clause_date="MAY 2024")
    assert result["citations"]["short"] == "DFARS 252.204-7012"
    assert result["citations"]["cfr"] == "48 C.F.R. § 252.204-7012"


# ----------------------------------------------------------------------
# Provenance and metadata
# ----------------------------------------------------------------------
def test_source_block_is_complete() -> None:
    source = _cite()["source"]
    assert source["url"] == SOURCE_URL
    assert source["effective_date"] == "2020-10-26"
    assert source["name"] == "eCFR"


def test_metadata_is_carried() -> None:
    result = _cite()
    assert result["regulation"] == "FAR"
    assert result["id"] == "52.204-26"
    assert result["type"] == "provision"
    assert result["prescribed_at"] == "4.2105(c)"
    assert result["clause_date"] == "OCT 2020"


def test_missing_title_still_yields_a_usable_citation() -> None:
    result = _cite(title=None)
    assert result["citations"]["short"] == "FAR 52.204-26"
    assert "(OCT 2020)" in result["citations"]["full"]


def test_citation_passes_the_provenance_gate() -> None:
    from far_mcp.provenance import require_source

    require_source(_cite())
