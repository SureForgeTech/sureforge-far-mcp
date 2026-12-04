"""Live smoke test of the eCFR parser (network required; skipped by default).

Run explicitly with:  pytest -m network
"""

from __future__ import annotations

import pytest

from far_mcp.http import SourceClient
from far_mcp.ingest.ecfr import EcfRClient, extract_clause_fields, parse_section_xml

pytestmark = pytest.mark.network


def test_fetch_and_parse_52_204_26() -> None:
    with SourceClient(pause=0.0) as c:
        ecfr = EcfRClient(c)
        xml_text = ecfr.section_xml("2025-06-01", "FAR", section="52.204-26")
    sections = parse_section_xml(xml_text, "FAR")
    assert sections, "expected at least one section"
    sec = sections[0]
    assert sec["citation"] == "52.204-26"
    assert sec["clause_date"] == "OCT 2020"
    assert "Covered Telecommunications" in sec["heading"]
    assert sec["clause_title"].startswith("Covered Telecommunications")
    fields = extract_clause_fields(sec["text"], sec["heading"], sec["clause_date"])
    assert fields["type"] == "provision"
    assert fields["prescribed_at"] == "4.2105(c)"


def test_versions_pagination() -> None:
    with SourceClient(pause=0.0) as c:
        spans = EcfRClient(c).versions()
    # Live count observed: 27,680 over 28 pages.
    assert len(spans) > 20_000
    ids = {s.identifier for s in spans}
    assert "52.204-26" in ids
    assert "252.204-7012" in ids
