---
name: sdmx-explorer
description: >
  Guided, interactive exploration of statistical data via SDMX providers
  (Eurostat, OECD, ECB, World Bank, ISTAT, and others) using the opensdmx CLI.
  Use this skill whenever the user asks ANY question about statistics or data
  that could be answered with SDMX data — even if they don't mention SDMX,
  Eurostat, or any provider by name. Topics include demographics, economy,
  employment, births, deaths, population, prices, trade, health, agriculture,
  GDP, inflation, unemployment, fertility rates, migration, energy, education,
  poverty, housing, and any other statistical topic. Also use it when the user
  mentions a dataflow ID. Trigger for implicit questions like
  "how many births were there in Italy last year?" or "I need EU unemployment
  data by age group". Guides the user step by step: discovers datasets, proposes
  the most meaningful candidates, explores the schema using real constraints
  (not codelists), explains the dataset structure, and invites the user to make
  informed filter choices before fetching any data.
license: MIT
compatibility: >
  Requires the opensdmx CLI (opensdmx search, info, constraints, values, get, plot, which).
metadata:
  author: ondata
  version: "1.3"
---

# SDMX Explorer — Guided Dataset Discovery

This skill uses the **opensdmx CLI** to explore any SDMX 2.1 REST endpoint:
Eurostat, OECD, ECB, World Bank, ISTAT, and others.
The primary reference provider is **Eurostat** (default in the opensdmx CLI).
All examples use Eurostat unless stated otherwise.

> **Sandboxed setup (Claude Cowork / SOCKS proxy).** If `opensdmx` is not yet
> installed, install it with `uv tool install opensdmx` and add `~/.local/bin`
> to `PATH`. opensdmx v0.12.1+ bundles `httpx[socks]`, so it works behind the
> SOCKS proxy used by sandboxes out of the box. If a command fails with an
> `ImportError` about SOCKS (older install), patch the tool venv once:
> ```bash
> uv pip install \
>   --python "$(find ~/.local/share/uv/tools/opensdmx -name 'python3*' -type f | head -1)" \
>   socksio "httpx[socks]"
> ```

Every `opensdmx` command supports `--help` — run it first to discover options and
see usage examples:

```bash
opensdmx --help                  # list all commands
opensdmx search --help           # options and examples for search
opensdmx constraints --help      # options and examples for constraints
opensdmx get --help              # options and examples for get
opensdmx run --help              # options and examples for run
# ... same for info, values, constraints, embed, blacklist, plot
```

All metadata commands (`search`, `info`, `values`, `constraints`, `providers`) support
a global `--output` flag for structured output. Use it when you need to parse results
programmatically instead of reading a Rich table:

```bash
opensdmx --output json search "unemployment" --n 10
opensdmx --output json info TIPSUN20
opensdmx --output json constraints TIPSUN20
opensdmx --output json values TIPSUN20 geo
opensdmx --output json providers
opensdmx --output csv values TIPSUN20 geo   # CSV for tabular use
```

In `--output json` mode: stdout is pure JSON, stderr carries errors/warnings, spinners
are suppressed. Pipe directly into `jq` or parse in Python.

Code lists can be long (hundreds of `geo` or `REF_AREA` codes). Do not print them whole:
save the JSON to a file once, then read only what you need (a count, a filter, a slice).
Every line printed is a line in your context.

On error the command exits 1, writes the message to stderr and leaves stdout empty, so
the saved file is empty and `jq` on it prints nothing and exits 0. Check the exit code
before reading the file, otherwise an error looks like an empty result. Run `jq` only
after a successful fetch:

```bash
if opensdmx -o json constraints PRC_HICP_MANR > /tmp/c.json; then
  jq 'keys' /tmp/c.json
fi
```

A dimension that exists but is not exposed by the constraint endpoint is not an error:
the single-dimension call returns `{"source": "missing", "hint": "opensdmx values …"}`.

To avoid repeating the flag, set `OPENSDMX_OUTPUT` once for the session — useful when
an agent drives the CLI and wants JSON everywhere by default:

```bash
export OPENSDMX_OUTPUT=json
opensdmx info TIPSUN20            # JSON
opensdmx -o table info TIPSUN20   # an explicit flag always wins
```

The project default stays `table`; the env var only changes it for your own session.

## Command discovery — `opensdmx which`

When you are unsure which command fits a task, use `which` to find it without
reading the full `--help`:

```bash
opensdmx which                          # list the full capability index
opensdmx which "visualize time series"  # → plot
opensdmx which "find a dataset"         # → search, tree
opensdmx which "download data"          # → get
opensdmx which "list providers"         # → providers
```

Exit code 2 means no confident match — fall back to `opensdmx --help`.

In JSON mode the result is an array of `{command, score, description, group}` objects,
ready to parse without any text processing:

```bash
opensdmx -o json which "download" | jq '.[0].command'
# → "get"
```

`which` reads a static index and needs no network.

## Cache inspection — `opensdmx cache`

To see what is cached locally for a provider (size, fresh vs expired rows per
table, TTLs), without any network call:

```bash
opensdmx cache --provider istat            # tables, files, TTLs
opensdmx -o json cache --provider istat    # full payload
opensdmx -o csv cache                      # one row per SQLite table
```

`fresh` rows are what a read would serve as a cache hit right now; `expired` rows
would trigger a re-fetch. Useful to explain why a command is slow (cold cache) or
returns stale codes.

This skill runs a four-phase interactive loop. Always follow the phases in order.
The goal is to help the user understand the data landscape and make informed choices,
not to fetch data immediately.

---

## Phase 1 — Discovery: find candidate dataflows

Identify which SDMX provider is relevant (ISTAT for Italian statistics, Eurostat for
European statistics, OECD for international comparisons, etc.). If unclear, ask.

**Default discovery path is top-down via `opensdmx tree`** (Step 1b below), because
statistical agencies curate a thematic hierarchy that is semantically richer and
less noisy than any keyword match. Use keyword `search` (Step 1c) only as fallback.

**One exception, when a semantic index exists.** If the provider has been indexed
*and* the user phrased the request in natural language rather than statistical
terminology, try `--semantic` **first**, before `tree`.

There is no separate probe: run the search and read the error. `--semantic` needs
two things, and it names which one is missing — `No embeddings index for provider
'<name>'` (never indexed here) or `Ollama server not reachable` (the server is
down, whatever the index). **Either way, do not stop and do not ask the user to
install anything**: fall back to the `tree`-first path below and carry on. Mention
`opensdmx embed` only if the user asks why semantic was unavailable. Measured on ISTAT: on naturally-phrased questions the keyword scorer
reaches MRR 0.041 and semantic 0.252, and on English questions against Italian
metadata keyword search finds essentially nothing while semantic is unaffected.
When no index exists, or the user already used the right technical term, the
`tree`-first default stands. See [Dataset search](../../docs/search.md).

### Step 1a — Extract keywords AND expected dimensions

Before searching, parse the user's question on two levels:

1. **Topic keywords** (2–4 terms) for the `opensdmx search` call.
   Example: "unemployment", "labour force"

