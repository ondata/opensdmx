"""CLI for opensdmx — SDMX 2.1 REST API client."""

from __future__ import annotations

import json
import math
import re
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    import polars as pl

import httpx
import rich
import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from .auth import AuthError, auth_config_problem
from .base import (
    PROVIDERS,
    ExplainStop,
    get_provider,
    is_explain,
    provider_label,
    set_extra_headers,
    set_explain,
    set_wait_reporter,
)
from .discovery import FileOnlyDataflowError
from .utils import (
    branches_telling_apart,
    compose_title,
    last_update_date,
    layouts_telling_apart,
    print_debug_traceback,
    years_telling_apart,
)

def _category_of(df_id: str) -> str:
    """Primary category name for one dataflow, or '' when unavailable.

    Reads the local cache only, so it stays silent for providers without
    categories and for users who never ran `opensdmx tree`.
    """
    import polars as pl

    from .categories import category_context
    from .discovery import RECOVERABLE_ERRORS

    try:
        context = category_context(include_scheme=False)
        if context.is_empty():
            return ""
        row = context.filter(pl.col("df_id") == df_id)
        return "" if row.is_empty() else (row.row(0, named=True)["cat_primary"] or "")
    except RECOVERABLE_ERRORS:
        # A damaged or outdated category cache: no label, as without a cache.
        return ""


def _parent_of(df_id: str) -> str:
    """Parent dataflow title, or '' when absent or already in title or category."""
    from .discovery import RECOVERABLE_ERRORS, cached_parent_title

    try:
        return cached_parent_title(df_id)
    except RECOVERABLE_ERRORS:
        # A damaged cache: no label, as without a cache.
        return ""


def _parse_header(value: str) -> tuple[str, str]:
    """Parse 'Name: Value' into (name, value). Raises BadParameter if no colon."""
    if ":" not in value:
        raise typer.BadParameter(f"Invalid header {value!r}: must be in 'Name: Value' format")
    name, _, val = value.partition(":")
    return name.strip(), val.strip()


def _credentials_help() -> str:
    """Help paragraph naming the env vars of every provider that declares `auth`."""
    needs = [
        f"{key} needs {cfg['auth']['client_id_env']} and {cfg['auth']['client_secret_env']}"
        for key, cfg in PROVIDERS.items()
        # A malformed block must not break --help (and every command) at import.
        if cfg.get("auth") and auth_config_problem(cfg["auth"]) is None
    ]
    if not needs:
        return ""
    return (
        "\n\nCredentials: " + "; ".join(needs) + ". They are read from the environment only, "
        "never from a .env file: set them once in your shell startup file (~/.zshenv, ~/.bashrc). "
        "Commands answered from the local cache (search on a cached catalog) work without them."
    )


app = typer.Typer(help="opensdmx — SDMX 2.1 REST API CLI\n\nEnv vars: OPENSDMX_PROVIDER (provider name or URL), OPENSDMX_AGENCY (agency ID for custom URLs), OPENSDMX_OUTPUT (default output format)" + _credentials_help())

# PowerShell and cmd on Windows default to cp1252; force UTF-8 so Rich tables
# and Unicode labels (e.g. Cyrillic) don't raise UnicodeEncodeError.
if sys.platform == "win32":
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8", errors="replace")

class _OutputConsole(Console):
    """Console for a command's own output — never for the --explain plan.

    When planning, the plan is the only output: data tables, hints and spinners
    are dropped so stdout stays empty and pipes keep working. Reporting the
    request that stops the run belongs to `base.explain_would_fetch`, on stderr.
    """

    def print(self, *objects: Any, **kwargs: Any) -> None:
        if is_explain():
            return
        super().print(*objects, **kwargs)

    def status(self, status: Any = "", **kwargs: Any) -> Any:
        # A spinner would dirty stdout before the plan is complete — and under
        # --explain there is no wait to animate in the first place.
        if is_explain():
            return nullcontext()
        return _status_with_wait(super().status(status, **kwargs), status)


@contextmanager
def _status_with_wait(live: Any, msg: Any) -> Iterator[Any]:
    """Run a Rich status and show any rate-limit wait inside it.

    The spinner redirects stderr, so the base "\r" countdown would print one line
    per tick. No seconds: a command makes many requests and the count restarts at
    each one, so it would not say how long the command still takes. Cycling dots
    (the reporter ticks every 0.2 s) show the pause is live.
    """
    with live as status:

        def _report(remaining: float | None) -> None:
            if remaining is None:
                status.update(msg)
                return
            dots = "." * (int(time.monotonic() * 2) % 3 + 1)
            status.update(f"{msg} [dim](waiting: rate limit{dots:<3})[/dim]")

        previous = set_wait_reporter(_report)
        try:
            yield status
        finally:
            set_wait_reporter(previous)


console = _OutputConsole()
err_console = Console(stderr=True)

# Global output mode — set by --output in the app callback.
_output_mode: str = "table"


@contextmanager
def _status_ctx(msg: str) -> Iterator[None]:
    """Show a Rich spinner only in table mode; silent otherwise."""
    if _output_mode == "table":
        with console.status(msg):
            yield
    else:
        yield



# Appended to a dataflow's title in search and tree tables. Escaped bracket:
# Rich would read "[file-only]" as a markup tag and drop it.
_FILE_ONLY_MARK = " \\[file-only]"


def _filter_by_grep(df: pl.DataFrame, pattern: str, columns: list[str]) -> pl.DataFrame:
    """Filter a DataFrame to rows where any of `columns` matches the regex.

    Case-insensitive. Exits with a readable message on a malformed pattern
    rather than surfacing a regex traceback to the user.
    """
    try:
        rx = re.compile(pattern, re.IGNORECASE)
    except re.error as e:
        err_console.print(f"[red]Error:[/red] invalid --grep pattern: {rich.markup.escape(str(e))}")
        raise typer.Exit(1)
    mask = [
        any(rx.search(str(row[c] or "")) for c in columns)
        for row in df.iter_rows(named=True)
    ]
    return df.filter(mask)


def _emit(data: object, df: pl.DataFrame | None = None) -> None:
    """Write structured output to stdout based on _output_mode.

    data  — Python list/dict for JSON mode
    df    — Polars DataFrame for CSV mode (falls back to data if None)
    """
    if is_explain():
        # The plan is the output under --explain: stdout stays empty.
        return
    if _output_mode == "json":
        sys.stdout.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    elif _output_mode == "csv":
        if df is not None:
            sys.stdout.write(df.write_csv())
        elif isinstance(data, list) and data:
            # Let Polars handle quoting: hand-rolled joining corrupts any field
            # containing a comma. Values are stringified so a heterogeneous
            # column can never fail schema inference.
            import polars as pl
            keys = list(data[0].keys())
            rows = [
                {k: "" if row.get(k) is None else str(row.get(k)) for k in keys}
                for row in data
            ]
            sys.stdout.write(pl.DataFrame(rows).write_csv())
        else:
            # Nested or scalar payloads have no faithful flat-CSV form: emit
            # JSON as before, but say so rather than doing it silently. An
            # empty list is not formless, just empty — no warning for it.
            if not isinstance(data, list):
                err_console.print(
                    "[yellow]Warning:[/yellow] this command has no CSV form; emitting JSON."
                )
            sys.stdout.write(json.dumps(data, ensure_ascii=False) + "\n")


def _validate_output_suffix(out: Path) -> str:
    suffix = out.suffix.lower()
    if suffix not in (".csv", ".parquet", ".json"):
        err_console.print(
            f"[red]Error:[/red] unsupported output format '{suffix}'. Supported: .csv, .parquet, .json"
        )
        raise typer.Exit(1)
    return suffix


def _csv_text(df: pl.DataFrame) -> pl.DataFrame:
    """Float columns as text for CSV: whole numbers without `.0` (`2676`, not `2676.0`).

    SDMX values are read as Float64, so an integer count would come out as
    `2676.0` and no longer match the provider's CSV.
    """
    import polars as pl

    floats = [c for c, t in df.schema.items() if t in (pl.Float32, pl.Float64)]
    return df.with_columns(
        # Up to 2**53 a whole float is exact and fits Int64; larger ones stay as written.
        pl.when(pl.col(c).is_finite() & (pl.col(c) == pl.col(c).floor()) & (pl.col(c).abs() <= 2**53))
        .then(pl.col(c).cast(pl.Int64, strict=False).cast(pl.Utf8))
        .otherwise(pl.col(c).cast(pl.Utf8))
        .alias(c)
        for c in floats
    )


def _write_output(df: pl.DataFrame, out: Path | None) -> None:
    """Write a frame to stdout (CSV, or JSON under `-o json`), or to a file chosen by its suffix."""
    if is_explain():
        # The plan is the output under --explain: no data, no file.
        return
    if out is None:
        # Data goes to stdout as CSV, or as a JSON array of rows under `-o json`.
        sys.stdout.write(df.write_json() + "\n" if _output_mode == "json" else _csv_text(df).write_csv())
        return
    suffix = _validate_output_suffix(out)
    if suffix == ".parquet":
        df.write_parquet(out)
    elif suffix == ".json":
        df.write_ndjson(out)
    else:
        _csv_text(df).write_csv(out)
    err_console.print(f"[green]Saved:[/green] {out}")


def _load_and_filter(dataset_id: str, filters: dict[str, Any]) -> dict[str, Any]:
    """Load a dataset and apply filters.

    Shared by `get` and `plot` so both reject a bad filter identically.
    `set_filters` raises `ValueError` on an unknown dimension name; the
    caller turns that into a CLI error rather than querying unfiltered.
    """
    from . import load_dataset, set_filters

    with console.status("[dim]Loading dataset...[/dim]"):
        ds: dict[str, Any] = load_dataset(dataset_id)
        if filters:
            ds = set_filters(ds, **filters)
    return ds


def _print_file_only(e: Exception) -> None:
    """Explain a data request on a file-only dataflow, URLs kept on one line.

    Soft wrap: a URL broken across lines cannot be copied or clicked.
    """
    err_console.print(f"[red]Error:[/red] {rich.markup.escape(str(e))}", soft_wrap=True)


def _print_bad_request_hint(dataset_id: str, ds: dict[str, Any] | None) -> None:
    """Explain a 400/404 on a data request without guessing which part is wrong.

    Two things can be off: a filter value that does not exist, or a dimension
    left unfiltered (a legal wildcard slot for most providers, but some reject
    it). Naming the unfiltered dimensions turns the old blanket "check filter
    values" into something the user can act on.
    """
    err_console.print(
        f"[yellow]Hint:[/yellow] check filter values with: "
        f"[cyan]opensdmx constraints {dataset_id}[/cyan]"
    )
    if not ds:
        return
    unfiltered = [d for d, v in ds.get("filters", {}).items() if v in ("", ".")]
    if unfiltered:
        err_console.print(
            f"[yellow]Hint:[/yellow] no filter set on: [bold]{', '.join(unfiltered)}[/bold] "
            f"— those slots are left as wildcards; set them if the provider rejects the query."
        )


_TOO_LARGE_DEFAULT_HINT = (
    "The provider refused the request as too large: set more filters "
    "(fewer codes per dimension) or a shorter period."
)


def _print_too_large_hint() -> None:
    """Explain an HTTP 413 on a data request, with the provider's own advice if declared."""
    from .base import get_provider

    hint = get_provider().get("too_large_hint") or _TOO_LARGE_DEFAULT_HINT
    err_console.print(f"[yellow]Hint:[/yellow] {hint}")


def _fetch_frame(
    ds: dict[str, Any],
    *,
    start_period: str | None = None,
    end_period: str | None = None,
    last_n: int | None = None,
    first_n: int | None = None,
    labels: bool = False,
) -> pl.DataFrame:
    """Fetch observations for a prepared dataset, optionally label-enriched."""
    from . import enrich_with_labels, get_data

    with console.status("[dim]Fetching data...[/dim]"):
        df: pl.DataFrame = get_data(
            ds,
            start_period=start_period,
            end_period=end_period,
            last_n_observations=last_n,
            first_n_observations=first_n,
        )
    if labels:
        with console.status("[dim]Adding labels...[/dim]"):
            df = enrich_with_labels(ds, df)
    return df


def _version_callback(value: bool) -> None:
    if value:
        from importlib.metadata import version
        console.print(version("opensdmx"))
        raise typer.Exit()

