# `rfauto-kb` (`design-kb`): Offline Read-Only RF Design Memory, Structured Indexing, and Cited Prior Retrieval

**Version:** `0.10.0` · **License:** Apache-2.0 · **Stack:** Python 3.11+ (`typer` + `pyyaml` core deps, SQLite WAL + FTS5 Schema v15) · **Companion:** [简体中文版](TECHNICAL_OVERVIEW_zh.md)

## Abstract

`rfauto-kb` (Python package `design-kb`, CLI `dkb`) converts heterogeneous, dark-data RF/EDA engineering directories—Touchstone sweeps, static `.aedt` archives, KiCad/Gerber/Excellon/IPC-2581/ODB++ fabrication files, two-column IEEE journal PDFs, datasheets, and `.rfpack.zip` solver bundles—into a single-file, air-gapped SQLite knowledge library with provenance citations. Keeping core dependencies strictly to `typer` and `pyyaml` (`87` top-level modules, zero LLM runtime required), it pairs OS-level write-guard hooks with `41` license-free connectors, L0–L4 progressive indexing, hybrid `BM25F` + formula/bilingual synonym search, scale-invariant and Smith-chart waveform retrieval, pre-aggregation NDA isolation (`roots.nda = 1`, with local-CLI-only `--include-nda`), fast parallel ingestion (`scan --fast`), and MAP-Elites prior export (`schematic-seed`). This monograph summarizes the final feature-complete `v0.10.0` architecture, verified retrieval quality, and empirical lessons including retired designs and honest ceilings.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="../assets/kb-architecture-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="../assets/kb-architecture-light.svg" />
    <img alt="rfauto-kb offline engineering knowledge base architecture" src="../assets/kb-architecture-light.svg" width="100%" />
  </picture>
</p>
<p align="center"><em>Fig. 1. Architecture of <code>rfauto-kb</code> (v0.10.0): write-guarded read-only ingestion through 41 connectors into a single-file SQLite WAL/FTS5 library serving CLI, Loop Bench UI, and progressive MCP (7 compact / 56 full tools).</em></p>

---

## 1. Problem Statement & Motivation

Historical RF/microwave projects rarely reuse past effort effectively for three structural reasons:

1. **Fragmented multi-format artifacts**: Critical design facts live across S-parameter curves, nested CAD archives, PCB fabrication files (`Gerber`, `Excellon`, `IPC-2581`, `ODB++`), tabular vendor datasheets, and two-column PDF papers where naive text scrapers scramble substrates and `S11` subscripts.
2. **Confidentiality & read-only requirements**: Engineering directories often mix open references with NDA-protected customer or tapeout assets; cloud vector APIs or mutating indexers are unacceptable in air-gapped labs.
3. **LLM hallucination without citations or physical tags**: Naive RAG retrieves out-of-band curves (`coverage_ratio == 0`), mixes metric units in conflict detection, or silently invents parameter values lacking source provenance.

---

## 2. System Architecture & Core Methods

`rfauto-kb` enforces a strict read-only boundary around every registered source root and routes deterministic extraction through five progressive understanding levels (Fig. 2).

```mermaid
flowchart LR
  SRC["Read-Only Source Roots (.sNp, .aedt, KiCad, Gerber, IPC-2581, PDF, .rfpack)"] --> GRD["Audit-Hook Write Guard + 41 Connectors (L0-L4)"]
  GRD --> DB["SQLite WAL + FTS5 Schema v15 (facets, waveforms, receipts)"]
  DB --> RET["BM25F + Formula/Synonym Norm + Scale-Invariant / Smith Wave Search"]
  RET --> NDA["Pre-Aggregation NDA Filter (roots.nda = 1 Fail-Closed)"]
  NDA --> OUT["Cited Case / Priors / schematic-seed / UI / MCP (7 or 56)"]
```
<p align="center"><em>Fig. 2. Read-only ingestion, progressive SQLite WAL/FTS5 indexing, hybrid deterministic retrieval, pre-aggregation NDA isolation, and cited output surfaces.</em></p>