2. **Expected dimensions** — the analytical angles the user wants to slice by.
   These are often NOT in the dataset title or description, but must appear as
   dimensions in the dataflow structure. Extract them explicitly:

   | User says | Expected dimension |
   |---|---|
   | "by age group" / "per fascia di età" | `age` |
   | "by sex" / "per sesso" | `sex` |
   | "by country" / "per paese" | `geo` |
   | "by region" | `geo` (NUTS level) |
   | "by education level" | `isced11` or similar |
   | "quarterly" / "monthly" | `freq` |

   Example: *"unemployment for EU countries, by age group and sex"* →
   topic keywords: `unemployment`; expected dimensions: `age`, `sex`, `geo`.

### Step 1b — Top-down navigation (primary path)

Navigate the thematic tree. Statistical agencies organise their dataflows into a
hierarchical catalog (SDMX `categoryscheme` + `categorisation`) — use it instead
of guessing keywords. This is the **default** discovery flow; fall back to
keyword search only under the conditions listed in Step 1c.

Supported providers (check with `opensdmx providers` — `categories` column):
- ✓ `eurostat`, `istat`, `istat_hvd`, `inps`, `ecb`, `oecd`, `insee`, `abs`, `bis`, `ilo`, `bfs`, `tuik`
- ✗ `comext`, `bundesbank`, `worldbank`, `imf`, `derzhstat`, `unicef` — skip to Step 1c.
- A provider passed as a URL (`--provider https://.../rest`) is not listed, so
  nothing is declared about it: `tree` probes `/categoryscheme` live and works
  whenever the endpoint answers. Add `--agency <ID>` if the probe returns 404.
