# CLI reference

`dkb` is the command (`python -m design_kb` is the same thing). Global
options come before the command:

| Option | Meaning |
|---|---|
| `--home PATH` | The library folder. Default `~/.design-kb`; environment variable `DKB_HOME`. |
| `--quiet, -q` | No progress output. |
| `--verbose, -v` | Debug logging (also to `logs/dkb.log` in the library). |

Every command that prints a report has `--json` for machine-readable output.
Exit codes are 0 on success, 1 on a failed check, 2 on a bad argument or
input file.

## Library and diagnostics

### `dkb init`
Create the library folder, its database and a default config file.

### `dkb doctor`
Check that this Python can run design-kb (reports the version, the SQLite
version, whether FTS5 is available — search needs it — and the loaded
connectors with their versions). Exits 1 when FTS5 is missing.

### `dkb status [--json]`
Counts of what is in the library: files and assets, files by status and by
level, assets by kind.

### `dkb coverage [root] [--json]`
Per file family: how many files, at which levels, in which states — and the
extensions no connector reached (level 0).

## Roots and scanning

### `dkb root add NAME PATH [--exclude GLOB]... [--nda]`
Register a folder to scan. It is only ever read. Re-adding a name replaces
it. `--nda` marks the root's contents as never exported. `exclude` patterns
are globs relative to the root (`*.log`, `snapshots/*`); prefix `/` to anchor
at the root's top level (`/*.log`, `/noise/**`) and end with `/**` to skip
matching folders without descending into them.

### `dkb root list [--json]`
Show registered folders, with their marks.

### `dkb root remove NAME`
Forget a folder and delete everything indexed from it.

### `dkb scan [root] [--dry-run] [--limit N] [--force] [--no-guard] [--embed] [--json]`
Scan one root or every root. Unchanged files are skipped; interrupting and
re-running is safe. Options:

| Option | Meaning |
|---|---|
| `--dry-run` | Report what would change; write nothing. |
| `--limit N` | Stop after N processed files (the report notes it is partial). |
| `--force` | Re-extract even unchanged files. Not needed after installing an optional library or changing a followed setting — the version stamp notices. |
| `--no-guard` | Do not install the write guard for this scan. |
| `--embed` | After scanning, compute vectors for any newly added text assets. |

While a root is scanned, this process cannot create, change, rename or delete
anything inside it.

### `dkb reindex`
Rebuild the full-text index from the assets table. (A library whose index was
written by an older version is re-stemmed automatically on open.)

## Asking questions

### `dkb search [query] [--kind KIND]... [--root NAME]... [--ext EXT]... [--where COND]... [--limit N] [--offset N] [--min-coverage F] [--mode auto|word|vector|hybrid] [--expand|--no-expand] [--json]`
Search. Ranking: hits that hold more of the query's words come first, then
bm25 — or combined with vector similarity via RRF when vectors are available
(`--mode auto`, default). Without a query, filters alone. See [search](search.md)
for the condition syntax.

### `dkb get ASSET_ID [--json]`
One asset in full: fields, text, every file that holds it.

### `dkb prior TEMPLATE_FAMILY [--band LOW HIGH] [--f0 GHZ] [--substrate NAME] [--top N] [--fidelity TIER] [--allow-fake] [--json]`
Historical design points of one template family, ranked by band closeness,
substrate agreement, solver fidelity, then recorded cost. Nothing is
rescaled; stand-in-channel points are left out unless `--allow-fake`. See
[rfauto](rfauto.md) for what a template family is.

### `dkb prior-spec TEMPLATE_FAMILY [--f0 GHZ] [--band LOW HIGH] [--substrate NAME] [--target-bound PARAM=LOW:HIGH]... [--method iqr|minmax] [--seeds N] [--include-outcomes/--no-outcomes] [--fidelity TIER] [--allow-fake] [--json]`
Export empirical PiBO/Optuna prior distributions (`optuna_search_space`,
`pibo_priors`), cross-vintage box drift checks (`drift_guard`), farthest-point
`diverse_seeds`, and `verify`-ready citations.

### `dkb compare ASSET_ID... [--json]`
Side-by-side comparison across 2 to 10 recorded runs or points, showing common vs
varying parameters, recorded metrics, labeled empirical deltas, and citations.

### `dkb find-design [--f0 GHZ] [--band LOW HIGH] [--s11-max DB] [--s21-min DB] [--ports N] [--substrate NAME] [--template FAMILY] [--fidelity TIER] [--allow-fake] [--limit N] [--json]`
Filter historical designs, trials, and S-parameters by explicit electrical specs
(band coverage, S11/S21 thresholds, ports, substrate) with margins and citations.

### `dkb context QUERY [--budget CHARS] [--items N] [--allow-fake] [--json]`
Gather the material for one question: the family's runs (three first, three
more later), its best recorded points, then passages for whatever the
question named that was not recognised. Each item carries its origin; the
pack says which facets were used.

