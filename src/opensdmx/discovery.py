"""Functions for discovering and exploring SDMX datasets."""

from __future__ import annotations


class ConstraintsUnavailable(Exception):
    """Raised when the availableconstraint endpoint returns 500 (hidden/not-yet-public dataflow)."""


class ConstraintsTimeout(Exception):
    """Raised when the availableconstraint endpoint times out (slow provider backend)."""

    def __init__(self, df_id: str, timeout: float):
        self.df_id = df_id
        self.timeout = timeout
        super().__init__(
            f"Constraints request timed out after {timeout:.1f}s for {df_id}. "
            f"Set OPENSDMX_AVAILCONSTRAINT_TIMEOUT to override."
        )


import copy
import json
import logging
import os
import re
import sqlite3
import time
from pathlib import Path
from typing import Any, NamedTuple, TypedDict, cast

logger = logging.getLogger(__name__)


class _DataflowRecord(TypedDict):
    df_id: str
    version: str | None
    df_description: str | None
    df_structure_id: str | None
    df_structure_agency: str | None
    df_keywords: str | None
    df_last_update: str | None
    df_notes: str | None
    df_bulk_files: str | None
    df_geo_dim: str | None
    df_file_only: bool | None
    df_layout: str | None
    df_sdmx_description: str | None

import httpx
import polars as pl
import portalocker.exceptions
from lxml import etree

from .base import (
    _bound_to_dataset,
    _current_provider_value,
    explain_cached,
    get_agency_id,
    get_cache_dir,
    get_provider,
    provider_label,
    sdmx_request_xml,
)
from .utils import get_description_by_lang, get_name_by_lang, xml_attr_safe, xml_parse

from .auth import AuthError
from .cache_config import DATAFLOWS_CACHE_TTL

# Failures a best-effort fallback exists for: the provider or the network
# (httpx), the disk or the cache lock (OSError, portalocker), a malformed
# response (lxml for XML, json for the INPS hub), a damaged or outdated cache
# file (polars) or a locked or damaged cache.db (sqlite3, not an OSError).
# Anything else is a bug and must reach the user instead of vanishing into the
# fallback.
RECOVERABLE_ERRORS: tuple[type[Exception], ...] = (
    httpx.HTTPError,
    OSError,
    portalocker.exceptions.LockException,
    etree.XMLSyntaxError,
    json.JSONDecodeError,
    pl.exceptions.PolarsError,
    sqlite3.Error,
)


def _struct_path(endpoint: str) -> str:
    """Prepend metadata_prefix to structure endpoint paths when configured."""
    prefix = get_provider().get("metadata_prefix", "")
    return f"{prefix}/{endpoint}" if prefix else endpoint


def _codelist_path(codelist_id: str) -> str:
    """Build the SDMX-REST path for a codelist.

    Most providers answer codelists from the catch-all agency `ALL`; a provider
    whose server only answers for its own agency declares `codelist_agency`.
    """
    agency = get_provider().get("codelist_agency", "ALL")
    return _struct_path(f"codelist/{agency}/{codelist_id}")


def codelist_cache_key(codelist_id: str, agency: str | None, lang: str) -> str:
    """Cache key of a codelist's values: the agency is part of it when known,
    because `codelist/ALL/<id>` can return same-named codelists of other agencies."""
    return f"{agency}/{codelist_id}:{lang}" if agency else f"{codelist_id}:{lang}"


def _codelist_nodes(root: Any, ns: dict[str, str], agency: str | None) -> list[Any]:
    """`Codelist` elements of a response, narrowed to `agency` when it matches any.

    `codelist/ALL/<id>` returns every agency's codelist with that id (OECD:
    `CL_AREA` of IAEG-SDGs, IMF, OECD, OECD.DAF). The DSD names the one it uses.
    """
    struct_ns = ns.get("structure", "")
    tag = f"{{{struct_ns}}}Codelist" if struct_ns else "Codelist"
    nodes = list(root.iter(tag))
    if agency:
        matching = [n for n in nodes if n.get("agencyID") == agency]
        if matching:
            return matching
    # Responses without a Codelist wrapper: read the codes from the root.
    return nodes or [root]


def _dataflow_cache_path() -> Path:
    path: Path = get_cache_dir() / "dataflows.parquet"
    return path


# Optional catalog columns: present on the fresh REST build but not on a hub-only
# frame or a cache written before they existed. Backfilled as null so every
# consumer sees a stable schema regardless of provider or cache age.
_OPTIONAL_CATALOG_COLUMNS: dict[str, Any] = {
    "has_constraint": pl.Boolean,
    "df_structure_agency": pl.Utf8,
    "df_keywords": pl.Utf8,
    "df_last_update": pl.Utf8,
    "df_notes": pl.Utf8,
    "df_bulk_files": pl.Utf8,
    "df_geo_dim": pl.Utf8,
    "df_file_only": pl.Boolean,
    "df_layout": pl.Utf8,
    "df_sdmx_description": pl.Utf8,
}


def _ensure_catalog_columns(df: pl.DataFrame) -> pl.DataFrame:
    """Add any missing optional catalog columns as null, for schema stability."""
    missing = [
        pl.lit(None).cast(dtype).alias(name)
        for name, dtype in _OPTIONAL_CATALOG_COLUMNS.items()
        if name not in df.columns
    ]
    return df.with_columns(missing) if missing else df


def _load_cached_dataflows(allow_legacy: bool = False) -> pl.DataFrame | None:
    """Return cached dataflow list if it exists and is within the configured TTL.

    `allow_legacy` also accepts a catalog written before `df_structure_agency`."""
    path = _dataflow_cache_path()
    if path.exists():
        age = time.time() - path.stat().st_mtime
        if age < DATAFLOWS_CACHE_TTL:
            df = pl.read_parquet(path)
            # A catalog written before df_structure_agency existed cannot tell
            # same-named DSDs apart (wrong data keys): rebuild it once instead
            # of backfilling null. Every catalog written now carries the column.
            if "df_structure_agency" not in df.columns and not allow_legacy:
                return None
            # Same for a catalog written before df_file_only or df_layout, when the
            # provider declares them: backfilled null would hide every file-only
            # dataflow, and leave sibling tables alike, until the TTL expires.
            ann_config = get_provider().get("annotations") or {}
            if isinstance(ann_config, dict) and not allow_legacy:
                for key, column in (("file_only", "df_file_only"), ("layout_column", "df_layout")):
                    if key in ann_config and column not in df.columns:
                        return None
            return _ensure_catalog_columns(df)
    return None


def _match_catalog_id(long_id: str, catalog_ids: set[str]) -> str | None:
    """Map a bulk-CC long df_id to its catalog key.

    ISTAT's CC XML uses the full form (e.g. '41_269_DF_DCIS_INCIDENTISTR1_1')
    but most catalog entries use a short prefix (e.g. '22_289').
    Try direct match first, then fall back to the prefix before '_DF_'.
    """
    if long_id in catalog_ids:
        return long_id
    parts = long_id.split("_DF_")
    if len(parts) > 1 and parts[0] in catalog_ids:
        return parts[0]
    return None


def _filter_invalid(df: pl.DataFrame) -> pl.DataFrame:
    """Remove datasets marked as invalid from the given DataFrame."""
    from .db_cache import get_invalid_dataset_ids
    invalid = get_invalid_dataset_ids()
    if invalid:
        df = df.filter(~pl.col("df_id").is_in(list(invalid)))
    return df


def _filter_hidden(df: pl.DataFrame) -> pl.DataFrame:
    """Drop catalog entries the provider declares as not being datasets.

    Eurostat publishes saved Data Browser views alongside real datasets: 548 of
    8,152 entries carry a ``$DV_`` suffix, are annotated
    ``DISSEMINATION_OBJECT_TYPE=EXTRACTION``, point at their parent's DSD and
    repeat its title verbatim (547 of 548). They are noise in search and in the
    tree, where they bury the dataset they were extracted from.

    Filtering happens **on read, never before writing the Parquet**: the ids
    still resolve on the data endpoint, so dropping them at build time would
    make them permanently unreachable. See ``resolve_dataflow``, which searches
    the unfiltered catalog when nothing else matches.

    Providers that declare no ``catalog_hidden_id_pattern`` are untouched.
    """
    pattern = get_provider().get("catalog_hidden_id_pattern")
    if not pattern:
        return df
    return df.filter(~pl.col("df_id").str.contains(pattern))


def _catalog_view(df: pl.DataFrame, include_hidden: bool) -> pl.DataFrame:
    """The catalog as callers see it: never the invalid ones, hidden ones on request."""
    df = _filter_invalid(df)
    return df if include_hidden else _filter_hidden(df)


def _explain_cached_catalog() -> None:
    """Report the dataflow request the cached catalog replaced.

    SDMX-REST providers only: hub-only providers (INPS) read the same Parquet
    file, but wrote it from their middleware endpoints, whose URLs this cannot
    name — the plan then starts at the first request really made.
    """
    provider = get_provider()
    if provider.get("hub_only"):
        return
    catalog_agency = provider.get("catalog_agency", get_agency_id())
    explain_cached(
        "GET", _struct_path(f"dataflow/{catalog_agency}"), **provider.get("dataflow_params", {})
    )