_PROVIDER_HELP = "Provider name ('eurostat', 'ecb') or custom base URL. Env: OPENSDMX_PROVIDER"

_EXPLAIN_HELP = (
    "Dry run: print to stderr the provider requests this command would make, cached "
    "steps included, and stop before the first one. Nothing is fetched; stdout stays empty."
)


def _parse_extra_filters(ctx: typer.Context) -> dict[str, Any]:
    """Parse extra --KEY VALUE args from context as dimension filters.

    Supports multiple values per dimension, keeping the first spelling:
      --geo IT --GEO FR  →  {"geo": "IT+FR"}
      --geo IT+FR        →  {"geo": "IT+FR"}
    """
    spelling: dict[str, str] = {}
    accumulated: dict[str, list[str]] = {}
    extra = ctx.args
    i = 0
    while i < len(extra):
        arg = extra[i]
        if arg.startswith("--") and i + 1 < len(extra):
            key = arg[2:]
            first_key = spelling.setdefault(key.upper(), key)
            accumulated.setdefault(first_key, []).append(extra[i + 1])
            i += 2
        else:
            err_console.print(f"[red]Unexpected argument:[/red] {arg}")
            raise typer.Exit(1)
    return {k: "+".join(v) if len(v) > 1 else v[0] for k, v in accumulated.items()}


def _apply_provider(provider: str | None) -> None:
    """Set active provider from CLI option or OPENSDMX_PROVIDER env var."""
    import os

    from .base import resolve_provider

    name = provider or os.environ.get("OPENSDMX_PROVIDER")
    if not name:
        return
    try:
        resolve_provider(name)
    except ValueError as e:
        err_console.print(f"[red]Error:[/red] {rich.markup.escape(str(e))}")
        raise typer.Exit(1)


def _apply_headers(header: list[str] | None) -> None:
    """Parse --header options and set extra HTTP headers."""
    if not header:
        return
    parsed = {}
    for h in header:
        name, value = _parse_header(h)
        parsed[name] = value
    set_extra_headers(parsed)


def _apply_explain(explain: bool) -> None:
    """Switch the run to planning: no request from here on, and no stdout.

    Called by every command that can reach the network. `_startup` resets it, so
    a --explain run cannot leak into the next command in the same process.
    """
    set_explain(explain)


@app.callback(invoke_without_command=True)
def _startup(
    ctx: typer.Context,
    version: bool = typer.Option(False, "--version", "-V", callback=_version_callback, is_eager=True, help="Show version and exit"),
    output: str = typer.Option(
        "table",
        "--output",
        "-o",
        envvar="OPENSDMX_OUTPUT",
        help="Output format: table (default), json, csv",
    ),
) -> None:
    global _output_mode
    # Plan mode is per invocation and this callback runs before every command:
    # reset it so one --explain run cannot leak into the next one.
    set_explain(False)
    if output not in ("table", "json", "csv"):
        # typer 0.27 dropped its click dependency and ships its own
        # ParameterSource, so compare by name: importing click's enum made the
        # CLI unimportable on a fresh install (0.22.0).
        source = ctx.get_parameter_source("output")
        origin = "OPENSDMX_OUTPUT" if getattr(source, "name", "") == "ENVIRONMENT" else "--output"
        err_console.print(f"[red]Error:[/red] invalid {origin} value '{output}'. Choose: table, json, csv")
        raise typer.Exit(1)
    _output_mode = output
    if ctx.invoked_subcommand is None:
        from importlib.metadata import version as _version
        console.print(f"opensdmx {_version('opensdmx')}\n")
        console.print(ctx.get_help())
        raise typer.Exit()


@app.command()
def search(
    ctx: typer.Context,
    keyword: str = typer.Argument(..., help="Keyword to search in dataset titles and IDs"),
    semantic: bool = typer.Option(False, "--semantic", "-s", help="Use semantic search via Ollama embeddings"),
    grep: Optional[str] = typer.Option(None, "--grep", help="Filter results by regex (matches id or title, case-insensitive)"),
    n: int = typer.Option(50, "--n", help="Results per page (default: 50). Combine with --page to paginate."),
    page: int = typer.Option(1, "--page", help="Page number, 1-based (default: 1). Use with --n to paginate. Title shows range e.g. '21-40 of 114'."),
    all_results: bool = typer.Option(False, "--all", help="Show ALL results from cache, ignoring --n and --page."),
    category: Optional[str] = typer.Option(None, "--category", "-c", help="Restrict search to a category (leaf id or dotted path). Provider must support categories. See `opensdmx tree`."),
    explain: bool = typer.Option(False, "--explain", help=_EXPLAIN_HELP),
    provider: Optional[str] = typer.Option(None, "--provider", "-p", help=_PROVIDER_HELP),
) -> None:
    """Search datasets by keyword in the local cache (or semantically with --semantic).

    Matches the dataset title, ID and category name, plus the parent dataflow
    title on ISTAT. Results come from the local cache — fast, no network call.
    Default provider: eurostat. Use --provider to switch.

    With --semantic only --n and --grep apply; --category, --page and --all
    belong to the keyword path and are rejected.

    Use --grep to narrow the results with a regex, e.g. to match whole words
    only and avoid matching longer words that merely start the same way.

    PAGINATION: By default shows 50 results (page 1). Use --page to navigate,
    --n to change page size, or --all to retrieve every match at once.
    The title always shows the current range and total, e.g. '51-100 of 114'.

    OUTPUT: a table by default; `opensdmx -o json search ...` (or -o csv) gives
    one record per dataset, with these fields:

      df_id           dataset id, to pass to info, constraints and get
      df_description  title
      category        category name, empty if none is cached
      parent          title of the dataflow it derives from (ISTAT), empty if
                      absent or already said by the title or the category
      file_only       true: no SDMX data, only files to download (see info);
                      null: the provider does not say
      score           relevance, comparable only within the same search
      last_update     YYYY-MM-DD, when the provider last updated the dataset,
                      not the period covered (ISTAT); empty if not declared
      layout          row and column dimensions of the published table,
                      comma-separated, without time (ISTAT); empty if not declared
      category_path   category with the ones above it, from the top, separated
                      by ' › '; it often says what a repeated title leaves out

    With --semantic only df_id, df_description, file_only and score.

    The table prints 'parent › category › title', plus these marks:

      \\[updated 2024]    same title as another result, updated in another year
      \\[Category] or     same title as another result, different breakdown:
      \\[by DIMENSION]    the category above that names it, or the dimension
      \\[file-only]       see file_only

    JSON and CSV have no marks: when titles repeat, compare parent, last_update,
    category_path and layout.

    Tip: semantic search matches meaning, not exact words. Try synonyms
    or related terms for better results (e.g. "jobless" instead of "unemployment").

    Examples:

      opensdmx search unemployment              # page 1, 50 results ranked by relevance
      opensdmx search unemployment --all        # all 114 results
      opensdmx search unemployment --page 2     # results 21-40
      opensdmx search unemployment --n 5 --page 3   # results 11-15
      opensdmx search --semantic disoccupazione --n 5
      opensdmx search population --provider istat
      opensdmx search comun --provider istat --all --grep "\\bcomuni\\b|comunal"
    """
    _apply_provider(provider)
    _apply_explain(explain)

    if semantic:
        page_source = ctx.get_parameter_source("page")
        page_given = page_source is not None and page_source.name != "DEFAULT"
        unsupported = [
            name
            for name, used in (("--category", category is not None), ("--page", page_given), ("--all", all_results))
            if used
        ]
        if unsupported:
            err_console.print(
                f"[red]Error:[/red] {', '.join(unsupported)} cannot be combined with --semantic.\n"
                "Semantic results are ranked by similarity; only --n and --grep apply."
            )
            raise typer.Exit(1)

        from .embed import semantic_search

        if is_explain():
            # Semantic search asks the local Ollama server, not the provider:
            # there is no request plan to show, and a dry run spends nothing.
            return
        try:
            with _status_ctx("[dim]Semantic search...[/dim]"):
                df = semantic_search(keyword, n=n)
        except FileNotFoundError:
            from .base import _provider_cache_key
            active = _provider_cache_key()
            err_console.print(
                f"[red]Error:[/red] No embeddings index for provider '{active}'.\n"
                f"Build it once:  opensdmx embed --provider {active}"
            )
            raise typer.Exit(1)
        except Exception as e:
            # Escape the message: it names the `[semantic]` extra, and Rich would
            # otherwise read the brackets as markup and drop them from the output.
            err_console.print(f"[red]Error:[/red] {rich.markup.escape(str(e))}")
            print_debug_traceback(err_console)
            raise typer.Exit(1)

        if grep:
            df = _filter_by_grep(df, grep, ["df_id", "df_description"])

        from .discovery import file_only_lookup
        _file_only = file_only_lookup()
        rows = [
            {
                "df_id": r["df_id"],
                "df_description": r["df_description"] or "",
                "file_only": _file_only.get(r["df_id"]),
                "score": round(r["score"], 3),
            }
            for r in df.iter_rows(named=True)
        ]
        if _output_mode != "table":
            import polars as pl
            _emit(rows, df=df.with_columns(
                pl.col("df_id").replace_strict(_file_only, default=None, return_dtype=pl.Boolean).alias("file_only")
            ).select(["df_id", "df_description", "file_only", "score"]))
            return

        table = Table(title=f"Semantic search: {keyword}", show_lines=False)
        table.add_column("df_id", style="cyan", no_wrap=True)
        table.add_column("df_description")
        table.add_column("score", style="dim")
        for r in rows:
            table.add_row(
                r["df_id"], r["df_description"] + _FILE_ONLY_MARK * bool(r["file_only"]), f"{r['score']:.3f}"
            )
        console.print(table)
        return

    in_category: set[str] | None = None
    if category:
        # Before the search: this may download or refresh the category tree, which
        # the search then reads for the category names and paths.
        from .categories import CategoriesNotSupported, filter_by_category
        try:
            cat_df = filter_by_category(category)
        except CategoriesNotSupported as e:
            err_console.print(f"[red]Error:[/red] {rich.markup.escape(str(e))}")
            raise typer.Exit(1)
        if cat_df.is_empty():
            err_console.print(f"[yellow]No dataflow found for category:[/yellow] {category}")
            raise typer.Exit(0)
        in_category = set(cat_df["df_id"])

    from . import search_dataset
    try:
        with _status_ctx("[dim]Searching...[/dim]"):
            df = search_dataset(keyword)
    except Exception as e:
        err_console.print(f"[red]Error:[/red] {rich.markup.escape(str(e))}")
        print_debug_traceback(err_console)
        raise typer.Exit(1)

    if in_category is not None:
        import polars as pl

        df = df.filter(pl.col("df_id").is_in(list(in_category)))

    if grep:
        df = _filter_by_grep(df, grep, ["df_id", "df_description"])

    if df.is_empty():
        msg = f"No datasets found for: {keyword}"
        if category:
            msg += f" (category={category})"
        if grep:
            msg += f" (grep={grep})"
        err_console.print(f"[yellow]{msg}[/yellow]")
        raise typer.Exit(0)

    total = len(df)

    if all_results:
        page_df = df
        title = f"Search: {keyword} ({total})"
    else:
        offset = (page - 1) * n
        if offset >= total:
            err_console.print(f"[yellow]Page {page} out of range.[/yellow] Total results: {total}")
            raise typer.Exit(0)
        page_df = df.slice(offset, n)
        end = min(offset + n, total)
        if total > n:
            title = f"Search: {keyword} ({offset + 1}-{end} of {total})"
        else:
            title = f"Search: {keyword} ({total})"

    # search_dataset returns the catalogue columns, df_file_only included.
    _file_only = (
        dict(zip(page_df["df_id"].to_list(), page_df["df_file_only"].to_list(), strict=True))
        if "df_file_only" in page_df.columns
        else {}
    )

    if _output_mode != "table":
        import polars as pl

        rows = [
            {
                "df_id": r["df_id"],
                "df_description": r["df_description"] or "",
                "category": r.get("cat_primary") or "",
                "parent": r.get("parent_title") or "",
                "file_only": _file_only.get(r["df_id"]),
                "score": round(float(r.get("score", 0.0)), 2),
                "last_update": last_update_date(r.get("df_last_update")),
                "layout": r.get("df_layout") or "",
                "category_path": r.get("cat_full_path") or "",
            }
            for r in page_df.iter_rows(named=True)
        ]
        # Keep the typed frame for CSV: falling back to `rows` would stringify
        # score. The category and parent columns are materialised even when
        # absent, so the schema does not depend on the provider or on whether
        # `opensdmx tree` has been run.
        csv_df = page_df
        for column in ("cat_primary", "parent_title"):
            if column not in csv_df.columns:
                csv_df = csv_df.with_columns(pl.lit("").alias(column))
        csv_df = csv_df.select(
            [
                "df_id",
                "df_description",
                pl.col("cat_primary").fill_null("").alias("category"),
                pl.col("parent_title").fill_null("").alias("parent"),
                pl.col("df_id")
                .replace_strict(_file_only, default=None, return_dtype=pl.Boolean)
                .alias("file_only"),
                pl.col("score").round(2),
                pl.Series("last_update", [r["last_update"] for r in rows], dtype=pl.Utf8),
                pl.Series("layout", [r["layout"] for r in rows], dtype=pl.Utf8),
                pl.Series("category_path", [r["category_path"] for r in rows], dtype=pl.Utf8),
            ]
        )
        _emit(rows, df=csv_df)
        return

    table = Table(title=title, show_lines=False)
    table.add_column("df_id", style="cyan", no_wrap=True)
    table.add_column("df_description")
    table.add_column("score", style="dim")

    def full_title(row: dict[str, Any]) -> str:
        return compose_title(
            compose_title(row["df_description"], row.get("cat_primary")), row.get("parent_title")
        )

    # Over all the results, not the page: the twin may be on another one.
    years = years_telling_apart(
        [
            (r["df_id"], full_title(r), last_update_date(r.get("df_last_update")))
            for r in df.iter_rows(named=True)
        ]
    )
    # Only for the rows the year leaves alike.
    alike = [
        (f"{full_title(r)} {years.get(r['df_id'], '')}", r) for r in df.iter_rows(named=True)
    ]
    layouts = layouts_telling_apart([(r["df_id"], t, r.get("df_layout") or "") for t, r in alike])
    # Where the layout differs, the category above often names the breakdown.
    branches = branches_telling_apart(
        [(r["df_id"], t, r.get("cat_full_path") or "") for t, r in alike if r["df_id"] in layouts]
    )
    for row in page_df.iter_rows(named=True):
        year = years.get(row["df_id"])
        layout = layouts.get(row["df_id"])
        breakdown = branches.get(row["df_id"]) or (f"by {', '.join(layout)}" if layout else "")
        table.add_row(
            row["df_id"],
            full_title(row)
            + (f" \\[updated {year}]" if year else "")
            + (rich.markup.escape(f" [{breakdown}]") if breakdown else "")
            + _FILE_ONLY_MARK * bool(_file_only.get(row["df_id"])),
            f"{float(row['score']):.2f}" if row.get("score") is not None else "",
        )

    console.print(table)


