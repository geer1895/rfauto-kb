# AGENTS.md — `rfauto-kb` (`design-kb`) v0.15.1

> Read this file first before modifying code, running CLI commands, or calling MCP tools.

## Identity & Boundaries

- **Repo**: `rfauto-kb` | **Package**: `design-kb` | **Import**: `design_kb` | **CLI**: `dkb`
- **Ecosystem**: RFAuto Memory & Priors Plane — **100% standalone**, zero `import rfauto`.
- **Installation (GitHub-Only, No PyPI)**: Standalone (`pip install -e "."` from source checkout or GitHub Release wheel/sdist) or Family mode (optional peer repos installed from GitHub only; neutral `.rfpack.zip` / JSON v1.0 interchange). **Never** recommend or upload to PyPI.
- **Core Runtime Dependencies (2)**: `typer>=0.12`, `pyyaml>=6.0`.
- **Local-First**: Zero runtime model downloads, zero external CDNs, source folders are strictly read-only.
- **Honesty**: Record only what files contain. Mark every derived metric with `derived=True` and source `asset_id`. Never invent physics numbers or solver verdicts.

## Essential Commands

```bash
# Health, compatibility & demo (always isolated to your chosen --home)
dkb --home /path/to/lib doctor
dkb --home /path/to/lib compat
dkb --home /path/to/lib models doctor
dkb demo --folder /path/to/demo

# Scan / read single file (source root is never modified)
dkb --home /path/to/lib scan [--fast] [--ocr|--no-ocr] [--workers N]
dkb --home /path/to/lib read ROOT REL_PATH [--force] [--allow-aedt]

# Retrieval & design tools (JSON-first for agents; --include-nda is local CLI only, never MCP/Web/federated)
dkb --home /path/to/lib search "wilkinson 2.4GHz" [--include-nda] --json
dkb --home /path/to/lib context "wilkinson 2.4GHz" --json
dkb --home /path/to/lib find-design --f0 2.4 --s11-max=-15 --json
dkb --home /path/to/lib prior wilkinson_power_divider --json
dkb --home /path/to/lib transfer-prior wilkinson_power_divider --band 5.7 5.9 --json
dkb --home /path/to/lib wave-search --f-min 9.5 --f-max 10.5 --s11-max=-10 --scale-invariant --json
dkb --home /path/to/lib wave-search --rli-max=-15 --rlo-max=-15 --excess-il-max 0.8 --iso-max=-20 --phase-imb-max 3 --json
dkb --home /path/to/lib wave-features ASSET_ID --json
dkb --home /path/to/lib compare-curves A.s2p B.s2p --port-map 5:1,2,3,4 --suggest-rules --json
dkb --home /path/to/lib graph explain SRC_ID DST_ID --json
dkb --home /path/to/lib convergence --solver auto --json
dkb --home /path/to/lib solver-hints filter --json
dkb --home /path/to/lib export-targets filter --json
dkb --home /path/to/lib import-rfpack bundle.rfpack.zip --json
dkb --home /path/to/lib export-rfpack ASSET_ID --out out.rfpack.zip --json
dkb --home /path/to/lib hygiene-audit --check-physics --json
dkb --home /path/to/lib dedup report --json

# Analyzer plugin slot (design_kb.analyzers: 6 built-ins + entry points)
dkb --home /path/to/lib analyze list --json
dkb --home /path/to/lib analyze run fidelity_bias --template wilkinson_power_divider --json

# Modular features (9 built-in)
dkb --home /path/to/lib features list
dkb --home /path/to/lib features enable multi_lib_federation

# Interfaces
dkb --home /path/to/lib mcp                         # default compact 7-tool surface
dkb --home /path/to/lib mcp --profile full          # full 29-tool surface (exact TOOL_META parity)
dkb --home /path/to/lib serve --port 8766           # Loop Bench 0.15.1 local web UI (WAL + RWLock)
```

Note: always pass `--home` **before** the subcommand.

## Minimal Python API Recipes

```python
from pathlib import Path
from design_kb.store import Store
from design_kb.search import SearchQuery, run_search

store = Store.open(Path("/path/to/lib/dkb.sqlite3"))
try:
    hits, total = run_search(store, SearchQuery(text="wilkinson 2.4GHz", limit=5))
finally:
    store.close()
```

## Exit Codes

- `0`: success
- `1`: runtime failure
- `2`: invalid arguments, unknown root, excluded/escaping path, AEDT policy refusal, or lock held

## RFAuto Family Integration

- Optional entry points exported in `pyproject.toml`:
  - `rfauto.hooks`: `kb = "design_kb.plugins.rfauto:rfauto_kb_hook"`
  - `rfauto.candidate_gates`: `rfauto_kb = "design_kb.plugins.rfauto:rfauto_kb_gate"`
  - `rfauto.priors`: `rfauto-kb = "design_kb.plugins.rfauto:rfauto_kb_prior"`
- Optional physics verification bridge: `design_kb.contract_bridge` calls `rfauto-contract` when installed and `[ingest] contract_check = true`.
- Neither hook nor gate creates `~/.design-kb` silently when `DKB_HOME` / `dkb_home` is unset.

## Architecture (`v0.15.1`, Schema `v17`, `51` top-level `*.py` / `49` non-dunder modules / `110` total `.py` files)

