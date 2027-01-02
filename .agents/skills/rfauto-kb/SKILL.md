---
name: rfauto-kb
description: Offline RF/EDA engineering knowledge base (`design-kb` / `dkb`). Use to index local simulation runs and documents read-only, retrieve cited design precedents, search S-parameter waveforms, inspect convergence/Pareto/priors, and verify citations over CLI or MCP.
---

# `rfauto-kb` (`design-kb`) Agent Skill (v0.16.0)

## Core Rules

1. **GitHub-only install (no PyPI)**: install from a GitHub source checkout (`pip install -e .`) or Release wheel/sdist, never from PyPI (2 core runtime deps: `typer>=0.12`, `pyyaml>=6.0`).
2. **Always quote provenance**: cite `asset_id` and source `root:rel_path`. Verify quotes with `dkb_verify_citations` before concluding.
3. **Never fabricate physics**: treat `derived=True` / `not_a_solver_result=True` outputs as empirical hints to verify with a solver.
4. **Fail-closed NDA isolation & `N-6` credibility gating**: all 29 MCP tools, all 6 `design_kb.analyzers` plugins, all MCP resources, citations verification, `library_coverage`, `dkb_scan`, `/api/antenna-patterns`, `/api/perf-stats`, `RfAutoKbHook._handle_pre_solve`, graph walks, exports, priors, Pareto, diagnose, and convergence strictly exclude NDA roots. All 9 AST call sites across 7 modules / 8 functions share `is_contract_untrusted_for_prior()`: incomplete evidence (`evidence_complete=False` / SQLite `0`, `OUT_OF_SCOPE`, partial `measured_mask`, missing band, ambiguous/unestimated error bar) downgrades `contract_verified` to `None` (never `1`) and is blocked; explicit physics fail stays `0`.
5. **Search before reading expensive files**: locate `.aedt` files via search first, then call `dkb_read_file` / `dkb read` for that single file (static L1 by default; PyAEDT L2 requires `ansys_read=true` plus `ansys_agent_read=true` or `--allow-aedt`).

## MCP Surface (Exact Parity: 29 Full / 7 Compact)

- **Compact profile (default, 7 tools)**: `dkb_search`, `dkb_get`, `dkb_context`, `dkb_find_design`, `dkb_wave_search`, `dkb_read_file`, `dkb_verify_citations`.
- **Full profile (29 tools)**: adds `dkb_compare`, `dkb_status`, `dkb_stats`, `dkb_coverage`, `dkb_scan`, `dkb_waveform_features`, `dkb_compare_curves`, `dkb_antenna_patterns`, `dkb_prior_pack`, `dkb_prior_spec`, `dkb_transfer_prior`, `dkb_pareto_front`, `dkb_diagnose`, `dkb_record_note`, `dkb_graph`, `dkb_graph_neighbors`, `dkb_hygiene_audit`, `dkb_convergence`, `dkb_inspect_rfpack`, `dkb_solver_hints`, `dkb_export_targets`, `dkb_analyze`.
- **Resources (6)**: `dkb://asset/{asset_id}`, `dkb://template/{name}/summary`, `dkb://prior/{template}`, `dkb://rules/{topic}`, `dkb://status`, `dkb://coverage`.
- **Prompts (3)**: `rf-design-kickoff`, `rf-debug-s-param`, `rf-post-run-review`.

## Recommended Workflow

### Starting a new RF design
1. `dkb_context` (`dkb context "<query>" --json`) — gather runs, points, rules, and approved notes within a token budget.
2. `dkb_find_design` (`dkb find-design --f0 <ghz> --s11-max <db> --json`) — filter recorded designs by RF specifications.
3. `dkb_prior_pack` (`dkb prior <template> --json`) — inspect historical design points and recorded bounds (never rescaled unless explicitly requested via `dkb transfer-prior`).
4. `dkb_pareto_front` for multi-objective trade-offs across recorded points.
5. `dkb_verify_citations` before reporting any numeric claim.

