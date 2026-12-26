"""File-only dataflows and attached files (#127).

ISTAT publishes some dataflows with no data behind the SDMX data endpoint: the
data are only in an attached file (a zip). The provider declares them with the
annotation ``DATAFLOW_CATALOG_TYPE=ONLY_FILE`` and links the file with
``ATTACHED_DATA_FILES`` (``URL|LABEL``). These tests pin how opensdmx reads both
and what ``info``, ``get``, ``run``, ``plot`` and ``search`` do with them.
"""

from __future__ import annotations

import json
from typing import Any

import polars as pl
import pytest
from typer.testing import CliRunner

import opensdmx
import opensdmx.base
from opensdmx import discovery, retrieval
from opensdmx.base import PROVIDERS
from opensdmx.cli import app
from opensdmx.discovery import (
    FileOnlyDataflowError,
    _annotation_flag,
    _annotations,
    parse_attached_files,
)

runner = CliRunner()

ZIP_URL = "https://esploradati.istat.it/databrowser/DWL/Servizi/DCSC_Occupancy_in_collective_accommodation.zip"

FILE_ONLY_DS: dict[str, Any] = {
    "df_id": "DF_BULK_DCSC_OCCUPCOLLE",
    "version": "1.0",
    "df_description": "Movimento dei clienti per comune di destinazione",
    "df_structure_id": "VIRTUALDSD",
    "dimensions": {},
    "filters": {},
    "has_constraint": None,
    "notes": [],
    "file_only": True,
    "attached_files": [{"url": ZIP_URL, "label": "SCARICA_ZIP", "format": "zip"}],
}


def _df_node(annotations: str) -> Any:
    from lxml import etree

    xml = (
        '<str:Dataflow xmlns:str="http://www.sdmx.org/resources/sdmxml/schemas/v2_1/structure" '
        'xmlns:com="http://www.sdmx.org/resources/sdmxml/schemas/v2_1/common" id="X">'
        f"{annotations}</str:Dataflow>"
    )
    return etree.fromstring(xml)


_ONLY_FILE_ANN = (
    "<com:Annotations>"
    "<com:Annotation><com:AnnotationTitle>ONLY_FILE</com:AnnotationTitle>"
    "<com:AnnotationType>DATAFLOW_CATALOG_TYPE</com:AnnotationType></com:Annotation>"
    "</com:Annotations>"
)

_FILE_ONLY_SPEC = {"file_only": {"type": "DATAFLOW_CATALOG_TYPE", "value": "title", "equals": "ONLY_FILE"}}


# ── recognising a file-only dataflow ───────────────────────────────────


def test_istat_declares_file_only() -> None:
    assert PROVIDERS["istat"]["annotations"]["file_only"] == _FILE_ONLY_SPEC["file_only"]


def test_annotation_flag_true_when_value_matches() -> None:
    assert _annotation_flag(_annotations(_df_node(_ONLY_FILE_ANN), "it"), _FILE_ONLY_SPEC, "file_only") is True


def test_annotation_flag_false_when_annotation_absent() -> None:
    assert _annotation_flag(_annotations(_df_node(""), "it"), _FILE_ONLY_SPEC, "file_only") is False


def test_annotation_flag_false_on_another_value() -> None:
    other = _ONLY_FILE_ANN.replace("ONLY_FILE", "NORMAL")
    assert _annotation_flag(_annotations(_df_node(other), "it"), _FILE_ONLY_SPEC, "file_only") is False


def test_annotation_flag_none_when_provider_does_not_declare_it() -> None:
    anns = _annotations(_df_node(_ONLY_FILE_ANN), "it")
    assert _annotation_flag(anns, {}, "file_only") is None
    # a spec without `equals` is not a flag
    assert _annotation_flag(anns, {"file_only": {"type": "DATAFLOW_CATALOG_TYPE", "value": "title"}}, "file_only") is None


