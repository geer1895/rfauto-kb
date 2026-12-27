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
  <img alt="RFAuto Ecosystem" src="https://img.shields.io/badge/RFAuto-Offline%20Library-0D9488?style=flat-square" />
  <img alt="100% Standalone" src="https://img.shields.io/badge/100%25-Standalone-0D9488?style=flat-square" />
  <img alt="Status: Feature-Complete v0.10.3" src="https://img.shields.io/badge/Status-Feature--Complete%20(v0.10.3)-0D9488?style=flat-square" />
</p>

<p align="center">
  <strong>Technical Guide:</strong> <a href="docs/TECHNICAL_OVERVIEW.md">Illustrated Technical Guide (EN)</a> · <a href="docs/TECHNICAL_OVERVIEW_zh.md">图文技术指南 (中文)</a> · <a href="AGENTS.md">AGENTS.md</a> · <a href="llms.txt">llms.txt</a>
</p>

<p align="center">English | <a href="README_zh.md">简体中文</a></p>

> **Project Status — Feature-Complete (`v0.10.3`, Maintenance Mode):** Core local-first features are finished and tested on messy real-world engineering drives: `41` license-free read-only parsers, single-file SQLite WAL/FTS5 indexing, bilingual synonym and formula search, curve-based lookup, NDA folder isolation, `dkb scan --fast`, PCB/CAM support (`IPC-2581`/`Gerber`/`Excellon`/`ODB++`), and progressive MCP tools (`7` compact / `56` full). No further major features are planned; future updates will focus on bug fixes and format compatibility. For heavy scanned or screenshot-table PDFs, enable the optional `docling` backend already included in the repo. Start with the [Technical Guide (EN)](docs/TECHNICAL_OVERVIEW.md) ([中文指南](docs/TECHNICAL_OVERVIEW_zh.md)), [architecture.md](docs/architecture.md), [search.md](docs/search.md), or [privacy.md](docs/privacy.md).

## What Is This in 30 Seconds?

Think of **`rfauto-kb`** as **a private, offline library for your past RF projects**: it indexes old simulation folders, S-parameter sweeps, two-column IEEE PDFs, datasheets, and notes into a single searchable SQLite file where every hit cites the exact source file and section—without modifying your source files or sending anything to the cloud.

> **No suite lock-in.** Part of the **RFAuto** open-source family, yet **100% standalone** with zero runtime imports from `rfauto`. Repository: `rfauto-kb` · Python package: `design-kb` · Import: `design_kb` · CLI: `dkb`.

### Where `rfauto-kb` Fits in the RFAuto Family

| Repository | Role | What It Does | Standalone? |
| :--- | :--- | :--- | :--- |
| `rfauto` | Orchestration | Connects AI agents, optimization loops, and solver schedules | Optional host |
| **`rfauto-kb`** (`design-kb`) | **Offline Library** | **👉 This Repo** — Turns messy past RF project folders into a searchable local library | **Yes (`MCP / JSON`)** |
| `rfauto-contract` (`rf-contract`) | Checking & Bounds | Checks physics limits, `.sNp` health, specs, and CAM files | Yes (zero solver, zero LLM) |
| `rfauto-helm` | EM Compute | Fast open-source frequency-domain EM sweep engine | Yes (zero LLM) |

- Need **an offline searchable library of past RF work** → install `rfauto-kb` *(this repo)*.
- Need **automated design loops and solver orchestration** → install `rfauto`.
- Need **S-parameter checks, CI gates, and physics limit screening** → install `rfauto-contract`.
- Need **open-source EM sweep acceleration** → install `rfauto-helm`.

> **Using an AI coding agent?** Point it to [AGENTS.md](AGENTS.md), [skills/rfauto-kb/SKILL.md](skills/rfauto-kb/SKILL.md), and [llms.txt](llms.txt) for exact commands, exit codes, and safety rules.

---

## Core Capabilities

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/kb-architecture-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="assets/kb-architecture-light.svg" />
    <img alt="rfauto-kb overall architecture" src="assets/kb-architecture-light.svg" width="100%" />
  </picture>
</p>

- **Read-only scanning & 41 parsers**: Python audit hooks lock source folders read-only while parsing `.sNp`, static `.aedt`, KiCad/Gerber/Excellon/IPC-2581/ODB++, two-column IEEE PDFs, Office docs, and `.rfpack.zip` bundles—skipping `*.aedtresults` and `.vscode` noise automatically.
- **Tiny single-file SQLite core**: only `typer` and `pyyaml` required; SQLite WAL + FTS5 (Schema `v15`) indexes files across L0–L4 parsing levels.
- **Accurate search without an LLM**: `BM25F` mixed with unit-aware numeric filters, formula normalization, `75` bilingual RF synonym groups, and curve search that drops unrelated out-of-band sweeps by default. Every summary carries `derived=True` and `not_a_solver_result=True`.
- **NDA folders blocked by default**: restricted roots are excluded before ranking, summaries, web display, MCP, and export. Only local CLI users can pass `--include-nda` explicitly.
- **Deep dive**: read the plain-language [Technical Guide](docs/TECHNICAL_OVERVIEW.md) (or [architecture.md](docs/architecture.md) and [privacy.md](docs/privacy.md)).