### Debugging a bad S-parameter curve
1. `dkb_wave_search` (`kind="diagnose"`) to match similar historical Touchstone/CSV/CITIfile/MDIF curves.
2. `dkb_waveform_features` / `dkb_compare_curves` (supports `port_map`, unbounded Touchstone `! Port[k]` declarations, and automatic multi-port divider/coupler role detection via `detect_port_roles` / `align_port_channels`) to compare sweeps inside registered roots.
3. `dkb_diagnose` for troubleshooting rules, sensitivity rankings, and bounded priors.
4. `dkb_convergence` for HFSS adaptive-pass and openEMS energy-decay telemetry.
5. `dkb_verify_citations` before stating recommendations.

### Recording findings after a run
1. `dkb_record_note` with verbatim quotes (waits for human approval as `pending_review`).

## CLI Quick Reference

Always place `--home <library_dir>` **before** the subcommand:

- `dkb --home <lib> status` / `dkb --home <lib> doctor` / `dkb --home <lib> stats --by <field> [--include-nda] [--json]` (local CLI-only `--include-nda`; default JSON reports `nda_roots_excluded`)
- `dkb compat <folder>` / `dkb --home <lib> models doctor`
- `dkb --home <lib> scan [--fast] [--ocr|--no-ocr] [--workers N]`
- `dkb --home <lib> search "<query>" [--include-nda] --json` (`--include-nda` is local CLI only, refused with `--attach-lib`)
- `dkb --home <lib> context "<query>" --json`
- `dkb --home <lib> find-design [--f0 GHz] [--s11-max dB] --json`
- `dkb --home <lib> prior <template> --json`
- `dkb --home <lib> transfer-prior <template> --band LO HI [--substrate SUB] --json`
- `dkb --home <lib> read <root> <rel_path> [--force] [--allow-aedt] --json`
- `dkb --home <lib> wave-search --f-min F1 --f-max F2 [--s11-max DB] [--scale-invariant] --json` (or feature filters: `dkb --home <lib> wave-search [--phase-imb-max DEG] [--rli-max DB] [--rlo-max DB] [--excess-il-max DB] [--iso-max DB] --json`)
- `dkb --home <lib> wave-features <asset_id> --json`
- `dkb --home <lib> compare-curves <file_a> <file_b> [--port-map SPEC] [--suggest-rules] --json`
- `dkb --home <lib> graph explain <src_id> <dst_id> --json`
- `dkb --home <lib> convergence [--solver auto|hfss|openems] [--limit N] --json`
- `dkb --home <lib> solver-hints <template> [--out <path>] --json`
- `dkb --home <lib> export-targets <template> [--out <path>] --json`
- `dkb --home <lib> import-rfpack <bundle.rfpack.zip> --json`
- `dkb --home <lib> export-rfpack <asset_id> --out <out.rfpack.zip> --json`
- `dkb --home <lib> hygiene-audit [--check-physics] [--quarantine] --json`
- `dkb --home <lib> dedup report --json` / `dkb --home <lib> dedup mark --json`
- `dkb --home <lib> eval --set eval.yaml --json` / `dkb --home <lib> eval --diff BASE.json CURR.json --json`
- `dkb --home <lib> features list` (9 built-in flags)
- `dkb --home <lib> analyze list --json` / `dkb --home <lib> analyze run <id> --json` (6 built-in `design_kb.analyzers` plugins; `failure_radar` enforces seven-state separation, `band_ghz` filtering, zero-coupling `band_hz -> df.band`, and `182–242×` caching as an **`advisory_only`** aid — not an automatic optimizer penalty)
- `dkb --home <lib> mcp` (compact 7-tool surface; `--profile full` for all 29 tools)
- `dkb --home <lib> serve --port 8766` (Loop Bench 0.16.0 web UI; Schema v17; WAL + RWLock)
