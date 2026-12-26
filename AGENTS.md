# AGENTS.md — `rfauto-kb` (`design-kb`) v0.10.0

> Read this file first before modifying code, running CLI commands, or calling MCP tools.

## Identity & Boundaries

- **Repo**: `rfauto-kb` | **Package**: `design-kb` | **Import**: `design_kb` | **CLI**: `dkb`
- **Ecosystem**: RFAuto Memory & Priors Plane — **100% standalone**, zero `import rfauto`.
- **Installation (GitHub-Only, No PyPI)**: Standalone (`pip install -e "."` from source checkout or GitHub Release wheel/sdist) or Family mode (optional peer repos installed from GitHub only; neutral `.rfpack.zip` / JSON v1.0 interchange). **Never** recommend or upload to PyPI.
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
dkb --home /path/to/lib case wilkinson_power_divider --json
dkb --home /path/to/lib accelerate wilkinson_power_divider --json
dkb --home /path/to/lib jacobian wilkinson_power_divider [--adjoint-gradients g.json] --json
dkb --home /path/to/lib consolidate wilkinson_power_divider --json
dkb --home /path/to/lib nearest-eval wilkinson_power_divider arm_len_mm=19.0 --json
dkb --home /path/to/lib wave-search --f-min 9.5 --f-max 10.5 --s11-max=-10 --scale-invariant --json
dkb --home /path/to/lib wave-search --f-min 2.3 --f-max 2.5 --reactance-sign inductive --json
dkb --home /path/to/lib wave-search --curve-file filter.s2p --normalized --json
dkb --home /path/to/lib wave-fingerprint filter.s2p --port-pair 2,1 --json
dkb --home /path/to/lib wave-features ASSET_ID --json
dkb --home /path/to/lib compare-curves A.s2p B.s2p --suggest-rules --json
dkb --home /path/to/lib graph explain SRC_ID DST_ID --json
dkb --home /path/to/lib dimensionless --f0 10.0 --er 3.55 --template wilkinson_power_divider --dispersive --json
dkb --home /path/to/lib fidelity-bias wilkinson_power_divider --json
dkb --home /path/to/lib hypergraph impact wilkinson_power_divider --from-substrate ro4350b --to-substrate fr4 --json
dkb --home /path/to/lib robustness wilkinson_power_divider --json
dkb --home /path/to/lib sparam-hygiene ASSET_ID --port-map 12_34 --json
dkb --home /path/to/lib convergence --solver auto --json
dkb --home /path/to/lib compare-parts RO4350B FR4 --json
dkb --home /path/to/lib design-brief wilkinson_power_divider --band 2.3-2.5 --json
dkb --home /path/to/lib manifest --json
dkb --home /path/to/lib bench --iterations 3 --json
dkb --home /path/to/lib prior wilkinson_power_divider --format schematic-seed --json
dkb --home /path/to/lib export-targets filter --json
dkb --home /path/to/lib import-rfpack bundle.rfpack.zip --json
dkb --home /path/to/lib export-rfpack ASSET_ID --out out.rfpack.zip --json
dkb --home /path/to/lib diagnose-symptom --symptom passivity [--template tpl] [--adjoint-gradients g.json] --json
dkb --home /path/to/lib hygiene-audit --check-physics --json
dkb --home /path/to/lib export-trajectories --format sft|dpo --out trajectories.jsonl --json
dkb --home /path/to/lib digitize plot.png --f-min 1 --f-max 6 --y-min -40 --y-max 0 --out-snp draft.s1p --json
dkb --home /path/to/lib eval --set FILE --json   # exits 1 if thresholds fail

# Modular features & plugins (30 built-in: 20 Default ON, 10 Default OFF)
dkb --home /path/to/lib features list
dkb --home /path/to/lib features enable multi_lib_federation
dkb --home /path/to/lib features disable raptor_llm_tree

# Interfaces
dkb --home /path/to/lib mcp                         # default compact 7-tool surface for local models
dkb --home /path/to/lib mcp --profile full          # full 56-tool surface
dkb --home /path/to/lib serve --port 8766           # Loop Bench v6.2 local web UI (WAL + RWLock)
```

Note: always pass `--home` **before** the subcommand.

## Minimal Python API Recipes

```python
from pathlib import Path
from design_kb.store import Store
from design_kb.search import search

store = Store.open(Path("/path/to/lib/dkb.sqlite3"))
try:
    hits = search(store, "wilkinson 2.4GHz", limit=5)
finally:
    store.close()