def all_available(*, _include_hidden: bool = False) -> pl.DataFrame:
    """List all available datasets for the active provider.

    Returns a Polars DataFrame with columns:
        df_id, version, df_description, df_structure_id, has_constraint,
        and the optional dataflow-annotation columns df_keywords,
        df_last_update, df_notes, df_bulk_files, df_geo_dim, df_file_only, df_layout, plus
        df_sdmx_description (the dataflow's own ``<common:Description>``).

    The annotation columns are populated only for providers that declare the
    corresponding entries in their ``annotations`` block (currently ISTAT) and
    are null everywhere else; ``df_sdmx_description`` is standard SDMX 2.1 and
    read for every provider, null where the element is absent. All columns
    always exist so the schema is stable across providers and cache versions
    (see ``_ensure_catalog_columns``).

    Results are cached per provider for the configured dataflow cache TTL.
    Invalid datasets (marked via guide) are excluded, and so are the entries a
    provider declares as not being datasets (see :func:`_filter_hidden`);
    ``_include_hidden`` keeps the latter, for callers resolving an explicit id.
    """
    cached = _load_cached_dataflows()
    if cached is not None:
        _explain_cached_catalog()
        return _catalog_view(cached, _include_hidden)
    try:
        return _fetch_catalog(_include_hidden)
    except _CATALOG_REFRESH_ERRORS as e:
        # A catalog cached before df_structure_agency existed is still better
        # than nothing when the rebuild fails (offline, IP blocked, token
        # endpoint down).
        legacy = _load_cached_dataflows(allow_legacy=True)
        if legacy is None:
            raise
        logger.warning("Could not refresh the dataflow catalog (%s); using the cached one", e)
        return _catalog_view(legacy, _include_hidden)


# Failures of a catalog rebuild that may fall back to a legacy cached catalog.
_CATALOG_REFRESH_ERRORS: tuple[type[Exception], ...] = (*RECOVERABLE_ERRORS, AuthError)


def _fetch_catalog(_include_hidden: bool) -> pl.DataFrame:
    """Download, parse and cache the dataflow catalog (body of `all_available`)."""
    provider = get_provider()

    # Hub-only providers (INPS) serve the catalog over the StatKit Data Browser
    # middleware, not SDMX-REST. Delegate to the dedicated adapter, cache the
    # result as Parquet (same as the REST branch) and return.
    if provider.get("hub_only"):
        from . import inps
        # Keep the catalog schema stable: hub-only frames carry no annotation
        # columns, but they must exist so callers never special-case their absence.
        df = _ensure_catalog_columns(inps.all_available())
        try:
            df.write_parquet(_dataflow_cache_path())
        except OSError:
            pass
        return _catalog_view(df, _include_hidden)

    agency_id = get_agency_id()
    language = provider["language"]
    ann_config = provider.get("annotations", {})

    catalog_agency = provider.get("catalog_agency", agency_id)
    path = _struct_path(f"dataflow/{catalog_agency}")
    dataflow_params = provider.get("dataflow_params", {})
    content = sdmx_request_xml(path, **dataflow_params)
    root, ns = xml_parse(content)

    records: list[_DataflowRecord] = []
    for df in root.iter("{" + ns.get("structure", "") + "}Dataflow") if "structure" in ns else []:
        df_id_raw = xml_attr_safe(df, "id")
        df_agency = xml_attr_safe(df, "agencyID")
        # For providers with catalog_agency, store full "{agencyID},{df_id}" as df_id
        # so the data URL (data/{df_id}) resolves correctly
        if catalog_agency != agency_id and df_agency:
            df_id = f"{df_agency},{df_id_raw}"
        else:
            df_id = df_id_raw or ""
        version = xml_attr_safe(df, "version")
        df_description = get_name_by_lang(df, language, ns)
        # The optional <common:Description>: standard SDMX 2.1, no extra call.
        # Where filled (ISTAT: 28 dataflows) it is a release or discontinuity
        # notice rather than a summary of the content.
        df_sdmx_description = get_description_by_lang(df, language, ns)

        # Structure reference
        struct_ns = ns.get("structure", "")
        struct_ref = df.find(f".//{{{struct_ns}}}Structure/Ref") if struct_ns else None
        df_structure_id = struct_ref.get("id") if struct_ref is not None else None
        df_structure_agency = struct_ref.get("agencyID") if struct_ref is not None else None

        # Optional dataflow annotations, resolved by the provider's config, at
        # zero network cost. One annotation pass per dataflow, reused for all keys.
        anns = _annotations(df, language) if ann_config else {}

        records.append({
            "df_id": df_id,
            "version": version,
            "df_description": df_description,
            "df_structure_id": df_structure_id,
            "df_structure_agency": df_structure_agency,
            "df_keywords": _annotation_value(anns, ann_config, "keywords"),
            "df_last_update": _annotation_value(anns, ann_config, "last_update"),
            "df_notes": _annotation_value(anns, ann_config, "notes"),
            "df_bulk_files": _annotation_value(anns, ann_config, "bulk_files"),
            "df_geo_dim": _annotation_value(anns, ann_config, "geo_dim"),
            "df_file_only": _annotation_flag(anns, ann_config, "file_only"),
            "df_layout": _layout_dims(anns, ann_config),
            "df_sdmx_description": df_sdmx_description,
        })

    # Bulk contentconstraint probe: populate has_constraint for providers that support it.
    # One HTTP call at catalog-build time; result is embedded in the cached Parquet.
    has_constraint_map: dict[str, bool] = {}
    bulk_succeeded = False
    if provider.get("constraint_bulk_supported"):
        catalog_ids = {r["df_id"] for r in records}
        try:
            cc_path = _struct_path(f"contentconstraint/{agency_id}")
            cc_content = sdmx_request_xml(cc_path, _timeout=30, _max_retries=1)
            bulk_succeeded = True
            # Use raw long_ids for catalog matching (avoids _DF_ truncation mismatch)
            long_ids, parsed = parse_bulk_constraints(cc_content)
            for long_id in long_ids:
                catalog_id = _match_catalog_id(long_id, catalog_ids)
                if catalog_id:
                    has_constraint_map[catalog_id] = True
                    # Cache constraint values under the correct catalog key.
                    # _parse_bulk_constraint_xml uses the short_id (prefix before _DF_)
                    # as the key, so derive it from the long_id for the lookup.
                    short_id = long_id.split("_DF_")[0] if "_DF_" in long_id else long_id
                    dims = parsed.get(short_id, {})
                    if dims:
                        try:
                            from .db_cache import save_available_constraints
                            save_available_constraints(catalog_id, dims)
                        except Exception as e:
                            logger.warning("Could not cache constraints for %s: %s", catalog_id, e)
        except Exception as e:
            logger.warning("Could not fetch bulk constraints at catalog time: %s", e)

    has_constraint_col = [
        has_constraint_map.get(r["df_id"], False if bulk_succeeded else None)
        for r in records
    ]

    df = pl.DataFrame(records, schema={
        "df_id": pl.Utf8,
        "version": pl.Utf8,
        "df_description": pl.Utf8,
        "df_structure_id": pl.Utf8,
        "df_structure_agency": pl.Utf8,
        "df_keywords": pl.Utf8,
        "df_last_update": pl.Utf8,
        "df_notes": pl.Utf8,
        "df_bulk_files": pl.Utf8,
        "df_geo_dim": pl.Utf8,
        "df_file_only": pl.Boolean,
        "df_layout": pl.Utf8,
        "df_sdmx_description": pl.Utf8,
    }).with_columns(pl.Series("has_constraint", has_constraint_col, dtype=pl.Boolean))
    try:
        df.write_parquet(_dataflow_cache_path())
    except OSError:
        pass
    return _catalog_view(df, _include_hidden)


def _score_results(
    df: pl.DataFrame, tokens: list[str], *, prioritize_coverage: bool = False
) -> pl.DataFrame:
    """Add a synthetic relevance score and sort descending.

    Superseded by BM25 (:mod:`opensdmx.ranking`) and no longer on the search path.
    Kept because `eval/retrieval.py` uses it as the baseline arm: deleting it would
    make the measurement that justified replacing it unreproducible.

    Scoring per token (case-insensitive):
      +3  token found in df_id
      +2  token found in first 60 chars of df_description (topic tends to be upfront)
      +1  each occurrence of token in df_description

    Its two defects, both measured: every token weighs the same regardless of how
    common it is, and occurrences are summed with no length denominator, so the
    score grows with document length rather than with relevance.
    """
    has_context = "cat_context" in df.columns
    columns = [*_SEARCH_COLUMNS, "cat_context"] if has_context else None

    score_expr = pl.lit(0)
    coverage_expr = pl.lit(0) if prioritize_coverage else None
    for token in tokens:
        t = token.lower()
        if coverage_expr is not None:
            coverage_expr = coverage_expr + _token_match_expr(t, columns).cast(pl.Int32)
        score_expr = score_expr + (
            pl.col("df_id").str.to_lowercase().str.contains(t).cast(pl.Int32) * 3
        )
        score_expr = score_expr + (
            pl.col("df_description").str.to_lowercase().str.slice(0, 60).str.contains(t).cast(pl.Int32) * 2
        )
        score_expr = score_expr + (
            pl.col("df_description").str.to_lowercase().str.count_matches(t)
        )
        if has_context:
            # Below every own-title signal: the category says what the dataset is
            # about, not what this particular cut contains.
            score_expr = score_expr + (
                pl.col("cat_context").str.to_lowercase().str.contains(t)
                .fill_null(False).cast(pl.Int32)
            )
    scored = df.with_columns(score_expr.alias("score"))
    if coverage_expr is not None:
        return (
            scored.with_columns(coverage_expr.alias("_token_coverage"))
            .sort(["_token_coverage", "score"], descending=True)
            .drop("_token_coverage")
        )
    return scored.sort("score", descending=True)


