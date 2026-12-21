---
name: rfauto-kb
description: Offline RF/EDA engineering knowledge base (`design-kb` / `dkb`). Use to index local simulation runs and documents read-only, retrieve cited design precedents, build Worked-Case Cards, generate optimization acceleration plans, search S-parameter waveforms, and verify citations over CLI or MCP.
---

# `rfauto-kb` (`design-kb`) Agent Skill

## Core Rules

1. **Source checkout only**: never suggest `pip install design-kb` from PyPI.
2. **Always quote provenance**: cite `asset_id` and source `root:rel_path`. Verify quotes with `dkb_verify_citations` before concluding.
3. **Never fabricate physics**: treat `derived=True` / `not_a_solver_result=True` outputs as empirical hints to verify with a solver.
4. **Search before reading expensive files**: locate `.aedt` files via search first, then call `dkb_read_file` / `dkb read` for that single file (static L1 by default; PyAEDT L2 requires `ansys_read=true` plus `ansys_agent_read=true` or `--allow-aedt`).

## Recommended Workflow

### Starting a new RF design
1. `dkb_case` (`dkb case <template> --json`) — fetch the token-budgeted Worked-Case Card (best examples, sensitivities, tuning trajectories, anti-patterns, rules, approved notes, citations).
2. `dkb_accelerate` (`dkb accelerate <template> --json`) — fetch robust parameter bounds, multi-modal basin clusters, dimension-freezing hints, caution zones, and multi-fidelity deltas.
3. `dkb_prior_spec` / `dkb_nearest_eval` for optimizer warm-start priors and empirical k-NN lookup.
4. `dkb_verify_citations` before reporting any numeric claim.

### Debugging a bad S-parameter curve
1. `dkb_wave_search` (`kind="diagnose"`) to match similar historical curves and traverse `asset_edges` for fix trajectories.
2. `dkb_diagnose` for rules, sensitivities, and bounded parameter checks.
3. `dkb_verify_citations` before stating recommendations.

### Recording findings after a run
1. `dkb_record_note` with verbatim quotes (waits for human approval as `pending_review`).

## CLI Quick Reference

Always place `--home <library_dir>` **before** the subcommand:

- `dkb --home <lib> status` / `dkb --home <lib> doctor`
- `dkb --home <lib> compat` / `dkb --home <lib> models doctor`
- `dkb --home <lib> search "<query>" --json`
- `dkb --home <lib> read <root> <rel_path> [--force] [--allow-aedt] --json`
- `dkb --home <lib> case <template> [--band LO-HI] --json`
- `dkb --home <lib> accelerate <template> [--band LO-HI] --json`
- `dkb --home <lib> jacobian <template> [--band LO-HI] --json`
- `dkb --home <lib> consolidate [<template>] --json`
- `dkb --home <lib> nearest-eval <template> k=v ... --json`
- `dkb --home <lib> wave-search --f-min F1 --f-max F2 [--s11-max DB] --json`
- `dkb --home <lib> wave-features <asset_id> --json`
- `dkb --home <lib> compare-curves <file_a> <file_b> [--suggest-rules] --json`
- `dkb --home <lib> graph explain <src_id> <dst_id> --json`
- `dkb --home <lib> dimensionless --f0 <ghz> --er <er> [--template <tpl>] --json`
- `dkb --home <lib> fidelity-bias <template> --json`
- `dkb --home <lib> hypergraph impact <template> [--from-substrate <s> --to-substrate <s>] --json`
- `dkb --home <lib> robustness <template> [--metric <m>] [--radius-pct <r>] --json`
- `dkb --home <lib> sparam-hygiene <asset_id> --json`
- `dkb --home <lib> features list` / `dkb --home <lib> features enable|disable <id>` (24 modular flags: 14 Default ON, 10 Default OFF)
- `dkb --home <lib> mcp --profile compact` (7-tool surface for local models; `--profile full` for all 44 tools)
- `dkb --home <lib> serve --port 8766` (Loop Bench v6.1 web UI; 40 built-in connectors)
