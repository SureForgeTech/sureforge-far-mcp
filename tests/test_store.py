"""Store logic tests against a temporary database.

These run offline against synthetic rows, so they exercise date resolution,
coverage guards and unsupported-parameter reporting without needing the
ingested store (and without contending with a running ingest for the lock).
"""

from __future__ import annotations

import pytest

from far_mcp.schema import connect, rebuild_search_index, set_meta
from far_mcp.store import Store

FAR_URL = "https://www.ecfr.gov/current/title-48/chapter-1/52.204-26"


@pytest.fixture()
def store(tmp_path) -> Store:
    conn = connect(str(tmp_path / "test.db"))
    set_meta(conn, "ecfr_up_to_date_as_of", "2026-12-01")
    set_meta(conn, "ecfr_latest_amendment_date", "2026-11-19")

    conn.execute(
        """
        INSERT INTO clause (regulation, id, title, clause_date, type, prescribed_at,
                            alternates, source_url, retrieved_at)
        VALUES ('FAR', '52.204-26', 'Covered Telecommunications Equipment or Services—Representation',
                'OCT 2020', 'provision', '4.2105(c)', '[]', ?, '2026-12-01T00:00:00+00:00')
        """,
        (FAR_URL,),
    )
    # Two spans: an older one and the current one.
    conn.execute(
        """
        INSERT INTO version (regulation, clause_id, effective_from, effective_to,
                             source, agency, text, source_url, retrieved_at)
        VALUES ('FAR', '52.204-26', '2019-01-01', '2020-10-26', 'ecfr', '',
                'OLD TEXT version one', ?, '2026-12-01T00:00:00+00:00')
        """,
        (FAR_URL,),
    )
    conn.execute(
        """
        INSERT INTO version (regulation, clause_id, effective_from, effective_to,
                             source, agency, text, source_url, retrieved_at)
        VALUES ('FAR', '52.204-26', '2020-10-26', NULL, 'ecfr', '',
                'CURRENT TEXT version two', ?, '2026-12-01T00:00:00+00:00')
        """,
        (FAR_URL,),
    )
    conn.execute(
        """
        INSERT INTO matrix_entry (regulation, clause_id, alternate, effective_date,
                                  prescribed_at, kind, contract_type, applicability, source_url)
        VALUES ('FAR', '52.204-26', NULL, 'Oct 2020', '4.2105(c)', 'P', 'SAP', 'R', ?)
        """,
        (FAR_URL,),
    )
    conn.commit()
    rebuild_search_index(conn)
    conn.commit()
    return Store(conn)


# ----------------------------------------------------------------------
# as_of resolution
# ----------------------------------------------------------------------
def test_current_text_is_the_open_ended_span(store: Store) -> None:
    result = store.get_clause("52.204-26")
    assert result["text"] == "CURRENT TEXT version two"
    assert result["effective_from"] == "2020-10-26"
    assert result["effective_to"] is None


def test_as_of_date_selects_the_historical_span(store: Store) -> None:
    result = store.get_clause("52.204-26", as_of_date="2020-01-01")
    assert result["text"] == "OLD TEXT version one"
    assert result["effective_from"] == "2019-01-01"
    assert result["effective_to"] == "2020-10-26"
    assert result["source"]["as_of_date"] == "2020-01-01"


def test_as_of_on_the_boundary_date_uses_the_new_span(store: Store) -> None:
    # effective_to is exclusive: on 2020-10-26 the new span is in force.
    result = store.get_clause("52.204-26", as_of_date="2020-10-26")
    assert result["text"] == "CURRENT TEXT version two"


def test_as_of_past_the_source_coverage_is_rejected(store: Store) -> None:
    with pytest.raises(ValueError, match="past the eCFR coverage marker"):
        store.get_clause("52.204-26", as_of_date="2027-06-01")


def test_as_of_within_coverage_is_accepted(store: Store) -> None:
    result = store.get_clause("52.204-26", as_of_date="2026-12-01")
    assert result["text"] == "CURRENT TEXT version two"


def test_invalid_date_format_is_rejected(store: Store) -> None:
    with pytest.raises(ValueError, match="invalid date"):
        store.get_clause("52.204-26", as_of_date="01/02/2026")


def test_unknown_clause_raises_keyerror(store: Store) -> None:
    with pytest.raises(KeyError, match="run ingest first"):
        store.get_clause("52.999-99")


# ----------------------------------------------------------------------
# provenance on the way out
# ----------------------------------------------------------------------
def test_get_clause_result_is_sourced(store: Store) -> None:
    from far_mcp.provenance import require_source

    require_source(store.get_clause("52.204-26"))


def test_search_result_is_sourced(store: Store) -> None:
    from far_mcp.provenance import require_source

    result = store.search("Covered Telecommunications")
    require_source(result)
    assert result["count"] >= 1
    for hit in result["results"]:
        assert hit["source"]["url"]
        assert hit["source"]["effective_date"]


def test_search_returns_sensible_snippets(store: Store) -> None:
    result = store.search("Covered Telecommunications")
    assert result["count"] >= 1
    assert "…" in result["results"][0]["snippet"] or len(result["results"][0]["snippet"]) > 0


def test_search_with_part_filter(store: Store) -> None:
    assert store.search("Covered", part="52")["count"] >= 1
    assert store.search("Covered", part="99")["count"] == 0


def test_search_rejects_empty_query(store: Store) -> None:
    with pytest.raises(ValueError, match="non-empty"):
        store.search("   ")


