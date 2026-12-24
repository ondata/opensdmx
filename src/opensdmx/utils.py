"""XML parsing helpers and URL key builder."""

import os
import re
import traceback
from datetime import datetime
from typing import TYPE_CHECKING, Any

from lxml import etree

from .base import _bound_to_dataset

if TYPE_CHECKING:
    from rich.console import Console


def print_debug_traceback(console: "Console") -> None:
    """Print the traceback of the exception being handled, if `OPENSDMX_DEBUG` is set.

    CLI handlers turn every failure into one readable `Error:` line, so a bug
    (`TypeError`, `KeyError`) caught there leaves no trace of where it came
    from. Called right after that line: unset, the output does not change.
    """
    if os.environ.get("OPENSDMX_DEBUG"):
        console.print(traceback.format_exc(), markup=False)


_NS_CANONICAL = {
    "http://www.sdmx.org/resources/sdmxml/schemas/v2_1/message": "message",
    "http://www.sdmx.org/resources/sdmxml/schemas/v2_1/structure": "structure",
    "http://www.sdmx.org/resources/sdmxml/schemas/v2_1/common": "common",
}


def xml_parse(content: bytes) -> tuple[Any, dict[str, str]]:
    """Parse XML bytes and return (root, namespaces dict).

    Namespace prefixes are normalized to canonical names (message, structure, common)
    regardless of the prefix used in the source XML.
    """
    root = etree.fromstring(content)
    ns: dict[str, str] = {}
    for element in root.iter():
        for prefix, uri in element.nsmap.items():
            if uri in ns.values():
                continue
            if prefix is not None:
                canonical = _NS_CANONICAL.get(uri, prefix)
                ns[canonical] = uri
            elif uri in _NS_CANONICAL:
                # default namespace (prefix=None) — include only if canonically known
                ns[_NS_CANONICAL[uri]] = uri
    return root, ns


def xml_attr_safe(node: Any, attr: str, default: str | None = None) -> str | None:
    """Extract an attribute from an XML node safely."""
    val: str | None = node.get(attr)
    return val if val is not None else default


def xml_text_safe(node: Any, xpath: str, ns: dict[str, str], default: str | None = None) -> str | None:
    """Find a child node via XPath and return its text content."""
    found = node.find(xpath, ns)
    if found is not None and found.text:
        return str(found.text).strip()
    return default


def get_name_by_lang(node: Any, lang: str = "en", ns: dict[str, str] | None = None) -> str | None:
    """Return a nonempty Name in the requested language, English, or the first available."""
    ns = ns or {}
    names = []
    if "common" in ns:
        names = node.findall(".//common:Name", ns)
    if not names:
        names = node.findall(".//Name")

    first = english = None
    for name_node in names:
        text = str(name_node.text or "").strip()
        if not text:
            continue
        node_lang = name_node.get("{http://www.w3.org/XML/1998/namespace}lang")
        if node_lang == lang:
            return text
        if node_lang == "en" and english is None:
            english = text
        if first is None:
            first = text

    return english or first


def get_description_by_lang(node: Any, lang: str = "en", ns: dict[str, str] | None = None) -> str | None:
    """Return the direct-child Description element text for the given language.

    Optional in SDMX 2.1 and rarely filled (ISTAT: 28 of 4,910 dataflows, mostly
    release or discontinuity notices). Falls back to the first Description when
    the requested language is absent; None when the element is missing or empty.
    Direct children only: a Description nested in an annotation is not the
    dataflow's own.
    """
    ns = ns or {}
    descs = node.findall("common:Description", ns) if "common" in ns else []
    if not descs:
        descs = node.findall("Description")

    for desc_node in descs:
        if desc_node.get("{http://www.w3.org/XML/1998/namespace}lang") == lang:
            text = str(desc_node.text or "").strip()
            if text:
                return text

    # No populated match in the requested language: first populated one, any language.
    for desc_node in descs:
        text = str(desc_node.text or "").strip()
        if text:
            return text
    return None


TITLE_SEPARATOR = " › "


