"""Tests for opensdmx.discovery – set_filters / reset_filters (pure logic, no HTTP)."""

from __future__ import annotations

import pytest
from opensdmx.discovery import (
    get_available_values,
    get_dimension_values,
    reset_filters,
    set_filters,
)


def _make_dataset(**dims) -> dict:
    """Build a minimal dataset dict for testing filter logic."""
    dimensions = {
        d: {"id": d, "position": i, "codelist_id": None}
        for i, d in enumerate(dims or ["FREQ", "GEO", "AGE"])
    }
    filters = {d: "." for d in dimensions}
    return {
        "df_id": "TEST_DF",
        "version": "1.0",
        "df_description": "Test dataset",
        "df_structure_id": "TEST_DSD",
        "dimensions": dimensions,
        "filters": filters,
    }


# ── set_filters ──────────────────────────────────────────────────────

def test_set_filters_basic():
    ds = _make_dataset(FREQ=0, GEO=1, AGE=2)
    result = set_filters(ds, FREQ="A", GEO="IT")
    assert result["filters"]["FREQ"] == "A"
    assert result["filters"]["GEO"] == "IT"
    assert result["filters"]["AGE"] == "."


def test_set_filters_case_insensitive():
    ds = _make_dataset(FREQ=0, GEO=1)
    result = set_filters(ds, freq="M", geo="DE")
    assert result["filters"]["FREQ"] == "M"
    assert result["filters"]["GEO"] == "DE"


def test_set_filters_returns_copy():
    ds = _make_dataset(FREQ=0, GEO=1)
    result = set_filters(ds, FREQ="A")
    assert result is not ds
    assert ds["filters"]["FREQ"] == "."  # original unchanged


def test_set_filters_list_value():
    ds = _make_dataset(GEO=0)
    result = set_filters(ds, GEO=["IT", "FR", "DE"])
    assert result["filters"]["GEO"] == ["IT", "FR", "DE"]


def test_set_filters_unknown_dimension_raises():
    """Unknown filters used to be dropped with a log line, which silently
    returned unfiltered data. They now fail loudly."""
    import pytest

    ds = _make_dataset(FREQ=0)
    with pytest.raises(ValueError, match="NONEXISTENT"):
        set_filters(ds, NONEXISTENT="X")


def test_set_filters_unknown_dimension_lists_available():
    import pytest

    ds = _make_dataset(FREQ=0)
    with pytest.raises(ValueError, match="Available: FREQ"):
        set_filters(ds, NONEXISTENT="X")


def test_set_filters_suggests_close_match():
    import pytest

    ds = _make_dataset(FREQ=0)
    with pytest.raises(ValueError, match="did you mean 'FREQ'"):
        set_filters(ds, FREQQ="A")


def test_set_filters_dash_matches_underscore():
    """CLI convention is dashes, SDMX ids use underscores."""
    ds = _make_dataset(NA_ITEM=0)
    result = set_filters(ds, **{"na-item": "B1GQ"})
    assert result["filters"]["NA_ITEM"] == "B1GQ"


def test_set_filters_underscore_still_works():
    ds = _make_dataset(NA_ITEM=0)
    assert set_filters(ds, na_item="B1GQ")["filters"]["NA_ITEM"] == "B1GQ"


def test_set_filters_exact_id_wins_over_normalised_collision():
    """SDMX ids are NCNames, so 'A-B' and 'A_B' may coexist and share a
    normalised form. Matching the exact id first keeps both addressable and
    stops the pair resolving to whichever was declared first."""
    ds = _make_dataset(**{"A-B": 0, "A_B": 1})
    assert set_filters(ds, **{"A-B": "X"})["filters"]["A-B"] == "X"
    assert set_filters(ds, **{"A_B": "Y"})["filters"]["A_B"] == "Y"


def test_set_filters_collision_resolves_case_insensitively():
    ds = _make_dataset(**{"A-B": 0, "A_B": 1})
    lower_dash = set_filters(ds, **{"a-b": "X"})["filters"]
    assert lower_dash["A-B"] == "X" and lower_dash["A_B"] == "."
    lower_under = set_filters(ds, **{"a_b": "Y"})["filters"]
    assert lower_under["A_B"] == "Y" and lower_under["A-B"] == "."


def test_set_filters_collision_does_not_break_other_dimensions():
    """A dataset merely containing such a pair stays usable."""
    ds = _make_dataset(**{"A-B": 0, "A_B": 1, "GEO": 2})
    assert set_filters(ds, geo="IT")["filters"]["GEO"] == "IT"


# ── get_dimension_values ─────────────────────────────────────────────

def test_get_dimension_values_case_insensitive():
    """get_dimension_values should accept dimension IDs regardless of case."""
    ds = _make_dataset(FREQ=0, GEO=1)
    # Add a codelist_id so it doesn't fail on missing codelist
    ds["dimensions"]["FREQ"]["codelist_id"] = None
    # Should raise ValueError for unknown dim, not for wrong case
    with pytest.raises(ValueError, match="not found"):
        get_dimension_values(ds, "NONEXISTENT")
    # Wrong case should NOT raise — it resolves to the actual key
    with pytest.raises(ValueError, match="not found"):
        get_dimension_values(ds, "NONEXISTENT_DIM")
    # Lowercase of existing dim should not raise ValueError
    try:
        get_dimension_values(ds, "freq")
    except ValueError as e:
        pytest.fail(f"get_dimension_values raised ValueError for 'freq': {e}")


# ── reset_filters ────────────────────────────────────────────────────

def test_reset_filters():
    ds = _make_dataset(FREQ=0, GEO=1)
    ds = set_filters(ds, FREQ="A", GEO="IT")
    result = reset_filters(ds)
    assert result["filters"]["FREQ"] == "."
    assert result["filters"]["GEO"] == "."


def test_reset_filters_returns_copy():
    ds = _make_dataset(FREQ=0)
    ds_filtered = set_filters(ds, FREQ="A")
    result = reset_filters(ds_filtered)
    assert result is not ds_filtered
    assert ds_filtered["filters"]["FREQ"] == "A"  # original unchanged


# ── contentconstraint 404 → availableconstraint fallback ─────────────────

import httpx
from unittest.mock import patch

_ISTAT_PROVIDER = {
    "name": "ISTAT",
    "base_url": "https://esploradati.istat.it/SDMXWS/rest",
    "agency_id": "IT1",
    "rate_limit": 15.0,
    "language": "it",
    "constraint_endpoint": "contentconstraint",
    "constraint_fallback_timeout": 30,
    "constraint_params": {"references": "none"},
}

_AVAILABLE_CONSTRAINT_XML = b"""<?xml version="1.0"?>
<message:Structure
  xmlns:message="http://www.sdmx.org/resources/sdmxml/schemas/v2_1/message"
  xmlns:common="http://www.sdmx.org/resources/sdmxml/schemas/v2_1/common">
  <message:Structures>
    <common:KeyValue id="FREQ"><common:Value>A</common:Value></common:KeyValue>
  </message:Structures>
</message:Structure>"""


