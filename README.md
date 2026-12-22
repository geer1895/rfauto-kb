<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/rfauto-ecosystem-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="assets/rfauto-ecosystem-light.svg" />
    <img alt="RFAuto Ecosystem Architecture" src="assets/rfauto-ecosystem-light.svg" width="100%" />
  </picture>
</p>

<h1 align="center">rfauto-kb (<code>design-kb</code>)</h1>

<p align="center">
  <img alt="License: Apache-2.0" src="https://img.shields.io/badge/License-Apache--2.0-0D9488?style=flat-square" />
  <img alt="Python 3.11+" src="https://img.shields.io/badge/Python-3.11%2B-334155?style=flat-square" />
  <img alt="RFAuto Ecosystem" src="https://img.shields.io/badge/RFAuto-Memory%20Plane-0D9488?style=flat-square" />
  <img alt="100% Standalone" src="https://img.shields.io/badge/100%25-Standalone-0D9488?style=flat-square" />
</p>

<p align="center">English | <a href="README_zh.md">简体中文</a></p>

## What Is This in 30 Seconds?

Think of **`rfauto-kb`** as **a private, offline library of your past RF designs**: it indexes historical runs, S-parameter sweeps, datasheets, and notes into searchable structures, Worked-Case Cards, and warm-start priors over `CLI / Web UI / MCP`, keeping engineering data local by default.

> **No suite lock-in.** Part of the **RFAuto** open-source ecosystem — **100% standalone** with zero runtime imports from `rfauto`. Repository: `rfauto-kb` · Python package: `design-kb` · Import: `design_kb` · CLI: `dkb`.

### Where `rfauto-kb` Fits in the RFAuto Family

| Repository | Layer | What It Does | Standalone? |
| :--- | :--- | :--- | :--- |
| `rfauto` | Orchestration | Runs AI agents, optimization loops, and solver schedules | Optional host |
| **`rfauto-kb`** (`design-kb`) | **Memory** | **👉 This Repo** — Stores reusable past RF designs and priors offline | **Yes (`MCP / JSON`)** |
| `rfauto-contract` (`rf-contract`) | Verification | Checks physics limits, `.sNp` health, and spec rules | Yes (zero solver, zero LLM) |
| `rfauto-helm` | Compute | Fast open-source frequency-domain EM sweep engine | Yes (zero LLM) |

### Which Package Should I Install?
- Want **offline RF project memory, Worked-Case Cards, and optimization priors** → install `rfauto-kb` *(this repo)*.
- Want **end-to-end automated design loops and solver orchestration** → install `rfauto`.
- Want **solver-agnostic S-parameter checks and physics bounds** → install `rfauto-contract`.
- Want **open-source frequency-domain EM sweep acceleration** → install `rfauto-helm`.

> **Using an AI coding agent?** Point it to [AGENTS.md](AGENTS.md) and [skills/rfauto-kb/SKILL.md](skills/rfauto-kb/SKILL.md) for commands, exit codes, and guardrails.

---

## Install: Standalone vs Family (GitHub-Only, No PyPI)

`design-kb` is distributed **only from GitHub** (source checkouts and GitHub Release wheels/sdists — permanently **no PyPI** upload).

- **Standalone install** (zero `rfauto`, zero `rfauto-contract`, zero `rfauto-helm` required):

```bash
git clone https://github.com/geer1895/rfauto-kb.git
cd rfauto-kb
pip install -e "."                     # core: catalog, FTS5, structured facets, priors, waveforms, family exchange v1.0
pip install -e ".[mcp]"                # + MCP server (compact 7-tool & full 54-tool profiles)
pip install -e ".[analytics]"          # + optional DuckDB engine for large analytical aggregations
pip install -e ".[docs,ocr]"           # + PDF/Office/HTML/EPUB and local OCR
pip install -e ".[all]"                # all permissively licensed optional extras (no AEDT license required)
```

- **Family install** (optional peer integration via neutral `.rfpack.zip` / JSON v1.0 contracts or entry points — install peer repos from GitHub Releases or source checkouts only).

Python 3.11+. No model weights are downloaded at runtime.

## Quick Start