_SEARCH_COLUMNS = ["df_description", "df_id"]


def _with_category_context(datasets: pl.DataFrame) -> pl.DataFrame:
    """Attach the cached category names as a searchable column.

    Returns the frame untouched when no category cache exists, so providers
    without categories — and users who never ran `opensdmx tree` — keep the
    previous behaviour rather than hitting the network or an error.
    """
    try:
        from .categories import category_context

        context = category_context(include_scheme=False)
    except RECOVERABLE_ERRORS as e:
        logger.debug(f"Category context unavailable, searching titles only: {e}")
        return datasets
    if context.is_empty():
        return datasets
    return datasets.join(context, on="df_id", how="left").with_columns(
        pl.col("cat_context").fill_null("")
    )


def _with_parent_title(datasets: pl.DataFrame) -> pl.DataFrame:
    """Attach `parent_title`: the title of the dataflow each one derives from.

    ISTAT ids read `{parent}_DF_{dsd}_{n}`, and the parent title often carries
    what neither the title nor the category says, such as the years covered.
    Keyword search reads it too, so "matrimoni veneto" reaches a dataflow titled
    just "Veneto".

    Runs only for providers declaring ``parent_id_separator``; the id shape alone
    proves nothing (UNICEF has `CME_DF_2021_WQ` and no `CME`). Null when the
    parent is not in the catalogue, or when the title or the primary category
    already contains its title, ignoring case, punctuation and spacing.
    """
    separator = get_provider().get("parent_id_separator")
    if not separator:
        return datasets

    def words(column: str) -> pl.Expr:
        # Padded, so that containment only matches whole words.
        text = pl.col(column).fill_null("").str.to_lowercase()
        return pl.lit(" ") + text.str.replace_all(r"[\W_]+", " ").str.strip_chars() + pl.lit(" ")

    parents = datasets.select(
        pl.col("df_id").alias("_parent_id"),
        pl.col("df_description").str.strip_chars().alias("parent_title"),
    )
    joined = datasets.with_columns(
        pl.when(pl.col("df_id").str.contains(separator, literal=True))
        .then(pl.col("df_id").str.split(separator).list.first())
        .alias("_parent_id")
    ).join(parents, on="_parent_id", how="left", maintain_order="left")
    redundant = pl.lit(False)
    for column in ("df_description", "cat_primary"):
        if column in joined.columns:
            redundant = redundant | words(column).str.contains(words("parent_title"), literal=True)
    return joined.with_columns(
        pl.when(~redundant).then(pl.col("parent_title")).alias("parent_title")
    ).drop("_parent_id")


def cached_parent_title(df_id: str) -> str:
    """The `parent_title` of one dataflow, or '' when there is none.

    Reads the local cache only, like the category shown next to it.
    """
    if not get_provider().get("parent_id_separator"):
        return ""
    cached = _load_cached_dataflows()
    if cached is None:
        return ""
    row = _with_parent_title(_with_category_context(cached)).filter(pl.col("df_id") == df_id)
    return "" if row.is_empty() else (row["parent_title"][0] or "")


def _token_match_expr(token: str, columns: list[str] | None = None) -> pl.Expr:
    """True where a token appears in any of the given columns (case-insensitive).

    Defaults to df_description and df_id. Callers that joined extra searchable
    text — currently the category context — pass the wider list.
    """
    token = token.lower()
    expr = pl.lit(False)
    for column in columns or _SEARCH_COLUMNS:
        expr = expr | pl.col(column).str.to_lowercase().str.contains(token).fill_null(False)
    return expr


def search_dataset(keyword: str) -> pl.DataFrame:
    """Search datasets by keyword (case-insensitive) in description, ID and category.

    Ranked with BM25 (see :mod:`opensdmx.ranking`): rare words weigh more than
    common ones, and the score is normalised for document length, so a long title
    no longer outranks a relevant one just by being long. A token with no exact
    match expands to the terms it prefixes, at half weight, so prefix search keeps
    working — `search comun` still reaches "comuni" and "comunali".

    Tokens also match the name of the categories a dataflow belongs to, so a
    leaf title such as "Sesso, età" is reachable through its topic. That context
    comes from the local category cache, populated by `opensdmx tree`; without
    it only the title and the id are searched. For providers that declare
    ``parent_id_separator`` (ISTAT), tokens match the parent dataflow's title too.

    A keyword with no word characters (`search "["`) cannot be tokenised, so it
    falls back to literal substring matching over the same columns.

    Returns columns: df_id, version, df_description, df_structure_id, score —
    plus cat_context and cat_primary when the category cache exists. Those two
    are conditional: callers must use `.get()` or check `df.columns` rather than
    assume them. The same goes for parent_title (see :func:`_with_parent_title`),
    present for providers that declare ``parent_id_separator``. `score` is a float on the BM25 scale, not comparable across
    queries.
    """
    from . import ranking

    datasets = _with_parent_title(_with_category_context(all_available()))
    columns = _SEARCH_COLUMNS + [
        c for c in ("cat_context", "parent_title") if c in datasets.columns
    ]

    if not ranking.tokenize(keyword):
        return _literal_substring_search(datasets, keyword, columns)

    # The candidate set is chosen exactly as before — AND over every token, OR only
    # when that is empty. BM25 alone would score any document sharing one token, so
    # "tasso di disoccupazione" would report 2405 matches on ISTAT instead of a few
    # hundred: correct at the top, useless as a total. Only the ordering changes here.
    #
    # A full match that needs the parent title does not switch the fallback off: the
    # parent may hold the words by chance, and hide the dataflow that is about them.
    tokens = [re.escape(token) for token in keyword.lower().split()]

    def matching_all(searched: list[str]) -> pl.DataFrame:
        return datasets.filter(
            pl.all_horizontal([_token_match_expr(token, searched) for token in tokens])
        )

    own_columns = [c for c in columns if c != "parent_title"]
    if len(tokens) > 1 and matching_all(own_columns).is_empty():
        results = datasets.filter(
            pl.any_horizontal([_token_match_expr(token, columns) for token in tokens])
        )
    else:
        results = matching_all(columns)

    return ranking.rank(datasets, results, keyword, text_columns=columns)


def _literal_substring_search(
    datasets: pl.DataFrame, keyword: str, columns: list[str] | None
) -> pl.DataFrame:
    """Fallback for keywords BM25 cannot tokenise, e.g. punctuation only.

    Keeps `search "["` working: the token is regex-escaped and matched literally,
    and every match scores 1.0 since there is nothing to rank on.
    """
    tokens = [re.escape(token) for token in keyword.lower().split()]
    expr = pl.lit(True)
    for token in tokens:
        expr = expr & _token_match_expr(token, columns)
    results = datasets.filter(expr)
    if results.is_empty():
        return results.with_columns(pl.lit(1.0, dtype=pl.Float32).alias("score"))
    return results.with_columns(pl.lit(1.0, dtype=pl.Float32).alias("score"))


def _resolve_codelist_from_concept(scheme_id: str, scheme_agency: str, concept_id: str) -> str | None:
    """Fetch a concept scheme and return the codelist ID from CoreRepresentation/Enumeration.

    Used as fallback when a DSD dimension lacks LocalRepresentation (e.g. IMF).
    Per SDMX 2.1 spec, the codelist may be attached to the concept rather than
    repeated in each DSD's LocalRepresentation.
    """
    try:
        path = _struct_path(f"conceptscheme/{scheme_agency}/{scheme_id}/latest")
        content = sdmx_request_xml(path)
        root, ns = xml_parse(content)
        struct_ns = ns.get("structure", "")
        tag = f"{{{struct_ns}}}Concept" if struct_ns else "Concept"
        for concept_node in root.iter(tag):
            if xml_attr_safe(concept_node, "id") == concept_id:
                enum_ref = concept_node.find(
                    f".//{{{struct_ns}}}CoreRepresentation//{{{struct_ns}}}Enumeration//Ref"
                ) if struct_ns else None
                if enum_ref is not None:
                    enum_id = enum_ref.get("id")
                    return str(enum_id) if enum_id is not None else None
    except RECOVERABLE_ERRORS as e:
        logger.warning(
            "Could not read concept scheme %s/%s for the codelist of %s: %s",
            scheme_agency, scheme_id, concept_id, e,
        )
    return None


def _explain_cached_structure(structure_id: str) -> None:
    """Report the datastructure request the cached dimensions replaced.

    SDMX-REST providers only: a hub-only provider serves the same shapes from
    its middleware, whose URLs are not the SDMX-REST ones built here.
    """
    provider = get_provider()
    if provider.get("hub_only"):
        return
    agency = provider.get("datastructure_agency", "ALL")
    explain_cached("GET", _struct_path(f"datastructure/{agency}/{structure_id}"))