def test_cached_catalog_without_the_column_is_rebuilt_when_declared(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    path = tmp_path / "dataflows.parquet"
    pl.DataFrame({"df_id": ["A"], "df_structure_agency": ["IT1"]}).write_parquet(path)
    monkeypatch.setattr(discovery, "_dataflow_cache_path", lambda: path)

    monkeypatch.setattr(discovery, "get_provider", lambda: PROVIDERS["istat"])
    assert discovery._load_cached_dataflows() is None, "a stale catalog would hide every file-only dataflow"
    assert discovery._load_cached_dataflows(allow_legacy=True) is not None

    monkeypatch.setattr(discovery, "get_provider", lambda: PROVIDERS["eurostat"])
    cached = discovery._load_cached_dataflows()
    assert cached is not None and cached["df_file_only"].to_list() == [None]


# ── attached files ─────────────────────────────────────────────────────


def test_parse_attached_files_splits_url_and_label() -> None:
    assert parse_attached_files(f"{ZIP_URL}|SCARICA_ZIP") == [
        {"url": ZIP_URL, "label": "SCARICA_ZIP", "format": "zip"}
    ]


def test_parse_attached_files_percent_encodes_spaces_and_keeps_compound_format() -> None:
    raw = "https://x/DWL/DCSS_ABITAZIONI - Abitazioni - intero ds.csv.zip|SCARICA_ZIP"
    [f] = parse_attached_files(raw)
    assert f["url"] == "https://x/DWL/DCSS_ABITAZIONI%20-%20Abitazioni%20-%20intero%20ds.csv.zip"
    assert f["format"] == "csv.zip"


@pytest.mark.parametrize(
    ("raw", "fmt"),
    [
        ("https://x/a.xlsx|DOWNLOAD_XLSX", "xlsx"),
        ("https://x/nota.PDF|SCARICA_PDF", "pdf"),
        ("https://x/coeweb/databrowser/#/en/coe/categories/NC8|Link_to_the_portal", None),
        ("https://x/page/|SCARICA_FILE", None),
    ],
)
def test_attached_file_format(raw: str, fmt: str | None) -> None:
    assert parse_attached_files(raw)[0]["format"] == fmt


def test_parse_attached_files_empty() -> None:
    assert parse_attached_files(None) == []
    assert parse_attached_files("") == []


# ── load_dataset, set_filters, get_data ────────────────────────────────


def _catalog_row(file_only: bool | None) -> dict[str, Any]:
    return {
        "df_id": "DF_BULK_DCSC_OCCUPCOLLE",
        "version": "1.0",
        "df_description": "x",
        "df_structure_id": "VIRTUALDSD",
        "df_structure_agency": "IT1",
        "has_constraint": None,
        "df_notes": None,
        "df_sdmx_description": None,
        "df_bulk_files": f"{ZIP_URL}|SCARICA_ZIP",
        "df_file_only": file_only,
    }


def test_load_dataset_skips_the_placeholder_dsd(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(discovery, "resolve_dataflow", lambda _id: _catalog_row(True))

    def no_dsd(*_a: Any, **_kw: Any) -> None:
        raise AssertionError("the placeholder DSD must not be requested")

    monkeypatch.setattr(discovery, "_get_dimensions", no_dsd)
    ds = discovery.load_dataset("DF_BULK_DCSC_OCCUPCOLLE")
    assert ds["file_only"] is True
    assert ds["dimensions"] == {}
    assert ds["attached_files"][0]["url"] == ZIP_URL


def test_load_dataset_carries_attached_files_of_a_normal_dataflow(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(discovery, "resolve_dataflow", lambda _id: _catalog_row(False))
    monkeypatch.setattr(discovery, "_get_dimensions", lambda *_a, **_kw: {})
    ds = discovery.load_dataset("X")
    assert ds["file_only"] is False
    assert ds["attached_files"][0]["format"] == "zip"


def test_set_filters_ignores_filters_on_a_file_only_dataflow() -> None:
    ds = discovery.set_filters(dict(FILE_ONLY_DS), REF_AREA="085004")
    assert ds["filters"] == {}


def test_get_data_raises_before_any_request(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_request(*_a: Any, **_kw: Any) -> None:
        raise AssertionError("no request for a file-only dataflow")

    monkeypatch.setattr(retrieval, "get_provider", no_request)
    with pytest.raises(FileOnlyDataflowError) as exc:
        retrieval.get_data(dict(FILE_ONLY_DS))
    assert "file-only dataflow" in str(exc.value)
    assert ZIP_URL in str(exc.value)


# ── CLI ────────────────────────────────────────────────────────────────


@pytest.fixture
def istat_file_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opensdmx.base, "get_provider", lambda: PROVIDERS["istat"])
    monkeypatch.setattr(discovery, "get_provider", lambda: PROVIDERS["istat"])
    monkeypatch.setattr(opensdmx, "load_dataset", lambda _id: dict(FILE_ONLY_DS))

    def no_dims(*_a: Any, **_kw: Any) -> None:
        raise AssertionError("info must not describe dimensions of a file-only dataflow")

    monkeypatch.setattr(opensdmx, "dimensions_info", no_dims)


def test_info_json(istat_file_only: None) -> None:
    result = runner.invoke(app, ["--output", "json", "info", "DF_BULK_DCSC_OCCUPCOLLE"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["file_only"] is True
    assert data["attached_files"] == FILE_ONLY_DS["attached_files"]
    assert data["dimensions"] == []


def test_info_table(istat_file_only: None) -> None:
    result = runner.invoke(app, ["info", "DF_BULK_DCSC_OCCUPCOLLE"])
    assert result.exit_code == 0, result.output
    assert "file-only, no SDMX data" in result.stdout
    assert "(zip)" in result.stdout
    assert "No dimensions found" not in result.stdout


def test_info_without_attached_files(istat_file_only: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(FILE_ONLY_DS, "attached_files", [])
    result = runner.invoke(app, ["info", FILE_ONLY_DS["df_id"]])
    assert result.exit_code == 0, result.output
    assert "no attached file" in result.stdout
    assert "use the attached files" not in result.stdout


@pytest.mark.parametrize("command", [["get"], ["constraints"], ["values", "REF_AREA"]])
def test_file_only_without_download(command: list[str], istat_file_only: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(FILE_ONLY_DS, "attached_files", [])
    result = runner.invoke(app, [command[0], FILE_ONLY_DS["df_id"], *command[1:]])
    assert result.exit_code == 1
    assert "is a file-only dataflow" in result.stderr
    assert "The provider publishes no attached file" in result.stderr
    assert result.stdout == ""


def test_values_points_to_the_attached_files(istat_file_only: None) -> None:
    result = runner.invoke(app, ["values", FILE_ONLY_DS["df_id"], "REF_AREA"])
    assert result.exit_code == 1
    assert ZIP_URL in result.stderr
    assert "not found" not in result.stderr
    assert result.stdout == ""


def test_get_points_to_the_attached_files(istat_file_only: None, tmp_path: Any) -> None:
    out = tmp_path / "x.csv"
    result = runner.invoke(app, ["get", "DF_BULK_DCSC_OCCUPCOLLE", "--REF_AREA", "085004", "--out", str(out)])
    assert result.exit_code == 1
    assert "is a file-only dataflow" in result.stderr
    assert ZIP_URL in result.stderr, "the URL must stay on one line to be copied"
    assert result.stdout == ""
    assert not out.exists()


def test_get_available_values_raises_before_any_request(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_cache(*_a: Any, **_kw: Any) -> None:
        raise AssertionError("no constraint lookup for a file-only dataflow")

    monkeypatch.setattr("opensdmx.db_cache.get_cached_available_constraints", no_cache)
    with pytest.raises(FileOnlyDataflowError):
        discovery.get_available_values(dict(FILE_ONLY_DS))


@pytest.mark.parametrize("function", [opensdmx.get_dimension_values, opensdmx.get_codelist_hierarchy])
def test_codelist_functions_explain_file_only(function: Any) -> None:
    """The library functions too, not only the `values` command."""
    with pytest.raises(FileOnlyDataflowError) as exc:
        function(dict(FILE_ONLY_DS), "REF_AREA")
    assert ZIP_URL in str(exc.value)


def test_constraints_points_to_the_attached_files(istat_file_only: None) -> None:
    result = runner.invoke(app, ["constraints", "DF_BULK_DCSC_OCCUPCOLLE"])
    assert result.exit_code == 1
    assert "is a file-only dataflow" in result.stderr
    assert ZIP_URL in result.stderr


def test_non_dict_annotations_do_not_break_cache_reads(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    path = tmp_path / "dataflows.parquet"
    pl.DataFrame({"df_id": ["A"], "df_structure_agency": ["IT1"]}).write_parquet(path)
    monkeypatch.setattr(discovery, "_dataflow_cache_path", lambda: path)
    monkeypatch.setattr(discovery, "get_provider", lambda: {**PROVIDERS["istat"], "annotations": None})
    assert discovery._load_cached_dataflows() is not None


def test_keyword_search_reads_the_flag_from_its_own_results(monkeypatch: pytest.MonkeyPatch) -> None:
    # With OPENSDMX_DATAFLOWS_CACHE_TTL=0 or a failed cache write there is no
    # readable catalogue file: the flag must come from the search results.
    monkeypatch.setattr(opensdmx.base, "get_provider", lambda: PROVIDERS["istat"])
    results = pl.DataFrame(
        {
            "df_id": ["DF_BULK_DCSC_OCCUPCOLLE", "122_54"],
            "df_description": ["Movimento dei clienti", "Capacità"],
            "df_file_only": [True, False],
            "cat_primary": ["Turismo", "Turismo"],
            "score": [7.0, 5.0],
        }
    )
    monkeypatch.setattr(opensdmx, "search_dataset", lambda _kw: results)

    def no_lookup() -> None:
        raise AssertionError("keyword search must not reread the catalogue")

    monkeypatch.setattr(discovery, "file_only_lookup", no_lookup)
    result = runner.invoke(app, ["--output", "json", "search", "turismo"])
    assert result.exit_code == 0, result.output
    assert [r["file_only"] for r in json.loads(result.stdout)] == [True, False]
    table = runner.invoke(app, ["search", "turismo"])
    assert "[file-only]" in table.stdout


def test_file_only_lookup_reads_an_expired_catalogue(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    path = tmp_path / "dataflows.parquet"
    pl.DataFrame({"df_id": ["A"], "df_file_only": [True]}).write_parquet(path)
    monkeypatch.setattr(discovery, "_dataflow_cache_path", lambda: path)
    monkeypatch.setattr(discovery, "DATAFLOWS_CACHE_TTL", 0)
    assert discovery.file_only_lookup() == {"A": True}


def test_file_only_lookup_without_a_catalogue(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    monkeypatch.setattr(discovery, "_dataflow_cache_path", lambda: tmp_path / "missing.parquet")
    assert discovery.file_only_lookup() == {}