```bash
dkb doctor
dkb demo
dkb --home dkb-demo-library search "isolation resistor"
dkb --home dkb-demo-library case wilkinson_power_divider --json
dkb --home dkb-demo-library accelerate wilkinson_power_divider --json
dkb --home dkb-demo-library wave-search --f-min 2.3 --f-max 2.5 --s11-max -15 --json
dkb --home dkb-demo-library serve --port 8780
```

> Always pass `--home <library_dir>` **before** the subcommand.

## What's New in 0.8.0

- **Neutral Family Interchange v1.0 & `rfauto-helm` Connector (41 built-in connectors)**: added `connectors/rfauto_helm.py` (recognizing `run.json`, `exact_adjoint_helm` `gradients.json`, and `.rfpack.zip` with strict path validation & SHA-256 verification), `family_exchange.py` (`solver_hints.json`, `spec_targets.json`, `.rfpack.zip` inspect/import/export, `diagnose_symptom`, `hygiene_audit`), `query_root_cause_notes` (`?mode=ro`), `POST /api/rfpack/inspect`, `examples/public_arena_60s.py`, GitHub Release workflow (no PyPI), 6 new CLI commands, and 5 new MCP tools (**54 full / 7 compact**).

## Highlights from 0.7.1

- **RFAuto Family Integration Alignment**: exported pre-instantiated `rfauto.priors:rfauto-kb` singleton (`RfAutoKbPrior`, strictly read-only `?mode=ro` over `prior_export.build_prior_spec`); kept cold-start templates unblocked by default in `RfAutoKbGate` (opt-in `require_kb_prior=True` restores strict prior gating); accepted `model_type` alias in `RfAutoKbHook`/`RfAutoKbGate`; updated `contract_bridge` to extract `CheckResult.rule_id`; preserved F-020 substrate/bounds metadata keys and recognized `helm` in `rfauto_common.fidelity_tier`.

## Highlights from 0.7.0

- **Optional DuckDB `[analytics]` & Vectorized EM Manifold**: opt-in `pip install -e ".[analytics]"` (`duckdb_bridge.py`) with threshold-based automatic routing, offline-safe `LOAD sqlite`, `duckdb_knowledge_gap_agg`, safe read-only external CSV/Parquet joins, and `benchmark_duckdb_vs_sqlite`; vectorized `em_manifold.py` (tuple fetching, `O(M)` sibling template backfill, JSON1 SQL extraction, top-K `shape_invariants`, lazy NumPy distance matrix).
- **Multilingual, MUVERA FDE & Exact Sparse Retrieval**: cross-lingual anchor fusion, concise-CJK alias BM25, bounded `sibling_drilldown`, `LONG_EN` Stage-1 high-IDF FTS turbo, `muvera.py` (MUVERA FDE asymmetric sum-vs-mean encoding approximating ColBERT MaxSim), and `SparseInvertedIndex` with exact MaxScore/WAND early termination.
- **S-Parameter Causality, Mixed-Mode, Convergence & Datasheet Compare**: added IFFT/Kramers-Kronig causality telemetry and 4-port mixed-mode (`--port-map 12_34|13_24`) in `sparam_hygiene.py` (`is_health_verdict=False`), HFSS adaptive-pass and openEMS energy-decay convergence telemetry (`dkb convergence`), citation-locked datasheet/laminate comparison matrices (`dkb compare-parts`), and opt-in rational pole/`Q`/transmission-zero fingerprints (`rational_fingerprint.py`).
- **Orchestrator Readiness, CLI & MCP 49/7 Tools**: added `dkb manifest`, `dkb bench`, `dkb convergence`, `dkb compare-parts`, `dkb design-brief`, and `dkb sparam-hygiene --port-map`; expanded MCP `full` profile from **44 → 49 tools** (`compact` stays **7 tools**) with `dkb_manifest`, `dkb_discover_tools`, `dkb_design_brief`, `dkb_convergence`, and `dkb_compare_parts`.
- **Loop Bench v6.2 & 30 Feature Flags**: Causality & Mixed-Mode telemetry strip, 30-feature matrix (**18 Default ON / 12 Default OFF**), DuckDB status in Models Doctor, Part Compare view, Solver Convergence card, and Orchestrator Manifest viewer.

## Modular Plugins & Feature Toggles (30 Features: 18 Default ON, 12 Default OFF)

All 30 built-in capabilities are declared in `design_kb.features` with zero hidden optional imports. Third-party packages can extend this list via the `design_kb.plugins` entry point group.