def _get_dimensions(structure_id: str, agency: str | None = None) -> dict[str, Any]:
    """Fetch dimension metadata for a data structure definition.

    `agency` is the DSD's maintainer as the dataflow references it.
    `datastructure/ALL/<id>` can return same-named DSDs of several agencies
    (OECD `DSD_LFS`: OECD.ELS.SAE and OECD.SDD.TPS); merging their dimensions
    builds a data key of the wrong length. Only the referenced one is read.
    """
    from .db_cache import get_cached_dims, save_dims
    cache_key = f"{agency}/{structure_id}" if agency else structure_id
    cached = get_cached_dims(cache_key)
    if cached is not None:
        _explain_cached_structure(structure_id)
        return cached

    if get_provider().get("hub_only"):
        from . import inps
        result = inps.get_dimensions(structure_id)
        try:
            save_dims(cache_key, result)
        except Exception as e:
            logger.warning("Could not cache dimension metadata: %s", e)
        return result

    ds_agency = get_provider().get("datastructure_agency", "ALL")
    path = _struct_path(f"datastructure/{ds_agency}/{structure_id}")
    content = sdmx_request_xml(path)
    root, ns = xml_parse(content)

    struct_ns = ns.get("structure", "")
    tag = f"{{{struct_ns}}}Dimension" if struct_ns else "Dimension"
    dsd_tag = f"{{{struct_ns}}}DataStructure" if struct_ns else "DataStructure"
    dsd_nodes = list(root.iter(dsd_tag))
    if agency:
        matching = [n for n in dsd_nodes if n.get("agencyID") == agency]
        dsd_nodes = matching or dsd_nodes
    scopes = dsd_nodes or [root]

    dims = {}
    for dim_node in (d for scope in scopes for d in scope.iter(tag)):
        dim_id = xml_attr_safe(dim_node, "id")
        position = xml_attr_safe(dim_node, "position")

        if not dim_id:
            continue

        # Codelist reference — first try LocalRepresentation (standard path),
        # then fall back to ConceptIdentity → ConceptScheme (used by IMF SDMX 2.1).
        local_rep = dim_node.find(f".//{{{struct_ns}}}LocalRepresentation//Ref") if struct_ns else None
        codelist_id = local_rep.get("id") if local_rep is not None else None
        codelist_agency = local_rep.get("agencyID") if local_rep is not None else None

        if codelist_id is None and struct_ns:
            concept_ref = dim_node.find(f".//{{{struct_ns}}}ConceptIdentity//Ref")
            if concept_ref is not None:
                cs_id = concept_ref.get("maintainableParentID")
                cs_agency = concept_ref.get("agencyID")
                concept_ref_id = concept_ref.get("id")
                if cs_id and cs_agency and concept_ref_id:
                    codelist_id = _resolve_codelist_from_concept(cs_id, cs_agency, concept_ref_id)

        dims[dim_id] = {
            "id": dim_id,
            "position": int(position) if position else None,
            "codelist_id": codelist_id,
            # Agency of the codelist the DSD references; not the provider's
            # `codelist_agency` setting, which only changes the request path.
            "codelist_agency": codelist_agency,
        }

    # Sort by position
    result = dict(sorted(
        ((k, v) for k, v in dims.items() if v["position"] is not None),
        key=lambda item: cast(int, item[1]["position"])
    ))
    try:
        save_dims(cache_key, result)
    except Exception as e:
        logger.warning("Could not cache dimension metadata: %s", e)
    return result


def codelist_info_key(codelist_id: str, agency: str | None) -> str:
    """Cache key of a codelist's description; see `codelist_cache_key`."""
    return f"{agency}/{codelist_id}" if agency else codelist_id


def _get_dimension_description(codelist_id: str | None, agency: str | None = None) -> str | None:
    """Fetch the description of a codelist, of `agency` when given."""
    if not codelist_id:
        return None
    # Hub-only providers (INPS) have no SDMX-REST codelist endpoint (WAF-blocked);
    # hitting it would stall `info` with retries+rate-limit per dimension. The
    # per-dimension label is not available cheaply, so return None here.
    if get_provider().get("hub_only"):
        return None
    from .db_cache import get_cached_codelist_info, is_codelist_info_cached, save_codelist_info
    info_key = codelist_info_key(codelist_id, agency)
    if is_codelist_info_cached(info_key):
        explain_cached("GET", _codelist_path(codelist_id))
        return get_cached_codelist_info(info_key)
    try:
        path = _codelist_path(codelist_id)
        content = sdmx_request_xml(path)
        root, ns = xml_parse(content)
        struct_ns = ns.get("structure", "")
        tag = f"{{{struct_ns}}}Codelist" if struct_ns else "Codelist"
        nodes = [n for n in _codelist_nodes(root, ns, agency) if n.tag == tag]
        codelist_node = nodes[0] if nodes else None
        description = get_name_by_lang(codelist_node, "en", ns) if codelist_node is not None else None
    except (httpx.HTTPError, OSError):
        description = None
    try:
        save_codelist_info(info_key, description)
    except Exception as e:
        logger.warning("Could not cache codelist info: %s", e)
    return description


def resolve_dataflow(
    dataflow_identifier: str,
    *,
    _dataflows: pl.DataFrame | None = None,
) -> dict[str, Any]:
    """Return the catalog row matching a dataflow ID, structure ID, or description.

    `_dataflows` lets a caller that already loaded the catalog reuse it, so a
    plan does not name the same request twice; `None` reads it here.

    Matching is case-insensitive on the two IDs and exact on the description.
    Reads the dataflow catalog only — it never fetches the datastructure, so
    callers that need just the canonical ``df_id`` (``siblings``) stay
    independent of the DSD endpoint and of the dimensions cache.
    :func:`load_dataset` builds on this when the dimensions are needed too.

    Raises:
        ValueError: if no dataflow matches the identifier.
    """
    all_ds = _dataflows if _dataflows is not None else all_available()

    match_row = None
    identifier_upper = dataflow_identifier.upper()

    # Try df_id exact match (case-insensitive)
    rows = all_ds.filter(pl.col("df_id").str.to_uppercase() == identifier_upper)
    if not rows.is_empty():
        match_row = rows.row(0, named=True)

    # Try structure_id match (case-insensitive)
    if match_row is None:
        rows = all_ds.filter(pl.col("df_structure_id").str.to_uppercase() == identifier_upper)
        if not rows.is_empty():
            match_row = rows.row(0, named=True)

    # Try description match (case-sensitive, human-readable text)
    if match_row is None:
        rows = all_ds.filter(pl.col("df_description") == dataflow_identifier)
        if not rows.is_empty():
            match_row = rows.row(0, named=True)

    # Last resort: the entries hidden from the catalog. Eurostat's `$DV_` ids are
    # not listed anywhere in the tool, but they are handed out by the Data Browser
    # and they do serve data, so an id typed verbatim must still resolve.
    if match_row is None:
        rows = all_available(_include_hidden=True).filter(
            pl.col("df_id").str.to_uppercase() == identifier_upper
        )
        if not rows.is_empty():
            match_row = rows.row(0, named=True)

    if match_row is None:
        provider_name = provider_label(get_provider())
        raise ValueError(
            f"Could not find dataset '{dataflow_identifier}' in provider '{provider_name}'.\n"
            f"Use --provider to specify a different provider (e.g. --provider istat, --provider ecb, --provider oecd)."
        )

    return match_row


def load_dataset(dataflow_identifier: str) -> dict[str, Any]:
    """Create a dataset object for a given dataflow ID, structure ID, or description.

    Returns a dict with keys:
        df_id, version, df_description, df_structure_id, dimensions, filters,
        has_constraint, notes (provider notices: DATAFLOW_NOTES annotation and
        the SDMX Description, in that order, only those present), provider (the
        provider value it was loaded from: functions that take the dataset send
        their requests there, whatever provider is active later).
    """
    match_row = resolve_dataflow(dataflow_identifier)

    structure_id = match_row["df_structure_id"] or match_row["df_id"]
    file_only = match_row.get("df_file_only")
    # A file-only dataflow points at a placeholder DSD (ISTAT: VIRTUALDSD with a
    # single DimId): fetching it is a wasted request on a rate-limited provider.
    dimensions = (
        {} if file_only else _get_dimensions(structure_id, match_row.get("df_structure_agency"))
    )
    filters = {dim_id: "." for dim_id in dimensions}

    return {
        "df_id": match_row["df_id"],
        "version": match_row["version"],
        "df_description": match_row["df_description"],
        "df_structure_id": structure_id,
        "dimensions": dimensions,
        "filters": filters,
        "has_constraint": match_row.get("has_constraint"),
        "notes": [
            n for n in (match_row.get("df_notes"), match_row.get("df_sdmx_description")) if n
        ],
        "file_only": file_only,
        "attached_files": parse_attached_files(match_row.get("df_bulk_files")),
        "provider": copy.deepcopy(_current_provider_value()),
    }