def _istat_dataset():
    dims = {
        "FREQ": {"id": "FREQ", "position": 1, "codelist_id": "CL_FREQ"},
        "REF_AREA": {"id": "REF_AREA", "position": 2, "codelist_id": "CL_AREA"},
        "DATA_TYPE": {"id": "DATA_TYPE", "position": 3, "codelist_id": "CL_DATA"},
    }
    return {
        "df_id": "TEST_ISTAT_DF",
        "version": "1.0",
        "df_description": "Test ISTAT Dataset",
        "df_structure_id": "TEST_DSD",
        "dimensions": dims,
        "filters": {d: "." for d in dims},
    }


def _http_404():
    req = httpx.Request("GET", "http://x")
    resp = httpx.Response(404, request=req)
    return httpx.HTTPStatusError("404", request=req, response=resp)


def test_get_available_values_contentconstraint_200():
    """contentconstraint returns 200 — normal path, no fallback."""
    from opensdmx.discovery import get_available_values

    fake_parsed = {"FREQ": ["A"], "DATA_TYPE": ["VAL1"]}

    with patch("opensdmx.discovery.get_provider", return_value=_ISTAT_PROVIDER), \
         patch("opensdmx.db_cache.get_cached_available_constraints", return_value=None), \
         patch("opensdmx.db_cache.save_available_constraints"), \
         patch("opensdmx.discovery.sdmx_request_xml", return_value=b"<xml/>") as mock_req, \
         patch("opensdmx.discovery._parse_constraint_xml", return_value=fake_parsed):
        result = get_available_values(_istat_dataset())

    assert set(result.keys()) == {"FREQ", "DATA_TYPE"}
    called_path = mock_req.call_args[0][0]
    assert called_path.startswith("contentconstraint/")


def test_availableconstraint_parse_error_retries_without_references():
    provider = {
        **_ISTAT_PROVIDER,
        "constraint_endpoint": "availableconstraint",
        "constraint_params": {"references": "none", "mode": "available"},
    }

    with patch("opensdmx.discovery.get_provider", return_value=provider), \
         patch("opensdmx.db_cache.get_cached_available_constraints", return_value=None), \
         patch("opensdmx.db_cache.save_available_constraints"), \
         patch(
             "opensdmx.discovery.sdmx_request_xml",
             side_effect=[b"<not-xml", _AVAILABLE_CONSTRAINT_XML],
         ) as mock_req:
        result = get_available_values(_istat_dataset())

    assert result["FREQ"].to_series().to_list() == ["A"]
    assert mock_req.call_count == 2
    assert mock_req.call_args_list[0].kwargs["references"] == "none"
    assert mock_req.call_args_list[0].kwargs["mode"] == "available"
    assert "references" not in mock_req.call_args_list[1].kwargs
    assert mock_req.call_args_list[1].kwargs["mode"] == "available"


def test_availableconstraint_valid_xml_does_not_retry():
    provider = {
        **_ISTAT_PROVIDER,
        "constraint_endpoint": "availableconstraint",
        "constraint_params": {"references": "none"},
    }

    with patch("opensdmx.discovery.get_provider", return_value=provider), \
         patch("opensdmx.db_cache.get_cached_available_constraints", return_value=None), \
         patch("opensdmx.db_cache.save_available_constraints"), \
         patch(
             "opensdmx.discovery.sdmx_request_xml",
             return_value=_AVAILABLE_CONSTRAINT_XML,
         ) as mock_req:
        result = get_available_values(_istat_dataset())

    assert result["FREQ"].to_series().to_list() == ["A"]
    assert mock_req.call_count == 1
    assert mock_req.call_args.kwargs["references"] == "none"


def test_contentconstraint_parse_error_does_not_retry():
    with patch("opensdmx.discovery.get_provider", return_value=_ISTAT_PROVIDER), \
         patch("opensdmx.db_cache.get_cached_available_constraints", return_value=None), \
         patch("opensdmx.db_cache.save_available_constraints"), \
         patch("opensdmx.discovery.sdmx_request_xml", return_value=b"<not-xml") as mock_req:
        result = get_available_values(_istat_dataset())

    assert result == {}
    assert mock_req.call_count == 1


def test_availableconstraint_without_references_parse_error_does_not_retry():
    provider = {
        **_ISTAT_PROVIDER,
        "constraint_endpoint": "availableconstraint",
        "constraint_params": {},
    }

    with patch("opensdmx.discovery.get_provider", return_value=provider), \
         patch("opensdmx.db_cache.get_cached_available_constraints", return_value=None), \
         patch("opensdmx.db_cache.save_available_constraints"), \
         patch("opensdmx.discovery.sdmx_request_xml", return_value=b"<not-xml") as mock_req:
        result = get_available_values(_istat_dataset())

    assert result == {}
    assert mock_req.call_count == 1


def test_availableconstraint_retry_parse_error_stops_after_second_attempt(caplog):
    provider = {
        **_ISTAT_PROVIDER,
        "constraint_endpoint": "availableconstraint",
        "constraint_params": {"references": "none"},
    }

    with patch("opensdmx.discovery.get_provider", return_value=provider), \
         patch("opensdmx.db_cache.get_cached_available_constraints", return_value=None), \
         patch("opensdmx.db_cache.save_available_constraints"), \
         patch(
             "opensdmx.discovery.sdmx_request_xml",
             side_effect=[b"<first-bad", b"<second-bad"],
         ) as mock_req:
        result = get_available_values(_istat_dataset())

    assert result == {}
    assert mock_req.call_count == 2
    assert "Could not retrieve available values" in caplog.text


def test_get_available_values_contentconstraint_404_fallback_success():
    """contentconstraint returns 404 → falls back to availableconstraint successfully."""
    from opensdmx.discovery import get_available_values

    fallback_parsed = {"FREQ": ["A"], "REF_AREA": ["082053", "ITG12"], "DATA_TYPE": ["INC"]}

    def fake_request(path, **kwargs):
        if "contentconstraint" in path:
            raise _http_404()
        return b"<xml/>"

    with patch("opensdmx.discovery.get_provider", return_value=_ISTAT_PROVIDER), \
         patch("opensdmx.db_cache.get_cached_available_constraints", return_value=None), \
         patch("opensdmx.db_cache.save_available_constraints"), \
         patch("opensdmx.discovery.sdmx_request_xml", side_effect=fake_request), \
         patch("opensdmx.discovery._parse_constraint_xml", return_value=fallback_parsed):
        result = get_available_values(_istat_dataset())

    assert "REF_AREA" in result
    assert result["REF_AREA"].to_series().to_list() == ["082053", "ITG12"]


