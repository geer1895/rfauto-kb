# AGENTS.md — `rfauto-kb` (`design-kb`) v0.16.0

- **Identity**: Repo `rfauto-kb` | Package `design-kb` | Import `design_kb` | CLI `dkb` | **100% standalone**, zero `import rfauto`, 2 core deps (`typer>=0.12`, `pyyaml>=6.0`).
- **Install (GitHub-only, No PyPI)**: `pip install -e "."` from source checkout or GitHub Release `.whl`/`.tar.gz`. Local-first: zero runtime model downloads, zero external CDNs, source folders strictly read-only.
- **Exit codes**: `0` success | `1` runtime failure | `2` invalid args, unknown root, escaping/NDA path, AEDT refusal, or lock held.

## Essential Commands (always pass `--home /path/to/lib` **before** subcommand)

```bash
dkb --home /path/to/lib doctor | models doctor
dkb compat <folder>
dkb --home /path/to/lib scan [--fast] [--ocr|--no-ocr] [--workers N]
dkb --home /path/to/lib read ROOT REL_PATH [--force] [--allow-aedt]
dkb --home /path/to/lib stats --by kind [--include-nda] --json   # local CLI-only; default reports nda_roots_excluded
dkb --home /path/to/lib search "wilkinson 2.4GHz" [--include-nda] --json
dkb --home /path/to/lib find-design --f0 2.4 --s11-max=-15 --json
dkb --home /path/to/lib prior <template> --json   # also: transfer-prior, solver-hints, export-targets
dkb --home /path/to/lib wave-search --f-min 9.5 --f-max 10.5 --s11-max=-10 --scale-invariant --json
dkb --home /path/to/lib import-rfpack bundle.rfpack.zip --json
dkb --home /path/to/lib export-rfpack ASSET_ID --out out.rfpack.zip --json
dkb --home /path/to/lib hygiene-audit --check-physics --json   # also: dedup report, analyze list/run, compare-curves, convergence
dkb --home /path/to/lib mcp [--profile full]   # compact 7 tools (default) / full 29 tools
dkb --home /path/to/lib serve --port 8766      # Loop Bench local web UI
```

## Minimal Python API & Family Integration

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

- Entry points (`pyproject.toml`): `rfauto.hooks` (`rfauto_kb_hook`), `rfauto.candidate_gates` (`rfauto_kb_gate`), `rfauto.priors` (`rfauto_kb_prior`). Neither hook nor gate creates `~/.design-kb` silently when `DKB_HOME`/`dkb_home` is unset.
- Architecture summary (`v0.16.0`, Schema `v17`, `6` `design_kb.analyzers` plugins): fail-closed `nda.py` isolation across MCP/Web/analyzers/hooks, `contract_bridge.py` (`N-6`: downgrades incomplete evidence / `evidence_complete=False` (incl. SQLite `0`) / `OUT_OF_SCOPE` / partial `measured_mask` / missing band / unestimated error bar to `contract_verified=None`, explicit physics fail stays `0`; unified `is_contract_untrusted_for_prior()` gate across 9 call sites in 7 modules / 8 functions: `dataset_export`, `family_exchange`, `finder`, `pareto`, `plugins/rfauto`, `priors`, `service`), `store.py` (WAL + RWLock, canonical title & NDA-safe dedup/stats, zero-schema `exact_file_duplicates`), `pipeline.py` (graceful `SIGINT`/`SIGTERM` WAL checkpoint), `connectors/__init__.py` (shared optional-extra probe & install hints), `priors.py`, `family_exchange.py` (`.rfpack.zip` v1.0, explicit `band_hz -> df.band`), `failure_radar.py` (seven-state separation, `182–242×` memoized cache, `advisory_only` MAD/IQR band-aware proximity), `waveforms.py`/`waveform_features.py` (Touchstone 1.0/2.0, CITIfile, MDIF), and `web/server.py` (`/favicon.ico` -> 204). `cli/analyze.py` avoids importing `click` directly for clean `typer` 0.29+ installs.

## Repository Rules (8)

1. Keep `skills/rfauto-kb/SKILL.md` and `.agents/skills/rfauto-kb/SKILL.md` byte-identical (LF).
2. All public text files: UTF-8 without BOM, LF endings, single trailing LF, zero trailing spaces.
3. No local absolute paths, usernames, hostnames, secrets, or proprietary data in code, tests, or docs.
4. Before finishing any change, run `ruff check src tests` and `pytest -q`.
5. **Strictly separate recall from physical signoff**: compressed waveform signatures, vector rankings, and digitized plots are recall/advisory aids only — never claim full-band spec satisfaction from resampled signatures or cross-band prefix fallbacks; distinguish `recall_hit` from verified raw-point compliance.
6. **Preserve provenance, physical evidence, and lossless `.rfpack.zip` roundtrips**: track independent observations (`artifact_id`/`observation_id`/`design_id`) so repeated exports/repackaging never inflate prior statistics or leak across holdouts; preserve original Touchstone evidence across `import-rfpack` -> `export-rfpack`.
7. **Counterexample-first & metamorphic verification**: start every fix/feature from an independent failing counterexample and pass metamorphic invariants (repeated re-import invariance, dict key-order invariance, unified `outcome`/`metrics` holdout parity, transient read-error retry in watchers).
8. **Honest capability scope for optional analyzers/connectors**: retain specialized connectors and analyzers as opt-in, lazy-loaded tools, label advisory/reconstructed outputs honestly (e.g. magnitude-only plot reconstruction), and pause feature expansion while P0 correctness defects remain open.

## Progressive Reference Map
- [`llms.txt`](llms.txt) · [`docs/TECHNICAL_OVERVIEW.md`](docs/TECHNICAL_OVERVIEW.md) · [`docs/TECHNICAL_OVERVIEW_zh.md`](docs/TECHNICAL_OVERVIEW_zh.md) · [`skills/rfauto-kb/SKILL.md`](skills/rfauto-kb/SKILL.md) (`.agents/skills/rfauto-kb/`) · [`docs/architecture.md`](docs/architecture.md) · [`docs/search.md`](docs/search.md) · [`docs/connectors.md`](docs/connectors.md) · [`docs/mcp.md`](docs/mcp.md) · [`docs/privacy.md`](docs/privacy.md) · [`docs/cli.md`](docs/cli.md)
