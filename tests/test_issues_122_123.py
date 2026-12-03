"""#122: TIME_PERIOD and whole-number values stay as the provider wrote them.
#123: a saved query gets the label even when the codelist was not cached."""
from __future__ import annotations

from unittest.mock import patch

import polars as pl

from opensdmx.retrieval import get_data
from opensdmx.utils import build_query_dict


def test_time_period_is_kept_as_returned_and_sorted_by_date():
    served = pl.DataFrame({"TIME_PERIOD": ["2020-Q2", "2019-Q4", "2020-Q1"], "OBS_VALUE": [3.0, 1.0, 2.0]})
    with patch("opensdmx.retrieval.sdmx_request_csv", return_value=served):
        out = get_data({"df_id": "DF", "filters": {}})
    assert out.columns == ["TIME_PERIOD", "OBS_VALUE"]
    assert out["TIME_PERIOD"].to_list() == ["2019-Q4", "2020-Q1", "2020-Q2"]


def test_annual_period_is_not_turned_into_a_date():
    with patch("opensdmx.retrieval.sdmx_request_csv",
               return_value=pl.DataFrame({"TIME_PERIOD": ["2025"], "OBS_VALUE": [2676.0]})):
        out = get_data({"df_id": "DF", "filters": {}})
    assert out["TIME_PERIOD"].to_list() == ["2025"]


def test_csv_writes_whole_numbers_without_decimal_part(capsys):
    import opensdmx.cli as cli

    df = pl.DataFrame({"TIME_PERIOD": ["2025", "2024", "2023"], "OBS_VALUE": [2676.0, 12.5, None]})
    with patch.object(cli, "_output_mode", "table"):
        cli._write_output(df, None)
    assert capsys.readouterr().out.splitlines() == ["TIME_PERIOD,OBS_VALUE", "2025,2676", "2024,12.5", "2023,"]


def _ds() -> dict:
    return {
        "df_id": "41_983",
        "dimensions": {"RESULT": {"id": "RESULT", "position": 1, "codelist_id": "CL_ESITO",
                                  "codelist_agency": "IT1"}},
        "filters": {"RESULT": "F"},
    }


def test_saved_query_downloads_a_missing_codelist_label():
    labels = pl.DataFrame({"id": ["F", "M"], "name": ["ferito", "morto"]})
    with patch("opensdmx.db_cache.get_cached_codelist_values", return_value=None), \
         patch("opensdmx.discovery.get_dimension_values", return_value=labels) as fetch:
        q = build_query_dict(_ds(), {"RESULT": "F"}, provider="istat")
    assert q["filters"]["RESULT"] == {"value": "F", "description": "ferito"}
    fetch.assert_called_once()


def test_saved_query_uses_the_cache_without_downloading():
    cached = [{"id": "F", "name": "ferito", "parent": None, "order": None}]
    with patch("opensdmx.db_cache.get_cached_codelist_values", return_value=cached), \
         patch("opensdmx.discovery.get_dimension_values") as fetch:
        q = build_query_dict(_ds(), {"RESULT": "F"}, provider="istat")
    assert q["filters"]["RESULT"]["description"] == "ferito"
    fetch.assert_not_called()


def test_saved_query_keeps_an_empty_label_when_the_download_fails():
    import httpx

    with patch("opensdmx.db_cache.get_cached_codelist_values", return_value=None), \
         patch("opensdmx.discovery.get_dimension_values", side_effect=httpx.ConnectError("offline")):
        q = build_query_dict(_ds(), {"RESULT": "F"}, provider="istat")
    assert q["filters"]["RESULT"]["description"] == ""


def test_csv_keeps_whole_numbers_beyond_int64_range(capsys):
    import opensdmx.cli as cli

    df = pl.DataFrame({"OBS_VALUE": [1e19, 2676.0]})
    with patch.object(cli, "_output_mode", "table"):
        cli._write_output(df, None)
    lines = capsys.readouterr().out.splitlines()
    assert lines[1] not in ("", '""')
    assert float(lines[1]) == 1e19
    assert lines[2] == "2676"


def test_saved_query_matches_the_dimension_case_insensitively():
    labels = pl.DataFrame({"id": ["F"], "name": ["ferito"]})
    with patch("opensdmx.db_cache.get_cached_codelist_values", return_value=None), \
         patch("opensdmx.discovery.get_dimension_values", return_value=labels) as fetch:
        q = build_query_dict(_ds(), {"result": "F"}, provider="istat")
    assert q["filters"]["result"]["description"] == "ferito"
    assert fetch.call_args.args[1] == "RESULT"
