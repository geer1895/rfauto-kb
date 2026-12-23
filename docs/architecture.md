# Architecture

## The library folder

One folder holds everything design-kb writes. The default is `~/.design-kb`;
`--home` on any command, or the `DKB_HOME` environment variable, moves it.
Libraries are independent: point two commands at two folders and you have two
libraries that know nothing of each other.

```
<library>/
  dkb.sqlite3      the database: roots, files, assets, the full-text index,
                   relations, design notes, reviews, vectors, promotions
  dkb.toml         configuration, written by `dkb`, safe to edit by hand
  derived/         persistent by-products (extracted figures, OCR text), keyed
                   by root and file
  logs/dkb.log     a rotating log (5 MB, 3 backups)
  tmp/             scratch, created and removed around each file
```

The folders you register (the *roots*) are **only ever read**. Nothing is
created, changed or removed inside a root — not by the walk, not by a
connector, not by a library a connector calls into.

## Roots

A root is a named folder plus options:

- `path`: the folder; must exist; must not be the library folder or inside it.
- `exclude`: glob patterns relative to the root (`"*.log"`, `"snapshots/*"`). A leading `/` anchors the pattern to the root's top level (`"/*.log"`, `"/scratch/**"`), and a trailing `/**` prunes matching folders without descending into them.
- `nda`: the root's contents are never exported.

On top of a root's own exclusions, some folders are always skipped:
`.git`, `.hg`, `.svn`, `node_modules`, `__pycache__`, any folder whose name
ends in `venv`, and `site-packages`. A record that an exclusion rule now
covers is dropped on the next scan.

A root may be *claimed* by one of its files: when a folder holds a trigger
file (for example `meta.json`), the connector that owns that name processes
the folder as a whole and lists its other files as claimed — they are watched
for change but never read alone. Solver output with thousands of files can be
left out entirely by the same mechanism.

## The pipeline's guarantees

Properties `pipeline.py` is responsible for, and that tests pin down:

1. **Read-only sources.** The source tree is only ever opened for reading;
   all scratch and by-products live inside the library. During a real scan
   the process also carries a *write guard* — an audit hook that makes any
   attempt to write into the roots raise before the operating system is
   asked. It covers library code and the libraries connectors call into, and
   it cannot be removed once installed. (`--no-guard` turns it off for the
   one scan; `dkb mcp`'s scan tool runs guarded only when `dry_run` is
   false.)
2. **A re-scan of an unchanged tree writes nothing.** Each file records its
   connector, the connector's version stamp (see below), its size, mtime and
   hash. Unchanged files are skipped without being hashed twice.
3. **Interrupting and re-running is safe.** Writes are committed every
   `batch_size` files; a scan that is interrupted simply resumes.
4. **One bad file never stops the scan.** A file a connector cannot read is
   recorded as `degraded` at level 0, with the reason; the scan continues.
   The same applies to files over `max_file_mb` (`too_large`) and files that
   have disappeared (`missing`).
5. **A connector that reports nothing is recorded as `empty`**, not as a
   success — so the coverage report can show it.

The version stamp matters for upgrades: it is the connector's version plus
the optional libraries it found on this machine, plus the ingest settings it
follows. Installing a library later, or changing a setting, changes the
stamp, and the next ordinary scan re-reads the affected files. A file that
fell back to the catalog carries the stamp of every connector that lists its
extension, so it is re-offered to each of them once one of them has what it
needs.

## The five levels

Each level presupposes the one before.

| Level | Name | Meaning | Typical method |
|---|---|---|---|
| L0 | catalog | registered only: findable, contents unread | catalog connector |
| L1 | parsed | structure read deterministically | text, netlists, tables, CAD |
| L2 | tool | metadata read through a vendor tool, on a copy | Ansys projects via AEDT |
| L3 | document | headings, paragraphs, tables, figures with references | PDF, Office, HTML, OCR |
| L4 | semantic | model-assisted description or extraction, evidence attached | review queue |

A file's level is the highest level of the assets it yielded. `dkb coverage`
reports, per file family, how far its files were understood and which
extensions still have no connector (level 0). L4 exists only through the
review queue: what a model said is checked against the source and held for a
person's approval before it is searchable (see [the model layer](models.md)).

## What the store holds

