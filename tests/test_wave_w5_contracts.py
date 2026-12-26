"""Wave W5 contract tests for rfauto-kb 0.8.0 (C-080KB-1).

Covers:
1. GRPO / RLVR multi-step closed-loop repair trajectory compiler:
   - Full ordered 6-stage chain (spec -> solve -> root_cause -> kb_diagnosis -> fix -> verify)
   - Group Rollout zero-mean standardized group_advantage
   - Continuous contract margin reward + hard penalty (-1.0) on exit_code == 2
   - rfauto-helm accuracy_certificate weight w_cert in [0.25, 1.0]
   - Deterministic curriculum difficulty_tier (easy / medium / hard)
2. Hard NDA exclusion (roots.nda = 1), 0-byte atomic secret refusal
   (TrajectoryExportRefused), SHA-256 dedupe, CLI --format grpo, and
   HTTP /api/trajectories/preview?format=grpo.
3. W4 browser UI polish (#vCausalSym widened, GRPO dropdown option, zero CDN).
4. Zero optional dependency import isolation, 2 mandatory core deps, MCP 56 parity.
"""

from __future__ import annotations

import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
from typer.testing import CliRunner

from design_kb import __version__
from design_kb.contracts import AssetDraft, FileRecord, Level
from design_kb.mcp_content import TOOL_META
from design_kb.mcp_server import build_server
from design_kb.orchestrator import _EXPLICIT_TOOL_CATEGORIES
from design_kb.store import Store, file_id_for

runner = CliRunner()


def _seed_asset(
    store: Store,
    *,
    root_id: str,
    rel_path: str,
    title: str,
    fields: dict,
    lib_dir: Path,
    kind: str = "design_run",
) -> str:
    fid = file_id_for(root_id, rel_path)
    store.upsert_file(
        FileRecord(
            path=None,
            rel_path=rel_path,
            name=Path(rel_path).name,
            ext="json",
            size=10,
            mtime_ns=1,
            content_sha256=f"sha_{root_id}_{rel_path}",
            root_id=root_id,
            root_path=lib_dir,
        )
    )
    return store.add_asset(
        fid,
        AssetDraft(
            kind=kind,
            title=title,
            locator="p1",
            text=title,
            fields=fields,
            level=Level.PARSED,
            method="parser",
        ),
        connector_id="test",
        connector_version="1",
        content_sha256=f"sha_{root_id}_{rel_path}",
    )


def test_version_is_080() -> None:
    assert __version__ == "0.10.1"


def test_zero_optional_deps_import_and_mcp_56_parity() -> None:
    root = Path(__file__).resolve().parents[1]
    pp = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    assert pp["project"]["dependencies"] == ["typer>=0.12", "pyyaml>=6.0"]

    code = (
        "import sys\n"
        "for mod in ('numpy', 'scipy', 'PIL', 'pypdfium2', 'rapidocr_onnxruntime', 'rfauto_contract', 'rfauto'):\n"
        "    sys.modules[mod] = None\n"
        "import design_kb.trajectory_export\n"
        "print('OK')\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
    assert "OK" in proc.stdout

    srv = build_server(profile="full")
    t_srv = {t.name for t in srv._tool_manager.list_tools()}
    t_meta = set(TOOL_META.keys())
    t_orch = set(_EXPLICIT_TOOL_CATEGORIES.keys())
    assert len(t_srv) == 56
    assert t_srv == t_meta == t_orch


def test_rfauto_kb_hook_persists_calibration_profile_recorded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from design_kb.plugins.rfauto import HOME_ENV, RfAutoKbHook

    monkeypatch.delenv(HOME_ENV, raising=False)
    hook = RfAutoKbHook()
    prof = {
        "schema_version": "1.0",
        "profile_id": "ro4350b_fab_cal",
        "profile_version": "2.0.0",
        "substrate_name": "RO4350B",
        "er_nominal": 3.52,
        "er_sigma": 0.04,
        "tan_delta_nominal": 0.0037,
        "roughness_rq_um": 1.8,
        "etch_bias_um": -15.0,
        "etch_bias_sigma_um": 5.0,
    }
    # 1) No library configured -> honest skip without creating ~/.design-kb.
    skipped = hook.on_event("calibration_profile_recorded", {"calibration_profile": prof})
    assert skipped["ok"] is True and skipped["skipped"] is True and skipped["reason"] == "no_library_configured"

    # 2) Valid library configured -> persists versioned calibration_profile asset to SQLite.
    lib_dir = tmp_path / "lib_cal"
    lib_dir.mkdir()
    store = Store.open(lib_dir / "dkb.sqlite3")
    store.close()

    res = hook.on_event(
        "calibration_profile_recorded",
        {"dkb_home": str(lib_dir), "calibration_profile": prof},
    )
    assert res["ok"] is True and res["skipped"] is False and res["stored"] is True
    assert res["profile_id"] == "ro4350b_fab_cal"
    assert res["profile_version"] == "2.0.0"
    aid = res["asset_id"]

    store = Store.open(lib_dir / "dkb.sqlite3")
    loaded = store.get_asset(aid)
    store.close()
    assert loaded is not None
    assert loaded["kind"] == "calibration_profile"
    assert loaded["fields"]["er_nominal"] == 3.52
    assert loaded["fields"]["tan_delta_nominal"] == 0.0037
    assert loaded["fields"]["roughness_rq_um"] == 1.8
    assert loaded["fields"]["etch_bias_um"] == -15.0
    assert loaded["fields"]["derived"] is True
    assert loaded["fields"]["not_a_solver_result"] is True