- A provider that exists only in the user's own portals file (see
  [references/providers.md](references/providers.md#user-declared-providers))
  is listed with `?` unless the file sets `categories_supported`: treat it
  like a URL provider and run `tree`, which probes it live. An override of a
  bundled provider is not affected: merging is key by key, so it keeps the
  bundled columns for every field the file does not set.

**A `✓` does not mean the tree reaches everything.** The `coverage` column next to
it is the share of the provider's catalog that has a category assigned: a dataflow
without a `Categorisation` exists in `/dataflow` but appears in no branch, so a
tree-only exploration will never surface it — silently. When `coverage` is well
below 100% (OECD sits around 89%), still run a keyword `search` at the end before
concluding a dataset does not exist. `coverage` is read from the local cache, so
it shows `?` until you have run a `tree` or `search` on that provider, and `-`
where there is no tree at all.

`inps` is a **hub-only** provider (Italian social security: pensions, employees,
companies, employment policies) — everything works, but its dimension IDs are
uppercase and `get` downloads the full dataflow then filters client-side. See
[references/providers.md](references/providers.md).

#### How to tell `cat_id` from `df_id`

IDs are now prefixed in every human-readable output:
- `[cat:ID]` — category ID. Safe to pass to `--category` or `search --category`.
- `[df:ID]` — dataflow ID. Pass to `opensdmx info`, `get`, `plot`. Passing
  it to `--category` is rejected with a clear scheme-aware message.

Rules of thumb:
- IDs appearing inside the ASCII `tree` output are always `[cat:...]` —
  the tree renders categories only.
- Dataflow IDs come from `search`, `info`, `siblings`, or from the `df_id`
  column of CSV/JSON outputs; the CLI labels them `[df:ID]` in error
  messages so you never have to guess the kind.
- CSV/JSON output keeps the raw columns (`cat_id`, `df_id`) unchanged —
  the prefix lives only in the ASCII rendering.
- When in doubt, dump IDs with `opensdmx --output csv tree --scheme <id>`
  and look at the `cat_id` column.

#### Hierarchical drill-down — always `--depth 1`

Never read the whole tree at once. Large schemes can have dozens of nested
categories and hundreds of dataflows — dumping them floods the conversation
and buries the signal. Walk the tree **one level at a time**, with the user
choosing the next branch to enter:

```bash
# Step 1 — list top-level schemes (cheap, always safe)
opensdmx tree --provider istat --depth 1

# Step 2 — enter the chosen scheme, ONLY the first level
opensdmx tree --scheme Z0400PRI --provider istat --depth 1

# Step 3 — drill into the interesting category, still ONE level at a time
opensdmx tree --scheme Z0400PRI --category PRI_CONWHONAT --provider istat --depth 1

# Step 4 — when the branch looks final, enumerate the dataflows in it
opensdmx search "" --category DCSP_NIC1B2015 --provider istat
```

`--depth N` always means "N levels below the current root". The root is the
category when `--category` is set, the scheme when only `--scheme` is set, and
the provider itself when neither is: that is why `tree --depth 1` with no
`--scheme` lists the schemes, and `--depth 2` would add their top-level
categories. Prefer `--depth 1` and let the user pick the branch.

`--category` and `--show-dataflows` are scheme-scoped: without `--scheme` they
exit with an error rather than being silently ignored.

After each step, present the children to the user in plain language and ask
which branch to explore next. Do not pre-emptively dive deeper than one level
unless the user explicitly says "go deep" or the tree is known to be shallow.

`tree --category` and `search --category` are complementary: the first shows the
category hierarchy (with dataflow counts), the second enumerates the dataflows
themselves. Use `search --category` only at the leaves, after the user has
picked a terminal branch.

**Shortcut: `--show-dataflows` (`-l`)**. When the user has committed to a
terminal branch, append `--show-dataflows` to `tree` to render dataflow
leaves inline, labelled `[df:DF_ID]`, without a separate `search` call:

```bash
opensdmx tree --scheme Z0400PRI --category DCSP_NIC1B2015 --show-dataflows --provider istat
```

Keep the flag off while exploring upper levels — it can flood the output on
large branches (>200 df triggers a stderr warning).

The `--category` filter accepts either a leaf id (`DCSP_LATTE`) or a full
dotted path (`AGR_CRP.DCSP_LATTE`). It reduces false positives compared to
pure token matching (e.g. finds `AGR_R_ACCTS` under Agriculture even when
the description does not contain the word "agriculture").

If you accidentally pass a category ID to `--scheme`, the CLI detects it and
suggests the correct command — you can just run the suggested line:

```bash
opensdmx tree --scheme PRI_HARCONEU --provider istat
# → 'PRI_HARCONEU' is a category, not a scheme.
# → Use: opensdmx tree --scheme Z0400PRI --category PRI_HARCONEU
```

Note: the first `tree` invocation per provider triggers a one-time fetch
(can take ~1 minute on Eurostat due to the 24 MB categorisation response),
then the result is cached for 7 days under the provider's cache directory.

For the full top-down walkthrough (decision matrix, real ISTAT/Eurostat
examples, cat_id extraction via `--output csv`, and provider-specific notes),
see [references/thematic-tree.md](references/thematic-tree.md).

### Step 1c — Keyword search (fallback)

Use this path only when:
- The provider has no categories (see list in Step 1b).
- The user already gave a precise dataflow ID or a narrow, unambiguous acronym
  (e.g. `NAMA_10_GDP`, `LFSA_ERGAN`, `HICP`).
- Step 1b returned an empty or uninformative branch after 2 scheme attempts.

Search for dataflows:

- **Eurostat** (default provider — no `--provider` flag needed):
  `opensdmx search "<keyword>"`
- **ISTAT**: `opensdmx search "<keyword>" --provider istat`. `istat_hvd` is a
  second ISTAT endpoint with only 17 High Value Datasets (HICP, producer prices,
  employment, unemployment, poverty, inequality, fertility, mortality, population,
  NAMEA emissions, retail and wholesale sales volume) and its own dataflow IDs: use it for those series, or when
  `istat` fails on data calls. It has no `constraints`: explore with `values`.
- **Other providers**: `opensdmx search "<keyword>" --provider <name>`
  (available: `comext`, `oecd`, `ecb`, `worldbank`, `insee`, `bundesbank`, `abs`, `bis`, `imf`,
  `inps`, `ilo`, `unicef`, `derzhstat`, `bfs`, `istat_hvd`, `tuik`)

`search` matches the dataset **title, ID and category name**, by substring. On
ISTAT it also matches the title of the **parent dataflow**, so a topic plus a leaf
title works: `matrimoni veneto` lists `Matrimoni › Regioni e comuni › Veneto` first.

`[updated YYYY]` after a title means another result has the same title and was
last updated in a different year: usually an old and a new edition of the same
survey. Prefer the most recent, then check the period actually covered with
`get --first-n 1` / `--last-n 1`: the year is the update, not the coverage.
`search -o json` carries it as `last_update`.

A category or a dimension in brackets marks tables with the same title that break
the data down differently: `[Profilo professionale]` and `[Tipologia contrattuale]`,
or `[by DIMENSION]` when the categories do not name it. They hold different data:
pick the one that matches the question. `search -o json` carries the whole
`category_path`, and the row and column dimensions as `layout`: those are the ids
to use in filters.

**These marks are only in the table.** In `opensdmx -o json search` (and CSV) two
results with the same `df_description`, `category` and `parent` are not the same
dataset: compare `last_update` first, then `category_path` and `layout`, and tell the user which one
you picked and why. If they are equal too, check them with `constraints`.
`opensdmx search --help` describes every output field.

`tree` prints titles without year or breakdown. Editions of a survey appear there
as the same title twice in one branch: run `search` with that title to see the
year. Sibling tables usually sit in different branches, and the branch name says
what changes (`Profilo professionale`, `Tipologia contrattuale`).

The category name matters on ISTAT, where many titles are leaf labels that mean
nothing alone — `Sesso`, `Età`, `Lazio`, and 1,622 dataflows sharing a title
with at least one other. Searching `disoccupati mensili` returns the dataflows
titled `Sesso, età` that hold the actual data, and prints them with their
context so they can be told apart:

```
Disoccupati - dati mensili › Sesso, età
Disoccupati - dati mensili - regolamento precedente (fino al 2020) › Sesso, età
```

The context comes from the local category cache, so **`opensdmx tree` makes
search smarter**: run it once per provider and the categories become searchable.
Without that cache — or on a provider with no categories — search behaves
exactly as before. A category match ranks below a match on the dataflow's own
title.

Substring matching means a short keyword also matches longer words starting the
same way: searching `comuni` on ISTAT also returns titles containing
"comunitari" or "comunicazione". Use `--grep` (a case-insensitive regex applied
to the results) to narrow it down without a shell pipe. Note `--grep` applies to
title and ID only, never to the category, so these recipes stay precise:

```bash
# whole word only — drops "comunitari", "comunicazione"
opensdmx search comun --provider istat --all --grep '\bcomuni\b|comunal'
```

This is the same `--grep` available on `values` and `constraints`.

To see the full list of providers — built-in and user-declared, including which
ones support `constraints` and `last_n` — run:
```bash
opensdmx providers
```
The `constraints` column tells you whether `opensdmx constraints` works for that
provider (✓ = supported, ✗ = fails, e.g. 400, 404 or 500). The `last_n` column tells you whether
`--last-n N` is supported in `opensdmx get`. Use this to decide which exploration
flow to apply before you start (see Phase 2 and provider-specific quirks below).
A `?` means the capability is not declared, typically for a provider the user
added in their own portals file: probe it with a narrow command instead of
assuming either way.

From the search results, pick **5–8 plausible candidates** by title relevance.
Then run `opensdmx info <id>` on each one **in parallel** to check their dimension
list. On `tuik` (12.5 s between requests, a cold `info` takes about a minute and a
half) take 2-3 candidates instead. Keep only the candidates that contain **all expected dimensions**.
Discard candidates missing a required dimension — even if the title looks right.

`info` may print one or more `Note:` lines (`notes` in JSON): these are the
provider's own notices on the dataflow — a series break, a classification change,
a revision — read from the catalogue at no extra cost. Relay them to the user
before showing figures; they change how the numbers are read.

On Eurostat, `info` may also print a `Metadata:` line (`metadata_url` in JSON):
the dataflow's ESMS report, the methodology page with definitions, coverage and
reference period. It costs one small extra request and is absent when the
dataflow publishes no report. Give it to the user alongside the figures and cite
it in the README; do not guess its filename, which follows the survey, not the
dataflow (`TOUR_OCC_ARM` → `tour_occ_esms.htm`).

**File-only dataflows (ISTAT).** Some ISTAT dataflows have no data behind the
SDMX endpoint: the data are published only as an attached file, usually a zip of
spreadsheets or CSV, often the only source at municipality level. `search` and
`tree` mark them with `[file-only]` (`file_only: true` in `search -o json`);
`info` prints `Data: file-only…` and one `Files:` line per file (`file_only` and
`attached_files: [{url, label, format}]` in JSON) and skips the dimensions, since
there are none. `get`, `run`, `plot`, `constraints` and `values` stop before any data request and
list the files (exit 1). If the provider publishes no attached file, they and `info` say so:
there is nothing to download, so look for another dataflow. Otherwise, do not
discard these candidates: give the user the URL, and if they want the figures, download it with `curl` into the project's `tmp/` and read
it with DuckDB (`format` tells data files apart from `pdf`/`doc` and portal pages,
which have `format: null`). Other dataflows can carry `attached_files` too: they
have SDMX data, the files are extras. `file_only: null` means the provider does
not declare it (every provider except ISTAT), not "no".

**If page 1 (50 results) yields no strong candidates**, paginate before giving up:

```bash
opensdmx search "unemployment" --page 2   # results 51-100
opensdmx search "unemployment" --page 3   # results 101-150
```

The title shows the total available (e.g. `51-100 of 114`), so you know how many
pages exist. Keep paginating until you find at least 3 plausible candidates or
exhaust the results. Only after exhausting pagination should you try a different
keyword or provider. Use `--all` only as a last resort (may produce very long output).

Results are ranked with BM25 (rare words weigh more, function words such as "how" or
"quanto" are ignored, score normalised for title length) —
the most relevant candidates appear first.

**If keyword search returns 0 or very few results (< 3), offer semantic search:**

> "I didn't find much with a keyword search. I can try a semantic search instead —
> it matches by meaning, not exact words, so it can find datasets even when the
> terminology differs. It needs Ollama running, and the first query of a session
> takes about 10 seconds while the model loads (roughly 1 second after that).
> Want me to try?"

If the user agrees:

```bash
opensdmx search --semantic "<query>"
```

Semantic search returns the top 50 results ranked by similarity score (`--n` to
change). Scores are raw cosine similarity: in practice relevant results sit
between 0.3 and 0.6, and above 0.5 is a strong match. Pick the most relevant
candidates and continue with Step 1c as normal.

Only `--n` and `--grep` work with `--semantic`; `--category`, `--page` and
`--all` belong to the keyword path and are rejected.

If the command reports that no index exists, the provider has simply never been
indexed on this machine — `opensdmx embed -p <provider>` builds it in one pass.
Tell the user the cost before running it: it embeds the whole catalogue.

```bash
# Example: verify age and sex are present
opensdmx info UNE_RT_A       # ✓ has age, sex, geo → keep
opensdmx info TIPSUN20       # ✗ no age, no sex → discard
```

### Step 1c — Present verified candidates

From the verified candidates, select **3–5** and present them. For each, confirm
which expected dimensions are present and note any extras or limitations.

Present them like this (use the conversation language; adapt as needed):

```
I found these datasets that could answer your question:

1. **UNE_RT_A** — Unemployment by sex and age – annual data (Eurostat)  ⭐ recommended
   Has all three dimensions you need: age (7 ranges), sex (F/M/total), geo (38 countries).
   Annual data from 2003 to 2025. Clean structure, no extra mandatory filters.

2. **LFSA_URGAED** — Unemployment rates by educational attainment level (Eurostat)
   Also has age (29 ranges!) and sex, but adds a mandatory education-level dimension
   (ISCED11). More granular age breakdown, but requires choosing an education filter.
   Best if you also want to break down by education.

3. **MET_LFU3RT** — Unemployment rates by sex, age and metropolitan region (Eurostat)
   Has age and sex, but geo is at metropolitan region level — not country level.
   Not suitable for country comparisons.

Which one would you like to explore? You can also say "the first one" or
describe more precisely what you need.
```

Wait for the user's choice before proceeding.

### Step 1d (optional) — Explore siblings of a candidate

Once you have a candidate dataflow, check its **siblings** — other dataflows in
the same thematic category. This often reveals variants (regional vs national,
annual vs quarterly, different units of measure) that pure text search misses
because the candidate's siblings do not share its exact wording.

```bash
opensdmx siblings <dataflow_id> --provider <p>
```

Only works on providers with `categories_supported: true`. A dataflow may
belong to multiple categories: the command returns one group per membership.

**Golden rule — right content, wrong categorical level.** Whenever a candidate is
correct in subject matter but exposed at a different breakdown level than the user
asked for, look among its siblings *before* giving up or settling. This is not just
geographic (comune vs province vs national): it applies to any dimension the
provider splits into separate dataflows — territorial level, time frequency
(annual vs quarterly), unit of measure, or the classification used for a breakdown
(single countries vs geopolitical aggregates). The right-granularity variant almost
never shares the candidate's wording — it is often titled generically (e.g. just
"Tutti i comuni") — so keyword search cannot reach it, but `siblings` clusters it
next to the candidate you already have. In these cases treat Step 1d as mandatory,
not optional.

