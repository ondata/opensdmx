"""Mocked HTTP tests for sdmx_request_csv, all_available, get_data."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import httpx
import polars as pl
import pytest

from opensdmx.base import (
    _is_retryable_exception,
    _provider_cache_key,
    _rate_limit_lock_file,
    sdmx_request,
    sdmx_request_csv,
    set_provider,
    _use_split_rate_limit,
)
from opensdmx.discovery import all_available
from opensdmx.retrieval import get_data


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------

_ISTAT_DATAFLOW_XML = b"""<?xml version="1.0"?>
<message:Structure
    xmlns:message="http://www.sdmx.org/resources/sdmxml/schemas/v2_1/message"
    xmlns:structure="http://www.sdmx.org/resources/sdmxml/schemas/v2_1/structure"
    xmlns:common="http://www.sdmx.org/resources/sdmxml/schemas/v2_1/common">
  <message:Structures>
    <structure:Dataflows>
      <structure:Dataflow id="22_289" agencyID="IT1" version="1.0">
        <common:Name xml:lang="it">Popolazione residente</common:Name>
        <structure:Structure><Ref id="DCIS_POPRES1_24"/></structure:Structure>
      </structure:Dataflow>
      <structure:Dataflow id="99_999" agencyID="IT1" version="1.0">
        <common:Name xml:lang="it">No constraint</common:Name>
        <structure:Structure><Ref id="DSD_99_999"/></structure:Structure>
      </structure:Dataflow>
    </structure:Dataflows>
  </message:Structures>
</message:Structure>"""

_ISTAT_CC_XML = b"""<?xml version="1.0"?>
<message:Structure
    xmlns:message="http://www.sdmx.org/resources/sdmxml/schemas/v2_1/message"
    xmlns:structure="http://www.sdmx.org/resources/sdmxml/schemas/v2_1/structure"
    xmlns:common="http://www.sdmx.org/resources/sdmxml/schemas/v2_1/common">
  <message:Structures>
    <structure:Constraints>
      <structure:ContentConstraint id="CC_22_289" agencyID="IT1" version="1.0" isFinal="false" type="Actual">
        <structure:ConstraintAttachment>
          <structure:Dataflow>
            <Ref id="22_289_DF_DCIS_POPRES1_24" version="1.0" agencyID="IT1" package="datastructure" class="Dataflow"/>
          </structure:Dataflow>
        </structure:ConstraintAttachment>
        <structure:CubeRegion include="true">
          <common:KeyValue id="FREQ"><common:Value>A</common:Value></common:KeyValue>
        </structure:CubeRegion>
      </structure:ContentConstraint>
    </structure:Constraints>
  </message:Structures>
</message:Structure>"""

_DATAFLOW_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<message:Structure
    xmlns:message="http://www.sdmx.org/resources/sdmxml/schemas/v2_1/message"
    xmlns:structure="http://www.sdmx.org/resources/sdmxml/schemas/v2_1/structure"
    xmlns:common="http://www.sdmx.org/resources/sdmxml/schemas/v2_1/common">
  <message:Structures>
    <structure:Dataflows>
      <structure:Dataflow id="UNE_RT_M" agencyID="ESTAT" version="1.0">
        <common:Name xml:lang="en">Monthly unemployment</common:Name>
        <structure:Structure>
          <Ref id="DSD_UNE_RT_M"/>
        </structure:Structure>
      </structure:Dataflow>
    </structure:Dataflows>
  </message:Structures>
</message:Structure>"""

_CSV_CONTENT = b"FREQ,GEO,TIME_PERIOD,OBS_VALUE\nM,IT,2020-01,7.5\nM,IT,2020-04,6.8\n"


def _mock_http_client(content: bytes):
    """Return a patch for httpx.Client that serves *content* on any GET."""
    resp = MagicMock()
    resp.content = content
    resp.raise_for_status = MagicMock()

    client = MagicMock()
    client.__enter__ = MagicMock(return_value=client)
    client.__exit__ = MagicMock(return_value=False)
    client.get = MagicMock(return_value=resp)

    return patch("opensdmx.base.httpx.Client", return_value=client)


@pytest.fixture(autouse=True)
def _use_eurostat():
    set_provider("eurostat")


# ---------------------------------------------------------------------------
# sdmx_request_csv
# ---------------------------------------------------------------------------

