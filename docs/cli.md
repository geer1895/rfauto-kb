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
anything inside it. A scan also derives the relations between the assets it
wrote (`edges written` in the report), in the same transaction as the assets.

### `dkb reindex`
Rebuild the full-text index from the assets table. (A library whose index was
written by an older version is re-stemmed automatically on open.)

## Asking questions

### `dkb search [query] [--kind KIND]... [--root NAME]... [--ext EXT]... [--where COND]... [--limit N] [--offset N] [--min-coverage F] [--mode auto|word|vector|hybrid] [--expand|--no-expand] [--graph] [--json]`
Search. Ranking: hits that hold more of the query's words come first, then
bm25 — or combined with vector similarity via RRF when vectors are available
(`--mode auto`, default). Without a query, filters alone. See [search](search.md)
for the condition syntax. With `--graph`, the relations are walked from the
best hits and what they lead to is listed after them (`linked` in JSON),
each saying how it was reached; the hits themselves are the same as without.

### `dkb get ASSET_ID [--json]`
One asset in full: fields, text, every file that holds it. A design note
(its id starts with `note:`) is shown with its claim, status and evidence.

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
question named that was not recognised, then the design notes that take part
for this family and band, then what the relations lead to from all of the
above (each with the path it was reached by). Each item carries its origin;
the pack says which facets were used.

### `dkb diagnose [QUERY] [--template FAMILY] [--symptom TEXT] [--f0 GHZ] [--band LOW HIGH] [--substrate NAME] [--top N] [--fidelity TIER] [--allow-fake] [--verify] [--json]`
Assemble matching troubleshooting rules, parameter sensitivity rankings,
quantile/IQR prior parameter bounds, and supporting passages with
`verify`-ready citations. The answer also carries `design_notes` (what was
learned for this family and still stands, each quote added to the citations)
and `related` (what the relations lead to from the rules, rankings and points
above). Pass `--verify` to run verbatim citation checking and exit 1 on any
mismatch.

### `dkb graph build [--id ASSET_ID]...`
Derive the relations between assets from what they record: a run uses a
template and fired on rules, a trial is derived from its run, a curve
measures a run, a passage is part of its document, a rule applies to a
template family, a design note is supported by its evidence. A scan does
this for whatever it writes; run this without `--id` to make every relation
again (on a library made before relations existed, or after a connector
changed what it records), or with `--id` for a few assets.

### `dkb graph stats [--json]`
How many relations there are of each kind, and which assets have none.

### `dkb graph neighbors ASSET_ID... [--hops 1..3] [--limit N] [--json]`
What the relations lead to from these assets, each with the relation and the
id it was reached from.

### `dkb graph show ASSET_ID [--hops 1|2] [--json]`
What an asset states about itself, read from its own record: its file's
other assets, its template family, its run or points. `--hops 2` adds other
runs of the same family.

### `dkb promote ASSET_ID [--note TEXT]` / `dkb unpromote ASSET_ID`
Record your judgement that a design (or point) is good. A promoted design
comes first in prior and context packs. This is recorded as yours; the
library judges nothing itself.

## Copies of one text