| Feature ID | Category | Default | Optional Extra / CLI | Purpose |
| :--- | :--- | :--- | :--- | :--- |
| `retrieval_xray` | retrieval | **ON** | — | Explain per-candidate scores, fusion ranks, and filter drops. |
| `tree_index` | retrieval | **ON** | — | Build deterministic hierarchical summary trees over ingested files. |
| `bitemporal_conflicts` | memory | **ON** | — | Track event vs. ingest time and surface conflicting design notes. |
| `failure_radar` | rf_brain | **ON** | — | Cluster historical RF failures and warn before similar runs. |
| `em_manifold` | rf_brain | **ON** | — | Search RF designs over dimensionless EM parameter neighborhoods. |
| `knowledge_gap` | memory | **ON** | — | Highlight under-covered bands, substrates, templates, and missing evidence. |
| `design_lineage` | memory | **ON** | — | Trace provenance across templates, runs, S-parameters, and notes. |
| `auto_dossier` | automation | **ON** | — | Assemble structured Markdown/LaTeX dossiers with citation certificates. |
| `pack_signing` | federation | **ON** | — | Sign and verify exported `.dkbpack` v2 knowledge packs. |
| `sketch_search` | retrieval | **ON** | — | Match S-parameter curves from user-sketched target masks. |
| `formula_normalizer` | retrieval | **ON** | — | Normalize RF formulas, units, and symbolic terms before lexical indexing. |
| `robustness_atlas` | rf_brain | **ON** | — | Estimate empirical neighborhood robustness of recorded RF design points. |
| `sparam_hygiene` | rf_brain | **ON** | — | Audit S-parameter assets for passivity, reciprocity, and sweep hygiene. |
| `mcp_token_budget` | automation | **ON** | — | Compact oversized MCP tool payloads to stay within caller token budgets. |
| `sibling_drilldown` | retrieval | **ON** | — | Drill down from matched summary assets to high-value sibling evidence. |
| `solver_convergence` | rf_brain | **ON** | — | Parse HFSS adaptive pass and openEMS FDTD energy-decay convergence telemetry. |
| `datasheet_compare` | rf_brain | **ON** | — | Compare indexed RF component datasheet specifications side by side. |
| `orchestrator_manifest` | automation | **ON** | — | Expose capability manifest, progressive MCP tool discovery, and design briefs. |
| `late_chunking` | retrieval | OFF | — | Context-preserving late chunking before per-segment pooling. |
| `bge_m3_multi_head` | retrieval | OFF | `vectors` | Dense + sparse lexical retrieval via local ONNX BGE-M3. |
| `visual_page_index` | multimodal | OFF | `ocr`, `pillow` | Store multi-patch visual embeddings for PDF/report pages. |
| `mineru_marker_parser` | parsing | OFF | `mineru\|marker` | Parse complex scientific PDFs via local MinerU or Marker CLI. |
| `plot_digitizer` | multimodal | OFF | `pillow` | Digitize S-parameter and response curves from raster plot images. |
| `bench_photo_diag` | multimodal | OFF | `pillow` | Assist inspection of bench/PCB measurement photos against notes. |
| `file_watcher` | automation | OFF | `watchdog` | Watch configured roots with watchdog for incremental re-ingestion. |
| `raptor_llm_tree` | memory | OFF | — | Enable optional LLM-synthesized abstractive RAPTOR tree summaries. |
| `multi_lib_federation` | federation | OFF | — | Federate read-only queries across attached local design-kb libraries. |
| `duckdb_analytics` | performance | OFF | `duckdb` | Accelerate large analytical aggregations over library tables with DuckDB. |
| `muvera_fde` | retrieval | OFF | — | Compress multi-vector embeddings into fixed-dimensional encodings (MUVERA FDE). |
| `rational_fingerprint` | rf_brain | OFF | — | Extract rational pole-residue fingerprints from recorded S-parameter sweeps. |

Manage flags with the CLI:

```bash
dkb --home <lib> features list
dkb --home <lib> features enable multi_lib_federation
dkb --home <lib> features disable raptor_llm_tree
```

Or configure them in `dkb.toml`:

```toml
[features]
multi_lib_federation = true
duckdb_analytics = true
auto_dossier = false
```