class TestSdmxRequestCsv:
    def test_returns_dataframe(self):
        with _mock_http_client(_CSV_CONTENT):
            df = sdmx_request_csv("data/UNE_RT_M")
        assert isinstance(df, pl.DataFrame)
        assert df.shape == (2, 4)

    def test_columns_present(self):
        with _mock_http_client(_CSV_CONTENT):
            df = sdmx_request_csv("data/UNE_RT_M")
        assert set(df.columns) == {"FREQ", "GEO", "TIME_PERIOD", "OBS_VALUE"}

    def test_time_period_is_string(self):
        """TIME_PERIOD must remain Utf8 — parsed later by get_data."""
        with _mock_http_client(_CSV_CONTENT):
            df = sdmx_request_csv("data/UNE_RT_M")
        assert df["TIME_PERIOD"].dtype == pl.Utf8

    @staticmethod
    def _fetch(content: bytes, content_type: str = "text/csv"):
        resp = MagicMock()
        resp.content = content
        resp.status_code = 200
        resp.headers = {"content-type": content_type}
        with patch("opensdmx.base.sdmx_request", return_value=resp):
            return sdmx_request_csv("data/X")

    @staticmethod
    def _zip(members: dict[str, bytes]) -> bytes:
        import io
        import zipfile

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            for name, data in members.items():
                zf.writestr(name, data)
        return buf.getvalue()

    def test_plain_csv_unchanged(self):
        df = self._fetch(_CSV_CONTENT)
        assert df.shape == (2, 4)
        assert df["OBS_VALUE"].dtype == pl.Float64

    def test_zip_with_one_csv(self):
        """A zipped CSV answer is unpacked (generic guard, no known provider sends one)."""
        df = self._fetch(self._zip({"data.csv": _CSV_CONTENT}), "application/zip")
        assert df.shape == (2, 4)
        assert df["TIME_PERIOD"].dtype == pl.Utf8

    def test_zip_with_several_csv_concatenated(self):
        quarterly = b"FREQ,GEO,TIME_PERIOD,OBS_VALUE\nQ,IT,2020-Q1,7.1\n"
        df = self._fetch(
            self._zip({"m.csv": _CSV_CONTENT, "q.csv": quarterly}), "application/zip"
        )
        assert df.height == 3
        assert set(df["FREQ"].to_list()) == {"M", "Q"}

    def test_zip_without_csv_raises(self):
        from opensdmx.base import NonCsvResponseError

        with pytest.raises(NonCsvResponseError, match="no CSV"):
            self._fetch(self._zip({"readme.txt": b"x"}), "application/zip")

    def test_xml_body_raises_with_snippet(self):
        from opensdmx.base import NonCsvResponseError

        body = b'<?xml version="1.0"?>\n<error>Something went wrong</error>'
        with pytest.raises(NonCsvResponseError) as exc:
            self._fetch(body, "application/xml")
        msg = str(exc.value)
        assert "application/xml" in msg
        assert "HTTP 200" in msg
        assert "Something went wrong" in msg

    def test_json_body_raises(self):
        from opensdmx.base import NonCsvResponseError

        with pytest.raises(NonCsvResponseError, match="application/json"):
            self._fetch(b'{"error": "too big"}', "application/json")

    def test_eurostat_async_envelope_names_the_id(self):
        from opensdmx.base import NonCsvResponseError

        body = b"""<env:Envelope xmlns:env="http://schemas.xmlsoap.org/soap/envelope/">
    <env:Header />
    <env:Body>
        <ns0:syncResponse xmlns:ns0="http://estat.ec.europa.eu/disschain/soap/extraction">
            <processingTime>412</processingTime>
            <queued>
                <id>98de05ea-540a-43d3-903b-7c9e14faf808</id>
                <status>SUBMITTED</status>
            </queued>
        </ns0:syncResponse>
    </env:Body>
</env:Envelope>"""
        with pytest.raises(NonCsvResponseError) as exc:
            self._fetch(body, "text/xml")
        msg = str(exc.value)
        assert "asynchronously" in msg
        assert "98de05ea-540a-43d3-903b-7c9e14faf808" in msg

    def test_zip_beyond_expanded_cap_raises(self, monkeypatch):
        from opensdmx.base import NonCsvResponseError

        monkeypatch.setattr("opensdmx.base._ZIP_MAX_EXPANDED_BYTES", 50)
        with pytest.raises(NonCsvResponseError, match="expands beyond"):
            self._fetch(self._zip({"data.csv": _CSV_CONTENT * 10}), "application/zip")

    def test_zip_cap_counts_all_members(self, monkeypatch):
        from opensdmx.base import NonCsvResponseError

        monkeypatch.setattr("opensdmx.base._ZIP_MAX_EXPANDED_BYTES", len(_CSV_CONTENT) + 10)
        with pytest.raises(NonCsvResponseError, match="expands beyond"):
            self._fetch(
                self._zip({"a.csv": _CSV_CONTENT, "b.csv": _CSV_CONTENT}), "application/zip"
            )

    def test_declared_separator_and_null_values(self):
        """Bundesbank: `;`-separated, `.` for missing, trailing blank \\r\\n line."""
        set_provider("bundesbank")
        body = (
            b"\xef\xbb\xbfDATAFLOW;FREQ;TIME_PERIOD;OBS_VALUE;OBS_STATUS\r\n"
            b"BBK:BBEX3(1.0);D;2026-11-01;.;K\r\n"
            b"BBK:BBEX3(1.0);D;2026-11-02;1.1216;\r\n"
            b"\r\n"
        )
        df = self._fetch(body)
        assert df.height == 2
        assert df["OBS_VALUE"].to_list() == [None, 1.1216]

    def test_structure_specific_xml_is_parsed(self):
        """INSEE answers SDMX-ML StructureSpecificData whatever Accept says."""
        body = b"""<?xml version='1.0' encoding='UTF-8'?>
<message:StructureSpecificData xmlns:message="http://www.sdmx.org/resources/sdmxml/schemas/v2_1/message" xmlns:ss="http://www.sdmx.org/resources/sdmxml/schemas/v2_1/data/structurespecific" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
  <message:Header><message:ID>X</message:ID></message:Header>
  <message:DataSet ss:structureRef="FR1_X_1_0" xsi:type="ns1:DataSetType">
    <Series FREQ="A" REF_AREA="FE" IDBANK="010548517">
      <Obs TIME_PERIOD="2023" OBS_VALUE="2849.1" OBS_STATUS="A"/>
      <Obs TIME_PERIOD="2024" OBS_VALUE="2915.7" OBS_STATUS="P"/>
    </Series>
    <Series FREQ="A" REF_AREA="FE" IDBANK="010548511">
      <Obs TIME_PERIOD="2024" OBS_VALUE="1.2" OBS_STATUS="A"/>
    </Series>
  </message:DataSet>
</message:StructureSpecificData>"""
        df = self._fetch(body, "application/xml")
        assert df.height == 3
        assert set(df.columns) == {"FREQ", "REF_AREA", "IDBANK", "TIME_PERIOD", "OBS_VALUE", "OBS_STATUS"}
        assert df["OBS_VALUE"].dtype == pl.Float64
        assert df["IDBANK"].to_list() == ["010548517", "010548517", "010548511"]

    def test_declared_csv_accept_is_sent(self):
        """BIS answers XML to text/csv; the SDMX-CSV media type is declared."""
        set_provider("bis")
        resp = MagicMock()
        resp.content = _CSV_CONTENT
        with patch("opensdmx.base.sdmx_request", return_value=resp) as mock_req:
            sdmx_request_csv("data/X")
        assert mock_req.call_args.kwargs["accept"] == "application/vnd.sdmx.data+csv;version=1.0.0"

    def test_csv_with_bom_unchanged(self):
        df = self._fetch(b"\xef\xbb\xbf" + _CSV_CONTENT)
        assert df.height == 2

    @pytest.mark.parametrize("extra", [{}, {"data_format_param": "SDMX-CSV"}])
    def test_unsupported_params_dropped_without_data_accept(self, extra):
        """unsupported_params applies on every data path, not only with data_accept."""
        set_provider(
            "https://custom.sdmx.org/rest",
            unsupported_params=["lastNObservations"],
            **extra,
        )
        resp = MagicMock()
        resp.content = _CSV_CONTENT
        with patch("opensdmx.base.sdmx_request", return_value=resp) as mock_req:
            sdmx_request_csv("data/X", lastNObservations=1, startPeriod="2020")
        kwargs = mock_req.call_args.kwargs
        assert "lastNObservations" not in kwargs
        assert kwargs["startPeriod"] == "2020"


# ---------------------------------------------------------------------------
# Cross-process serialization via portalocker.Lock
# ---------------------------------------------------------------------------

