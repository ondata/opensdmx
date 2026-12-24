"""Thematic category tree support (SDMX categoryscheme + categorisation)."""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any

import polars as pl

import httpx

from .base import (
    _resolve_cache_base,
    explain_cached,
    get_cache_dir,
    get_provider,
    is_explain,
    sdmx_request_xml,
)
from .cache_config import CATEGORIES_CACHE_TTL
from .utils import TITLE_SEPARATOR, xml_attr_safe, xml_parse

logger = logging.getLogger(__name__)


class CategoriesNotSupported(Exception):
    """Raised when the active provider does not expose /categoryscheme."""


CATEGORIES_SCHEMA = {
    "scheme_id": pl.Utf8,
    "scheme_name": pl.Utf8,
    "cat_id": pl.Utf8,
    "cat_path": pl.Utf8,
    "cat_name": pl.Utf8,
    "cat_description": pl.Utf8,
    "parent_path": pl.Utf8,
    "depth": pl.Int32,
}

CATEGORISATION_SCHEMA = {
    "df_id": pl.Utf8,
    "scheme_id": pl.Utf8,
    "cat_path": pl.Utf8,
}


def _struct_path(endpoint: str) -> str:
    prefix = get_provider().get("metadata_prefix", "")
    return f"{prefix}/{endpoint}" if prefix else endpoint


def _categories_cache_path() -> Path:
    return get_cache_dir() / "categories.parquet"


def _categorisation_cache_path() -> Path:
    return get_cache_dir() / "categorisation.parquet"


def provider_coverage(alias: str) -> float | None:
    """Return the categorisation coverage for `alias` as a 0-100 float, or None.

    Coverage is `n_categorized / n_total` — the share of the provider's
    cached dataflow catalog that has a category assigned. Reads only the
    on-disk `dataflows.parquet` / `categorisation.parquet` caches for
    `alias`'s own cache directory (independent of the currently active
    provider — this must work while iterating providers other than the
    active one). Never triggers a fetch: returns None when either cache
    file is missing, or when the dataflow catalog is empty.

    The two caches expire independently, so the categorisation may still
    reference dataflows the catalog no longer lists. Only categorised
    ids present in the catalog count, which keeps the ratio within 0-100
    instead of letting stale entries push it past 100%.
    """
    cache_dir = _resolve_cache_base() / alias
    dataflows_path = cache_dir / "dataflows.parquet"
    categorisation_path = cache_dir / "categorisation.parquet"
    if not (dataflows_path.exists() and categorisation_path.exists()):
        return None

    catalog_ids = set(pl.read_parquet(dataflows_path, columns=["df_id"])["df_id"].to_list())
    total = len(catalog_ids)
    if total == 0:
        return None

    categorisation = pl.read_parquet(categorisation_path, columns=["df_id"])
    categorized = categorisation.filter(pl.col("df_id").is_in(list(catalog_ids)))["df_id"].n_unique()
    return 100.0 * categorized / total


def _load_cached() -> tuple[pl.DataFrame, pl.DataFrame] | None:
    cp = _categories_cache_path()
    zp = _categorisation_cache_path()
    if not (cp.exists() and zp.exists()):
        return None
    age = time.time() - min(cp.stat().st_mtime, zp.stat().st_mtime)
    if age >= CATEGORIES_CACHE_TTL:
        return None
    cats = pl.read_parquet(cp)
    if "cat_description" not in cats.columns:
        return None
    return cats, pl.read_parquet(zp)


def _direct_name(elem: Any, language: str, ns: dict[str, str]) -> str:
    """Return the Name element (direct child) for the given language.

    Falls back to any direct-child Name if preferred language is missing.
    We do NOT search descendants — that would pick up child categories' names.
    """
    common_ns = ns.get("common", "")
    tag = f"{{{common_ns}}}Name" if common_ns else "Name"
    direct_names = [n for n in elem.findall(tag)]
    for n in direct_names:
        if n.get("{http://www.w3.org/XML/1998/namespace}lang") == language:
            return (n.text or "").strip()
    if direct_names:
        return (direct_names[0].text or "").strip()
    return ""