def compose_title(description: str | None, category: str | None = None) -> str:
    """Render a dataflow title with its category as context.

    Many ISTAT titles are leaf labels — "Sesso", "Età", "Lazio" — that mean
    nothing alone; 1,622 of them are shared by more than one dataflow. Prefixing
    the category makes the row identifiable wherever it is printed.

    Returns the description unchanged when there is no category, or when the
    title already *starts with* the category — common on Eurostat, where the
    category often is the title's prefix, and repeating it would read badly.

    The check is a prefix match, not a substring one: category "Age" must not be
    suppressed from the title "Average earnings". Casefolded rather than
    lowercased, so non-ASCII titles compare correctly.
    """
    title = (description or "").strip()
    context = (category or "").strip()
    if not context or not title:
        return title or context
    if title.casefold().startswith(context.casefold()):
        return title
    return f"{context}{TITLE_SEPARATOR}{title}"


def last_update_date(raw: str | None) -> str:
    """A catalogue `df_last_update` as YYYY-MM-DD, or '' when absent or unreadable.

    ISTAT writes it either as ISO 8601 or as `MM/dd/yyyy HH:MM:SS`.
    """
    text = (raw or "")[:10]
    for pattern in ("%Y-%m-%d", "%m/%d/%Y"):
        try:
            return datetime.strptime(text, pattern).date().isoformat()
        except ValueError:
            continue
    return ""


def years_telling_apart(rows: list[tuple[str, str, str]]) -> dict[str, str]:
    """`{id: year}` for the rows whose title another row repeats with another year.

    `rows` holds (id, printed title, YYYY-MM-DD or '').
    """
    return {
        row_id: date[:4]
        for _, dates in _groups_by_title(rows)
        if len({date[:4] for date in dates.values()}) > 1
        for row_id, date in dates.items()
        if date
    }


def layouts_telling_apart(rows: list[tuple[str, str, str]]) -> dict[str, list[str]]:
    """`{id: dimensions}` that only that row lays out, among rows with the same title.

    `rows` holds (id, printed title, comma-separated dimensions or ''). A group
    where one row declares no layout is skipped: that row is a container, not a
    sibling table.
    """
    result: dict[str, list[str]] = {}
    for _, layouts in _groups_by_title(rows):
        dims = {row_id: layout.split(",") for row_id, layout in layouts.items() if layout}
        if len(layouts) < 2 or len(dims) < len(layouts):
            continue
        shared = set.intersection(*(set(d) for d in dims.values()))
        for row_id, own in dims.items():
            if extra := [dim for dim in own if dim not in shared]:
                result[row_id] = extra
    return result


def branches_telling_apart(rows: list[tuple[str, str, str]]) -> dict[str, str]:
    """`{id: category}` when each row with the same title sits under a different one.

    `rows` holds (id, printed title, full category path or ''). The category is the
    closest one above the row's own that the title does not already say. A group
    where one row has none, or two share it, is skipped.
    """
    result: dict[str, str] = {}
    for title, paths in _groups_by_title(rows):
        above = {
            row_id: next(
                (
                    name
                    for name in reversed(path.split(TITLE_SEPARATOR)[:-1])
                    if f" {_words(name)} " not in f" {title} "
                ),
                "",
            )
            for row_id, path in paths.items()
        }
        if len(above) > 1 and all(above.values()) and len(set(above.values())) == len(above):
            result.update(above)
    return result


def _words(text: str) -> str:
    """Text without case, punctuation and extra spacing, to compare titles as a reader would."""
    return " ".join(re.findall(r"\w+", text.casefold()))


def _groups_by_title(rows: list[tuple[str, str, str]]) -> list[tuple[str, dict[str, str]]]:
    """Group (id, title, value) by title: `[(normalised title, {id: value})]`."""
    groups: dict[str, dict[str, str]] = {}
    for row_id, title, value in rows:
        groups.setdefault(_words(title), {})[row_id] = value
    return list(groups.items())