For per-command overrides, set environment variable `DKB_FEATURE_<ID>=1` or `0` (for example, `DKB_FEATURE_MULTI_LIB_FEDERATION=1`). Precedence is: default < `dkb.toml [features]` < `DKB_FEATURE_<ID>`.

## Highlights from 0.6.0

- **English & Bilingual RF Retrieval (`formula_normalizer`, 75 synonym groups)**: normalizes RF formulas, units, and UK/US spelling variants before lexical indexing, backed by a 42-query zero-NDA English RF benchmark (`examples/eval_english_rf.yaml`) and two-stage high-IDF FTS5 turbo search (`fts_stage`: `stage1_high_idf` / `stage2_full` / `full`).
- **40-Connector Verified Golden Matrix & Depth Tiers**: hardened ADS, CAD, PCB, IPC-2581, instrument, Touchstone, and VNA CSV dialect parsers, fixed ReDoS patterns, and verified a 40/40 golden E2E + fuzz matrix — see depth tiers in [docs/connectors.md](docs/connectors.md).
- **RF Brain v2, Robustness Atlas & S-Param Hygiene**: upgraded `failure_radar` v2 and `em_manifold` v2; added empirical neighbor robustness rankings (`dkb robustness`, `plateau` / `moderate` / `cliff`) and factual S-parameter consistency telemetry (`dkb sparam-hygiene`, `||S||₂`, reciprocity, monotonicity, unit hints — explicitly `is_health_verdict=False`).
- **Federation, DuckDB Opt-In, Token Budgets & Compatibility Tooling**: read-only multi-library federated search with strict NDA isolation (`multi_lib_federation`), opt-in `duckdb_analytics`, default-on `mcp_token_budget` compaction, **`dkb compat`**, **`dkb models doctor`**, and ONNX execution provider controls with P-114 space guards.
- **Loop Bench v6.1 & MCP 44/7 Tools**: workbench UI `v6.1` with Pareto Robustness Flatness badges, Curves S-Param Telemetry strip, Search `Primary`/attached library pills, Retrieval X-Ray FTS Turbo stage pills, Models Doctor status card, and MCP `full` profile with **44 tools** (`compact` remains **7 tools**).

## Highlights from 0.5.0

- **Modular Plugin & Feature-Toggle Architecture (`dkb features`)**: initial 18 built-in feature registry (10 Default ON / 8 Default OFF) with `design_kb.plugins` entry-point extensibility.
- **Loop Bench v6.0 RF Lab Cockpit (`dkb serve`)**: Retrieval X-Ray stage score bars, Sketch-to-Design S11 canvas, Failure Archetype Radar, Knowledge-Gap SVG heatmap, Design Lineage time-machine + What-If Jacobian preview, Evidence-Locked Auto-Dossier, and Bi-temporal Conflict viewer.
- **MCP 41-Tool Full Profile & Signed `.dkbpack` v2**: expanded `full` profile to 41 tools (`compact` 7 tools), plus integrity-signed `.dkbpack` v2 packs, opt-in `dkb watch`, MinerU/Marker CLI bridge, visual page index, raster plot digitizer, and bench photo diagnostics.

## Highlights from 0.4.0

- **Schema v10 & Scale/Speed Engine**: additive `hyperedges` table and `dimensionless_json` facet projection; memory-mapped `int8-mmap` and SQLite `binary-int8` vector index backends; warm-process `dkb daemon`; parallel multi-worker ingest; and Turbo FTS5 indexing.
- **40 Zero-License Built-In Connectors**: added pure-stdlib **`AntennaPatternConnector`** (`.ffd`, `.ffe`, `.msi`, `.pln`, `.pat` polar cuts, peak gain, HPBW-E/H, F/B, SLL, XPD) alongside `IbisConnector`, `InstrumentTraceConnector`, `Ipc2581Connector`, and static `CstConnector` metadata parsing.
- **Dimensionless Cross-Band Invariants (`dkb dimensionless` / `dkb_dimensionless_search`)**: first-order `L/lambda_g` and `W/h` starting-range scaling across frequencies and substrates with explicit solver-check warnings and `asset_id` citations (`derived=True`, `not_a_solver_result=True`).
- **Multi-Fidelity Bias Profiling (`dkb fidelity-bias`) & RF Hypergraph Counterfactuals (`dkb hypergraph`)**: cross-tier median shifts (`openems` / `hfss` / `ads` / `cst` / `meas`) with confidence grades and pre-compensation hints; deterministic co-occurrence hyperedges for cohort delta, failure-cluster, and rule-shift analysis.
- **Portable `.dkbpack` Packs, MCP 31-Tool Full Profile & Loop Bench v5.0 Cockpit (`dkb serve`)**: offline shareable packs with strict NDA filtering, expanded 31-tool MCP `full` profile (`compact` remains 7 tools), interactive SVG **Polar Radiation Pattern** chart, Cross-Band & Hypergraph Cockpit, and live `/api/perf-stats` telemetry.

