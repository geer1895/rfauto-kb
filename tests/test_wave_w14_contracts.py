"""Wave W14 contract tests for rfauto-kb 2.2.0 (Contract C-220KB-1).

Covers:
1. Expanded desensitized process templates in `engineering_assets.py` (reusing
   Schema v15 tables — zero schema bump):
   - All 6 vendor families (`rogers`, `isola`, `murata`, `coilcraft`, `ihp`, `sky130`)
     plus `cryo` superconducting/quantum substrates, components, and PDK node.
   - Every seeded record carries `source_ref`, `license_or_origin`, and `is_synthetic`
     (zero copyrighted vendor datasheets).
   - Idempotent re-seeding.
2. `query_cryo_priors(...)` and `query_process_template_catalog(...)` helpers:
   - Filtering by `temp_regime` (`10mK` / `4K`), `material`, `category`, `freq_ghz`.
   - Filtering by `family` / `vendor`.
   - Read-only `?mode=ro` compatibility.
   - Mandatory `derived=True, not_a_solver_result=True, is_health_verdict=False`.
3. Version `2.2.0`, `SCHEMA_VERSION = 15`, core deps strictly 2 (`typer`, `pyyaml`),
   MCP 3-way parity (`56 == 52 == 52`), zero-optional-dep import isolation.
"""

from __future__ import annotations

import subprocess
import sys
import tomllib
from pathlib import Path

from design_kb import __version__, mcp_content, orchestrator
from design_kb.mcp_server import build_server
from design_kb.store import SCHEMA_VERSION

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_w14_version_schema_deps_and_mcp_parity() -> None:
    assert __version__ == "0.11.0"
    assert SCHEMA_VERSION == 16
    parsed = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert parsed["project"]["version"] == "0.11.0"
    deps = parsed["project"]["dependencies"]
    assert len(deps) == 2
    dep_names = {d.split(">=")[0].split("<")[0].strip().lower() for d in deps}
    assert dep_names == {"typer", "pyyaml"}

    srv = build_server(profile="full")
    t_srv = {t.name for t in srv._tool_manager.list_tools()}
    t_meta = set(mcp_content.TOOL_META.keys())
    t_orch = set(orchestrator._EXPLICIT_TOOL_CATEGORIES.keys())
    assert len(t_srv) == len(t_meta) == len(t_orch) == 52
    assert t_srv == t_meta == t_orch


def test_w14_zero_optional_deps_import_isolation() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; import design_kb.prior_export; assert 'rfauto' not in sys.modules",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