class TestRateLimitLock:
    def test_portalocker_invoked_with_provider_lock_path(self, monkeypatch, tmp_path):
        """Every HTTP call must acquire the per-provider flock."""
        monkeypatch.setenv("OPENSDMX_CACHE_DIR", str(tmp_path))
        # Clear the lru_cache so the tmp_path override takes effect
        from opensdmx.base import _resolve_cache_base_cached
        _resolve_cache_base_cached.cache_clear()

        set_provider("eurostat")
        expected_path = str(_rate_limit_lock_file())
        assert str(tmp_path) in expected_path

        lock_cm = MagicMock()
        lock_cm.__enter__ = MagicMock(return_value=lock_cm)
        lock_cm.__exit__ = MagicMock(return_value=False)

        with (
            _mock_http_client(_CSV_CONTENT),
            patch("opensdmx.base.portalocker.Lock", return_value=lock_cm) as mock_lock,
        ):
            sdmx_request("data/UNE_RT_M", accept="text/csv")

        assert mock_lock.called
        called_path = mock_lock.call_args.args[0]
        assert called_path == expected_path
        assert "eurostat" in called_path

    def test_custom_provider_blank_agency_gets_url_hash_key(self):
        """Custom URL providers without agency_id must not share the 'custom' key."""
        set_provider("https://example.org/sdmx")
        key_a = _provider_cache_key()

        set_provider("https://other.example.net/api")
        key_b = _provider_cache_key()

        assert key_a != key_b
        assert key_a.startswith("custom_")
        assert key_b.startswith("custom_")


# ---------------------------------------------------------------------------
# all_available
# ---------------------------------------------------------------------------

class TestAllAvailable:
    def test_parses_dataflow_id(self, tmp_path):
        cache = tmp_path / "dataflows.parquet"
        with (
            _mock_http_client(_DATAFLOW_XML),
            patch("opensdmx.discovery._load_cached_dataflows", return_value=None),
            patch("opensdmx.discovery._dataflow_cache_path", return_value=cache),
            patch("opensdmx.discovery._filter_invalid", side_effect=lambda df: df),
        ):
            df = all_available()

        assert df["df_id"][0] == "UNE_RT_M"

    def test_parses_description(self, tmp_path):
        cache = tmp_path / "dataflows.parquet"
        with (
            _mock_http_client(_DATAFLOW_XML),
            patch("opensdmx.discovery._load_cached_dataflows", return_value=None),
            patch("opensdmx.discovery._dataflow_cache_path", return_value=cache),
            patch("opensdmx.discovery._filter_invalid", side_effect=lambda df: df),
        ):
            df = all_available()

        assert df["df_description"][0] == "Monthly unemployment"

    def test_parses_structure_id(self, tmp_path):
        cache = tmp_path / "dataflows.parquet"
        with (
            _mock_http_client(_DATAFLOW_XML),
            patch("opensdmx.discovery._load_cached_dataflows", return_value=None),
            patch("opensdmx.discovery._dataflow_cache_path", return_value=cache),
            patch("opensdmx.discovery._filter_invalid", side_effect=lambda df: df),
        ):
            df = all_available()

        assert df["df_structure_id"][0] == "DSD_UNE_RT_M"

    def test_writes_parquet_cache(self, tmp_path):
        cache = tmp_path / "dataflows.parquet"
        with (
            _mock_http_client(_DATAFLOW_XML),
            patch("opensdmx.discovery._load_cached_dataflows", return_value=None),
            patch("opensdmx.discovery._dataflow_cache_path", return_value=cache),
            patch("opensdmx.discovery._filter_invalid", side_effect=lambda df: df),
        ):
            all_available()

        assert cache.exists()

    def test_istat_bulk_ok_populates_has_constraint(self, tmp_path):
        """all_available() with ISTAT: bulk CC call populates has_constraint True/False."""
        import polars as pl
        cache = tmp_path / "dataflows.parquet"
        set_provider("istat")
        try:
            with (
                patch("opensdmx.discovery.sdmx_request_xml",
                      side_effect=[_ISTAT_DATAFLOW_XML, _ISTAT_CC_XML]),
                patch("opensdmx.discovery._load_cached_dataflows", return_value=None),
                patch("opensdmx.discovery._dataflow_cache_path", return_value=cache),
                patch("opensdmx.discovery._filter_invalid", side_effect=lambda df: df),
                patch("opensdmx.db_cache.save_available_constraints"),
            ):
                df = all_available()
        finally:
            set_provider("eurostat")

        assert "has_constraint" in df.columns
        assert df.filter(pl.col("df_id") == "22_289")["has_constraint"][0] is True
        assert df.filter(pl.col("df_id") == "99_999")["has_constraint"][0] is False

    def test_istat_bulk_fail_sets_has_constraint_null(self, tmp_path):
        """all_available() with ISTAT: bulk CC failure leaves has_constraint as null."""
        cache = tmp_path / "dataflows.parquet"
        set_provider("istat")
        try:
            with (
                patch("opensdmx.discovery.sdmx_request_xml",
                      side_effect=[_ISTAT_DATAFLOW_XML, Exception("bulk CC failed")]),
                patch("opensdmx.discovery._load_cached_dataflows", return_value=None),
                patch("opensdmx.discovery._dataflow_cache_path", return_value=cache),
                patch("opensdmx.discovery._filter_invalid", side_effect=lambda df: df),
            ):
                df = all_available()
        finally:
            set_provider("eurostat")

        assert "has_constraint" in df.columns
        assert df["has_constraint"].null_count() == len(df)

    def test_load_cached_dataflows_adds_missing_has_constraint(self, tmp_path):
        """Old Parquet without has_constraint column gets the column added as null."""
        import polars as pl
        from opensdmx.discovery import _load_cached_dataflows

        old_df = pl.DataFrame({
            "df_id": ["OLD_DF"],
            "version": ["1.0"],
            "df_description": ["Old dataset"],
            "df_structure_id": ["DSD_OLD"],
            # Without it the catalog is rebuilt, not backfilled.
            "df_structure_agency": pl.Series([None], dtype=pl.Utf8),
        })
        cache_path = tmp_path / "dataflows.parquet"
        old_df.write_parquet(cache_path)

        with patch("opensdmx.discovery._dataflow_cache_path", return_value=cache_path):
            result = _load_cached_dataflows()

        assert result is not None
        assert "has_constraint" in result.columns
        assert result["has_constraint"][0] is None


# ---------------------------------------------------------------------------
# get_data
# ---------------------------------------------------------------------------