A data lake holds many documents several times: mirrored folders, generated
snapshots, regenerated documentation. `dkb dedup` finds which assets are
copies of which and chooses one asset to stand for each group; nothing is
deleted and no copy is called the true one. See
[Architecture](architecture.md#copies).

### `dkb dedup report [--similarity F] [--min-chars N] [--kind KIND]... [--limit N] [--json]`
Find the copies and show the largest groups, with where each copy sits and
why the one that stands for them was chosen. Reads only; never writes. Run it
before `mark` to see what would be folded.

### `dkb dedup mark [--similarity F] [--min-chars N] [--kind KIND]... [--json]`
Write which asset stands for which, replacing the marks of the kinds covered.
From then on search folds the copies behind one hit and lists the others on
it, `dkb embed` gives a vector to the one asset that stands for them, and the
`near_duplicate_of` relation says where else a text is. The thresholds come
from `[dedup]` in `dkb.toml` unless given here. Run it again after a scan that
brought new files. On a real library of 89,111 texts it took 45 s.

## Design notes

A design note is what was learned about a design, with the evidence for it:
quotes that must appear word for word in the assets they cite. A note
entered here stands as yours and takes part at once, in context packs,
diagnoses and the relations. A note a model records over MCP waits for your
approval. A note a later finding overturns is superseded, not deleted.

### `dkb note add CLAIM --evidence "ASSET_ID: quote" [-e ...] [--evidence-json JSON|FILE] [--template FAMILY] [--band LOW-HIGH]`
Record a note. Every quote is checked against its asset's text or fields;
if one fails, nothing is written and each failure is printed. Exits 1 on a
refusal, 2 on a malformed argument.

### `dkb note list [--status STATE] [--template FAMILY] [--retired] [--json]`
The notes on record, superseded ones only with `--retired`.

### `dkb note show NOTE_ID [--json]`
One note with its evidence.

### `dkb note approve NOTE_ID [--reason TEXT]` / `dkb note reject NOTE_ID [--reason TEXT]`
Let a note take part (you stand behind its evidence), or turn it down.
Approving is refused when the evidence has left the library.

### `dkb note supersede NOTE_ID CLAIM --evidence "ASSET_ID: quote" [-e ...] [--template FAMILY] [--band LOW-HIGH] [--reason TEXT]`
Record what holds now and retire the old note. The new evidence is checked
first; when it fails, the old note is left as it was.

## Trade-offs and transfer

### `dkb pareto TEMPLATE_FAMILY --objective "METRIC:min|max" -o ... [--allow-fake] [--limit N] [--json]`
The Pareto front of a family's recorded points over at least two metrics
(`cost` or any recorded metric name). The points are the family's whole runs
that recorded parameters and an outcome, plus its trials and other records
with a recorded cost, each with the metrics its own record holds; a point
missing one of the objectives is counted and left out, with the reason. Every
point keeps its asset id; the result says it is derived. A description of
what was tried, not a verdict.

### `dkb transfer-prior TEMPLATE_FAMILY --band LOW HIGH [--substrate NAME|"er=E,h=H"] [--trials FILE.json] [--top N] [--json]`
For a band or substrate with no exact match: the nearest recorded tasks with
their distances, their ranking-consistency weights when the target's own
trials are given, and a first-order scaling of the recorded lengths with the
guided wavelength. A derived starting range, labelled as one on every
number, to be checked with a solver.

The permittivity of a named laminate comes from `[substrates]` in `dkb.toml`
(see [Configuration](configuration.md)); the thickness from there or from the
name itself (`ro4350b_h0.508`). A source whose substrate numbers nobody stated
is left unscaled, and the result names which and why.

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

### `dkb embed [--encoder hashing|MODEL_DIR] [--kind KIND]... [--root NAME]... [--exclude-ext EXT]... [--max-file-assets N] [--limit N] [--include-copies]`
Vectorise the library's text (title + body across `EMBED_KINDS`, including
figures). `hashing` is the built-in word-hashing encoder; `MODEL_DIR` is a
folder holding `model.onnx` and `tokenizer.json`. Use `--max-file-assets` to
skip assets only recorded inside huge reference manuals while keeping them in
full-text search. Assets that `dkb dedup mark` found to be copies of another
get no vector — the asset standing for them carries the same text — unless
`--include-copies` is passed; the command then says how many were left.
Nothing is downloaded.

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

### `dkb export-dataset TEMPLATE_FAMILY --out DIR [--format jsonl|parquet] [--split-by run|study] [--points trials|runs|both] [--allow-fake] [--fractions T V T] [--seed N]`
Write a training set for a surrogate model: one row per recorded design point
(features are the parameters, labels the metrics), split by whole runs or
studies so that no group lands in two splits. `--points` says which records
are read: `trials` (single evaluations, the default), `runs` (whole runs,
which keep several metrics), or `both` — then each row says which it is under
`point_kind`. A `dataset_card.json` sits next to the data. Nothing is written
while the privacy check still finds a user folder, an address or a secret in
the rows.

## Evaluation and demo