When to use:

- The candidate is correct in content but at the wrong categorical level (e.g. you
  found foreign residents by citizenship at province level, but the user asked for a
  single comune — the comune variant is a sibling titled "Tutti i comuni").
- The candidate's title sounds specific ("Fertilizers distributed for biological
  agriculture"); you want to know if a broader version exists.
- You expect a series at a different granularity (prov/reg/nat) that may not
  share keywords.
- The dataset list is fragmented across many small dataflow ids sharing a
  common prefix — the category view clusters them.

Example — starting from a single result, discover 6 complementary siblings:

```bash
$ opensdmx siblings 104_466_DF_DCSP_FERTILIZZANTI_2 --provider istat

Agricoltura > Fertilizzanti  (7 siblings)
  → 104_466_DF_DCSP_FERTILIZZANTI_2   uso in agricoltura biologica
    104_466_DF_DCSP_FERTILIZZANTI_1   stato liquido o solido
    104_466_DF_DCSP_FERTILIZZANTI_3   area di produzione
    104_466_DF_DCSP_FERTILIZZANTI_4   distribuiti - prov.
    104_466_DF_DCSP_FERTILIZZANTI_5   elementi nutritivi - prov.
    ...
```

---

## Phase 2 — Schema: explore the chosen dataflow

Once the user has chosen, retrieve the structure and available codes for the dataflow.

### Default flow (Eurostat, OECD, ECB, etc.)

Step 1 — get the codes **actually present** in the dataflow (real constraints):
```bash
opensdmx constraints PRC_HICP_MANR
# shows all dimensions with count and a 3-code sample — add hint to use --output json for full list

opensdmx constraints PRC_HICP_MANR coicop
# shows full list of codes present in that dimension, with labels
```

**Geographic dimensions** (`GEO`, `REGION`, `NUTS`, `ITTER107`, …): always expand the list
before filtering — the codes are opaque identifiers (NUTS codes, KATOTTG codes, etc.)
and the only reliable way to map them to readable names is via `constraints`:

```bash
opensdmx constraints DF_LABOR_FORCE_A REGION --provider derzhstat
# → 28 KATOTTG codes, each with the Ukrainian region name
```

`opensdmx constraints` is the ground truth — it queries the best discovery
endpoint available for the active provider and returns only codes that
actually exist in this specific dataflow:

- **ISTAT** — the StatKit Data Browser hub, which returns ground-truth
  values per dimension in sub-second time. Every dimension is exposed,
  including `REF_AREA` (~8,000 comuni). Set `OPENSDMX_DISABLE_HUB=1` to fall
  back to `contentconstraint`/`availableconstraint`. The hub can leave a
  dimension empty even when the data carries codes for it: `constraints` then
  asks the slower SDMX endpoints too (30 s to a minute or more), and if those
  time out or fail it shows the hub dimensions and marks the rest `missing`.
- **Eurostat** — `contentconstraint`.
- **All others** — `availableconstraint` (or the provider-specific equivalent).

**Tip for ISTAT exploration — `has_constraint` flag:**
The ISTAT dataflow catalog embeds a `has_constraint` boolean (populated at catalog
build time via a bulk `contentconstraint` call). When `true`, a static constraint
is available for that dataflow and `opensdmx constraints` will be fast; when
`false`, it falls back to the dynamic `availableconstraint` endpoint.
You can inspect it with `opensdmx flows --output json | jq '.[] | select(.has_constraint)'`.
**Caveat**: even when `has_constraint=true`, the constraint may not cover every
dimension (e.g. `REF_AREA` is absent from some ISTAT contentconstraints). Always
verify missing dimensions with `opensdmx constraints` or `opensdmx values`.

**Missing dimensions** are now rare. They appear only on providers/datasets
where the discovery endpoint does not list a particular dimension (e.g. some
Eurostat dataflows, or ISTAT dataflows where the hub leaves a dimension empty
and the SDMX fallback times out). The CLI flags these inline:

```
REF_AREA  –  not in contentconstraint — use: opensdmx values <df> REF_AREA
```

When you see `–`, run the suggested `opensdmx values <df> <DIM>` to get the
codes from the codelist (the theoretical universe — verify with a probe `get`
before scaling, since not every code in the codelist is necessarily populated
in the dataflow).