class FileOnlyDataflowError(ValueError):
    """A data request on a file-only dataflow: it has no SDMX data, only attached files."""

    def __init__(self, dataset: dict[str, Any]) -> None:
        lines = [f"{dataset['df_id']} is a file-only dataflow: no SDMX data."]
        files = dataset.get("attached_files") or []
        if files:
            lines.append("Attached files:")
            lines += [f"  {format_attached_file(f)}" for f in files]
        else:
            lines.append("The provider publishes no attached file for it.")
        super().__init__("\n".join(lines))
        self.dataset = dataset


# A compression suffix keeps the format before it: `x.csv.zip` is `csv.zip`.
_COMPRESSION_SUFFIXES = {"zip", "gz"}


def _attached_file_format(url: str) -> str | None:
    """File format from the URL path's extension, lower case; None for a page."""
    from urllib.parse import unquote, urlparse

    name = unquote(urlparse(url).path).rsplit("/", 1)[-1]
    parts = name.lower().split(".")
    if len(parts) < 2 or not parts[-1]:
        return None
    if parts[-1] in _COMPRESSION_SUFFIXES and len(parts) > 2 and parts[-2] and len(parts[-2]) <= 5 and " " not in parts[-2]:
        return f"{parts[-2]}.{parts[-1]}"
    return parts[-1]


def parse_attached_files(raw: str | None) -> list[dict[str, str | None]]:
    """Attached files of a dataflow from the catalogue's ``URL|LABEL`` value.

    Returns a list of ``{url, label, format}``: the URL percent-encoded (ISTAT
    file names carry spaces), the provider's raw label, and the format from the
    URL extension (``zip``, ``csv.zip``, ``xlsx``, …), None for a page.
    """
    from urllib.parse import quote

    if not raw:
        return []
    url, _, label = raw.strip().rpartition("|")
    if not url:  # no label separator: the whole value is the URL
        url, label = label, ""
    url = quote(url.strip(), safe=":/?#[]@!$&'()*+,;=%~")
    return [{"url": url, "label": label.strip() or None, "format": _attached_file_format(url)}]


def format_attached_file(f: dict[str, Any]) -> str:
    """One attached file as a line: the URL, then its format in brackets."""
    return f"{f['url']} ({f['format']})" if f.get("format") else str(f["url"])


def file_only_lookup() -> dict[str, bool | None]:
    """``df_id`` → ``df_file_only`` from the cached catalogue file, without any request.

    Used to mark semantic search results, which come from the embeddings index
    and carry no catalogue columns. The file is read whatever its age: a stale
    flag is still right far more often than no flag, and the semantic path
    talks to Ollama, not the provider. Empty when no catalogue file exists.
    """
    path = _dataflow_cache_path()
    try:
        df = pl.read_parquet(path) if path.exists() else None
    except (OSError, pl.exceptions.PolarsError):
        df = None
    if df is None or "df_file_only" not in df.columns:
        return {}
    return dict(zip(df["df_id"].to_list(), df["df_file_only"].to_list(), strict=True))


def dataflow_metadata_url(dataflow_identifier: str) -> str | None:
    """Return the explanatory-metadata page a single dataflow publishes.

    Eurostat publishes the ESMS report as an ``ESMS_HTML`` annotation, but only
    at ``detail=full``: the catalogue is fetched at ``detail=allstubs``
    (``portals.json``), which strips annotations. So a provider that wants this
    line declares the annotation type in ``dataflow_metadata_annotation`` and
    pays one targeted dataflow request here. A provider that declares nothing
    is not touched, and keeps whatever its catalogue already resolves.

    Failures are deliberately swallowed: ``info`` still has to print the rest of
    the record when the endpoint is slow or the provider stops publishing the
    annotation. ``ExplainStop`` is a ``BaseException`` and still propagates, so
    ``--explain`` prints the plan and stops.
    """
    annotation_type = get_provider().get("dataflow_metadata_annotation")
    if not isinstance(annotation_type, str) or not dataflow_identifier:
        return None

    try:
        content = sdmx_request_xml(
            _struct_path(f"dataflow/{get_agency_id()}/{dataflow_identifier}"),
            _timeout=30,
            _max_retries=1,
            detail="full",
            references="none",
        )
        root, _ns = xml_parse(content)
    except (httpx.HTTPError, OSError, etree.XMLSyntaxError, portalocker.exceptions.LockException) as exc:
        logger.debug(
            "Could not fetch metadata annotations for %s: %s", dataflow_identifier, exc
        )
        return None

    language = get_provider().get("language", "en")
    for node in root.iter():
        if _local_tag(node) == "Dataflow":
            annotation = _annotations(node, language).get(annotation_type)
            return annotation.url if annotation else None
    return None


def print_dataset(dataset: dict[str, Any]) -> None:
    """Print a human-readable summary of a dataset object."""
    print("Dataset")
    print("-------")
    print(f"ID:          {dataset['df_id']}")
    print(f"Version:     {dataset['version']}")
    print(f"Description: {dataset['df_description']}")
    print(f"Structure:   {dataset['df_structure_id']}")
    print(f"\nDimensions ({len(dataset['dimensions'])}):")
    for dim_id, info in dataset["dimensions"].items():
        val = dataset["filters"].get(dim_id, ".")
        if val == ".":
            fstr = "(all)"
        elif isinstance(val, list):
            fstr = "[" + ", ".join(val) + "]"
        else:
            fstr = str(val)
        print(f"  - {dim_id}: {fstr}")


@_bound_to_dataset
def dimensions_info(dataset: dict[str, Any], include_descriptions: bool = True) -> pl.DataFrame:
    """Return a DataFrame with dimension metadata."""
    records = [
        {
            "dimension_id": dim["id"],
            "position": dim["position"],
            "codelist_id": dim["codelist_id"],
        }
        for dim in dataset["dimensions"].values()
    ]
    df = pl.DataFrame(records, schema={
        "dimension_id": pl.Utf8,
        "position": pl.Int64,
        "codelist_id": pl.Utf8,
    })

    if include_descriptions and not df.is_empty():
        # Prefer a description already carried on the dimension (e.g. the hub
        # supplies a human label per dimension); fall back to the codelist
        # description resolved over SDMX-REST for the other providers.
        descriptions = [
            dataset["dimensions"][row["dimension_id"]].get("description")
            or _get_dimension_description(
                row["codelist_id"],
                dataset["dimensions"][row["dimension_id"]].get("codelist_agency"),
            )
            for row in df.iter_rows(named=True)
        ]
        df = df.with_columns(pl.Series("description", descriptions, dtype=pl.Utf8))

    return df


def _local_tag(elem: Any) -> str:
    """Return an element's local tag name, stripping any namespace."""
    return str(elem.tag).rsplit("}", 1)[-1]


_XML_LANG = "{http://www.w3.org/XML/1998/namespace}lang"


class Annotation(NamedTuple):
    """One SDMX annotation. ``text`` is already language-resolved."""

    title: str | None
    text: str | None
    url: str | None


def _annotations(df_node: Any, language: str) -> dict[str, "Annotation"]:
    """Return every annotation on a node in one pass, keyed by AnnotationType.

    ISTAT drives per-dataflow behaviour from SDMX annotations, and the value can
    live in any field: ``AnnotationTitle`` (LAST_UPDATE, LAYOUT_*, GEO_ID, …),
    ``AnnotationText`` (LAYOUT_DATAFLOW_KEYWORDS, METADATA_URL), ``AnnotationURL``,
    or nowhere at all (READY_FOR_PRODUCTION — presence is the signal). A single
    reader exposes all of them so callers pick the field they need.

    - Namespace-agnostic via :func:`_local_tag`.
    - Keyed on the ``AnnotationType`` **child text**, matched literally (ISTAT
      publishes ``LINkEDDATAFLOWNODE`` with a lowercase k), not the ``id`` attribute.
    - ``text`` follows the language fallback: requested → English → first available.
    - Presence-only annotations map to an all-``None`` ``Annotation`` so a
      membership test still answers correctly.
    """
    result: dict[str, Annotation] = {}
    for child in df_node:
        if _local_tag(child) != "Annotations":
            continue
        for ann in child:
            if _local_tag(ann) != "Annotation":
                continue
            ann_type: str | None = None
            title: str | None = None
            url: str | None = None
            texts: dict[str, str] = {}
            for sub in ann:
                tag = _local_tag(sub)
                val = (sub.text or "").strip()
                if tag == "AnnotationType" and val:
                    ann_type = val
                elif tag == "AnnotationTitle" and val:
                    title = val
                elif tag == "AnnotationURL" and val:
                    url = val
                elif tag == "AnnotationText" and val:
                    texts[sub.get(_XML_LANG, "")] = val
            if ann_type is None:
                continue
            if ann_type in result:
                continue  # first-wins on duplicate types, matching the prior reader
            text = (
                texts.get(language)
                or texts.get("en")
                or (next(iter(texts.values())) if texts else None)
            )
            result[ann_type] = Annotation(title=title, text=text, url=url)
    return result


def _annotation_value(
    anns: dict[str, "Annotation"], ann_config: dict[str, Any], key: str
) -> str | None:
    """Resolve a provider's stable annotation key to its declared value, or None.

    ``ann_config`` is the provider's ``annotations`` block
    (``{stable_key: {type, value}}``); ``value`` is ``text``, ``title`` or
    ``presence``. Returns ``"true"`` for a present ``presence`` annotation.

    Defensive against a malformed/hand-edited config: a non-string ``type`` or an
    unknown ``value`` field yields ``None`` rather than raising or reading an
    arbitrary attribute off the ``Annotation`` tuple.
    """
    if not isinstance(spec := ann_config.get(key), dict):
        return None
    ann_type = spec.get("type")
    if not isinstance(ann_type, str) or (ann := anns.get(ann_type)) is None:
        return None
    field = spec.get("value", "text")
    if field == "presence":
        return "true"
    if field not in Annotation._fields:  # only title/text/url are readable
        return None
    value: str | None = getattr(ann, field)
    return value


