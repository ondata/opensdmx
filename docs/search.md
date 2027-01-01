# Dataset search: how it works and what was measured

How `opensdmx search` finds a dataflow, why it is shaped this way, and what the measurements say. This is design rationale and a running record of the evidence — the runnable parts live in `src/opensdmx/discovery.py`, `src/opensdmx/embed.py`, and `src/opensdmx/categories.py`.

Companion documents: [Dataflow descriptions for semantic search](descriptions.md) for where the descriptive text comes from, and [Architecture](architecture.md) for the module layout.

## Current state (v0.22.3)

Both paths described below ship today. Concretely:

- **Keyword search needs nothing.** It reads the local dataflow cache and works offline for every provider.
- **Semantic search runs on [Ollama](https://ollama.com) with `nomic-embed-text-v2-moe`.** The model is a constant in `embed.py`; there is no flag, environment variable or fallback backend. The semantic commands also need the `[semantic]` extra (`pip install "opensdmx[semantic]"`, or `uv tool install "opensdmx[semantic]"` for a uv tool install), and a reachable Ollama server; without either the command fails and points you back to the keyword path.
- **The semantic index is built on demand, per provider**, by `opensdmx embed`, into `<cache>/<provider>/embeddings.parquet`. Every provider can be indexed. Nothing is precomputed and nothing ships in the package.
- **What differs per provider is the corpus, not the capability.** `df_prose` — the largest source of text by far — is read from a `data/descriptions/<provider>.parquet` shipped inside the wheel, and today only `istat.parquet` exists. Elsewhere the embedded document falls back to id, title and category context. The measurements below were run on ISTAT and should be read as the ceiling, not as a per-provider promise.
- **Latency**, ISTAT, 4,896 dataflows: about 10 s on the first query of a session (Ollama loading the model), then ~1 s. The cost is the model load, not the similarity maths.
- **Flags are not shared between the two paths.** Under `--semantic` only `--n` and `--grep` apply; `--category`, `--page` and `--all` belong to the keyword path.

The rest of this document explains why it is shaped this way and what the numbers say.

## The problem search has to solve

A user asks for "how many people live in Italy" and the catalogue answers with 4,896 ISTAT dataflows whose titles read `Coltivazioni`, `Superfici e produzione - dati in complesso`, `Lazio`, `Età di lei e di lui`. Titles alone carry very little: many are leaf labels that only make sense under their parent topic, and SDMX `<common:Description>` — the field that should hold the long text — is not populated by every provider (ISTAT does not populate it at all).

So search cannot be "grep the title". Every improvement below is about finding more text to match against, or matching it better.

## The two paths

| | keyword | semantic |
|---|---|---|
| command | `opensdmx search <words>` | `opensdmx search --semantic <question>` |
| entry point | `discovery.search_dataset` | `embed.semantic_search` |
| method | case-insensitive token match, AND with OR fallback, BM25 ranking | cosine similarity over embeddings |
| requires | nothing (local cache only) | Ollama running + `opensdmx embed` run once |

### What each path indexes — they are not the same text

This asymmetry matters for any comparison between the two, and is easy to miss:

| text | keyword | semantic |
|---|---|---|
| `df_id` | yes | yes |
| `df_description` (the SDMX `Name`) | yes | yes |
| `cat_context` (category names) | yes, without the scheme | yes, with the scheme |
| `parent_title` (ISTAT parent dataflow) | yes | **no** |
| `df_prose` (harvested reference metadata) | **no** | **yes** |
| `df_keywords` (`LAYOUT_DATAFLOW_KEYWORDS`) | **no** | **yes** |
| `df_notes` (`DATAFLOW_NOTES`) | **no** | **yes** |

On ISTAT the gap is at its widest: `df_description` averages a handful of words, while `df_prose` averages ~1,600 characters and covers 81% of the catalogue. The harvested prose ships inside the package (`data/descriptions/istat.parquet`, 109 KB) and is read offline — but only by the embedding path.

### The keyword scorer

Tokens are combined with AND; if that returns nothing, it falls back to OR so a single unmatched token cannot wipe out the result set. That decides *which* dataflows are candidates. The ranking is **BM25** (`src/opensdmx/ranking.py`), built over the whole catalogue and applied to the candidates.

The scorer it replaced awarded, per token, `+3` in `df_id`, `+2` in the first 60 characters of the title, `+1` **per occurrence**, `+1` in the category context. It had two defects that set a hard ceiling on the keyword path: **all words weighed the same** (a match on "per" counted like a match on "consumi"), and **occurrences were summed with no length denominator**, so the score grew with document length rather than with relevance. BM25 fixes both by construction — `idf` down-weights common terms, `b` normalises for length. The field boosts survive, rescaled to the BM25 unit.

Function words ("how", "quanto", "per") take no part in the ranking: see the 2027-01-01 measurement below.

Two details worth recording. Tokenisation deliberately splits on the underscore: `\w` would swallow it and turn `UNE_RT_M` into a single term, so no query could ever match an id exactly. And a query token with no exact match in the vocabulary expands to the terms it *prefixes*, at half weight — without that, BM25 would silently kill prefix search (`search comun` on ISTAT: 605 results before, 0 with whole-token BM25 alone).

## What has been measured

The project's rule on search is to measure before implementing. Twice now, that has changed the design.

### 2026-07-20 — category context (issue #52, shipped in v0.17.0)

The proposal was to derive a parent title from the ISTAT id pattern `{parent}_DF_{dsd}_{n}` and add it to the searchable text. Measured first: on the 3,460 ISTAT dataflows having both a parent and a category, the parent title **is** the category name in 51% of cases and is contained in it in a further 4%. An ISTAT-specific id parser would have rebuilt data the catalogue already carries.

Implemented instead: match against the category names from the local category cache (populated by `opensdmx tree`), which is provider-neutral. The 45% where the parent says something genuinely different — typically the vintage — remains uncovered.

### 2026-12-24 - parent title, display only (issue #58)

The remainder left by #52, measured on the ISTAT catalogue cached on 2026-12-08 (5,066 dataflows). Rows sharing both title and primary category: 688, in 254 groups. With the parent title shown: 216, in 104 groups. Of the 156 groups it separates, 72 differ only by period or regulation and 84 by subject, across 55 parents, so a fix limited to a few families would miss most of them.

The parent title is shown, not searched: results, order and scores do not change. It is skipped when the title or the category already contains it.

### 2026-12-24 - parent title, searched too

Keyword path only, same catalogue, before and after adding the parent title to the matched text:

| test | before | after |
|---|---|---|
| ISTAT gold set, 54 queries, MRR | 0.165 | 0.166 |
| ISTAT gold set, S@10 | 25.9% | 25.9% |
| 271 queries: the gold set plus its Italian 2-3 word combinations, right answer in the top 10 | 103 | 103 |
| 484 ambiguous dataflows, title + 2 parent words, S@10 | 62.4% | 98.8% |

- The ambiguous test is an upper bound, since its queries are built from the parent title. The gold set shows no gain: it holds few leaf-titled dataflows.
- **The parent does not switch the any-word fallback off.** A first version did, and `cittadini stranieri residenti` lost its right answer (rank 2, then absent): two unrelated dataflows matched every word only because their parent is called "Stranieri residenti e condizioni di vita". Now, when every word matches only with the help of the parent title, partial matches stay in the list and BM25 orders them. No right answer disappears in the 271 queries.
- The cost is longer lists: `popolazione residente` goes from 93 to 200, `matrimoni veneto` from 89 to 109, with the right dataflow now first.

### 2026-12-25 - harvested prose and ISTAT keywords in the keyword path: not adopted

Both texts are read by the semantic path only. Measured offline on the ISTAT catalogue of 2026-12-24 (5,099 dataflows, 4,116 with prose, 144 with `LAYOUT_DATAFLOW_KEYWORDS`), gold set of 54 queries over 27 needs. The interval is a 95% bootstrap by need, on the MRR difference.

| variant | MRR | S@10 | interval |
|---|---|---|---|
| current | 0.166 | 25.9% | |
| keywords added to the text | 0.157 | 25.9% | -0.028 to +0.001 |
| prose added to the text | 0.138 | 24.1% | -0.107 to +0.049 |
| prose scored apart, weight 0.1 | 0.167 | 25.9% | -0.000 to +0.004 |
| prose scored apart, weight 0.25 | 0.136 | 24.1% | -0.078 to +0.005 |
| prose scored apart, weight 0.5 | 0.131 | 22.2% | -0.090 to +0.004 |
| prose only when fewer than 1, 10 or 30 results | 0.166 | 25.9% | no change |

- No variant gives a gain worth shipping, although the gold set was compiled by matching the prose too, which favours it.
- Prose helps some queries (`quanto si spende per la sanità`, rank 24 to 5 at weight 0.25) and hurts others (`quanti reati vengono denunciati`, 1 to 21).
- **The fallback was not really tested**: no gold query returns fewer than 30 results. The median list is 2,324 rows, because sentence-like queries fall back to any-word matching.

### 2027-01-01 - function words ignored in the ranking

`idf` was expected to take care of stopwords. It does so only when they are common in the corpus, and titles are noun phrases: on Eurostat "how" occurs in one dataflow out of 7,771, inside the id `ISOC_SK_HOW_I`, so it had the highest weight of the query and put that dataflow first on every "how much ..." search. Removing the id boost is not enough. The ranking now ignores a short list of Italian and English articles, prepositions, auxiliaries and question words (`FUNCTION_WORDS` in `ranking.py`).

Keyword path, same candidates, only the order changes. The interval is a 95% bootstrap by need on the MRR difference.

| variant | ISTAT MRR | interval | Eurostat MRR | interval |
|---|---|---|---|---|
| before | 0.170 | | 0.158 | |
| no id boost | 0.173 | 0.000 to +0.010 | 0.158 | no change |
| **short list, 114 words (shipped)** | **0.229** | +0.012 to +0.118 | **0.158** | -0.001 to +0.002 |
| Snowball lists, 424 words | 0.245 | +0.018 to +0.138 | 0.159 | -0.001 to +0.004 |
| stopwords-iso lists, 1,805 words | 0.245 | +0.018 to +0.138 | 0.134 | -0.058 to -0.001 |

- The short list was written after seeing some of the queries. The Snowball lists were not written for this project and confirm the gain. Their margin over the short list on ISTAT is one query, `giovani che non studiano e non lavorano` (8 to 1).
- The longest list also drops topic words such as "work", hence the loss on Eurostat.
- On ISTAT 9 queries improve and 2 get worse: `quanto si spende per la sanità` goes from 24 to 1, `road accident fatalities in Italy` from 33 to outside the top 50.
- On Eurostat the noise is gone from the top, but the right answer does not rise: the words of a naive question are not in the titles.
- A word with an underscore is an id, so the "A" of `UNE_RT_A` is kept. A query made only of function words is ranked on all of them.
- Queries in other languages are unchanged, except for words that are spelled the same.

### 2026-08-10 — keyword vs semantic retrieval

A retrieval-only eval, with no agent and no LLM judge: 27 information needs written blind in two physically separate passes (queries first with `gold: null`, saved to disk; gold filled in afterwards), each in Italian and English, 54 queries, gold as a *family* of df_ids, single deep cutoff of 50 for every arm.

Five arms, on ISTAT:

| arm | MRR | S@10 |
|---|---|---|
| A — current keyword | 0.073 | 16.7% |
| A′ — same scorer, extended text | 0.075 | 13.0% |
| A″ — BM25, extended text | 0.135 | 24.1% |
| **B — semantic (nomic-embed-text-v2-moe)** | **0.327** | **57.4%** |
| D — unweighted RRF of A and B | 0.231 | 46.3% |

What it establishes:

- **Semantic search wins by a wide margin** — 4.5× the current keyword path on MRR, and it finds the right dataflow in the top 10 for 57% of queries against 17%.
- **The advantage is not merely "more text".** Handing the harvested prose to the *current* scorer changes nothing (A′ ≈ A, within noise at n=54) because that scorer rewards long documents. Handing it to BM25 nearly doubles the baseline. But semantic still scores 2.4× BM25 **on identical text**, so a real part of the gap is the embeddings, not the corpus.
- **Cross-language is where lexical matching simply cannot compete.** ISTAT metadata is in Italian; on English queries the keyword path scores 0.012 and BM25 0.054, while semantic holds at 0.310 — the same level it reaches in Italian.
- **Register matters as much as language.** On technical phrasing BM25 recovers a lot of ground (0.237 vs 0.107); on natural phrasing it gains nothing at all (0.040 vs 0.041) while semantic scores 6×. When the user does not know the statistical vocabulary, refining word matching has nothing to work with.
- **Unweighted RRF hurts.** Fusing as equals with an arm that misses three times out of four drags down top ranks (0.231 vs 0.327). Note however that D has *fewer* misses than B: the flaw is the equal weighting, not the idea of a hybrid.

Caveats recorded with the result: the gold families were compiled with regex matching over `df_description || prose`, and `prose` is indexed by B and not by A, so **the construction bias favours the semantic arm** — B's margin should be read as an upper bound until a `doc-first` block is added. Absolute values are low for every arm, partly because gold families are narrow on generic needs; the comparison *between* arms is unaffected since the gold is identical for all.

### 2026-08-21 — BM25 replaces the scorer, measured on two providers

A second gold set was written for **Eurostat**, same protocol: 25 information needs and their queries written blind with `gold: null` saved to disk, gold filled in a second pass, family gold, one need discarded as undecidable → 24 needs, 48 queries. Eurostat metadata is English, so here `it` measures cross-lingual and `en` monolingual — the mirror image of ISTAT. Eurostat embeddings were built for the run, the first time the semantic arm has been measured on a provider **without** harvested prose.

MRR, before and after the change:

| | Eurostat | Eurostat `en` | ISTAT | ISTAT `it` |
|---|---|---|---|---|
| previous scorer | 0.086 | 0.172 | 0.073 | 0.133 |
| **BM25** | **0.161** | **0.320** | **0.169** | **0.325** |
| semantic | 0.241 | 0.308 | 0.327 | 0.343 |

What this establishes:

- **The defect was the formula, not the corpus.** Handing the extended text to the old scorer changed nothing (0.075 vs 0.073); handing it to BM25 doubles the baseline on both providers, whose corpora differ by an order of magnitude in length (Eurostat averages 23 tokens per document, ISTAT 208 with prose).
- **In the provider's own language the keyword path now matches the semantic one** — Eurostat 0.320 vs 0.308, ISTAT 0.325 vs 0.343 — with no model, no server and no index build. That is the case most users are in on most providers.
- **Cross-language remains unfixable lexically.** Italian queries on Eurostat score **0.000** across 24 queries before the change and 0.001 after. Only the semantic arm scores at all (0.174). No amount of term weighting invents words the document does not contain.
- **Semantic works on Eurostat without prose** (0.241, S@10 56%), which had been assumed weak. Longer titles (median 75 characters) and 99.9% category coverage carry it.
- **A weighted hybrid does not earn its complexity**: it ties the semantic arm on Eurostat and loses on ISTAT. Second time RRF has been rejected on evidence.

Three limitations of the Eurostat gold, recorded because they bound how far these numbers can be pushed:

- **24 needs are not 24 independent observations.** Nine of the twelve topics appear twice, once per register, and five of those pairs carry an *identical* gold — 38 distinct dataflows across 48 queries. That pairing is deliberate and makes the register comparison cleaner than ISTAT's, where naive and technical cover different topics and therefore confound register with subject. The price is that for the overall means the effective n is closer to 12 than 24. The large gaps hold; the decimals between arms do not.
- **The topics are easier than reality.** The ISTAT gold reaches wine production, livestock, prisoners and building permits. This one covers twelve mainstream macro-social topics — the flagship dataflows, the ones with the best titles.
- **Two families are too narrow**: `disoccupazione-mensile` lists `UNE_RT_M` while `EI_LMHR_M` answers the query better, and `aspettativa-vita` lists `DEMO_MLEXPEC` while `TPS00208` is the exact match. The gold was **not** retrofitted after seeing arm results — that would be picking the answer by who finds it. Absolute values are therefore understated for every arm equally, leaving the comparison between arms valid.

### What the change looks like on real queries

MRR is an aggregate; these are the same ten queries before and after, top result only, so the shape of the gain is legible.

**ISTAT**

| query | before | after |
|---|---|---|
| `tasso di disoccupazione` | `...TAXDISOCCUMENS1_UNT2020` — the series **closed in 2020** ("regolamento precedente") | `151_874` — the current monthly series |
| `popolazione residente` | `164_346` — intercensal *reconstruction* 1971 | `22_315` — "Popolazione residente - bilancio" |
| `spesa sanitaria` | `1_963_DF_DCCN_SHA_B19_1` | `91_963_DF_DCCN_SHA_1` |
| `incidenti stradali` | `41_269_DF_DCIS_INCIDENTISTR1_1` | unchanged |
| `raccolta differenziata` | `609_1_DF_DCCV_URBANENV_15` | unchanged (a single result: nothing to reorder) |

**Eurostat**

| query | before | after |
|---|---|---|
| `unemployment` | `LFSQ_UPGAL` — *long-term* unemployment, top three all long-term | `LFSA_URGAN` — unemployment **rates** |
| `population on 1 January` | `PROJ_19RP3` — top three all population *projections* | `TPS00001` — "Population on 1 January", the observation |
| `greenhouse gas emissions` | `ENV_AC_AIGG_Q` — air accounts by NACE | `TAI08` — agriculture |
| `gross domestic product` | `NAMA_10R_2GVAGR` | `NAMA_10R_3GDP` |
| `life expectancy at birth` | `TPS00208` | unchanged |

Four of the ten change clearly for the better, four change little or debatably, two are identical. That is the shape the aggregate hides: the gain concentrates where the old scorer failed *systematically* — a long title beating a relevant one, a repeated word beating precision, a superseded vintage tying with the live series. Where the title was already short and specific there was nothing to fix, and nothing moved.

Two of these are worth naming as classes rather than cases. `tasso di disoccupazione` is the vintage tie: both titles scored 16 under the old scorer and the closed series printed first. `unemployment` and `popolazione residente` are the length bias: "Persons in long-term unemployment (12 months or more) - % of total unemployment" won on repetitions, and the 1971 intercensal reconstruction won on length.

## What follows from this

1. **Semantic search deserves to be available by default**, not behind a flag that requires a running Ollama server. These numbers are the empirical case for a self-contained backend — but as of 2026-08-21 that is a direction, not an approved plan. The plan drafted on 2026-07-16 named `google/embeddinggemma-300m` with `multilingual-e5-small` as fallback, and fastembed 0.8.0 exposes neither, so its premise no longer holds. An earlier attempt to move off Ollama (fastembed with `nomic-embed-text-v1.5-Q`, 2026-03-31) was reverted for poor quality on Italian queries. No candidate backend has yet been scored against the targets in point 4, which is what would settle it.
2. ~~**Replacing the keyword scorer with BM25 is a small, self-contained win.**~~ **Done in v0.23.0** — see the 2026-08-21 block above for what it actually delivered on two providers.
3. **Do not promote unweighted RRF.** A hybrid, if wanted, must be weighted towards the semantic arm and re-measured.
4. **A static retriever now has a target to beat**: it must clear the shipped lexical path — 0.169 on ISTAT, 0.161 on Eurostat — to justify a model at all, and approach 0.327 to replace nomic. The bar rose when BM25 landed. If a quantized static model reaches it, semantic search becomes shippable inside the package without Ollama and without onnxruntime.

Open, in order: the `doc-first` counterweight block in the gold set; widening the two narrow Eurostat gold families; the static-model arm.

Dropping the `$DV_` bookmark duplicates from Eurostat results — measured +15% MRR on its own, stacking with BM25 — shipped on 2026-08-28: the eval arm applied it ad hoc, the catalogue now hides them everywhere. 548 entries at the time of the change, not 546.

## Where the working material lives

The numbers above are reproduced here in full precisely because the artifacts that
produced them are **not in this repository** — `tasks/`, `eval/` and `docs/eval.md`
are gitignored. The paths below are a note to whoever holds the working copy, not
links a reader can follow; nothing in this document depends on opening them.

- `tasks/todo-retrieval-eval.md` — the eval plan, its arms and open items
- `eval/goldset/retrieval.yaml` — the gold set, with the construction protocol and the gold rule in its header
- `eval/retrieval.py` — the harness
- `eval/results/<date>/retrieval.{md,json}` — report and raw per-query ranks
- `docs/eval.md`, `eval/run.py` — the separate end-to-end agent-loop eval

One practical note for anyone rerunning this: df_ids like `151_914` **must be quoted** in YAML. PyYAML follows YAML 1.1 and reads them as the integer 151914, so gold comparison silently fails and every arm scores near zero. The harness now aborts if a gold entry is not a string.