```

## Exit Codes

- `0`: success (or eval thresholds met)
- `1`: evaluation threshold failure / runtime failure
- `2`: invalid arguments, unknown root, excluded/escaping path, AEDT policy refusal, or lock held

## RFAuto Family Integration

- Optional entry points exported in `pyproject.toml`:
  - `rfauto.hooks`: `kb = "design_kb.plugins.rfauto:rfauto_kb_hook"` (pre-instantiated singleton)
  - `rfauto.candidate_gates`: `rfauto_kb = "design_kb.plugins.rfauto:rfauto_kb_gate"` (pre-instantiated singleton, strictly `bool` values)
  - `rfauto.priors`: `rfauto-kb = "design_kb.plugins.rfauto:rfauto_kb_prior"` (pre-instantiated read-only singleton)
- Optional physics verification bridge: `design_kb.contract_bridge` calls `rfauto-contract` when installed and `[ingest] contract_check = true`. Physically invalid records stay indexed with `physics_verified: false` and are excluded by default from priors/finder/dataset exports.
- Neither hook nor gate creates `~/.design-kb` silently when `DKB_HOME` / `dkb_home` is unset.

## Key Modules (`v0.10.0`, Schema `v15`)

- `web/server.py` (`BoundedConcurrentHTTPServer` bounded `ThreadPoolExecutor` pool + WAL RWLock + `?mode=ro` pool + `/api/perf-stats` concurrency telemetry; clean Loop Bench UI with empty-DB Demo Mode only).
- `citations.py` (BibTeX/arXiv explicit-ID `paper -> equation -> curve -> repro_run` graph — zero Cartesian fake edges — plus opt-in GROBID client).
- `trajectory_export.py` (pure-stdlib NDA-filtered SFT/DPO exporter with SHA-256 deduplication, failure-mode stratified DPO, and mandatory `clean_and_scan` 0-byte refusal).
- `plot_digitizer.py` (HSV + gridline suppression + Viterbi DP multi-trace raster digitizer with honest coverage/smoothness diagnostics and Touchstone v1.1 export).
- `rational_fingerprint.py` (dominant poles, loaded `Q`, and transmission zeros from recorded S-parameter sweeps).
- `family_exchange.py` (`solver_hints.json` / `spec_targets.json` v1.0, `.rfpack.zip` v1/v2 inspect/import/export, `diagnose_symptom`, `run_hygiene_audit`).
- `connectors/rfauto_helm.py` (`run.json`, `exact_adjoint_helm` `gradients.json`, `load_pull_receipt.json`, `layout_ports.json`, `.rfpack.zip` v1 with promoted receipt metrics & `hb_receipt["layout_adjoint_gradients"]` sensitivity rankings).
- `em_manifold.py` (bucket-pruned 9-D dimensionless index with `O(Delta)` incremental updates), `causal_graph.py` (materialized `causal_remediation_edges` with keyset pagination, Wilson 95% LCB, hard NDA exclusion), `engineering_assets.py` (`substrates_dispersion`, `stackups`, `vendor_components`, `pdk_tech_nodes`).
- `bitemporal.py` (bitemporal conflict detection and closed-interval arithmetic predicate DRC), `muvera.py` (MUVERA FDE encoding for multi-vector retrieval), `multi_head.py` (`SparseInvertedIndex` MaxScore/WAND), `solver_convergence.py`, `datasheet_compare.py`, `orchestrator.py`, and `bench.py`.
- `ansys_probe.py` (subprocess helper invoked by `connectors/ansys.py` for gated L2 PyAEDT reads).

## Repository Rules

1. Keep `skills/rfauto-kb/` and `.agents/skills/rfauto-kb/` identical.
2. All public text files: UTF-8 without BOM, LF endings, single trailing LF, zero trailing spaces.
3. No local absolute paths, usernames, hostnames, secrets, or proprietary data in code, tests, or docs.
4. Before finishing any change, run:
   ```bash
   ruff check --no-cache src tests docs benchmarks examples
   pytest -p no:cacheprovider
   ```
5. After editing connectors, regenerate `docs/connectors.md` with `python -m docs.connector_table`.

## Progressive Reference Map

- Machine-readable repo index for LLMs/Agents: [`llms.txt`](llms.txt)
- Illustrated high-level architecture overview: [`docs/TECHNICAL_OVERVIEW.md`](docs/TECHNICAL_OVERVIEW.md) · [`docs/TECHNICAL_OVERVIEW_zh.md`](docs/TECHNICAL_OVERVIEW_zh.md)
- Deep skill instructions: [`skills/rfauto-kb/SKILL.md`](skills/rfauto-kb/SKILL.md) (mirrored at `.agents/skills/rfauto-kb/`)
- Detailed guides: [`docs/architecture.md`](docs/architecture.md) · [`docs/search.md`](docs/search.md) · [`docs/connectors.md`](docs/connectors.md) · [`docs/mcp.md`](docs/mcp.md) · [`docs/privacy.md`](docs/privacy.md) · [`docs/cli.md`](docs/cli.md)