def test_get_available_values_contentconstraint_404_both_fallbacks_timeout():
    """contentconstraint 404 → availableconstraint timeout → serieskeysonly timeout → ConstraintsTimeout raised."""
    from opensdmx.discovery import ConstraintsTimeout, get_available_values

    def fake_xml_request(path, **kwargs):
        if "contentconstraint" in path:
            raise _http_404()
        raise httpx.TimeoutException("timeout")

    with patch("opensdmx.discovery.get_provider", return_value=_ISTAT_PROVIDER), \
         patch("opensdmx.db_cache.get_cached_available_constraints", return_value=None), \
         patch("opensdmx.db_cache.save_available_constraints"), \
         patch("opensdmx.discovery.sdmx_request_xml", side_effect=fake_xml_request), \
         patch("opensdmx.base.sdmx_request", side_effect=httpx.TimeoutException("timeout")):
        with pytest.raises(ConstraintsTimeout):
            get_available_values(_istat_dataset())


# ── _parse_serieskeys_xml ─────────────────────────────────────────────

_SERIESKEYS_XML = b"""<?xml version="1.0" encoding="utf-8"?>
<message:GenericData
  xmlns:generic="http://www.sdmx.org/resources/sdmxml/schemas/v2_1/data/generic"
  xmlns:message="http://www.sdmx.org/resources/sdmxml/schemas/v2_1/message">
  <message:DataSet>
    <generic:Series>
      <generic:SeriesKey>
        <generic:Value id="FREQ" value="A"/>
        <generic:Value id="REF_AREA" value="082053"/>
        <generic:Value id="DATA_TYPE" value="KILLINJ"/>
        <generic:Value id="RESULT" value="F"/>
      </generic:SeriesKey>
    </generic:Series>
    <generic:Series>
      <generic:SeriesKey>
        <generic:Value id="FREQ" value="A"/>
        <generic:Value id="REF_AREA" value="082053"/>
        <generic:Value id="DATA_TYPE" value="KILLINJ"/>
        <generic:Value id="RESULT" value="M"/>
      </generic:SeriesKey>
    </generic:Series>
    <generic:Series>
      <generic:SeriesKey>
        <generic:Value id="FREQ" value="A"/>
        <generic:Value id="REF_AREA" value="082053"/>
        <generic:Value id="DATA_TYPE" value="ROADACC"/>
        <generic:Value id="RESULT" value="9"/>
      </generic:SeriesKey>
    </generic:Series>
  </message:DataSet>
</message:GenericData>"""


def test_parse_serieskeys_xml():
    from opensdmx.discovery import _parse_serieskeys_xml
    result = _parse_serieskeys_xml(_SERIESKEYS_XML)
    assert result["FREQ"] == ["A"]
    assert result["REF_AREA"] == ["082053"]
    assert result["DATA_TYPE"] == ["KILLINJ", "ROADACC"]
    assert result["RESULT"] == ["9", "F", "M"]


def test_get_available_values_serieskeysonly_fallback():
    """contentconstraint 404 → availableconstraint timeout → serieskeysonly succeeds."""
    from unittest.mock import MagicMock
    from opensdmx.discovery import get_available_values

    def fake_xml_request(path, **kwargs):
        if "contentconstraint" in path:
            raise _http_404()
        raise httpx.TimeoutException("timeout")

    fake_resp = MagicMock()
    fake_resp.content = _SERIESKEYS_XML

    with patch("opensdmx.discovery.get_provider", return_value=_ISTAT_PROVIDER), \
         patch("opensdmx.db_cache.get_cached_available_constraints", return_value=None), \
         patch("opensdmx.db_cache.save_available_constraints"), \
         patch("opensdmx.discovery.sdmx_request_xml", side_effect=fake_xml_request), \
         patch("opensdmx.base.sdmx_request", return_value=fake_resp):
        result = get_available_values(_istat_dataset())

    assert "FREQ" in result
    assert "DATA_TYPE" in result
    assert result["DATA_TYPE"].to_series().to_list() == ["KILLINJ", "ROADACC"]


# ── get_dimension_values — language handling ──────────────────────────

_BILINGUAL_CODELIST_XML = b"""<?xml version="1.0" encoding="utf-8"?>
<message:Structure
  xmlns:message="http://www.sdmx.org/resources/sdmxml/schemas/v2_1/message"
  xmlns:structure="http://www.sdmx.org/resources/sdmxml/schemas/v2_1/structure"
  xmlns:common="http://www.sdmx.org/resources/sdmxml/schemas/v2_1/common"
  xmlns:xml="http://www.w3.org/XML/1998/namespace">
  <message:Structures>
    <structure:Codelists>
      <structure:Codelist id="CL_TIPO_ALLOGGIO2" agencyID="IT1" version="1.0">
        <common:Name xml:lang="en">Accommodation type</common:Name>
        <common:Name xml:lang="it">Tipo di alloggio</common:Name>
        <structure:Code id="ALL">
          <common:Name xml:lang="it">totale esercizi ricettivi</common:Name>
          <common:Name xml:lang="en">total collective accommodation establishments</common:Name>
        </structure:Code>
        <structure:Code id="HOTELLIKE">
          <common:Name xml:lang="it">esercizi alberghieri</common:Name>
          <common:Name xml:lang="en">hotels and similar establishments</common:Name>
        </structure:Code>
      </structure:Codelist>
    </structure:Codelists>
  </message:Structures>
</message:Structure>
"""

_EUROSTAT_PROVIDER = {
    "name": "Eurostat",
    "base_url": "https://ec.europa.eu/eurostat/api/dissemination/sdmx/2.1",
    "agency_id": "ESTAT",
    "rate_limit": 0.5,
    "language": "en",
}


def _dataset_with_codelist(codelist_id: str = "CL_TIPO_ALLOGGIO2") -> dict:
    dims = {"TYPE_ACCOMMODATION": {"id": "TYPE_ACCOMMODATION", "position": 1, "codelist_id": codelist_id}}
    return {
        "df_id": "TEST_DF",
        "version": "1.0",
        "df_description": "Test",
        "df_structure_id": "TEST_DSD",
        "dimensions": dims,
        "filters": {"TYPE_ACCOMMODATION": "."},
    }


def test_get_dimension_values_returns_italian_labels():
    """With provider language='it', labels must come from xml:lang='it'."""
    from opensdmx.discovery import get_dimension_values

    saved_keys = []

    def fake_save(key, records):
        saved_keys.append(key)

    with patch("opensdmx.discovery.get_provider", return_value=_ISTAT_PROVIDER), \
         patch("opensdmx.discovery.sdmx_request_xml", return_value=_BILINGUAL_CODELIST_XML), \
         patch("opensdmx.db_cache.get_cached_codelist_values", return_value=None), \
         patch("opensdmx.db_cache.save_codelist_values", side_effect=fake_save):
        df = get_dimension_values(_dataset_with_codelist(), "TYPE_ACCOMMODATION")

    names = dict(zip(df["id"].to_list(), df["name"].to_list()))
    assert names["ALL"] == "totale esercizi ricettivi"
    assert names["HOTELLIKE"] == "esercizi alberghieri"
    assert saved_keys == ["CL_TIPO_ALLOGGIO2:it"]