The table view truncates each dimension to a 3-code sample. For the **full list of
codes per dimension**, use `--output json` and write it to a file, then query the file:

```bash
# summary: object keyed by dimension → {n_values, codes, source, [hint]}
opensdmx --output json constraints PRC_HICP_MANR > /tmp/c.json
# → {"freq": {"n_values": 1, "codes": ["M"], "source": "constraint"}, "geo": {...}, ...}

# all codes + labels for one dimension: array of {id, name}
opensdmx --output json constraints PRC_HICP_MANR coicop > /tmp/coicop.json
# → [{"id": "CP00", "name": "All-items HICP"}, {"id": "CP01", "name": "Food and non-alcoholic beverages"}, ...]
```

Each dimension entry has a `source` field: `"constraint"` (codes returned by
the endpoint) or `"missing"` (dim absent from the response). Missing entries
include a `hint` field with the exact `opensdmx values …` command to run.

Useful `jq` patterns (on the saved files, so the API is called once):

```bash
# list all dimension names
jq 'keys' /tmp/c.json

# how many codes one dimension has, and the first few
jq '.geo.n_values' /tmp/c.json
jq -c '.geo.codes[:10]' /tmp/c.json

# check whether specific codes are present
jq '.geo.codes | index("IT") != null' /tmp/c.json

# number of values per dimension (only those exposed by constraint)
jq -c 'to_entries[] | select(.value.source=="constraint") | {dim: .key, n: .value.n_values}' /tmp/c.json

# list dimensions missing from the discovery endpoint (need a follow-up `values` call)
# Note: for ISTAT this is usually empty; it lists the dimensions the hub left empty
# when the SDMX fallback timed out. Useful on Eurostat dataflows where
# contentconstraint occasionally omits large geo lists.
opensdmx --output json constraints NAMA_10_GDP --provider eurostat | jq 'to_entries[] | select(.value.source=="missing") | {dim: .key, hint: .value.hint}'

# find a code by label (case-insensitive)
jq -c '.[] | select(.name | ascii_downcase | contains("food")) | {id, name}' /tmp/coicop.json
```

For a single dimension, `--grep` does the same filtering inside the CLI, with no file:
`opensdmx constraints PRC_HICP_MANR coicop --grep food`.

Step 2 — get dimension order and structure:
```bash
opensdmx info PRC_HICP_MANR
# (no --provider needed for Eurostat, it's the default)
```

`opensdmx values` returns the **full codelist** (all theoretically possible codes),
not the codes actually present. Use it only when you need labels for codes you already
know are valid and `opensdmx constraints` doesn't provide enough detail.

**Never use `opensdmx values` to validate filter codes** — that is what `opensdmx constraints
<df> <dim>` is for. A code present in the codelist may return no data if it doesn't exist in
this specific dataflow: `CL_UNIT` carries 759 codes, of which `PRC_HICP_MANR` uses exactly one
(`RCH_A`).

**Since v0.21.0 the output says so.** When the dataflow's constraints are already cached,
`values` adds an `in_dataflow` column (`true`/`false`; `null` in JSON/CSV when unknown) and a
footer with the coverage count; otherwise it prints a pointer to `constraints`. Both paths are
local — `values` makes **no extra network call** and stays as cheap as before.

```
$ opensdmx values PRC_HICP_MANR unit --grep "RCH_A|MEUR_KP"
│ MEUR_KP     │ Million euro at constant prices  │ no  │
│ RCH_A       │ Annual rate of change            │ yes │
1 of 759 codes are present in this dataflow (cached constraints). Just those: opensdmx constraints PRC_HICP_MANR unit
```

That annotated view is the reason to use `values` at all when exploring: it shows the whole
codelist *with* the valid codes marked, while `constraints` shows only the valid ones.

**Filter names (v0.15.0+).** Dimension names match case-insensitively, and `-` and `_`
are equivalent — `--na-item`, `--na_item` and `--NA_ITEM` all reach `NA_ITEM`. A name
matching no dimension is a hard error listing the available ones, often with a
suggestion:

```
Error: unknown dimension(s): 'geoo' (did you mean 'geo'?). Available: freq, unit, na_item, geo
```

Read that list and retry — do not ignore the error. Before v0.15.0 an unrecognised
filter was dropped with a warning on stderr and the query ran **unfiltered**, so stdout
carried more data than requested with no signal in it.

**Codelist hierarchy (library API).** When a codelist is hierarchical or ordered, the
Python accessor `opensdmx.get_codelist_hierarchy(ds, dim)` returns `(id, name, parent,
order)` — useful to filter by geographic level, roll up child→parent, or sort in the
official sequence. `parent`/`order` are populated when the provider supplies them
(notably ISTAT territorial codelists like `CL_ITTER107`) and null otherwise (e.g. flat
Eurostat codelists). It shares the same cache as `values`/`--labels`, so it adds no extra
request when the codelist is already cached.

### ISTAT flow

ISTAT keeps the `info` → `constraints` → `get` shape, with `values` as an
optional sidecar for code labels. The SDMX REST endpoint has a strict ~13 s
rate limit, but `opensdmx constraints` for ISTAT now goes through the
StatKit Data Browser hub: every dimension (including `REF_AREA` with
~8,000 comuni) is returned in sub-second time, even on 11-dimension
datasets that previously timed out on `availableconstraint`. Some codes
still carry version/date suffixes (`LBIRTH_FROM2017`, `POP_1JAN2021`) that
may need stripping when filtering.

Before committing to a request on this provider, `--explain` prints the plan and
makes none: cached steps are `[cached]`, the first request that is not cached is
`[would fetch]`, and the run stops there. `opensdmx get <ID> <filters> --explain`
is the free way to see the exact URL a filter set would send.

For the full step-by-step walkthrough, territory codes, the hub fast path,
the legacy SDMX REST fallback, and ISTAT-specific quirks, see
[references/istat-flow.md](references/istat-flow.md).

### Extract from both flows

Parse the output and extract:
- **Dimension list** in order (position matters for URL construction later)
- **Available codes** for each dimension, with descriptions
- **Time range** (StartPeriod / EndPeriod) — see the note below on how to get it
- **Dimensions with more than one available value** (these are the meaningful filters)

> **Getting the time range.** The `constraints` output does **not** include
> `TIME_PERIOD` — verified on both Eurostat and ISTAT, where the time dimension is
> absent from the content constraint. To fill StartPeriod/EndPeriod, probe the data
> with two lightweight calls (one observation per series, not a full download):
>
> ```bash
> opensdmx get <ID> <minimal filters> --first-n 1   # earliest period
> opensdmx get <ID> <minimal filters> --last-n 1    # latest period
> ```
>
> This probe works on every built-in provider **except World Bank** (its `last_n`
> column is ✗ in `opensdmx providers`); for World Bank, read the period range from
> the returned data instead.
>
> **ISTAT caveat.** The probe only works on a **published cell**: filter to a code
> combination that actually exists. Explicit the single-value dimensions (e.g.
> `--FREQ A`) — if left out they end up empty in the key and the request 404s. And
> **do not rely on cross-cutting totals**: many ISTAT dataflows (e.g. `25_74`, which
> crosses several citizenship/age dimensions) never publish the "all-TOTAL" cell, so
> a fully-aggregated key returns 404 even though `first_n`/`last_n` are supported.
> Verified working end-to-end on a clean dataflow, e.g.:
>
> ```bash
> opensdmx get 22_315_DF_DCIS_POPORESBIL1_24 --provider istat \
>   --FREQ A --REF_AREA IT --DATA_TYPE BEG --SEX 9 --first-n 1   # → 2019
> ```

