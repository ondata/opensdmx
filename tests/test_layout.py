"""Table layout shown when sibling tables would print the same line (#139)."""

import json
import re

import polars as pl
import pytest
from typer.testing import CliRunner

import opensdmx
from opensdmx import discovery
from opensdmx.base import PROVIDERS
from opensdmx.cli import app
from opensdmx.discovery import Annotation, _layout_dims
from opensdmx.utils import branches_telling_apart, layouts_telling_apart

runner = CliRunner()
ISTAT = PROVIDERS["istat"]["annotations"]


def _ann(title: str) -> Annotation:
    return Annotation(title=title, text=None, url=None)


def test_layout_joins_rows_and_columns_without_time():
    anns = {"LAYOUT_ROW": _ann("SIZE"), "LAYOUT_COLUMN": _ann("TIME_PERIOD, PROF_STATUS")}
    assert _layout_dims(anns, ISTAT) == "SIZE,PROF_STATUS"
    assert _layout_dims({}, ISTAT) is None
    assert _layout_dims(anns, {}) is None


@pytest.mark.parametrize(
    "rows,expected",
    [
        # what the siblings share is left out
        ([("A", "T", "SIZE,PROF"), ("B", "t", "SIZE,CONTRACT")], {"A": ["PROF"], "B": ["CONTRACT"]}),
        # nothing of its own: only the other one is marked
        ([("A", "T", "AREA,TRIP"), ("B", "T", "AREA")], {"A": ["TRIP"]}),
        ([("A", "T", "SIZE"), ("B", "T", "SIZE")], {}),
        ([("A", "T", "SIZE"), ("B", "Other", "SEX")], {}),
        # a container declares no layout: that is not a sibling
        ([("A", "T", ""), ("B", "T", "SEX")], {}),
    ],
)
def test_layouts_telling_apart(rows, expected):
    assert layouts_telling_apart(rows) == expected


def _run(monkeypatch, *args, **columns):
    frame = pl.DataFrame(
        {"df_id": ["A", "B"], "df_description": ["Classe", "Classe"], "score": [2.0, 1.0], **columns}
    )
    monkeypatch.setattr(opensdmx, "search_dataset", lambda _kw: frame)
    result = runner.invoke(app, [*args, "search", "x"], env={"COLUMNS": "200"})
    assert result.exit_code == 0, result.output
    return result.stdout


def test_search_marks_siblings(monkeypatch):
    out = _run(monkeypatch, df_layout=["SIZE,PROF_STATUS", "SIZE,TYPE_OF_CONTRACT"])
    assert "Classe [by PROF_STATUS]" in out and "Classe [by TYPE_OF_CONTRACT]" in out


def test_year_is_enough_when_it_differs(monkeypatch):
    out = _run(
        monkeypatch, df_layout=["SEX", "AGE"], df_last_update=["2024-01-01T00:00:00Z", "2026-01-01T00:00:00Z"]
    )
    assert "[updated 2024]" in out and "[by" not in out


def test_json_and_csv_carry_the_whole_layout(monkeypatch):
    layout = ["SIZE,PROF_STATUS", None]
    assert [r["layout"] for r in json.loads(_run(monkeypatch, "-o", "json", df_layout=layout))] == [layout[0], ""]
    lines = _run(monkeypatch, "-o", "csv", df_layout=layout).splitlines()
    assert lines[0].endswith("score,last_update,layout,category_path") and '"SIZE,PROF_STATUS"' in lines[1]
    assert json.loads(_run(monkeypatch, "-o", "json"))[0]["layout"] == ""


@pytest.mark.parametrize("provider,rebuilt", [("istat", True), ("unicef", False)])
def test_catalogue_without_the_column_is_rebuilt_once(monkeypatch, tmp_path, provider, rebuilt):
    path = tmp_path / "dataflows.parquet"
    pl.DataFrame({"df_id": ["A"], "df_structure_agency": ["X"], "df_file_only": [False]}).write_parquet(path)
    monkeypatch.setattr(discovery, "_dataflow_cache_path", lambda: path)
    monkeypatch.setattr(discovery, "get_provider", lambda: PROVIDERS[provider])
    assert (discovery._load_cached_dataflows() is None) is rebuilt
    # offline, the old catalogue is still used
    legacy = discovery._load_cached_dataflows(allow_legacy=True)
    assert legacy is not None and legacy["df_layout"].to_list() == [None]