@pytest.mark.parametrize("language", ["en", "fr"])
def test_get_dimension_values_returns_english_labels(language):
    """English wins even when it is second and the requested language is absent."""
    from opensdmx.discovery import get_dimension_values

    provider = {**_EUROSTAT_PROVIDER, "language": language}
    with patch("opensdmx.discovery.get_provider", return_value=provider), \
         patch("opensdmx.discovery.sdmx_request_xml", return_value=_BILINGUAL_CODELIST_XML), \
         patch("opensdmx.db_cache.get_cached_codelist_values", return_value=None), \
         patch("opensdmx.db_cache.save_codelist_values"):
        df = get_dimension_values(_dataset_with_codelist(), "TYPE_ACCOMMODATION")

    names = dict(zip(df["id"].to_list(), df["name"].to_list()))
    assert names["ALL"] == "total collective accommodation establishments"
    assert names["HOTELLIKE"] == "hotels and similar establishments"


def test_get_dimension_values_cache_keys_differ_by_language():
    """Cache key must include language so Italian and English sessions don't share entries."""
    from opensdmx.discovery import get_dimension_values

    keys_used = []

    def fake_get_cache(key):
        keys_used.append(key)
        return None

    with patch("opensdmx.discovery.get_provider", return_value=_ISTAT_PROVIDER), \
         patch("opensdmx.discovery.sdmx_request_xml", return_value=_BILINGUAL_CODELIST_XML), \
         patch("opensdmx.db_cache.get_cached_codelist_values", side_effect=fake_get_cache), \
         patch("opensdmx.db_cache.save_codelist_values"):
        get_dimension_values(_dataset_with_codelist(), "TYPE_ACCOMMODATION")

    with patch("opensdmx.discovery.get_provider", return_value=_EUROSTAT_PROVIDER), \
         patch("opensdmx.discovery.sdmx_request_xml", return_value=_BILINGUAL_CODELIST_XML), \
         patch("opensdmx.db_cache.get_cached_codelist_values", side_effect=fake_get_cache), \
         patch("opensdmx.db_cache.save_codelist_values"):
        get_dimension_values(_dataset_with_codelist(), "TYPE_ACCOMMODATION")

    assert keys_used[0] == "CL_TIPO_ALLOGGIO2:it"
    assert keys_used[1] == "CL_TIPO_ALLOGGIO2:en"
    assert keys_used[0] != keys_used[1]


# ── search_dataset AND/OR fallback ───────────────────────────────────

import polars as pl  # noqa: E402
from opensdmx.discovery import _token_match_expr, search_dataset  # noqa: E402


def _fake_catalog() -> pl.DataFrame:
    return pl.DataFrame(
        {
            "df_id": ["UNEMP", "BIRTHS", "GDP"],
            "version": ["1.0", "1.0", "1.0"],
            "df_description": [
                "Unemployment rate by age",
                "Live births by region",
                "Gross domestic product",
            ],
            "df_structure_id": ["DSD_U", "DSD_B", "DSD_G"],
        }
    )


def _fake_context(rows: dict[str, str] | None = None) -> pl.DataFrame:
    """Category-context frame as category_context() returns it."""
    rows = rows or {}
    return pl.DataFrame(
        {
            "df_id": list(rows.keys()),
            "cat_context": list(rows.values()),
            "cat_primary": list(rows.values()),
        },
        schema={"df_id": pl.Utf8, "cat_context": pl.Utf8, "cat_primary": pl.Utf8},
    )


def _search_with_context(keyword: str, context: pl.DataFrame, catalog=None):
    catalog = _fake_catalog() if catalog is None else catalog
    with patch("opensdmx.discovery.all_available", return_value=catalog), \
         patch("opensdmx.categories.category_context", return_value=context):
        return search_dataset(keyword)


def test_search_matches_category_context():
    """A leaf title is reachable through the name of its category."""
    res = _search_with_context("unemployment", _fake_context({"GDP": "Unemployment monthly"}))
    assert "GDP" in res["df_id"].to_list()


def test_search_ranks_own_title_above_category_match():
    """Category context is weaker evidence than the dataflow's own title."""
    res = _search_with_context("unemployment", _fake_context({"GDP": "Unemployment monthly"}))
    rows = res.iter_rows(named=True)
    scores = {r["df_id"]: r["score"] for r in rows}
    assert scores["UNEMP"] > scores["GDP"]


def test_search_without_category_cache_is_unchanged():
    """Empty context frame → byte-identical behaviour to before the feature."""
    with_ctx = _search_with_context("unemployment age", _fake_context())
    with patch("opensdmx.discovery.all_available", return_value=_fake_catalog()), \
         patch("opensdmx.categories.category_context", side_effect=FileNotFoundError):
        broken = search_dataset("unemployment age")
    assert with_ctx["df_id"].to_list() == ["UNEMP"]
    assert broken["df_id"].to_list() == ["UNEMP"]


def test_search_context_does_not_duplicate_rows():
    """One row per dataflow even though a dataflow can sit in several categories."""
    res = _search_with_context("births", _fake_context({"BIRTHS": "Population Demography"}))
    assert res["df_id"].to_list().count("BIRTHS") == 1


def test_search_and_match_all_tokens():
    """All tokens present → AND path returns the single matching row."""
    with patch("opensdmx.discovery.all_available", return_value=_fake_catalog()):
        res = search_dataset("unemployment age")
    assert res["df_id"].to_list() == ["UNEMP"]


def test_search_or_fallback_when_and_empty():
    """One token missing → AND is empty, OR fallback still finds partial matches."""
    with patch("opensdmx.discovery.all_available", return_value=_fake_catalog()):
        res = search_dataset("unemployment nonexistenttoken")
    # AND would be empty (no row has 'nonexistenttoken'); OR must recover UNEMP.
    assert "UNEMP" in res["df_id"].to_list()


def test_search_or_fallback_ranks_full_match_first():
    """OR fallback keeps the row matching more tokens on top via the relevance score."""
    with patch("opensdmx.discovery.all_available", return_value=_fake_catalog()):
        # 'births' matches only BIRTHS; 'region' matches only BIRTHS too → both in BIRTHS.
        # 'gross' matches only GDP. AND is empty; OR returns BIRTHS + GDP, BIRTHS first.
        res = search_dataset("births region gross")
    ids = res["df_id"].to_list()
    assert set(ids) == {"BIRTHS", "GDP"}
    assert ids[0] == "BIRTHS"


def test_search_or_fallback_prioritizes_token_coverage():
    """A multi-token match outranks repeated occurrences of one token."""
    catalog = pl.DataFrame(
        {
            "df_id": ["REPEATED", "COVERED"],
            "version": ["1.0", "1.0"],
            "df_description": ["alpha " * 20, "alpha beta"],
            "df_structure_id": ["DSD_R", "DSD_C"],
        }
    )
    with patch("opensdmx.discovery.all_available", return_value=catalog):
        res = search_dataset("alpha beta missing")
    assert res["df_id"].to_list() == ["COVERED", "REPEATED"]


