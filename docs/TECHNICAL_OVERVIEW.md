# `rfauto-kb` (`design-kb`) Technical Overview

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="../assets/kb-architecture-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="../assets/kb-architecture-light.svg" />
    <img alt="rfauto-kb architecture" src="../assets/kb-architecture-light.svg" width="100%" />
  </picture>
</p>

This guide summarizes **how `rfauto-kb` (`design-kb` / `dkb`) organizes historical RF and EDA project files into a searchable, citation-locked local knowledge base**—using only two mandatory core dependencies (`typer`, `pyyaml`) and zero runtime model downloads. For deeper details, see [`architecture.md`](architecture.md), [`search.md`](search.md), [`connectors.md`](connectors.md), and [`privacy.md`](privacy.md).

---

## 1. Strictly Read-Only Ingestion & 41 Built-In Connectors

- **Write-guard protection (`design_kb.guard`)**: registered source folders are strictly read-only. During scans, an audit hook intercepts any accidental write targeting source roots before it reaches the OS, alongside a subprocess guard (`design_kb.process_guard`).
- **41 zero-license built-in connectors**: covers Touchstone 1.0/2.0, CITIfile, MDIF, CSV tables, static ASCII `.aedt`/`.aedtz` (no AEDT license needed for L1), `.son`, antenna far-field patterns, KiCad/Gerber/GDS/IPC-2581, PDF/Office/HTML/EPUB, safe TAR/ZIP expanders, and **`rfauto-helm` / `.rfpack.zip` v1.0** bundles (with path-traversal rejection and SHA-256 checks).
- **Safe fallbacks**: if an optional extra (e.g. PDF/OCR/vectors/DuckDB) is not installed, affected files fall back gracefully to catalog entries without breaking the scan.

## 2. Five-Level Progressive Indexing in Single-File SQLite

All extracted data lives in one library directory you choose (`--home <lib>` or `DKB_HOME`), backed by **SQLite WAL + FTS5 (Schema v15)**:

- **L0–L4 depth ladder**: `L0` catalog (name/size/SHA-256) → `L1` deterministic structured parsing → `L2` gated vendor-tool read on a copy → `L3` document headings/tables/figures → `L4` human-approved model output behind a review queue.
- **Structured RF projections**: `design_facets` for millisecond SQL filtering, `em_manifold_index` (bucket-pruned 9-D dimensionless index with `7x+` speedup and `O(Δ)` incremental updates), `waveform_signatures` & `rational_fingerprint` (pure-stdlib Loewner/VF poles and folded `N+2` coupling matrix `M_ij`), `outcome_receipts` (`validated_by` / `refuted_by` surviving full rebuilds), `agent_episodes` & `episode_steps` (Schema v15 deterministic 5-signal Step-Level PRM), `pack_sync_cursors` (`.rfkb-pack v3` 5-table incremental sync), `pack_priors` (Ed25519-signed `.rfkb-pack v4` isolated k-anonymous DP priors), and `hyperedges` for cohort comparisons.

## 3. Hybrid Search & Deterministic RF Analysis Helpers

- **Zero-LLM retrieval stack**: `BM25F` column weighting, contextual heading breadcrumbs, formula/unit normalization (`formula_normalizer`), 75 bilingual RF synonym groups, and two-stage high-IDF FTS5 narrowing. Optional extras add local ONNX embeddings (`[vectors]`), `muvera_fde` multi-vector compression, and DuckDB analytical acceleration (`[analytics]`, auto-routing to SQLite on small libraries).
- **RF analysis & planning helpers**: `dkb case` (evidence-locked Case Summaries), `dkb accelerate` (robust quantiles, basin clustering, LORO confidence), `dkb dimensionless --dispersive` (Buckingham-Pi `Hammerstad-Jensen` + `Kirschning-Jansen` cross-band prior fallback), `dkb wave-fingerprint --vf --coupling-matrix`, `dkb diagnose-symptom` (PPR + EM manifold + Wilson 95% LCB Causal Remediation Graph + adjoint Jacobian alignment), `dkb sparam-hygiene --port-map 12_34|13_24` (factual causality & mixed-mode telemetry, explicitly `is_health_verdict=False`), `dkb export-trajectories --format sft|dpo|grpo` (NDA-filtered, 0-byte-refusal sanitized SFT/DPO/GRPO-RLVR 6-stage repair curriculum compiler), and `dkb digitize --out-snp` (HSV + gridline suppression + Viterbi DP multi-trace digitizer with Touchstone v1.1 provenance export).
- **Honesty invariant**: every derived summary carries `derived=True` and `not_a_solver_result=True` with verbatim source `asset_id` citations—never replacing an EM solver or `rfauto-contract`.

## 4. Interfaces, Guided Web UI & Composable Family Hooks

- **CLI & progressive MCP**: `dkb --home <lib> ... --json` plus MCP `--profile compact` (**7 tools** for smaller context windows) and `--profile full` (**56 tools** with SEP-1821-style `dkb_manifest` / `dkb_discover_tools`).
- **Loop Bench v8.0 (`dkb serve`, `v3.0.0rc1`)**: pure-stdlib `BoundedConcurrentHTTPServer` with zero-leak read-only WAL pooling and zero-CDN inline W3C `SVG_NS` UI (`Bench Dark` / `Lab Paper` themes, full ZH/EN parity, WCAG-aligned terminology, 6-step interactive spotlight walkthrough, 3-step quickstart card, inline `?` tooltips, 14-term glossary, B1–B62 Rule Coverage Matrix, `.rfkb-pack v4` Privacy Budget Ledger, Causal SCM do-calculus panel, Paper–Equation–Curve–Repro 4-stage provenance graph, read-only RLVR/SvS review, `N = 100,000` measured retrieval stress benchmark in `docs/benchmarks.md`, and empty-library demo fallback).
- **Optional zero-coupling family hooks**: exports stateless singletons for `rfauto.hooks:kb` (incl. `run_completed` causal receipts & versioned `calibration_profile_recorded` persistence), `rfauto.candidate_gates:rfauto_kb`, and `rfauto.priors:rfauto-kb` (`?mode=ro`, cold-start safe, never silently creates `~/.design-kb`).