@pytest.mark.parametrize("semantic", [False, True])
def test_search_help_describes_every_json_field(monkeypatch, semantic):
    """An agent reads the help to know what the output means."""
    if semantic:
        hits = pl.DataFrame({"df_id": ["A"], "df_description": ["T"], "score": [0.5]})
        monkeypatch.setattr("opensdmx.embed.semantic_search", lambda *_a, **_k: hits)
        monkeypatch.setattr(discovery, "file_only_lookup", dict)
        args = ["-o", "json", "search", "--semantic", "x"]
        out = runner.invoke(app, args)
        assert out.exit_code == 0, out.output
        fields = json.loads(out.stdout)[0]
    else:
        fields = json.loads(_run(monkeypatch, "-o", "json"))[0]
    raw_help = runner.invoke(app, ["search", "--help"], env={"COLUMNS": "120"}).stdout
    # Typer forces colour codes on GitHub Actions.
    help_text = re.sub(r"\x1b\[[0-9;]*m", "", raw_help)
    described = {line.split()[0] for line in help_text.splitlines() if line.split()}
    assert set(fields) <= described
    for mark in ("[updated 2024]", "[by DIMENSION]", "[file-only]"):
        assert mark in help_text


@pytest.mark.parametrize(
    "paths,expected",
    [
        (["Lavoro › Contratto › Sesso", "Lavoro › Orario › Sesso"], {"A": "Contratto", "B": "Orario"}),
        # the closest category that adds something: "Classe" is already the title
        (["Contratto › Classe › Sesso", "Orario › Classe › Sesso"], {"A": "Contratto", "B": "Orario"}),
        (["Lavoro › Sesso", "Lavoro › Sesso"], {}),
        (["Lavoro › Sesso", "Sesso"], {}),  # nothing above
        (["Lavoro › Sesso", ""], {}),  # no category
    ],
)
def test_branches_telling_apart(paths, expected):
    assert branches_telling_apart([("A", "Classe", paths[0]), ("B", "classe", paths[1])]) == expected


def test_search_prefers_the_category_name_to_the_dimension(monkeypatch):
    layout = ["PROF_STATUS", "TYPE_OF_CONTRACT"]
    paths = ["Lavoro › Profilo [a] › Sesso", "Lavoro › Contratto › Sesso"]
    out = _run(monkeypatch, df_layout=layout, cat_full_path=paths)
    assert "Classe [Profilo [a]]" in out and "Classe [Contratto]" in out and "[by" not in out
    # without a layout difference the category is not a breakdown
    assert "[Contratto]" not in _run(monkeypatch, df_layout=["SEX", "SEX"], cat_full_path=paths)
    rows = json.loads(_run(monkeypatch, "-o", "json", df_layout=layout, cat_full_path=paths))
    assert [r["category_path"] for r in rows] == paths


def test_category_filter_loads_the_tree_before_the_search_reads_it(monkeypatch):
    """`--category` may download the tree: the first search must already show its paths."""
    tree: dict[str, str] = {}

    def download_tree(_category: str) -> pl.DataFrame:
        tree["A"] = "Lavoro › Sesso"
        return pl.DataFrame({"df_id": ["A"]})

    def read_tree(_keyword: str) -> pl.DataFrame:
        return pl.DataFrame(
            {"df_id": ["A"], "df_description": ["T"], "cat_full_path": [tree.get("A", "")], "score": [1.0]}
        )

    monkeypatch.setattr("opensdmx.categories.filter_by_category", download_tree)
    monkeypatch.setattr(opensdmx, "search_dataset", read_tree)
    out = runner.invoke(app, ["-o", "json", "search", "x", "--category", "SEX"])
    assert out.exit_code == 0, out.output
    assert json.loads(out.stdout)[0]["category_path"] == "Lavoro › Sesso"