@app.command()
def info(
    dataset_id: str = typer.Argument(..., help="Dataset ID"),
    explain: bool = typer.Option(False, "--explain", help=_EXPLAIN_HELP),
    provider: Optional[str] = typer.Option(None, "--provider", "-p", help=_PROVIDER_HELP),
    header: Optional[list[str]] = typer.Option(None, "--header", help="Extra HTTP header in 'Name: Value' format (repeatable)"),
) -> None:
    """Show metadata and dimensions for a dataset.

    Default provider: eurostat. Use --provider to switch.

    On ISTAT, `Parent` (`parent` in JSON) is the title of the dataflow this one
    derives from. It is shown only when it adds to the title and the category.

    Examples:

      opensdmx info NAMA_10_GDP
      opensdmx info DCIS_POPRES1 --provider istat
    """
    _apply_provider(provider)
    _apply_headers(header)
    _apply_explain(explain)
    from . import dimensions_info, load_dataset
    try:
        with _status_ctx("[dim]Loading dataset...[/dim]"):
            ds = load_dataset(dataset_id)
    except Exception as e:
        err_console.print(f"[red]Error:[/red] {rich.markup.escape(str(e))}")
        print_debug_traceback(err_console)
        raise typer.Exit(1)

    try:
        with _status_ctx("[dim]Loading dimensions...[/dim]"):
            # A file-only dataflow has no dimensions (load_dataset skips its
            # placeholder DSD): nothing to describe, and no request to make.
            dim_df = None if ds.get("file_only") else dimensions_info(ds)
    except Exception as e:
        err_console.print(f"[yellow]Warning:[/yellow] could not fetch dimension info: {rich.markup.escape(str(e))}")
        dim_df = None

    from .base import get_provider as _get_provider
    from .discovery import dataflow_metadata_url
    _provider_cfg = _get_provider()
    _page_url_tpl = _provider_cfg.get("dataflow_page_url")
    _page_url = _page_url_tpl.format(dataflow_id=ds["df_id"]) if _page_url_tpl else None
    _metadata_url: str | None = None
    if _provider_cfg.get("dataflow_metadata_annotation"):
        with _status_ctx("[dim]Loading metadata link...[/dim]"):
            _metadata_url = dataflow_metadata_url(ds["df_id"])

    if _output_mode != "table":
        dims = []
        if dim_df is not None and not dim_df.is_empty():
            dims = [
                {
                    "dimension_id": r["dimension_id"],
                    "position": r["position"],
                    "codelist_id": r["codelist_id"] or None,
                    "description": r.get("description") or None,
                }
                for r in dim_df.iter_rows(named=True)
            ]
        data = {
            "df_id": ds["df_id"],
            "version": ds["version"],
            "df_description": ds["df_description"],
            "category": _category_of(ds["df_id"]),
            "parent": _parent_of(ds["df_id"]),
            "df_structure_id": ds["df_structure_id"],
            "file_only": ds.get("file_only"),
            "attached_files": ds.get("attached_files") or [],
            "dimensions": dims,
        }
        if ds.get("notes"):
            data["notes"] = ds["notes"]
        if _page_url:
            data["page_url"] = _page_url
        if _metadata_url:
            data["metadata_url"] = _metadata_url
        _emit(data)
        return

    meta = (
        f"ID:          {ds['df_id']}\n"
        f"Version:     {ds['version']}\n"
        f"Description: {ds['df_description']}\n"
    )
    _cat = _category_of(ds["df_id"])
    if _cat:
        meta += f"Category:    {_cat}\n"
    _parent = _parent_of(ds["df_id"])
    if _parent:
        meta += f"Parent:      {_parent}\n"
    meta += (
        f"Structure:   {ds['df_structure_id']}"
    )
    if _page_url:
        meta += f"\nPage:        {_page_url}"
    if _metadata_url:
        meta += f"\nMetadata:    {_metadata_url}"
    for note in ds.get("notes") or []:
        meta += f"\nNote:        {note}"
    if ds.get("file_only"):
        meta += "\nData:        file-only, no SDMX data"
        if ds.get("attached_files"):
            meta += ": use the attached files"
        else:
            meta += "\nFiles:       The provider publishes no attached file."
    from .discovery import format_attached_file
    for f in ds.get("attached_files") or []:
        meta += f"\nFiles:       {rich.markup.escape(format_attached_file(f))}"
    console.print(Panel(meta, title="Dataset Info", expand=False))

    if ds.get("file_only"):
        return
    if dim_df is None or dim_df.is_empty():
        console.print("[yellow]No dimensions found.[/yellow]")
        return

    table = Table(title="Dimensions", show_lines=False)
    table.add_column("dimension_id", style="cyan", no_wrap=True)
    table.add_column("position")
    table.add_column("codelist_id")
    table.add_column("description")

    for row in dim_df.iter_rows(named=True):
        table.add_row(
            row["dimension_id"],
            str(row["position"]) if row["position"] is not None else "",
            row["codelist_id"] or "",
            row.get("description") or "",
        )

    console.print(table)


@app.command()
def values(
    dataset_id: str = typer.Argument(..., help="Dataset ID"),
    dim: str = typer.Argument(..., help="Dimension ID (e.g. FREQ)"),
    provider: Optional[str] = typer.Option(None, "--provider", "-p", help=_PROVIDER_HELP),
    grep: Optional[str] = typer.Option(None, "--grep", help="Filter results by regex (matches id or name, case-insensitive)"),
    explain: bool = typer.Option(False, "--explain", help=_EXPLAIN_HELP),
    header: Optional[list[str]] = typer.Option(None, "--header", help="Extra HTTP header in 'Name: Value' format (repeatable)"),
) -> None:
    """Show a dimension's codelist — its definition, not the dataflow's content.

    A codelist is shared across dataflows, so most of its codes are usually
    absent from any single one: `opensdmx constraints DATASET_ID DIM` is the
    command that lists the codes you can actually filter on. When those
    constraints are already cached, the `in_dataflow` column flags each code
    here for free, with no extra request.

    Default provider: eurostat. Use --provider to switch.

    Examples:

      opensdmx values NAMA_10_GDP FREQ
      opensdmx values DCIS_POPRES1 ITTER107 --provider istat
      opensdmx values WEO INDICATOR --provider imf --grep "growth|change"
      opensdmx values DSD_NAMAIN10@DF_TABLE1_EXPENDITURE_GROWTH UNIT_MEASURE --provider oecd --grep "percent"
    """
    _apply_provider(provider)
    _apply_headers(header)
    _apply_explain(explain)

    import polars as pl

    from . import get_dimension_values, load_dataset
    from .db_cache import get_cached_available_constraints
    from .discovery import constrained_codes
    try:
        with _status_ctx("[dim]Loading...[/dim]"):
            ds = load_dataset(dataset_id)
            if ds.get("file_only"):
                raise FileOnlyDataflowError(ds)
            val_df = get_dimension_values(ds, dim)
    except FileOnlyDataflowError as e:
        _print_file_only(e)
        raise typer.Exit(1)
    except Exception as e:
        err_console.print(f"[red]Error:[/red] {rich.markup.escape(str(e))}")
        print_debug_traceback(err_console)
        raise typer.Exit(1)

    if val_df.is_empty():
        err_console.print(f"[yellow]No values found for dimension:[/yellow] {dim}")
        raise typer.Exit(1)

    # Which of these codes exist in the dataflow? Read from the local cache
    # only: a codelist lookup must never start paying for the constraint chain
    # (slow, rate-limited on some providers) it never used before. None means
    # "unknown" — never "no valid codes", since a provider's constraints can
    # omit a dimension entirely.
    present = constrained_codes(get_cached_available_constraints(ds["df_id"]), dim)
    # The column is always there, null when membership is unknown: a CSV schema
    # that gains and loses a column depending on cache state is unusable for
    # whatever consumes it.
    val_df = val_df.with_columns(
        pl.col("id").is_in(list(present)).alias("in_dataflow")
        if present is not None
        else pl.lit(None, dtype=pl.Boolean).alias("in_dataflow")
    )

    # Counted before --grep: the footer reports the dataflow's coverage of the
    # whole codelist, not of whatever subset the user grepped.
    total = len(val_df)
    n_present = int(val_df["in_dataflow"].sum()) if present is not None else 0

    if grep:
        val_df = _filter_by_grep(val_df, grep, ["id", "name"])

    if _output_mode != "table":
        rows = [
            {"id": r["id"] or "", "name": r["name"] or "", "in_dataflow": r.get("in_dataflow")}
            for r in val_df.iter_rows(named=True)
        ]
        _emit(rows, df=val_df)
        return

    table = Table(title=f"{dataset_id} / {dim}", show_lines=False)
    table.add_column("id", style="cyan", no_wrap=True)
    table.add_column("name")
    if present is not None:
        table.add_column("in_dataflow", no_wrap=True)

    for row in val_df.iter_rows(named=True):
        cells = [row["id"] or "", row["name"] or ""]
        if present is not None:
            cells.append("[green]yes[/green]" if row["in_dataflow"] else "[dim]no[/dim]")
        table.add_row(*cells)

    console.print(table)

    if present is not None:
        console.print(
            f"[dim]{n_present} of {total} codes are present in this dataflow "
            f"(cached constraints). Just those:[/dim] "
            f"[cyan]opensdmx constraints {dataset_id} {dim}[/cyan]"
        )
    else:
        console.print(
            "[dim]This is the codelist definition — most codes may be absent from this "
            "dataflow. For the codes actually present:[/dim] "
            f"[cyan]opensdmx constraints {dataset_id} {dim}[/cyan]"
        )