---

## Local Web Interface (Offline & Bilingual)

Built with plain ES modules (zero external CDN requests) with **Bench Dark** and **Lab Paper** themes, a 6-step interactive guide, and a bilingual glossary.

<p align="center">
  <img alt="Light-theme search interface showing sourced RF datasheet and handbook hits" src="docs/images/ui-search-light.png" width="100%" />
</p>
<p align="center"><sub><b>① Search (Lab Paper)</b> — A single query finds matching handbook notes and component datasheets with exact file and section citations.</sub></p>

<p align="center">
  <img alt="Dark-theme S-parameter curve search paired with a Smith Chart" src="docs/images/ui-curves-dark.png" width="100%" />
</p>
<p align="center"><sub><b>② Curve Search (Bench Dark)</b> — Filters past S-parameter sweeps by target band and return loss, paired with a live Smith Chart.</sub></p>

<p align="center">
  <img alt="Dark-theme tuning diagnosis view linking rules, sensitivity, and citations" src="docs/images/ui-diagnose-dark.png" width="100%" />
</p>
<p align="center"><sub><b>③ Tuning Notes (Bench Dark)</b> — Describe a symptom to pull together matching rules, historical sensitivity, and parameter ranges with clickable citation IDs.</sub></p>

---

## Install (GitHub-Only, No PyPI)

`design-kb` is distributed **only via GitHub** (source checkouts and GitHub Release wheels/sdists — **never uploaded to PyPI**).

```bash
# Option A: Install directly from a downloaded GitHub Release wheel (offline-ready)
pip install design_kb-0.10.3-py3-none-any.whl

# Option B: Unzip a GitHub source archive (ZIP/tar.gz) and install
pip install .                          # or: pip install ".[mcp]" / ".[docs,ocr]"

# Option C: Editable install from a git clone
git clone https://github.com/geer1895/rfauto-kb.git
cd rfauto-kb
pip install -e "."                     # core: index, search, filters, curves, historical ranges
pip install -e ".[mcp]"                # + MCP server (7 compact default, 56 full tools)
pip install -e ".[docs,ocr]"           # + PDF/Office/HTML/EPUB and local OCR
pip install -e ".[all]"                # all permissively licensed extras (no AEDT license needed)
```

Python 3.11+. No model weights are downloaded at runtime. When co-installed with other RFAuto tools, integration happens through standard `.rfpack.zip` / JSON files or optional entry points with zero hard cross-repo dependencies.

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

## Highlights in `v0.10.0`

- **Faster, cleaner scanning on messy drives**: skips `*.aedtresults`, `*.hfssresults`, `*.maxwellresults`, `*.q3dresults`, plus `.zcode`, `.cursor`, `.vscode`, `.idea`, `.rf_kb`, and `.design-kb`; raises static `.aedt` limit to `128 MB`; tells TypeScript `.ts` apart from Touchstone 2.0 `.ts`.
- **New `dkb scan --fast`**: skips slow OCR when you want quick cold indexing (default setting unchanged), paired with lazy CLI imports for faster startup.
- **Stronger PDF & NDA handling**: adds thin-line and caption-anchored PDF table fallback; blocks NDA roots across every curve search path by default with local-CLI-only `--include-nda` (refused with `--attach-lib`) plus zero-hit hints; folds exact duplicate archive copies automatically.
- **Better PCB/CAM parsing**: single-pass `IPC-2581` XML parsing with controlled-impedance rules; fixed Gerber `G02/G03` arc boxes, aperture widths in mm, and fill-region counts; Excellon drill diameters, routed slots, and blind/backdrill spans; in-memory ODB++ `matrix` reading; and `(metric_tag, unit)` bucketing so unrelated metrics never trigger false conflict warnings.
- **Packaging & docs**: adds cited `dkb prior --format schematic-seed`, bundles `llms.txt` in sdist, and rewrites both READMEs and technical guides in plain engineering language with flowcharts and real screenshots.

<details>
<summary><b>Expand earlier release highlights (`v0.2.0` – `v0.9.0`)</b></summary>

