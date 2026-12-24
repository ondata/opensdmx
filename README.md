[![PyPI version](https://img.shields.io/pypi/v/opensdmx)](https://pypi.org/project/opensdmx/)
[![GitHub](https://img.shields.io/badge/github-ondata%2Fopensdmx-blue?logo=github)](https://github.com/ondata/opensdmx)
[![Ask DeepWiki](https://img.shields.io/badge/Ask-DeepWiki-1f6feb)](https://deepwiki.com/ondata/opensdmx)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![Newsletter](https://img.shields.io/badge/newsletter-ondata-FF6719?logo=substack)](https://ondata.substack.com/)

# opensdmx

> **Note:** this is an experimental tool — help us test it by [opening issues](https://github.com/ondata/opensdmx/issues) or sharing feedback.

Simple Python CLI and library for any SDMX 2.1 REST API. Default provider: **Eurostat**. Built-in support for ISTAT, OECD, ECB, World Bank, and more.

**The right way to get official statistics with AI.** Large language models are good at understanding questions, but they fabricate numerical data — research shows GenAI returns inaccurate statistics up to two-thirds of the time (IMF, *StatGPT: AI for Official Statistics*, 2026). The correct pattern is to use AI to *generate structured API queries*, not to generate the numbers. opensdmx is the execution layer for that pattern: the AI decides what to fetch, opensdmx fetches the exact published figure.

> **Best used with AI.** opensdmx works well on its own, but **it shines when driven by an AI agent**: the CLI is designed to be composed, queried, and orchestrated step by step. For a guided, interactive experience — dataset discovery, schema exploration, filter selection, and data retrieval — pair it with the [`sdmx-explorer`](https://github.com/ondata/opensdmx/blob/main/skills/sdmx-explorer/SKILL.md) Agent Skill included in this repo. See the [**installation guide**](https://github.com/ondata/opensdmx/blob/main/docs/skill/README.md) for step-by-step instructions. The design principles behind this choice are documented in [Architecture → Design philosophy](docs/architecture.md).

## Agent quickstart

Copy this prompt into an AI agent with command execution to try opensdmx without first installing a skill or configuring MCP.

```text
Help me use opensdmx (https://github.com/ondata/opensdmx), a Python CLI for discovering and retrieving official statistics from Eurostat, ISTAT, OECD, ECB and other SDMX providers.

1. Check `opensdmx --version`. If it is available, use it without reinstalling. If missing, check for Python 3.12+ and uv, explain any missing prerequisites and ask for permission before installing or changing anything. The documented CLI installation is `uv tool install opensdmx`; then check the version again.
2. Read `opensdmx --help` and `opensdmx search --help`. The help is designed for agents: use it as the main guide and read each command's own help before using it. For anything else, consult https://github.com/ondata/opensdmx/blob/main/README.md
3. Run one bounded first search: `opensdmx search unemployment --provider eurostat --n 3`. Show the actual dataset IDs and titles. These are catalogue metadata, not unemployment figures; search uses a local cache, so report its freshness only if known. Do not download observations yet.
4. In one message, ask which country, period and statistical topic I want to explore, suggest two or three relevant next steps, and offer the optional sdmx-explorer skill if not already installed: https://github.com/ondata/opensdmx/blob/main/skills/sdmx-explorer/SKILL.md. Do not install it without my approval.

Before retrieving figures, inspect the selected dataset with `info` and discover valid filter codes with `constraints`, not just the general codelists from `values`. If constraints are unavailable, explain the limitation and follow the documented provider-specific route; never guess codes. Confirm the filters with me and keep the first download small. Check units, frequency, geography and seasonal adjustment; distinguish missing observations from zero and published figures from derived results.

Show the commands used and their real results, provider, available dates and any limits or partial failures. If documentation, installation, network access, credentials or execution are unavailable, explain what is blocked and provide safe manual steps or documented commands where possible. Never invent results or claim to have run a command you did not run. Answer in my language.
```

## Installation & First Steps

This is a short video tutorial with Italian audio, showing how to install and use opensdmx.

[![Video tutorial](docs/images/opensdmx_intro.png)](https://youtu.be/kxmLDzpQeGE)

## Installation

**As a CLI tool** (recommended — available system-wide):

```bash
uv tool install opensdmx
```

> **[uv](https://docs.astral.sh/uv/)** is a fast Python package and project manager. Install — Linux/macOS: `curl -LsSf https://astral.sh/uv/install.sh | sh` · Windows: `winget install astral-sh.uv`

> **Sandboxed environments (Claude Cowork & SOCKS proxies)** — From v0.12.1 opensdmx bundles `httpx[socks]`, so it works out of the box where all traffic is routed through a SOCKS proxy (e.g. the Claude Cowork sandbox). On older versions, network calls fail with an `ImportError`; patch the isolated tool venv once:
> ```bash
> uv pip install \
>   --python "$(find ~/.local/share/uv/tools/opensdmx -name 'python3*' -type f | head -1)" \
>   socksio "httpx[socks]"
> ```

**As a library** (for use in Python projects):

```bash
uv add opensdmx
# or
pip install opensdmx
```

**Update to the latest version:**

```bash
uv tool upgrade opensdmx            # if installed as CLI with `uv tool`
uv lock --upgrade-package opensdmx  # if used as a library dependency
pip install --upgrade opensdmx      # if installed with pip
```

Everything except semantic search works with this install alone. `opensdmx
search --semantic` additionally needs the Ollama Python client as an extra,
a local [Ollama](https://ollama.com) server and a one-off index build — see
[Semantic search](#semantic-search). On a CLI install:

```bash
uv tool install "opensdmx[semantic]"   # or: pip install "opensdmx[semantic]"
```

## CLI quick start

```bash
opensdmx search "unemployment"
opensdmx info UNE_RT_M
opensdmx constraints UNE_RT_M geo
opensdmx get UNE_RT_M --freq M --geo IT --sex T --out data.csv

# Add human-readable labels alongside the codes (geo_label, sex_label, ...)
opensdmx get UNE_RT_M --freq M --geo IT --sex T --labels --out data.csv

# Save a query for later reuse
opensdmx get TIPSUN20 --sex T --age Y15-74 --start-period 2020 --query-file unemployment.yaml

# Re-run from the saved query
opensdmx run unemployment.yaml --out results.csv
```

## Human analyst quickstart

opensdmx is designed for AI agents, but it is just as fast in a human hand. These
are the three flows a socio-economic analyst runs daily, end to end — with the
rules that make them work.

**Golden rule: check `constraints`, not the dataset title.** A dataflow's
dimensions change over time (codes appear and disappear). Before building a
query, ask the CLI which values the dataset *actually* contains today:

```bash
opensdmx constraints UNE_RT_M        # all dimensions, with a code sample
opensdmx constraints UNE_RT_M age    # full list for one dimension
```

Only codes returned here are safe to use as filters. Codes from the general
SDMX codelist (`opensdmx values`) may not exist in this specific dataset — the
data returns a 400. When in doubt, `--last-n 1` fetches one observation per
series: a cheap way to check a query before downloading everything.

**Example 1 — youth unemployment, monthly, Italy vs Spain, with readable labels:**

```bash
opensdmx get UNE_RT_M --freq M --s_adj SA --age Y_LT25 --unit PC_ACT --sex T \
  --geo IT+ES --start-period 2024-01 --labels --out youth_ue.csv
```

`--labels` appends `geo_label` ("Italy"), `age_label` ("Less than 25 years") and
so on next to the codes — ready for a report. Without it you get bare `IT`, `T`,
`Y_LT25`.

**Example 2 — GDP per capita, all EU countries, reproducible:**

```bash
# Build the query once, save it as a reusable template
opensdmx get NAMA_10_PC --unit CP_EUR_HAB --na_item B1GQ --geo AT+BE+DE+FR+IT \
  --start-period 2020 --labels --query-file gdp_pc.yaml

# Re-run it any time, even months later, without remembering the parameters
opensdmx run gdp_pc.yaml --out gdp_pc_latest.csv
```

**Example 3 — inflation (HICP, all items), latest observation per country, plotted:**

```bash
opensdmx get PRC_HICP_MANR --coicop CP00 --geo IT+DE+FR+ES --labels --last-n 1
opensdmx plot PRC_HICP_MANR --coicop CP00 --geo IT+DE+FR+ES --out hicp.png
```

**Three rules that save time:**

1. **Include the single-value dimensions.** Some dimensions have exactly one
   value (e.g. `--freq M` in UNE_RT_M). Include it explicitly — never assume
   the wildcard is free.
2. **`--labels` early, not late.** It costs nothing and turns codes into names.
   There is no `--no-labels` penalty: keep it on.
3. **Save every query you will re-run.** `--query-file` plus `opensdmx run`
   turns a one-off download into a versioned, shareable recipe. The YAML even
   stores the human-readable filter descriptions.

For the guided, interactive flow (dataset discovery, schema exploration, filter
selection step by step) pair opensdmx with the
[`sdmx-explorer`](https://github.com/ondata/opensdmx/blob/main/skills/sdmx-explorer/SKILL.md)
Agent Skill — it walks through exactly these phases conversationally.

## Python quick start

```python
import opensdmx

# Default provider: Eurostat
datasets = opensdmx.all_available()
print(datasets.head())

# Search by keyword
results = opensdmx.search_dataset("unemployment")

# One-liner retrieval (Eurostat default)
data = opensdmx.fetch("UNE_RT_M", freq="M", geo="IT", sex="T", age="TOTAL")

# Switch provider
opensdmx.set_provider("istat")
opensdmx.set_provider("oecd")
opensdmx.set_provider("ecb")
```

## Providers

```python
import opensdmx

# Built-in presets
opensdmx.set_provider("eurostat")   # default
opensdmx.set_provider("istat")
opensdmx.set_provider("oecd")
opensdmx.set_provider("ecb")
opensdmx.set_provider("worldbank")
opensdmx.set_provider("bfs")      # Swiss Federal Statistical Office
opensdmx.set_provider("tuik")     # Turkish Statistical Institute, needs credentials (below)

# Custom provider (agency_id optional). Any field of portals.json can be passed,
# not only agency_id and rate_limit.
opensdmx.set_provider("https://mysdmx.org/rest")
opensdmx.set_provider("https://mysdmx.org/rest", agency_id="XYZ", rate_limit=1.0)
opensdmx.set_provider(
    "https://mysdmx.org/rest",
    agency_id="XYZ",
    user_agent="MyApp/1.0",
    unsupported_params=["lastNObservations"],
)

# Check active provider
opensdmx.get_provider()  # the active provider's fields: base_url, agency_id,
                         # rate_limit, language, and any portal field
```

Fields that a preset ignores, and fields that are not in `portals.json` (a typo, say), are
reported with a `logging` warning instead of being dropped silently. `constraints_supported` is
only a capability flag shown by `opensdmx providers`: it does not change the requests.

**Providers that need credentials.** TÜİK (`tuik`) answers only with a token. To get free credentials, write to TÜİK at `info@tuik.gov.tr` asking for access credentials (client id and client secret) to the SDMX web service, and say you have no Turkish mobile number. TÜİK replies with a user ID and a password: they are the client id and the client secret (for opensdmx, a reply came in three days, November 2026). The API Key generated on the Data Portal, for users with a Turkish mobile number, does not work with opensdmx yet (see the [provider notes](docs/providers.md#tuik)). Then set them once in your shell startup file, so every new shell has them; opensdmx gets and renews the token itself:

```bash
# ~/.zshenv (zsh) or ~/.bashrc (bash)
export TUIK_CLIENT_ID=...
export TUIK_CLIENT_SECRET=...
```

```bash
opensdmx search emission -p tuik
```

- opensdmx reads credentials from the environment only: it never reads a `.env` file. A `.env` in a project folder works only if you load it yourself (`set -a; . ./.env; set +a`).
- Commands answered from the local cache need no credentials: `search` on a catalog already cached works without them, `info` or `tree` on something not cached yet does not. Without them, a command that has to contact TÜİK stops with one line naming the missing variables.
- `opensdmx --help` lists the providers that need credentials and their variables.

TÜİK is slow on purpose: opensdmx waits 12.5 s between requests, because the service stops answering when they come closer.

> **Note on output columns:** Eurostat uses the compact `SDMX-CSV` format (dimensions + `TIME_PERIOD` + `OBS_VALUE`). Other providers (ECB, OECD, etc.) return the generic `text/csv` format, which includes additional series metadata columns (`TITLE`, `UNIT`, `DECIMALS`, etc.). This is expected behavior — filter columns with standard tools if needed.

### Provider via CLI and environment variables

Use `--provider` (or `-p`) on any command, or set `OPENSDMX_PROVIDER` once for the whole session:

```bash
# Per-command
opensdmx search "inflation" --provider ecb
opensdmx get EXR --provider https://data-api.ecb.europa.eu/service --FREQ D

# Session-wide via env var
export OPENSDMX_PROVIDER=ecb
opensdmx search "inflation"
opensdmx get EXR --FREQ D --CURRENCY USD

# Custom URL with agency
export OPENSDMX_PROVIDER=https://mysdmx.org/rest
export OPENSDMX_AGENCY=XYZ
opensdmx get MYDATASET
```

A private endpoint with more than those four fields — or a different rate limit for a bundled provider — goes in a user-level `portals.json`, merged over the bundled one at import:

```bash
# ~/.config/opensdmx/portals.json, or any path in $OPENSDMX_PORTALS
{
  "mysdmx": {"base_url": "https://sdmx.example.org/rest", "agency_id": "XYZ",
             "rate_limit": 2.0, "constraints_supported": false}
}
```

```bash
opensdmx get MYDATASET --provider mysdmx
```

Entries are merged key by key, so `{"istat": {"rate_limit": 30.0}}` changes one field and keeps the rest. See [docs/providers.md](docs/providers.md#user-level-provider-overrides).

## Python API

| Function | Description |
|---|---|
| `set_provider(name_or_url, ...)` | Set active provider (`'eurostat'`, `'istat'`, or custom URL) |
| `use_provider(name, agency_id=None)` | Context manager: use a provider for a block, then restore the previous one (see below) |
| `get_provider()` | Return active provider config dict |
| `all_available()` | List all datasets → Polars DataFrame |
| `search_dataset(keyword)` | Search by keyword in description |
| `load_dataset(id)` | Create a dataset object (dict) |
| `print_dataset(ds)` | Print dataset summary |
| `dimensions_info(ds)` | Dimension metadata → Polars DataFrame |
| `get_dimension_values(ds, dim)` | Codelist values for a dimension |
| `get_codelist_hierarchy(ds, dim)` | Codelist with hierarchy → `(id, name, parent, order)`; `parent`/`order` are null when the provider's codelist is flat/unordered |
| `get_available_values(ds)` | Values actually present in the data, resolved from cache or the provider's constraint sources |
| `set_filters(ds, **kwargs)` | Set dimension filters |
| `reset_filters(ds)` | Reset all filters to `"."` (all) |
| `get_data(ds, ...)` | Retrieve data → Polars DataFrame |
| `fetch(id, ..., **filters)` | One-liner: load dataset + set filters + get data |
| `run_query(query_file)` | Run a query from a YAML file saved with `--query-file` → Polars DataFrame; runs on the file's provider and leaves yours unchanged |
| `semantic_search(query, n)` | Semantic search via Ollama embeddings → Polars DataFrame (requires `build_embeddings` first) |
| `build_embeddings(progress)` | Build and cache Ollama embeddings for all datasets (requires Ollama + `nomic-embed-text-v2-moe`) |
| `set_timeout(seconds)` | Get/set API timeout (default: 300 s) |
| `parse_time_period(series)` | Convert SDMX time strings to dates |

### Using two providers in one program

`set_provider()` sets the default for the whole process. `use_provider()` changes the provider for a block only, and restores the previous one on exit, also after an error:

```python
import opensdmx

opensdmx.set_provider("eurostat")
with opensdmx.use_provider("istat"):
    ds = opensdmx.load_dataset("22_315_DF_DCIS_POPORESBIL1_24")
    dims = opensdmx.dimensions_info(ds)
# back to Eurostat here
```

Blocks nest. Inside a block, cache files and the rate limit are those of the block's provider. A thread does not inherit the block of the code that started it: it uses the `set_provider()` default, so open a `use_provider()` block inside the thread.

A dataset remembers the provider it was loaded from: `get_data(ds)`, `dimensions_info(ds)`, `get_dimension_values(ds, ...)`, `get_codelist_hierarchy(ds, ...)`, `get_available_values(ds)` and `enrich_with_labels(ds, ...)` send their requests there, whatever provider is active later. So threads can work on datasets from different providers without any block:

```python
from concurrent.futures import ThreadPoolExecutor

with ThreadPoolExecutor() as pool:
    frames = list(pool.map(opensdmx.get_data, datasets))  # each on its own provider
```

Headers set with `set_extra_headers()` and the timeout set with `set_timeout()` apply to every provider.

### `get_data` and `fetch` parameters

| Parameter | Type | Description |
|---|---|---|
| `start_period` | `str` | Start date: `"2020"`, `"2020-Q1"`, `"2020-01"` |
| `end_period` | `str` | End date (same formats) |
| `last_n_observations` | `int` | Return only last N observations per series |
| `first_n_observations` | `int` | Return only first N observations per series |

## Example: EU Unemployment Rate

```python
import opensdmx
from plotnine import ggplot, aes, geom_line, geom_point, labs, theme_minimal, scale_x_date

# Eurostat monthly unemployment by sex and age
ds = opensdmx.load_dataset("UNE_RT_M")
ds = opensdmx.set_filters(ds, freq="M", geo="IT", sex="T", age="TOTAL", s_adj="SA", unit="PC_ACT")
data = opensdmx.get_data(ds, start_period="2015", last_n_observations=60)

import polars as pl
data = data.with_columns(pl.col("OBS_VALUE").cast(pl.Float64))

plot = (
    ggplot(data.to_pandas(), aes(x="TIME_PERIOD", y="OBS_VALUE"))
    + geom_line(color="#1f77b4", size=1)
    + geom_point(color="#1f77b4", size=0.8)
    + labs(title="Italy Unemployment Rate (Monthly)", x="Year", y="Rate (%)")
    + scale_x_date(date_breaks="2 years", date_labels="%Y")
    + theme_minimal()
)
plot.save("unemployment.png", dpi=150, width=10, height=5)
```

## CLI

### Commands

All commands accept `--provider` (`-p`) to select the provider; the ones that reach the network also accept `--explain` (see below).

| Command | Description |
|---|---|
| `opensdmx search <keyword> [--n N] [--grep pattern] [-p provider]` | Keyword search in dataset titles, IDs and category names, plus parent dataflow titles on ISTAT (default: 50 results per page); optionally filter by regex |
| `opensdmx search --semantic <query> [--n N] [--grep pattern]` | Semantic search (requires a running Ollama and `opensdmx embed`). Only `--n` and `--grep` apply; `--category`, `--page` and `--all` are rejected |
| `opensdmx embed [-p provider]` | Build semantic embeddings cache via Ollama |
| `opensdmx info <id> [-p provider]` | Show dataset metadata and dimensions, plus Eurostat's ESMS metadata link |
| `opensdmx values <id> <dim> [--grep pattern] [-p provider]` | Show codelist values for a dimension (case-insensitive); optionally filter by regex |
| `opensdmx constraints <id> [dim] [--grep pattern] [-p provider]` | Show values actually present in the dataflow using the provider's [constraint sources](docs/providers.md); optionally filter by regex |
| `opensdmx tree [--scheme ID] [--category CAT] [--depth N] [-p provider]` | Browse the thematic tree (SDMX `categoryscheme` + `categorisation`); use `--category` to zoom into a subtree; ASCII tree in table mode, flat rows in JSON/CSV |
| `opensdmx siblings <id> [-p provider]` | Show dataflow siblings in each category — discover related variants that text search misses |
| `opensdmx search <keyword> --category <CAT> [-p provider]` | Restrict search to a category (leaf id or dotted path); cuts false positives vs pure token match |
| `opensdmx get <id> [--DIM VALUE] [--start-period P] [--end-period P] [--last-n N] [--first-n N] [--out file] [--query-file file.yaml] [-p provider]` | Download data; optionally save the query as YAML |
| `opensdmx run <query.yaml> [--out file] [-p provider]` | Re-run a query saved with `--query-file` |
| `opensdmx plot <id\|file.csv> [--DIM VALUE] [--geom line\|bar\|barh\|point\|scatter] [--out file] [-p provider]` | Plot data as chart |
| `opensdmx blacklist [-p provider]` | List and remove datasets from the unavailability blacklist |
| `opensdmx cache [-p provider]` | Show local cache usage: size, per-table fresh rows (hits) vs expired, and TTLs |

### Dry runs: the plan before the request

`--explain` prints the provider requests a command *would* make and stops before the first one, so a plan costs nothing. Steps already served by the local cache are listed as `[cached]`; the first request that is not cached is `[would fetch]`, and the run ends there — whatever follows it depends on that response. The plan goes to stderr, stdout stays empty, and the exit code is 0.

```bash
$ opensdmx get NAMA_10_GDP --FREQ A --start-period 2020 --last-n 1 --explain
[cached]      GET https://ec.europa.eu/eurostat/api/dissemination/sdmx/2.1/dataflow/ESTAT?detail=allstubs&references=none
[cached]      GET https://ec.europa.eu/eurostat/api/dissemination/sdmx/2.1/datastructure/ESTAT/NAMA_10_GDP
[would fetch] GET https://ec.europa.eu/eurostat/api/dissemination/sdmx/2.1/data/NAMA_10_GDP/A...?format=SDMX-CSV&startPeriod=2020&lastNObservations=1
```

Here the catalog and the structure were already cached, so the data URL is computable and shown; with a cold cache the plan starts at the catalog. A `get` without `--last-n`/`--first-n`/`--yes` spends a size probe first, and the plan shows that request — it is a real request like any other.

Not every cached step is named, because not every one has a URL to name: constraints come from the local SQLite cache, and on hub-only providers (INPS) the middleware URLs are built outside the shared request path. A plan that ends with `explain: no provider request would be made.` means everything the command needed was already local.

It applies to `get`, `plot`, `run`, `constraints`, `info`, `values`, `search`, `tree` and `siblings`, and follows the shared request path, so it needs no per-provider support — POST-based hubs included. Worth running before an endpoint that limits requests per IP (ISTAT, ~13 s): the exact URL can be checked without spending the request.

### Examples

```bash
# Eurostat (default)
opensdmx search "unemployment"
opensdmx search "unemployment" --n 5
opensdmx search "employ" --grep "\bemployment\b"   # whole word: a title with only "unemployment" won't match
opensdmx info UNE_RT_M
opensdmx values UNE_RT_M FREQ          # case-insensitive: freq works too
opensdmx constraints UNE_RT_M
opensdmx constraints UNE_RT_M geo
opensdmx get UNE_RT_M --freq M --geo IT --out data.csv
opensdmx get UNE_RT_M --freq M --geo IT --out data.parquet
opensdmx plot UNE_RT_M --freq M --geo IT --geom line
opensdmx plot data.csv --geom scatter --x TIME_PERIOD --y OBS_VALUE

# Other providers
opensdmx search "disoccupazione" --provider istat
opensdmx get 151_929 --provider istat --FREQ A --REF_AREA IT --out data.csv
opensdmx search "GDP" --provider oecd
opensdmx search "inflation" --provider ecb

# Thematic tree (categoryscheme + categorisation)
opensdmx tree --provider istat                                            # list thematic schemes
opensdmx tree --scheme Z1000AGR --provider istat                          # browse ISTAT Agricoltura
opensdmx tree --scheme Z0400PRI --category PRI_HARCONEU --provider istat  # zoom into IPCA subtree
opensdmx tree --scheme t_economy --category t_prc                         # zoom into Prices subtree
opensdmx search "prezzi" --category DCSP_PREZZIAGR --provider istat
opensdmx siblings NAMA_10_GDP                        # 27 Eurostat GDP-related dataflows
opensdmx siblings 104_466_DF_DCSP_FERTILIZZANTI_2 --provider istat  # all 7 fertilizer variants
```

Not every provider exposes the thematic tree. Run `opensdmx providers` and check
the `categories` column (✓/✗). Currently supported: `eurostat`, `istat`, `ecb`,
`oecd`, `insee`, `abs`, `bis`.

The `coverage` column next to it says how much of that provider's catalog is
actually reachable from the tree — the share of dataflows that have a category
assigned. Below 100% some dataflows exist but sit in no branch, so a keyword
`search` is still worth running. The value comes from the local cache and never
triggers a fetch: `?` means nothing is cached for that provider yet, `-` that it
has no tree.

### Query files

Save any `get` command as a YAML file with `--query-file`. The file captures the full query — provider, dataset, filters with human-readable descriptions, and time range — so it can be re-run, shared, or version-controlled.

```bash
# Save query
opensdmx get TIPSUN20 \
  --sex T --age Y15-74 --unit PC_ACT \
  --geo "AT+BE+DE+ES+FR+IT" \
  --start-period 2020 --end-period 2024 \
  --query-file unemployment_eu.yaml
```

The generated YAML:

```yaml
provider: eurostat
provider_url: https://ec.europa.eu/eurostat/api/dissemination/sdmx/2.1
agency_id: ESTAT
dataset: TIPSUN20
description: Unemployment rate - annual data
filters:
  sex:
    value: T
    description: Total
  age:
    value: Y15-74
    description: From 15 to 74 years
  unit:
    value: PC_ACT
    description: Percentage of population in the labour force
  geo:
    value: AT+BE+DE+ES+FR+IT
    description: ''
start_period: '2020'
end_period: '2024'
last_n: null
first_n: null
```

Re-run with `run` — output goes to stdout by default, or to a file with `--out`:

```bash
opensdmx run unemployment_eu.yaml
opensdmx run unemployment_eu.yaml --out results.csv
opensdmx run unemployment_eu.yaml --out results.parquet
```

Provider resolution order: `--provider` CLI flag → alias in YAML → `provider_url` + `agency_id` in YAML → environment variable. This means query files work with any provider, including custom URLs.

### Thematic tree

SDMX providers organise their datasets into a hierarchical **category tree** (schemes → categories → subcategories → datasets). `opensdmx tree` lets you browse this tree instead of guessing keywords.

**Step 1 — list available schemes**

```bash
opensdmx tree
```

```
┏━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━┓
┃ scheme_id  ┃ scheme_name                          ┃ n_df ┃
┡━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━┩
│ economy    │ Economy and finance                  │  418 │
│ popul      │ Population and social conditions     │ 3747 │
│ t_economy  │ Economy and finance                  │  130 │
│ …          │ …                                    │  …   │
└────────────┴──────────────────────────────────────┴──────┘
```

**Step 2 — browse a scheme**

```bash
opensdmx tree --scheme t_economy
```

```
Economy and finance (t_economy)
├── Exchange rates  (3 df)
├── Government statistics
│   └── Government finance statistics (EDP and ESA 2010)
│       ├── Annual government finance statistics  (2 df)
│       ├── Government deficit and debt  (3 df)
│       └── Quarterly government finance statistics  (2 df)
├── National accounts (including GDP)
│   ├── Annual national accounts
│   │   ├── Main GDP aggregates  (10 df)
│   │   └── …
│   └── …
└── Prices
    ├── Harmonised index of consumer prices (HICP)  (24 df)
    └── …
```

The ASCII tree does not show category IDs. To retrieve them (needed for `--category` filtering), use CSV output:

```bash
opensdmx --output csv tree --scheme t_economy | grep -i hicp
# t_economy,Economy and finance,t_prc_hicp,…,Harmonised index of consumer prices (HICP),…
```

**Step 3 — restrict search to a category**

Without a category filter, `search "annual"` returns 502 datasets from across all themes. With `--category`, it narrows to the exact subcategory:

```bash
opensdmx search "annual"                          # 502 results across all themes
opensdmx search "annual" --category t_prc_hicp    # 1 result: HICP - all items - annual average indices
```

**Step 4 — zoom into a subtree with `--category`**

To navigate deeper without scrolling through the entire scheme, pass a category ID to `--category`:

```bash
opensdmx tree --scheme t_economy --category t_prc
```

```
Prices (t_prc)
├── Harmonised index of consumer prices (HICP)  (24 df)
├── Housing price statistics  (1 df)
└── Purchasing power parities  (3 df)
```

To list all dataflows inside a category branch, combine `tree --category` (for the hierarchy) with `search "" --category` (for the actual datasets):

```bash
opensdmx tree --scheme t_economy --category t_prc       # see the subcategory structure
opensdmx search "" --category t_prc                     # list all dataflows in that branch
```

If you accidentally pass a category ID to `--scheme`, the CLI detects it and suggests the correct command:

```bash
opensdmx tree --scheme t_prc
# → 't_prc' is a category, not a scheme.
# → Use: opensdmx tree --scheme t_economy --category t_prc
```

Use `--depth` to limit the tree depth when a scheme is very large:

```bash
opensdmx tree --scheme t_economy --depth 1
```

### Semantic search

`opensdmx search` has two modes:

| Mode | How it works | Best for |
|---|---|---|
| Keyword (default) | BM25 ranking over title, ID and category name (and the parent dataflow title on ISTAT) — all tokens must match, falling back to any | When you know the right technical term, in the provider's own language |
| `--semantic` | Embedding similarity via Ollama | When you don't know the exact wording, or want conceptually related datasets |

#### Setup

Requires the Ollama Python client (the `semantic` extra, not installed by
default), a running [Ollama](https://ollama.com) server with the
`nomic-embed-text-v2-moe` model, plus one index build per provider:

```bash
pip install "opensdmx[semantic]"      # or: uv tool install "opensdmx[semantic]"
ollama serve &                        # if not already running
ollama pull nomic-embed-text-v2-moe   # ~1 GB, once
opensdmx embed              # build embeddings for default provider (eurostat)
opensdmx embed -p istat     # build embeddings for ISTAT
```

Calling `semantic_search`/`build_embeddings` without the extra raises an
`ImportError` naming the install command; importing them is always safe, so
existing `from opensdmx import semantic_search` keeps working.

The index is built **on demand, per provider**, and stored in the local cache as
`embeddings.parquet`. Until you run `opensdmx embed` for a provider,
`--semantic` reports that no index exists for it. Rebuilding takes one pass over
the whole catalog; there is no incremental update, and the index does not notice
when its source text changes: after an opensdmx upgrade that adds text to the
embedded document (categories, harvested descriptions, provider notes), run
`opensdmx embed` again. The rebuild reads the catalogue cache, so if that cache
predates the upgrade it must expire (7 days) or be refreshed first — a fresh
cache is what carries the new columns.

Every provider can be indexed, but the quality of the index depends on how much
text there is to embed. That is where ISTAT stands apart — see below.

For providers that expose a thematic catalog (Eurostat, ISTAT, ECB, OECD, INSEE,
ABS, BIS), running `opensdmx tree` once before `opensdmx embed` enriches each
embedding with the names of the categories the dataflow belongs to. This
materially improves recall on short or generic queries — a dataflow whose only
description is `Prezzi al consumo` becomes embeddable as `CPI Prezzi al consumo
SDDS Plus Indicators Real Sector`, giving the model far more signal to work with.

For ISTAT, embeddings also fold in the authentic survey descriptions harvested
from EsploraDati (shipped with the package), so queries can match a dataset by
how it is produced, not just its title. See
[Dataflow descriptions for semantic search](docs/descriptions.md) for the design,
and [Dataset search](docs/search.md) for how the keyword and semantic paths
compare — including the measured result that semantic retrieval finds the right
dataflow in the top 10 for 57% of queries against 17% for the keyword path, and
that on English queries against Italian metadata keyword search finds
essentially nothing.

#### Tips for better results

- **Use multi-word, descriptive queries.** A single word (`"inflation"`,
  `"unemployment"`) provides little context and produces noisy rankings, in any
  language. Phrases like `"consumer price inflation"` or `"unemployment rate by
  age and sex"` work much better.
- **English queries on non-English catalogs work well.** The model is
  multilingual: an English query against an Italian catalog typically returns
  good cross-lingual matches.

#### Why semantic search matters

The SDMX catalog uses technical terminology. The same concept can appear under many different labels, or under none of the words you'd naturally use. Semantic search bridges that gap.

**Example 1 — colloquial phrase, zero word overlap with catalog**

```bash
opensdmx search "people struggling to make ends meet"            # 0 results
opensdmx search --semantic "people struggling to make ends meet" # finds ILC_MDES09 with score 0.438
```

| df_id | df_description | score |
|---|---|---|
| ILC_MDES09 | Inability to make ends meet | 0.438 |
| HLTH_DM060 | Ability to make ends meet by level of disability | 0.387 |
| ILC_IGTP02 | Transition of ability to make ends meet from childhood to current situation | 0.374 |
| ILC_MDES10A | Persons who cannot afford to get-together with friends or family for a drink or meal | 0.369 |
| … | … | … |

The query shares no words with the results — the model matches the concept, not the text.

**Example 2 — phrase that avoids the technical acronym**

```bash
opensdmx search "young people neither working nor in education"            # 0 results
opensdmx search --semantic "young people neither working nor in education" # finds NEET datasets
```

| df_id | df_description | score |
|---|---|---|
| EDAT_LFSE_20 | Young persons neither in employment nor in education and training by labour status (NEET rates) | 0.635 |
| EDAT_LFSE_23 | Young persons neither in employment nor in education and training by citizenship (NEET rates) | 0.620 |
| EDAT_LFSE_21 | Young persons neither in employment nor in education and training by educational attainment level (NEET rates) | 0.615 |
| … | … | … |

The query describes the NEET concept in plain English without knowing the acronym.

**Example 3 — single-word synonym**

```bash
opensdmx search "underemployment"            # 0 results
opensdmx search --semantic "underemployment" # finds involuntary part-time datasets
```

| df_id | df_description | score |
|---|---|---|
| LFSA_EPPGAI | Persons in involuntary part-time employment - % of total part-time employment | 0.431 |
| LFSA_UPGADL | Persons in long-term unemployment (12 months or more) | 0.406 |
| … | … | … |

`underemployment` is not in the catalog; Eurostat describes the same concept as *involuntary part-time employment*.

**When keyword search is enough**

When you already know the technical term, keyword search is faster and can return every matching dataset with `--all`. `search "unemployment"` returns 114 results; `search --semantic "unemployment"` returns the 50 most similar by score (change with `--n`) — useful to surface the most relevant ones quickly.

**Rule of thumb:** start with a keyword search. If results are empty or off-target, switch to `--semantic`.

#### How the score works

The `score` column is the **[cosine similarity](https://en.wikipedia.org/wiki/Cosine_similarity)** between the query vector and each dataset description vector. Both are produced by [`nomic-embed-text-v2-moe`](https://huggingface.co/nomic-ai/nomic-embed-text-v2-moe) — the score is the model's native output, not a rescaled metric. It ranges from 0 to 1 (higher = more similar); in practice most relevant results fall between 0.3 and 0.6.

The model converts text into high-dimensional vectors such that semantically related phrases point in similar directions, regardless of the exact words used. Cosine similarity measures the angle between two such vectors: a score of 1 means identical direction, 0 means orthogonal (unrelated).

The ranking therefore depends entirely on the model: a different model would produce different vectors and a different ordering. Within a given release the model is fixed, so the ranking will not shift under you because the backend changed. It can still shift for a different reason: `opensdmx embed` re-reads the catalog, the category tree and the harvested descriptions as they are *at that moment*, so a rebuild after the caches refresh embeds different text and produces different vectors. Should the backend change in a future release, embeddings will have to be rebuilt — the index does not record which model produced it ([#57](https://github.com/ondata/opensdmx/issues/57)).

### Caching

Cache is namespaced per provider under the OS user cache directory, for example `~/.cache/opensdmx/eurostat/` on Linux. Set `OPENSDMX_CACHE_DIR` to override the cache base.

| File | Content | Default TTL |
|---|---|---|
| `dataflows.parquet` | Dataset catalog | 7 days |
| `categories.parquet`, `categorisation.parquet` | Category tree and dataflow-category links | 7 days |
| `embeddings.parquet` | Semantic embeddings | No expiry |
| `cache.db` — structures + codelists | Dimensions, codelist descriptions and values | 30 days |
| `cache.db` — constraints | Available constraint values per dataflow | 7 days |

Environment variables:

| Variable | Description |
|---|---|
| `OPENSDMX_PROVIDER` | Provider name or custom base URL (session-wide default) |
| `OPENSDMX_OUTPUT` | Default output format: `table` (default), `json`, `csv`. An explicit `--output`/`-o` always wins |
| `OPENSDMX_AGENCY` | Agency ID for custom URL providers |
| `OPENSDMX_PORTALS` | User portals file, merged over the bundled `portals.json` (default: `~/.config/opensdmx/portals.json`) |
| `OPENSDMX_CACHE_DIR` | Cache base directory override |
| `OPENSDMX_DATAFLOWS_CACHE_TTL` | Dataset catalog TTL in seconds (default: `604800` — 7 days) |
| `OPENSDMX_CATEGORIES_CACHE_TTL` | Category cache TTL in seconds (default: `604800` — 7 days) |
| `OPENSDMX_METADATA_CACHE_TTL` | Structure/codelist TTL in seconds (default: `2592000` — 30 days) |
| `OPENSDMX_CONSTRAINTS_CACHE_TTL` | Constraints TTL in seconds (default: `604800` — 7 days) |
| `OPENSDMX_AVAILCONSTRAINT_TIMEOUT` | Per-call timeout (seconds) for the `availableconstraint` endpoint, with no retry. Default: `30`. Useful when a provider's availability backend is slow or unresponsive (e.g. ISTAT) and you want `opensdmx constraints` / `values` to fail fast instead of blocking on the global request timeout. |
| `OPENSDMX_DEBUG` | Any non-empty value: when a command fails with `Error: ...`, also print the traceback on stderr, to see where the error came from. Unset (default), errors stay one line. |

See `.env.example` for a ready-to-use template.

## Timeout

```python
opensdmx.set_timeout()      # get current timeout (default: 300s)
opensdmx.set_timeout(600)   # set to 10 minutes
```

## Validation

opensdmx was tested against the benchmark scenario described in the IMF [*StatGPT: AI for Official Statistics*](https://www.imf.org/en/publications/departmental-papers-policy-papers/issues/2026/03/10/statgpt-ai-for-official-statistics-573514) paper (2026).
Three independent AI agents received the same natural language question about G7 GDP growth,
worked through the full skill loop autonomously, and produced **42/42 identical observations** —
zero divergence across agents, zero variance on repeated calls.

See [docs/validation-statgpt.md](docs/validation-statgpt.md) for the full test and results.

## Acknowledgements

Inspired by [istatR](https://github.com/jfulponi/istatR) by [@jfulponi](https://github.com/jfulponi) and [istatapi](https://github.com/Attol8/istatapi) by [@Attol8](https://github.com/Attol8).

## Eurostat release calendar RSS feed

A Cloudflare Worker that converts the Eurostat data release calendar into an RSS feed, filtered to data releases only.

```
https://eurostat-rss.andy-pr.workers.dev/
```

Filter by theme (`economy`, `agriculture`, `transport`, `environment`, `industry`, `population`, `international`, `science`):

```
https://eurostat-rss.andy-pr.workers.dev/?theme=economy
```

Source: [`scripts/eurostat-rss/`](scripts/eurostat-rss/).

## Related tools

- **[opensituas](https://github.com/ondata/opensituas)** — Codes and history of every Italian territorial unit, from the CLI. The join key for any ISTAT dataset.
- **[ISTAT MCP Server](https://github.com/ondata/istat_mcp_server)** — Italian statistical data directly in your AI assistant, via the MCP protocol.
- **[CKAN MCP Server](https://github.com/ondata/ckan-mcp-server)** — Turn any CKAN open data portal into a natural-language conversation.

## License

MIT License — Copyright (c) 2026 Andrea Borruso