def _direct_description(elem: Any, language: str, ns: dict[str, str]) -> str:
    """Return the Description element (direct child) for the given language.

    Same semantics as `_direct_name` but for Description (often absent).
    """
    common_ns = ns.get("common", "")
    tag = f"{{{common_ns}}}Description" if common_ns else "Description"
    direct = [n for n in elem.findall(tag)]
    for n in direct:
        if n.get("{http://www.w3.org/XML/1998/namespace}lang") == language:
            return (n.text or "").strip()
    if direct:
        return (direct[0].text or "").strip()
    return ""


def _walk_categories(
    parent_elem: Any,
    scheme_id: str,
    scheme_name: str,
    parent_path: str,
    depth: int,
    language: str,
    ns: dict[str, str],
    rows: list[dict[str, Any]],
) -> None:
    struct_ns = ns.get("structure", "")
    tag = f"{{{struct_ns}}}Category" if struct_ns else "Category"
    for cat in parent_elem.findall(tag):
        cid = xml_attr_safe(cat, "id")
        if not cid:
            continue
        cat_path = f"{parent_path}.{cid}" if parent_path else cid
        rows.append({
            "scheme_id": scheme_id,
            "scheme_name": scheme_name,
            "cat_id": cid,
            "cat_path": cat_path,
            "cat_name": _direct_name(cat, language, ns),
            "cat_description": _direct_description(cat, language, ns),
            "parent_path": parent_path,
            "depth": depth,
        })
        _walk_categories(cat, scheme_id, scheme_name, cat_path, depth + 1, language, ns, rows)


def _catalog_agency() -> str:
    """Agency slot for the /categoryscheme and /categorisation paths.

    A custom URL provider carries no agency_id unless --agency was given: the
    wildcard keeps the path valid instead of requesting `categoryscheme//ALL/latest`.
    """
    provider = get_provider()
    # `categories_agency` covers providers whose thematic schemes live under another
    # agency than their dataflows (ECB: WDC_NAVI is maintained by ECB.DISS).
    return str(
        provider.get("categories_agency")
        or provider.get("catalog_agency")
        or provider.get("agency_id")
        or "ALL"
    )


def _fetch_categoryscheme() -> pl.DataFrame:
    """Fetch and parse /categoryscheme into a flat DataFrame."""
    provider = get_provider()
    language = provider.get("language", "en")
    path = _struct_path(f"categoryscheme/{_catalog_agency()}/ALL/latest")
    content = sdmx_request_xml(path)
    root, ns = xml_parse(content)
    struct_ns = ns.get("structure", "")

    rows: list[dict[str, Any]] = []
    scheme_tag = f"{{{struct_ns}}}CategoryScheme" if struct_ns else "CategoryScheme"
    for scheme in root.iter(scheme_tag):
        sid = xml_attr_safe(scheme, "id")
        if not sid:
            continue
        sname = _direct_name(scheme, language, ns)
        _walk_categories(scheme, sid, sname, "", 1, language, ns, rows)

    return pl.DataFrame(rows, schema=CATEGORIES_SCHEMA)


def _fetch_categorisation() -> pl.DataFrame:
    """Fetch and parse /categorisation into df_id -> (scheme_id, cat_path)."""
    provider = get_provider()
    agency_id = provider["agency_id"]
    cross_agency = provider.get("catalog_agency", agency_id) != agency_id
    path = _struct_path(f"categorisation/{_catalog_agency()}/ALL/latest")
    content = sdmx_request_xml(path)
    root, ns = xml_parse(content)
    struct_ns = ns.get("structure", "")

    rows: list[dict[str, Any]] = []
    cz_tag = f"{{{struct_ns}}}Categorisation" if struct_ns else "Categorisation"
    src_tag = f"{{{struct_ns}}}Source" if struct_ns else "Source"
    tgt_tag = f"{{{struct_ns}}}Target" if struct_ns else "Target"
    for cz in root.iter(cz_tag):
        src = cz.find(f"{src_tag}/Ref")
        tgt = cz.find(f"{tgt_tag}/Ref")
        if src is None or tgt is None:
            continue
        if src.get("class") and src.get("class") != "Dataflow":
            continue
        df_id = src.get("id")
        src_agency = src.get("agencyID")
        # Mirror discovery.all_available(): if provider uses a cross-agency
        # catalog, prefix df_id with the source agency so categorisation rows
        # match the dataflow list (otherwise siblings/filter return empty).
        if df_id and src_agency and cross_agency:
            df_id = f"{src_agency},{df_id}"
        scheme_id = tgt.get("maintainableParentID")
        cat_path = tgt.get("id")
        if not (df_id and scheme_id and cat_path):
            continue
        rows.append({
            "df_id": df_id,
            "scheme_id": scheme_id,
            "cat_path": cat_path,
        })

    return pl.DataFrame(rows, schema=CATEGORISATION_SCHEMA)