- **`v0.9.0`**: reads Load-Pull receipts, port maps, and gradient rankings inside `.rfpack.zip`; extracts numeric PCB substrate data and `IPC-2581` rules; adds unit-aware numeric filtering, band-normalized pole-zero comparison, Hammerstad-Jensen microstrip scaling, and leave-one-band-out eval.
- **`v0.8.0`**: adds frequency-scaled curve search, Smith-chart region queries, NDA-safe failure priors, part comparison matrices, component-to-board lineage, run-to-run diffs, and BEIR-aligned `nDCG@10` metrics.
- **`v0.7.0`**: drops zero-overlap out-of-band curve hits by default; hardens two-column IEEE PDF extraction (`pypdfium2>=4`, subscript merge, Roman-numeral booktabs tables, substrate/S-parameter extraction); adds multi-format agent directory benchmark.
- **`v0.6.0`**: adds MAP-Elites diverse seed selection, consistent NDA exclusion, Kirschning–Jansen mm-unit fix, `python -m design_kb`, and exit code `2` when scanning an uninitialized library.
- **`v0.3.0`**: adds sanitized, NDA-free SFT/DPO trajectory export and upgrades the plot digitizer (gridline suppression, multi-trace separation, Touchstone export).
- **`v0.2.0`**: established 41 license-free parsers, Schema `v15`, 75 bilingual RF synonyms, formula normalization, offline dark/light web UI, and `compact 7 / full 56` MCP tools.

See [CHANGELOG.md](CHANGELOG.md) for the full item-by-item history.

</details>

## Optional Modules & Feature Flags (30 Total: 20 Default ON, 10 Default OFF)

All 30 built-in capabilities are registered in `design_kb.features` without hidden optional imports. Third-party extensions can hook into `design_kb.plugins`.

| Feature ID | Category | Default | Optional Extra / CLI | Purpose |
| :--- | :--- | :--- | :--- | :--- |
| `retrieval_xray` | retrieval | **ON** | — | Explain why each search hit ranked where it did or got filtered out. |
| `tree_index` | retrieval | **ON** | — | Build a folder-style summary tree over indexed files. |
| `bitemporal_conflicts` | memory | **ON** | — | Spot design notes recorded at different times that contradict each other. |
| `failure_radar` | rf_brain | **ON** | — | Group past failures and warn before similar runs. |
| `em_manifold` | rf_brain | **ON** | — | Look up nearby designs by dimensionless EM parameters. |
| `knowledge_gap` | memory | **ON** | — | Show which bands, substrates, or topologies lack coverage. |
| `design_lineage` | memory | **ON** | — | Follow links across templates, runs, S-parameters, and notes. |
| `auto_dossier` | automation | **ON** | — | Gather facets, curves, and notes into a cited summary sheet. |
| `pack_signing` | federation | **ON** | — | Sign and verify exported `.dkbpack` v2 bundles. |
| `sketch_search` | retrieval | **ON** | — | Find S-parameter curves matching a sketched target mask. |
| `formula_normalizer` | retrieval | **ON** | — | Normalize RF formulas, units, and symbols before indexing. |
| `robustness_atlas` | rf_brain | **ON** | — | Check how steady a past design point looks in neighboring runs. |
| `sparam_hygiene` | rf_brain | **ON** | — | Inspect basic sweep and mixed-mode metadata (not a physics judge). |
| `mcp_token_budget` | automation | **ON** | — | Trim oversized MCP replies so agent context stays manageable. |
| `sibling_drilldown` | retrieval | **ON** | — | Jump from a matched summary down to key raw files in the same run. |
| `solver_convergence` | rf_brain | **ON** | — | Read HFSS adaptive-pass and openEMS energy-decay convergence logs. |
| `datasheet_compare` | rf_brain | **ON** | — | Compare indexed RF part datasheet specs side by side. |
| `orchestrator_manifest` | automation | **ON** | — | Expose the tool manifest, progressive MCP discovery, and briefs. |
| `trajectory_export` | automation | **ON** | — | Export sanitized, NDA-free verified design logs to JSONL. |
| `late_chunking` | retrieval | OFF | — | Context-preserving chunking before segment pooling. |
| `bge_m3_multi_head` | retrieval | OFF | `vectors` | Optional semantic retrieval using local ONNX BGE-M3. |
| `visual_page_index` | multimodal | OFF | `ocr`, `pillow` | Store multi-patch visual embeddings for PDF/report pages. |
| `mineru_marker_parser` | parsing | OFF | `mineru\|marker` | Run local MinerU or Marker on complex scientific PDFs. |
| `plot_digitizer` | multimodal | OFF | `pillow` | Digitize S-parameter curves from raster plot screenshots. |
| `bench_photo_diag` | multimodal | OFF | `pillow` | Review bench or PCB photos alongside design notes. |
| `file_watcher` | automation | OFF | `watchdog` | Watch source folders for incremental re-indexing. |
| `raptor_llm_tree` | memory | OFF | — | Optional LLM-generated hierarchical summaries. |
| `multi_lib_federation` | federation | OFF | — | Query multiple attached local libraries read-only. |
| `muvera_fde` | retrieval | OFF | — | Compress multi-vector embeddings for faster approximate search. |
| `rational_fingerprint` | rf_brain | **ON** | — | Extract dominant poles, Q, and zeros from recorded S-parameters. |

