# `rfauto-kb` (`design-kb`) Technical Guide: Turning Messy RF Project Folders into a Private Offline Library

**Version:** `0.16.1` · **License:** Apache-2.0 · **Stack:** Python 3.11+ (core deps: `typer` and `pyyaml` only; single-file SQLite WAL + FTS5) · **简体中文:** [TECHNICAL_OVERVIEW_zh.md](TECHNICAL_OVERVIEW_zh.md)

## What This Tool Solves

`rfauto-kb` (Python package `design-kb`, CLI `dkb`) is a local, offline library for RF and microwave project files. It takes scattered folders—S-parameter sweeps (`.sNp` / `.ts`), static `.aedt` files, KiCad / Gerber / Excellon / IPC-2581 / ODB++ fabrication data, two-column IEEE PDFs, part datasheets, and `.rfpack.zip` solver bundles—and indexes them into a single SQLite file where every search hit points back to the exact source file and section.

It keeps core dependencies strictly to `typer` and `pyyaml` (`51` top-level `*.py` / `49` non-dunder modules, `110` total `.py` files, no LLM required), locks source folders read-only using Python audit hooks, keeps NDA-marked folders out of shared surfaces by default via standalone `design_kb.nda`, and includes fast scanning (`dkb scan --fast`), a local bilingual web UI (zero hardcoded fake demo data), and progressive MCP tools (`7` compact / `29` full).

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="../assets/kb-architecture-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="../assets/kb-architecture-light.svg" />
    <img alt="rfauto-kb overall architecture" src="../assets/kb-architecture-light.svg" width="100%" />
  </picture>
</p>
<p align="center"><em>Fig. 1. Overall layout of <code>rfauto-kb</code> (v0.16.1): read-only parsers handle 41 engineering formats, store results in one local SQLite file (Schema v17), expose 6 pluggable <code>design_kb.analyzers</code> modules, and serve the CLI, offline web UI, and progressive MCP tools (7 compact / 29 full).</em></p>

---

## 1. Why Build a Dedicated Local Library?

Reusing past RF work is usually harder than it should be for three practical reasons:

1. **Too many incompatible file types**: useful facts sit inside S-parameter curves, CAD archives, PCB fabrication packages (`Gerber`, `Excellon`, `IPC-2581`, `ODB++`), datasheet tables, and two-column papers where plain text extractors scramble substrates and `S11` subscripts.
2. **Privacy and read-only needs**: engineering drives often mix open papers with confidential customer designs. Air-gapped teams cannot upload files to cloud vector APIs or let an indexer modify old project directories.
3. **Plain RAG guesses and mixes things up**: naive search returns curves from completely unrelated frequency bands, flags cross-unit numbers as "conflicts," and hands out suggestions with no verifiable source.

---

## 2. How Scanning and Indexing Work

Every `dkb scan` wraps source roots in a read-only guard, skips noisy cache folders automatically, and extracts structured data into a single SQLite database:

```mermaid
flowchart LR
  DIR["Messy RF Project Folders<br/>(.sNp / .aedt / PCB / PDF / Datasheets)"] --> SKIP["1. Read-Only Guard + Skip Noise<br/>(*.aedtresults / .vscode / .idea etc.)"]
  SKIP --> PARSE["2. 41 License-Free Parsers<br/>Tables, substrates, waveforms, PCB layers"]
  PARSE --> DB["3. Single Local SQLite File<br/>Full-text index + facets + curves + receipts"]
  DB --> USE["4. Ready to Query<br/>CLI / Offline Web UI / MCP for AI Agents"]
```
<p align="center"><em>Fig. 2. From scattered project folders to a searchable local library. Source folders stay untouched, noisy cache folders are skipped automatically, and missing optional extras simply fall back to cataloging file metadata instead of aborting the scan.</em></p>

### 2.1 Five Parsing Levels