def supported_providers() -> list[str]:
    """Return the providers with categories_supported=true, user overrides included."""
    from .base import PROVIDERS

    return [k for k, v in PROVIDERS.items() if v.get("categories_supported")]


def _explain_cached_categories() -> None:
    """Report the two structure requests the cached category tree replaced.

    SDMX-REST providers only: a hub-only provider (INPS) writes the same two
    Parquet files from its middleware, whose URLs are not built here.
    """
    if get_provider().get("hub_only"):
        return
    explain_cached("GET", _struct_path(f"categoryscheme/{_catalog_agency()}/ALL/latest"))
    explain_cached("GET", _struct_path(f"categorisation/{_catalog_agency()}/ALL/latest"))


def load_categories() -> tuple[pl.DataFrame, pl.DataFrame]:
    """Return (categories_df, categorisation_df) for the active provider.

    First call fetches from the SDMX endpoints and caches two parquet files.
    Subsequent calls read from cache until TTL expires.

    Raises:
        CategoriesNotSupported: provider does not expose /categoryscheme.
    """
    provider = get_provider()
    # Only a listed provider can *declare* it has no category tree. A custom
    # --provider URL declares nothing: probe the endpoint instead of assuming.
    if provider.get("categories_supported") is False:
        supported = supported_providers()
        raise CategoriesNotSupported(
            "Active provider does not expose /categoryscheme. "
            f"Providers with category tree: {', '.join(supported) or '(none)'}"
        )

    cached = _load_cached()
    if cached is not None:
        _explain_cached_categories()
        return _visible(cached)

    # Warning, not info: the CLI leaves logging at Python's WARNING default, and
    # without a visible notice a 1-2 minute download looks like a hang (stderr,
    # so stdout stays clean in json/csv mode). A plan has no wait to announce.
    if not is_explain():
        logger.warning(
            "Building thematic cache from categoryscheme + categorisation "
            "(can take 1-2 minutes)..."
        )

    if provider.get("hub_only"):
        from . import inps
        categories_df, categorisation_df = inps.load_categories()
    else:
        try:
            categories_df = _fetch_categoryscheme()
            categorisation_df = _fetch_categorisation()
        except httpx.HTTPStatusError as e:
            raise CategoriesNotSupported(
                f"{e.request.url} returned HTTP {e.response.status_code}: no category tree "
                "could be read from this endpoint (it may not expose one, or need --agency)."
            ) from e

    _warn_stale(categorisation_df)

    try:
        categories_df.write_parquet(_categories_cache_path())
        categorisation_df.write_parquet(_categorisation_cache_path())
    except OSError as e:
        logger.warning(f"Could not write categories cache: {e}")

    return _visible((categories_df, categorisation_df))


def _visible(loaded: tuple[pl.DataFrame, pl.DataFrame]) -> tuple[pl.DataFrame, pl.DataFrame]:
    """Drop categorisations of entries the provider hides from its catalog.

    Eurostat categorises its `$DV_` bookmarks like any dataflow, so without this
    the tree, the per-scheme counts and `siblings` would keep showing entries
    `search` no longer lists. Applied on read, like the catalog filter it
    mirrors: the parquet on disk keeps every row.
    """
    from .discovery import _filter_hidden

    categories_df, categorisation_df = loaded
    return categories_df, _drop_stale(_filter_hidden(categorisation_df))


def _drop_stale(categorisation_df: pl.DataFrame) -> pl.DataFrame:
    """Drop categorisations whose dataflow is not in the cached catalog.

    A provider can keep categorising dataflows it has withdrawn (TÜİK: 14 of 531
    in November 2026): counted, they inflate `n_df` and the per-node counts, and
    `siblings` would list ids `info` cannot load. Best-effort like `_warn_stale`:
    without a cached catalog nothing is dropped and nothing is fetched.
    """
    if categorisation_df.is_empty():
        return categorisation_df
    from .discovery import RECOVERABLE_ERRORS, _load_cached_dataflows

    try:
        cached = _load_cached_dataflows()
    except RECOVERABLE_ERRORS as e:
        logger.debug("Cached catalog unreadable, stale categorisations kept: %s", e)
        return categorisation_df
    if cached is None:
        return categorisation_df
    return categorisation_df.filter(pl.col("df_id").is_in(cached["df_id"].implode()))


