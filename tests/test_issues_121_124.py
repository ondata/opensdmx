"""#124: periods past --end-period are dropped (ISTAT returns one more).
#121: `-o json` writes data to stdout as JSON for get/run."""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from unittest.mock import patch

import polars as pl
import pytest

from opensdmx.retrieval import _period_last_day, get_data


@pytest.mark.parametrize("period, last", [
    ("2020", date(2020, 12, 31)),
    ("2024-03", date(2024, 3, 31)),
    ("2024-12", date(2024, 12, 31)),
    ("2024-Q1", date(2024, 3, 31)),
    ("2024-S2", date(2024, 12, 31)),
    ("2020-12-31", date(2020, 12, 31)),
    ("2024-W01", date(2024, 1, 7)),
    ("2021-W01", date(2021, 1, 10)),  # ISO week: 2021-01-04 .. 2021-01-10
    ("not a period", None),
])
def test_period_last_day(period, last):
    assert _period_last_day(period) == last


def _get(rows: dict, end_period: str) -> pl.DataFrame:
    with patch("opensdmx.retrieval.sdmx_request_csv", return_value=pl.DataFrame(rows)):
        return get_data({"df_id": "DF", "filters": {}}, start_period="2018", end_period=end_period)


def test_annual_period_after_end_is_dropped():
    out = _get({"TIME_PERIOD": ["2018", "2019", "2020", "2021"], "OBS_VALUE": [1, 2, 3, 4]}, "2020")
    assert out["TIME_PERIOD"].dt.year().to_list() == [2018, 2019, 2020]


def test_end_as_full_date_keeps_its_year():
    out = _get({"TIME_PERIOD": ["2020", "2021"], "OBS_VALUE": [3, 4]}, "2020-12-31")
    assert out["TIME_PERIOD"].dt.year().to_list() == [2020]


def test_monthly_periods_within_an_annual_end_are_kept():
    out = _get({"TIME_PERIOD": ["2020-06", "2020-12", "2021-01"], "OBS_VALUE": [1, 2, 3]}, "2020")
    assert out["TIME_PERIOD"].to_list() == [date(2020, 6, 1), date(2020, 12, 1)]


def test_write_output_json_to_stdout(capsys):
    import opensdmx.cli as cli

    df = pl.DataFrame({"TIME_PERIOD": [date(2020, 1, 1)], "OBS_VALUE": [3.0]})
    with patch.object(cli, "_output_mode", "json"):
        cli._write_output(df, None)
    assert json.loads(capsys.readouterr().out) == [{"TIME_PERIOD": "2020-01-01", "OBS_VALUE": 3.0}]


def test_write_output_csv_by_default(capsys):
    import opensdmx.cli as cli

    df = pl.DataFrame({"OBS_VALUE": [3.0]})
    with patch.object(cli, "_output_mode", "table"):
        cli._write_output(df, None)
    assert capsys.readouterr().out.splitlines()[0] == "OBS_VALUE"


def test_write_output_file_unchanged_by_json_mode(tmp_path: Path):
    import opensdmx.cli as cli

    out = tmp_path / "d.csv"
    with patch.object(cli, "_output_mode", "json"):
        cli._write_output(pl.DataFrame({"OBS_VALUE": [3.0]}), out)
    assert out.read_text().splitlines()[0] == "OBS_VALUE"


def test_daily_days_of_the_last_iso_week_are_kept():
    out = _get({"TIME_PERIOD": ["2021-01-08", "2021-01-10", "2021-01-11"], "OBS_VALUE": [1, 2, 3]}, "2021-W01")
    assert out["TIME_PERIOD"].to_list() == [date(2021, 1, 8), date(2021, 1, 10)]


def test_weekly_period_after_the_end_week_is_dropped():
    out = _get({"TIME_PERIOD": ["2021-W01", "2021-W02"], "OBS_VALUE": [1, 2]}, "2021-W01")
    assert out["TIME_PERIOD"].to_list() == [date(2021, 1, 4)]


def test_last_n_with_end_period_skips_the_extra_period():
    # ISTAT counts its extra period (2021) among the last N: one more is asked
    # for, the extra one is cut, and the last N within the range are kept.
    served = pl.DataFrame({
        "REF_AREA": ["A", "A", "B", "B"],
        "TIME_PERIOD": ["2020", "2021", "2020", "2021"],
        "OBS_VALUE": [1, 2, 3, 4],
    })
    ds = {"df_id": "DF", "filters": {}, "dimensions": {"REF_AREA": {}, "TIME_PERIOD": {}}}
    with patch("opensdmx.retrieval.sdmx_request_csv", return_value=served) as req:
        out = get_data(ds, end_period="2020", last_n_observations=1)
    assert req.call_args.kwargs["lastNObservations"] == 2
    assert sorted(zip(out["REF_AREA"].to_list(), out["OBS_VALUE"].to_list())) == [("A", 1), ("B", 3)]


def test_last_n_without_end_period_is_passed_unchanged():
    ds = {"df_id": "DF", "filters": {}}
    with patch("opensdmx.retrieval.sdmx_request_csv", return_value=pl.DataFrame({"OBS_VALUE": [1.0]})) as req:
        get_data(ds, last_n_observations=3)
    assert req.call_args.kwargs["lastNObservations"] == 3
