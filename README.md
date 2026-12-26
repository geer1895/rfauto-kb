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
  <img alt="Status: Feature-Complete v0.10.0" src="https://img.shields.io/badge/Status-Feature--Complete%20(v0.10.0)-0D9488?style=flat-square" />
</p>

<p align="center">
  <strong>Technical Paper:</strong> <a href="docs/TECHNICAL_OVERVIEW.md">Paper-Style Illustrated Monograph (EN)</a> · <a href="docs/TECHNICAL_OVERVIEW_zh.md">论文式图文技术白皮书 (中文)</a> · <a href="AGENTS.md">AGENTS.md</a> · <a href="llms.txt">llms.txt</a>
</p>

<p align="center">English | <a href="README_zh.md">简体中文</a></p>

> **Project Status — Feature-Complete Final Release (`v0.10.0`, Maintenance Mode):** Core local-first capabilities—write-guarded ingestion across `41` connectors, SQLite WAL/FTS5 Schema `v15`, hybrid `BM25F`/formula/synonym search, scale-invariant & Smith-chart waveform retrieval, fail-closed NDA isolation with local-only `--include-nda`, `scan --fast`, PCB/CAM indexing (`IPC-2581`/`Gerber`/`Excellon`/`ODB++`), and progressive MCP (`7` compact / `56` full)—are mature and complete. No further major feature expansions are planned; future updates will focus strictly on bug fixes and compatibility. For heavy scanned/image-table PDFs, enable the existing optional `docling` backend without altering the core. Read the [Technical Monograph (EN)](docs/TECHNICAL_OVERVIEW.md) ([中文白皮书](docs/TECHNICAL_OVERVIEW_zh.md)), [architecture.md](docs/architecture.md), [search.md](docs/search.md), [connectors.md](docs/connectors.md), [privacy.md](docs/privacy.md), [AGENTS.md](AGENTS.md), and [SKILL.md](skills/rfauto-kb/SKILL.md).

## What Is This in 30 Seconds?

Think of **`rfauto-kb`** as **a private, offline library of your past RF designs**: it indexes historical runs, S-parameter sweeps, datasheets, and notes into searchable structures, Case Summaries, and warm-start priors over `CLI / Web UI / MCP`, keeping engineering data local by default.

> **No suite lock-in.** Part of the **RFAuto** open-source ecosystem — **100% standalone** with zero runtime imports from `rfauto`. Repository: `rfauto-kb` · Python package: `design-kb` · Import: `design_kb` · CLI: `dkb`.

### Where `rfauto-kb` Fits in the RFAuto Family

| Repository | Layer | What It Does | Standalone? |
| :--- | :--- | :--- | :--- |
| `rfauto` | Orchestration | Runs AI agents, optimization loops, and solver schedules | Optional host |
| **`rfauto-kb`** (`design-kb`) | **Memory** | **👉 This Repo** — Stores reusable past RF designs and priors offline | **Yes (`MCP / JSON`)** |
| `rfauto-contract` (`rf-contract`) | Verification | Checks physics limits, `.sNp` health, and spec rules | Yes (zero solver, zero LLM) |
| `rfauto-helm` | Compute | Fast open-source frequency-domain EM sweep engine | Yes (zero LLM) |

### Which Package Should I Install?
- Want **offline RF project memory, Case Summaries, and optimization priors** → install `rfauto-kb` *(this repo)*.
- Want **end-to-end automated design loops and solver orchestration** → install `rfauto`.
- Want **solver-agnostic S-parameter checks and physics bounds** → install `rfauto-contract`.
- Want **open-source frequency-domain EM sweep acceleration** → install `rfauto-helm`.

> **Using an AI coding agent?** Point it to [AGENTS.md](AGENTS.md), [skills/rfauto-kb/SKILL.md](skills/rfauto-kb/SKILL.md), and [llms.txt](llms.txt) for commands, exit codes, and guardrails.

---

## How It Works

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/kb-architecture-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="assets/kb-architecture-light.svg" />
    <img alt="rfauto-kb architecture" src="assets/kb-architecture-light.svg" width="100%" />
  </picture>
</p>