def _warn_stale(categorisation_df: pl.DataFrame) -> None:
    """Log a single aggregated warning if some cached df_ids look stale.

    This check is best-effort only. It must not trigger an extra network fetch,
    otherwise the first `opensdmx tree` run spends spinner time downloading the
    full dataflow catalog even though that data is not needed for the tree
    output itself.
    """
    try:
        from .discovery import _load_cached_dataflows

        cached = _load_cached_dataflows()
        if cached is None:
            return
        valid = set(cached["df_id"].to_list())
    except Exception as e:
        logger.warning(f"Could not cross-check stale dataflows: {e}")
        return

    if categorisation_df.is_empty():
        return
    total = len(categorisation_df)
    stale = categorisation_df.filter(~pl.col("df_id").is_in(list(valid)))
    n_stale = len(stale)
    if n_stale:
        logger.warning(
            f"{n_stale}/{total} entries in categorisation not found in dataflows list (stale entries)"
        )


def siblings_of(
    df_id: str,
    *,
    dataflows: pl.DataFrame | None = None,
) -> list[dict[str, Any]]:
    """Return all dataflow siblings grouped by category.

    `dataflows` is the already-loaded dataflow catalog (columns
    `df_id`, `df_description`): the CLI passes it so the catalog is read once.
    `None` reads it here, as before.

    A dataflow can belong to multiple categories (cross-listed). This function
    returns one group per (scheme_id, cat_path) membership, each group
    containing the dataflows sharing that category.

    Each returned group has keys:
        scheme_id, scheme_name, cat_path, cat_name, siblings (list of dict).
    Each sibling has: df_id, df_description, is_target (bool).

    Returns empty list if the dataflow is not categorized or the provider
    does not expose categories.
    """
    categories_df, categorisation_df = load_categories()
    # Case-insensitive match, consistent with load_dataset(): dataflow IDs are
    # uppercase in the catalogue but users type them in any case.
    identifier_upper = df_id.upper()
    memberships = categorisation_df.filter(
        pl.col("df_id").str.to_uppercase() == identifier_upper
    )
    if memberships.is_empty():
        return []

    from .discovery import all_available
    if dataflows is None:
        try:
            dataflows = all_available().select(["df_id", "df_description"])
        except Exception as e:
            logger.warning(f"Could not load dataflow list for descriptions: {e}")
            dataflows = pl.DataFrame(
                schema={"df_id": pl.Utf8, "df_description": pl.Utf8}
            )
    else:
        # A caller-provided frame comes from `all_available` itself (the CLI
        # passes it to avoid a second catalog read and a duplicated plan line).
        dataflows = dataflows.select(["df_id", "df_description"])

    groups = []
    for row in memberships.iter_rows(named=True):
        scheme_id = row["scheme_id"]
        cat_path = row["cat_path"]
        cat_info = categories_df.filter(
            (pl.col("scheme_id") == scheme_id) & (pl.col("cat_path") == cat_path)
        )
        cat_name = cat_info.select("cat_name").row(0)[0] if not cat_info.is_empty() else ""
        scheme_name = cat_info.select("scheme_name").row(0)[0] if not cat_info.is_empty() else ""

        sib_ids = categorisation_df.filter(
            (pl.col("scheme_id") == scheme_id) & (pl.col("cat_path") == cat_path)
        ).select("df_id").unique()
        # Left-join so the sibling list survives when the dataflows table is
        # unavailable (e.g. provider-side error on the /dataflow endpoint).
        sibs = sib_ids.join(dataflows, on="df_id", how="left").with_columns(
            pl.col("df_description").fill_null("")
        )

        siblings = [
            {
                "df_id": r["df_id"],
                "df_description": r["df_description"] or "",
                "is_target": r["df_id"].upper() == identifier_upper,
            }
            for r in sibs.sort("df_id").iter_rows(named=True)
        ]
        groups.append({
            "scheme_id": scheme_id,
            "scheme_name": scheme_name,
            "cat_path": cat_path,
            "cat_name": cat_name,
            "siblings": siblings,
        })
    return groups