@app.command()
def constraints(
    dataset_id: str = typer.Argument(..., help="Dataset ID"),
    dimension: Optional[str] = typer.Argument(None, help="Dimension ID (optional); if omitted shows all dimensions"),
    provider: Optional[str] = typer.Option(None, "--provider", "-p", help=_PROVIDER_HELP),
    grep: Optional[str] = typer.Option(None, "--grep", help="Filter results by regex (matches id or name, case-insensitive); only applies with DIMENSION"),
    explain: bool = typer.Option(False, "--explain", help=_EXPLAIN_HELP),
    header: Optional[list[str]] = typer.Option(None, "--header", help="Extra HTTP header in 'Name: Value' format (repeatable)"),
) -> None:
    """Show constrained (actually present) values for a dataflow's dimensions.

    Without DIMENSION: shows all dimensions with their count and a short sample.
    With DIMENSION: shows the full list of codes present in the dataflow for that
    dimension, enriched with human-readable labels from the codelist.

    Default provider: eurostat. Use --provider to switch.

    Examples:

      opensdmx constraints NAMA_10_GDP
      opensdmx constraints NAMA_10_GDP FREQ
      opensdmx constraints DCIS_POPRES1 ITTER107 --provider istat
      opensdmx constraints WEO INDICATOR --provider imf --grep "growth|change"
      opensdmx constraints UNE_RT_M AGE --grep "Y25"
      opensdmx constraints DATASET --header "X-Api-Key: abc123"
    """
    _apply_provider(provider)
    _apply_headers(header)
    _apply_explain(explain)

    import polars as pl

    from . import load_dataset
    from .discovery import ConstraintsTimeout, ConstraintsUnavailable, get_available_values, get_dimension_values
    from .db_cache import get_cached_available_constraints

    try:
        with _status_ctx("[dim]Loading dataset...[/dim]"):
            ds = load_dataset(dataset_id)
    except Exception as e:
        err_console.print(f"[red]Error:[/red] {rich.markup.escape(str(e))}")
        print_debug_traceback(err_console)
        raise typer.Exit(1)
    if ds.get("file_only"):
        _print_file_only(FileOnlyDataflowError(ds))
        raise typer.Exit(1)

    provider_cfg = get_provider()
    provider_constraint_timeout = provider_cfg.get("constraint_timeout")
    if provider_constraint_timeout is not None and get_cached_available_constraints(dataset_id) is None:
        import os as _os
        _t = float(_os.environ.get("OPENSDMX_AVAILCONSTRAINT_TIMEOUT", str(provider_constraint_timeout)))
        err_console.print(
            f"[yellow]⚠ {provider_label(provider_cfg)}: first constraints call "
            f"(timeout {_t:.0f} s, no retry). Results cached 7 days on success; on timeout, raise "
            f"OPENSDMX_AVAILCONSTRAINT_TIMEOUT.[/yellow]"
        )

    try:
        with _status_ctx("[dim]Fetching constraints...[/dim]"):
            avail = get_available_values(ds)
    except ConstraintsUnavailable:
        if provider_cfg.get("constraints_supported") is False:
            # The provider publishes no constraints at all: "hidden dataflow" would mislead.
            err_console.print(
                f"[yellow]⚠ {provider_label(provider_cfg)} does not publish constraints, "
                f"so the codes present in [bold]{dataset_id}[/bold] cannot be listed.[/yellow]\n"
                f"Codelists:  opensdmx values {dataset_id} <DIM>\n"
                f"Probe the data:  opensdmx get {dataset_id} ... --last-n 1"
            )
        else:
            err_console.print(
                f"[yellow]⚠ Constraints not available for [bold]{dataset_id}[/bold] "
                f"(dataflow is hidden or not yet public).[/yellow]\n"
                f"Data is still accessible:  opensdmx get {dataset_id} ..."
            )
        raise typer.Exit(0)
    except ConstraintsTimeout as e:
        err_console.print(
            f"[yellow]⚠ Constraints request timed out after {e.timeout:.0f}s for "
            f"[bold]{dataset_id}[/bold].[/yellow]\n"
            f"Both [italic]availableconstraint[/italic] and [italic]serieskeysonly[/italic] "
            f"timed out — the dataset is too large for automatic code discovery.\n"
            f"Try again later, or raise the limit:  "
            f"[cyan]OPENSDMX_AVAILCONSTRAINT_TIMEOUT=60 opensdmx constraints {dataset_id}[/cyan]\n"
            f"Data is still accessible:  opensdmx get {dataset_id} ..."
        )
        raise typer.Exit(0)
    except Exception as e:
        err_console.print(f"[red]Error:[/red] {rich.markup.escape(str(e))}")
        print_debug_traceback(err_console)
        raise typer.Exit(1)

    if not avail:
        err_console.print(
            "[red]Error:[/red] No constrained values returned by the constraint endpoint."
        )
        raise typer.Exit(1)

    constraint_endpoint = provider_cfg.get("constraint_endpoint", "availableconstraint")

    if dimension is None:
        # Summary mode: one row per DSD dimension. Dimensions absent from the
        # constraint response (typical with `contentconstraint`, which omits
        # large dimensions like REF_AREA) get an inline hint pointing the user
        # to `opensdmx values` (the full codelist).
        rows: list[dict[str, Any]] = []
        for dim_id in ds["dimensions"]:
            if dim_id in avail:
                codes = avail[dim_id]["id"].to_list()
                rows.append({
                    "dimension_id": dim_id,
                    "n_values": len(codes),
                    "codes": codes,
                    "source": "constraint",
                })
            else:
                rows.append({
                    "dimension_id": dim_id,
                    "n_values": None,
                    "codes": [],
                    "source": "missing",
                    "hint": f"opensdmx values {dataset_id} {dim_id}",
                })

        if _output_mode != "table":
            data = {
                r["dimension_id"]: {k: v for k, v in r.items() if k != "dimension_id"}
                for r in rows
            }
            _emit(data)
            return

        table = Table(title=f"Constraints: {dataset_id}", show_lines=False)
        table.add_column("dimension_id", style="cyan", no_wrap=True)
        table.add_column("n_values", justify="right")
        table.add_column("sample")

        for r in rows:
            if r["source"] == "constraint":
                table.add_row(
                    r["dimension_id"],
                    str(r["n_values"]),
                    ", ".join(r["codes"][:3]),
                )
            else:
                table.add_row(
                    r["dimension_id"],
                    "–",
                    f"[dim]not in {constraint_endpoint} — use: [cyan]{r['hint']}[/cyan][/dim]",
                )

        console.print(table)
        console.print("[dim]Tip: use --output json for the full list of values.[/dim]")
        return

    # Single-dimension mode
    valid_dims = list(ds["dimensions"].keys())
    dim_upper = {d.upper(): d for d in valid_dims}
    actual_dim = dim_upper.get(dimension.upper())
    if actual_dim is None:
        err_console.print(
            f"[red]Error:[/red] Dimension '{dimension}' not found.\n"
            f"Valid dimensions: {', '.join(valid_dims)}"
        )
        raise typer.Exit(1)

    if actual_dim not in avail:
        if _output_mode != "table":
            # Same shape as a missing dim in summary mode, so stdout stays
            # parseable instead of being empty on exit 0.
            missing = {
                "dimension_id": actual_dim,
                "n_values": None,
                "codes": [],
                "source": "missing",
                "hint": f"opensdmx values {dataset_id} {actual_dim}",
            }
            _emit(missing, pl.DataFrame([missing]).drop("codes"))
            return
        err_console.print(
            f"[yellow]Dimension {actual_dim} is not exposed by {constraint_endpoint}.[/yellow]\n"
            f"Fetch the full codelist instead:  "
            f"[cyan]opensdmx values {dataset_id} {actual_dim}[/cyan]"
        )
        raise typer.Exit(0)

    constrained_codes = avail[actual_dim]["id"].to_list()

    try:
        with _status_ctx("[dim]Fetching labels...[/dim]"):
            labels_df = get_dimension_values(ds, actual_dim)
    except (httpx.HTTPError, OSError, ValueError):  # labels are optional, fall back to empty
        labels_df = pl.DataFrame({"id": [], "name": []}, schema={"id": pl.Utf8, "name": pl.Utf8})

    constrained_df = pl.DataFrame({"id": constrained_codes})
    if not labels_df.is_empty():
        result_df = constrained_df.join(labels_df, on="id", how="left")
        result_df = result_df.with_columns(pl.col("name").fill_null(""))
    else:
        result_df = constrained_df.with_columns(pl.lit("").alias("name"))

    if grep:
        result_df = _filter_by_grep(result_df, grep, ["id", "name"])

    if _output_mode != "table":
        rows = [{"id": r["id"] or "", "name": r["name"] or ""} for r in result_df.iter_rows(named=True)]
        _emit(rows, df=result_df)
        return

    table = Table(title=f"{dataset_id} / {actual_dim} (constrained)", show_lines=False)
    table.add_column("id", style="cyan", no_wrap=True)
    table.add_column("name")

    for row in result_df.iter_rows(named=True):
        table.add_row(row["id"] or "", row["name"] or "—")

    console.print(table)


@app.command()
def embed(
    provider: Optional[str] = typer.Option(None, "--provider", "-p", help=_PROVIDER_HELP),
) -> None:
    """Build semantic embeddings cache for the dataset catalog.

    Default provider: eurostat. Use --provider to switch.

    Examples:

      opensdmx embed
      opensdmx embed --provider istat
    """
    _apply_provider(provider)
    from .embed import build_embeddings
    try:
        build_embeddings(progress=True)
    except Exception as e:
        # Escape the message: it names the `[semantic]` extra, and Rich would
        # otherwise read the brackets as markup and drop them from the output.
        err_console.print(f"[red]Error:[/red] {rich.markup.escape(str(e))}")
        print_debug_traceback(err_console)
        raise typer.Exit(1)


@app.command()
def providers() -> None:
    """List built-in SDMX providers (alias, name, description).

    These are curated examples — opensdmx works with any SDMX 2.1 REST endpoint.
    Use --provider <URL> to connect to any provider not listed here.

    The `coverage` column is the share of the provider's dataflow catalog that
    has a category assigned: below 100% the thematic `tree` cannot reach every
    dataflow and a `search` fallback is still worth running. It is read from
    the local cache only, never fetched — `?` means nothing is cached yet for
    that provider, `-` that the provider has no category tree at all.

    Some providers need credentials (tuik: TUIK_CLIENT_ID and
    TUIK_CLIENT_SECRET in the environment): see `opensdmx --help`.

    Examples:

      opensdmx providers
      opensdmx search unemployment --provider ecb
    """
    from .base import PROVIDERS
    from .categories import provider_coverage

    def _cap(cfg: dict[str, Any], key: str) -> str:
        val = cfg.get(key)
        if val is True:
            return "[green]✓[/green]"
        if val is False:
            return "[red]✗[/red]"
        return "[dim]?[/dim]"

    def _coverage(alias: str, cfg: dict[str, Any]) -> float | None:
        # Only tree-supporting providers have a categorisation to be
        # incomplete; others get no coverage concept at all.
        if not cfg.get("categories_supported"):
            return None
        return provider_coverage(alias)

    def _coverage_cell(alias: str, cfg: dict[str, Any]) -> str:
        if not cfg.get("categories_supported"):
            return "-"
        pct = provider_coverage(alias)
        if pct is None:
            return "[dim]?[/dim]"
        # Round down: 99.9% must not read as 100%, or the column would hide
        # exactly the near-complete tree it exists to warn about.
        return f"{math.floor(pct)}%"

    if _output_mode != "table":
        data = [
            {
                "alias": alias,
                "name": cfg.get("name", ""),
                "description": cfg.get("description", ""),
                "agency_id": cfg.get("agency_id", ""),
                "constraints_supported": cfg.get("constraints_supported"),
                "last_n_supported": cfg.get("last_n_supported"),
                "categories_supported": cfg.get("categories_supported"),
                "coverage": _coverage(alias, cfg),
            }
            for alias, cfg in PROVIDERS.items()
        ]
        _emit(data)
        return

    console.print(
        "\n[dim]The providers below are curated examples. "
        "opensdmx works with any SDMX 2.1 REST endpoint — "
        "use [/dim][cyan]--provider <URL>[/cyan][dim] to connect to any unlisted provider.[/dim]\n"
    )

    table = Table(show_lines=True)
    table.add_column("alias", style="cyan", no_wrap=True)
    table.add_column("name", no_wrap=True)
    table.add_column("description")
    table.add_column("agency", style="dim", no_wrap=True)
    table.add_column("constraints", justify="center", no_wrap=True)
    table.add_column("last_n", justify="center", no_wrap=True)
    table.add_column("categories", justify="center", no_wrap=True)
    table.add_column("coverage", justify="center", no_wrap=True)

    for alias, cfg in PROVIDERS.items():
        table.add_row(
            alias,
            cfg.get("name", ""),
            cfg.get("description", ""),
            cfg.get("agency_id", ""),
            _cap(cfg, "constraints_supported"),
            _cap(cfg, "last_n_supported"),
            _cap(cfg, "categories_supported"),
            _coverage_cell(alias, cfg),
        )

    console.print(table)