- **Read-only ingest & 41 connectors**: write-guard audit hooks protect registered source folders while parsing `.sNp`, static `.aedt`, KiCad/Gerber/GDS, PDF/Office, and `rfauto-helm` / `.rfpack.zip` v1.0.
- **Single-file SQLite WAL + FTS5 (Schema v15)**: L0–L4 progressive depth indexing with `design_facets`, `waveform_signatures`, durable `outcome_receipts`, and `hyperedges`.
- **Zero-LLM hybrid search & RF helpers**: `BM25F`, formula normalization, 75 bilingual RF synonyms, optional local ONNX extras, plus Case Summaries, acceleration plans, and telemetry (always `derived=True`, `not_a_solver_result=True`).
- **Deep dive**: read the illustrated [Technical Overview](docs/TECHNICAL_OVERVIEW.md) (or [architecture.md](docs/architecture.md) and [privacy.md](docs/privacy.md)).

---

## Install: Standalone vs Family (GitHub-Only, No PyPI)

`design-kb` is distributed **only from GitHub** (source checkouts and GitHub Release wheels/sdists — permanently **no PyPI** upload).

- **Standalone install** (zero `rfauto`, zero `rfauto-contract`, zero `rfauto-helm` required):

```bash
# Option A: Install directly from a downloaded GitHub Release wheel (zero-config, offline-ready)
pip install design_kb-0.10.0-py3-none-any.whl

# Option B: Unzip the GitHub source archive (ZIP/tar.gz) and install non-editably
pip install .                          # or: pip install ".[mcp]" / ".[docs,ocr]"

# Option C: Standalone editable install from a git clone
git clone https://github.com/geer1895/rfauto-kb.git
cd rfauto-kb
pip install -e "."                     # core: catalog, FTS5, structured facets, priors, waveforms, family exchange v1.0
pip install -e ".[mcp]"                # + MCP server (compact 7-tool default & full 56-tool profiles)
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

## What's New in 0.10.0

Deduplicates IPC-2581 XML parsing into a single clean-room pass across `connectors/pcb.py` and `connectors/ipc2581.py` with normalized controlled-impedance target rules (`z0_ohm`, `zdiff_ohm`, `layer`, `width_mm`) indexed in `design_facets` (`SCHEMA_VERSION = 15`). Fixes Gerber `G02/G03` `(I, J)` circular arc bounding-box extents and incremental coordinate tracking; adds numeric mm aperture widths (`C`/`R`/`O`), `%TA.AperFunction`, and `G36/G37` region counts in `GerberConnector`; adds numeric `diameter_mm`, `G85` routed slot counts, and X2 `TF.FileFunction` blind/backdrill spans in `ExcellonConnector`; and stream-reads `matrix/matrix` (`<= 64 KB`, zero disk unpack) from ODB++ `.tgz`/`.zip` archives. Buckets bitemporal numeric conflict detection by `(metric_tag, unit)` to eliminate false multi-metric conflicts. Adds optional `foil_type`/`glass_style`/`solder_mask_er`/`solder_mask_tan_delta` laminate metadata and provenance-cited `build_survey_and_schematic_seed()` (`dkb prior --format schematic-seed`). Hardens messy real-world engineering folders: skips standalone EM scratch dirs (`*.aedtresults`, `*.hfssresults`, `*.maxwellresults`, `*.q3dresults`) and editor/agent noise dirs (`.zcode`, `.cursor`, `.vscode`, `.idea`, `.rf_kb`, `.design-kb`), raises static `.aedt` limit to `128 MB`, disambiguates TypeScript `.ts` from Touchstone 2.0 `.ts`, adds `dkb scan --fast` / `--ocr` / `--no-ocr` (keeping `IngestSettings.ocr = True` default), lazy-loads heavy CLI imports for faster cold start, adds PDF thin-rectangle & caption-anchored table fallback, threads `exclude_nda=True` across all waveform search paths with local-CLI-only `--include-nda` + `nda_roots_excluded` hints (MCP/Web/export/federation remain fail-closed), and folds matching archive-nested duplicates (`duplicate_archive_copies_folded`). Keeps SQLite Schema `v15`, strictly 2 core deps, default MCP `compact` (`7` tools), `full` `56 == 56 == 56`, and strictly `87` top-level `src/design_kb/*.py` modules.

## What's New in 0.9.0

Ingests `load_pull_receipt.json` and `layout_ports.json` inside `.rfpack.zip` and standalone sidecars (removing dead `_RFPACK_V3_OPTIONAL_KEYS`), promotes `hb_receipt`/`load_pull_receipt`/`farfield`/`thermal_drift` metrics into `fields["metrics"]`, `f0_ghz`, and FTS text, and emits `sensitivity_ranking` from `hb_receipt["layout_adjoint_gradients"]`. Adds numeric PCB substrate extraction (`er`/`tan_delta`/`h_mm`), `"pcb"` in `FACET_KINDS`, pad-to-net SMD connectivity, trace widths, vias, and clean-room IPC-2581 Rev B/C XML parsing in `connectors/pcb.py`. Registers `"helm"` and `"rfauto-helm"` in `_TIER_ORDER` and `_REAL_SOLVERS`. Adds unit-aware numeric RF constraints fused via RRF against `design_facets`/`waveform_features`, unifies Buckingham-Pi cold-start fallback into `prior_export.build_prior_spec`, adds Hammerstad-Jensen constant-`Z0` microstrip width scaling, adds `phase_aware` wrapped-phase scoring in `waveforms.search_by_curve`, adds `normalize_band` pole-zero comparison in `rational_fingerprint.py`, adds `contract_bridge.audit_rfpack()`, and adds stratified `by_query_class` metrics plus leave-one-band-out (`evaluate_lobo_analogs`) evaluation. Keeps SQLite Schema `v15`, strictly 2 core deps, default MCP `compact` (`7` tools), `full` `56 == 56 == 56`, and strictly `87` top-level `src/design_kb/*.py` modules.

## What's New in 0.8.0

Adds wavelength/frequency scale-invariant waveform search (`scale_invariant=True` with explicit `scale_factor = f_query_center / f_hit_center`, preserving `allow_out_of_band=False` by default), complex impedance / Smith-region retrieval (`reactance_sign="inductive"|"capacitive"`, `gamma_target`, `gamma_radius`), enriched contract-on-ingest quality tags (`passivity_ok`, `reciprocity_ok`, `detected_active`, `freq_span_ghz` in existing asset `fields`), NDA-filtered `negative_priors` recall in `context_pack` and `prior_export`, structured `tradeoff_matrix` in `compare_parts`, component-to-board lineage BFS (`component_lineage` in `causal_graph`, wired via optional `component` in `dkb_design_lineage`), run-to-run geometric/S-param/contract physical diff (`diff_design_runs` in `compare`, attached on 2-asset `compare_assets`), and BEIR-aligned `nDCG@10` + `unanswerable_abstention_rate` in `eval.py`. Keeps SQLite Schema `v15`, strictly 2 core deps, default MCP `compact` (`7` tools), `full` `56 == 56 == 56`, and strictly `87` top-level `src/design_kb/*.py` modules.

## What's New in 0.7.0

Hardens `wave-search` to exclude zero-coverage / endpoint-touch / `NaN`-gap out-of-band curves by default (`allow_out_of_band=False`, preserving partial overlaps with `satisfied=False`), fixes IEEE / RF journal PDF extraction (`[docs]` now includes `pypdfium2>=4`, XY-cut 2-column reading order, Roman-numeral booktabs tables, bold body-size headings, substrate & S-parameter extraction into `design_facets`, vector-plot caption fallback, and opt-in `extract_pdf_figure_curves`), registers `search_assets`/`context_pack`/`compare_parts`/`wave_fingerprint` in `eval_tasks._TOOLS`, and adds a cold-start multi-format Agent directory benchmark. Keeps SQLite Schema `v15`, strictly 2 core deps, default MCP `compact` (`7` tools), and `full` `56 == 56 == 56`.

## What's New in 0.6.0

Builds on `0.3.0`–`0.5.0` (Stage 2B Debloat, clean Loop Bench UI, default `compact` 7-tool MCP) with deterministic MAP-Elites diverse seed selection (`ABS-011`) in `prior_export.py`, strict pre-aggregation & fail-closed `roots.nda = 1` isolation across search, waveforms, `em_manifold`, `causal_graph`, `family_exchange`, and `.dkbpack`, optional `.rfpack.zip` receipt pass-through (`hb_receipt`, `calibration_profile`, `poynting_audit`) with `files_sha256` validation, Kirschning–Jansen mm-unit dispersion fix, `python -m design_kb` entrypoint, and deterministic exit code `2` when running `dkb scan` on an uninitialized library.

## What's New in 0.3.0

Adds offline verified SFT/DPO trajectory export (`dkb export-trajectories`, MCP `dkb_export_trajectories`, read-only `/api/trajectories/preview`) with hard NDA exclusion and `security.clean_and_scan` sanitization firewall, and upgrades `design_kb.plot_digitizer` with HSV color likelihoods, rectangular plot-box detection, run-length gridline suppression, Viterbi DP tracing, multi-trace peeling, subdivided SVG Bézier sampling, and Touchstone v1.1 (`.s1p`/`.s2p`) provenance export.

## What's New in 0.2.0

Since `0.1.0`, `design-kb` has been significantly expanded into a full RF/EDA engineering memory plane while keeping a tiny two-dependency pure core (`typer`, `pyyaml`) and zero runtime downloads:

- **Retrieval, Indexing & 41 Built-In Connectors**: Schema v15 indexed `design_facets` and `waveform_signatures` (`dkb wave-search`), `BM25F` + contextual heading breadcrumbs + 75 bilingual RF synonym groups + formula normalization (`formula_normalizer`), high-IDF FTS5 turbo search, `SparseInvertedIndex` (MaxScore/WAND), optional `muvera_fde` multi-vector compression, 41 zero-license built-in connectors (including Touchstone 1.0/2.0, static `.aedt`/`.aedtz`, `.son`, antenna far-field patterns, KiCad/Gerber/GDS/IPC-2581, and `rfauto-helm` / `.rfpack.zip`), plus safe `TarExpander`.
- **RF Analysis, Telemetry & Planning Helpers**: `dkb case` (evidence-locked Case Summaries), `dkb accelerate` (robust parameter quantiles, basin clustering, LORO confidence), `dkb jacobian` (empirical local sensitivities), `dkb wave-features` / `dkb compare-curves` (resonance, Q, group delay, TDR), `dkb sparam-hygiene --port-map 12_34|13_24` (causality & mixed-mode telemetry, explicitly `is_health_verdict=False`), `dkb convergence`, `dkb compare-parts`, `dkb dimensionless`, `dkb fidelity-bias`, `dkb robustness`, `dkb hypergraph`, `dkb consolidate`, and `dkb design-brief`.
- **Neutral Family Interchange v1.0 & MCP 56/7 Tools**: first-class `rfauto-helm` & `.rfpack.zip` v1.0 support (`solver-hints`, `export-targets`, `import-rfpack`, `export-rfpack`, `diagnose-symptom`, `hygiene-audit`), pre-instantiated optional `rfauto.hooks:kb`, `rfauto.candidate_gates:rfauto_kb`, and `rfauto.priors:rfauto-kb` singletons (zero `import rfauto`, read-only `?mode=ro`, cold-start safe), progressive tool discovery (`dkb_manifest`, `dkb_discover_tools`), **56 full / 7 compact MCP tools**, and optional `rfauto-contract` audit bridge.
- **Loop Bench v6.2 Workbench & Guided Experience**: modular zero-CDN ES-module UI (`Bench Dark` / `Lab Paper`, `ZH`/`EN` parity, strict CSP), interactive Smith/Bode/Polar/TDR/Provenance views, plain-language terminology, **6-step interactive spotlight walkthrough**, collapsible **3-step quickstart card**, inline `?` tooltips, 12-term bilingual glossary, `POST /api/rfpack/inspect`, and empty-library demo fallback.
- **Security, Packaging & GitHub-Only Releases**: unified `DETECTORS` redaction engine (`design_kb.security`), NDA root enforcement, singleton `realpath` write/subprocess guards, `.dkbpack` v2 integrity signing, `dkb models doctor`, `dkb compat`, `dkb bench`, and automated GitHub Release workflow (`.github/workflows/release.yml`, zero PyPI uploads).

## Modular Plugins & Feature Toggles (30 Features: 20 Default ON, 10 Default OFF)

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
| `trajectory_export` | automation | **ON** | — | Export sanitized, NDA-filtered SFT/DPO verified RF design trajectories to JSONL. |
| `late_chunking` | retrieval | OFF | — | Context-preserving late chunking before per-segment pooling. |
| `bge_m3_multi_head` | retrieval | OFF | `vectors` | Dense + sparse lexical retrieval via local ONNX BGE-M3. |
| `visual_page_index` | multimodal | OFF | `ocr`, `pillow` | Store multi-patch visual embeddings for PDF/report pages. |
| `mineru_marker_parser` | parsing | OFF | `mineru\|marker` | Parse complex scientific PDFs via local MinerU or Marker CLI. |
| `plot_digitizer` | multimodal | OFF | `pillow` | Digitize S-parameter and response curves from raster plot images. |
| `bench_photo_diag` | multimodal | OFF | `pillow` | Assist inspection of bench/PCB measurement photos against notes. |
| `file_watcher` | automation | OFF | `watchdog` | Watch configured roots with watchdog for incremental re-ingestion. |
| `raptor_llm_tree` | memory | OFF | — | Enable optional LLM-synthesized abstractive RAPTOR tree summaries. |
| `multi_lib_federation` | federation | OFF | — | Federate read-only queries across attached local design-kb libraries. |
| `muvera_fde` | retrieval | OFF | — | Compress multi-vector embeddings into fixed-dimensional encodings (MUVERA FDE). |
| `rational_fingerprint` | rf_brain | **ON** | — | Extract rational pole-residue fingerprints from recorded S-parameter sweeps. |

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
auto_dossier = false
```

For per-command overrides, set environment variable `DKB_FEATURE_<ID>=1` or `0` (for example, `DKB_FEATURE_MULTI_LIB_FEDERATION=1`). Precedence is: default < `dkb.toml [features]` < `DKB_FEATURE_<ID>`.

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
- **Guides**: [docs/TECHNICAL_OVERVIEW.md](docs/TECHNICAL_OVERVIEW.md) · [docs/TECHNICAL_OVERVIEW_zh.md](docs/TECHNICAL_OVERVIEW_zh.md) · [AGENTS.md](AGENTS.md) · [llms.txt](llms.txt) · [docs/cli.md](docs/cli.md) · [docs/mcp.md](docs/mcp.md) · [docs/agents.md](docs/agents.md) · [docs/configuration.md](docs/configuration.md) · [docs/connectors.md](docs/connectors.md) · [docs/search.md](docs/search.md) · [docs/models.md](docs/models.md) · [docs/limits.md](docs/limits.md) · [CONTRIBUTING.md](CONTRIBUTING.md) · [SECURITY.md](SECURITY.md) · [CHANGELOG.md](CHANGELOG.md).

## Release Notes

Release Notes: This feature-complete final release (`v0.10.0`, Contract `§50 C-100KB-CAM-SURVEY`) marks `design-kb` (`rfauto-kb`) as mature and complete (entering bug-fix/compatibility maintenance mode). It adds single-pass IPC-2581 XML parsing with controlled-impedance targets projected into `design_facets`, mm aperture widths / `%TA.AperFunction` / `G36/G37` counts in `GerberConnector`, `diameter_mm` / `G85` slots / X2 `TF.FileFunction` blind/backdrill spans in `ExcellonConnector`, in-memory ODB++ `matrix/matrix` streaming (`<= 64 KB`), optional laminate metadata, provenance-cited `build_survey_and_schematic_seed()` (`dkb prior --format schematic-seed`), `dkb scan --fast` / `--ocr` / `--no-ocr` (preserving `IngestSettings.ocr = True` default), local-CLI-only `--include-nda` + `nda_roots_excluded` hints on `search` and `wave-search` (MCP/Web/export/federation remain 100% fail-closed), and archive-copy duplicate folding (`duplicate_archive_copies_folded`); optimizes CLI cold start via lazy imports, messy-folder filtering (`.aedtresults`/`.hfssresults`/`.maxwellresults`/`.q3dresults`, `.rf_kb`/`.design-kb`, `.zcode`/`.cursor`/`.vscode`/`.idea`), `STATIC_MAX_MB = 128`, PDF thin-rect/caption-anchored table fallback, and packaging (`Development Status :: 5 - Production/Stable`, `llms.txt` in sdist); and fixes Gerber `G02/G03` `(I, J)` arc extents, TypeScript `.ts` vs Touchstone 2.0 `.ts` disambiguation, and `(metric_tag, unit)` bitemporal conflict bucketing. Verified with `1,351` Python tests passed (`5` skipped), `19/19` JS tests, SQLite Schema `v15`, strictly 2 core deps (`typer`, `pyyaml`), default MCP `compact` (`7` tools), `full` `56 == 56 == 56`, and strictly `87` top-level `src/design_kb/*.py` modules. Current version: `v0.10.0`.