SQLite (WAL mode) with FTS5. Schema version 7. Assets are the searchable
unit — a section, a table, a curve, a run, a netlist subcircuit — each with
kind, title, locator, text, JSON fields, tags, evidence, and links to every
file that holds it. Relations, copies, design notes, reviews, vectors and
promotions have their own tables. Every asset id is derived from its
content and its file, so a re-scan of an unchanged tree reproduces the
same ids. A library made by an older version is brought up to date when
it is opened; the additions are tables, never changes to existing ones.

## Relations

Besides what each asset records for itself, the library states relations
between assets. They are read out of the records by fixed rules, never
by a model:

| Relation | From → to | Read from |
|---|---|---|
| `uses_template` | a run, trial, point, curve, recipe or verified design → the template it names | `template_family` |
| `has_substrate` | a run → the templates that name the same substrate | `substrate` |
| `triggered_rule` | a run → the rules its diagnosis names | `diagnosis` |
| `applies_to_template` | a rule → the family it is written for | `applicable_models`, `applicable_templates` |
| `measured_by` | a run or point → the curve that measured it | `run_id`, folder and file |
| `derived_from` | a trial, curve or ranking → the run or point it belongs to | `run_id`, `source_run` |
| `governs_param` | a sensitivity ranking → the template whose parameters it ranks | `template` |
| `part_of` | a passage, table or figure → the document it sits in | the file's asset tree |
| `supported_by` | a design note → each asset it quotes | the note's evidence |
| `near_duplicate_of` | a copy → the asset standing for it, and back | the table of copies (below) |

Edges only ever join an asset to a *hub* (a template, a rule, a document,
a run); assets that merely share an attribute are never linked to each
other, so the graph stays small (about one relation per asset on a large
library). Like the full-text index, the relations are derived data: a
scan derives them for what it writes, in the same transaction, and
`dkb graph build` makes all of them again from the assets.

Retrieval can walk them. Personalized PageRank starts from the best hits
and spreads over the relations in both directions; what it reaches comes
back with the path it was reached by (`dkb search --graph`,
`dkb graph neighbors`, the `related` list of a diagnosis). The walk does
not follow `near_duplicate_of`: a copy adds nothing to what a hit said.
`dkb graph neighbors` shows them all the same, for seeing where else a
text is.

## Copies

An engineering data lake holds many documents several times: mirrored
folders, generated snapshots, regenerated documentation, copies inside
archives. A copy is the same text, and one asset is chosen to stand for
the others. `dkb dedup` finds them (an exact match of the normalised text,
or a near match by the words two texts share, within one asset kind) and records
which asset stands for which; nothing is deleted and no copy is called
the true one. The asset that stands for the others is chosen by fixed
rules of place — an established folder before a snapshot or a generated
preview, a shallower path before a deeper one — so that a new copy
arriving in a temporary folder changes nothing.

Until copies are marked, nothing else changes. Once they are, search
folds them into one hit and lists the others on it, `dkb embed` gives a
vector to the one asset that stands for them, and an evaluation case is
answered by a copy that carries the very same text — or, for a near copy,
when the case pins the passage it asks for and the hit itself carries it.

The copy that ranked best is the hit shown; the asset chosen to stand for
the others is named on it as `canonical_id`. Measured on a real library
(89,111 texts of 200 characters or more, and the short texts beside them):
21,285 exact copies and 22,001 near ones in 9,547 groups, found in 45 s. Half
of the near copies by count are boilerplate — catalog entries of solver
output files, whose text is a fixed template — which is exactly what should
not take places in a result.

## Design notes

A design note is what was learned about a design, with the evidence for
it: quotes that must appear word for word in the assets they cite. One
quote that does not check out and nothing is written. A note entered at
the command line stands as the person's and takes part at once; a note a
model records over MCP waits as `pending_review` until a person approves
it. A note a later finding overturns is superseded, not deleted: it stays
on record and stops taking part. Notes are never assets and are not
full-text indexed; context packs, diagnoses and the relations ask for the
ones that take part, scoped to a template family and a band.

## Where the other pieces sit