- **L0**: file metadata and SHA-256 only (e.g., unrecognized binary meshes or PDFs when optional extras are not installed).
- **L1**: deterministic parsing (`.sNp`/`.cti`/`.mdf`, static `.aedt`, CSV/spreadsheets, netlists, KiCad/Gerber/Excellon/IPC-2581/ODB++).
- **L2**: reading a copy via vendor tools (only when explicitly enabled).
- **L3**: document headings, sections, tables, captions, and page numbers (PDF/DOCX/PPTX/HTML/EPUB).
- **L4**: extracted fields verified by a human in `dkb review`.

---

## 3. Everyday Workflows (with Real UI Screenshots)

### 3.1 Searching Notes, Datasheets, and Two-Column IEEE PDFs

- Built-in `75` bilingual RF synonym groups plus formula and unit normalization mean searching for `εr`, `er`, or `isolation resistor` finds the right passage via `BM25F` mixed with numeric filters.
- **Hardened IEEE PDF parsing**: column-aware reading order avoids mixing left and right columns, merges split subscripts (`ε_r`, `S_11`, `S_21`, `tan δ`), recognizes Roman-numeral captions (`TABLE I/II/III`) and unruled booktabs tables, keeps bold same-size headings, and extracts substrate specs (`er`, `tan_delta`, `h_mm`) and S-parameter metrics directly into filterable fields.
- **Faster on messy real-world drives**: skips `*.aedtresults`, `*.hfssresults`, `*.maxwellresults`, `*.q3dresults`, plus `.zcode`, `.cursor`, `.vscode`, `.idea`, `.rf_kb`, and `.design-kb`; raises static `.aedt` limit to `128 MB`; tells TypeScript `.ts` apart from Touchstone 2.0 `.ts`; and adds `dkb scan --fast` (skips slow OCR while keeping the default setting intact) to nearly double cold-scan speed.

<p align="center">
  <img alt="Light-theme search interface showing sourced RF datasheet and handbook hits" src="images/ui-search-light.png" width="100%" />
</p>
<p align="center"><em>Fig. 3. Search view (Lab Paper light theme): querying <code>isolation resistor</code> surfaces both handbook notes and component datasheets, with each hit showing its exact source file and section.</em></p>

### 3.2 Finding Similar Past Designs by S-Parameter Curve

- Drops zero-overlap out-of-band curves (`coverage_ratio <= 0`) by default unless you explicitly pass `--allow-out-of-band`.
- Supports **frequency-scaled matching** (e.g., looking at a proven 2.4 GHz divider when designing at 5 GHz, with the explicit scale ratio reported) and Smith-chart queries by reactance sign or target reflection circle.

<p align="center">
  <img alt="Dark-theme S-parameter curve search paired with a Smith Chart" src="images/ui-curves-dark.png" width="100%" />
</p>
<p align="center"><em>Fig. 4. S-parameter curve view (Bench Dark theme): filters past sweeps against a target band (2.3–2.5 GHz) and return-loss threshold, paired with a live Smith Chart.</em></p>

### 3.3 Checking Historical Parameter Ranges and Tuning Notes

- Summarizes past runs for the same topology into robust parameter ranges (IQR), rough local sensitivity, tuning rules, and tradeoff tables, plus `dkb prior --format schematic-seed` for cited starting points.
- **Every summary is stamped `derived=True` and `not_a_solver_result=True`** so you never confuse historical statistics with fresh EM simulation results.

<p align="center">
  <img alt="Dark-theme tuning diagnosis view linking rules, sensitivity, and citations" src="images/ui-diagnose-dark.png" width="100%" />
</p>
<p align="center"><em>Fig. 5. Tuning diagnosis view (Bench Dark theme): entering a symptom (such as high resonant frequency on a 2.4 GHz divider) brings together matching rules, historical sensitivity, and parameter ranges with clickable citation IDs.</em></p>

### 3.4 Fabrication Files and Context-Friendly MCP Tools