### `dkb diagnose [QUERY] [--template FAMILY] [--symptom TEXT] [--f0 GHZ] [--band LOW HIGH] [--substrate NAME] [--top N] [--fidelity TIER] [--allow-fake] [--verify] [--json]`
Assemble matching troubleshooting rules, parameter sensitivity rankings,
quantile/IQR prior parameter bounds, and supporting passages with
`verify`-ready citations. Pass `--verify` to run verbatim citation checking
and exit 1 on any mismatch.

### `dkb graph ASSET_ID [--hops 1|2] [--json]`
What an asset is linked to: its file's other assets, its template family,
its run or points. `--hops 2` adds other runs of the same family.

### `dkb promote ASSET_ID [--note TEXT]` / `dkb unpromote ASSET_ID`
Record your judgement that a design (or point) is good. A promoted design
comes first in prior and context packs. This is recorded as yours; the
library judges nothing itself.

## The optional model layer

### `dkb caption ASSET_ID [--json]`
Ask the configured vision model to describe a picture. The answer waits for
`dkb review approve`. Exits 1 when no model is configured.

### `dkb extract ASSET_ID --field "NAME: what to find" [--field ...] [--json]`
Ask the configured chat model for named fields of a passage. A value is kept
only when the quote the model gives for it appears in the passage word for
word; the rest is recorded as rejected. Exits 1 when no model is configured.

### `dkb review list [--status STATE]` / `dkb review approve REVIEW_ID` / `dkb review reject REVIEW_ID [--reason TEXT]`
List the queue (pending, approved, rejected, failed), or settle one item.
Approving turns the checked content into an asset of its own at level 4,
marked as the model's, with the review as evidence.

### `dkb models check [--ping] [--json]`
Inspect configured OpenAI-compatible chat/vision endpoints, API key environment
variable presence (never printing keys), and local ONNX encoder/reranker folders.
Pass `--ping` to probe `GET /models`; see [automation](automation.md).

### `dkb verify --file CLAIMS.json [--json]`
Check a list of answer-level citations (`asset_id`, verbatim `quote`, optional
`claim` and `expected_path`) against the recorded text and structured fields
in the library. Exits 1 when any citation fails verification.

### `dkb embed [--encoder hashing|MODEL_DIR] [--kind KIND]... [--root NAME]... [--exclude-ext EXT]... [--max-file-assets N] [--limit N]`
Vectorise the library's text (title + body across `EMBED_KINDS`, including
figures). `hashing` is the built-in word-hashing encoder; `MODEL_DIR` is a
folder holding `model.onnx` and `tokenizer.json`. Use `--max-file-assets` to
skip assets only recorded inside huge reference manuals while keeping them in
full-text search. Nothing is downloaded.

### `dkb similar QUERY [--k N] [--encoder ...] [--json]`
The assets nearest to a text by vector. Needs `dkb embed` first.

## Sharing

### `dkb export --out PACK.zip [--root NAME] [--query TEXT] [--id ASSET_ID]... [--limit N] [--force]`
Write a shareable pack: the selected assets (JSON and Markdown) plus a small
library holding only them, so the recipient can `dkb search` without the
original folders. Roots marked NDA never leave. Everything is scrubbed of
machine details and then checked; while the check still recognises anything,
the pack is refused (exit 1) — `--force` writes it anyway and says so in the
manifest.

## Evaluation and demo

### `dkb eval --set FILE.yaml [--k N] [--min-recall F] [--mode auto|word|vector|hybrid] [--encoder SPEC] [--rerank|--no-rerank] [--expand|--no-expand] [--json]`
Score search against an evaluation set. Exit 1 below the mark
(default 0.9), 2 on an unreadable set. See [search](search.md#the-evaluation-set-dkb-eval).

### `dkb demo [--folder DIR] [--library DIR] [--k N] [--min-recall F] [--json]`
Write synthetic samples into a new folder, index them into a library of their
own, score the evaluation set. Exit 1 below the recall mark, 2 when the
folder exists and is not empty. Nothing goes into your own library.

## Serving

### `dkb mcp [--home DIR] [--transport stdio|http] [--host HOST] [--port N] [--print-config]`
Serve the library over MCP. stdio for IDEs and agents; `--transport http`
binds the loopback interface by default (a warning is printed for any other
address). `--print-config` prints a client registration snippet and exits.
See [MCP integration](mcp.md).

### `dkb watch [--root NAME] [--interval SEC] [--embed] [--once] [--json]`
Poll configured roots with write protection and incrementally ingest changed
files (`--embed` also vectors newly ingested assets). Pass `--once` as a
post-run hook after simulation workflows complete (for example:
`rfauto run ... && dkb --home /path/to/lib watch --once`).

### `dkb serve [--host HOST] [--port N]`
Start a read-only local web UI over HTTP (loopback by default, warns if bound
to a non-loopback host) backed by hybrid search, `context_pack`, and full
asset inspection.