### 2.1 Write-Guarded Ingestion & 41 License-Free Connectors
- **Hard write protection (`guard.py`, `process_guard.py`)**: Python audit hooks block any write attempt targeting registered source roots before touching disk. Optional missing extras (PDF, OCR, local ONNX vectors) gracefully fall back to L0 cataloging without aborting scans.
- **Fabrication & literature hardening**:
  - **IEEE/journal PDFs (`connectors/pdf.py`)**: XY-cut column separation, subscript merging (`ε_r`, `S_11`, `S_21`, `tan δ`), IEEE Roman-numeral captions (`TABLE I/II/III`), unruled booktabs and thin-rectangle/caption-anchored fallback tables, bold same-size headings, and structured extraction of substrate (`er`, `tan_delta`, `h_mm`) and S-parameter specs directly into `design_facets`.
  - **Messy-directory hardening & fast scan**: Skips standalone EM solver scratch folders (`*.aedtresults`, `*.hfssresults`, `*.maxwellresults`, `*.q3dresults`) and editor/agent noise folders (`.zcode`, `.cursor`, `.vscode`, `.idea`, `.rf_kb`, `.design-kb`); raises static `.aedt` parsing cap to `128 MB`; disambiguates TypeScript `.ts` from Touchstone 2.0 `.ts`; adds `dkb scan --fast` / `--ocr` / `--no-ocr` (preserving `IngestSettings.ocr = True` default) and lazy CLI imports cutting cold-start latency.
  - **PCB/CAM exchange (`pcb_exchange.py`, `ipc2581.py`)**: Single-pass `IPC-2581` XML parser with `<Impedance>` facets, RS-274X/X2 Gerber parser with `G74/G75` arc extrema and aperture mm normalization, Excellon `G85`/backdrill span extraction, and in-memory ODB++ `matrix` archive indexing.
  - **Neutral solver bundles**: Safe `.rfpack.zip` (`manifest.schema_version = "1.0"`) extraction with path-traversal guards and SHA-256 verification, indexing nested `hb_receipt.metrics`, `load_pull_receipt`, `layout_ports`, and inverted `d_*_dp` sensitivity rankings.

### 2.2 Schema v15 Indexing & Deterministic RF Retrieval
- **L0–L4 depth tiers**: `L0` file fingerprint -> `L1` deterministic parse -> `L2` controlled vendor copy read -> `L3` document heading/table/figure anchors -> `L4` review-gated model extraction.
- **Zero-LLM hybrid search**: Weighted `BM25F`, `formula_normalizer`, 75 bilingual RF synonyms, two-stage high-IDF FTS5 pruning, `em_manifold_index` 9D bucketed pruning (`O(Δ)` updates), `rational_fingerprint` (dominant poles, loaded `Q`, transmission zeros), and Buckingham-Pi dispersive scaling (`Hammerstad-Jensen` + `Kirschning-Jansen`).
- **Wave-search & physical diffing**: Default out-of-band rejection (`coverage_ratio <= 0.0` excluded unless `--allow-out-of-band`), frequency/wavelength `scale_invariant=True` matching, Smith-chart complex impedance queries (`reactance_sign`, `gamma_target`, `gamma_radius`), `compare-parts` `tradeoff_matrix`, `component_lineage` BFS, and metric/unit-bucketed `bitemporal.py` conflict detection.

### 2.3 NDA-Safe Priors, `schematic-seed` & Progressive MCP
- **Pre-aggregation NDA isolation & local escape hatch**: `roots.nda = 1` filters execute *before* clustering, MAP-Elites grid construction, waveform/feature retrieval, or `negative_priors` export—guaranteeing zero cross-project leakage and zero `top_k` starvation. Only the local CLI (`dkb search` / `dkb wave-search`) exposes `--include-nda` (refused with `--attach-lib`, bypassing the daemon), returning `nda_roots_excluded` hints on zero-hit default queries; MCP/Web/export/federation remain 100% fail-closed. Archive-nested duplicates matching a non-archive `(content_sha256, kind, locator)` hit are folded with `duplicate_archive_copies_folded`.
- **Survey & schematic seeding (`prior_export.py`)**: `dkb prior --format schematic-seed` emits cited FoM tradeoff tables, stackup/BOM seeds, and diverse MAP-Elites warm-start seeds—every derived field stamped `derived=True, not_a_solver_result=True`.
- **Agent-friendly MCP scaling**: Defaults to `compact` (`7` tools) with `dkb_discover_tools` revealing the full `56`-tool catalog on demand (`--profile full`), avoiding context-window bloat.

### 2.4 Core Schema v15 Tables & Connector Families

| Store / Connector Group | Representative Formats / Tables | Primary Engineering Use |
| :--- | :--- | :--- |
| Full-text & structured facets | `assets`, `fts_assets`, `design_facets` | Sub-second hybrid `BM25F` + SI-normalized SQL filtering |
| Waveform & rational indices | `waveform_signatures`, `rational_fingerprint` | Band/mask `wave-search`, scale invariance, Smith impedance queries |
| Manifold & verification receipts | `em_manifold_index`, `outcome_receipts`, `hyperedges` | 9D bucketed neighborhood lookup & durable `validated_by` lineage |
| EM, PCB & CAM connectors | `.sNp`, `.cti`, `.mdf`, static `.aedt`, KiCad, Gerber, Excellon, IPC-2581, ODB++ | License-free deterministic extraction (`L1`) with zero source writes |
| Docs & solver-bundle connectors | IEEE PDFs, Office, HTML, EPUB, `.rfpack.zip` (`v1.0`) | XY-cut table/substrate capture & SHA-256 verified solver receipts |

---

## 3. Quantitative Validation & Benchmarks