def test_search_or_fallback_counts_null_descriptions_as_no_match():
    """A null description does not erase token coverage from a matching ID."""
    catalog = pl.DataFrame(
        {
            "df_id": ["ALPHA_BETA", "ALPHA"],
            "version": ["1.0", "1.0"],
            "df_description": [None, "alpha"],
            "df_structure_id": ["DSD_AB", "DSD_A"],
        }
    )
    with patch("opensdmx.discovery.all_available", return_value=catalog):
        res = search_dataset("alpha beta missing")
    assert res["df_id"].to_list()[0] == "ALPHA_BETA"


def test_search_treats_regex_characters_as_literal_tokens():
    """User tokens are literal text rather than regular expressions."""
    catalog = _fake_catalog().with_columns(
        pl.when(pl.col("df_id") == "GDP")
        .then(pl.lit("GDP [provisional]"))
        .otherwise(pl.col("df_description"))
        .alias("df_description")
    )
    with patch("opensdmx.discovery.all_available", return_value=catalog):
        res = search_dataset("[")
    assert res["df_id"].to_list() == ["GDP"]


def test_token_match_expr_normalizes_token_case():
    """The helper remains case-insensitive when used independently."""
    df = pl.DataFrame({"df_id": ["UPPER"], "df_description": ["Example"]})
    assert df.filter(_token_match_expr("UPPER")).height == 1


def test_search_no_match_returns_empty():
    """No token matches anything → empty result even after OR fallback."""
    with patch("opensdmx.discovery.all_available", return_value=_fake_catalog()):
        res = search_dataset("zzz qqq")
    assert res.is_empty()


# --- _keyword_annotation (LAYOUT_DATAFLOW_KEYWORDS ingestion) --------------

def _df_node(annotations_xml: str = "", name: str = "Superfici"):
    """Build a <Dataflow> lxml element with optional annotations block."""
    from lxml import etree

    xml = (
        '<str:Dataflow xmlns:str="s" xmlns:com="c" '
        'xmlns:xml="http://www.w3.org/XML/1998/namespace" id="DF" agencyID="IT1">'
        f"{annotations_xml}"
        f'<com:Name xml:lang="it">{name}</com:Name>'
        "</str:Dataflow>"
    )
    return etree.fromstring(xml.encode())


_KEYWORDS_ANN = (
    "<com:Annotations>"
    "<com:Annotation><com:AnnotationType>LAST_UPDATE</com:AnnotationType>"
    "<com:AnnotationTitle>2024</com:AnnotationTitle></com:Annotation>"
    "<com:Annotation>"
    "<com:AnnotationType>LAYOUT_DATAFLOW_KEYWORDS</com:AnnotationType>"
    '<com:AnnotationText xml:lang="it">Coltivazione+regione, provincia, comune</com:AnnotationText>'
    '<com:AnnotationText xml:lang="en">Crop+region, province</com:AnnotationText>'
    "</com:Annotation></com:Annotations>"
)


def test_keyword_annotation_prefers_requested_language():
    from opensdmx.discovery import _keyword_annotation

    node = _df_node(_KEYWORDS_ANN)
    assert _keyword_annotation(node, "LAYOUT_DATAFLOW_KEYWORDS", "it") == (
        "Coltivazione+regione, provincia, comune"
    )
    assert _keyword_annotation(node, "LAYOUT_DATAFLOW_KEYWORDS", "en") == "Crop+region, province"


def test_keyword_annotation_falls_back_to_english():
    from opensdmx.discovery import _keyword_annotation

    node = _df_node(_KEYWORDS_ANN)
    # A language that isn't present falls back to English.
    assert _keyword_annotation(node, "LAYOUT_DATAFLOW_KEYWORDS", "fr") == "Crop+region, province"


def test_keyword_annotation_absent_returns_none():
    from opensdmx.discovery import _keyword_annotation

    # No annotations block at all.
    assert _keyword_annotation(_df_node(), "LAYOUT_DATAFLOW_KEYWORDS", "it") is None
    # Annotations present but not the requested type.
    assert _keyword_annotation(_df_node(_KEYWORDS_ANN), "NOPE", "it") is None


# --- _annotations (single-pass reader) -------------------------------------

_PRESENCE_ANN = (
    "<com:Annotations>"
    "<com:Annotation><com:AnnotationType>READY_FOR_PRODUCTION</com:AnnotationType>"
    "</com:Annotation>"
    "<com:Annotation><com:AnnotationType>LINkEDDATAFLOWNODE</com:AnnotationType>"
    "<com:AnnotationTitle>node-7</com:AnnotationTitle></com:Annotation>"
    "</com:Annotations>"
)


def test_annotations_reads_title_field():
    from opensdmx.discovery import _annotations

    # LAST_UPDATE carries its value in AnnotationTitle, not AnnotationText —
    # the old text-only reader returned None here.
    anns = _annotations(_df_node(_KEYWORDS_ANN), "it")
    assert anns["LAST_UPDATE"].title == "2024"
    assert anns["LAST_UPDATE"].text is None


def test_annotations_language_fallback_on_text():
    from opensdmx.discovery import _annotations

    anns = _annotations(_df_node(_KEYWORDS_ANN), "fr")  # fr absent → en
    assert anns["LAYOUT_DATAFLOW_KEYWORDS"].text == "Crop+region, province"


def test_annotations_presence_only_and_literal_type():
    from opensdmx.discovery import _annotations

    anns = _annotations(_df_node(_PRESENCE_ANN), "it")
    # present but empty → all-None Annotation, membership still answers
    assert "READY_FOR_PRODUCTION" in anns
    assert anns["READY_FOR_PRODUCTION"] == (None, None, None)
    # literal type string (lowercase k) is not normalised
    assert anns["LINkEDDATAFLOWNODE"].title == "node-7"


def test_annotations_no_annotations_is_empty():
    from opensdmx.discovery import _annotations

    assert _annotations(_df_node(), "it") == {}


def test_annotation_value_resolves_by_config_key():
    from opensdmx.discovery import _annotation_value, _annotations

    anns = _annotations(_df_node(_KEYWORDS_ANN), "it")
    config = {
        "keywords": {"type": "LAYOUT_DATAFLOW_KEYWORDS", "value": "text"},
        "updated": {"type": "LAST_UPDATE", "value": "title"},
        "ready": {"type": "READY_FOR_PRODUCTION", "value": "presence"},
        "absent": {"type": "NOPE", "value": "text"},
    }
    assert _annotation_value(anns, config, "keywords") == "Coltivazione+regione, provincia, comune"
    assert _annotation_value(anns, config, "updated") == "2024"
    assert _annotation_value(anns, config, "absent") is None
    assert _annotation_value(anns, config, "unknown-key") is None
    # presence resolves to "true" when the annotation is present
    ready = _annotations(_df_node(_PRESENCE_ANN), "it")
    assert _annotation_value(ready, config, "ready") == "true"


