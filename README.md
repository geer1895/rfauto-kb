<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/rfauto-ecosystem-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="assets/rfauto-ecosystem-light.svg" />
    <img alt="RFAuto Ecosystem Architecture" src="assets/rfauto-ecosystem-light.svg" width="100%" />
  </picture>
</p>

<h1 align="center">rfauto-kb (<code>design-kb</code>)</h1>
<p align="center"><sub>Repo: <code>rfauto-kb</code> · Package: <code>design-kb</code> · Import: <code>design_kb</code> · CLI: <code>dkb</code></sub></p>

<p align="center">
  <img alt="License: Apache-2.0" src="https://img.shields.io/badge/License-Apache--2.0-0D9488?style=flat-square" />
  <img alt="Python 3.11+" src="https://img.shields.io/badge/Python-3.11%2B-334155?style=flat-square" />
  <img alt="RFAuto Ecosystem" src="https://img.shields.io/badge/RFAuto-Offline%20Library-0D9488?style=flat-square" />
  <img alt="100% Standalone" src="https://img.shields.io/badge/100%25-Standalone-0D9488?style=flat-square" />
  <img alt="Status: Feature-Complete v0.16.1" src="https://img.shields.io/badge/Status-Feature--Complete%20(v0.16.1)-0D9488?style=flat-square" />
</p>

<p align="center">
  <strong>Technical Guide:</strong> <a href="docs/TECHNICAL_OVERVIEW.md">Illustrated Technical Guide (EN)</a> · <a href="docs/TECHNICAL_OVERVIEW_zh.md">图文技术指南 (中文)</a> · <a href="AGENTS.md">AGENTS.md</a> · <a href="llms.txt">llms.txt</a>
</p>

<p align="center">English | <a href="README_zh.md">简体中文</a></p>

> **Project Status — Feature-Complete (`v0.16.1`, Maintenance Mode):** Core local-first features are finished and tested on messy real-world engineering drives: `41` license-free read-only parsers, single-file SQLite WAL/FTS5 indexing (Schema `v17`), `6` entry-point RF memory analyzers (`design_kb.analyzers`), bilingual synonym and formula search, curve-based lookup, fail-closed NDA folder isolation, `dkb scan --fast`, PCB/CAM support (`IPC-2581`/`Gerber`/`Excellon`/`ODB++`), and progressive MCP tools (`7` compact / `29` full). No further major features are planned; future updates will focus on bug fixes and format compatibility. For heavy scanned or screenshot-table PDFs, enable the optional `docling` backend already included in the repo. Start with the [Technical Guide (EN)](docs/TECHNICAL_OVERVIEW.md) ([中文指南](docs/TECHNICAL_OVERVIEW_zh.md)), [architecture.md](docs/architecture.md), [search.md](docs/search.md), or [privacy.md](docs/privacy.md).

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
- **Tiny single-file SQLite core**: only `typer` and `pyyaml` required; SQLite WAL + FTS5 (Schema `v17`) indexes files across L0–L4 parsing levels.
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
pip install design_kb-0.16.1-py3-none-any.whl

# Option B: Unzip a GitHub source archive (ZIP/tar.gz) and install
pip install .                          # or: pip install ".[mcp]" / ".[docs,ocr]"

