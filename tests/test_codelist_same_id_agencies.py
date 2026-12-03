"""`codelist/ALL/<id>` can return same-named codelists of several agencies
(OECD `CL_SEX`: IAEG-SDGs and OECD). Only the one the DSD references counts."""
from __future__ import annotations

import sqlite3
from unittest.mock import patch

import opensdmx.db_cache as db_cache
from opensdmx.discovery import (
    _get_dimension_description,
    get_dimension_values,
)

_NS = (
    'xmlns:message="http://www.sdmx.org/resources/sdmxml/schemas/v2_1/message" '
    'xmlns:structure="http://www.sdmx.org/resources/sdmxml/schemas/v2_1/structure" '
    'xmlns:common="http://www.sdmx.org/resources/sdmxml/schemas/v2_1/common" '
    'xmlns:xml="http://www.w3.org/XML/1998/namespace"'
)


def _codelist(agency: str, name: str, codes: dict[str, str]) -> str:
    body = "".join(
        f'<structure:Code id="{c}"><common:Name xml:lang="en">{n}</common:Name></structure:Code>'
        for c, n in codes.items()
    )
    return (
        f'<structure:Codelist id="CL_SEX" agencyID="{agency}" version="1.0">'
        f'<common:Name xml:lang="en">{name}</common:Name>{body}</structure:Codelist>'
    )


_TWO_AGENCIES_XML = (
    f'<?xml version="1.0" encoding="utf-8"?><message:Structure {_NS}><message:Structures>'
    "<structure:Codelists>"
    + _codelist("IAEG-SDGs", "SDG sex code list", {"_T": "Both sexes", "F": "Female", "M": "Male", "X": "Other"})
    + _codelist("OECD", "Sex", {"_T": "Total", "F": "Female", "M": "Male"})
    + "</structure:Codelists></message:Structures></message:Structure>"
).encode()

_PROVIDER = {
    "name": "OECD",
    "base_url": "https://sdmx.oecd.org/public/rest",
    "agency_id": "OECD",
    "rate_limit": 0.0,
    "language": "en",
}


def _dataset(agency: str | None) -> dict:
    return {
        "df_id": "DF_TEST",
        "version": "1.0",
        "df_description": "Test",
        "df_structure_id": "DSD_TEST",
        "dimensions": {"SEX": {"id": "SEX", "position": 1, "codelist_id": "CL_SEX", "codelist_agency": agency}},
        "filters": {"SEX": "."},
    }


def _values(agency: str | None) -> list[dict]:
    with patch("opensdmx.discovery.get_provider", return_value=_PROVIDER), \
         patch("opensdmx.discovery.sdmx_request_xml", return_value=_TWO_AGENCIES_XML) as req:
        df = get_dimension_values(_dataset(agency), "SEX")
    return sorted(df.to_dicts(), key=lambda r: r["id"]), req.call_count


def test_values_come_from_the_referenced_agency_only():
    cold, calls_cold = _values("OECD")
    warm, calls_warm = _values("OECD")
    assert cold == [
        {"id": "F", "name": "Female"},
        {"id": "M", "name": "Male"},
        {"id": "_T", "name": "Total"},
    ]
    assert (calls_cold, calls_warm) == (1, 0)
    assert warm == cold


def test_unknown_agency_keeps_every_code_once():
    rows, _ = _values(None)
    ids = [r["id"] for r in rows]
    assert sorted(ids) == sorted(set(ids)) == ["F", "M", "X", "_T"]


def test_description_comes_from_the_referenced_agency():
    with patch("opensdmx.discovery.get_provider", return_value=_PROVIDER), \
         patch("opensdmx.discovery.sdmx_request_xml", return_value=_TWO_AGENCIES_XML):
        assert _get_dimension_description("CL_SEX", "OECD") == "Sex"


def test_dims_keep_the_codelist_agency():
    dims = {"SEX": {"id": "SEX", "position": 1, "codelist_id": "CL_SEX", "codelist_agency": "OECD"}}
    db_cache.save_dims("DSD_AGENCY", dims)
    cached = db_cache.get_cached_dims("DSD_AGENCY")
    assert cached is not None
    assert cached["SEX"]["codelist_agency"] == "OECD"


def test_old_structure_cache_is_migrated_and_emptied(tmp_path, monkeypatch):
    db = tmp_path / "cache.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE structure_dims (structure_id TEXT NOT NULL, dimension_id TEXT NOT NULL, "
        "position INTEGER, codelist_id TEXT, cached_at REAL NOT NULL, "
        "PRIMARY KEY (structure_id, dimension_id))"
    )
    conn.execute("INSERT INTO structure_dims VALUES ('DSD_OLD', 'SEX', 1, 'CL_SEX', 1e12)")
    conn.commit()
    conn.close()
    monkeypatch.setattr(db_cache, "_get_db_path", lambda: db)
    assert db_cache.get_cached_dims("DSD_OLD") is None
    cols = {r[1] for r in sqlite3.connect(db).execute("PRAGMA table_info(structure_dims)")}
    assert "codelist_agency" in cols
