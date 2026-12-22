# Changelog

All notable changes to design-kb are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow
[SemVer](https://semver.org/).

## 0.8.0 - 2026-12-22

Neutral RFAuto Portable Interchange v1.0, first-class `rfauto-helm` / `.rfpack.zip` connector, release CI workflow (GitHub-only, no PyPI), CLI uninitialized-library hint, root-cause note lookup for `rfauto-contract`, symptom diagnosis & hygiene audit, Loop Bench `POST /api/rfpack/inspect`, 41 built-in connectors, and 54/7 MCP tools.

### Added

- **GitHub Release Workflow (`.github/workflows/release.yml`)**: builds wheel + sdist, verifies wheel build from sdist, generates `SHA256SUMS.txt`, and publishes GitHub Release assets on `v*` tags (zero PyPI/twine upload).
- **First-Class `rfauto-helm` & `.rfpack.zip` Connector (`connectors/rfauto_helm.py`)**: registered as the 41st built-in connector; recognizes `rfauto-helm` `run.json` (`schema_version == "3.0"` / `accuracy_certificate` / `active_plugins` / `max_var_bound_db` / `amr_passes`), `exact_adjoint_helm` `gradients.json`, and portable `.rfpack.zip` v1.0 bundles with strict path-traversal rejection and SHA-256 verification.
- **Neutral Family Exchange (`family_exchange.py`)**: `build_solver_hints` (`solver_hints.json` v1.0), `build_spec_targets` (`spec_targets.json` v1.0), `inspect_rfpack`, `inspect_rfpack_bytes`, `import_rfpack`, `export_rfpack`, `diagnose_symptom` (reusing `failure_radar.py`, `refuted_by` edges, stored root-cause tags, and optional S-parameter cues), and `run_hygiene_audit` (missing/corrupt files, convergence failures, coverage gaps, optional `rfauto-contract` physics check, and non-destructive metadata quarantine).
- **Contract Root-Cause Notes Helper (`plugins/rfauto.py`)**: added read-only `query_root_cause_notes(kb_home, root_causes, limit=3)` (`?mode=ro`, returns `[]` when missing, never creates `~/.design-kb`).
- **CLI & MCP Expansion**: added `dkb solver-hints`, `dkb export-targets`, `dkb import-rfpack`, `dkb export-rfpack`, `dkb diagnose-symptom`, and `dkb hygiene-audit`; expanded MCP `full` profile from **49 → 54 tools** (`compact` stays **7 tools**) with `dkb_solver_hints`, `dkb_export_targets`, `dkb_diagnose_symptom`, `dkb_hygiene_audit`, and `dkb_inspect_rfpack`.
- **Loop Bench Endpoint (`web/server.py`)**: added `POST /api/rfpack/inspect` with 16 MiB body cap (`413`), strict CSP, and `allow_nan=False`.
- **Public 60-Second Arena (`examples/public_arena_60s.py`)**: reproducible synthetic cold-start vs KB-warm-start demo with zero private data.

### Fixed

- **CLI Uninitialized-Library Hint (`cli/common.py`)**: emits a stderr hint when `--home` lacks `dkb.sqlite3` (suggesting sibling `<home>-library` when present) without altering stdout JSON schema.
- **`ZipExpander` `.rfpack.zip` Routing (`connectors/archive.py`)**: declines `.rfpack.zip` so `RfautoHelmConnector` owns portable bundles cleanly.

## 0.7.1 - 2026-12-22

Cross-family contract alignment for `rfauto.priors`, cold-start candidate gating, `model_type` compatibility, `rule_id` extraction, and F-020 / `helm` solver recognition.

### Added

- **`rfauto.priors` Entry Point (`plugins/rfauto.py`, `plugins/__init__.py`, `pyproject.toml`)**: added stateless `RfAutoKbPrior` / `rfauto_kb_prior` singleton (`name="rfauto-kb"`) backed strictly by read-only (`?mode=ro`) `build_prior_spec`, never creating `~/.design-kb`, returning `recorded_bounds`, flattened `diverse_seeds`, and `pibo_prior_density` marked `derived=True` and `not_a_solver_result=True`.
- **Structured Run Metadata & `helm` Recognition (`connectors/rfauto_common.py`)**: kept F-020 keys (`substrate_er`, `substrate_h_mm`, `substrate_structured`, `param_bounds`) in `META_KEYS_KEPT` and added `"helm"` to `_ENGINES` so `fidelity_tier("rfauto-helm") == "helm"`.

### Fixed

- **Cold-Start Candidate Gate (`plugins/rfauto.py`)**: `RfAutoKbGate.check` still rejects `physics_verified=False` (including `numpy.bool_`), keeps `rfauto_kb_has_prior: True` when prior exists, and allows cold starts by returning `rfauto_kb_cold_start_allowed: True` by default (returning `rfauto_kb_has_prior: False` only when `require_kb_prior=True`).
- **`model_type` Alias Compatibility (`plugins/rfauto.py`)**: `RfAutoKbHook._handle_pre_solve` and `RfAutoKbGate.check` now resolve `template` / `template_family` / `model_type`.
- **`rule_id` Extraction (`contract_bridge.py`)**: `_extract_summary` now reads `rule_id` first before falling back to `check_id`, `name`, or `"unknown"`.

## 0.7.0 - 2026-12-21

Orchestrator readiness, DuckDB `[analytics]` opt-in, vectorized EM manifold, MUVERA FDE & exact MaxScore/WAND sparse indexing, S-parameter causality & 4-port mixed-mode telemetry, solver convergence telemetry, citation-locked datasheet comparison, rational pole/`Q`/zero fingerprints, 30 built-in features (18 Default ON / 12 Default OFF), 49/7 MCP tools, and Loop Bench v6.2.

### Added

- **Optional `[analytics]` DuckDB Extra (`duckdb_bridge.py`)**: opt-in `duckdb>=1.0` (`pip install -e ".[analytics]"`) with threshold-based automatic routing to SQLite on smaller libraries, offline-safe `LOAD sqlite`, `duckdb_knowledge_gap_agg`, safe read-only external CSV/Parquet joins (`cross_query_external_table`), and reproducible `benchmark_duckdb_vs_sqlite`.
- **Vectorized EM Manifold (`em_manifold.py`)**: tuple fetching, `O(M)` sibling template backfill, JSON1 SQL extraction, top-K `shape_invariants`, and lazy NumPy distance matrix construction.
- **Cross-Lingual, CJK, MUVERA FDE & Exact Sparse Retrieval (`search.py`, `muvera.py`, `multi_head.py`)**: cross-lingual anchor fusion, concise-CJK alias BM25, bounded `sibling_drilldown` (P-112 safe), `LONG_EN` Stage-1 high-IDF FTS turbo, `muvera.py` (MUVERA FDE asymmetric sum-vs-mean encoding approximating ColBERT MaxSim), and `SparseInvertedIndex` with exact MaxScore/WAND early termination.
- **S-Parameter Causality & Mixed-Mode Telemetry (`sparam_hygiene.py`)**: IFFT/Kramers-Kronig causality telemetry and 4-port mixed-mode (`12_34` / `13_24`) S-matrix transform telemetry (factual only, explicitly `is_health_verdict=False`).
- **Solver Convergence, Datasheet Comparison & Rational Fingerprints (`solver_convergence.py`, `datasheet_compare.py`, `rational_fingerprint.py`)**: HFSS adaptive-pass and openEMS FDTD energy-decay convergence parsing linked with `failure_radar.py`; citation-locked, zero-fabrication side-by-side datasheet/laminate comparison matrices; dominant poles/`Q` and finite transmission zero fingerprints extracted from recorded complex S-parameter sweeps.
- **Master Orchestrator Readiness & Reproducible Benchmarks (`orchestrator.py`, `bench.py`)**: `build_orchestrator_manifest`, progressive SEP-1821-style `discover_mcp_tools`, `build_design_brief` pre-simulation brief assembly, and read-only `bench.py` latency probes.
- **30 Built-In Feature Flags (`features.py`)**: expanded from 24 to **30 declarative features** (**18 Default ON**, **12 Default OFF**), adding `sibling_drilldown`, `solver_convergence`, `datasheet_compare`, `orchestrator_manifest` (ON) and `muvera_fde`, `rational_fingerprint` (OFF).
- **CLI & MCP Expansion (`cli/`, `mcp_server.py`)**: added `dkb manifest`, `dkb bench`, `dkb convergence`, `dkb compare-parts`, `dkb design-brief`, and `dkb sparam-hygiene --port-map`; expanded MCP `full` profile from **44 → 49 tools** (`compact` remains **7 tools**) with `dkb_manifest`, `dkb_discover_tools`, `dkb_design_brief`, `dkb_convergence`, and `dkb_compare_parts`.
- **Loop Bench v6.2 (`web/` + `web_static/`)**: Causality & Mixed-Mode telemetry strip, 30-feature toggle matrix, DuckDB availability status in Models Doctor, Part Compare view, Solver Convergence card, and Orchestrator Manifest viewer.

## 0.6.0 - 2026-12-21

Major multilingual retrieval, 40-connector dialect hardening, empirical robustness & S-parameter telemetry, multi-library federation, DuckDB analytics opt-in, MCP token budgeting, CLI/model diagnostics, 24 built-in features (14 Default ON / 10 Default OFF), 44/7 MCP tools, and Loop Bench v6.1.

### Added

- **English & Bilingual RF Retrieval Engine (`formula_normalizer.py`, `synonyms.py`, `examples/eval_english_rf.yaml`)**: formula, unit, and UK/US spelling normalization before lexical indexing; expanded built-in synonyms to 75 bilingual RF/microwave groups; added 42-query zero-NDA `examples/eval_english_rf.yaml` evaluation suite across 7 categories.
- **High-IDF FTS5 Turbo & ONNX Execution Provider Controls (`search.py`, `vectors.py`, `config.py`, `late_chunking.py`)**: two-stage high-IDF FTS5 narrowing (`fts_stage`: `stage1_high_idf` / `stage2_full` / `full`) with automatic fallback; configurable ONNX execution providers and P-114 space guard in local vector indexing; improved late-chunking integration.
- **RF Brain v2, Robustness Atlas & S-Param Physical-Consistency Telemetry (`failure_radar.py`, `em_manifold.py`, `robustness.py`, `sparam_hygiene.py`)**: upgraded Failure Radar v2 and EM Manifold v2; added empirical neighbor robustness flatness ranking (`plateau` / `moderate` / `cliff`, `derived=True`, `not_a_solver_result=True`); added factual S-parameter physical-consistency telemetry (`||S||₂`, reciprocity deviation, frequency monotonicity, unit-mismatch hints, explicitly `is_health_verdict=False`).
- **Read-Only Multi-Library Federation, DuckDB Analytics & MCP Token Budget (`federation.py`, `duckdb_bridge.py`, `mcp_budget.py`)**: opt-in read-only federated search across `[[attached_libraries]]` with strict NDA isolation and RRF merging; opt-in `duckdb_analytics` bridge for large library aggregations; default-on `mcp_token_budget` payload compaction; expanded MCP `full` profile to **44 tools** (keeping `compact` lean at **7 tools**).
- **24 Built-In Feature Flags (`features.py`)**: expanded from 18 to **24 declarative features** (**14 Default ON**, **10 Default OFF**) adding `formula_normalizer`, `robustness_atlas`, `sparam_hygiene`, `mcp_token_budget` (ON) and `multi_lib_federation`, `duckdb_analytics` (OFF).
- **Loop Bench v6.1 (`web/` + `web_static/`)**: bumped `ui_version` to `"6.1"`, added read-only `GET /api/robustness`, `GET /api/sparam-hygiene` (`asset_id` only, no raw filesystem path), `GET /api/models-doctor`, and optional `federated=1` on `GET /api/search`; added Pareto Robustness Flatness badge strip, Curves S-Param Telemetry strip (`"Telemetry (not a verdict)"`), Search library source pills & Retrieval X-Ray FTS Turbo stage pills, Models Doctor status card, and updated 24-feature matrix with full `ZH`/`EN` i18n parity and strict CSP.
- **Compatibility & Diagnostics Surface**: wired `dkb compat`, `dkb models doctor`, `dkb robustness`, and `dkb sparam-hygiene` entry points in CLI/documentation for release verification.

### Fixed & Hardened

- **40-Connector Dialect Hardening & Golden E2E Matrix (`docs/connectors.md`, `tests/test_connector_golden_matrix.py`)**: hardened Touchstone/VNA CSV, ADS, CAD, PCB, IPC-2581, and instrument dialect parsers; fixed ReDoS-prone regex patterns; verified a 40/40 golden E2E + fuzz matrix with documented depth tiers in `docs/connectors.md`.

## 0.5.0 - 2026-12-21

Modular feature-toggle plugin architecture (18 built-in features: 10 Default ON / 8 Default OFF), Loop Bench v6.0 RF Lab cockpit, MCP 41-tool full profile, Retrieval X-Ray & PageIndex tree navigation, BGE-M3 multi-head & late-chunking opt-ins, live file watcher, multimodal report/plot bridges, RF Physical Brain, and signed `.dkbpack` v2 packs.

### Added

- **Modular Plugin & Feature-Toggle Registry (`features.py`, `dkb features`, `design_kb.plugins`)**: 18 declarative built-in capabilities split into 10 Default ON and 8 Default OFF, configurable via `dkb features list/enable/disable`, `dkb.toml [features]`, or `DKB_FEATURE_<ID>=1/0` env overrides; third-party plugins register through `design_kb.plugins`.
- **Retrieval Transparency & Navigation**: Retrieval X-Ray (`explain_search`, `GET /api/search/explain`) exposing per-candidate stage scores, alias expansion, sibling boosts, and timing breakdowns; deterministic PageIndex TOC tree skeleton (`browse_tree`, `GET /api/tree`).
- **Opt-In Advanced Retrieval & Live Ingest**: late chunking (`late_chunking`), local ONNX BGE-M3 multi-head dense + sparse retrieval (`bge_m3_multi_head`), optional LLM-synthesized RAPTOR tree summaries (`raptor_llm_tree`), and watchdog-backed `dkb watch` (`file_watcher`).
- **Opt-In Multimodal & Scientific Parsing**: multi-patch visual page indexing (`visual_page_index`), local MinerU/Marker CLI parser bridge (`mineru_marker_parser`), raster plot curve digitizer (`plot_digitizer`), and PCB/bench photo diagnostics (`bench_photo_diag`).
- **RF Physical Brain & Bi-temporal Memory**: Failure Archetype Radar (`failure_radar`), cross-topology EM Manifold (`em_manifold`), Knowledge-Gap heatmap & recommended anchors (`knowledge_gap`), Design Lineage time-machine + What-If Jacobian preview (`lineage`), Evidence-Locked Auto-Dossier (`dossier`), and bi-temporal note conflict detection (`bitemporal`).
- **Signed `.dkbpack` v2 Packs & MCP 41-Tool Profile**: integrity digests and verification (`pack_signing`), expanded 41-tool MCP `full` profile (while keeping 7-tool `compact` profile intact).
- **Loop Bench v6.0 RF Lab Cockpit (`web/` + `web_static/view_lab.js`)**: new `RF Lab` tab with Retrieval X-Ray bars, pointer-drag Sketch-to-Design S11 canvas, Failure Archetype Radar, Knowledge-Gap SVG heatmap, Design Lineage scrubber + What-If preview, Auto-Dossier Markdown/LaTeX viewer with citation certificate, Bi-temporal Conflicts panel, live 18-feature toggle matrix, 10 new `/api/*` endpoints (`/api/features`, `/api/search/explain`, `/api/tree`, `POST /api/waveforms/sketch-search`, `/api/failure-radar`, `/api/em-manifold`, `/api/knowledge-gap`, `/api/lineage`, `/api/dossier`, `/api/note-conflicts`), and full `demo_fallback` payloads.

## 0.4.0 - 2026-12-21

Scale & speed architecture, 40 zero-license built-in connectors, dimensionless cross-band scaling, multi-fidelity bias profiling, deterministic RF hypergraph counterfactuals, portable `.dkbpack` knowledge packs, MCP 31-tool full profile, and Loop Bench v5.0 polar & cross-band cockpit.

### Added

- **Schema v10 & High-Scale Vector/Ingest Engine**: additive `hyperedges` table and `dimensionless_json` facet projection; memory-mapped `int8-mmap` and SQLite `binary-int8` vector index backends; warm-process `dkb daemon` (loopback RPC avoiding cold restarts); parallel multi-worker ingest; and Turbo FTS5 indexing upgrades.
- **40 Zero-License Built-In Connectors**: added pure-stdlib far-field **`AntennaPatternConnector`** (`.ffd`, `.ffe`, `.msi`, `.pln`, `.pat` extracting peak gain, HPBW-E/H, F/B, SLL, XPD, and E/H cuts), plus `IbisConnector`, `InstrumentTraceConnector`, `Ipc2581Connector`, and `CstConnector` static metadata parsing.
- **Dimensionless Cross-Band Invariants (`dimensionless.py`, `dkb dimensionless`, `dkb_dimensionless_search`)**: first-order `L/lambda_g` and `W/h` projections across frequencies and laminates with explicit solver-check warnings and `asset_id` citations (`derived=True`, `not_a_solver_result=True`).
- **Multi-Fidelity Bias Profiling (`fidelity_bias.py`, `dkb fidelity-bias`, `dkb_fidelity_bias`)**: cross-tier median shifts (`openems` / `hfss` / `ads` / `cst` / `meas`), confidence grading, and pre-compensation hints.
- **Deterministic RF Hypergraph & Counterfactual Impact (`hypergraph.py`, `dkb hypergraph`, `dkb_hypergraph_impact`)**: co-occurrence hyperedges over `(template, substrate, band_bucket, solver, fidelity_tier, verdict, failure_cluster)` enabling cohort delta comparisons, newly triggered rules, and failure-cluster tracking.
- **Portable `.dkbpack` Knowledge Packs**: signed/checked portable export & import workflow for sharing curated RF libraries offline with strict NDA filtering.
- **MCP 31-Tool Full Profile & Loop Bench v5.0 Cockpit (`web/` + `web_static/view_antenna.js`)**: expanded MCP `full` profile to 31 tools (keeping 7-tool `compact` profile intact); added interactive SVG **Polar Radiation Pattern** chart (E/H planes, `-3 dB` HPBW markers, peak dot, KPI strip), Cross-Band & Hypergraph Cockpit, live `/api/perf-stats` telemetry strip, 5 new `/api/*` endpoints (`/api/dimensionless`, `/api/fidelity-bias`, `/api/hypergraph/impact`, `/api/antenna-patterns`, `/api/perf-stats`), and full `demo_fallback` coverage.

## 0.3.0 - 2026-12-21

Major reliability hardening, physics-aware RF waveform intelligence, geometry/gradient acceleration, retrieval & inference caching, temporal cognitive memory, zero-license static EDA, and Loop Bench v4.0 cockpit release.

### Added

- **Schema v9 additive tables & temporal memory columns**: `outcome_receipts` (durable `validated_by`/`refuted_by` receipts surviving full `graph.build()`), `waveform_features`, `inference_cache` (persistent content-addressed query-vector & Cross-Encoder reranker score cache), and temporal lifecycle columns on `design_notes` (`valid_from`, `valid_until`, `superseded_by`, `validated_count`, `refuted_count`, derived `confidence_state`).
- **Physics-aware RF Waveform Feature Engine 2.0 (`waveform_features.py`, `dkb wave-features`, `dkb_waveform_features`, `dkb compare-curves`, `dkb_compare_curves`)**: resonance dips (`f_res_ghz`, `s11_min_db`), `-10 dB` bandwidth & `FBW%`, loaded `Q_L` (only when well-defined), unwrapped phase group delay (`gd_mean_ns`, `gd_ripple_ns`), 3/4-port amplitude/phase balance & isolation, Hann-windowed IFFT TDR top-3 peaks with pure-Python Cooley-Tukey fallback, feature-based `dkb wave-search`, and Sim-vs-Meas differential diagnosis with symptom rule suggestions (all labeled `derived=True`, `not_a_solver_result=True`).
- **Geometry- & Gradient-Aware Acceleration 2.0 (`jacobian.py`, `dkb jacobian`, `dkb_jacobian`, `acceleration.py`, `prior_export.py`)**: empirical local Jacobian atlas (single-param FD + regularized local ridge slopes, sign consistency, step hints, traceable citations), correlated basin manifolds (regularized covariance, Cholesky, PCA axes, Spearman coupling, Mahalanobis p90/p95 OOD scoring, pure-Python Jacobi eigendecomp), self-calibrated leave-one-run-out (`LORO`) negative-transfer confidence, Space-Mapping cross-fidelity offsets, and zero-leakage `mahalanobis_ellipsoid` replay arm in `benchmarks/range_prior/offline_3d.py`.
- **Retrieval Precision & Performance Engine**: zero-LLM contextual heading breadcrumbs & short-table `context_preamble` across `docbuilder`/`markup`/`pdf`/`office`, universal bilingual RF textbook synonyms, `BM25F` column weighting, same-file sibling-document context boost, query-type adaptive routing, query-centered `900`-char rerank window, persistent SQLite `inference_cache`, `design_facets` migration across `prior_pack`/`find_by_spec`/`outcome_points_pack`/`transfer`/`context`/`diagnose`, and 23× faster precomputed MinHash densification in `dedup.py`.
- **Deterministic Offline Consolidation (`consolidate.py`, `dkb consolidate`, `dkb_consolidate_summary`) & Graph Explanation Paths (`graph.explain_path`, `dkb graph explain`)**: zero-LLM per-template engineering snapshots, shortest multi-hop provenance paths.
- **Zero-License Static EDA Upgrades**: pure-text **`SonnetConnector`** (`.son`), KiCad `.kicad_sch` component symbol & net label extraction, and enhanced static `.aedt`/`.aedtz` sweep/`MaxDeltaS`/stackup hints.
- **Loop Bench v4.0 Cockpit (`web/` + `web_static/`)**: Pro interactive Smith chart (`Z`, `Y`, `VSWR`, `RL`, phase, constant-`Q` circles, admittance grid, Sim-vs-Meas `ΔS11` overlay), Group Delay & TDR mini-charts, Empirical Jacobian table & debounced What-If sliders, interactive SVG Provenance Graph Explorer tab (`view_graph.js`), full `demo_fallback` coverage, and 5 new `/api/*` endpoints (`/api/waveform-features`, `/api/compare-curves`, `/api/jacobian`, `/api/consolidate`, `/api/graph/<id>`).
- **MCP 2026 upgrade**: lean 7-tool `compact` profile with strictly profile-aligned prompts/instructions, expanded 27-tool `full` profile, and per-server `RLock` releasing locks across heavy I/O and ONNX inference.

### Fixed

- Fixed ALL Wave 8 audit defects: host-safe `post_solve` (`guard=False`), durable `outcome_receipts`, unified `readers/touchstone.py` & `readers/sparams_csv.py` parsing across `waveforms.py`/`finder.py` (including run-bundled `meta.json` `s_param` assets, descending 1.x sweeps, partial-port & 150-element phased-array CSVs), complex-domain deduplication & phase unwrapping, strict mask `coverage_ratio`, linear-power IDW estimation in `nearest_eval_lookup`, consistent `contract_audit` & `fake` filtering across all physics/prior/case/acceleration modules, `replace_assets` `prev_content_sha256` & shared-asset protection, recursive `_claims_changed`, `expander_for` `accepts()`, `pareto.py` pure-Python core-only safety, `search.py` double-`offset` & `%`/`_` escape, FTS5-safe `neg_15_db` token, `eval_tasks.py` echo stripping & path anchoring, `viz.js` `null` coercion & `0 Hz`/`lo === hi` fixes, and `review.py` missing `commit()`.

## 0.2.0 - 2026-12-21

Major reliability, physics, security, local-model usability, and RFAuto ecosystem alignment release.

### Added

- **Schema v8 indexed projections**: `design_facets` for millisecond SQL filtering across RF design runs/points/templates/S-parameters and `waveform_signatures` for float32 resampled S-parameter mask and curve search (`dkb rebuild-facets`, `dkb rebuild-waveforms`, `dkb wave-search`).
- **Worked-Case Cards (`dkb case` / `dkb_case`)**: deterministic, token-budgeted precedents, sensitivity rankings, tuning trajectories, anti-patterns, rules, approved notes, and deduplicated citations.
- **Optimization Acceleration Plans (`dkb accelerate` / `dkb_accelerate`) & Nearest-Eval Lookup (`dkb nearest-eval` / `dkb_nearest_eval`)**: robust quantiles, multi-modal basin clustering, dimension-freezing hints, failure caution zones, multi-fidelity delta map, and normalized k-NN lookup (explicitly labeled `derived=True`, `not_a_solver_result=True`).
- **Zero-AEDT static `.aedt`/`.aedtz` L1 parser** and **Phase 6 on-demand single-file read (`dkb read` / `dkb_read_file`)** with explicit L2 gate (`ansys_read` + `ansys_agent_read` / `--allow-aedt`) and PID/staleness single-instance lock (`tmp/ansys-read.lock`).
- **RFAuto family plugin singletons**: `rfauto.hooks` (`rfauto_kb_hook`) and `rfauto.candidate_gates` (`rfauto_kb_gate`) with zero `import rfauto` and zero silent `~/.design-kb` creation; optional `rfauto-contract` bridge (`[ingest] contract_check = false` by default).
- **Compact 7-tool MCP profile** (`dkb mcp --profile compact`) alongside full 23-tool profile (`--profile full`), with `resource_links`, locked dynamic resources/prompts, and paginated `dkb_get`.
- **Loop Bench v3.1 modular Web UI**: zero-CDN ES modules (`web/` + `web_static/`), `Bench Dark` / `Lab Paper` themes with teal `#0D9488`/`#2DD4BF` accents, `ZH`/`EN` toggle, interactive quick guide, strict CSP, `allow_nan=False`, 16 MB request limit, and empty-library demo fallback.
- **Safe `TarExpander`** (`.tar`, `.tgz`, `.tar.gz`, `.tar.bz2`, `.tar.xz`) rejecting symlinks, hardlinks, device nodes, and escaping paths.
- **Family governance & assets**: bilingual ecosystem SVGs in `assets/`, `AGENTS.md`, mirrored `skills/rfauto-kb/` & `.agents/skills/rfauto-kb/`, `CONTRIBUTING.md`, `SECURITY.md`, `THIRD_PARTY_LICENSES.md`, `README_zh.md` (renamed from `README.zh-CN.md`), and `benchmarks/agent_ab/` 3-arm A/B harness.

### Fixed

- **Smith chart**: plot complex $\Gamma = S_{11}$ directly (removed erroneous Möbius `(z-1)/(z+1)` transform) and kept `xs`/`ys` synchronized on `null`.
- **Touchstone & S-parameters**: complex `DB` (dB-Angle) magnitude/phase decoding, free-order `#` option line parsing, ≥3-port wrapped rows, Touchstone 2.0 matrix formats, MDIF column/value index alignment, CITIfile multi-segment matching, and arbitrary-port CSV column disambiguation.
- **Transfer, Pareto, Priors, Finder**: removed `1/(f sqrt(er))` width scaling, removed RGPE `bisect_right` data leak, fixed `direction="max"` double negation and OOM broadcast in Pareto, prevented `low > high` bounds and negative `s11_db` as `cost`, separated `s11_max_db` from `s11_min_db`, and removed top-level `numpy` import in `finder.py`.
- **Security & Guard**: single-source `DETECTORS` engine in `security.py` (no IPv6 false positives on RF ratios/versions/clocks, modern token/JWT/credential URL detection, three-platform user paths), NDA root filtering & clean-before-split in `dataset_export.py`, singleton `realpath` write guard, and POSIX `dir_fd` resolution in `process_guard/sitecustomize.py`.
- **Storage & Pipeline**: fixed v1 migration order before `files_claimed_by` index, chunked deletes/queries, promotion & note-evidence migration across connector upgrades, `force=True` preserving `claim`/`ignore_dir`, full `asdict(settings)` forwarding (connecting Docling), `per_ext.count` increment, and `watch.py` excluding library `home` with rename-aware snapshots.
- **CLI & Docs**: fixed `dkb eval --json` exit codes across all three modes, fixed `--encoder` precedence, split `cli.py` into `cli/` package, removed residual PyPI install commands, and fixed Windows drive path examples in `docs/agents.md`.

## 0.1.0 - 2026-11-28

First public release. A local-first, plugin-based knowledge base for
engineering design files: read-only indexing into a SQLite library,
full-text and structured search, MCP serving (stdio and Streamable HTTP),
prior and context packs, optional connectors and an optional model layer
behind a review queue.

### Added

- **Web UI themes.** `dkb serve` comes in two complete styles — 墨 (ink dark,
  the default) and 纸 (paper light) — switched in the header and remembered
  across visits. Charts take their colours from the theme and are redrawn
  live on a switch. Still inline SVG, no external resources.
- **Explanations in the web UI.** Every tab starts with a one-sentence
  introduction and a collapsible explanation of its terms; the header has a
  glossary; hits carry a key for their score abbreviations; an empty result
  is a card with what to try instead.
- **Documentation.** A bilingual, illustrated README (`README.md` and
  `README.zh-CN.md`) with the background, a tour of the UI, the architecture,
  the format list and an honest status section, with a Mermaid architecture
  diagram. `docs/agents.md` covers attaching the server to Codex CLI, Claude
  Code, Cursor and Gemini CLI, the rules to give an agent, working prompts and
  troubleshooting.
- **Core library.** SQLite store (schema 5), ingestion pipeline, connector
  registry (built-ins plus third-party packages through the
  `design_kb.connectors` entry-point group), and the `dkb` command line.
- **Scan guarantees.** Source trees are only ever read; while a real scan
  runs, an audit-hook write guard makes this process unable to write into
  the roots. Scans are resumable and idempotent; one broken file is
  recorded as `degraded` with its reason and never stops a scan; a
  connector that reports nothing is recorded as `empty`.
- **Five levels of understanding** per file: catalog (0), parsed (1), tool
  (2, vendor tool on a copy), document (3, headings/tables/figures with
  page references), semantic (4, approved model output with evidence).
- **Connectors.** Documents: PDF (pages, headings, tables, figures; scanned
  pages through OCR), Word, PowerPoint, Excel, legacy Office formats via
  LibreOffice, HTML, EPUB, plain text and Markdown. Engineering: SPICE
  netlists, Verilog/SystemVerilog/VHDL, digital constraint sidecars,
  Touchstone/CITIfile/MDIF, CSV/TSV tables, NPY/NPZ/HDF5/MAT/Parquet,
  scripts and notebooks, CAD formats, KiCad and Eagle boards, Gerber,
  Excellon, IPC-D-356, ODB++, SVG and bitmap pictures. Ansys electronics
  projects (L2) through PyAEDT on a copy, off by default. ZIP archives are
  expanded and their members processed by their own connectors. A folder
  holding a trigger file can be claimed whole by one connector.
- **Search.** Full text over English, numbers and Chinese (CJK indexed as
  characters plus adjacent pairs; English stemmed), ranked first by how
  many of the query's words a hit holds, then bm25; each hit reports its
  coverage; `--min-coverage` requires more. Structured `--where` filters on
  JSON fields, `--kind`, `--root`, `--ext`; `dkb stats` groups counts by one
  field; `dkb coverage` shows what was understood and what still has no
  connector.
- **Evaluation.** `dkb eval` scores retrieval against a YAML case set
  (recall@k, MRR); cases needing a missing optional library are skipped,
  never passed; a look-alike file must not outrank the expected hit.
- **`dkb demo`.** One command: synthetic sample files, a library of their
  own, and a scored evaluation.
- **Prior and context packs.** `dkb prior` ranks a template family's
  historical design points with provenance (params, cost, solver tier,
  band, tool commit), never rescaling between bands or substrates and
  excluding stand-in-channel points unless asked. `dkb context` gathers,
  for a question in plain words, the family's runs, its best points and the
  passages that speak to the rest, each with its origin, within a character
  budget. `dkb graph` shows what an asset states links to.
- **Promotions.** `dkb promote`/`dkb unpromote` record a person's judgement;
  promoted designs lead the packs.
- **Incremental rescans.** Each file records its connector's version stamp,
  including the optional libraries present and the settings followed;
  installing a library or changing a setting makes the next ordinary scan
  re-read the affected files.
- **MCP server.** `dkb mcp` serves status, coverage, search, get, stats,
  prior packs, context packs, the asset graph and guarded scans as `dkb_*`
  tools, over stdio or Streamable HTTP (loopback by default; usable from a
  plain JSON-RPC client).
- **Optional model layer.** OpenAI-compatible chat/vision endpoints
  (configured, never assumed; the API key is read from an environment
  variable at call time and never stored), a review queue where extracted
  values are kept only when the model's supporting quote appears verbatim
  in the document, and approval as level-4 assets with full provenance.
  Vectors from the built-in word-hashing encoder or a local ONNX model;
  `dkb embed` / `dkb similar`; reciprocal rank fusion.
- **Scrubbed exports.** `dkb export` writes selected assets (JSON,
  Markdown, and a portable mini-library), scrubbed of machine details and
  then checked; while the check recognises anything the pack is refused;
  NDA roots never leave.
- **Warm-start benchmark** (`benchmarks/`): a paired protocol (cold vs
  history-fed vs random-fed) with per-pair histories, post-call checks and
  recorded results; on the one task measured so far, warm-starting from
  history saved nothing.
- **Relations between assets (schema 6).** Read out of what the assets record
  by fixed rules: a run uses a template and fired on rules, a trial is derived
  from its run, a curve measures a run, a passage is part of its document, a
  rule applies to a family, a design note is supported by its evidence. A
  scan derives them for what it writes; `dkb graph build | stats | neighbors`
  make and show them. `dkb search --graph` and `graph_expand` over MCP walk
  them from the best hits (Personalized PageRank) and list what they lead to
  besides the hits, each with its path; the ranking of the hits is unchanged.
- **Design notes.** What was learned, held to verbatim quotes that are
  checked before anything is written. `dkb note add | list | show | approve |
  reject | supersede`; over MCP `dkb_record_note` records a model's note as
  `pending_review` until a person approves it. Superseded notes stay on record
  and stop taking part. Context packs and diagnoses carry the notes that take
  part.
- **Trade-offs and transfer.** `dkb pareto` / `dkb_pareto_front`: the Pareto
  front of a family's recorded points over several metrics, every point with
  its asset id. The points are the whole runs that recorded an outcome plus
  the trials with a recorded cost: on a real library the trials each hold one
  metric, and a front over two came out empty until the runs were read too.
  `dkb transfer-prior` / `dkb_transfer_prior`: the nearest recorded tasks for
  a band or substrate with no exact match, ranking-consistency weights, and a
  first-order wavelength scaling — labelled as derived on every number, to be
  checked with a solver.
- **Training sets.** `dkb export-dataset`: one row per recorded design point,
  split by whole runs or studies so no group lands in two splits, with a
  dataset card; the privacy check can refuse the whole export. `--points`
  reads trials (default), whole runs, or both.
- **MCP 2.x.** Four read-only resource templates (`dkb://asset/{id}`,
  `dkb://template/{name}/summary`, `dkb://prior/{template}`,
  `dkb://rules/{topic}`), three workflow prompts (`rf-design-kickoff`,
  `rf-debug-s-param`, `rf-post-run-review`), annotations on every tool and
  output schemas on the four most used ones.
- **Layout files.** A `gds` connector reads GDSII record by record without
  any extra: cells and references, layers and datatypes, the unit, the extent
  and the drawn coverage per top layer — computed values under `derived`, with
  their method. OASIS and exact areas come with the optional `gds` extra
  (gdstk, BSL-1.0); without it an OASIS file is registered as before.
- **Scientific PDFs through Docling.** With `[ingest] pdf_backend = "docling"`
  PDFs are read through IBM Docling (reading order, borderless tables,
  formulas as LaTeX; optional `docling` extra). It runs only when a local
  folder of model artifacts is configured and present: otherwise the default
  reader takes the file and the document says why. Nothing is downloaded.
  This backend is tested against a stand-in; it has not yet been run with the
  real package.
- **S-parameter files.** Touchstone 2.0, CITIfile and MDIF data points are
  read. Where the data allows, a curve also records its −10 dB bandwidth per
  reflection parameter, its reciprocity deviation and its largest singular
  value, under `derived.quality` with the method stated.
- **Array files.** NPY, NPZ, HDF5, MAT and Parquet files record, within a
  value budget, the count, minimum, maximum, mean and NaN count of each
  numeric array, and the first and last value of what looks like a frequency
  axis; what was skipped says why.
- **Substrate constants a person attested.** `[substrates]` in `dkb.toml`
  gives the permittivity (and thickness, if wanted) of the laminates designs
  record by name. `dkb transfer-prior` uses it per recorded substrate — the
  thickness can also be read off a name like `ro4350b_h0.508` — and leaves a
  source unscaled, saying so, where nobody stated the numbers.
- **Vector index backends.** Vectors are looked up through a pluggable index
  (`[models] vector_index`): the exact scan, `usearch` (Apache-2.0) or
  `sqlite-vec` (MIT/Apache-2.0) from the optional `ann` extra. An index file
  carries a health stamp of the vectors table and is rebuilt, never trusted,
  when they disagree. Empty (the default) stays with the exact scan up to
  200,000 vectors: measured on a real library of 31,864, the approximate graph
  was 1.75 times faster and missed 6–9% of the top ten on real questions.
- **Copies of one text (schema 7).** `dkb dedup report | mark` finds which
  assets are copies of which (an exact match of the normalised text, or a
  near match by the words two texts share within one asset kind) and picks the asset
  that stands for each group by where it sits. Once marked, search folds the
  copies behind one hit and lists the others on it, `dkb embed` gives a vector
  to the one asset that stands for them, the `near_duplicate_of` relation says
  where else a text is, and an evaluation case is answered by a copy only when
  its text is the very same. On a real library of 89,111 texts: 43,286 copies
  (21,285 exact, 22,001 near) in 9,547 groups, found in 45 s.
- **RF charts in the local page.** `dkb serve` draws S-parameter curves in dB
  with the target band, an S11 Smith chart where the file records phase, and
  the Pareto front of a template family, as inline SVG; the page loads nothing
  from outside and escapes everything a file put into it.
- **Documentation** under `docs/`, and this changelog.

### Hardening

- An adversarial suite (`tests/test_hostile.py`, 64 tests, all fixtures built
  in code) attacks every reader with hostile files: zip bombs and lying sizes,
  path traversal, empty and NUL-bearing member names, nested archives, XML
  entity expansion and billion-laughs payloads, scripts and event handlers in
  HTML and SVG, decompression bombs, private EXIF, non-numeric and huge CAD
  coordinates, encrypted and malformed PDFs, Office files with macros and
  sheets that claim a million rows, JSON and YAML bombs, recursive aliases,
  object-construction tags, trigger files that claim paths outside their
  folder, files that vanish mid-scan, and a connector that tries to write into
  the source. Each must end as a recorded failure or a truthful note, inside
  the time and size caps, with the source tree unchanged.
- What the suite found and this release fixes: one file's failure could stop a
  whole scan; the size an archive's directory claims was trusted for hashing
  and for scratch writes; a member whose hash had been skipped degraded its
  whole archive; non-numeric CAD coordinates crashed the reader; a YAML alias
  bomb was serialised before anyone looked at its size; PDF reading had no
  time budget and scanned pages were rendered without a pixel budget; macros
  in Office files went unreported; the OCR pixel budget did not apply to
  pictures given by path; `.aedtz` projects were unpacked with `extractall`.

### Fixed

- The write guard resolved names relative to the working directory, so on
  Linux a `shutil.rmtree` walking with a directory descriptor could delete
  files inside a read-only root before the guard stopped the top-level call.
  Relative names are now resolved against the descriptor, and the guard's
  error keeps its message when a caller rewrites the exception's filename.
- Archive member names are read as POSIX paths on every platform: a backslash
  is a separator, and a drive-qualified or `..`-escaping name is skipped. On
  Linux, a backslash-written parent traversal and a drive-qualified absolute
  name used to become ordinary files.
- A file that exists but cannot be read is recorded as `degraded` with the
  reason instead of failing the scan; a file that vanishes mid-scan is still
  a failure, as before.

### Changed

- With a reranker the final order gives partial word coverage and alias hits
  a bonus proportional to the reranker's confidence (a hit on every word
  keeps its absolute one), penalises registry-dump records and stand-in
  channel runs, and widens the pool when nothing in it scores 0.12. On a
  real library a 32-question set went from recall@5 0.9375 and MRR 0.7729
  to 0.9688 and 0.8198; a 22-question set over samples did not move.
- `dkb eval` reports nDCG@k, MAP and latency percentiles, takes `--diff`
  between two saved reports and `--tasks` for a design-assist task set
  (`examples/eval_design_tasks.yaml`).
- A dataset export retries the final rename of its folder: on Windows a
  virus scanner or the indexer holds a just-written file for a moment.
- `dkb graph ASSET_ID` became `dkb graph show ASSET_ID`; `dkb graph` is now a
  group with `build`, `stats`, `neighbors` and `show`.
- `dkb status` reports the relations (`edges`) and the design notes.
- CAD assets say in words what was counted ("STL 2 facets 6 points"), so that
  it can be searched for; a binary OBJ and a compressed VRML are registered,
  not read as text.
- An archive member is stale only when the connector that actually read it
  changed. Before, several connectors sharing an extension made the archive
  expand again on every scan.
- The table connector's limits (`table_max_mb`, `table_max_rows`) are ingest
  settings and part of its version stamp.
- Since the first internal commits: ranking by query-word coverage with
  stop words removed; the full-text index gained English stemming (schema
  5, older libraries are rebuilt automatically); `dkb search --min-coverage`
  replaced nothing-for-a-missing-word behaviour.

[Unreleased]: format connectors keep being added; see docs/limits.md for
known gaps.