# Option C: Editable install from a git clone
git clone https://github.com/geer1895/rfauto-kb.git
cd rfauto-kb
pip install -e "."                     # core: index, search, filters, curves, historical ranges
pip install -e ".[mcp]"                # + MCP server (7 compact default, 29 full tools)
pip install -e ".[docs,ocr]"           # + PDF/Office/HTML/EPUB and local OCR
pip install -e ".[all]"                # all permissively licensed extras (no AEDT license needed)
```

Python 3.11+. No model weights are downloaded at runtime. When co-installed with other RFAuto tools, integration happens through standard `.rfpack.zip` / JSON files or optional entry points with zero hard cross-repo dependencies.

## Quick Start

```bash
dkb doctor
dkb demo
dkb --home dkb-demo-library search "isolation resistor"
dkb --home dkb-demo-library prior wilkinson_power_divider --json
dkb --home dkb-demo-library analyze list --json
dkb --home dkb-demo-library analyze run worked_case --template wilkinson_power_divider --json
dkb --home dkb-demo-library wave-search --f-min 2.3 --f-max 2.5 --s11-max -15 --json
dkb --home dkb-demo-library serve --port 8780
# Index your own local folder (root add takes <name> <path>):
dkb --home my-lib init
dkb --home my-lib root add my_runs ./runs
dkb --home my-lib scan --fast
```

> Always pass `--home <library_dir>` **before** the subcommand.

## Highlights in `v0.16.0`

- **First-run UX & missing-extra clarity (`scan` / `doctor` / `coverage` / `demo`)**: shared optional-extra probe in `design_kb.connectors` reports missing extras (`docs`, `ocr`, `mcp`, `data`, `vectors`, `ann`, `gds`, `docling`, `ansys`) with GitHub-only install hints, warns on Python 3.13+ that `rapidocr-onnxruntime` is unavailable upstream (`python_version<'3.13'`), separates `missing_extra` from `no_connector_yet` in `dkb coverage`, surfaces skipped-case reasons in `dkb demo`, and explains four-name onboarding (`rfauto-kb` / `design-kb` / `design_kb` / `dkb`) in `README*` and `dkb --help`.
- **Search precision & runtime polish**: removes neighboring filenames (`*rec.siblings`) from primary FTS text across `catalog`, `ads`, `cad`, `images`, and `ipc2581` while preserving `fields["siblings"]` metadata so degraded/unrelated files no longer pollute search coverage; adds `204 No Content` `/favicon.ico` handling in `dkb serve`; installs graceful `SIGINT`/`SIGTERM` handlers in `pipeline.py::Ingestor.scan` to stop cleanly, checkpoint SQLite WAL (`PRAGMA wal_checkpoint(TRUNCATE)`), and restore handlers; syncs `docs/mcp.md` to all `29` full / `7` compact MCP tools.
- **Hardening carried forward from post-`v0.15.1` (`17b7a5c` / `3c0bd95` / `710c54d`)**: unified `_OFFICE_XML_LOCK` + per-shape/part/sheet fault isolation across DOCX/PPTX/XLSX, `.jp2`/`.j2k` + `80 MP` image header guard, deterministic `asset_id ASC` pagination tie-breaker in `hygiene-audit`, zero-schema-change `exact_file_duplicates` (`roots.nda = 0` fail-closed), derived `solver`/`fidelity_tier` (`contract_verified=None`), and `N-6` `is_contract_untrusted_for_prior()` across **9 call sites (7 modules / 8 functions)**.
- **Previous `v0.15.1` hardening**: unified `design_kb.nda` canonicalizers closing Windows extended-length (`\\?\`, `//?/`, `\\?\UNC\`, `\\.\`) and `file://` bypasses, bounded iterative SVG traversal, strict `math.isfinite` / non-`bool` checks across all 6 `design_kb.analyzers` plugins, `allow_fake=False` `solver != 'fake'`, and clean `typer 0.29+` compatibility.
- **Streamlined architecture (`v0.11.0` – `v0.14.1`)**: SQLite Schema `v17` (14 legacy ghost tables dropped), `49` non-dunder top-level modules, `compact 7 / full 29` MCP tools, multi-port divider/coupler port-role detection (`detect_port_roles` / `align_port_channels`), GB18030 Touchstone fallback, and `.cti`/`.mdf` extraction.

<details>
<summary><b>Expand earlier release highlights (`v0.2.0` – `v0.10.4`)</b></summary>

- **`v0.10.0` – `v0.10.4`**: faster scanning on messy drives (`*.aedtresults`, `.vscode`, `.idea` skipped; `STATIC_MAX_MB=128`; TypeScript vs Touchstone `.ts`), `dkb scan --fast`, single-pass `IPC-2581` / Gerber arc / Excellon / ODB++ parsing, linear-power waveform self-query consistency, level-first pole ranking, `dkb --version`, and Windows non-ASCII I/O hardening (used Schema `v15` and `full 56` MCP tools prior to `v0.11`–`v0.13` streamlining).
- **`v0.9.0`**: reads Load-Pull receipts, port maps, and gradient rankings inside `.rfpack.zip`; extracts numeric PCB substrate data and `IPC-2581` rules; adds unit-aware numeric filtering, band-normalized pole-zero comparison, Hammerstad-Jensen microstrip scaling, and leave-one-band-out eval.
- **`v0.8.0`**: adds frequency-scaled curve search, Smith-chart region queries, NDA-safe failure priors, part comparison matrices, component-to-board lineage, run-to-run diffs, and BEIR-aligned `nDCG@10` metrics.
- **`v0.7.0`**: drops zero-overlap out-of-band curve hits by default; hardens two-column IEEE PDF extraction (`pypdfium2>=4`, subscript merge, Roman-numeral booktabs tables, substrate/S-parameter extraction); adds multi-format agent directory benchmark.
- **`v0.6.0`**: adds MAP-Elites diverse seed selection, consistent NDA exclusion, Kirschning–Jansen mm-unit fix, `python -m design_kb`, and exit code `2` when scanning an uninitialized library.
- **`v0.3.0`**: adds sanitized, NDA-free SFT/DPO trajectory export and upgrades the plot digitizer (gridline suppression, multi-trace separation, Touchstone export).
- **`v0.2.0`**: established 41 license-free parsers, Schema `v15`, 75 bilingual RF synonyms, formula normalization, offline dark/light web UI, and `compact 7 / full 56` MCP tools.