def filter_by_category(cat_id_or_path: str) -> pl.DataFrame:
    """Return dataflows belonging to a category (exact path or leaf id).

    Matches any cat_path that ends with the given token. Returns the
    dataflows DataFrame enriched with cat_path + scheme_id.
    """
    _, categorisation_df = load_categories()
    if categorisation_df.is_empty():
        return categorisation_df

    needle = cat_id_or_path
    mask = (
        (pl.col("cat_path") == needle)
        | pl.col("cat_path").str.ends_with(f".{needle}")
    )
    matched = categorisation_df.filter(mask)

    from .discovery import all_available
    try:
        dataflows = all_available()
    except Exception as e:
        logger.warning(f"Could not load dataflow list: {e}; returning category ids only")
        return matched
    return dataflows.join(matched, on="df_id", how="inner")


def _full_paths(categories: pl.DataFrame) -> list[str]:
    """Names from the top category down to each row's own, in row order."""
    nodes = {
        (scheme, path): (parent, (name or "").strip())
        for scheme, path, parent, name in categories.select(
            "scheme_id", "cat_path", "parent_path", "cat_name"
        ).iter_rows()
    }
    result = []
    for scheme, path in categories.select("scheme_id", "cat_path").iter_rows():
        names: list[str] = []
        seen = set()
        while (scheme, path) in nodes and path not in seen:
            seen.add(path)
            path, name = nodes[(scheme, path)]
            names.append(name)
        result.append(TITLE_SEPARATOR.join(reversed([n for n in names if n])))
    return result


def category_context(*, include_scheme: bool = True) -> pl.DataFrame:
    """Aggregate the category names a dataflow belongs to, one row per df_id.

    Returns columns: df_id, cat_context, cat_primary, cat_full_path. A dataflow can sit in
    several categories: `cat_context` concatenates them all, for matching, while
    `cat_primary` holds one — the first alphabetically, so the choice is stable
    across runs — for display, where a concatenation would be unreadable.
    Measured: 96% of ISTAT dataflows have a single category, Eurostat up to 5.
    `cat_full_path` is the same category with the ones above it, top first.

    Only reads the local cache — never triggers a live fetch. When the cache is
    absent (provider without categories, or `opensdmx tree` never run) the
    result is empty, and callers fall back to their previous behaviour.

    Args:
        include_scheme: prepend the scheme name to each category name. Useful
            for embeddings, where broad topical words help; unhelpful for
            keyword search, where a scheme like "Lavoro e retribuzioni" would
            match nearly everything under it.
    """
    empty = pl.DataFrame(
        schema={
            "df_id": pl.Utf8,
            "cat_context": pl.Utf8,
            "cat_primary": pl.Utf8,
            "cat_full_path": pl.Utf8,
        },
    )

    cats_path = _categories_cache_path()
    csation_path = _categorisation_cache_path()
    if not cats_path.exists() or not csation_path.exists():
        return empty

    categories_df = pl.read_parquet(cats_path)
    categorisation_df = pl.read_parquet(csation_path)

    if categorisation_df.is_empty():
        return empty

    parts = ["scheme_name", "cat_name"] if include_scheme else ["cat_name"]
    return (
        categorisation_df.join(
            categories_df.select(["scheme_id", "scheme_name", "cat_path", "cat_name"]).with_columns(
                pl.Series("full_path", _full_paths(categories_df), dtype=pl.Utf8)
            ),
            on=["scheme_id", "cat_path"],
            how="left",
        )
        .with_columns(
            pl.concat_str(
                [pl.col(c).fill_null("") for c in parts],
                separator=" ",
            ).str.strip_chars().alias("ctx"),
            pl.col("cat_name").fill_null("").str.strip_chars().alias("cat_only"),
        )
        .group_by("df_id")
        .agg(
            pl.col("ctx").str.join(" ").alias("cat_context"),
            pl.col("cat_only").sort().first().alias("cat_primary"),
            pl.col("full_path").sort_by("cat_only", "full_path").first().fill_null("").alias("cat_full_path"),
        )
    )