def _get_code_label(codelist_id: str | None, code_value: str, agency: str | None = None) -> str:
    """Return human-readable label for a single code from cache, or '' if not found."""
    if not codelist_id:
        return ""
    # Only single-value codes can be looked up; skip multi-value (AT+BE+...)
    if "+" in code_value:
        return ""
    from .base import get_provider
    from .db_cache import get_cached_codelist_values
    from .discovery import codelist_cache_key
    cached = get_cached_codelist_values(
        codelist_cache_key(codelist_id, agency, get_provider()["language"])
    )
    if not cached:
        return ""
    for entry in cached:
        if entry["id"] == code_value:
            return entry["name"] or ""
    return ""


def _fetch_code_label(ds: dict[str, Any], dim_id: str, code_value: str) -> str:
    """Label of one code, downloading (and caching) its codelist when needed.

    Used when the codelist is not cached yet, so a saved query does not get
    an empty description. A failed download leaves the description empty.
    """
    from .discovery import RECOVERABLE_ERRORS, get_dimension_values
    try:
        values = get_dimension_values(ds, dim_id)
    except RECOVERABLE_ERRORS:
        return ""
    except ValueError:  # dimension not in the dataset
        return ""
    match = values.filter(values["id"] == code_value)
    return str(match["name"][0] or "") if match.height else ""


@_bound_to_dataset
def build_query_dict(
    ds: dict[str, Any],
    filters: dict[str, Any],
    start_period: str | None = None,
    end_period: str | None = None,
    last_n: int | None = None,
    first_n: int | None = None,
    provider: str | None = None,
    labels: bool = False,
) -> dict[str, Any]:
    """Build a plain dict representing a query, ready for YAML serialisation.

    For each active filter, looks up the code label in SQLite cache.
    If not cached, description is left as an empty string.
    """
    from .base import _current_provider_value, get_agency_id, get_base_url
    current = _current_provider_value()
    if provider:
        provider_name = provider
    elif isinstance(current, str):
        provider_name = current  # e.g. "eurostat"
    else:
        provider_name = current.get("agency_id", "")
    provider_url = get_base_url()
    agency_id = get_agency_id()

    dimensions = ds.get("dimensions") or {}
    dim_by_upper = {d.upper(): d for d in dimensions}
    filters_section: dict[str, Any] = {}
    for dim_id, value in filters.items():
        if value in ("", "."):
            continue
        # Filters keep the user's spelling (`--result`); match the dimension
        # case-insensitively, as set_filters does.
        actual_dim = dim_by_upper.get(dim_id.upper(), dim_id)
        dim_info = dimensions.get(actual_dim, {})
        label = _get_code_label(dim_info.get("codelist_id"), value, dim_info.get("codelist_agency"))
        if not label and dim_info.get("codelist_id") and "+" not in str(value):
            label = _fetch_code_label(ds, actual_dim, str(value))
        filters_section[dim_id] = {"value": value, "description": label}

    return {
        "provider": provider_name,
        "provider_url": provider_url,
        "agency_id": agency_id,
        "dataset": ds["df_id"],
        "description": ds.get("df_description") or "",
        "filters": filters_section,
        "start_period": start_period,
        "end_period": end_period,
        "last_n": last_n,
        "first_n": first_n,
        "labels": labels,
    }


def make_url_key(filters: dict[str, Any]) -> str:
    """Build an SDMX filter key string from dimension filters.

    Multiple values are joined with '+', dimensions separated by '.'.
    '.' means all values for a dimension.
    """
    if not filters:
        return ""

    parts = []
    for values in filters.values():
        if not values or values == "." or values == [""]:
            parts.append("")  # empty = all values in SDMX key
        elif isinstance(values, (list, tuple)):
            parts.append("+".join(str(v) for v in values if v))
        else:
            parts.append(str(values))

    return ".".join(parts)


def escape_key_for_provider(key: str, provider: dict[str, Any]) -> str:
    """Write the key's dots as '%2E' when the provider declares `data_key_escape_dots`.

    Some front-end servers (TÜİK's IIS) answer 404 to '..' in a path before the
    SDMX service sees it; '%2E' is the same key to the service.
    """
    return key.replace(".", "%2E") if provider.get("data_key_escape_dots") else key
