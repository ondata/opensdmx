"""`datastructure/ALL/<id>` can return same-named DSDs of several agencies
(OECD `DSD_LFS`: OECD.ELS.SAE and OECD.SDD.TPS). Only the one the dataflow
references counts, otherwise the data key gets the wrong length."""
from __future__ import annotations

from unittest.mock import patch

from opensdmx.discovery import _get_dimensions

_NS = (
    'xmlns:message="http://www.sdmx.org/resources/sdmxml/schemas/v2_1/message" '
    'xmlns:structure="http://www.sdmx.org/resources/sdmxml/schemas/v2_1/structure" '
    'xmlns:common="http://www.sdmx.org/resources/sdmxml/schemas/v2_1/common"'
)


def _dsd(agency: str, dims: list[str]) -> str:
    body = "".join(
        f'<structure:Dimension id="{d}" position="{i}"><structure:LocalRepresentation>'
        f'<structure:Enumeration><Ref id="CL_{d}" agencyID="{agency}"/></structure:Enumeration>'
        "</structure:LocalRepresentation></structure:Dimension>"
        for i, d in enumerate(dims, start=1)
    )
    return (
        f'<structure:DataStructure id="DSD_LFS" agencyID="{agency}" version="1.0">'
        f"<structure:DataStructureComponents><structure:DimensionList>{body}"
        "</structure:DimensionList></structure:DataStructureComponents></structure:DataStructure>"
    )


_TWO_DSDS = (
    f'<?xml version="1.0" encoding="utf-8"?><message:Structure {_NS}><message:Structures>'
    "<structure:DataStructures>"
    + _dsd("OECD.ELS.SAE", ["REF_AREA", "MEASURE", "UNIT_MEASURE", "SEX", "AGE", "LABOUR_FORCE_STATUS"])
    + _dsd("OECD.SDD.TPS", ["REF_AREA", "MEASURE", "UNIT_MEASURE", "TRANSFORMATION", "ADJUSTMENT",
                            "SEX", "AGE", "ACTIVITY", "FREQ"])
    + "</structure:DataStructures></message:Structures></message:Structure>"
).encode()

_PROVIDER = {"name": "OECD", "base_url": "https://sdmx.oecd.org/public/rest", "agency_id": "OECD",
             "rate_limit": 0.0, "language": "en"}


def _dims(structure_id: str, agency: str | None) -> dict:
    with patch("opensdmx.discovery.get_provider", return_value=_PROVIDER), \
         patch("opensdmx.discovery.sdmx_request_xml", return_value=_TWO_DSDS):
        return _get_dimensions(structure_id, agency)


def test_only_the_referenced_dsd_is_read():
    dims = _dims("DSD_LFS_A", "OECD.SDD.TPS")
    assert list(dims) == ["REF_AREA", "MEASURE", "UNIT_MEASURE", "TRANSFORMATION", "ADJUSTMENT",
                          "SEX", "AGE", "ACTIVITY", "FREQ"]
    assert [d["position"] for d in dims.values()] == list(range(1, 10))
    assert dims["SEX"]["codelist_agency"] == "OECD.SDD.TPS"


def test_same_structure_id_of_another_agency_is_cached_apart():
    first = _dims("DSD_LFS_B", "OECD.SDD.TPS")
    other = _dims("DSD_LFS_B", "OECD.ELS.SAE")
    assert len(first) == 9
    assert list(other) == ["REF_AREA", "MEASURE", "UNIT_MEASURE", "SEX", "AGE", "LABOUR_FORCE_STATUS"]


def test_catalog_cached_without_structure_agency_is_rebuilt(tmp_path, monkeypatch):
    import polars as pl

    import opensdmx.discovery as discovery

    path = tmp_path / "dataflows.parquet"
    monkeypatch.setattr(discovery, "_dataflow_cache_path", lambda: path)
    pl.DataFrame({"df_id": ["DF"], "version": ["1.0"], "df_description": ["x"],
                  "df_structure_id": ["DSD"]}).write_parquet(path)
    assert discovery._load_cached_dataflows() is None
    pl.DataFrame({"df_id": ["DF"], "version": ["1.0"], "df_description": ["x"],
                  "df_structure_id": ["DSD"], "df_structure_agency": ["AG"]}).write_parquet(path)
    cached = discovery._load_cached_dataflows()
    assert cached is not None
    assert cached["df_structure_agency"].to_list() == ["AG"]


def test_legacy_catalog_is_used_when_the_rebuild_fails(tmp_path, monkeypatch):
    import httpx
    import polars as pl

    import opensdmx.discovery as discovery

    path = tmp_path / "dataflows.parquet"
    monkeypatch.setattr(discovery, "_dataflow_cache_path", lambda: path)
    pl.DataFrame({"df_id": ["DF"], "version": ["1.0"], "df_description": ["x"],
                  "df_structure_id": ["DSD"]}).write_parquet(path)

    def offline(_include_hidden):
        raise httpx.ConnectError("offline")

    monkeypatch.setattr(discovery, "_fetch_catalog", offline)
    catalog = discovery.all_available()
    assert catalog["df_id"].to_list() == ["DF"]


def test_unexpected_errors_are_not_hidden_by_the_legacy_catalog(tmp_path, monkeypatch):
    import polars as pl
    import pytest

    import opensdmx.discovery as discovery

    path = tmp_path / "dataflows.parquet"
    monkeypatch.setattr(discovery, "_dataflow_cache_path", lambda: path)
    pl.DataFrame({"df_id": ["DF"], "version": ["1.0"], "df_description": ["x"],
                  "df_structure_id": ["DSD"]}).write_parquet(path)

    def bug(_include_hidden):
        raise KeyError("bug")

    monkeypatch.setattr(discovery, "_fetch_catalog", bug)
    with pytest.raises(KeyError):
        discovery.all_available()


def test_legacy_catalog_is_used_when_the_token_endpoint_fails(tmp_path, monkeypatch):
    import polars as pl

    import opensdmx.discovery as discovery
    from opensdmx.auth import AuthError

    path = tmp_path / "dataflows.parquet"
    monkeypatch.setattr(discovery, "_dataflow_cache_path", lambda: path)
    pl.DataFrame({"df_id": ["DF"], "version": ["1.0"], "df_description": ["x"],
                  "df_structure_id": ["DSD"]}).write_parquet(path)

    def token_down(_include_hidden):
        raise AuthError("token endpoint unreachable")

    monkeypatch.setattr(discovery, "_fetch_catalog", token_down)
    assert discovery.all_available()["df_id"].to_list() == ["DF"]