Manage flags from the CLI:

```bash
dkb --home <lib> features list
dkb --home <lib> features enable multi_lib_federation
dkb --home <lib> features disable raptor_llm_tree
```

Or persist them in `dkb.toml` (`DKB_FEATURE_<ID>=1/0` overrides temporarily):

```toml
[features]
multi_lib_federation = true
auto_dossier = false
```

## Five Parsing Levels

| Level | Meaning | Example |
| :--- | :--- | :--- |
| L0 | Metadata only | Unrecognized binary mesh: name, path, size, SHA-256 |
| L1 | Deterministic parse | Touchstone/CITIfile/MDIF, static `.aedt`, TAR/ZIP, CSV/tables, netlists, KiCad/Gerber/GDS |
| L2 | Vendor tool on a copy | `.aedt`/`.aedtz` via PyAEDT (explicitly enabled only) |
| L3 | Document structure | PDF/DOCX/PPTX/HTML/EPUB headings, tables, figures, and page numbers |
| L4 | Human-approved output | Extracted fields verified and approved via `dkb review` |

See [docs/connectors.md](docs/connectors.md) for the generated table of built-in parsers.

## Privacy & Safety Boundaries

- Source folders stay **read-only**: `dkb scan` and `dkb read` enable Python audit-hook write protection and subprocess guards.
- Everything stays in a single SQLite library directory you pick (`--home` / `DKB_HOME`).
- Zero telemetry, zero runtime model downloads, and zero external CDNs in the web UI.
- `dkb export` and `dkb export-dataset` always exclude `roots.nda` and refuse to write if the redaction scanner still flags findings.
- `dkb serve` and `dkb mcp --transport http` bind to `localhost` by default with strict CSP, `nosniff`, `DENY`, `no-referrer`, and `no-store`.

## License & Documentation

- **License**: Apache-2.0 — see [LICENSE](LICENSE) and [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md).
- **Guides**: [docs/TECHNICAL_OVERVIEW.md](docs/TECHNICAL_OVERVIEW.md) · [docs/TECHNICAL_OVERVIEW_zh.md](docs/TECHNICAL_OVERVIEW_zh.md) · [AGENTS.md](AGENTS.md) · [llms.txt](llms.txt) · [docs/cli.md](docs/cli.md) · [docs/mcp.md](docs/mcp.md) · [docs/agents.md](docs/agents.md) · [docs/configuration.md](docs/configuration.md) · [docs/connectors.md](docs/connectors.md) · [docs/search.md](docs/search.md) · [docs/models.md](docs/models.md) · [docs/limits.md](docs/limits.md) · [CONTRIBUTING.md](CONTRIBUTING.md) · [SECURITY.md](SECURITY.md) · [CHANGELOG.md](CHANGELOG.md).

## Release Notes

Release Notes: `v0.10.3` is a bugfix-only patch release. It fixes waveform self-query consistency by resampling `s11` magnitude in the linear power domain (keeping complex phasor deduplication for anti-phase cancellation), handles non-monotonic interpolation queries in pure-Python `_linear_resample`, normalizes path case in `_resolve_sparam_target`, deduplicates query phase via circular mean, adds `exact_file_match` SHA-256 tagging, discloses omitted channels on `n_ports > 2` signature-only hits, adds opt-in-by-default exact multi-port Top-K reranking (`--channels`, `--phase-aware`, `--exact-rerank/--no-exact-rerank`) using canonical waveform loaders, fixes `wave-search` text score display and daemon zero-hit `nda_roots_excluded` reporting, closes 4 real NDA isolation leaks (`run_hygiene_audit(check_physics=True)`, `export_rfpack`, `dkb_inspect_rfpack`, `POST /api/rfpack/inspect`, `_known_templates`, plus `Store.status(exclude_nda=True)` for MCP/Web status endpoints), enables standalone Smith-chart `GET /api/wave-search` queries, handles literal `#` in curve filenames, replaces unsafe bare `bool(...)` coercions with strict `_coerce_bool`, passes `readonly=True` to read-only `Store` wrappers, fixes Windows `[WinError 10053]` early HTTP error resets, adds `math.isfinite` filtering on `s21` in `finder.compare_s_param_curves`, decodes legacy Windows CP437/GB18030 ZIP member names, and uses ASCII temp filenames for LibreOffice conversion. Invariants remain unchanged: SQLite Schema `v15`, strictly 2 core dependencies, `compact 7 / full 56` MCP tools, and `87` top-level modules. Current version: `v0.10.3`.
