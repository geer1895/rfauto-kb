---
name: rfauto-kb
description: Offline RF/EDA engineering knowledge base (`design-kb` / `dkb`). Use to index local simulation runs and documents read-only, retrieve cited design precedents, build Case Summaries, generate optimization acceleration plans, search S-parameter waveforms, and verify citations over CLI or MCP.
---

# `rfauto-kb` (`design-kb`) Agent Skill (v0.10.2)

## Core Rules

1. **Source checkout only**: install from a GitHub source checkout (`pip install -e .`), never from PyPI.
2. **Always quote provenance**: cite `asset_id` and source `root:rel_path`. Verify quotes with `dkb_verify_citations` before concluding.
3. **Never fabricate physics**: treat `derived=True` / `not_a_solver_result=True` outputs as empirical hints to verify with a solver.
4. **Search before reading expensive files**: locate `.aedt` files via search first, then call `dkb_read_file` / `dkb read` for that single file (static L1 by default; PyAEDT L2 requires `ansys_read=true` plus `ansys_agent_read=true` or `--allow-aedt`).

## Recommended Workflow

### Starting a new RF design
1. `dkb_design_brief` (`dkb design-brief <template> [--band LO-HI] --json`) — one-shot pre-simulation brief with warnings and citations.
2. `dkb_case` (`dkb case <template> --json`) — fetch the token-budgeted Case Summary (best examples, sensitivities, tuning trajectories, anti-patterns, rules, approved notes, citations).
3. `dkb_accelerate` (`dkb accelerate <template> --json`) — fetch robust parameter bounds, multi-modal basin clusters, dimension-freezing hints, caution zones, and multi-fidelity deltas.
4. `dkb_prior_spec` / `dkb_nearest_eval` for optimizer warm-start priors and empirical k-NN lookup.
5. `dkb_verify_citations` before reporting any numeric claim.

### Discovering capabilities & comparing parts
1. `dkb_manifest` (`dkb manifest --json`) — inspect version, features, MCP tool counts, connectors, and library scale.
2. `dkb_discover_tools` — progressively discover relevant MCP tools without loading all 56 schemas.
3. `dkb_compare_parts` (`dkb compare-parts <part_a> <part_b> --json`) — citation-locked side-by-side datasheet/laminate comparison matrix.
4. `dkb_convergence` (`dkb convergence --solver auto --json`) — inspect HFSS adaptive-pass and openEMS energy-decay convergence telemetry.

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
- `dkb --home <lib> scan [--fast] [--ocr|--no-ocr] [--workers N]`
- `dkb --home <lib> search "<query>" [--include-nda] --json`  (`--include-nda` is local CLI only, refused with `--attach-lib`; MCP/Web/export remain fail-closed)
- `dkb --home <lib> prior <template> --format schematic-seed --json`
- `dkb --home <lib> read <root> <rel_path> [--force] [--allow-aedt] --json`
- `dkb --home <lib> case <template> [--band LO-HI] --json`
- `dkb --home <lib> accelerate <template> [--band LO-HI] --json`
- `dkb --home <lib> jacobian <template> [--band LO-HI] --json`
- `dkb --home <lib> consolidate [<template>] --json`
- `dkb --home <lib> nearest-eval <template> k=v ... --json`
- `dkb --home <lib> wave-search --f-min F1 --f-max F2 [--s11-max DB] [--min-coverage 0.8] [--allow-out-of-band] [--scale-invariant] [--reactance-sign inductive|capacitive] [--gamma-re RE --gamma-im IM [--gamma-radius R]] --json`
- `dkb --home <lib> wave-features <asset_id> --json`
- `dkb --home <lib> compare-curves <file_a> <file_b> [--suggest-rules] --json`
- `dkb --home <lib> graph explain <src_id> <dst_id> --json`
- `dkb --home <lib> dimensionless --f0 <ghz> --er <er> [--template <tpl>] --json`
- `dkb --home <lib> fidelity-bias <template> --json`
- `dkb --home <lib> hypergraph impact <template> [--from-substrate <s> --to-substrate <s>] --json`
- `dkb --home <lib> robustness <template> [--metric <m>] [--radius-pct <r>] --json`
- `dkb --home <lib> sparam-hygiene <asset_id> [--port-map 12_34|13_24] --json`
- `dkb --home <lib> convergence [--solver auto|hfss|openems] [--limit N] --json`
- `dkb --home <lib> compare-parts <name_a> <name_b> [--metrics dk,df,h_mm] --json`
- `dkb --home <lib> design-brief <template> [--band LO-HI] [--substrate <s>] [--parts a,b] --json`
- `dkb --home <lib> manifest --json`
- `dkb --home <lib> bench [--iterations 3] --json`
- `dkb --home <lib> solver-hints <template> [--out <path>] --json`
- `dkb --home <lib> export-targets <template> [--out <path>] --json`
- `dkb --home <lib> import-rfpack <bundle.rfpack.zip> --json`
- `dkb --home <lib> export-rfpack <asset_id> --out <out.rfpack.zip> --json`
- `dkb --home <lib> diagnose-symptom [--sparam <file.s2p>] [--symptom <txt>] [--root-cause <tag>] --json`
- `dkb --home <lib> hygiene-audit [--check-physics] [--quarantine] --json`
- `dkb --home <lib> export-trajectories [--verified-only|--allow-unverified] [--format sft|dpo] [--template <name>] [--limit N] --out <file.jsonl> --json`
- `dkb --home <lib> digitize <file> --f-min F1 --f-max F2 --y-min Y1 --y-max Y2 [--out-snp out.s1p|out.s2p] [--s21-color red] [--asset-id ID] [--check-hygiene|--no-check-hygiene] --json`
- `dkb --home <lib> features list` / `dkb --home <lib> features enable|disable <id>` (30 modular flags: 20 Default ON, 10 Default OFF)
- `dkb --home <lib> mcp` (default 7-tool compact surface for local models; `--profile full` for all 56 tools)
- `dkb --home <lib> serve --port 8766` (Loop Bench v6.2 web UI; Schema v15; WAL + RWLock; 41 built-in connectors)