See [CHANGELOG.md](CHANGELOG.md) for the full item-by-item history.

</details>

## Optional Modules & Feature Flags (9 Total: 6 Default ON, 3 Default OFF)

All 9 built-in capabilities are registered in `design_kb.features` without hidden optional imports. Third-party extensions can hook into `design_kb.plugins`. The 6 RF memory analyzers (`datasheet_compare`, `dimensionless`, `failure_radar`, `fidelity_bias`, `plot_digitizer`, `worked_case`) are registered separately under `design_kb.analyzers` (`dkb analyze list`).

| Feature ID | Category | Default | Optional Extra / CLI | Purpose |
| :--- | :--- | :--- | :--- | :--- |
| `retrieval_xray` | retrieval | **ON** | — | Explain per-candidate retrieval scores, fusion ranks, and filter drops. |
| `sketch_search` | retrieval | **ON** | — | Search S-parameter curves using user-sketched target masks. |
| `formula_normalizer` | retrieval | **ON** | — | Normalize RF formulas, units, and symbolic terms before lexical indexing. |
| `mcp_token_budget` | automation | **ON** | — | Compact oversized MCP tool payloads to stay within caller token budgets. |
| `sibling_drilldown` | retrieval | **ON** | — | Drill down from matched summary assets to high-value sibling evidence. |
| `solver_convergence` | rf_brain | **ON** | — | Parse HFSS adaptive pass and openEMS FDTD energy-decay convergence telemetry. |
| `mineru_marker_parser` | parsing | OFF | `mineru\|marker` | Parse complex scientific PDFs with local MinerU or Marker CLI. |
| `file_watcher` | automation | OFF | `watchdog` | Watch configured roots with watchdog for incremental re-ingestion. |
| `multi_lib_federation` | federation | OFF | — | Federate read-only queries across attached local `design-kb` libraries. |

Manage flags from the CLI:

```bash
dkb --home <lib> features list
dkb --home <lib> features enable multi_lib_federation
dkb --home <lib> features disable retrieval_xray
```

Or persist them in `dkb.toml` (`DKB_FEATURE_<ID>=1/0` overrides temporarily):

```toml
[features]
multi_lib_federation = true
retrieval_xray = false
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

Release Notes: `v0.16.0` adds first-run missing-extra clarity (`design_kb.connectors` shared probe across `doctor`/`coverage`/`scan`/`demo` with Python 3.13+ OCR notice), removes `*rec.siblings` from primary FTS text while keeping `fields["siblings"]` metadata, serves `204 No Content` on `/favicon.ico`, adds graceful `SIGINT`/`SIGTERM` WAL checkpointing in `pipeline.py`, syncs `docs/mcp.md` to all `29` full / `7` compact MCP tools, and clarifies four-name onboarding (`rfauto-kb` / `design-kb` / `design_kb` / `dkb`) and `N-6` `9` call sites (`7` modules / `8` functions). It also fixes 3 real-corpus verification gaps: `exact_file_duplicates` in `dkb status`, `design_facets.template` fallback in `dkb stats --by template`, and `fidelity_tier`-derived `origin` (`vna_measurement` / `em_simulation` / `auto`) in `hygiene-audit --check-physics` (with fail-closed `WARN`/`detected_active` gating and `physics_audit_errors` surfacing). Carries forward `v0.15.1` NDA/SVG/finite-math hardening and post-`v0.15.1` Office/image/dedup/credibility fixes. Invariants unchanged: Apache-2.0, strictly 2 core deps (`typer`, `pyyaml`), Schema `v17`, `compact 7 / full 29` MCP tools. Current version: `v0.16.1`.