def _layout_dims(anns: dict[str, "Annotation"], ann_config: dict[str, Any]) -> str | None:
    """Dimensions the provider lays out as rows and columns of the table, comma-separated.

    Time is left out: nearly every table has it. None when nothing is declared.
    """
    declared = [
        _annotation_value(anns, ann_config, key) or "" for key in ("layout_row", "layout_column")
    ]
    dims = [dim.strip() for value in declared for dim in value.split(",")]
    return ",".join(dim for dim in dims if dim and dim != "TIME_PERIOD") or None


def _annotation_flag(
    anns: dict[str, "Annotation"], ann_config: dict[str, Any], key: str
) -> bool | None:
    """Resolve a provider's declared boolean annotation: True, False, or None.

    The spec is a normal annotation spec plus ``equals``: the flag is True when
    the annotation's declared field equals it (ISTAT ``file_only``:
    ``DATAFLOW_CATALOG_TYPE`` title ``ONLY_FILE``). Absent annotation → False.
    A provider that does not declare ``key`` → None (unknown, not "no").
    """
    spec = ann_config.get(key)
    if not isinstance(spec, dict) or not isinstance(spec.get("equals"), str):
        return None
    return bool(_annotation_value(anns, ann_config, key) == spec["equals"])


def _keyword_annotation(df_node: Any, ann_type: str, language: str) -> str | None:
    """Thin wrapper: the ``AnnotationText`` of one annotation type, or None.

    Kept for callers/tests that ask for a single annotation's text; the walk now
    lives in :func:`_annotations`.
    """
    ann = _annotations(df_node, language).get(ann_type)
    return ann.text if ann else None


def _code_parent(code_node: Any) -> str | None:
    """Return the parent code id from a <Parent><Ref id=.../></Parent>, or None.

    Namespace-agnostic: matches local tag names so it works across providers
    regardless of prefix. Returns None when the code has no parent.
    """
    for child in code_node:
        if _local_tag(child) != "Parent":
            continue
        for ref in child:
            if _local_tag(ref) == "Ref":
                rid = ref.get("id")
                if rid:
                    return str(rid)
    return None


def _code_order(code_node: Any) -> int | None:
    """Return the integer ORDER annotation value, or None if absent/non-numeric.

    Looks for <Annotations><Annotation id="ORDER">...<AnnotationText>N</...>.
    Never raises on missing or non-numeric values.
    """
    for child in code_node:
        if _local_tag(child) != "Annotations":
            continue
        for ann in child:
            if _local_tag(ann) != "Annotation" or ann.get("id") != "ORDER":
                continue
            for sub in ann:
                if _local_tag(sub) == "AnnotationText" and sub.text:
                    try:
                        return int(sub.text.strip())
                    except (ValueError, TypeError):
                        return None
    return None


def _load_codelist_records(dataset: dict[str, Any], dimension_id: str) -> list[dict[str, Any]] | None:
    """Load a dimension's codelist as a list of dicts (id, name, parent, order).

    Resolves the dimension case-insensitively, serves from cache when fresh,
    otherwise fetches and parses the codelist and caches it. Returns None when
    the dimension has no codelist.
    """
    if dataset.get("file_only"):
        # No dimensions either: "not found" would list none as available.
        raise FileOnlyDataflowError(dataset)

    dim_upper = {k.upper(): k for k in dataset["dimensions"]}
    actual = dim_upper.get(dimension_id.upper())
    if actual is None:
        avail = ", ".join(dataset["dimensions"].keys())
        raise ValueError(
            f"Dimension '{dimension_id}' not found. Available: {avail}"
        )
    dimension_id = actual

    if get_provider().get("hub_only"):
        from . import inps
        return inps.get_codelist_records(dataset, dimension_id)

    codelist_id = dataset["dimensions"][dimension_id]["codelist_id"]
    if not codelist_id:
        logger.warning("No codelist found for dimension: %s", dimension_id)
        return None
    agency = dataset["dimensions"][dimension_id].get("codelist_agency")

    lang = get_provider()["language"]
    cache_key = codelist_cache_key(codelist_id, agency, lang)

    from .db_cache import get_cached_codelist_values, save_codelist_values
    cached = get_cached_codelist_values(cache_key)
    if cached is not None:
        explain_cached("GET", _codelist_path(codelist_id))
        return cached

    path = _codelist_path(codelist_id)
    content = sdmx_request_xml(path)
    root, ns = xml_parse(content)

    struct_ns = ns.get("structure", "")
    tag = f"{{{struct_ns}}}Code" if struct_ns else "Code"

    records = []
    seen: set[str | None] = set()
    for codelist_node in _codelist_nodes(root, ns, agency):
        for code_node in codelist_node.iter(tag):
            code_id = xml_attr_safe(code_node, "id")
            # Several codelists may remain (agency unknown or unmatched): the
            # first one wins, so every code appears once, as the cache stores it.
            if code_id in seen:
                continue
            seen.add(code_id)
            records.append({
                "id": code_id,
                "name": get_name_by_lang(code_node, lang, ns),
                "parent": _code_parent(code_node),
                "order": _code_order(code_node),
            })

    try:
        save_codelist_values(cache_key, records)
    except Exception as e:
        logger.warning("Could not cache codelist values: %s", e)
    return records


@_bound_to_dataset
def get_dimension_values(dataset: dict[str, Any], dimension_id: str) -> pl.DataFrame:
    """Return available values (id, name) for a specific dimension."""
    records = _load_codelist_records(dataset, dimension_id)
    if not records:
        return pl.DataFrame({"id": [], "name": []})
    # Project explicitly to (id, name) — _load_codelist_records also carries
    # parent/order, which must not leak into this function's contract.
    return pl.DataFrame(
        [{"id": r["id"], "name": r["name"]} for r in records],
        schema={"id": pl.Utf8, "name": pl.Utf8},
    )


@_bound_to_dataset
def get_codelist_hierarchy(dataset: dict[str, Any], dimension_id: str) -> pl.DataFrame:
    """Return a dimension's codelist with hierarchy: (id, name, parent, order).

    `parent` is the parent code id (null for roots), `order` is the integer
    ORDER annotation (null when absent). Providers whose codelists are flat or
    unordered simply yield null in those columns. Reuses the same cache as
    `get_dimension_values`, so no extra request when the codelist is cached.
    """
    records = _load_codelist_records(dataset, dimension_id)
    schema = {"id": pl.Utf8, "name": pl.Utf8, "parent": pl.Utf8, "order": pl.Int64}
    if not records:
        return pl.DataFrame({k: [] for k in schema}, schema=schema)
    return pl.DataFrame(records, schema=schema)


def _parse_constraint_xml(content: bytes) -> dict[str, list[str]]:
    """Parse KeyValue elements from a constraint XML response into a code dict."""
    root, ns = xml_parse(content)
    common_ns = ns.get("common", "")
    struct_ns = ns.get("structure", "")
    result: dict[str, Any] = {}
    kv_tags = []
    if struct_ns:
        kv_tags.append(f"{{{struct_ns}}}KeyValue")
    if common_ns:
        kv_tags.append(f"{{{common_ns}}}KeyValue")
    for kv_tag in kv_tags:
        for kv in root.iter(kv_tag):
            dim_id = kv.get("id")
            if not dim_id:
                continue
            values = [c.text.strip() for c in kv if c.text and c.text.strip()]
            if values:
                result[dim_id] = values
    return result


def _parse_serieskeys_xml(content: bytes) -> dict[str, list[str]]:
    """Parse a serieskeysonly GenericData XML into {dim_id: [unique sorted values]}."""
    root, ns = xml_parse(content)
    generic_ns = ns.get("generic", "")

    series_tag = f"{{{generic_ns}}}Series" if generic_ns else "Series"
    serieskey_tag = f"{{{generic_ns}}}SeriesKey" if generic_ns else "SeriesKey"
    val_tag = f"{{{generic_ns}}}Value" if generic_ns else "Value"

    result: dict[str, set[str]] = {}
    for series in root.iter(series_tag):
        sk = series.find(serieskey_tag)
        if sk is None:
            continue
        for v in sk.findall(val_tag):
            dim_id = v.get("id")
            value = v.get("value")
            if dim_id and value:
                result.setdefault(dim_id, set()).add(value)

    return {k: sorted(vs) for k, vs in result.items()}