class TestGetData:
    def _unsorted_df(self):
        return pl.DataFrame({
            "FREQ": ["M", "M"],
            "GEO": ["IT", "IT"],
            "TIME_PERIOD": ["2020-Q2", "2020-Q1"],
            "OBS_VALUE": [6.8, 7.5],
        })

    def test_sorts_by_time_period(self):
        dataset = {"df_id": "UNE_RT_M", "filters": {"FREQ": "M", "GEO": "IT"}}
        with patch("opensdmx.retrieval.sdmx_request_csv", return_value=self._unsorted_df()):
            result = get_data(dataset)

        # Q1 should come before Q2 after sorting
        assert result["OBS_VALUE"][0] == pytest.approx(7.5)
        assert result["OBS_VALUE"][1] == pytest.approx(6.8)

    def test_passes_start_period(self):
        dataset = {"df_id": "UNE_RT_M", "filters": {}}
        stub = pl.DataFrame({"OBS_VALUE": [1.0]})

        with patch("opensdmx.retrieval.sdmx_request_csv", return_value=stub) as mock_csv:
            get_data(dataset, start_period="2020")

        _, kwargs = mock_csv.call_args
        assert kwargs.get("startPeriod") == "2020"

    def test_passes_end_period(self):
        dataset = {"df_id": "UNE_RT_M", "filters": {}}
        stub = pl.DataFrame({"OBS_VALUE": [1.0]})

        with patch("opensdmx.retrieval.sdmx_request_csv", return_value=stub) as mock_csv:
            get_data(dataset, end_period="2021")

        _, kwargs = mock_csv.call_args
        assert kwargs.get("endPeriod") == "2021"

    def test_passes_last_n_observations(self):
        dataset = {"df_id": "UNE_RT_M", "filters": {}}
        stub = pl.DataFrame({"OBS_VALUE": [1.0]})

        with patch("opensdmx.retrieval.sdmx_request_csv", return_value=stub) as mock_csv:
            get_data(dataset, last_n_observations=5)

        _, kwargs = mock_csv.call_args
        assert kwargs.get("lastNObservations") == 5


# ---------------------------------------------------------------------------
# Extra headers in sdmx_request
# ---------------------------------------------------------------------------

class TestExtraHeaders:
    def _get_headers_sent(self, mock_client_class):
        """Extract the headers dict from the last client.get() call."""
        client_instance = mock_client_class.return_value
        call_kwargs = client_instance.get.call_args
        return call_kwargs[1]["headers"]

    def test_extra_header_forwarded(self, tmp_path, monkeypatch):
        monkeypatch.setenv("OPENSDMX_CACHE_DIR", str(tmp_path))
        from opensdmx.base import set_extra_headers
        set_extra_headers({"X-Api-Key": "secret"})
        try:
            with _mock_http_client(b"") as mock_client_class:
                sdmx_request("data/TEST")
            assert self._get_headers_sent(mock_client_class).get("X-Api-Key") == "secret"
        finally:
            set_extra_headers({})

    def test_user_agent_not_overridable(self, tmp_path, monkeypatch):
        monkeypatch.setenv("OPENSDMX_CACHE_DIR", str(tmp_path))
        from opensdmx.base import set_extra_headers
        set_extra_headers({"User-Agent": "hacker"})
        try:
            with _mock_http_client(b"") as mock_client_class:
                sdmx_request("data/TEST")
            assert self._get_headers_sent(mock_client_class)["User-Agent"] != "hacker"
        finally:
            set_extra_headers({})

    def test_accept_overridable(self, tmp_path, monkeypatch):
        monkeypatch.setenv("OPENSDMX_CACHE_DIR", str(tmp_path))
        from opensdmx.base import set_extra_headers
        set_extra_headers({"Accept": "application/json"})
        try:
            with _mock_http_client(b"") as mock_client_class:
                sdmx_request("data/TEST")
            assert self._get_headers_sent(mock_client_class)["Accept"] == "application/json"
        finally:
            set_extra_headers({})


    @pytest.mark.parametrize("method", ["GET", "POST"])
    def test_mixed_case_headers_override_defaults_on_wire(self, tmp_path, monkeypatch, method):
        from opensdmx.base import use_provider

        client = httpx.Client
        transport = httpx.MockTransport(lambda _: httpx.Response(200))
        monkeypatch.setattr(httpx, "Client", lambda **kwargs: client(transport=transport, **kwargs))
        monkeypatch.setenv("OPENSDMX_CACHE_DIR", str(tmp_path))
        monkeypatch.setenv("OPENSDMX_USER_AGENT", "opensdmx-test")
        monkeypatch.setattr("opensdmx.base._extra_headers", {
            "accept": "application/json",
            "user-agent": "ignored",
        })

        with use_provider("https://provider.test"):
            response = sdmx_request("data/TEST", _method=method)

        assert response.request.headers.get_list("Accept") == ["application/json"]
        assert response.request.headers.get_list("User-Agent") == ["opensdmx-test"]


# ---------------------------------------------------------------------------
# Retry behavior — only retry transient failures, never 4xx
# ---------------------------------------------------------------------------

def _http_status_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "http://test/example")
    response = httpx.Response(status, request=request)
    return httpx.HTTPStatusError(f"{status}", request=request, response=response)


def _mock_client_raising_on_status(exc: Exception):
    """Mock httpx.Client where get() returns a response whose raise_for_status raises exc."""
    resp = MagicMock()
    resp.content = b""
    resp.raise_for_status = MagicMock(side_effect=exc)

    client = MagicMock()
    client.__enter__ = MagicMock(return_value=client)
    client.__exit__ = MagicMock(return_value=False)
    client.get = MagicMock(return_value=resp)

    return patch("opensdmx.base.httpx.Client", return_value=client)


def _mock_client_raising_on_get(exc: Exception):
    """Mock httpx.Client where get() itself raises (e.g. timeout, network error)."""
    client = MagicMock()
    client.__enter__ = MagicMock(return_value=client)
    client.__exit__ = MagicMock(return_value=False)
    client.get = MagicMock(side_effect=exc)

    return patch("opensdmx.base.httpx.Client", return_value=client)