## Highlights from 0.3.0

- **Schema v9 Additive Foundation**: durable `outcome_receipts` surviving full `graph.build()`, `waveform_features`, persistent content-addressed SQLite `inference_cache`, and temporal lifecycle columns on `design_notes` (`confidence_state`: `active` / `validated` / `contested` / `superseded`).
- **Physics-Aware RF Waveform Feature Engine 2.0 (`dkb wave-features` / `dkb compare-curves`)**: resonance dips, `-10 dB` bandwidth & `FBW%`, loaded `Q_L`, unwrapped-phase group delay, 3/4-port amplitude/phase balance & isolation, Hann-windowed IFFT TDR top-3 peaks (pure-Python Cooley-Tukey fallback), feature-based `dkb wave-search`, and Sim-vs-Meas differential diagnosis with rule citations (`derived=True`, `not_a_solver_result=True`).
- **Geometry- & Gradient-Aware Acceleration 2.0 (`dkb jacobian` / `dkb_jacobian`)**: empirical local Jacobian atlas (single-parameter FD + regularized ridge slopes, sign consistency, step hints), correlated basin manifolds (regularized covariance, Cholesky, PCA axes, Spearman coupling, Mahalanobis OOD scoring), self-calibrated leave-one-run-out (`LORO`) negative-transfer confidence, Space-Mapping cross-fidelity offsets, and zero-leakage `mahalanobis_ellipsoid` replay arm.
- **Contextual Retrieval & Single-Machine Performance**: zero-LLM heading breadcrumbs & short-table `context_preamble`, universal bilingual RF textbook synonyms, `BM25F` weighting, same-file sibling context boost, query-centered `900`-char rerank window, persistent query/rerank `inference_cache`, `design_facets` migration across core query engines, and 23× faster MinHash densification.
- **Deterministic Consolidation, Graph Explanations & Zero-License Static EDA**: `dkb consolidate`, `dkb graph explain`, pure-text **`SonnetConnector` (`.son`)**, KiCad `.kicad_sch` component/label extraction, and enhanced static `.aedt` sweep/`MaxDeltaS`/stackup hints.
- **Loop Bench v4.0 Cockpit (`dkb serve`) & MCP 2026 (`compact` 7 / `full` 27 tools)**: Pro interactive Smith chart (`Z`, `Y`, `VSWR`, `RL`, constant-`Q` circles, admittance grid, Sim-vs-Meas `ΔS11`), Group Delay & TDR mini-charts, Empirical Jacobian table & debounced What-If sliders, interactive SVG Provenance Graph Explorer, and per-server lock releasing during heavy I/O and ONNX inference.

## Highlights from 0.2.0