| Evaluation Metric | Verified Result | Notes |
| :--- | :--- | :--- |
| Packaging & structural footprint | **`2` core deps**, **`87` modules**, **`SCHEMA_VERSION = 15`** | Only `typer` & `pyyaml` required at core |
| MCP progressive catalog parity | **`compact 7` / `full 56 == 56 == 56`** | Identical tool count across server, docs & tests |
| BEIR-aligned retrieval & abstention | **`nDCG@10 = 1.0`**, **`abstention = 1.0`** | Zero fabricated hits on unanswerable queries |
| Multi-format RF ingestion eval | **`Recall@5 >= 0.95`**, **`MRR@5 >= 0.88`** | `0` out-of-band leaks, `0` NDA leaks |
| Gerber `G74` arc-extrema verification | **`200/200`** randomized quarter-circle cases | Exact 4-candidate center & `0 deg` degenerate handling |
| Automated test suites | **`1,351` Python passed (`5` skipped)**, **`19/19` JS** | Zero banned marketing terms, `secret_scan` 0 new hits |
| Real-world messy-folder cold scan (`--fast`) | **`139.30 s`** (vs `274.29 s`, **`1.97x`**) | `0` failed, `25.43 MB` DB, `203` waveforms, `635` facets |
| Loop Bench UI (`dkb serve`) | Zero external CDN, `Bench Dark` / `Lab Paper` | `ZH`/`EN`, 6-step tour, 14-term glossary, read-only WAL pool |

---

## 4. Empirical Lessons: What Worked & Negative Results

### 4.1 What Worked
1. **Minimal deterministic core**: SQLite WAL + FTS5 + `BM25F` + formula/unit normalization outperformed heavy mandatory LLM/vector stacks on exact part numbers, tolerances, substrates, and reproducibility while keeping install footprint tiny.
2. **Progressive MCP discovery**: Starting agents with `7` compact tools and letting them discover the remaining `49` kept tool-selection accurate and token cost low.
3. **Pre-aggregation NDA gating**: Moving `roots.nda = 1` filtering ahead of MAP-Elites and negative-prior aggregation closed both leakage and `top_k` starvation bugs simultaneously.
4. **Explicit provenance stamping**: Tagging every statistical summary, scaling rule, and hygiene telemetry record with `derived=True` and `not_a_solver_result=True` prevented downstream agents from mistaking priors for EM truth.

### 4.2 Negative Results & Falsified Paths

| Falsified / Retired Approach | Observed Failure Mode | Adopted Replacement |
| :--- | :--- | :--- |
| Mandatory dense-vector / LLM runtime | Bloated offline footprint, network risk, and brittle exact-token recall on RF part IDs | 2-dep SQLite WAL + `BM25F` core with opt-in local ONNX `[vectors]` |
| Exposing all `56` MCP tools upfront | Wasted agent prompt budget and increased tool-routing confusion | Default `compact` (`7` tools) + on-demand `dkb_discover_tools` |
| Post-aggregation NDA filtering | Leaked aggregate statistics or starved `top_k` results when NDA roots dominated scores | Fail-closed `roots.nda = 1` exclusion prior to aggregation |
| Line-order PDF parsing & missing `pypdfium2` extra | Scrambled 2-column IEEE tables and split `ε_r`/`S_11` subscripts; `.[docs]` silently fell to L0 | XY-cut columns, subscript merge, booktabs tables & pinned `pypdfium2>=4` |
| Endpoint-only Gerber arcs & dual-pass IPC-2581 | Wrong arc bounding boxes on `G74` arcs; double memory footprint on `48 MB` XML | 4-candidate `G74` extrema + unified single-pass `ipc2581.py` (`318 -> 116` LOC) |
| Returning `coverage_ratio == 0` & unbucketed conflicts | Flooded `wave-search` with out-of-band `.sNp` noise; raised false cross-unit conflict alerts | Default zero-overlap drop + `(metric_tag, unit)` bucketing in `bitemporal.py` |

---

## 5. Feature-Complete Maturity, Honest Boundaries & Deep-Spec Pointers

- **Status — Feature-Complete (`v0.10.0`, Maintenance Mode)**: The core architecture is mature and complete for local, read-only RF engineering memory and prior retrieval. No further major feature expansions are planned; future updates focus strictly on bug fixes and format compatibility.
- **Honest rule-based PDF ceiling**: Pure rule-based parsing (`pdfplumber` + thin horizontal rects + caption-anchored gutters) handles native vector tables cleanly but does not extract complex scanned or screenshot tables reliably. For heavy scanned literature tables, enable the existing optional `docling` visual layout backend rather than adding fragile regex heuristics.
- **Not a physics engine or health referee**: `rfauto-kb` never computes electromagnetic fields and never issues pass/fail physics verdicts (`is_health_verdict=False` on `sparam-hygiene`). All physical passivity/reciprocity verdicts belong to `rfauto-contract`.
- **No external calls by default**: Zero cloud uploads, zero auto-downloaded model weights, zero reverse `import rfauto`, and read-only `?mode=ro` plugin access that never silently creates user-home directories.
- **Deep references**: [`architecture.md`](architecture.md) · [`search.md`](search.md) · [`connectors.md`](connectors.md) · [`privacy.md`](privacy.md) · [`mcp.md`](mcp.md).