class TestIsRetryableExceptionPredicate:
    """Unit tests for the retry predicate, independent of HTTP plumbing."""

    def test_429_not_retryable(self):
        assert _is_retryable_exception(_http_status_error(429)) is False

    def test_403_not_retryable(self):
        assert _is_retryable_exception(_http_status_error(403)) is False

    def test_404_not_retryable(self):
        assert _is_retryable_exception(_http_status_error(404)) is False

    def test_401_not_retryable(self):
        assert _is_retryable_exception(_http_status_error(401)) is False

    def test_500_retryable(self):
        assert _is_retryable_exception(_http_status_error(500)) is True

    def test_502_retryable(self):
        assert _is_retryable_exception(_http_status_error(502)) is True

    def test_503_retryable(self):
        assert _is_retryable_exception(_http_status_error(503)) is True

    def test_504_retryable(self):
        assert _is_retryable_exception(_http_status_error(504)) is True

    def test_501_not_retryable(self):
        """501 Not Implemented is deterministic — retrying never helps."""
        assert _is_retryable_exception(_http_status_error(501)) is False

    def test_connect_timeout_retryable(self):
        assert _is_retryable_exception(httpx.ConnectTimeout("timeout")) is True

    def test_read_timeout_retryable(self):
        assert _is_retryable_exception(httpx.ReadTimeout("timeout")) is True

    def test_connect_error_retryable(self):
        assert _is_retryable_exception(httpx.ConnectError("conn refused")) is True

    def test_unknown_exception_not_retryable(self):
        """Don't retry on non-network exceptions (programming bugs, etc.)."""
        assert _is_retryable_exception(ValueError("bad value")) is False
        assert _is_retryable_exception(RuntimeError("oops")) is False


class TestRetryBehavior:
    """Integration-level: count actual HTTP attempts through sdmx_request."""

    @pytest.fixture(autouse=True)
    def _fast_retry(self, monkeypatch):
        """Disable backoff waits so retry tests stay fast.

        The @retry decorator on _do_request is rebuilt on every sdmx_request call,
        so patching wait_exponential at the module name resolves before the
        decorator is constructed.
        """
        from tenacity import wait_none
        monkeypatch.setattr("opensdmx.base.wait_exponential", lambda **kwargs: wait_none())

    def test_429_makes_one_call_no_retry(self, tmp_path, monkeypatch):
        """A 429 must NOT trigger retries — would amplify the rate-limit hit."""
        monkeypatch.setenv("OPENSDMX_CACHE_DIR", str(tmp_path))
        with _mock_client_raising_on_status(_http_status_error(429)) as mock_client_class:
            with pytest.raises(httpx.HTTPStatusError):
                sdmx_request("data/TEST")
        client_instance = mock_client_class.return_value
        assert client_instance.get.call_count == 1

    def test_403_makes_one_call_no_retry(self, tmp_path, monkeypatch):
        monkeypatch.setenv("OPENSDMX_CACHE_DIR", str(tmp_path))
        with _mock_client_raising_on_status(_http_status_error(403)) as mock_client_class:
            with pytest.raises(httpx.HTTPStatusError):
                sdmx_request("data/TEST")
        client_instance = mock_client_class.return_value
        assert client_instance.get.call_count == 1

    def test_404_makes_one_call_no_retry(self, tmp_path, monkeypatch):
        monkeypatch.setenv("OPENSDMX_CACHE_DIR", str(tmp_path))
        with _mock_client_raising_on_status(_http_status_error(404)) as mock_client_class:
            with pytest.raises(httpx.HTTPStatusError):
                sdmx_request("data/TEST")
        client_instance = mock_client_class.return_value
        assert client_instance.get.call_count == 1

    def test_503_retries_three_times(self, tmp_path, monkeypatch):
        """5xx is transient — retry up to 3 attempts, then propagate."""
        monkeypatch.setenv("OPENSDMX_CACHE_DIR", str(tmp_path))
        with _mock_client_raising_on_status(_http_status_error(503)) as mock_client_class:
            with pytest.raises(httpx.HTTPStatusError):
                sdmx_request("data/TEST")
        client_instance = mock_client_class.return_value
        assert client_instance.get.call_count == 3

    def test_connect_timeout_retries_three_times(self, tmp_path, monkeypatch):
        monkeypatch.setenv("OPENSDMX_CACHE_DIR", str(tmp_path))
        with _mock_client_raising_on_get(httpx.ConnectTimeout("slow")) as mock_client_class:
            with pytest.raises(httpx.ConnectTimeout):
                sdmx_request("data/TEST")
        client_instance = mock_client_class.return_value
        assert client_instance.get.call_count == 3

    def test_connect_error_retries_three_times(self, tmp_path, monkeypatch):
        monkeypatch.setenv("OPENSDMX_CACHE_DIR", str(tmp_path))
        with _mock_client_raising_on_get(httpx.ConnectError("refused")) as mock_client_class:
            with pytest.raises(httpx.ConnectError):
                sdmx_request("data/TEST")
        client_instance = mock_client_class.return_value
        assert client_instance.get.call_count == 3

    def test_max_retries_override_one_attempt(self, tmp_path, monkeypatch):
        """_max_retries=1 must short-circuit the default 3 attempts (timeout fast-fail path)."""
        monkeypatch.setenv("OPENSDMX_CACHE_DIR", str(tmp_path))
        with _mock_client_raising_on_get(httpx.ConnectTimeout("slow")) as mock_client_class:
            with pytest.raises(httpx.ConnectTimeout):
                sdmx_request("data/TEST", _max_retries=1)
        client_instance = mock_client_class.return_value
        assert client_instance.get.call_count == 1

    def test_timeout_override_passed_to_httpx_client(self, tmp_path, monkeypatch):
        """_timeout override must reach httpx.Client(timeout=...)."""
        monkeypatch.setenv("OPENSDMX_CACHE_DIR", str(tmp_path))
        with _mock_http_client(b"") as mock_client_class:
            sdmx_request("data/TEST", _timeout=7.5)
        # Call kwargs of httpx.Client(...)
        _, kwargs = mock_client_class.call_args
        assert kwargs["timeout"] == 7.5


# ---------------------------------------------------------------------------
# get_available_values — fast-fail on availableconstraint timeout
# ---------------------------------------------------------------------------