def _human_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} GB"


def _human_age(seconds: float | None) -> str:
    if seconds is None:
        return "-"
    if seconds < 60:
        return f"{seconds:.0f}s"
    if seconds < 3600:
        return f"{seconds / 60:.0f}m"
    if seconds < 86400:
        return f"{seconds / 3600:.1f}h"
    return f"{seconds / 86400:.1f}d"


@app.command()
def cache(
    provider: Optional[str] = typer.Option(None, "--provider", "-p", help=_PROVIDER_HELP),
) -> None:
    """Show local cache usage: size, per-table freshness and TTLs.

    Reads the local cache only, never the network. `fresh` rows are what a
    read would serve as a cache hit right now (within the table's TTL);
    `expired` rows are past it and would trigger a re-fetch. The cache is
    namespaced per provider, so use --provider to inspect another one.

    Examples:

      opensdmx cache
      opensdmx --output json cache --provider istat
      opensdmx --output csv cache    # one row per SQLite table
    """
    _apply_provider(provider)
    from .base import get_cache_dir, provider_label, get_provider
    from .cache_config import (
        CONSTRAINTS_CACHE_TTL,
        DATAFLOWS_CACHE_TTL,
        CATEGORIES_CACHE_TTL,
        METADATA_CACHE_TTL,
    )
    from .db_cache import cache_stats

    stats = cache_stats()
    cache_dir = get_cache_dir()

    files: list[dict[str, Any]] = []
    if cache_dir.exists():
        for p in sorted(cache_dir.iterdir()):
            if p.is_file():
                st = p.stat()
                files.append(
                    {
                        "file": p.name,
                        "size_bytes": st.st_size,
                        "age_s": time.time() - st.st_mtime,
                    }
                )
    total_size = sum(f["size_bytes"] for f in files)

    data = {
        "provider": provider_label(get_provider()),
        "cache_dir": str(cache_dir),
        "total_size_bytes": total_size,
        "db_size_bytes": stats["db_size_bytes"],
        "ttl": {
            "dataflows_s": DATAFLOWS_CACHE_TTL,
            "metadata_s": METADATA_CACHE_TTL,
            "constraints_s": CONSTRAINTS_CACHE_TTL,
            "categories_s": CATEGORIES_CACHE_TTL,
        },
        "tables": stats["tables"],
        "files": files,
    }

    if _output_mode != "table":
        # CSV has no form for the nested payload: one row per SQLite table.
        import polars as pl
        _emit(data, df=pl.DataFrame(stats["tables"]) if _output_mode == "csv" else None)
        return

    console.print(
        f"\n[bold]Cache[/bold] for [cyan]{data['provider']}[/cyan] — "
        f"[dim]{cache_dir}[/dim] ({_human_size(total_size)} total)\n"
    )

    table = Table(title="SQLite tables (cache.db)", show_lines=False)
    table.add_column("table", style="cyan", no_wrap=True)
    table.add_column("rows", justify="right")
    table.add_column("fresh (hits)", justify="right", style="green")
    table.add_column("expired", justify="right", style="red")
    table.add_column("ttl", justify="right", style="dim")
    table.add_column("oldest", justify="right", style="dim")
    table.add_column("newest", justify="right", style="dim")
    for t in stats["tables"]:
        ttl = "never" if t["ttl_s"] is None else _human_age(t["ttl_s"])
        table.add_row(
            t["table"],
            str(t["rows"]),
            str(t["fresh"]),
            str(t["expired"]),
            ttl,
            _human_age(t["oldest_age_s"]),
            _human_age(t["newest_age_s"]),
        )
    console.print(table)

    if files:
        ftable = Table(title="Files in cache dir", show_lines=False)
        ftable.add_column("file", style="cyan", no_wrap=True)
        ftable.add_column("size", justify="right")
        ftable.add_column("age", justify="right", style="dim")
        for f in files:
            ftable.add_row(f["file"], _human_size(f["size_bytes"]), _human_age(f["age_s"]))
        console.print(ftable)

    console.print(
        f"\n[dim]TTLs — dataflows: {_human_age(DATAFLOWS_CACHE_TTL)}, "
        f"metadata (dims/codelists): {_human_age(METADATA_CACHE_TTL)}, "
        f"constraints: {_human_age(CONSTRAINTS_CACHE_TTL)}, "
        f"categories: {_human_age(CATEGORIES_CACHE_TTL)} "
        "(override with OPENSDMX_*_CACHE_TTL env vars)[/dim]"
    )


@app.command()
def which(
    query: Optional[str] = typer.Argument(None, help="Capability to look up (omit to list all)."),
    limit: int = typer.Option(3, help="Maximum matches to return."),
) -> None:
    """Find the command that implements a capability.

    Resolves a natural-language query to the best matching command(s)
    from the curated capability index. Exit code 2 when no confident
    match is found (agent-friendly).

    Examples:

      opensdmx which
      opensdmx which "visualize time series"
      opensdmx which "find dataset" --limit 1
    """
    from .which import rank_which

    matches = rank_which(query or "", limit)

    if query and not matches:
        err_console.print(
            f"No match for {query!r}; run 'opensdmx --help' for all commands"
        )
        raise typer.Exit(2)

    data = [
        {
            "command": m["entry"]["command"],
            "score": m["score"],
            "description": m["entry"]["description"],
            "group": m["entry"].get("group", ""),
        }
        for m in matches
    ]

    if _output_mode != "table":
        _emit(data)
        return

    table = Table(show_lines=False)
    table.add_column("command", style="cyan", no_wrap=True)
    table.add_column("group", style="dim", no_wrap=True)
    table.add_column("description")
    for row in data:
        table.add_row(row["command"], row["group"], row["description"])
    console.print(table)

    if not query:
        console.print(
            "\n[dim]Pass a query to filter: [/dim][cyan]opensdmx which \"<capability>\"[/cyan]"
        )


def _render_tree_block(
    rows: pl.DataFrame,
    root_label: str,
    root_id: str,
    render_root: str,
    df_by_path: dict[str, list[dict[str, Any]]],
) -> None:
    """Print one ASCII category tree rooted at render_root ("" = whole scheme)."""
    console.print(f"[bold]{root_label}[/bold] [dim]({root_id})[/dim]")

    children: dict[str, list[dict[str, Any]]] = {}
    for r in rows.iter_rows(named=True):
        if render_root and r["cat_path"] == render_root:
            continue
        children.setdefault(r["parent_path"] or "", []).append(r)
    for kids in children.values():
        kids.sort(key=lambda x: x["cat_name"] or x["cat_id"])

    def render(parent_path: str, prefix: str) -> None:
        cats = children.get(parent_path, [])
        dfs = df_by_path.get(parent_path, [])
        total = len(cats) + len(dfs)
        for i, node in enumerate(cats):
            last = (i == total - 1)
            branch = "└── " if last else "├── "
            count_str = f" [dim]({node['n_df']} df)[/dim]" if node["n_df"] else ""
            label = node["cat_name"] or node["cat_id"]
            desc = node.get("cat_description") or ""
            desc_str = f" [dim italic]— {desc}[/dim italic]" if desc and desc != label else ""
            console.print(
                f"{prefix}{branch}{label} [dim]\\[cat:{node['cat_id']}][/dim]{count_str}{desc_str}"
            )
            next_prefix = prefix + ("    " if last else "│   ")
            render(node["cat_path"], next_prefix)
        for j, d in enumerate(dfs):
            last = (len(cats) + j) == total - 1
            branch = "└── " if last else "├── "
            label = d["df_description"] or d["df_id"]
            mark = _FILE_ONLY_MARK * bool(d.get("file_only"))
            console.print(f"{prefix}{branch}{label}{mark} [dim]\\[df:{d['df_id']}][/dim]")

    render(render_root, "")


def _category_rows(rows: pl.DataFrame) -> list[dict[str, Any]]:
    """Flatten category rows for json/csv output."""
    return [
        {
            "scheme_id": r["scheme_id"],
            "cat_id": r["cat_id"],
            "cat_path": r["cat_path"],
            "cat_name": r["cat_name"] or "",
            "cat_description": r.get("cat_description") or "",
            "parent_path": r["parent_path"] or "",
            "depth": int(r["depth"]),
            "n_df": int(r["n_df"]),
        }
        for r in rows.iter_rows(named=True)
    ]