- **PCB/CAM support**: single-pass `IPC-2581` XML parsing with controlled-impedance rules; exact Gerber `G02/G03` arc extents, aperture widths in mm, and fill-region counts; Excellon drill diameters, routed slots, and blind/backdrill spans; in-memory ODB++ `matrix` listing; and SHA-256 / path-traversal-checked `.rfpack.zip` (`v1.0`) bundles.
- **Progressive MCP tools**: starts in `compact` mode with just `7` common tools so AI agents do not waste prompt budget on 29 schemas at once; pass `--profile full` to expose all `29` tools.
- **Conflict detection without cross-unit noise**: buckets comparisons by `(metric_tag, unit)` so return loss in dB and insertion loss in dB are never falsely reported as conflicting.
- **Credibility & `N-6` incomplete-evidence gating**: `contract_bridge.py` downgrades incomplete evidence (`evidence_complete=False` incl. SQLite `0`, `OUT_OF_SCOPE`, partial `measured_mask`, missing band, or ambiguous/unestimated error bars) to `contract_verified=None` (never `1`), while explicit physics failures stay `0`. All 9 AST call sites across 7 modules / 8 functions (`dataset_export`, `family_exchange`, `finder`, `pareto`, `plugins/rfauto`, `priors`, `service`) share `is_contract_untrusted_for_prior()` so incomplete or NDA rows cannot leak into priors, datasets, or rankings.

---

## 4. How Confidential (NDA) Folders Are Isolated

Labs often keep open papers and restricted customer projects inside the same library. `rfauto-kb` enforces a straightforward rule: **any root marked `roots.nda = 1` is excluded *before* search ranking, curve matching, aggregation, web display, or export**. Only an explicit `--include-nda` flag in your local CLI lets you see those entries (and it cannot be combined with multi-library federation).

```mermaid
flowchart TD
  ROOT["Registered Source Folder"] --> CHK{"Marked as<br/>confidential (NDA)?"}
  CHK -- "No (open folder)" --> PUB["Available across search, curves,<br/>summaries, web UI, MCP & export"]
  CHK -- "Yes (NDA folder)" --> GATE{"Where is the query coming from?"}
  GATE -- "MCP / Web UI / Aggregates /<br/>Exports / Federation" --> BLK["Blocked before calculation<br/>(no leaked counts, no starved top_k)"]
  GATE -- "Local CLI (default)" --> HINT["Hidden by default<br/>Shows nda_roots_excluded hint on 0 hits"]
  GATE -- "Local CLI with --include-nda" --> LOC["Shown locally in this terminal only<br/>(refused with --attach-lib)"]
```
<p align="center"><em>Fig. 6. NDA isolation boundary. Filtering before aggregation prevents both indirect leaks through summary numbers and hidden items crowding out open results in <code>top_k</code>.</em></p>

When an archive contains an exact duplicate of an already-indexed standalone file (matching SHA-256, kind, and locator), the duplicate copy is folded automatically so search results stay clean.

---

## 5. Verified Numbers at a Glance

| Metric | Measured Result | Notes |
| :--- | :--- | :--- |
| Footprint & structure | **`2` core deps**, **`51` top-level `*.py` / `49` non-dunder (`110` total `.py`)**, `SCHEMA_VERSION = 17` | Core requires only `typer` and `pyyaml` |
| MCP tool count parity | **`compact 7` / `full 29 == 29 == 29`** | Server, docs, and tests stay in lockstep |
| Retrieval & abstention | **`nDCG@10 = 1.0`**, **`abstention = 1.0`** | Zero made-up hits on unanswerable queries |
| Multi-format folder eval | **`Recall@5 >= 0.95`**, **`MRR@5 >= 0.88`** | `0` out-of-band noise, `0` NDA leaks |
| Gerber arc extrema test | **`200/200`** random quarter-circle arcs | Handles 4 candidate centers & degenerate arcs |
| Automated tests | **`1,065` Python passed (`4` skipped)** | Zero `click` runtime requirement (`typer` + `pyyaml` only); clean `secret_scan` (`review: 0`) |
| Dedup, stats & family recall (`C-9`/`C-3`) | **`100%` (`100/100`) recall on `560`-asset corpus** | Canonical title & NDA isolation, short-`.s2p` dedup, direct `stats --by kind` grouping |
| `failure_radar` & Mission C v5b (5D EM) | **`182–242×` build cache (`7.0–8.8 ms` query)** | Seven-state skip, zero-coupling `band_hz -> df.band`; **`advisory_only`** (`B=12 C vs C0 +0.37 dB, p=0.414`; `B=20 +0.33 dB, p=0.129`) |
| Messy-folder cold scan (`--fast`) | **`139.30 s`** (vs `274.29 s`, **`1.97x` faster**) | `0` failures, `25.43 MB` DB, `203` curves, `635` facets |
| Local web UI (`dkb serve`) | Offline, dark/light themes, `ZH`/`EN` | 6-step guide, glossary, read-only WAL pool |