- **Indexed RF Design Facets & Waveform Signatures (Schema v8)**: structured queries over `design_facets` and float32 resampled S-parameter `waveform_signatures` (`dkb rebuild-facets`, `dkb rebuild-waveforms`, `dkb wave-search` mask & curve similarity/`diagnose` search).
- **Worked-Case Cards (`dkb case` / `dkb_case`)**: deterministic, token-budgeted dossiers combining verified precedents, sensitivity rankings, tuning trajectories, anti-patterns, rules, approved notes, and deduplicated `asset_id` citations.
- **Optimization Acceleration Plans (`dkb accelerate` / `dkb_accelerate`) & Nearest-Eval Lookup (`dkb nearest-eval` / `dkb_nearest_eval`)**: robust parameter quantiles, multi-modal basin clustering, sensitivity dimension-freezing hints, caution zones, multi-fidelity delta maps, and normalized k-NN lookup (explicitly labeled `derived=True`, `not_a_solver_result=True`).
- **Zero-AEDT Static `.aedt` L1 Parsing & On-Demand Single-File Read (`dkb read` / `dkb_read_file`)**: extracts project name, design types, variables, materials, ports/boundaries, and setups from structured ASCII `.aedt`/`.aedtz` files without launching AEDT. Optional L2 PyAEDT reads require both `[ingest] ansys_read = true` and either `[ingest] ansys_agent_read = true` or explicit `--allow-aedt`, protected by a single-instance PID/staleness lock.
- **Compact 7-Tool MCP Profile (`dkb mcp --profile compact`)**: lean tool surface tailored for local 7B–32B models alongside the full 23-tool profile (`--profile full`). Resource links, locked dynamic resources/prompts, and paginated `dkb_get`.
- **Loop Bench v3.1 Modular Web UI (`dkb serve`)**: zero-CDN ES-module workbench with `Bench Dark` / `Lab Paper` themes, teal `#0D9488`/`#2DD4BF` accents, `ZH`/`EN` toggle, interactive quick guide, fixed Smith chart plotting complex $\Gamma = S_{11}$ directly with VSWR circles, strict CSP, `allow_nan=False`, 16 MB request limit, and built-in read-only demo fallback for empty libraries.
- **Optional RFAuto Family Integration**: exports pre-instantiated stateless singletons for `rfauto.hooks` (`rfauto_kb_hook`) and `rfauto.candidate_gates` (`rfauto_kb_gate`) with zero `import rfauto` and zero silent `~/.design-kb` creation; optional `rfauto-contract` bridge (`[ingest] contract_check = false` by default) records `physics_verified` audits and filters invalid data out of priors/finder/dataset exports by default.
- **Hardened Security, S-Parameter & Physics Core**: unified single-source redaction/scanning (`design_kb.security`), NDA root enforcement in `dataset_export`, singleton `realpath` write guard + POSIX `dir_fd` subprocess guard, `TarExpander` (`.tar`, `.tgz`, `.tar.gz`, `.tar.bz2`, `.tar.xz`), Touchstone 1.0/2.0 complex `DB` phase support, multi-port wrapped-row parsing, and fixed wavelength/impedance scaling rules in `transfer.py`.

## Five Levels of Understanding

| Level | Meaning | Example |
| :--- | :--- | :--- |
| L0 | Catalog only | Unrecognized binary mesh: name, path, size, SHA-256 |
| L1 | Parsed deterministically | Touchstone/CITIfile/MDIF, `.aedt` static ASCII, TAR/ZIP, CSV/tables, netlists, KiCad/Gerber/GDS |
| L2 | Vendor tool on a copy | Ansys `.aedt`/`.aedtz` via PyAEDT (explicitly gated) |
| L3 | Document structure | PDF/DOCX/PPTX/HTML/EPUB headings, tables, figures with page locators |
| L4 | Human-approved model output | Captions or extractions verified verbatim and approved via `dkb review` |

See [docs/connectors.md](docs/connectors.md) for the generated registry table.

## Privacy & Safety Guarantees

- Source folders are opened **read-only**; `dkb scan` and `dkb read` install an audit-hook write guard (`design_kb.guard`) and subprocess guard (`design_kb.process_guard`).
- All runtime data lives in one SQLite library directory you choose (`--home` / `DKB_HOME`).
- Zero telemetry, zero runtime model downloads, zero external CDNs in the web UI.
- `dkb export` and `dkb export-dataset` exclude `roots.nda`, scrub machine/credential patterns, and refuse output if findings remain.
- `dkb serve` and `dkb mcp --transport http` bind to loopback (`localhost`) by default with strict CSP, `nosniff`, `DENY`, `no-referrer`, and `no-store`.

## License & Documentation

- **License**: Apache-2.0 — see [LICENSE](LICENSE) and [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md).
- **Guides**: [docs/cli.md](docs/cli.md) · [docs/mcp.md](docs/mcp.md) · [docs/agents.md](docs/agents.md) · [docs/configuration.md](docs/configuration.md) · [docs/connectors.md](docs/connectors.md) · [docs/search.md](docs/search.md) · [docs/models.md](docs/models.md) · [docs/limits.md](docs/limits.md) · [CONTRIBUTING.md](CONTRIBUTING.md) · [SECURITY.md](SECURITY.md) · [CHANGELOG.md](CHANGELOG.md).