---

## Phase 3 — Presentation: explain the dataset to the user

Synthesize what you learned in Phase 2 into a clear, human-readable summary.
The goal is for the user to understand the dataset without knowing SDMX.

Structure your summary like this:

### What the dataset contains
Describe the subject matter in plain language.

### Granularity
- **Geographic**: national only? Regions? EU countries? Global?
- **Temporal**: what years are available? Annual, monthly, quarterly?

### Key dimensions to filter
List only the dimensions with more than one available value that are meaningful
for the user's question. For each, show the options in plain language:

```
- **Country** (GEO): IT (Italy), DE (Germany), FR (France)… 35 countries
- **Indicator** (INDIC_DE): live births (GBIRTHS), deaths (DEATH),
  crude birth rate (CNBIRTHS), total fertility rate (TOTFERRT)…
- **Period**: 1960 to 2024, annual frequency
```

For dimensions with only one available value, mention them briefly:
"Other dimensions have a single fixed value and are included automatically."

### Estimated size
Give a rough sense of scale: "Downloading everything (all countries + all indicators +
all years) would give you approximately X rows." This helps the user decide how to filter.

### Invitation to choose

End with a clear prompt:

```
How would you like to proceed?
- Do you want data for a specific country or a European comparison?
- Which time period are you interested in?
- Are there any dimensions you want to filter?

Tell me what you want and I'll build the query.
```

---

## Phase 4 — Data retrieval: after the user decides

Once the user has specified their choices, build the query and fetch the data.

### Building the query — critical rules

1. **Dimension order must match the `opensdmx info` output exactly.** Never guess the order.
2. **Use only codes confirmed by `opensdmx constraints`** (or codes marked `in_dataflow: true`
   by `opensdmx values`, which reads the same constraints), never unmarked codes from
   `opensdmx values` or other sources. Providers often return 404 or empty results for invalid codes.
3. **For dimensions with a single available value**, include that value — don't skip them.
4. **For unfiltered dimensions** (user wants all values), use `.` as wildcard.

Note: Eurostat dimension flags are lowercase (`--geo`, `--coicop`, `--freq`).
ISTAT dimension flags are uppercase (`--REF_AREA`, `--DATA_TYPE`, `--FREQ`).

### Human-readable labels (`--labels`)

The data returned by `opensdmx get` contains only **codes** (`geo=IT`, `sex=T`).
Add `--labels` to append a sibling `<DIM>_label` column with the human-readable name
for each code, resolved from the codelist in the provider's language:

```bash
opensdmx get NAMA_10_GDP --geo IT --sex T --labels --last-n 1
```

This adds `geo_label` ("Italy"), `sex_label` ("Total"), etc. alongside the original
code columns (codes are preserved, not replaced). The label column name mirrors the
data column case + `_label` (`geo` → `geo_label`, `ITTER107` → `ITTER107_label`).

**Always prefer `--labels` when showing data to the user or building tables/charts** —
never present raw codes when readable labels are available. The flag is also persisted
in the YAML query file (`--query-file`) and honored by `opensdmx run`.

### Bulk download — large datasets without REF_AREA filter

When the user wants **all territorial units** (all comuni, all regions, all countries)
without filtering REF_AREA, use `--yes` to trigger a single wildcard REST request
instead of chunking:

```bash
opensdmx get 22_315_DF_DCIS_POPORESBIL1_24 --provider istat \
  --FREQ A --DATA_TYPE BEG --SEX 9 --start-period 2024 --end-period 2024 \
  --yes --out /tmp/all_comuni.csv
```

Without `--yes`, the CLI detects that the dataset has many series and stops with a
warning. With `--yes`, it builds a single wildcard URL (e.g. `data/{df_id}/A..BEG.9`)
and fetches everything in one call — typically much faster than looping on chunks.
On Eurostat and Comext a wildcard can hit the 5-million-cell limit: see the next section.

### Too-large or non-CSV answers

Some providers refuse or defer a query that is too big. Read the error and narrow the
request; do not retry the same call in a loop.

- `HTTP 413` is followed by a `Hint:` line (in `get`, `run` and `plot`): the provider's own
  advice where declared, otherwise a generic "more filters or a shorter period" hint. Eurostat
  and Comext refuse above 5 million estimated cells (the product of the codes matched
  in each dimension): add filters, especially on large dimensions (Comext `product`
  has over 40,000 CN8 codes), or shorten the period. The OECD blocks `--last-n` /
  `--first-n` on some very large dataflows: drop them and use `--start-period`.
  Bundesbank's 413 means the data is being generated: retry the same request later.
- `Error: The provider is preparing this extraction asynchronously (request id …)`
  — Eurostat queued the query (roughly 500,000 to 5 million cells, or too many
  requests from the same IP). Narrow the filters, or retry later.
- `Error: Expected CSV data but the provider returned …` — the body was not CSV; the
  message shows its first characters. Read them: they usually name the problem.

A ZIP answer is unpacked and its CSV files are read, up to 1 GB expanded; a ZIP with no
CSV inside stops with an error listing its files. No provider is known to zip the SDMX-CSV
the CLI asks for: Bundesbank zips only its own BBK-CSV format, and only on request.

### Step 1 — Verify with a preview (last observation)

Before fetching everything, do a quick sanity check with `--last-n 1` to confirm
the query is valid and the data looks correct:

```bash
opensdmx get PRC_HICP_MANR --coicop CP00 --geo IT+DE+FR --start-period 2020 --end-period 2023 --last-n 1
```

`--last-n 1` returns the most recent observation per series (one row per country/dimension
combination), which is enough to verify the query structure without flooding the output.
Prefer `--last-n 1` over `--first-n N` for previews: it shows the most recent data
and produces far fewer rows when there are many series.

For ISTAT: use a narrow time range (1–2 years) as preview.

Show the user those few rows and confirm the data makes sense (right columns, right units,
no unexpected flags). A one-line comment is enough: "Query works — here is the latest observation per series."

### Step 2 — Provide the download URL

Build and show the equivalent curl command so the user can download the full dataset
independently, without relying on the CLI:

**Eurostat URL pattern:**
```
https://ec.europa.eu/eurostat/api/dissemination/sdmx/2.1/data/{dataflow_id}/{dim1.dim2...}/ALL/?startPeriod={start}&endPeriod={end}&format=SDMX-CSV
```

Dimension values in the path must follow the exact order from `opensdmx info`,
with `.` for unfiltered dimensions and `+` for multiple values.

**Example:**
```bash
curl "https://ec.europa.eu/eurostat/api/dissemination/sdmx/2.1/data/APRO_CPNH1/A.I2200.AR./ALL/?startPeriod=2014&endPeriod=2023&format=SDMX-CSV"
```

