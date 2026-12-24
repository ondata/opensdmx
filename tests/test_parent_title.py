"""Parent dataflow title shown as extra context (#58)."""

import json

import polars as pl
import pytest
from typer.testing import CliRunner

import opensdmx
from opensdmx import discovery
from opensdmx.base import PROVIDERS
from opensdmx.cli import app

runner = CliRunner()

CATALOG = pl.DataFrame(
    {
        "df_id": ["164_164", "164_305", "164_164_DF_POP_9", "164_305_DF_POP_8", "9_9_DF_ORPHAN_1", "PLAIN"],
        "df_description": [
            "Popolazione ricostruita - Anni 2002-2019",
            "Popolazione ricostruita - Anni 1991-2001",
            "Veneto",
            "Veneto",
            "Veneto",
            "Veneto",
        ],
    }
)


def _parents(catalog: pl.DataFrame, monkeypatch: pytest.MonkeyPatch, provider: str = "istat") -> dict:
    monkeypatch.setattr(discovery, "get_provider", lambda: PROVIDERS[provider])
    out = discovery._with_parent_title(catalog)
    return dict(zip(out["df_id"], out["parent_title"], strict=True))


def test_parent_tells_same_titled_dataflows_apart(monkeypatch):
    parents = _parents(CATALOG, monkeypatch)
    assert parents["164_164_DF_POP_9"] == "Popolazione ricostruita - Anni 2002-2019"
    assert parents["164_305_DF_POP_8"] == "Popolazione ricostruita - Anni 1991-2001"
    # no such parent, no separator in the id, a parent itself
    assert parents["9_9_DF_ORPHAN_1"] is parents["PLAIN"] is parents["164_164"] is None


@pytest.mark.parametrize(
    "title,category,parent,shown",
    [
        ("Sesso", "Forze di  lavoro - Anni 2020", "Forze di lavoro, anni 2020", False),
        ("Sesso", "Occupati - dati mensili", "Occupati", False),
        ("Occupati - dati mensili", None, "Occupati", False),
        ("Sesso", "Occupati", "Occupati - fino al 2020", True),
        ("Average earnings", "Pay", "Age", True),
        ("Sesso", None, "Occupati", True),
    ],
)
def test_parent_is_dropped_only_when_already_said(monkeypatch, title, category, parent, shown):
    catalog = pl.DataFrame(
        {"df_id": ["1", "1_DF_A"], "df_description": [parent, title], "cat_primary": [None, category]},
        schema_overrides={"cat_primary": pl.Utf8},
    )
    assert _parents(catalog, monkeypatch)["1_DF_A"] == (parent if shown else None)


def test_only_istat_declares_the_separator(monkeypatch):
    assert [k for k, v in PROVIDERS.items() if v.get("parent_id_separator")] == ["istat"]
    # UNICEF ids contain _DF_ without meaning a parent: frame untouched.
    monkeypatch.setattr(discovery, "get_provider", lambda: PROVIDERS["unicef"])
    assert discovery._with_parent_title(CATALOG) is CATALOG


def _search(monkeypatch, keyword, provider="istat"):
    monkeypatch.setattr(discovery, "get_provider", lambda: PROVIDERS[provider])
    monkeypatch.setattr(discovery, "all_available", lambda: CATALOG)
    monkeypatch.setattr(discovery, "_with_category_context", lambda df: df)
    return opensdmx.search_dataset(keyword)["df_id"].to_list()


def test_leaf_title_is_found_through_its_parent(monkeypatch):
    assert _search(monkeypatch, "ricostruita veneto 2002")[0] == "164_164_DF_POP_9"


def test_full_match_through_the_parent_keeps_partial_matches(monkeypatch):
    # "cittadini" + a parent named "Stranieri residenti..." matched every word by
    # chance and hid the dataflow actually about resident foreigners.
    catalog = pl.DataFrame(
        {
            "df_id": ["1", "1_DF_A", "2"],
            "df_description": [
                "Stranieri residenti e condizioni di vita",
                "Soddisfazione dei cittadini in coppia",
                "Stranieri residenti - Bilancio",
            ],
        }
    )
    monkeypatch.setattr(discovery, "get_provider", lambda: PROVIDERS["istat"])
    monkeypatch.setattr(discovery, "all_available", lambda: catalog)
    monkeypatch.setattr(discovery, "_with_category_context", lambda df: df)
    found = opensdmx.search_dataset("cittadini stranieri residenti")["df_id"].to_list()
    assert set(found) == {"1", "1_DF_A", "2"}


def test_own_title_ranks_above_parent_match(monkeypatch):
    found = _search(monkeypatch, "ricostruita")
    assert set(found[:2]) == {"164_164", "164_305"}
    assert set(found[2:]) == {"164_164_DF_POP_9", "164_305_DF_POP_8"}


def test_parent_is_not_searched_when_not_declared(monkeypatch):
    assert set(_search(monkeypatch, "ricostruita", "unicef")) == {"164_164", "164_305"}


def test_punctuation_only_keyword_reads_the_parent_too(monkeypatch):
    assert "164_164_DF_POP_9" in _search(monkeypatch, "-")


@pytest.mark.parametrize("declared", [True, False])
def test_search_output(monkeypatch, declared):
    results = pl.DataFrame(
        {"df_id": ["1_DF_A"], "df_description": ["Veneto"], "cat_primary": ["Regioni"], "score": [2.0]}
    )
    if declared:
        results = results.with_columns(parent_title=pl.lit("Anni 2002-2019"))
    monkeypatch.setattr(opensdmx, "search_dataset", lambda _kw: results)
    parent = "Anni 2002-2019" if declared else ""
    as_json = runner.invoke(app, ["--output", "json", "search", "veneto"])
    assert json.loads(as_json.stdout)[0]["parent"] == parent
    as_csv = runner.invoke(app, ["--output", "csv", "search", "veneto"])
    assert as_csv.stdout.splitlines()[0] == "df_id,df_description,category,parent,file_only,score,last_update,layout,category_path"
    table = runner.invoke(app, ["search", "veneto"]).stdout
    assert ("Anni 2002-2019 › Regioni › Veneto" in table) is declared
    assert "Regioni › Veneto" in table


def test_info_parent_comes_from_the_cache(monkeypatch):
    monkeypatch.setattr(discovery, "get_provider", lambda: PROVIDERS["istat"])
    monkeypatch.setattr(discovery, "_with_category_context", lambda df: df)
    monkeypatch.setattr(discovery, "_load_cached_dataflows", lambda: CATALOG)
    assert discovery.cached_parent_title("164_305_DF_POP_8") == "Popolazione ricostruita - Anni 1991-2001"
    assert discovery.cached_parent_title("PLAIN") == ""
    monkeypatch.setattr(discovery, "_load_cached_dataflows", lambda: None)
    assert discovery.cached_parent_title("164_305_DF_POP_8") == ""