def test_annotation_value_tolerates_malformed_config():
    from opensdmx.discovery import _annotation_value, _annotations

    anns = _annotations(_df_node(_KEYWORDS_ANN), "it")
    # spec not a dict, missing type, and an unknown/dangerous value field all → None
    assert _annotation_value(anns, {"k": "LAYOUT_DATAFLOW_KEYWORDS"}, "k") is None
    assert _annotation_value(anns, {"k": {"value": "text"}}, "k") is None
    assert (
        _annotation_value(
            anns, {"k": {"type": "LAYOUT_DATAFLOW_KEYWORDS", "value": "__class__"}}, "k"
        )
        is None
    )


def test_cached_dataflows_backfills_df_keywords(tmp_path):
    """A legacy cache lacking df_keywords still yields the column (schema stability)."""
    from opensdmx import discovery

    legacy = pl.DataFrame(
        {
            "df_id": ["OLD"],
            "version": ["1.0"],
            "df_description": ["Legacy dataset"],
            "df_structure_id": ["DSD"],
            "has_constraint": [True],
            # Without it the catalog is rebuilt, not backfilled.
            "df_structure_agency": pl.Series([None], dtype=pl.Utf8),
        }
    )
    cache_file = tmp_path / "dataflows.parquet"
    legacy.write_parquet(cache_file)

    with patch.object(discovery, "_dataflow_cache_path", return_value=cache_file), \
         patch.object(discovery, "DATAFLOWS_CACHE_TTL", 10**9):
        loaded = discovery._load_cached_dataflows()

    assert loaded is not None
    # Every optional catalog column is backfilled null on a legacy cache.
    for col in (
        "df_keywords", "df_last_update", "df_notes", "df_bulk_files", "df_geo_dim", "df_layout",
        "df_sdmx_description",
    ):
        assert col in loaded.columns
        assert loaded[col].to_list() == [None]


_CATALOG_ANN = (
    "<com:Annotations>"
    "<com:Annotation><com:AnnotationType>LAST_UPDATE</com:AnnotationType>"
    "<com:AnnotationTitle>2026-07-22T08:34:26.801Z</com:AnnotationTitle></com:Annotation>"
    "<com:Annotation><com:AnnotationType>DATAFLOW_NOTES</com:AnnotationType>"
    "<com:AnnotationTitle>DATAFLOW_NOTES</com:AnnotationTitle>"
    '<com:AnnotationText xml:lang="it">Dati provinciali non confrontabili dal 2017</com:AnnotationText>'
    "</com:Annotation>"
    "<com:Annotation><com:AnnotationType>ATTACHED_DATA_FILES</com:AnnotationType>"
    '<com:AnnotationText xml:lang="it">https://x/full.csv.zip|DOWNLOAD_ZIP</com:AnnotationText>'
    "</com:Annotation>"
    "<com:Annotation><com:AnnotationType>GEO_ID</com:AnnotationType>"
    "<com:AnnotationTitle>RESIDENCE_TERR</com:AnnotationTitle></com:Annotation>"
    "</com:Annotations>"
)


def test_annotation_value_resolves_catalog_fields():
    from opensdmx.discovery import _annotation_value, _annotations

    anns = _annotations(_df_node(_CATALOG_ANN), "it")
    config = {
        "last_update": {"type": "LAST_UPDATE", "value": "title"},
        "notes": {"type": "DATAFLOW_NOTES", "value": "text"},
        "bulk_files": {"type": "ATTACHED_DATA_FILES", "value": "text"},
        "geo_dim": {"type": "GEO_ID", "value": "title"},
    }
    # last_update reads the title; notes/bulk read the text, not the literal title label
    assert _annotation_value(anns, config, "last_update") == "2026-07-22T08:34:26.801Z"
    assert _annotation_value(anns, config, "notes") == "Dati provinciali non confrontabili dal 2017"
    assert _annotation_value(anns, config, "bulk_files") == "https://x/full.csv.zip|DOWNLOAD_ZIP"
    assert _annotation_value(anns, config, "geo_dim") == "RESIDENCE_TERR"
    # absent annotation → None
    assert _annotation_value(_annotations(_df_node(), "it"), config, "notes") is None


# ── BM25 ranking (opensdmx.ranking) ───────────────────────────────────

def test_tokenize_splits_on_underscore():
    """`\\w` swallows underscores, which would make UNE_RT_M a single term.

    Dataflow ids are underscore-separated on every provider, so a query for
    "une" could never match the id exactly and the id boost would be dead.
    """
    from opensdmx.ranking import tokenize

    assert tokenize("UNE_RT_M") == ["une", "rt", "m"]
    assert tokenize("151_914_DF_DCCV") == ["151", "914", "df", "dccv"]


def test_rare_token_outweighs_common_one():
    """The old scorer weighed every token the same, so a stopword counted
    like the topic. idf must break that tie."""
    from opensdmx.ranking import BM25Index

    docs = ["tasso di disoccupazione"] + ["tasso di occupazione"] * 50
    index = BM25Index(docs, [f"D{i}" for i in range(len(docs))])
    scores = index.scores("tasso di disoccupazione")

    assert scores[0] > scores[1]


def test_long_document_does_not_win_on_length_alone():
    """Occurrences used to be summed with no denominator, so a long title
    outranked a short exact one."""
    from opensdmx.ranking import BM25Index

    docs = ["unemployment rate", "unemployment " * 40]
    index = BM25Index(docs, ["SHORT", "LONG"])
    scores = index.scores("unemployment rate")

    assert scores[0] > scores[1]


def test_prefix_expansion_keeps_substring_search_working():
    """`search comun` must still reach "comuni": whole-token BM25 alone would
    return nothing, which is a documented capability in `search --help`."""
    from opensdmx.ranking import BM25Index

    index = BM25Index(["dati comunali", "prezzi"], ["A", "B"])
    scores = index.scores("comun")

    assert scores[0] > 0
    assert scores[1] == 0


def test_exact_match_outranks_prefix_match():
    from opensdmx.ranking import BM25Index

    index = BM25Index(["comun", "comunali"], ["EXACT", "PREFIX"])
    scores = index.scores("comun")

    assert scores[0] > scores[1]


def test_empty_corpus_does_not_produce_nan_scores():
    """mean() of an empty array is NaN and NaN is truthy, so an unguarded
    `or 1.0` would silently make every score NaN."""
    from opensdmx.ranking import BM25Index

    index = BM25Index([], [])

    assert index.avgdl == 1.0
    assert index.scores("anything").tolist() == []


def test_rank_scores_candidates_using_full_catalog_idf():
    """idf belongs to the corpus. Building the index on the candidate set
    would flatten it: every candidate contains the query terms by definition."""
    import polars as pl

    from opensdmx.ranking import rank

    catalog = pl.DataFrame(
        {"df_id": ["A", "B", "C"], "df_description": ["rare topic", "common", "common"]}
    )
    candidates = catalog.filter(pl.col("df_id") == "A")
    ranked = rank(catalog, candidates, "rare", text_columns=["df_description"])

    assert ranked.height == 1
    assert ranked["score"][0] > 0