class TestAvailableConstraintTimeout:
    """Verify that availableconstraint times out fast and raises ConstraintsTimeout.

    Provider-specific tuning lives in portals.json (constraint_timeout,
    constraint_max_retries). Only providers that opt in get the fast-fail behavior;
    the rest keep the default 3 retries on transient failures.
    """

    @pytest.fixture(autouse=True)
    def _fast_retry(self, monkeypatch):
        from tenacity import wait_none
        monkeypatch.setattr("opensdmx.base.wait_exponential", lambda **kwargs: wait_none())
        # Force db_cache to re-init schema for the per-test tmp cache dir.
        monkeypatch.setattr("opensdmx.db_cache._INITIALIZED_DBS", set())
        # Skip per-provider rate-limit sleep so multi-attempt cases stay fast.
        monkeypatch.setattr("opensdmx.base._rate_limit_check", lambda is_data=False: None)

    def _dataset(self, df_id: str = "TEST_DF") -> dict:
        return {
            "df_id": df_id,
            "version": "1.0",
            "df_description": "Test",
            "df_structure_id": "TEST_DSD",
            "dimensions": {"FREQ": {"id": "FREQ", "position": 0, "codelist_id": None}},
            "filters": {"FREQ": "."},
        }

    def test_provider_with_override_fast_fails(self, tmp_path, monkeypatch):
        """A provider configured with constraint_timeout + max_retries=1 → fast-fail in 1 call.

        Synthetic override: ISTAT no longer carries these settings (it uses
        contentconstraint, sub-second), but the override mechanism remains valid
        for any provider with a slow availableconstraint.
        """
        from opensdmx.base import PROVIDERS
        from opensdmx.discovery import ConstraintsTimeout, get_available_values

        monkeypatch.setenv("OPENSDMX_CACHE_DIR", str(tmp_path))
        # Hub is on by default for ISTAT; this test exercises the SDMX-REST
        # availableconstraint path explicitly, so we opt out of the hub.
        monkeypatch.setenv("OPENSDMX_DISABLE_HUB", "1")
        monkeypatch.setitem(PROVIDERS["istat"], "constraint_timeout", 30)
        monkeypatch.setitem(PROVIDERS["istat"], "constraint_max_retries", 1)
        monkeypatch.setitem(PROVIDERS["istat"], "constraint_endpoint", "availableconstraint")
        set_provider("istat")
        ds = self._dataset(df_id="TIMEOUT_TEST_DF")
        with _mock_client_raising_on_get(httpx.ConnectTimeout("slow")) as mock_client_class:
            with pytest.raises(ConstraintsTimeout) as excinfo:
                get_available_values(ds)
        assert excinfo.value.df_id == "TIMEOUT_TEST_DF"
        assert excinfo.value.timeout == 30.0
        # 1 constraint attempt (no retry) + 1 serieskeysonly attempt.
        assert mock_client_class.return_value.get.call_count == 2

    def test_env_var_overrides_provider_timeout(self, tmp_path, monkeypatch):
        """OPENSDMX_AVAILCONSTRAINT_TIMEOUT must override the per-provider value."""
        from opensdmx.base import PROVIDERS
        from opensdmx.discovery import ConstraintsTimeout, get_available_values

        monkeypatch.setenv("OPENSDMX_CACHE_DIR", str(tmp_path))
        monkeypatch.setenv("OPENSDMX_AVAILCONSTRAINT_TIMEOUT", "12.0")
        # This test exercises the SDMX-REST availableconstraint timeout path;
        # ISTAT's hub would otherwise be tried first (and also fail), polluting
        # call counts and the recorded timeout. Force the hub off.
        monkeypatch.setenv("OPENSDMX_DISABLE_HUB", "1")
        monkeypatch.setitem(PROVIDERS["istat"], "constraint_timeout", 30)
        monkeypatch.setitem(PROVIDERS["istat"], "constraint_max_retries", 1)
        monkeypatch.setitem(PROVIDERS["istat"], "constraint_endpoint", "availableconstraint")
        set_provider("istat")
        ds = self._dataset(df_id="ENV_TIMEOUT_DF")
        with _mock_client_raising_on_get(httpx.ConnectTimeout("slow")) as mock_client_class:
            with pytest.raises(ConstraintsTimeout) as excinfo:
                get_available_values(ds)
        assert excinfo.value.timeout == 12.0
        _, kwargs = mock_client_class.call_args
        assert kwargs["timeout"] == 12.0

    def test_provider_without_override_keeps_default_retries(self, tmp_path, monkeypatch):
        """Eurostat (no constraint_timeout in portals.json) → 3 retry, module timeout.

        Regression guard: the previous hardcoded 30s + 1 attempt was applied to all
        providers, which silently disabled retries for Eurostat/ABS/BIS/IMF/Derzhstat.
        """
        from opensdmx.discovery import ConstraintsTimeout, get_available_values

        monkeypatch.setenv("OPENSDMX_CACHE_DIR", str(tmp_path))
        # eurostat is set by the module-level autouse fixture
        ds = self._dataset(df_id="EUROSTAT_NO_OVERRIDE_DF")
        with _mock_client_raising_on_get(httpx.ConnectTimeout("slow")) as mock_client_class:
            with pytest.raises(ConstraintsTimeout):
                get_available_values(ds)
        # 3 constraint attempts (default retries) + 1 serieskeysonly attempt.
        assert mock_client_class.return_value.get.call_count == 4

    def test_500_still_raises_constraints_unavailable(self, tmp_path, monkeypatch):
        """Regression: 500 path (hidden dataflow) must keep working."""
        from opensdmx.discovery import ConstraintsUnavailable, get_available_values

        monkeypatch.setenv("OPENSDMX_CACHE_DIR", str(tmp_path))
        ds = self._dataset(df_id="HIDDEN_DF_500")
        with _mock_client_raising_on_status(_http_status_error(500)):
            with pytest.raises(ConstraintsUnavailable):
                get_available_values(ds)


# ---------------------------------------------------------------------------
# get_available_values — endpoint URL build (contentconstraint vs availableconstraint)
# ---------------------------------------------------------------------------