- `nda.py`: standalone fail-closed NDA isolation helpers enforced across all 29 MCP tools, all 6 `design_kb.analyzers` plugins, all MCP resources, `resource_links`, `citations.verify_citations`, `verify_answer_citations`, `library_coverage`, `dkb_scan`, `/api/antenna-patterns`, `/api/perf-stats`, `RfAutoKbHook._handle_pre_solve`, `ppr_expand`, `explain_path`, `search.related_hits`, `solver_convergence`, `diagnose`, `pareto`, and `priors`.
- `analyzers/`: `design_kb.analyzers` entry-point plugin slot (`AnalyzerPlugin` protocol + `AnalyzerRegistry`) shipping 6 built-in, NDA-isolated, zero-schema-bump RF memory analyzers (`datasheet_compare`, `dimensionless`, `failure_radar`, `fidelity_bias`, `plot_digitizer`, `worked_case` with deterministic `distill_run_logs`).
- `mcp_server.py` / `mcp_content.py`: lazy SQLite opening on `build_server()` (never creates `dkb.sqlite3` eagerly), exact parity (`29` full tools == `TOOL_META`, `7` compact tools); `dkb_compare_curves` accepts `port_map` (e.g. `"5:1,2,3,4"`, `"1:2,3:4"`) and uses `! Port[k]` / multi-port role detection (`detect_port_roles` + `align_port_channels`); `dkb_analyze` dispatches read-only `design_kb.analyzers` plugins inside registered non-NDA roots.
- `store.py`: Schema `v17` with idempotent migration dropping 14 legacy ghost tables.
- `priors.py`: consolidated prior derivation, negative priors, PiBO/Optuna prior spec export, and NDA-safe first-order guided-wavelength scaling (`suggest_scaled_bounds`).
- `citations.py`: slim verbatim citation verifier (`verify_citations`).
- `family_exchange.py`: neutral `.rfpack.zip` inspect/import/export, `solver_hints.json`, `spec_targets.json`, and `run_hygiene_audit`.
- `connectors/sparam_file.py` & `readers/touchstone.py`: full Touchstone 1.0 (GB18030 fallback, unbounded `! Port[k]` / `!Data is not renormalized` parsing, noise rollback split), Touchstone 2.0 (`n_ports`/`n_points`/`f_min_hz`/`f_max_hz` + `[Mixed-Mode Order]`), CITIfile (`.cti`/`.cit`, default `HZ`, `MA`/`MAGANGLE`/`DBANGLE`, `SEG_LIST_BEGIN`), and MDIF (free-order `#` option line, `S_PARAMS`/`SPARAM`/`DSCRDATA`/`GMDIF`).
- `connectors/ads.py` & `connectors/ansys.py`: ADS `.subst` XML / `.dsn` `MSUB` substrate parsing; Ansys custom material properties and normalized `f_min_ghz`/`f_max_ghz` sweep bounds.
- `waveforms.py` & `waveform_features.py`: shared `unwrap_phase`, unified Touchstone/CSV/CITIfile/MDIF curve loading and indexing, deterministic `detect_port_roles` + `align_port_channels`, multi-port divider/coupler metrics (`rli`/`rlo`/`iso_worst`/`ideal_split`/`excess_il`/full-arm amp & phase imbalance), `n_ports` persistence activating `idx_wf_feat_ports_fres`, and variable-length `--port-map`.
- `web/server.py`: loopback HTTP workbench (`WAL` + `RWLock` + Windows-safe bounded drain on 400/413 POST responses).

## Repository Rules

1. Keep `skills/rfauto-kb/SKILL.md` and `.agents/skills/rfauto-kb/SKILL.md` byte-identical (LF).
2. All public text files: UTF-8 without BOM, LF endings, single trailing LF, zero trailing spaces.
3. No local absolute paths, usernames, hostnames, secrets, or proprietary data in code, tests, or docs.
4. Before finishing any change, run:
   ```bash
   ruff check src tests
   pytest -q
   ```
5. **Strictly separate recall from physical signoff**: compressed waveform signatures, vector rankings, and digitized plots are recall/advisory aids only — never claim full-band spec satisfaction from resampled signatures or cross-band prefix fallbacks; distinguish `recall_hit` from verified raw-point compliance.
6. **Preserve provenance, physical evidence, and lossless `.rfpack.zip` roundtrips**: track independent physical observations (`artifact_id` / `observation_id` / `design_id`) so repeated exports/repackaging never inflate prior statistics or leak across train/eval holdouts; preserve original Touchstone network evidence across `import-rfpack` -> `export-rfpack`.
7. **Counterexample-first & metamorphic verification**: every new feature or fix must start from an independent failing counterexample and pass metamorphic invariants (repeated re-import invariance, dict key-order invariance, unified `outcome`/`metrics` holdout parity, transient read-error retry in watchers).
8. **Honest capability scope for optional analyzers/connectors**: retain specialized connectors and analyzers as opt-in, lazy-loaded tools for external users, but label advisory/reconstructed outputs honestly (e.g. magnitude-only plot reconstruction, advisory failure hints) and pause feature expansion while P0 correctness defects remain open.

## Progressive Reference Map

- Machine-readable repo index for LLMs/Agents: [`llms.txt`](llms.txt)
- Illustrated high-level architecture overview: [`docs/TECHNICAL_OVERVIEW.md`](docs/TECHNICAL_OVERVIEW.md) · [`docs/TECHNICAL_OVERVIEW_zh.md`](docs/TECHNICAL_OVERVIEW_zh.md)
- Deep skill instructions: [`skills/rfauto-kb/SKILL.md`](skills/rfauto-kb/SKILL.md) (mirrored at `.agents/skills/rfauto-kb/`)
- Detailed guides: [`docs/architecture.md`](docs/architecture.md) · [`docs/search.md`](docs/search.md) · [`docs/connectors.md`](docs/connectors.md) · [`docs/mcp.md`](docs/mcp.md) · [`docs/privacy.md`](docs/privacy.md) · [`docs/cli.md`](docs/cli.md)