def test_rank_keeps_every_candidate_even_when_unscored():
    """The caller committed to a result count; unscored rows sort last rather
    than disappearing."""
    import polars as pl

    from opensdmx.ranking import rank

    catalog = pl.DataFrame({"df_id": ["A", "B"], "df_description": ["alpha", "beta"]})
    ranked = rank(catalog, catalog, "alpha", text_columns=["df_description"])

    assert ranked.height == 2
    assert ranked["df_id"].to_list() == ["A", "B"]
    assert ranked["score"][1] == 0.0


def test_search_punctuation_only_query_falls_back_to_substring():
    """`search "["` has no word characters, so BM25 cannot rank it."""
    catalog = pl.DataFrame(
        {
            "df_id": ["GDP"],
            "version": ["1.0"],
            "df_description": ["Gross [domestic] product"],
            "df_structure_id": ["DSD"],
        }
    )
    with patch("opensdmx.discovery.all_available", return_value=catalog):
        res = search_dataset("[")

    assert res["df_id"].to_list() == ["GDP"]
    assert res["score"].dtype == pl.Float32


def test_field_boost_uses_the_same_matching_as_scoring():
    """The boosts must recognise a term exactly when BM25 does.

    They used to test plain containment (`t in term`) while scoring used exact-or-
    prefix, so the query token "rt" boosted an id like EXPORT_ALPHA as much as
    RT_ALPHA — an internal substring outranking a real token match.
    """
    from opensdmx.ranking import BM25Index

    docs = ["alpha beta EXPORT_ALPHA", "alpha beta RT_ALPHA"]
    index = BM25Index(docs, ["EXPORT_ALPHA", "RT_ALPHA"])
    scores = index.scores("alpha rt")

    assert scores[1] > scores[0]


def test_function_words_do_not_drive_the_ranking():
    """ "how" occurs in one Eurostat document only, the id ISOC_SK_HOW_I: the
    highest idf of the query put it first on every "how much ..." search."""
    from opensdmx.ranking import BM25Index

    docs = ["ISOC_SK_HOW_I Way of obtaining ICT skills", "PRC_X Consumer prices"]
    index = BM25Index(docs + ["Consumer spending"] * 20, ["ISOC_SK_HOW_I", "PRC_X"] + ["Z"] * 20)
    scores = index.scores("how much are prices going up")

    assert scores[1] > 0
    assert scores[0] == 0


def test_query_of_function_words_only_is_still_scored():
    from opensdmx.ranking import BM25Index

    index = BM25Index(["ISOC_SK_HOW_I skills", "prices"], ["ISOC_SK_HOW_I", "P"])

    assert index.scores("how")[0] > 0


def test_id_parts_are_not_taken_for_function_words():
    """The "A" of UNE_RT_A is a code, not an article."""
    from opensdmx.ranking import BM25Index

    ids = ["UNE_RT_M", "UNE_RT_A"]
    scores = BM25Index(ids, ids).scores("UNE_RT_A")

    assert scores[1] > scores[0]


# ── hidden catalog entries (Eurostat $DV_ bookmarks) ──────────────────

def _catalog_with_bookmark() -> pl.DataFrame:
    """Two real datasets and one saved Data Browser view of the first."""
    return pl.DataFrame(
        {
            "df_id": ["LFST_HHEREDCH", "LFST_HHEREDCH$DV_1343", "PRC_HICP_MIDX"],
            "version": ["1.0", "1.0", "1.0"],
            "df_description": ["Employment rate", "Employment rate", "HICP"],
            "df_structure_id": [None, None, None],
        },
        schema={
            "df_id": pl.Utf8,
            "version": pl.Utf8,
            "df_description": pl.Utf8,
            "df_structure_id": pl.Utf8,
        },
    )


def test_hidden_entries_dropped_for_declaring_provider():
    """Eurostat declares `$DV_`, so its bookmarks never reach a caller."""
    from opensdmx.discovery import _catalog_view

    with patch("opensdmx.discovery.get_provider",
               return_value={"catalog_hidden_id_pattern": r"\$DV_"}), \
         patch("opensdmx.db_cache.get_invalid_dataset_ids", return_value=set()):
        visible = _catalog_view(_catalog_with_bookmark(), include_hidden=False)
        everything = _catalog_view(_catalog_with_bookmark(), include_hidden=True)

    assert visible["df_id"].to_list() == ["LFST_HHEREDCH", "PRC_HICP_MIDX"]
    assert everything.height == 3


def test_hidden_filter_is_a_no_op_without_the_key():
    """A provider that declares nothing keeps every entry, `$` included."""
    from opensdmx.discovery import _catalog_view

    with patch("opensdmx.discovery.get_provider", return_value={}), \
         patch("opensdmx.db_cache.get_invalid_dataset_ids", return_value=set()):
        visible = _catalog_view(_catalog_with_bookmark(), include_hidden=False)

    assert visible.height == 3


def test_hidden_id_still_resolves_when_typed_verbatim():
    """The ids are handed out by the Data Browser and do serve data."""
    from opensdmx.discovery import resolve_dataflow

    catalog = _catalog_with_bookmark()

    def _fake_all_available(*, _include_hidden: bool = False) -> pl.DataFrame:
        return catalog if _include_hidden else catalog.filter(
            ~pl.col("df_id").str.contains(r"\$DV_")
        )

    with patch("opensdmx.discovery.all_available", side_effect=_fake_all_available):
        row = resolve_dataflow("LFST_HHEREDCH$DV_1343")

    assert row["df_id"] == "LFST_HHEREDCH$DV_1343"


def test_semantic_search_returns_n_when_the_index_is_stale(tmp_path):
    """A pre-filter index still holds hidden ids; they must not eat the result slots.

    The old fixed `n * 2` candidate window returned fewer than n results when more
    than half of it was made of ids no longer in the catalogue.
    """
    import numpy as np
    from opensdmx import embed

    # 12 bookmarks score 1.0 against the query, the 3 real datasets ~0.1, so the
    # old window (n=3 → 6 candidates) held bookmarks only and returned nothing.
    ids = [f"FLOW$DV_{i}" for i in range(12)] + ["A", "B", "C"]
    vectors = [[1.0, 0.0]] * 12 + [[0.1, 1.0]] * 3
    index = pl.DataFrame(
        {"df_id": ids, "embedding": vectors},
        schema={"df_id": pl.Utf8, "embedding": pl.List(pl.Float32)},
    )
    catalog = pl.DataFrame({"df_id": ["A", "B", "C"], "df_description": ["a", "b", "c"]})

    path = tmp_path / "embeddings.parquet"
    index.write_parquet(path)
    with patch("opensdmx.embed._check_ollama"), \
         patch("opensdmx.embed._embed_cache_path", return_value=path), \
         patch("opensdmx.embed._embed", return_value=np.array([[1.0, 0.0]], dtype=np.float32)), \
         patch("opensdmx.discovery.all_available", return_value=catalog):
        res = embed.semantic_search("anything", n=3)

    # The three tie on score, so only membership and count are meaningful.
    assert sorted(res["df_id"].to_list()) == ["A", "B", "C"]