**ISTAT URL pattern:**
```bash
curl -s \
  -H "Accept: application/vnd.sdmx.data+csv;version=1.0.0" \
  "https://esploradati.istat.it/SDMXWS/rest/data/{dataflow_id}/{dim1.dim2...}?startPeriod={start}&endPeriod={end}"
```
Without the `Accept` header ISTAT returns XML. `endPeriod` has an off-by-one
bug: the raw URL also returns the period after N, so filter `TIME_PERIOD` after
download (`opensdmx get --end-period N` already stops at N). Dataflows with an `EDITION`
dimension return every edition stacked when it is left empty: pin it, and never
pick the latest by sorting the codes as text; parse the release date from the code instead (`2026M9G1` sorts after
`2026M10G1`). See [references/istat-flow.md](references/istat-flow.md) for details.

### Step 3 — Ask the user what to do next

End with a short, clear question:

```
Would you like me to download and save the full dataset locally for analysis?
If yes, tell me where to save it (e.g. /tmp/data.csv) or I'll use a default path.
I can then run a quick analysis: row count, top values, time range, flagged records.
```

If the user says yes, download with `--out <path>` and run a quick analysis
(row count, top values, time range, any missing/flagged data worth noting).

### Step 4 — Offer to save the query as a reusable template

After a successful download, always ask the user if they want to save the query:

```
This query worked well. Would you like to save it as a YAML template so you can
re-run it later without remembering all the parameters?

  opensdmx get <id> [filters] --out data.csv --query-file my_query.yaml

The YAML captures provider, dataset, filters with human-readable descriptions,
and time range. To re-run it later:

  opensdmx run my_query.yaml
  opensdmx run my_query.yaml --out fresh_data.csv

The file is also useful for version control and sharing with colleagues.
```

Always suggest a meaningful filename (e.g. `unemployment_eu_2020_2024.yaml`,
`gdp_annual_eurostat.yaml`) based on the dataset and filters used.

### Step 5 — Offer metadata and README

After downloading, always ask the user two optional extras:

```
Two optional extras:
1. **Full metadata**: do you want the complete list of codes and labels for each
   dimension (e.g. all country names, all flag meanings)? I can extract them from
   the opensdmx cache and save them as a companion file (e.g. `metadata.csv`).
2. **README**: do you want a `README.md` that documents the dataset schema —
   columns, dimension codes with labels, flag meanings, units, and source URL?
   Useful if you plan to share the data or revisit it later.
```

If the user says yes to **metadata**:
- Run `opensdmx constraints <dataflow_id> <dim>` for each dimension with more than
  one value to get the full code → label mapping.
- Combine all dimensions into a single metadata file with columns:
  `dimension`, `code`, `label`.
- Save it alongside the data file (e.g. `tomato_production_metadata.csv`).

If the user says yes to **README**:
- Generate a `README.md` in the same folder as the data file.
- The goal is to make the output **verifiable** (check values against the source),
  **evaluable** (judge quality and scope), and **repeatable** (reproduce from scratch).
- Follow the full template in [references/readme-template.md](references/readme-template.md).
  In summary, include:
  - Files produced (table)
  - One section per source dataflow: ID, provider, filters with labels, unit,
    last update date, and the exact download URL
  - Derivations: join keys, filters applied after download, computed columns
    with explicit formulas (not prose)
  - Column schema: name, type, description, unit for every column in the output
  - Flag legend: only flags actually present in the data, with row counts
  - Coverage table when geographic or categorical gaps exist
  - Caveats: scope limitations, reporting lags, known biases

### Step 6 — Visualization

