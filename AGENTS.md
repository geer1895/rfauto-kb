# AGENTS.md — `rfauto-kb` (`design-kb`) v0.6.0

> Read this file first before modifying code, running CLI commands, or calling MCP tools.

## Identity & Boundaries

- **Repo**: `rfauto-kb` | **Package**: `design-kb` | **Import**: `design_kb` | **CLI**: `dkb`
- **Ecosystem**: RFAuto Memory & Priors Plane — **100% standalone**, zero `import rfauto`.
- **Installation**: Source checkout only (`pip install -e .`). **Never** recommend or upload to PyPI.
- **Local-First**: Zero runtime model downloads, zero external CDNs, source folders are strictly read-only.
- **Honesty**: Record only what files contain. Mark every derived metric with `derived=True` and source `asset_id`. Never invent physics numbers or solver verdicts.

## Essential Commands

```bash
# Health, compatibility & demo (always isolated to your chosen --home)
dkb --home /path/to/lib doctor
dkb --home /path/to/lib compat
dkb --home /path/to/lib models doctor
dkb demo --dir /path/to/demo

# Scan / read single file (source root is never modified)
dkb --home /path/to/lib scan
dkb --home /path/to/lib read ROOT REL_PATH [--force] [--allow-aedt]

# Retrieval & design tools (JSON-first for agents)
dkb --home /path/to/lib search "wilkinson 2.4GHz" --json
dkb --home /path/to/lib case wilkinson_power_divider --json
dkb --home /path/to/lib accelerate wilkinson_power_divider --json
dkb --home /path/to/lib jacobian wilkinson_power_divider --json
dkb --home /path/to/lib consolidate wilkinson_power_divider --json
dkb --home /path/to/lib nearest-eval wilkinson_power_divider arm_len_mm=19.0 --json
dkb --home /path/to/lib wave-search --f-min 2.3 --f-max 2.5 --s11-max=-15 --json
dkb --home /path/to/lib wave-features ASSET_ID --json
dkb --home /path/to/lib compare-curves A.s2p B.s2p --suggest-rules --json
dkb --home /path/to/lib graph explain SRC_ID DST_ID --json
dkb --home /path/to/lib dimensionless --f0 5.8 --er 3.55 --template wilkinson_power_divider --json
dkb --home /path/to/lib fidelity-bias wilkinson_power_divider --json
dkb --home /path/to/lib hypergraph impact wilkinson_power_divider --from-substrate ro4350b --to-substrate fr4 --json
dkb --home /path/to/lib robustness wilkinson_power_divider --json
dkb --home /path/to/lib sparam-hygiene ASSET_ID --json
dkb --home /path/to/lib eval FILE --json   # exits 1 if thresholds fail

# Modular features & plugins (24 built-in: 14 Default ON, 10 Default OFF)
dkb --home /path/to/lib features list
dkb --home /path/to/lib features enable multi_lib_federation
dkb --home /path/to/lib features disable raptor_llm_tree

# Interfaces
dkb --home /path/to/lib mcp --profile compact   # 7-tool compact surface for local models
dkb --home /path/to/lib mcp --profile full      # full 44-tool surface
dkb --home /path/to/lib serve --port 8766       # Loop Bench v6.1 local web UI
```

Note: always pass `--home` **before** the subcommand.

## Exit Codes

- `0`: success (or eval thresholds met)
- `1`: evaluation threshold failure / runtime failure
- `2`: invalid arguments, unknown root, excluded/escaping path, AEDT policy refusal, or lock held

## RFAuto Family Integration

- Optional entry points exported in `pyproject.toml`:
  - `rfauto.hooks`: `kb = "design_kb.plugins.rfauto:rfauto_kb_hook"` (pre-instantiated singleton)
  - `rfauto.candidate_gates`: `rfauto_kb = "design_kb.plugins.rfauto:rfauto_kb_gate"` (pre-instantiated singleton, strictly `bool` values)
- Optional physics verification bridge: `design_kb.contract_bridge` calls `rfauto-contract` when installed and `[ingest] contract_check = true`. Physically invalid records stay indexed with `physics_verified: false` and are excluded by default from priors/finder/dataset exports.
- Neither hook nor gate creates `~/.design-kb` silently when `DKB_HOME` / `dkb_home` is unset.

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