# ----------------------------------------------------------------------
# applicable_clauses
# ----------------------------------------------------------------------
def test_applicable_clauses_honours_contract_type(store: Store) -> None:
    result = store.applicable_clauses("SAP")
    assert result["count"] == 1
    assert result["results"][0]["applicability"] == "R"
    assert result["results"][0]["applicability_meaning"] == "required for this contract type"


def test_applicable_clauses_reports_value_as_unapplied(store: Store) -> None:
    result = store.applicable_clauses("SAP", value=250_000)
    unsupported = result["unsupported_parameters"]["value"]
    assert unsupported["applied"] is False
    assert unsupported["requested"] == 250_000
    assert "No official source publishes dollar thresholds" in unsupported["reason"]
    # The count must be unchanged: filtering on value must not drop rows.
    assert result["count"] == store.applicable_clauses("SAP")["count"]


def test_applicable_clauses_reports_commercial_and_agency_as_unapplied(store: Store) -> None:
    result = store.applicable_clauses("SAP", commercial=True, agency="DoD")
    assert result["unsupported_parameters"]["commercial"]["applied"] is False
    assert result["unsupported_parameters"]["agency"]["applied"] is False


def test_applicable_clauses_is_case_insensitive(store: Store) -> None:
    assert store.applicable_clauses("sap")["count"] == 1


# ----------------------------------------------------------------------
# whats_new / freshness
# ----------------------------------------------------------------------
def test_whats_new_requires_a_date(store: Store) -> None:
    with pytest.raises(ValueError, match="date"):
        store.whats_new("not-a-date")


def test_whats_new_returns_zero_counts_when_nothing_matches(store: Store) -> None:
    # Synthetic spans in this fixture are 2019-01-01 and 2020-10-26, so a
    # since_date after both must yield no amendments, rules or RFO updates.
    result = store.whats_new("2026-06-01")
    assert result["counts"]["federal_register_rules"] == 0
    assert result["counts"]["ecfr_clause_amendments"] == 0
    assert result["counts"]["rfo_part_updates"] == 0
    assert result["source"]["effective_date"]


def test_whats_new_includes_amendments_after_the_cutoff(store: Store) -> None:
    result = store.whats_new("2020-01-01")
    amended = {a["id"] for a in result["ecfr_clause_amendments"]}
    assert "52.204-26" in amended
    for item in result["ecfr_clause_amendments"]:
        assert item["source"]["url"]
        assert item["source"]["effective_date"]


def test_source_freshness_reports_measured_markers(store: Store) -> None:
    freshness = store.source_freshness()
    assert freshness["ecfr_up_to_date_as_of"] == "2026-12-01"
    assert freshness["ecfr_latest_amendment_date"] == "2026-11-19"
    assert freshness["clauses"] == 1


# ----------------------------------------------------------------------
# list_reps_certs
# ----------------------------------------------------------------------
@pytest.fixture()
def reps_store(tmp_path) -> Store:
    """A store seeded with the clause titles this tool exists to enumerate."""
    conn = connect(str(tmp_path / "reps.db"))
    set_meta(conn, "ecfr_up_to_date_as_of", "2026-12-01")
    titles = {
        "52.204-8": "Annual Representations and Certifications",
        "52.212-3": "Offeror Representations and Certifications—Commercial Products and Commercial Services",
        "52.219-1": "Small Business Program Representations",
        "52.204-19": "Incorporation by Reference of Representations and Certifications",
        "52.219-28": "Postaward Small Business Program Rerepresentation",
        # Not part of the set: must be excluded.
        "52.216-1": "Type of Contract",
    }
    for cid, title in titles.items():
        conn.execute(
            """
            INSERT INTO clause (regulation, id, title, clause_date, type, prescribed_at,
                                alternates, source_url, retrieved_at)
            VALUES ('FAR', ?, ?, 'OCT 2020', 'provision', '4.1202(b)', '[]', ?, '2026-12-01T00:00:00+00:00')
            """,
            (cid, title, f"https://www.ecfr.gov/current/title-48/chapter-1/{cid}"),
        )
        conn.execute(
            """
            INSERT INTO version (regulation, clause_id, effective_from, effective_to,
                                 source, agency, text, source_url, retrieved_at)
            VALUES ('FAR', ?, '2020-10-26', NULL, 'ecfr', '', 'body text', ?, '2026-12-01T00:00:00+00:00')
            """,
            (cid, f"https://www.ecfr.gov/current/title-48/chapter-1/{cid}"),
        )
    conn.commit()
    return Store(conn)


def test_reps_certs_includes_plural_titles(reps_store: Store) -> None:
    """The named clauses must be present: the singular-only regex dropped them."""
    ids = {i["id"] for i in reps_store.list_reps_certs()["results"]}
    for required in ("52.204-8", "52.212-3", "52.219-1", "52.204-19"):
        assert required in ids, f"list_reps_certs omitted {required}"
    assert "52.216-1" not in ids, "list_reps_certs included a non-reps clause"


def test_reps_certs_labels_summaries_as_not_legal_text(reps_store: Store) -> None:
    result = reps_store.list_reps_certs()
    for item in result["results"]:
        assert item["summary_is_not_legal_text"] is True
        # No curated summary exists in this fixture: it must be null, never invented.
        assert item["summary"] is None
        assert item["summary_kind"] == "none_authored"
    assert "never regulation text" in result["note"]


def test_reps_certs_envelope_is_sourced(reps_store: Store) -> None:
    from far_mcp.provenance import require_source

    require_source(reps_store.list_reps_certs())
    for item in reps_store.list_reps_certs()["results"]:
        require_source({"regulation": item["regulation"], "citation": item["id"], "source": item["source"]})