After downloading data, offer to create charts using `opensdmx plot`.
The plot command uses plotnine (Python's ggplot2) and accepts both dataflow IDs
and local files (.csv, .tsv, .parquet).

For the complete visualization reference — Grammar of Graphics concepts, data
preparation rules, DuckDB examples, iterative chart quality loop, and common
fixes — see [references/visualization.md](references/visualization.md).

**Supported chart types** (via `--geom`):
- `line` (default): line chart with points — best for time series
- `bar`: vertical bar chart — best for comparing values across categories over time;
  with `--color` produces stacked bars
- `barh`: horizontal bar chart — best for rankings; bars are automatically sorted
  by value (lowest at bottom, highest at top)
- `point`: scatter plot — best for correlations between two numeric variables

For other chart types not supported by `opensdmx plot` (heatmaps, grouped/dodge bars),
write a short Python script using plotnine directly.

For DuckDB installation and common data-prep patterns, see
[references/duckdb-setup.md](references/duckdb-setup.md).

Key points:
- Always prepare data with DuckDB before plotting (separate units, limit series,
  remove aggregates, use year strings for annual data)
- After generating a chart, read the image and evaluate it — if it's not good,
  fix it yourself before showing the user
- Multiple focused charts are better than one overloaded chart

### Step 6b — Maps (Eurostat and Comext only)

When the user asks for a map, or the data is regional and a map would read better
than a chart, and the provider is **Eurostat** (or **Comext**, `-p comext`, for flow
maps; its partner codes are ISO, `GR`/`GB` → `EL`/`UK`): build a single self-contained HTML
page with [eurostat-map](https://github.com/eurostat/eurostat-map). Eurostat `geo`
codes are the NUTS IDs the library draws, so no code translation is needed. No
opensdmx command is involved beyond `get`: DuckDB shapes the data, the HTML is
written from a template.

Key points:
- One value per region: fix every dimension except `geo`, pick **one** time period
  (`--last-n 1` mixes years across series), keep one NUTS level (code length).
- Choropleth for rates and shares, proportional symbols for counts and totals,
  size + colour symbols for a total and a rate together, flow maps for
  origin-destination data (Comext trade), callout notes for the region that
  carries the message.
- Replace exact zeros with `1e-9`: eurostat-map treats 0 as missing and, on
  symbol maps, stops colouring every circle after it.
- The only deliverable is the HTML. PNG and SVG come from the library's own
  `exportMapToPNG()` / `exportMapToSVG()` behind two buttons in the page: no
  executable to install.
- Colours: viridis (5-6 classes) for sequential data, RdBu with a break on the
  midpoint for diverging data, no-data grey `#969696`.
- Overseas regions (Canarias, Açores, French DOM, Malta): never `.insets('default')`,
  which covers eastern Europe; use the inset column layout in the reference, and
  call `.insets()` last, after data and colours.
- If a browser automation tool is already available, render the page and check the
  screenshot before handing it over; tell the user the page needs internet access
  for the library and NUTS geometries.
- Other providers (ISTAT, OECD, World Bank...) use territorial codes that do not
  match NUTS IDs: this recipe does not apply to them.

Full recipe — data prep, HTML template, export, insets, colour rules with sources
and measured contrast, verification, pitfalls — in
[references/maps.md](references/maps.md). Other map types:
[maps-symbols.md](references/maps-symbols.md),
[maps-flow.md](references/maps-flow.md),
[maps-annotations.md](references/maps-annotations.md).

---

## Key principles

**One dataflow that answers the question is the answer — stop there**
Once a single dataflow, filtered as the question requires, returns the figures the
user asked for, present them. Do not fetch sibling dataflows, extra breakdowns or
longer series to enrich an answer nobody asked to enrich: each extra download and
each extra pivot costs minutes, and the user has not chosen it. Name what else is
available (a breakdown by category, a historical series, a related observatory) as
one-line options at the end, and let the user pick. The same rule holds when the
user cannot reply (non-interactive run): answer with the one query, list the
options, and stop. A second dataflow fetched "to confirm" or "to cross-check" the
first is enrichment too: one filtered query from one dataflow is the answer, and the
figures are what the provider publishes — they do not need a second source to be
believed. The only reasons to open a second dataflow are that the first does not
carry the measure asked for, or that the user explicitly asked for a cross-check.

**Negative results are valid — never force a match**
The discovery phases handle the "zero results" case (paginate, change keyword,
offer semantic search). But the more insidious case is when results *exist* yet
none actually matches the concept the user asked for at the required granularity
— unit, geography, population, time frequency. When that happens, **say so
plainly**: *"No SDMX dataflow exposes this indicator"*. Do not present a
superficially-similar dataflow as if it answered the question — a national
contractual-wage **index** is not a regional average gross **salary in euro**; a
one-off graduate-cohort survey is not a decade-long time series. For each
near-candidate you discarded, state concretely *why* it fails (wrong unit, wrong
territorial level, different population, not a time series). If you know the data
exists in a non-SDMX source (e.g. a national statistical release, a tax-authority
open-data file), name it as such, out of band. Returning the truth "this does not
exist here" is a correct, complete answer — never rationalise a weak candidate
into a recommendation to avoid an empty result.

Before declaring a gap for **Italian social-security data** (pensions, employees,
wages/RAL, companies, unemployment benefits — often by region), check
`--provider inps`: the INPS observatories are now reachable through opensdmx, and
they carry region-level series that ISTAT's SDMX does not (e.g. average annual
gross wage — *retribuzione media annua* — by region).

**Always explain the indicator — never assume prior knowledge**
After presenting any results, always include a plain-language explanation of the
key indicator(s) used. Do not assume the user knows what GNI, PPP, HICP, or any
other acronym means. For every indicator shown:
- State in one sentence what it measures
- Explain how it differs from similar concepts the user might know (e.g. GNI vs GDP)
- Clarify the unit and any methodological choice that affects interpretation
  (e.g. "Atlas method" vs PPP, constant vs current USD)

This applies even when the indicator name seems obvious. A user who asks
"which are the poorest countries?" may not know what GNI is, even if they
implicitly agree with using it as a proxy for poverty.

Place this explanation immediately after the data summary, before any offer
to download or visualize.

**One question, several readings — name them before choosing**
Many everyday questions map to more than one published measure: "how much did
prices rise in 2025" can be the annual-average change or the December-on-December
change; "unemployed in June" can be seasonally adjusted or raw; "house prices" can
be an index or a level, nominal or deflated. When the dataflow carries more than one
reading of the same question, say so in one line *before* the figure, give one
reading as the headline with the reason for choosing it, and give the other reading's
value too when it comes from the same filtered query. Never let the user discover
from a footnote that a different, equally official number exists.

**Proposals, not lists**
When presenting dataflow candidates, reason about each one: explain why it might or
might not answer the question, what its limitations are, and which one you'd recommend.
The user should feel guided, not overwhelmed.

**Make filter choices coherent with the user's intent**
Match the granularity of each dimension to what the user actually asked for.
For any dimension, SDMX codelists typically contain both **individual units** and
**aggregate codes** that group them. These two levels must never be mixed silently.

The rule: when the user asks for "all X", return individual-level codes only.
If aggregates exist in the data, exclude them — or present them separately with an
explicit label explaining that they are groupings, not individual units.

If an aggregate is useful as a reference (e.g. a total or average alongside individual
values), propose it explicitly and let the user decide whether to include it.

**Moving filters to another dataflow or provider: map meanings, not codes**
When the user asks to repeat a query on another dataflow ("the same on OECD"),
never copy the codes: Eurostat `IT`, `Y15-24` become OECD `ITA`, `Y15T24`. Map
each source code by its label against the target's `opensdmx constraints`, not
against its codelist: a code can exist in the codelist and be absent from the
dataflow (`values` shows it as `in_dataflow = false`), and then the query returns
nothing. Report three groups: clear matches; near matches that change the meaning,
kept out (an open class such as "15 years or over" is not "15 to 74"); codes with
no counterpart. Also say when the measure itself differs (a count is not a rate).
Example, Eurostat `UNE_RT_A` → OECD `DSD_LFS@DF_IALFS_UNE_M`, age: one clear match
out of seven, although the OECD codelist has all seven intervals.

**Explain dimensions in plain language**
Translate SDMX dimension IDs into human concepts:
- `CITIZENSHIP_MOTHER` → "mother's citizenship"
- `DATA_TYPE: LBIRTH` → "live births (absolute count)"
- `GEO: IT` → "Italy"
- `INDIC_DE: GBIRTHS` → "live births"
- `INDIC_DE: CNBIRTHS` → "crude birth rate (per 1,000 inhabitants)"
Never show raw codes without an explanation.

**Explore all columns, not just the value column**
When the preview arrives (Step 1 of Phase 4), look at all columns in the response,
not just the observation value. SDMX datasets often include extra columns that affect
interpretation: quality flags, confidentiality markers, unit multipliers, notes.
For each non-obvious column, check what values are present and explain their meaning
to the user. For example:
- `OBS_FLAG` or `OBS_STATUS`: quality/availability flags — look up what each code means
  in the context of that provider (`b` = break in series, `e` = estimated, `n` = not
  significant, `u` = unreliable, `p` = provisional, etc.)
- `UNIT_MULT`: multiplier applied to the value (e.g. `3` means values are in thousands)
- `CONF_STATUS`: confidentiality status
- `NOTE_*`: free-text annotations attached to specific dimensions

Don't hardcode these — inspect what columns are actually present in the data and
explain the ones that are populated. Skip columns that are entirely empty.

**Provider-specific quirks**

Run `opensdmx providers` for a machine-readable overview — the `constraints` and
`last_n` columns reflect verified test results and tell you which exploration flow
fits the target provider.

The full capability matrix (Eurostat, Comext, ISTAT, ISTAT HVD, INPS, ECB, OECD, INSEE, Bundesbank, World
Bank, ABS, BIS, IMF, ILO, UNICEF, Derzhstat, BFS, TÜİK), dimension flag casing, territory code conventions, and what
to do when `constraints` or `last_n` are unsupported, are documented in
[references/providers.md](references/providers.md).

Two providers have flows that diverge enough to deserve their own walkthroughs:

- **ISTAT** — rate limit, suffix patterns, mandatory `constraints` step, territory
  codes: [references/istat-flow.md](references/istat-flow.md)
- **World Bank** — single-dataflow architecture (`WDI`), alpha-3 country codes,
  known issue #5: [references/worldbank-flow.md](references/worldbank-flow.md)

Maps of Eurostat data (self-contained HTML with eurostat-map):
[references/maps.md](references/maps.md), with sub-references for symbols, flows
and annotations.
