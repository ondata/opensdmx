"""Last update shown when search results would print the same line."""

import json

import polars as pl
import pytest
from typer.testing import CliRunner

import opensdmx
from opensdmx.cli import app
from opensdmx.utils import last_update_date

runner = CliRunner()


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("2026-10-30T13:59:41.331Z", "2026-10-30"),
        ("02/26/2024 13:13:37", "2024-02-26"),  # month first
        ("2024", ""),
        ("99/99/2024 00:00:00", ""),
        ("", ""),
        (None, ""),
    ],
)
def test_last_update_date(raw, expected):
    assert last_update_date(raw) == expected


def _run(monkeypatch, updates, *args, titles=("Sesso, età", "Sesso,  età")):
    frame = pl.DataFrame(
        {
            "df_id": ["OLD", "NEW"],
            "df_description": list(titles),
            "cat_primary": ["Attività quotidiane"] * 2,
            "score": [2.0, 1.0],
        }
    )
    if updates:
        frame = frame.with_columns(df_last_update=pl.Series(updates, dtype=pl.Utf8))
    monkeypatch.setattr(opensdmx, "search_dataset", lambda _kw: frame)
    result = runner.invoke(app, [*args[:2], "search", "x", *args[2:]], env={"COLUMNS": "200"})
    assert result.exit_code == 0, result.output
    return result.stdout


DATES = ["02/26/2024 13:13:37", "2026-10-30T13:59:41.331Z"]


def test_same_line_gets_the_year(monkeypatch):
    out = _run(monkeypatch, DATES)
    assert "[updated 2024]" in out and "[updated 2026]" in out


def test_year_shown_even_when_the_twin_is_on_another_page(monkeypatch):
    out = _run(monkeypatch, DATES, "--output", "table", "--n", "1")
    assert "[updated 2024]" in out and "NEW" not in out


@pytest.mark.parametrize(
    "updates,titles",
    [
        (DATES, ("Sesso", "Età")),  # lines already differ
        (["2026-01-01T00:00:00Z", "2026-10-30T00:00:00Z"], ("Sesso", "Sesso")),  # same year
        ([None, None], ("Sesso", "Sesso")),
        (None, ("Sesso", "Sesso")),  # provider without the column
    ],
)
def test_no_year_when_it_adds_nothing(monkeypatch, updates, titles):
    assert "updated" not in _run(monkeypatch, updates, titles=titles)


def test_json_and_csv_carry_the_date(monkeypatch):
    rows = json.loads(_run(monkeypatch, DATES, "--output", "json"))
    assert [r["last_update"] for r in rows] == ["2024-02-26", "2026-10-30"]
    lines = _run(monkeypatch, DATES, "--output", "csv").splitlines()
    # after score, so scripts reading by position keep working
    assert lines[0] == "df_id,df_description,category,parent,file_only,score,last_update,layout,category_path"
    assert ",2024-02-26," in lines[1]
    assert json.loads(_run(monkeypatch, None, "--output", "json"))[0]["last_update"] == ""