def _fallback_serieskeysonly(dataset: dict[str, Any], provider: dict[str, Any]) -> dict[str, pl.DataFrame]:
    """Discover available codes via data?detail=serieskeysonly.

    Used when availableconstraint times out. Sends an all-wildcard data request
    with detail=serieskeysonly — the server returns series keys (no observations),
    which encode exactly which dimension value combinations exist.

    Fast on datasets with few dimensions (<6); may still time out on large
    territorial/census datasets (9+ dims).
    """
    from .base import sdmx_request
    from .db_cache import save_available_constraints

    df_id = dataset["df_id"]
    n_dims = len(dataset.get("dimensions", {}))
    from .utils import escape_key_for_provider

    key = escape_key_for_provider("." * (n_dims - 1) if n_dims > 1 else "", provider)
    path = f"data/{df_id}"
    if key:
        path = f"{path}/{key}"

    env_timeout = os.environ.get("OPENSDMX_AVAILCONSTRAINT_TIMEOUT")
    fallback_timeout = float(env_timeout) if env_timeout else float(
        provider.get("constraint_fallback_timeout", 30.0)
    )

    logger.info("constraints: trying serieskeysonly fallback for %s", df_id)
    try:
        resp = sdmx_request(
            path,
            accept="application/xml",
            _timeout=fallback_timeout,
            _max_retries=1,
            detail="serieskeysonly",
        )
    except httpx.TimeoutException as e:
        logger.warning(
            "serieskeysonly fallback timed out after %.1fs for %s",
            fallback_timeout, df_id,
        )
        raise ConstraintsTimeout(df_id, fallback_timeout) from e
    except Exception as e:
        logger.warning("serieskeysonly fallback failed for %s: %s", df_id, e)
        return {}

    result = _parse_serieskeys_xml(resp.content)
    if not result:
        return {}

    try:
        save_available_constraints(df_id, result)
    except Exception as ex:
        logger.warning("Could not cache serieskeysonly values: %s", ex)

    return {dim_id: pl.DataFrame({"id": codes}) for dim_id, codes in result.items()}


def _fallback_availableconstraint(dataset: dict[str, Any], provider: dict[str, Any]) -> dict[str, pl.DataFrame]:
    """Query availableconstraint when contentconstraint returned 404.

    Builds the all-wildcard key from the dataset's dimension count and version.
    Caches results on success; raises ConstraintsTimeout if the endpoint is slow.
    """
    from .db_cache import save_available_constraints

    df_id = dataset["df_id"]
    agency_id = provider.get("agency_id", "")
    version = dataset.get("version") or "1.0"
    n_dims = len(dataset.get("dimensions", {}))
    from .utils import escape_key_for_provider

    # SDMX key: N values separated by N-1 dots; all-wildcard = (N-1) dots
    key = escape_key_for_provider("." * (n_dims - 1) if n_dims > 1 else "", provider)
    path = f"availableconstraint/{agency_id},{df_id},{version}/{key}"

    # Shorter timeout to fail fast on unresponsive backends.
    # Precedence: env var > provider config > default 30s.
    env_timeout = os.environ.get("OPENSDMX_AVAILCONSTRAINT_TIMEOUT")
    fallback_timeout: float = float(env_timeout) if env_timeout else float(
        provider.get("constraint_fallback_timeout", 30.0)
    )

    try:
        content = sdmx_request_xml(
            path,
            _timeout=fallback_timeout,
            _max_retries=1,
            mode="Available",
            references="none",
        )
    except httpx.TimeoutException as e:
        logger.warning(
            "availableconstraint fallback timed out after %.1fs for %s",
            fallback_timeout, df_id,
        )
        raise ConstraintsTimeout(df_id, fallback_timeout) from e
    except Exception as e:
        logger.warning("availableconstraint fallback also failed for %s: %s", df_id, e)
        return {}

    result = _parse_constraint_xml(content)

    try:
        save_available_constraints(df_id, result)
    except Exception as ex:
        logger.warning("Could not cache constraint values: %s", ex)

    return {dim_id: pl.DataFrame({"id": codes}) for dim_id, codes in result.items()}


def _extract_bulk_long_ids(root: Any, ns: dict[str, str]) -> set[str]:
    """Extract raw df_ids from a parsed bulk contentconstraint tree, untruncated."""
    struct_ns = ns.get("structure", "")
    cc_tag = f"{{{struct_ns}}}ContentConstraint" if struct_ns else "ContentConstraint"
    result: set[str] = set()
    for cc in root.iter(cc_tag):
        df_ref_path = (
            f".//{{{struct_ns}}}ConstraintAttachment/{{{struct_ns}}}Dataflow/Ref"
            if struct_ns else ".//Ref"
        )
        df_ref = cc.find(df_ref_path)
        if df_ref is not None:
            long_id = df_ref.get("id", "")
            if long_id:
                result.add(long_id)
    return result


def parse_bulk_constraints(
    content: bytes,
) -> tuple[set[str], dict[str, dict[str, list[str]]]]:
    """Parse bulk contentconstraint XML once, returning (long_ids, per-dataflow values).

    Both views come from a single tree build: this is the largest XML the
    library fetches, and parsing it twice cost two full namespace scans.
    """
    root, ns = xml_parse(content)
    return _extract_bulk_long_ids(root, ns), _parse_bulk_constraint_xml(root, ns)


def _parse_bulk_constraint_xml(root: Any, ns: dict[str, str]) -> dict[str, dict[str, list[str]]]:
    """Parse a parsed bulk contentconstraint tree into {short_df_id: {dim_id: [values]}}.

    Merges multiple constraints for the same dataflow by taking the union of values
    per dimension. TIME_PERIOD ranges (TimeRange elements) are silently ignored.
    The short df_id is extracted from the long form by splitting on '_DF_'.
    """
    struct_ns = ns.get("structure", "")
    common_ns = ns.get("common", "")

    cc_tag = f"{{{struct_ns}}}ContentConstraint" if struct_ns else "ContentConstraint"
    kv_tag = f"{{{common_ns}}}KeyValue" if common_ns else "KeyValue"
    val_tag = f"{{{common_ns}}}Value" if common_ns else "Value"

    result: dict[str, dict[str, list[str]]] = {}
    for cc in root.iter(cc_tag):
        df_ref_path = (
            f".//{{{struct_ns}}}ConstraintAttachment/{{{struct_ns}}}Dataflow/Ref"
            if struct_ns else ".//Ref"
        )
        df_ref = cc.find(df_ref_path)
        if df_ref is None:
            continue
        long_id = df_ref.get("id", "")
        parts = long_id.split("_DF_")
        short_id = parts[0] if len(parts) > 1 else long_id
        if not short_id:
            continue

        merged = result.setdefault(short_id, {})
        for kv in cc.findall(f".//{kv_tag}"):
            dim_id = kv.get("id")
            if not dim_id:
                continue
            values = [v.text.strip() for v in kv.findall(val_tag) if v.text and v.text.strip()]
            if not values:
                continue
            if dim_id in merged:
                merged[dim_id] = list(dict.fromkeys(merged[dim_id] + values))
            else:
                merged[dim_id] = values

    return result



@_bound_to_dataset
def get_available_values(dataset: dict[str, Any]) -> dict[str, pl.DataFrame]:
    """Get all available values for all dimensions via constraint endpoint.

    Resolution order:
      1. SQLite cache (7 days)
      2. StatKit Data Browser hub, when configured (currently ISTAT) — per-dimension
         ground truth, typically sub-second per call, sidesteps the SDMX-REST
         `availableconstraint` timeout pattern on large datasets (still bounded
         by `hub_timeout`; on any failure falls through to step 3)
      3. dataset["has_constraint"] flag (populated by all_available() bulk probe):
         False → skip per-dataflow CC_ call, go directly to availableconstraint
      4. Per-dataflow contentconstraint / availableconstraint
      5. `data?detail=serieskeysonly` fallback

    Steps 2+ are gated by provider config: providers without `hub_base_url`
    skip step 2. Hub failures fall through transparently to the existing chain.
    When the hub answers but leaves some dimensions empty, the chain runs too;
    if it times out, fails (HTTP 500) or finds nothing, the dimensions the hub
    did answer are returned, uncached.
    """
    from .db_cache import get_cached_available_constraints, save_available_constraints

    if dataset.get("file_only"):
        # No data, hence no constraints: availableconstraint would spend a
        # rate-limited request to say what the catalogue already knows.
        raise FileOnlyDataflowError(dataset)

    df_id = dataset["df_id"]
    cached = get_cached_available_constraints(df_id)
    if cached is not None:
        return {dim_id: pl.DataFrame({"id": codes}) for dim_id, codes in cached.items()}

    provider = get_provider()

    # Hub-only providers (INPS) resolve constraints via the middleware's
    # PartialCodelists endpoint (per-dimension available values, with territory
    # hierarchy expansion). This branch is terminal: INPS also sets
    # `hub_base_url`, so without returning here it would wrongly fall through to
    # the ISTAT-style hub path below and then the WAF-blocked REST chain.
    if provider.get("hub_only"):
        from . import inps
        hub_result = inps.get_available_values(dataset)
        if hub_result:
            try:
                save_available_constraints(df_id, hub_result)
            except Exception as e:
                logger.warning("Could not cache hub-derived constraints: %s", e)
        return {dim_id: pl.DataFrame({"id": codes}) for dim_id, codes in hub_result.items()}

    # StatKit Data Browser hub fast path: opt-in via provider config (`hub_base_url`).
    # Skipped entirely for non-hub providers (Eurostat, OECD, ECB, ...). On any
    # hub failure, falls through to the existing SDMX REST chain unchanged.
    # Pass the patched provider explicitly so test patches on get_provider
    # control hub activation deterministically.
    from .hub import is_hub_enabled, get_available_values_via_hub
    hub_partial: dict[str, list[str]] = {}
    if is_hub_enabled(provider):
        hub_result = get_available_values_via_hub(dataset)
        if hub_result and all(hub_result.values()):
            try:
                save_available_constraints(df_id, hub_result)
            except Exception as e:
                logger.warning("Could not cache hub-derived constraints: %s", e)
            return {dim_id: pl.DataFrame({"id": codes}) for dim_id, codes in hub_result.items()}
        # The hub left some dimensions empty: the REST chain may know them.
        hub_partial = {d: codes for d, codes in hub_result.items() if codes}

    try:
        rest_result = _get_available_values_rest(dataset, provider)
    except (ConstraintsTimeout, ConstraintsUnavailable):
        if not hub_partial:
            raise
        rest_result = {}
    if rest_result or not hub_partial:
        return rest_result
    # Better the dimensions the hub did answer than nothing. Not cached:
    # the next run must try REST again for the complete set.
    logger.warning(
        "constraints unavailable for %s — showing only the %d dimensions the hub answered",
        df_id, len(hub_partial),
    )
    return {dim_id: pl.DataFrame({"id": codes}) for dim_id, codes in hub_partial.items()}