### `dkb eval --set FILE.yaml [--k N] [--min-recall F] [--mode auto|word|vector|hybrid] [--encoder SPEC] [--rerank|--no-rerank] [--expand|--no-expand] [--json]`
Score search against an evaluation set: `recall@k`, MRR, nDCG@k, MAP, and
the latency percentiles of the search calls. Exit 1 below the mark
(default 0.9), 2 on an unreadable set.
See [search](search.md#the-evaluation-set-dkb-eval).

### `dkb eval --diff BASELINE.json CURRENT.json [--json]`
Compare two saved `--json` reports: one line per changed case with its rank
before → after (`up` / `down` / `same` / `new` / `gone`), then the delta of
every summary metric. Never opens a library — the two files are all it
reads. Exit 1 when recall@k went down, 0 otherwise.

### `dkb eval --tasks FILE.yaml [--json]`
Run a design-assist task set: tasks that call the service tools
(`find_designs_by_spec`, `diagnose_design_issue`, `export_prior_spec`,
`prior_bounds`, `compare_design_assets`) with given inputs and check what a
good answer must contain. Prints one pass/fail line per task and the summary
(`tasks`, `passed`, `recall`, `citations_verified`, `citations_total`);
exit 1 when any task failed, 2 on an unreadable task file. Answer citations
are all verified against the library and must all verify. An example set
over a made-up library sits in `examples/eval_design_tasks.yaml`; the same
format is what a private task set written against a real library uses.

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

The page comes in two complete themes — 墨 (ink dark, the default) and 纸
(paper light) — switched in the header and remembered across visits; charts
take their colours from the theme and are redrawn live on a switch. Every tab
opens with a one-sentence introduction and a collapsible explanation of its
terms, the header carries a glossary of the concepts a newcomer meets (asset,
root, L0–L4, derived, fidelity tier, coverage, copy folding, citation check),
and an empty result is a card that says what to try instead.

The page also has a 曲线 (Curves / Smith) tab and a 权衡 (Pareto) tab. The
curves tab lists the library's `s_param` assets; ticking some and drawing
shows every recorded parameter's magnitude in dB against frequency with a
−10 dB guide and the recorded (or hand-typed) target band, beside the S11
trajectory on a Smith chart. `GET /api/curve?id=ASSET_ID` backs it: points are
read read-only from the located source file (Touchstone 1.x/2.0, CITIfile,
MDIF, or the run-folder S-parameter CSV), down-sampled to at most 500 points
per curve; a dB-only file says on the page why no Smith trajectory can be
drawn, and a missing, archived or unreadable source is a note with empty
series, never an error. The Pareto tab picks a template family and at least
two objectives (`objective=m:min&objective=n:max`, `cost` allowed) and draws
the non-dominated front with dominated points dimmed; clicking a point opens
the asset as a search result would. `GET /api/pareto` returns what
`dkb pareto` returns plus a `plot_points` list used for drawing;
`GET /api/pareto-metrics?template=NAME` lists the metrics the family's points
actually record. Nothing on the page is loaded from outside: no CDN, no web
font.

## New in 0.2.0

### `dkb read ROOT REL_PATH [--force] [--allow-aedt] [--json]`
Ingest a single file inside `ROOT` without walking the tree (write-protected).
For `.aedt` / `.aedtz`, zero-AEDT static L1 parsing runs by default; launching
PyAEDT L2 requires `[ingest] ansys_read = true` and either
`[ingest] ansys_agent_read = true` or explicit `--allow-aedt`, protected by a
single-instance lock (`tmp/ansys-read.lock`). Exits `2` on invalid/excluded
paths, policy refusal, or lock contention.

### `dkb case TEMPLATE [--band LO-HI] [--substrate NAME] [--real-only] [--max-chars N] [--json]`
Build a token-budgeted Worked-Case Card combining best precedents, sensitivity
rankings, tuning trajectories, anti-patterns, rules, approved notes, and
deduplicated `asset_id` citations.

### `dkb accelerate TEMPLATE [--band LO-HI] [--substrate NAME] [--real-only] [--json]`
Build an empirical optimization acceleration plan: parameter quantiles,
multi-modal basin clustering, dimension-freezing hints, caution zones, and
multi-fidelity delta maps (`derived=true`, `not_a_solver_result=true`).

### `dkb nearest-eval TEMPLATE PARAM=VAL ... [--band LO-HI] [--substrate NAME] [-k N] [--json]`
Normalized Euclidean k-NN lookup over historical evaluations (`not_a_solver_result=true`).

### `dkb wave-search [--f-min F1] [--f-max F2] [--s11-max DB] [--s21-min DB] [--s21-max DB] [--curve-file PATH] [--kind similar|diagnose] [--ports N] [--limit N] [--json]`
Search indexed S-parameter waveform signatures by specification mask or curve
similarity (`diagnose` walks `asset_edges` for related fix hints).

### `dkb rebuild-facets [--json]` / `dkb rebuild-waveforms [--limit N] [--json]`
Rebuild the Schema v8 `design_facets` and `waveform_signatures` derived tables.