```
cli.py  mcp_server.py      the two front doors; both call service.py
mcp_content.py             MCP resources, prompts and the tools' annotations and output schemas
cli_dedup.py               the `dkb dedup` commands
service.py  search.py      retrieval: ranking, stats, coverage, prior packs
context.py                 context packs and what an asset states about itself
graph.py                   the relations between assets and the PageRank walk over them
dedup.py                   which assets are copies of which, and which stands for them
memory.py                  design notes and their evidence
pareto.py  transfer.py     trade-offs between recorded metrics; scaling to a new band or substrate
dataset_export.py          leak-free training sets for surrogate models
pipeline.py  registry.py   ingestion and connector routing
connectors/                one module per file family (see docs/connectors.md)
vectors.py  vector_index.py  encoders, embedding and the exact or approximate vector lookup
models.py  review.py       the optional model layer (see docs/models.md)
web.py                     the local loopback page and its JSON endpoints
export.py  security.py     scrubbed exports; the machine-detail scanner
guard.py                   the write guard (audit hook)
benchmarks/                the warm-start benchmark (see docs/benchmarks.md)
```

## Loop Bench v8.0, Cross-Session Lineage & SvS / GRPO / RLVR Architecture (`v2.9.0`)

`rfauto-kb` keeps SQLite **`SCHEMA_VERSION = 15`**, mandatory core dependencies strictly at **2**
(`typer`, `pyyaml`), and MCP 3-way parity exact (**`56 == 56 == 56`**, `compact = 7`):

- **Loop Bench v8.0 (`design_kb.web.server`, `design_kb.web_static/*`)**: pure-stdlib
  `BoundedConcurrentHTTPServer` with thread-local read-only WAL pooling (`_ReaderStorePool`,
  zero leaked handles on shutdown), zero-CDN inline W3C `SVG_NS` visualizations, `ZH`/`EN`
  i18n, `Bench Dark`/`Lab Paper` themes, `?` glossary tooltips, and empty-library demo
  fallbacks:
  - `GET/POST /api/causal/scm-counterfactual` (`causal_scm.StructuralCausalModel`, explicit
    integer `tier` + string `tier_name`, topological fallback layout `layoutScmDagNodes`).
  - `GET /api/papers/graph` (`citations.extract_and_link_paper_graph`:
    `Paper -> Equation -> Curve -> Reproduction`).
  - `GET /api/selfplay/review` (strictly read-only `rf_selfplay_factory.SelfPlayCurriculumEngine`
    audit: tier distribution, `[0.25, 0.75]` sweet spot, `exit_code == 2` traps, `-1.0` hard veto).
- **SvS / GRPO / RLVR Curriculum & Trajectory Pipeline (`rf_selfplay_factory.py`, `step_prm.py`, `trajectory_export.py`)**:
  deterministic 5-signal Step-Level PRM (`agent_episodes` + `episode_steps` tables), dual-layer
  `roots.nda = 1` exclusion, deduplicated curriculum mutation, hard `-1.0` veto on
  `exit_code == 2` or silent passivity clamping, and atomic 0-byte sanitization refusal.
- **Federated Exchange & Privacy (`federated_privacy.py`, `physics_factory_index.py`, `lineage_calibration_bridge.py`)**:
  Ed25519-signed `.rfkb-pack v4` (`k_min >= 5`, `(epsilon, delta)`-DP budget ledger, zip-slip
  and duplicate-member rejection), `rfauto.physics_factory.v1` Zarr/Parquet meta-indexing, and
  cross-session `hil_measurement -> calibration_profile -> merkle_lineage -> tapeout_certificate`
  tracing. All derived outputs carry `derived=True`, `not_a_solver_result=True`, and
  `is_health_verdict=False`.

### Schema v15 Core Tables Summary (`SCHEMA_VERSION = 15`)

- `roots` (`nda` flag for hard isolation), `files`, `assets`, `file_assets`, `assets_fts` (FTS5 BM25 index), `asset_edges` (provenance & cross-session lineage edges).
- `design_facets`, `em_manifold_index`, `waveform_signatures`, `hyperedges`, `causal_remediation_edges`, `outcome_receipts`.
- `agent_episodes` & `episode_steps` (introduced in Schema v15 idempotent migration `v14 -> v15` for deterministic 5-signal Step-Level PRM).
- `pack_sync_cursors` (`.rfkb-pack v3` incremental watermarks) & `pack_priors` (isolated verified `.rfkb-pack v4` priors).