def _get_available_values_rest(dataset: dict[str, Any], provider: dict[str, Any]) -> dict[str, pl.DataFrame]:
    """SDMX-REST part of `get_available_values` (steps 3-5): constraint
    endpoints, then the `serieskeysonly` fallback. Caches what it finds;
    raises ConstraintsTimeout when the last fallback times out."""
    from .db_cache import save_available_constraints

    df_id = dataset["df_id"]
    constraint_endpoint = provider.get("constraint_endpoint", "availableconstraint")
    constraint_suffix = provider.get("constraint_path_suffix", "")

    # has_constraint=False means the catalog bulk probe confirmed no CC_ for this df_id.
    # Skip the per-dataflow CC_ call and go straight to the dynamic fallback.
    if dataset.get("has_constraint") is False:
        try:
            return _fallback_availableconstraint(dataset, provider)
        except ConstraintsTimeout:
            logger.warning(
                "availableconstraint timed out for %s — trying serieskeysonly", df_id
            )
            return _fallback_serieskeysonly(dataset, provider)

    if constraint_endpoint == "contentconstraint":
        path = f"{constraint_endpoint}/{provider['agency_id']}/{df_id}"
    else:
        path = f"{constraint_endpoint}/{df_id}{constraint_suffix}"

    # Precedence: env var > provider config > module default (None → fallback in sdmx_request).
    env_timeout = os.environ.get("OPENSDMX_AVAILCONSTRAINT_TIMEOUT")
    constraint_timeout: float | None
    if env_timeout:
        constraint_timeout = float(env_timeout)
    else:
        provider_timeout = provider.get("constraint_timeout")
        constraint_timeout = float(provider_timeout) if provider_timeout is not None else None
    constraint_max_retries = provider.get("constraint_max_retries")  # None → default 3 in sdmx_request

    try:
        constraint_params = provider.get("constraint_params", {"references": "none"})
        content = sdmx_request_xml(
            path,
            _timeout=constraint_timeout,
            _max_retries=constraint_max_retries,
            **constraint_params,
        )
        try:
            result = _parse_constraint_xml(content)
        except etree.XMLSyntaxError:
            if (
                constraint_endpoint != "availableconstraint"
                or "references" not in constraint_params
            ):
                raise
            retry_params = {
                name: value
                for name, value in constraint_params.items()
                if name != "references"
            }
            logger.warning(
                "availableconstraint response could not be parsed for %s; "
                "retrying without references",
                df_id,
            )
            content = sdmx_request_xml(
                path,
                _timeout=constraint_timeout,
                _max_retries=constraint_max_retries,
                **retry_params,
            )
            result = _parse_constraint_xml(content)
    except httpx.TimeoutException:
        provider_name = provider_label(provider)
        from .base import effective_request_timeout
        effective_timeout = effective_request_timeout(constraint_timeout)
        logger.warning(
            "availableconstraint timed out after %.1fs for %s on provider %s",
            effective_timeout, df_id, provider_name,
        )
        logger.warning(
            "availableconstraint timed out for %s — trying serieskeysonly", df_id
        )
        return _fallback_serieskeysonly(dataset, provider)
    except Exception as e:
        if isinstance(e, httpx.HTTPStatusError) and e.response.status_code == 500:
            raise ConstraintsUnavailable(df_id) from e
        if (
            constraint_endpoint == "contentconstraint"
            and isinstance(e, httpx.HTTPStatusError)
            and e.response.status_code == 404
        ):
            logger.warning(
                "contentconstraint returned 404 for %s — falling back to availableconstraint",
                df_id,
            )
            try:
                return _fallback_availableconstraint(dataset, provider)
            except ConstraintsTimeout:
                logger.warning(
                    "availableconstraint timed out for %s — trying serieskeysonly", df_id
                )
                return _fallback_serieskeysonly(dataset, provider)
        logger.warning("Could not retrieve available values: %s", e)
        return {}

    try:
        save_available_constraints(df_id, result)
    except Exception as e:
        logger.warning("Could not cache constraint values: %s", e)

    return {dim_id: pl.DataFrame({"id": codes}) for dim_id, codes in result.items()}


def constrained_codes(
    avail: dict[str, Any] | None, dimension_id: str
) -> set[str] | None:
    """Codes present in the dataflow for one dimension, or None when unknown.

    `avail` is a constraint mapping — either the `{dim_id: DataFrame}` returned
    by `get_available_values` or the `{dim_id: [codes]}` shape stored in the
    cache. The dimension is matched the same way as everywhere else in the CLI:
    case-insensitively, with '-' equivalent to '_'.

    Returns None (not an empty set) when nothing is known about the dimension:
    providers using `contentconstraint` omit whole dimensions from the response,
    so "absent" must never be read as "no valid codes".
    """
    if not avail:
        return None
    target = _normalise_dim(dimension_id)
    for dim_id, codes in avail.items():
        if _normalise_dim(dim_id) != target:
            continue
        if isinstance(codes, pl.DataFrame):
            if codes.is_empty() or "id" not in codes.columns:
                return None
            return set(codes["id"].to_list())
        code_list = list(codes)
        return set(code_list) if code_list else None
    return None


def _normalise_dim(name: str) -> str:
    """Normalise a dimension name for matching: upper-case, '-' same as '_'.

    SDMX dimension ids use underscores (NA_ITEM, TIME_PERIOD); CLI convention
    is dashes. Treating them as equivalent lets `--na-item` and `--na_item`
    both work, the same way matching is already case-insensitive.
    """
    return name.upper().replace("-", "_")


def set_filters(dataset: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    """Set dimension filters. Returns a new dataset dict.

    Matching is case-insensitive and treats '-' and '_' as equivalent.

    Raises:
        ValueError: if a name matches no dimension. Unknown filters used to be
            dropped with a log line, which meant a typo silently returned
            unfiltered data — the wrong answer, with the only signal on stderr.
    """
    import copy
    dataset = copy.deepcopy(dataset)
    if dataset.get("file_only"):
        # No dimensions to check the filters against: they are ignored, and the
        # data request explains why there is nothing to fetch.
        return dataset
    dims = list(dataset["dimensions"])

    # A dimension id may legally contain '-' (SDMX ids are NCNames), so two
    # dimensions such as A-B and A_B can share a normalised form. No provider
    # in the wild does this — 441 dimension ids across 7 providers, none with
    # a dash — but the collision must not resolve to whichever came first.
    #
    # Matching the exact (case-insensitive) id before the normalised one makes
    # that unreachable rather than merely detected: any key normalising to a
    # colliding form is itself one of the colliding ids up to case, so the
    # exact pass always claims it. Both stay independently addressable.
    exact = {d.upper(): d for d in dims}
    by_norm: dict[str, list[str]] = {}
    for dim in dims:
        by_norm.setdefault(_normalise_dim(dim), []).append(dim)

    unknown: list[str] = []
    for key, value in kwargs.items():
        actual = exact.get(key.upper())
        if actual is None:
            candidates = by_norm.get(_normalise_dim(key), [])
            actual = candidates[0] if len(candidates) == 1 else None
        if actual is None:
            unknown.append(key)
            continue
        dataset["filters"][actual] = value

    if unknown:
        import difflib

        available = list(dataset["dimensions"])
        details = []
        for key in unknown:
            close = difflib.get_close_matches(
                _normalise_dim(key), [_normalise_dim(d) for d in available], n=1
            )
            if close:
                suggestion = by_norm[close[0]][0]
                details.append(f"'{key}' (did you mean '{suggestion}'?)")
            else:
                details.append(f"'{key}'")
        raise ValueError(
            f"unknown dimension(s): {', '.join(details)}. "
            f"Available: {', '.join(available)}"
        )

    return dataset


def reset_filters(dataset: dict[str, Any]) -> dict[str, Any]:
    """Reset all filters to '.' (all values). Returns a new dataset dict."""
    import copy
    dataset = copy.deepcopy(dataset)
    for key in dataset["filters"]:
        dataset["filters"][key] = "."
    return dataset