@app.command()
def tree(
    scheme: Optional[str] = typer.Option(None, "--scheme", "-s", help="Render the tree for a specific scheme_id. If omitted, lists all schemes with dataflow counts."),
    category: Optional[str] = typer.Option(None, "--category", "-c", help="Restrict tree to the subtree rooted at this category ID (requires --scheme)."),
    depth: Optional[int] = typer.Option(None, "--depth", "-d", help="Levels to show below the current root (default: 1 without --scheme, unlimited with it)."),
    show_dataflows: bool = typer.Option(False, "--show-dataflows", "-l", help="Inline dataflow leaves under each category (requires --scheme; prefixed [df:ID])."),
    explain: bool = typer.Option(False, "--explain", help=_EXPLAIN_HELP),
    provider: Optional[str] = typer.Option(None, "--provider", "-p", help=_PROVIDER_HELP),
    header: Optional[list[str]] = typer.Option(None, "--header", help="Extra HTTP header in 'Name: Value' format (repeatable)"),
) -> None:
    """Browse the thematic tree of dataflows (categoryscheme + categorisation).

    The provider is the root of the tree and the scheme list is level 1, so
    --depth N always means "N levels below the current root".

    Without --scheme: --depth 1 (the default) lists all schemes with their
    dataflow counts; --depth 2 or more adds their categories, one tree per
    scheme. --category and --show-dataflows are scheme-scoped and require
    --scheme.
    With --scheme: renders an ASCII tree of that scheme's categories.
    With --scheme and --category: renders only the subtree under that category.
    With --show-dataflows: each category's dataflows appear inline as leaves
    ([df:ID] prefix); otherwise only categories are rendered.

    Not all providers expose categories. Use `opensdmx providers` to check the
    listed ones; a custom `--provider <URL>` is probed live, since nothing is
    declared about it.
    In table mode output is an ASCII tree; in -o json|csv a flat table.

    Examples:

      opensdmx tree --provider istat
      opensdmx tree --depth 2 --provider istat
      opensdmx tree --scheme Z1000AGR --provider istat
      opensdmx tree --scheme Z0400PRI --category PRI_HARCONEU --provider istat
      opensdmx tree --scheme Z1000AGR --depth 2 --provider istat
      opensdmx tree --scheme t_economy --provider eurostat
      opensdmx tree --scheme Z0400PRI --category DCSP_NIC1B2015 --show-dataflows --provider istat
    """
    _apply_provider(provider)
    _apply_headers(header)
    _apply_explain(explain)

    from .categories import CategoriesNotSupported, load_categories

    try:
        with _status_ctx("[dim]Loading category tree...[/dim]"):
            categories_df, categorisation_df = load_categories()
    except CategoriesNotSupported as e:
        err_console.print(f"[red]Error:[/red] {rich.markup.escape(str(e))}")
        raise typer.Exit(1)

    if categories_df.is_empty():
        err_console.print("[yellow]No categories returned by the provider.[/yellow]")
        raise typer.Exit(0)

    import polars as pl

    df_counts = (
        categorisation_df.group_by(["scheme_id", "cat_path"])
        .agg(pl.col("df_id").n_unique().alias("n_df"))
    )

    if scheme is None:
        if category is not None or show_dataflows:
            bad = "--category" if category is not None else "--show-dataflows"
            err_console.print(
                f"[red]Error:[/red] {bad} requires --scheme.\n"
                "Run [cyan]opensdmx tree[/cyan] to list the schemes, then pick one."
            )
            raise typer.Exit(1)

        if depth is not None and depth >= 2:
            # The provider is the root of the tree and the scheme list is level 1,
            # so top-level categories (absolute depth 1) sit at depth 2.
            all_rows = (
                categories_df.filter(pl.col("depth") <= depth - 1)
                .join(df_counts, on=["scheme_id", "cat_path"], how="left")
                .with_columns(pl.col("n_df").fill_null(0))
            )
            if _output_mode != "table":
                _emit(_category_rows(all_rows), df=all_rows)
                return
            for i, scheme_id in enumerate(sorted(all_rows["scheme_id"].unique().to_list())):
                if i:
                    console.print()
                rows_s = all_rows.filter(pl.col("scheme_id") == scheme_id)
                _render_tree_block(
                    rows_s,
                    rows_s.select("scheme_name").row(0)[0] or scheme_id,
                    scheme_id,
                    "",
                    {},
                )
            return

        scheme_counts = (
            categorisation_df.group_by("scheme_id")
            .agg(pl.col("df_id").n_unique().alias("n_df"))
        )
        schemes = (
            categories_df.select(["scheme_id", "scheme_name"])
            .unique()
            .join(scheme_counts, on="scheme_id", how="left")
            .with_columns(pl.col("n_df").fill_null(0))
            .sort("scheme_id")
        )

        if _output_mode != "table":
            rows = [
                {"scheme_id": r["scheme_id"], "scheme_name": r["scheme_name"] or "", "n_df": int(r["n_df"])}
                for r in schemes.iter_rows(named=True)
            ]
            _emit(rows, df=schemes)
            return

        table = Table(title="Category schemes", show_lines=False)
        table.add_column("scheme_id", style="cyan", no_wrap=True)
        table.add_column("scheme_name")
        table.add_column("n_df", justify="right")
        for r in schemes.iter_rows(named=True):
            table.add_row(r["scheme_id"], r["scheme_name"] or "", str(r["n_df"]))
        console.print(table)
        return

    scheme_rows = categories_df.filter(pl.col("scheme_id") == scheme)
    if scheme_rows.is_empty():
        cat_match = categories_df.filter(pl.col("cat_id") == scheme)
        if not cat_match.is_empty():
            parent_scheme = cat_match.row(0, named=True)["scheme_id"]
            err_console.print(
                f"[yellow]'{scheme}' is a category, not a scheme.[/yellow]\n"
                f"Use: [cyan]opensdmx tree --scheme {parent_scheme} --category {scheme}[/cyan]"
            )
        else:
            err_console.print(f"[red]Error:[/red] scheme not found: {scheme}")
        raise typer.Exit(1)

    if category is not None:
        cat_match = scheme_rows.filter(pl.col("cat_id") == category)
        if cat_match.is_empty():
            df_in_scheme = categorisation_df.filter(
                (pl.col("df_id") == category) & (pl.col("scheme_id") == scheme)
            )
            df_any = categorisation_df.filter(pl.col("df_id") == category)
            if not df_in_scheme.is_empty():
                parent_path = df_in_scheme.row(0, named=True)["cat_path"] or ""
                parent_cat = parent_path.split(".")[-1] if parent_path else ""
                msg = (
                    f"[yellow]\\[df:{category}] is a dataflow, not a category.[/yellow]\n"
                    f"To inspect the dataflow use: [cyan]opensdmx info {category}[/cyan]"
                )
                if parent_cat:
                    msg += (
                        f"\nTo list sibling dataflows in its category use: "
                        f"[cyan]opensdmx search \"\" --category {parent_cat}[/cyan]"
                        f"\nTo browse its parent subtree use: "
                        f"[cyan]opensdmx tree --scheme {scheme} --category {parent_cat}[/cyan]"
                    )
                err_console.print(msg)
            elif not df_any.is_empty():
                first = df_any.row(0, named=True)
                sugg_scheme = first["scheme_id"]
                sugg_parent = (first["cat_path"] or "").split(".")[-1]
                err_console.print(
                    f"[yellow]\\[df:{category}] is a dataflow, and it is not categorised under scheme '{scheme}'.[/yellow]\n"
                    f"It lives under scheme '{sugg_scheme}' instead. Try:\n"
                    f"  [cyan]opensdmx info {category}[/cyan]\n"
                    f"  [cyan]opensdmx tree --scheme {sugg_scheme} --category {sugg_parent}[/cyan]"
                )
            else:
                err_console.print(f"[red]Error:[/red] \\[cat:{category}] not found in scheme '{scheme}'")
            raise typer.Exit(1)
        cat_row = cat_match.row(0, named=True)
        cat_path = cat_row["cat_path"]
        scheme_rows = scheme_rows.filter(
            (pl.col("cat_path") == cat_path) | pl.col("cat_path").str.starts_with(cat_path + ".")
        )
        cat_depth = int(cat_row["depth"])
    else:
        cat_depth = 0

    if depth is not None:
        scheme_rows = scheme_rows.filter(pl.col("depth") <= cat_depth + depth)

    scheme_rows = scheme_rows.join(df_counts, on=["scheme_id", "cat_path"], how="left").with_columns(
        pl.col("n_df").fill_null(0)
    )

    if _output_mode != "table":
        if show_dataflows:
            err_console.print(
                "[yellow]--show-dataflows is only applied in table mode; "
                "JSON/CSV output shows categories only.[/yellow]"
            )
        rows = [
            {
                "scheme_id": r["scheme_id"],
                "cat_id": r["cat_id"],
                "cat_path": r["cat_path"],
                "cat_name": r["cat_name"] or "",
                "cat_description": r.get("cat_description") or "",
                "parent_path": r["parent_path"] or "",
                "depth": int(r["depth"]),
                "n_df": int(r["n_df"]),
            }
            for r in scheme_rows.iter_rows(named=True)
        ]
        _emit(rows, df=scheme_rows)
        return

    if scheme_rows.is_empty():
        hint = f", depth {depth}" if depth is not None else ""
        cat_bit = f", category '{category}'" if category else ""
        err_console.print(
            f"[yellow]Empty subtree for scheme '{scheme}'{cat_bit}{hint}.[/yellow]"
        )
        raise typer.Exit(0)

    df_by_path: dict[str, list[dict[str, Any]]] = {}
    if show_dataflows:
        from .discovery import RECOVERABLE_ERRORS, all_available

        rendered_paths = set(scheme_rows["cat_path"].to_list())
        cz = categorisation_df.filter(
            (pl.col("scheme_id") == scheme)
            & pl.col("cat_path").is_in(list(rendered_paths))
        )
        try:
            meta = all_available()
            if "df_file_only" not in meta.columns:
                meta = meta.with_columns(pl.lit(None, dtype=pl.Boolean).alias("df_file_only"))
            meta = meta.select(["df_id", "df_description", "df_file_only"])
            joined = cz.join(meta, on="df_id", how="left")
        except RECOVERABLE_ERRORS as e:
            err_console.print(
                "[yellow]Warning:[/yellow] dataflow catalog unavailable, "
                f"descriptions left blank: {rich.markup.escape(str(e))}"
            )
            joined = cz.with_columns(
                pl.lit(None).alias("df_description"), pl.lit(None).alias("df_file_only")
            )
        for r in joined.iter_rows(named=True):
            df_by_path.setdefault(r["cat_path"], []).append(
                {
                    "df_id": r["df_id"],
                    "df_description": r.get("df_description") or "",
                    "file_only": r.get("df_file_only"),
                }
            )
        for lst in df_by_path.values():
            lst.sort(key=lambda x: x["df_description"] or x["df_id"])
        total_df = sum(len(v) for v in df_by_path.values())
        if total_df > 200:
            err_console.print(
                f"[yellow]Large output: {total_df} dataflows. "
                f"Use --category to narrow down, or pipe through | less.[/yellow]"
            )

    scheme_name = scheme_rows.select("scheme_name").row(0)[0] or scheme
    if category is not None:
        cat_root = scheme_rows.filter(pl.col("cat_id") == category).row(0, named=True)
        _render_tree_block(
            scheme_rows,
            cat_root["cat_name"] or category,
            category,
            cat_root["cat_path"],
            df_by_path,
        )
    else:
        _render_tree_block(scheme_rows, scheme_name, scheme, "", df_by_path)


@app.command()
def siblings(
    dataset_id: str = typer.Argument(..., help="Dataflow ID to locate in the thematic tree"),
    explain: bool = typer.Option(False, "--explain", help=_EXPLAIN_HELP),
    provider: Optional[str] = typer.Option(None, "--provider", "-p", help=_PROVIDER_HELP),
) -> None:
    """Show dataflow siblings — other dataflows in the same category.

    Given a dataflow ID, look up its categories and list all dataflows
    sharing each category. Useful to discover related datasets that a pure
    text search would miss (e.g. "Fertilizzanti" contains 7 dataflow variants
    but only 1 contains the word "agricoltura" in its description).

    A dataflow can belong to multiple categories: one group per membership.

    Examples:

      opensdmx siblings 104_466_DF_DCSP_FERTILIZZANTI_2 --provider istat
      opensdmx siblings NAMA_10_GDP --provider eurostat
    """
    _apply_provider(provider)
    _apply_explain(explain)

    from .categories import CategoriesNotSupported, siblings_of
    from .discovery import RECOVERABLE_ERRORS, all_available, resolve_dataflow

    # Load the catalog once and share it between resolution and the description
    # table: `siblings_of` reads it again otherwise, and a plan would name the
    # same request twice.
    try:
        dataflows = all_available()
    except RECOVERABLE_ERRORS as e:
        # Catalog outage: carry on with the raw ID and an empty descriptions
        # table, so neither resolution nor siblings_of retry the load.
        err_console.print(
            "[yellow]Warning:[/yellow] dataflow catalog unavailable, "
            f"using the ID as given: {rich.markup.escape(str(e))}"
        )

        import polars as pl

        dataflows = pl.DataFrame(
            schema={"df_id": pl.Utf8, "df_description": pl.Utf8}
        )
        canonical_id = dataset_id.upper()
    else:
        # Resolve against the dataflow catalog only — deliberately not load_dataset,
        # which fetches the datastructure for dimensions this command never uses.
        # The lookup is best-effort: it exists to tell "ID doesn't exist" apart from
        # "exists but not categorized", not to gate the command. `siblings_of` is
        # already case-insensitive and degrades to blank descriptions when the
        # dataflow table is unavailable, so a catalog outage must not turn a lookup
        # the cached category tree can answer into an error.
        try:
            canonical_id = resolve_dataflow(dataset_id, _dataflows=dataflows)["df_id"]
        except RECOVERABLE_ERRORS as e:
            # The hidden-id fallback reloaded and failed: same raw-ID path.
            # Before `ValueError`: a malformed JSON reply is a ValueError too,
            # and must not read as "ID not found".
            err_console.print(
                "[yellow]Warning:[/yellow] dataflow catalog reload failed, "
                f"using the ID as given: {rich.markup.escape(str(e))}"
            )
            canonical_id = dataset_id.upper()
        except ValueError as e:
            # Catalog loaded and the ID is genuinely absent: the standard error.
            err_console.print(f"[red]Error:[/red] {rich.markup.escape(str(e))}")
            raise typer.Exit(1)
    try:
        with _status_ctx("[dim]Loading category tree...[/dim]"):
            groups = siblings_of(canonical_id, dataflows=dataflows)
    except CategoriesNotSupported as e:
        err_console.print(f"[red]Error:[/red] {rich.markup.escape(str(e))}")
        raise typer.Exit(1)

    if not groups:
        err_console.print(
            f"[yellow]Dataflow {canonical_id} is not categorized in the thematic tree.[/yellow]"
        )
        raise typer.Exit(1)

    if _output_mode != "table":
        _emit(groups)
        return

    for g in groups:
        header = f"{g['scheme_name']} > {g['cat_name'] or g['cat_path']}"
        subtitle = f"scheme={g['scheme_id']}  cat_path={g['cat_path']}  siblings={len(g['siblings'])}"
        console.print(f"\n[bold]{header}[/bold]  [dim]({subtitle})[/dim]")
        table = Table(show_lines=False)
        table.add_column("", style="green", no_wrap=True)
        table.add_column("df_id", style="cyan", no_wrap=True)
        table.add_column("df_description")
        for s in g["siblings"]:
            marker = "→" if s["is_target"] else ""
            table.add_row(marker, s["df_id"], s["df_description"])
        console.print(table)