# ── <common:Description> of the dataflow ─────────────────────────────

_CATALOG_WITH_DESCRIPTION = b"""<?xml version="1.0" encoding="UTF-8"?>
<message:Structure xmlns:message="http://www.sdmx.org/resources/sdmxml/schemas/v2_1/message"
  xmlns:structure="http://www.sdmx.org/resources/sdmxml/schemas/v2_1/structure"
  xmlns:common="http://www.sdmx.org/resources/sdmxml/schemas/v2_1/common">
<message:Structures><structure:Dataflows>
<structure:Dataflow id="122_54_DF_DCSC_TUR_1" agencyID="IT1" version="1.0">
  <common:Name xml:lang="it">Capacita degli esercizi ricettivi - com.</common:Name>
  <common:Name xml:lang="en">Capacity of collective accommodation - com.</common:Name>
  <common:Description xml:lang="en">From January 2025, data include short-term rentals.</common:Description>
  <common:Description xml:lang="it">Da gennaio 2025 i dati includono le locazioni brevi.</common:Description>
  <structure:Structure><Ref id="DCSC_TUR" agencyID="IT1" version="1.0"/></structure:Structure>
</structure:Dataflow>
<structure:Dataflow id="22_289" agencyID="IT1" version="1.0">
  <common:Name xml:lang="it">Popolazione residente al 1 gennaio</common:Name>
  <structure:Structure><Ref id="DCIS_POPRES1" agencyID="IT1" version="1.0"/></structure:Structure>
</structure:Dataflow>
</structure:Dataflows></message:Structures></message:Structure>"""


def _catalog_from_xml(xml: bytes, tmp_path, language: str = "it") -> pl.DataFrame:
    from opensdmx import discovery

    provider = {"name": "istat", "agency_id": "IT1", "language": language}
    with patch("opensdmx.discovery.get_provider", return_value=provider), \
         patch("opensdmx.discovery.get_agency_id", return_value="IT1"), \
         patch("opensdmx.discovery._load_cached_dataflows", return_value=None), \
         patch.object(discovery, "_dataflow_cache_path", return_value=tmp_path / "dataflows.parquet"), \
         patch("opensdmx.discovery.sdmx_request_xml", return_value=xml):
        return discovery.all_available()


def test_all_available_reads_dataflow_description_in_catalog_language(tmp_path):
    """The optional <common:Description> lands in df_sdmx_description; null when absent."""
    df = _catalog_from_xml(_CATALOG_WITH_DESCRIPTION, tmp_path, language="it")
    by_id = {r["df_id"]: r for r in df.iter_rows(named=True)}

    assert by_id["122_54_DF_DCSC_TUR_1"]["df_sdmx_description"] == (
        "Da gennaio 2025 i dati includono le locazioni brevi."
    )
    # Name is untouched by the new column
    assert by_id["122_54_DF_DCSC_TUR_1"]["df_description"].startswith("Capacit")
    assert by_id["22_289"]["df_sdmx_description"] is None


def test_all_available_name_falls_back_to_english_then_first_language(tmp_path):
    df = _catalog_from_xml(_CATALOG_WITH_DESCRIPTION, tmp_path, language="fr")
    names = dict(zip(df["df_id"], df["df_description"]))
    assert names["122_54_DF_DCSC_TUR_1"] == "Capacity of collective accommodation - com."
    assert names["22_289"] == "Popolazione residente al 1 gennaio"


def test_all_available_description_falls_back_to_first_language(tmp_path):
    df = _catalog_from_xml(_CATALOG_WITH_DESCRIPTION, tmp_path, language="fr")
    row = df.filter(pl.col("df_id") == "122_54_DF_DCSC_TUR_1").row(0, named=True)
    assert row["df_sdmx_description"] == "From January 2025, data include short-term rentals."


def test_get_description_by_lang_ignores_empty_and_missing():
    from lxml import etree

    from opensdmx.utils import get_description_by_lang

    ns = {"common": "c"}
    node = etree.fromstring(
        b'<df xmlns:common="c" xmlns:xml="http://www.w3.org/XML/1998/namespace">'
        b'<common:Description xml:lang="it">  </common:Description></df>'
    )
    assert get_description_by_lang(node, "it", ns) is None
    assert get_description_by_lang(etree.fromstring(b"<df/>"), "it", ns) is None

    # Empty in the requested language, populated in another: the populated one wins.
    node = etree.fromstring(
        b'<df xmlns:common="c" xmlns:xml="http://www.w3.org/XML/1998/namespace">'
        b'<common:Description xml:lang="it"> </common:Description>'
        b'<common:Description xml:lang="en">Break in series from 2025</common:Description></df>'
    )
    assert get_description_by_lang(node, "it", ns) == "Break in series from 2025"


def test_load_dataset_collects_notes_from_annotation_and_description():
    """`notes` lists DATAFLOW_NOTES then the SDMX Description, skipping the missing ones."""
    from opensdmx import discovery

    row = {
        "df_id": "X", "version": "1.0", "df_description": "X title", "df_structure_id": "DSD",
        "has_constraint": None, "df_notes": None,
        "df_sdmx_description": "Da gennaio 2025 discontinuit\u00e0.",
    }
    with patch.object(discovery, "resolve_dataflow", return_value=row), \
         patch.object(discovery, "_get_dimensions", return_value=["FREQ"]):
        ds = discovery.load_dataset("X")
    assert ds["notes"] == ["Da gennaio 2025 discontinuit\u00e0."]

    row = {**row, "df_notes": "Dati provinciali non confrontabili", "df_sdmx_description": None}
    with patch.object(discovery, "resolve_dataflow", return_value=row), \
         patch.object(discovery, "_get_dimensions", return_value=["FREQ"]):
        ds = discovery.load_dataset("X")
    assert ds["notes"] == ["Dati provinciali non confrontabili"]

    # Both present: DATAFLOW_NOTES first, then the SDMX Description.
    row = {**row, "df_notes": "Dati provinciali non confrontabili",
           "df_sdmx_description": "Da gennaio 2025 discontinuita."}
    with patch.object(discovery, "resolve_dataflow", return_value=row), \
         patch.object(discovery, "_get_dimensions", return_value=["FREQ"]):
        ds = discovery.load_dataset("X")
    assert ds["notes"] == ["Dati provinciali non confrontabili", "Da gennaio 2025 discontinuita."]

    # Neither: empty list, so `info` prints nothing.
    row = {**row, "df_notes": None, "df_sdmx_description": None}
    with patch.object(discovery, "resolve_dataflow", return_value=row), \
         patch.object(discovery, "_get_dimensions", return_value=["FREQ"]):
        assert discovery.load_dataset("X")["notes"] == []