class TestConstraintEndpointPathBuild:
    """Verify the URL path built by get_available_values matches the configured endpoint.

    issue #24: ISTAT switched from `availableconstraint/<df>/all/all?mode=available`
    to `contentconstraint/<agency>/<df>` for sub-second response.
    """

    @pytest.fixture(autouse=True)
    def _setup(self, monkeypatch):
        from tenacity import wait_none
        monkeypatch.setattr("opensdmx.base.wait_exponential", lambda **kwargs: wait_none())
        monkeypatch.setattr("opensdmx.db_cache._INITIALIZED_DBS", set())
        monkeypatch.setattr("opensdmx.base._rate_limit_check", lambda is_data=False: None)

    @staticmethod
    def _dataset(df_id: str) -> dict:
        return {
            "df_id": df_id,
            "version": "1.0",
            "df_description": "Test",
            "df_structure_id": "TEST_DSD",
            "dimensions": {"FREQ": {"id": "FREQ", "position": 0, "codelist_id": None}},
            "filters": {"FREQ": "."},
        }

    def test_istat_has_constraint_false_skips_cc(self, tmp_path, monkeypatch):
        """has_constraint=False: get_available_values skips CC_ and uses availableconstraint.

        The bulk CC probe now runs in all_available() at catalog-build time.
        When the catalog marks a df_id as has_constraint=False, get_available_values
        must not call the per-dataflow contentconstraint endpoint.
        """
        from opensdmx.discovery import get_available_values

        monkeypatch.setenv("OPENSDMX_CACHE_DIR", str(tmp_path))
        monkeypatch.setenv("OPENSDMX_DISABLE_HUB", "1")
        set_provider("istat")
        ds = self._dataset(df_id="22_289_DF_DCIS_POPRES1_24")
        ds["has_constraint"] = False  # populated by all_available() bulk probe

        empty_xml = b'<?xml version="1.0"?><message:Structure xmlns:message="http://www.sdmx.org/resources/sdmxml/schemas/v2_1/message"/>'
        with _mock_http_client(empty_xml) as mock_client_class:
            get_available_values(ds)

        called_urls = [call[0][0] for call in mock_client_class.return_value.get.call_args_list]
        # Must use availableconstraint (dynamic fallback), not per-dataflow contentconstraint
        assert any("availableconstraint" in url for url in called_urls)
        assert not any("/contentconstraint/IT1/" in url for url in called_urls)

    def test_eurostat_uses_contentconstraint_path(self, tmp_path, monkeypatch):
        """Regression: Eurostat path build unchanged (already on contentconstraint)."""
        from opensdmx.discovery import get_available_values

        monkeypatch.setenv("OPENSDMX_CACHE_DIR", str(tmp_path))
        set_provider("eurostat")
        ds = self._dataset(df_id="PRC_HICP_MANR")

        empty_xml = b'<?xml version="1.0"?><message:Structure xmlns:message="http://www.sdmx.org/resources/sdmxml/schemas/v2_1/message"/>'
        with _mock_http_client(empty_xml) as mock_client_class:
            get_available_values(ds)

        called_url = mock_client_class.return_value.get.call_args[0][0]
        assert "/contentconstraint/ESTAT/PRC_HICP_MANR" in called_url


# ---------------------------------------------------------------------------
# Shared rate limit (rate_limit_group)
# ---------------------------------------------------------------------------

class TestRateLimitGroup:
    """Endpoints behind the same per-IP limit share timestamp and lock files."""

    def test_istat_hvd_shares_the_istat_files(self, monkeypatch, tmp_path):
        """ISTAT SDMXWS and HVD sit on one host with one 5-requests/min limit."""
        monkeypatch.setenv("OPENSDMX_CACHE_DIR", str(tmp_path))
        from opensdmx.base import _rate_limit_file, _resolve_cache_base_cached
        _resolve_cache_base_cached.cache_clear()

        try:
            set_provider("istat")
            istat_files = (_rate_limit_file(), _rate_limit_lock_file())
            set_provider("istat_hvd")
            assert (_rate_limit_file(), _rate_limit_lock_file()) == istat_files
            assert _provider_cache_key() == "istat_hvd"  # the cache stays separate
        finally:
            set_provider("eurostat")

    def test_group_members_share_one_lock_even_with_data_rate_limit(self, monkeypatch, tmp_path):
        """A split member would take `<group>.data.lock` and run beside the unsplit one."""
        monkeypatch.setenv("OPENSDMX_CACHE_DIR", str(tmp_path))
        from opensdmx.base import PROVIDERS, _rate_limit_interval, _resolve_cache_base_cached
        _resolve_cache_base_cached.cache_clear()

        monkeypatch.setitem(PROVIDERS, "istat", {**PROVIDERS["istat"], "data_rate_limit": 40.0})

        try:
            set_provider("istat")
            assert not _use_split_rate_limit(is_data=True)
            istat_data_lock = _rate_limit_lock_file(is_data=True)
            set_provider("istat_hvd")
            assert _rate_limit_lock_file(is_data=True) == istat_data_lock
            assert istat_data_lock.name == "istat.lock"

            # One timer, so the strictest member interval applies to every member.
            for name in ("istat", "istat_hvd"):
                set_provider(name)
                assert _rate_limit_interval(is_data=True) == 40.0
                assert _rate_limit_interval(is_data=False) == 15.0

            monkeypatch.setitem(PROVIDERS, "istat_hvd", {**PROVIDERS["istat_hvd"], "rate_limit": 20.0})
            set_provider("istat")
            assert _rate_limit_interval(is_data=False) == 20.0
        finally:
            set_provider("eurostat")

    def test_path_like_group_from_set_provider_falls_back(self, monkeypatch, tmp_path):
        """`set_provider(url, rate_limit_group=...)` skips the portals.json validation."""
        monkeypatch.setenv("OPENSDMX_CACHE_DIR", str(tmp_path))
        from opensdmx.base import _rate_limit_file, _resolve_cache_base_cached
        _resolve_cache_base_cached.cache_clear()

        try:
            set_provider("https://a.example.org/rest", agency_id="XYZ", rate_limit_group="../report")
            assert _rate_limit_file().parent == tmp_path / "rate_limit"
            assert _rate_limit_file().name == "XYZ.log"
        finally:
            set_provider("eurostat")

    def test_provider_without_a_group_keeps_its_own_files(self, monkeypatch, tmp_path):
        monkeypatch.setenv("OPENSDMX_CACHE_DIR", str(tmp_path))
        from opensdmx.base import _rate_limit_file, _resolve_cache_base_cached
        _resolve_cache_base_cached.cache_clear()

        try:
            set_provider("eurostat")
            assert _rate_limit_file().name == "eurostat.log"
            assert _rate_limit_lock_file().name == "eurostat.lock"
        finally:
            set_provider("eurostat")


# ---------------------------------------------------------------------------
# Split rate limiter (data_rate_limit)
# ---------------------------------------------------------------------------