---

## 6. What Worked, Pitfalls, and Falsified Approaches

### 6.1 What Worked Well
1. **Simple deterministic search at the core**: for exact part numbers, substrate thicknesses, tolerances, and curves, SQLite WAL + FTS5 + `BM25F` + unit normalization beat mandatory LLM/vector stacks on both accuracy and offline simplicity.
2. **Showing AI agents 7 tools first**: keeping the default MCP surface small saved prompt space and cut down tool-selection mistakes.
3. **Filtering NDA roots before aggregating**: fixed both indirect count/average leaks and `top_k` starvation in one stroke.
4. **Separating statistics from solver truth**: stamping every summary and suggestion with `derived=True` and `not_a_solver_result=True` stopped downstream tools from mistaking priors for EM results.

### 6.2 Negative Results & Falsified Approaches

| Approach We Tried / Dropped | What Actually Went Wrong | Replacement We Shipped |
| :--- | :--- | :--- |
| Mandatory vector DB & LLM runtime | Heavy offline install, network risk, and brittle exact-token recall on RF part IDs | 2-dep SQLite + `BM25F` core with optional local ONNX `[vectors]` |
| Exposing all `29` MCP tools upfront | Wasted prompt budget and confused tool routing | Default `compact` (`7` tools) + `--profile full` (`29` tools) |
| Filtering NDA items after aggregation | Aggregate stats could leak restricted data or crowd out open hits | Exclude `roots.nda = 1` before ranking and aggregation |
| Line-order PDF parsing & missing `pypdfium2` | Scrambled 2-column tables and subscripts; `.[docs]` silently fell back to L0 | Column-aware order, subscript merge, booktabs support, `pypdfium2>=4` |
| Endpoint-only Gerber arcs & 2-pass IPC-2581 | Wrong `G74` arc boxes; double memory on `48 MB` XML files | Exact 4-center arc bounds + single-pass parser (`318 -> 116` LOC) |
| Returning zero-overlap curves & unbucketed diffs | Flooded curve search with unrelated bands; false cross-unit conflict alerts | Drop zero-overlap by default; bucket diffs by `(metric_tag, unit)` |

---

## 7. Current Status, Honest Limits & Further Reading

- **Status — Feature-Complete (`v0.16.1`, Maintenance Mode)**: day-to-day offline search, curve matching, fabrication file indexing, pluggable `design_kb.analyzers` memory analyzers, and fail-closed NDA isolation are mature, de-hyped, and stable. No further major features are planned; future updates will cover bug fixes and format compatibility.
- **Honest PDF limit**: pure rule-based PDF parsing (`pdfplumber` + thin-line/caption heuristics) works well on clean native vector tables, but does not reliably parse scanned PDFs, screenshots, or complex merged cells. For heavy scanned literature tables, enable the optional `docling` backend already wired into the repo.
- **Not a simulator or physics judge**: `rfauto-kb` never solves EM fields and never issues pass/fail physics verdicts (`is_health_verdict=False` on `hygiene-audit`). Use `rfauto-contract` for passivity, reciprocity, and spec checks.
- **Offline by default**: no cloud uploads, no runtime weight downloads, no reverse `import rfauto`, and read-only `?mode=ro` mounting when used as a plugin.
- **More docs**: [`architecture.md`](architecture.md) · [`search.md`](search.md) · [`connectors.md`](connectors.md) · [`privacy.md`](privacy.md) · [`mcp.md`](mcp.md).