_LARGE_DATASET_THRESHOLD = 5000


@app.command(context_settings={"allow_extra_args": True, "ignore_unknown_options": True})
def get(
    ctx: typer.Context,
    dataset_id: str = typer.Argument(..., help="Dataset ID"),
    out: Optional[Path] = typer.Option(None, "--out", help="Output file (.csv/.parquet/.json)"),
    query_file: Optional[Path] = typer.Option(None, "--query-file", help="Save query as YAML file for later reuse"),
    start_period: Optional[str] = typer.Option(None, "--start-period", help="Start period (e.g. 2020, 2020-Q1, 2020-01)"),
    end_period: Optional[str] = typer.Option(None, "--end-period", help="End period (e.g. 2023, 2023-Q4, 2023-12)"),
    last_n: Optional[int] = typer.Option(None, "--last-n", help="Return only last N observations per series"),
    first_n: Optional[int] = typer.Option(None, "--first-n", help="Return only first N observations per series"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Download all series in a single wildcard bulk request, skipping the confirmation prompt"),
    labels: bool = typer.Option(False, "--labels", help="Append a '<DIM>_label' column with the human-readable name for each dimension code"),
    explain: bool = typer.Option(False, "--explain", help=_EXPLAIN_HELP),
    provider: Optional[str] = typer.Option(None, "--provider", "-p", help=_PROVIDER_HELP),
    header: Optional[list[str]] = typer.Option(None, "--header", help="Extra HTTP header in 'Name: Value' format (repeatable)"),
) -> None:
    """Get data for a dataset. Extra --DIM VALUE pairs are used as filters.

    Default provider: eurostat. Use --provider to switch.

    Examples:

      opensdmx get NAMA_10_GDP
      opensdmx get NAMA_10_GDP --FREQ A --GEO IT --out data.csv
      opensdmx get NAMA_10_GDP --start-period 2010 --end-period 2023 --out data.parquet
      opensdmx get DCIS_POPRES1 --ITTER107 IT --provider istat
      opensdmx get TIPSUN20 --sex T --age Y15-74 --out data.csv --query-file unemployment.yaml
      opensdmx get DATASET --header "X-Api-Key: abc123"
    """
    _apply_provider(provider)
    _apply_headers(header)
    _apply_explain(explain)
    from . import get_data

    filters = _parse_extra_filters(ctx)
    if out is not None:
        _validate_output_suffix(out)

    ds: dict[str, Any] | None = None
    try:
        ds = _load_and_filter(dataset_id, filters)

        # Probe for large datasets when no last_n/first_n limit is set.
        # Skip when the provider has no server-side lastNObservations: the probe
        # would download the full dataflow (hub-only/full-download providers like
        # INPS), so the "size check" would cost a whole extra download.
        from .base import get_provider as _get_provider
        _probe_supported = (
            _get_provider().get("last_n_supported", True)
            and "lastNObservations" not in _get_provider().get("unsupported_params", [])
        )
        if not last_n and not first_n and not yes and _probe_supported:
            try:
                with console.status("[dim]Checking dataset size...[/dim]"):
                    probe = get_data(
                        ds,
                        start_period=start_period,
                        end_period=end_period,
                        last_n_observations=1,
                        _explain_probe=True,
                    )
                n_series = len(probe)
                if n_series > _LARGE_DATASET_THRESHOLD:
                    _scope = "with the current filters" if filters else "no filters set"
                    err_console.print(
                        f"[yellow]Warning:[/yellow] this dataset has ~{n_series:,} series ({_scope}).\n"
                        f"Use [cyan]--last-n N[/cyan] to limit results, or [cyan]--yes[/cyan] to download all "
                        f"in a single bulk request (no chunking — typically fast)."
                    )
                    raise typer.Exit(1)
            except httpx.HTTPStatusError:
                pass  # let the real request fail with a proper error

        df = _fetch_frame(
            ds,
            start_period=start_period,
            end_period=end_period,
            last_n=last_n,
            first_n=first_n,
            labels=labels,
        )
    except httpx.HTTPStatusError as e:
        err_console.print(f"[red]HTTP {e.response.status_code}:[/red] {e.request.url}")
        if e.response.status_code in (400, 404):
            _print_bad_request_hint(dataset_id, ds)
        elif e.response.status_code == 413:
            _print_too_large_hint()
        raise typer.Exit(1)
    except FileOnlyDataflowError as e:
        _print_file_only(e)
        raise typer.Exit(1)
    except typer.Exit:
        # typer.Exit subclasses RuntimeError, so the handler below would swallow
        # a deliberate exit and reprint it as "Error: 1".
        raise
    except Exception as e:
        err_console.print(f"[red]Error:[/red] {rich.markup.escape(str(e))}")
        print_debug_traceback(err_console)
        raise typer.Exit(1)

    _write_output(df, out)

    if query_file is not None:
        if is_explain():
            # A dry run writes nothing, not even the query file. Unreachable
            # today (the fetch stops the run first), kept so a future no-network
            # path in get_data cannot quietly write it.
            return
        import yaml
        from .utils import build_query_dict
        query_dict = build_query_dict(
            ds=ds, filters=filters,
            start_period=start_period, end_period=end_period,
            last_n=last_n, first_n=first_n, provider=provider, labels=labels,
        )
        with open(query_file, "w") as fh:
            yaml.dump(query_dict, fh, allow_unicode=True, sort_keys=False, default_flow_style=False)
        err_console.print(f"[green]Query saved:[/green] {query_file}")


@app.command()
def run(
    query_file: Path = typer.Argument(..., help="YAML query file (created with --query-file)"),
    out: Optional[Path] = typer.Option(None, "--out", help="Output file (.csv/.parquet/.json) — default: stdout"),
    explain: bool = typer.Option(False, "--explain", help=_EXPLAIN_HELP),
    provider: Optional[str] = typer.Option(None, "--provider", "-p", help=_PROVIDER_HELP),
) -> None:
    """Run a query from a YAML file saved with --query-file.

    Examples:

      opensdmx run unemployment.yaml
      opensdmx run unemployment.yaml --out results.csv
      opensdmx run query.yaml --out results.parquet
    """
    import yaml

    from . import run_query
    from .base import _set_default_provider
    from .retrieval import _query_provider_value_from_file

    _apply_explain(explain)

    # Validate --provider here so an unknown name gets the CLI's readable
    # error; run_query applies the rest of the precedence chain.
    if provider:
        _apply_provider(provider)

    try:
        # run_query works inside a scope and leaves the provider unchanged, but
        # the HTTP 413 hint below reads the provider after the call: make the
        # file's provider the process default first (one command per process).
        value = _query_provider_value_from_file(str(query_file), provider)
        if value is not None:
            _set_default_provider(value)
        with console.status("[dim]Running query...[/dim]"):
            df = run_query(str(query_file), provider=provider)
    except FileNotFoundError:
        err_console.print(f"[red]Error:[/red] file not found: {query_file}")
        raise typer.Exit(1)
    except yaml.YAMLError as e:
        err_console.print(f"[red]Error reading YAML:[/red] {rich.markup.escape(str(e))}")
        raise typer.Exit(1)
    except httpx.HTTPStatusError as e:
        err_console.print(f"[red]HTTP {e.response.status_code}:[/red] {e.request.url}")
        if e.response.status_code == 413:
            _print_too_large_hint()
        raise typer.Exit(1)
    except FileOnlyDataflowError as e:
        _print_file_only(e)
        raise typer.Exit(1)
    except typer.Exit:
        raise
    except Exception as e:
        err_console.print(f"[red]Error:[/red] {rich.markup.escape(str(e))}")
        print_debug_traceback(err_console)
        raise typer.Exit(1)

    _write_output(df, out)


@app.command(context_settings={"allow_extra_args": True, "ignore_unknown_options": True})
def plot(
    ctx: typer.Context,
    dataset_id: str = typer.Argument(..., help="Dataset ID"),
    x: str = typer.Option("TIME_PERIOD", "--x", "--time", help="Column for X axis (default: TIME_PERIOD)"),
    y: str = typer.Option("OBS_VALUE", "--y", help="Column for Y axis"),
    color: Optional[str] = typer.Option(None, "--color", help="Column for color grouping"),
    geom: str = typer.Option("line", "--geom", help="Chart type: line, bar, barh, point, scatter, heatmap"),
    title: Optional[str] = typer.Option(None, "--title", help="Chart title (default: dataset description)"),
    xlabel: Optional[str] = typer.Option(None, "--xlabel", help="X axis label (default: column name)"),
    ylabel: Optional[str] = typer.Option(None, "--ylabel", help="Y axis label (default: column name)"),
    out: Optional[Path] = typer.Option(None, "--out", help="Output file (.png/.pdf/.svg) — default: <dataset_id>.png"),
    width: float = typer.Option(10.0, "--width", help="Chart width in inches"),
    height: float = typer.Option(5.0, "--height", help="Chart height in inches"),
    facet: Optional[str] = typer.Option(None, "--facet", help="Column for facet_wrap (small multiples)"),
    ncol: Optional[int] = typer.Option(None, "--ncol", help="Number of columns in facet grid (default: auto)"),
    rotate_x: Optional[int] = typer.Option(None, "--rotate-x", help="Rotate x-axis labels by N degrees (e.g. 45 or 90)"),
    x_all: bool = typer.Option(False, "--x-all", help="Show all x-axis tick labels (useful for discrete axes with few categories)"),
    colors: Optional[str] = typer.Option(None, "--colors", help="Comma-separated hex colors for fill/color scale (e.g. '#E69F00,#56B4E9,#009E73')"),
    plot_theme: Optional[str] = typer.Option(None, "--theme", help="Plot theme: minimal (default), bw, classic, 538, tufte, void, dark, light, gray, xkcd"),
    start_period: Optional[str] = typer.Option(None, "--start-period", help="Start period (e.g. 2020, 2020-Q1, 2020-01)"),
    end_period: Optional[str] = typer.Option(None, "--end-period", help="End period (e.g. 2023, 2023-Q4, 2023-12)"),
    explain: bool = typer.Option(False, "--explain", help=_EXPLAIN_HELP),
    provider: Optional[str] = typer.Option(None, "--provider", "-p", help=_PROVIDER_HELP),
) -> None:
    """Plot data as a chart (line, bar, barh, point, heatmap).

    INPUT can be a dataflow ID (fetches from SDMX) or a local file
    (.csv, .tsv, .parquet). Extra --DIM VALUE pairs are used as filters
    when fetching from SDMX.

    Examples:

      opensdmx plot une_rt_m --freq M --geo IT --color geo
      opensdmx plot /tmp/data.csv --color geo --title "Road deaths"
      opensdmx plot /tmp/ranking.csv --geom barh --x geo --title "Rate by country"
      opensdmx plot /tmp/data.csv --geom bar --x year --color geo
      opensdmx plot /tmp/data.csv --color sex --facet age --ncol 2
      opensdmx plot /tmp/data.csv --geom bar --color tipo --rotate-x 45
      opensdmx plot /tmp/data.csv --color cat --colors '#E69F00,#56B4E9,#009E73'
      opensdmx plot /tmp/data.csv --color sex --facet age --ncol 2 --theme tufte
      opensdmx plot /tmp/data.csv --x quarter --y value --rotate-x 45 --x-all
      opensdmx plot /tmp/data.csv --geom heatmap --x year --color geo --theme 538
    """
    # Applied before the file-input branch: for a dataflow ID this is a dry run
    # of the fetch, and for a local file — no request to plan — nothing is
    # written at all.
    _apply_explain(explain)

    import matplotlib
    matplotlib.use("Agg")
    from plotnine import aes, coord_flip, element_text, facet_wrap, geom_col, geom_line, geom_point, geom_tile, ggplot, labs, scale_x_date, theme
    import plotnine.themes as _themes

    _THEME_MAP = {
        "minimal": _themes.theme_minimal,
        "bw": _themes.theme_bw,
        "classic": _themes.theme_classic,
        "538": _themes.theme_538,
        "tufte": _themes.theme_tufte,
        "void": _themes.theme_void,
        "dark": _themes.theme_dark,
        "light": _themes.theme_light,
        "gray": _themes.theme_gray,
        "grey": _themes.theme_gray,
    }

    theme_name = plot_theme or "minimal"
    use_xkcd = theme_name == "xkcd"
    if not use_xkcd and theme_name not in _THEME_MAP:
        err_console.print(f"[red]Error:[/red] unknown --theme '{theme_name}'. Use: {', '.join(k for k in _THEME_MAP if k != 'grey')}, xkcd")
        raise typer.Exit(1)
    selected_theme = _THEME_MAP["minimal"] if use_xkcd else _THEME_MAP[theme_name]

    import polars as pl

    # Detect file input vs dataflow ID
    input_path = Path(dataset_id)
    ds_description = dataset_id
    if input_path.suffix.lower() in (".csv", ".tsv", ".parquet") and input_path.exists():
        try:
            if input_path.suffix.lower() == ".parquet":
                df = pl.read_parquet(input_path)
            else:
                separator = "\t" if input_path.suffix.lower() == ".tsv" else ","
                # For barh: x is the numeric value, y is the category string — override y as Utf8.
                # For all other geoms: x is the category/time axis — override x as Utf8.
                str_col = y if geom == "barh" else x
                df = pl.read_csv(input_path, separator=separator, infer_schema_length=10000, schema_overrides={str_col: pl.Utf8})
            ds_description = input_path.stem
        except Exception as e:
            err_console.print(f"[red]Error reading file:[/red] {rich.markup.escape(str(e))}")
            print_debug_traceback(err_console)
            raise typer.Exit(1)
    else:
        _apply_provider(provider)

        filters = _parse_extra_filters(ctx)

        ds = None
        try:
            ds = _load_and_filter(dataset_id, filters)
            df = _fetch_frame(ds, start_period=start_period, end_period=end_period)
            ds_description = ds["df_description"]
        except httpx.HTTPStatusError as e:
            err_console.print(f"[red]HTTP {e.response.status_code}:[/red] {e.request.url}")
            if e.response.status_code in (400, 404):
                _print_bad_request_hint(dataset_id, ds)
            elif e.response.status_code == 413:
                _print_too_large_hint()
            raise typer.Exit(1)
        except FileOnlyDataflowError as e:
            _print_file_only(e)
            raise typer.Exit(1)
        except typer.Exit:
            raise
        except Exception as e:
            err_console.print(f"[red]Error:[/red] {rich.markup.escape(str(e))}")
            print_debug_traceback(err_console)
            raise typer.Exit(1)

    missing = [col for col in (x, y) if col not in df.columns]
    if facet and facet not in df.columns:
        missing.append(facet)
    if missing:
        err_console.print(f"[red]Error:[/red] column(s) not found in data: {', '.join(f'{chr(39)}{c}{chr(39)}' for c in missing)}")
        err_console.print(f"Available columns: {', '.join(df.columns)}")
        raise typer.Exit(1)

    # For barh: x is the numeric value column; for all other geoms: y is the numeric value column.
    value_col = x if geom == "barh" else y
    df = df.with_columns(pl.col(value_col).cast(pl.Float64, strict=False))
    if df[x].dtype == pl.Utf8 and not x_all:
        from .retrieval import parse_time_period
        parsed = parse_time_period(df[x])
        if parsed.drop_nulls().len() > 0:
            df = df.with_columns(parsed.alias(x))
    pdf = df.to_pandas()

    if geom == "scatter":
        geom = "point"
    if geom not in ("line", "bar", "barh", "point", "heatmap"):
        err_console.print(f"[red]Error:[/red] unknown --geom '{geom}'. Use: line, bar, barh, point, scatter, heatmap")
        raise typer.Exit(1)

    if geom == "heatmap":
        import pandas as pd
        if not color:
            err_console.print("[red]Error:[/red] --geom heatmap requires --color to specify the row variable")
            raise typer.Exit(1)
        if pd.api.types.is_numeric_dtype(pdf[x]):
            pdf[x] = pdf[x].astype(str)
        elif pd.api.types.is_datetime64_any_dtype(pdf[x]):
            pdf[x] = pdf[x].dt.year.astype(str)
        aes_mapping = aes(x=x, y=color, fill=y)
        p = ggplot(pdf, aes_mapping) + geom_tile()
        p = p + labs(
            title=title or ds_description,
            x=xlabel or x,
            y=ylabel or color,
            fill=y,
        ) + selected_theme()
    elif geom in ("bar", "barh"):
        import pandas as pd

        # For bar (vertical): x is the category axis — convert to string to avoid misinterpretation.
        # For barh (horizontal): x is the numeric value axis — leave it as-is.
        if geom == "bar":
            if pd.api.types.is_numeric_dtype(pdf[x]):
                pdf[x] = pdf[x].astype(str)
            elif pd.api.types.is_datetime64_any_dtype(pdf[x]):
                pdf[x] = pdf[x].dt.year.astype(str)

        # Sort categories by value for readable bar charts
        if geom == "barh":
            # For barh: --x is the numeric value, --y is the category.
            # geom_col + coord_flip needs aes(x=category, y=value), so swap.
            order = pdf.groupby(y)[x].sum().sort_values().index.tolist()
            pdf[y] = pd.Categorical(pdf[y], categories=order, ordered=True)
            if color:
                aes_mapping = aes(x=y, y=x, fill=color)
            else:
                aes_mapping = aes(x=y, y=x)
            p = ggplot(pdf, aes_mapping) + geom_col() + coord_flip()
            # After coord_flip: labs(x) appears on vertical axis, labs(y) on horizontal.
            # User's --y (category) should label the vertical axis; --x (value) the horizontal.
            p = p + labs(
                title=title or ds_description,
                x=ylabel or y,
                y=xlabel or x,
            )
        else:
            if color:
                aes_mapping = aes(x=x, y=y, fill=color)
            else:
                aes_mapping = aes(x=x, y=y)
            p = ggplot(pdf, aes_mapping) + geom_col()
            p = p + labs(
                title=title or ds_description,
                x=xlabel or x,
                y=ylabel or y,
            )
        p = p + selected_theme()
    else:
        if x_all and color:
            aes_mapping = aes(x=x, y=y, color=color, group=color)
        elif x_all:
            aes_mapping = aes(x=x, y=y, group=1)
        elif color:
            aes_mapping = aes(x=x, y=y, color=color)
        else:
            aes_mapping = aes(x=x, y=y)
        p = ggplot(pdf, aes_mapping)
        if geom == "point":
            p = p + geom_point(size=2)
        else:
            p = p + geom_line(size=1) + geom_point(size=1.5)
        p = p + labs(
            title=title or ds_description,
            x=xlabel or x,
            y=ylabel or y,
        ) + selected_theme()
        if hasattr(pdf[x], "dt"):
            p = p + scale_x_date(date_breaks="2 years", date_labels="%Y")

    if facet:
        p = p + facet_wrap(facet, ncol=ncol)

    if rotate_x is not None:
        p = p + theme(axis_text_x=element_text(angle=rotate_x, hjust=1))

    if x_all:
        from plotnine import scale_x_discrete
        all_values = pdf[x].unique().tolist()
        try:
            all_values = sorted(all_values)
        except TypeError:
            pass
        p = p + scale_x_discrete(limits=all_values)

    if colors:
        from plotnine import scale_fill_manual, scale_color_manual
        palette = [c.strip() for c in colors.split(",")]
        p = p + scale_fill_manual(values=palette) + scale_color_manual(values=palette)

    if out is None:
        import re
        safe_name = re.sub(r"[^\w\-]", "_", ds_description.lower()).strip("_")
        out = Path(f"{safe_name}.png")
    import matplotlib.pyplot as plt
    if is_explain():
        # Dry run: the chart is the output, and --explain writes no output.
        return
    if use_xkcd:
        with plt.xkcd():
            p.save(str(out), dpi=150, width=width, height=height)
    else:
        p.save(str(out), dpi=150, width=width, height=height)
    console.print(f"[green]Saved:[/green] {out}")


@app.command(hidden=True)
def guide(
    query: Optional[str] = typer.Argument(None, help="Goal in natural language"),
    dataset: Optional[str] = typer.Option(None, "--dataset", "-d", help="Dataset ID to use directly (skip interactive selection)"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Non-interactive: auto-confirm all prompts and download data.csv"),
    out: Path = typer.Option(Path("data.csv"), "--out", help="Output file when --yes is set"),
    provider: Optional[str] = typer.Option(None, "--provider", "-p", help=_PROVIDER_HELP),
) -> None:
    """Guided dataset discovery: semantic search + AI multi-turn conversation for filters.

    Default provider: eurostat. Use --provider to switch.

    Examples:

      opensdmx guide "unemployment Italy"
      opensdmx guide "PIL Italia" --dataset NAMA_10_GDP --yes
      opensdmx guide "popolazione" --provider istat --yes --out pop.csv
    """
    _apply_provider(provider)
    from .guide import run_guide
    run_guide(query=query, dataset=dataset, yes=yes, out=out)


@app.command()
def blacklist(
    remove: Optional[list[str]] = typer.Option(None, "--remove", help="Dataset ID to remove from blacklist (repeatable)"),
    provider: Optional[str] = typer.Option(None, "--provider", "-p", help=_PROVIDER_HELP),
) -> None:
    """List and manage datasets marked as unavailable.

    Default provider: eurostat. Use --provider to switch.

    Examples:

      opensdmx blacklist
      opensdmx blacklist --remove NAMA_10_GDP
      opensdmx blacklist --remove NAMA_10_GDP --remove STS_INPR_M
    """
    _apply_provider(provider)
    from .db_cache import delete_invalid_dataset, list_invalid_datasets

    # Non-interactive remove via --remove flag
    if remove:
        for df_id in remove:
            if delete_invalid_dataset(df_id):
                console.print(f"[green]Removed:[/green] {df_id}")
            else:
                err_console.print(f"[yellow]Not found in blacklist:[/yellow] {df_id}")
        return

    entries = list_invalid_datasets()
    if not entries:
        console.print("[green]No datasets in the blacklist.[/green]")
        return

    table = Table(title="Blacklisted datasets", show_lines=False)
    table.add_column("df_id", style="cyan", no_wrap=True)
    table.add_column("Description")
    table.add_column("Added on", style="dim", no_wrap=True)

    import datetime
    for e in entries:
        date_str = datetime.datetime.fromtimestamp(e["marked_at"]).strftime("%Y-%m-%d %H:%M")
        table.add_row(e["df_id"], e["description"] or "", date_str)

    console.print(table)

    try:
        import questionary
    except ImportError:
        err_console.print(
            "[red]Error:[/red] questionary not installed.\n"
            r"Run: pip install opensdmx\[guide]"
        )
        raise typer.Exit(1)

    choices = [
        questionary.Choice(
            title=f"{e['df_id']}  {e['description'] or ''}",
            value=e["df_id"],
        )
        for e in entries
    ]
    to_remove = questionary.checkbox(
        "Select datasets to remove from blacklist:",
        choices=choices,
    ).ask()

    if not to_remove:
        console.print("[dim]No changes.[/dim]")
        return

    for df_id in to_remove:
        delete_invalid_dataset(df_id)
        console.print(f"[green]Removed:[/green] {df_id}")


def main() -> None:
    try:
        app()
    except ExplainStop:
        # --explain: the request that stopped the run is already on stderr; not
        # making it is the point, so this is a clean exit, not an error.
        sys.exit(0)
    except AuthError as e:
        # Missing or refused credentials: one readable line for every command,
        # whatever it catches itself, instead of a traceback.
        err_console.print(f"[red]Error:[/red] {rich.markup.escape(str(e))}")
        sys.exit(1)
    except SystemExit as e:
        # Click leaves through SystemExit even on success, so a plan that needed
        # no request at all can only be reported here. A run that failed keeps
        # its own message: only exit 0 means "plan complete".
        if e.code in (0, None) and is_explain():
            err_console.print("[dim]explain: no provider request would be made.[/dim]")
        raise
    finally:
        # An embedding caller (or a test) that catches SystemExit leaves this
        # process alive with the flag still set: drop it on the way out.
        set_explain(False)