class TestSplitRateLimit:
    """Tests for per-provider data_rate_limit splitting data and structure timers."""

    def test_no_split_for_provider_without_data_rate_limit(self):
        """Provider without data_rate_limit never activates split path."""
        set_provider("eurostat")  # no data_rate_limit
        assert not _use_split_rate_limit(is_data=True)
        assert not _use_split_rate_limit(is_data=False)

    def test_split_active_for_provider_with_data_rate_limit(self):
        """Provider with data_rate_limit activates split only for data calls."""
        set_provider("oecd")  # data_rate_limit: 60
        assert _use_split_rate_limit(is_data=True)
        assert not _use_split_rate_limit(is_data=False)

    def test_data_lock_file_differs_from_structure_lock_file(self, monkeypatch, tmp_path):
        """When split is active, data and structure use different lock files."""
        monkeypatch.setenv("OPENSDMX_CACHE_DIR", str(tmp_path))
        from opensdmx.base import _resolve_cache_base_cached
        _resolve_cache_base_cached.cache_clear()

        set_provider("oecd")
        struct_lock = _rate_limit_lock_file(is_data=False)
        data_lock = _rate_limit_lock_file(is_data=True)
        assert struct_lock != data_lock
        assert struct_lock.name.endswith(".lock")
        assert data_lock.name.endswith(".data.lock")

    def test_no_split_same_lock_for_unified_provider(self, monkeypatch, tmp_path):
        """Provider without data_rate_limit: data and structure share one lock file."""
        monkeypatch.setenv("OPENSDMX_CACHE_DIR", str(tmp_path))
        from opensdmx.base import _resolve_cache_base_cached
        _resolve_cache_base_cached.cache_clear()

        set_provider("eurostat")
        struct_lock = _rate_limit_lock_file(is_data=False)
        data_lock = _rate_limit_lock_file(is_data=True)
        assert struct_lock == data_lock

    def test_data_request_uses_data_lock(self, monkeypatch, tmp_path):
        """sdmx_request_csv acquires the .data.lock file for providers with data_rate_limit."""
        monkeypatch.setenv("OPENSDMX_CACHE_DIR", str(tmp_path))
        from opensdmx.base import _resolve_cache_base_cached
        _resolve_cache_base_cached.cache_clear()

        set_provider("oecd")
        expected_lock = str(_rate_limit_lock_file(is_data=True))

        lock_cm = MagicMock()
        lock_cm.__enter__ = MagicMock(return_value=lock_cm)
        lock_cm.__exit__ = MagicMock(return_value=False)

        with (
            _mock_http_client(_CSV_CONTENT),
            patch("opensdmx.base.portalocker.Lock", return_value=lock_cm) as mock_lock,
        ):
            sdmx_request_csv("data/OECD_DF")

        called_path = mock_lock.call_args.args[0]
        assert called_path == expected_lock
        assert ".data.lock" in called_path

    def test_structure_request_uses_plain_lock_even_for_split_provider(
        self, monkeypatch, tmp_path
    ):
        """sdmx_request (structure) uses the plain .lock even when data_rate_limit is set."""
        monkeypatch.setenv("OPENSDMX_CACHE_DIR", str(tmp_path))
        from opensdmx.base import _resolve_cache_base_cached
        _resolve_cache_base_cached.cache_clear()

        set_provider("oecd")
        plain_lock = str(_rate_limit_lock_file(is_data=False))

        lock_cm = MagicMock()
        lock_cm.__enter__ = MagicMock(return_value=lock_cm)
        lock_cm.__exit__ = MagicMock(return_value=False)

        with (
            _mock_http_client(_CSV_CONTENT),
            patch("opensdmx.base.portalocker.Lock", return_value=lock_cm) as mock_lock,
        ):
            sdmx_request("dataflow/OECD/all", accept="application/xml")

        called_path = mock_lock.call_args.args[0]
        assert called_path == plain_lock
        assert ".data.lock" not in called_path


# ---------------------------------------------------------------------------
# POST branch + base-url override in sdmx_request (used by the INPS hub)
# ---------------------------------------------------------------------------

def _mock_post_client(content: bytes = b"{}"):
    """httpx.Client mock exposing both get and post, serving *content*."""
    resp = MagicMock()
    resp.content = content
    resp.raise_for_status = MagicMock()

    client = MagicMock()
    client.__enter__ = MagicMock(return_value=client)
    client.__exit__ = MagicMock(return_value=False)
    client.post = MagicMock(return_value=resp)
    client.get = MagicMock(return_value=resp)
    return patch("opensdmx.base.httpx.Client", return_value=client), client


class TestPostBranch:
    def test_post_method_json_body_and_base_url(self, tmp_path, monkeypatch):
        monkeypatch.setenv("OPENSDMX_CACHE_DIR", str(tmp_path))
        cm, client = _mock_post_client()
        with cm:
            sdmx_request(
                "nodes/3/x",
                accept="application/json",
                _method="POST",
                _json_body=[{"id": "A"}],
                _base_url="https://hub.test/api",
            )
        assert client.post.called
        assert not client.get.called          # POST must not fall through to GET
        args, kwargs = client.post.call_args
        assert args[0] == "https://hub.test/api/nodes/3/x"   # base-url override honored
        assert kwargs["json"] == [{"id": "A"}]
        assert kwargs["headers"]["Content-Type"] == "application/json"
        assert kwargs["headers"]["Accept"] == "application/json"

    def test_get_is_default_and_no_content_type(self, tmp_path, monkeypatch):
        monkeypatch.setenv("OPENSDMX_CACHE_DIR", str(tmp_path))
        cm, client = _mock_post_client()
        with cm:
            sdmx_request("data/TEST", accept="text/csv")
        assert client.get.called
        assert not client.post.called
        _, kwargs = client.get.call_args
        assert "Content-Type" not in kwargs["headers"]


# ---------------------------------------------------------------------------
# Hub-only get_data path (INPS): full download + client-side filter/window
# ---------------------------------------------------------------------------

class TestHubOnlyGetData:
    def test_filters_dimensions_and_year_window(self):
        set_provider("inps")
        try:
            full = pl.DataFrame({
                "TERRITORIO": ["ITC4", "ITC1", "ITC4"],
                "TIME_PERIOD": ["2021", "2021", "2020"],
                "OBS_VALUE": [1.0, 2.0, 3.0],
            })
            dataset = {"df_id": "DFB_X", "version": "1.0", "filters": {"TERRITORIO": "ITC4"}}
            with patch("opensdmx.inps.get_data", return_value=full):
                result = get_data(dataset, start_period="2021", end_period="2021")
            # only ITC4 (dimension filter) and only 2021 (year window) survive
            assert result["TERRITORIO"].to_list() == ["ITC4"]
            assert result["OBS_VALUE"].to_list() == [1.0]
        finally:
            set_provider("eurostat")

    def test_warns_and_ignores_last_n(self, caplog):
        set_provider("inps")
        try:
            full = pl.DataFrame({"TIME_PERIOD": ["2021"], "OBS_VALUE": [1.0]})
            dataset = {"df_id": "DFB_X", "version": "1.0", "filters": {}}
            with patch("opensdmx.inps.get_data", return_value=full):
                with caplog.at_level("WARNING"):
                    result = get_data(dataset, last_n_observations=5)
            assert any("first_n/last_n" in r.message for r in caplog.records)
            assert result.height == 1          # data still returned, arg ignored
        finally:
            set_provider("eurostat")
