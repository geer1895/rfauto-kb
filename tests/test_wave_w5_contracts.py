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

import json
import subprocess
import sys
import threading
import tomllib
import urllib.request
from pathlib import Path

import pytest
from typer.testing import CliRunner

from design_kb import __version__
from design_kb.cli import app
from design_kb.contracts import AssetDraft, FileRecord, Level
from design_kb.mcp_content import TOOL_META
from design_kb.mcp_server import build_server
from design_kb.orchestrator import _EXPLICIT_TOOL_CATEGORIES
from design_kb.store import Store, file_id_for
from design_kb.trajectory_export import (
    TrajectoryExportRefused,
    export_trajectories,
    preview_trajectories,
)
from design_kb.web.server import build_app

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
    assert __version__ == "1.0.0rc1"


def test_grpo_rlvr_6stage_chain_advantages_rewards_cert_weights_and_nda(tmp_path: Path) -> None:
    lib_dir = tmp_path / "lib_grpo"
    lib_dir.mkdir()
    store = Store.open(lib_dir / "dkb.sqlite3")
    store.upsert_root("r_pub", "pub", "pub", False, {})
    store.upsert_root("r_nda", "nda", "nda", True, {})

    # 1) High-confidence verified pass (w_cert == 1.0, margin = +8 dB).
    _seed_asset(
        store,
        root_id="r_pub",
        rel_path="pass_hi.json",
        title="Verified high-cert pass",
        fields={
            "template_family": "combline_filter",
            "band_ghz": [3.4, 3.6],
            "substrate": "RO4350B",
            "solver": "rfauto_helm",
            "fidelity_tier": "helm",
            "params": {"post_h_mm": 4.2, "iris_mm": 1.8},
            "s11_max_db": -22.0,
            "contract_audit": {"physics_verified": True, "exit_code": 0, "margin_db": 8.0},
            "accuracy_certificate": {"converged": True, "rel_residual": 1e-8},
            "causal_receipt": {
                "receipt_id": "cr_hi",
                "symptom_code": "s11_band_shift",
                "action_key": "tune_iris",
                "delta_params": {"iris_mm": 0.2},
                "margin_after_db": 8.0,
            },
        },
        lib_dir=lib_dir,
    )

    # 2) Low-confidence verified pass (same margin, unconverged cert -> w_cert == 0.25).
    _seed_asset(
        store,
        root_id="r_pub",
        rel_path="pass_lo.json",
        title="Verified low-cert pass",
        fields={
            "template_family": "combline_filter",
            "band_ghz": [3.4, 3.6],
            "substrate": "RO4350B",
            "solver": "rfauto_helm",
            "fidelity_tier": "helm",
            "params": {"post_h_mm": 4.1, "iris_mm": 1.7},
            "s11_max_db": -20.0,
            "contract_audit": {"physics_verified": True, "exit_code": 0, "margin_db": 8.0},
            "accuracy_certificate": {"converged": False, "rel_residual": 0.2},
        },
        lib_dir=lib_dir,
    )

    # 3) Exact duplicate of pass_lo (must be deduped!).
    _seed_asset(
        store,
        root_id="r_pub",
        rel_path="pass_lo_dup.json",
        title="Verified low-cert pass dup",
        fields={
            "template_family": "combline_filter",
            "band_ghz": [3.4, 3.6],
            "substrate": "RO4350B",
            "solver": "rfauto_helm",
            "fidelity_tier": "helm",
            "params": {"post_h_mm": 4.1, "iris_mm": 1.7},
            "s11_max_db": -20.0,
            "contract_audit": {"physics_verified": True, "exit_code": 0, "margin_db": 8.0},
            "accuracy_certificate": {"converged": False, "rel_residual": 0.2},
        },
        lib_dir=lib_dir,
    )

    # 4) Hard physics violation (exit_code == 2, passivity -> reward MUST be -1.0, tier='hard').
    _seed_asset(
        store,
        root_id="r_pub",
        rel_path="hard_viol.json",
        title="Hard passivity violation",
        fields={
            "template_family": "combline_filter",
            "band_ghz": [3.4, 3.6],
            "substrate": "RO4350B",
            "solver": "rfauto_helm",
            "fidelity_tier": "helm",
            "params": {"post_h_mm": 3.5, "iris_mm": 0.9},
            "s11_max_db": 0.8,
            "contract_audit": {
                "physics_verified": False,
                "exit_code": 2,
                "failed_checks": ["passivity"],
                "root_causes": ["sigma_max_gt_unity"],
            },
        },
        lib_dir=lib_dir,
    )

    # 5) Easy group (separate template, single verified point, no failures).
    _seed_asset(
        store,
        root_id="r_pub",
        rel_path="easy_wpd.json",
        title="Simple verified WPD",
        fields={
            "template_family": "wilkinson_divider",
            "band_ghz": [2.4, 2.5],
            "params": {"arm_mm": 17.5},
            "contract_audit": {"physics_verified": True, "exit_code": 0, "margin_db": 4.0},
        },
        lib_dir=lib_dir,
    )

    # 6) NDA record MUST be excluded!
    _seed_asset(
        store,
        root_id="r_nda",
        rel_path="nda_secret.json",
        title="NDA combline secret",
        fields={
            "template_family": "combline_filter",
            "band_ghz": [3.4, 3.6],
            "params": {"secret_mm": 99.0},
            "contract_audit": {"physics_verified": True, "exit_code": 0, "margin_db": 15.0},
        },
        lib_dir=lib_dir,
    )
    store.commit()

    out_path = tmp_path / "grpo.jsonl"
    res = export_trajectories(store, out_path, format="grpo", group_size=4)
    assert res["emitted"] == 2  # combline group (3 deduped rollouts) + wilkinson easy group
    assert res["excluded_nda"] == 1
    assert res["deduped_count"] == 1
    assert res["hard_penalty_count"] == 1
    assert res["difficulty_counts"] == {"easy": 1, "hard": 1}
    assert res["derived"] is True and res["not_a_solver_result"] is True

    lines = [json.loads(ln) for ln in out_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    by_tpl = {rec["template_family"]: rec for rec in lines}

    comb = by_tpl["combline_filter"]
    assert comb["difficulty_tier"] == "hard"
    assert comb["group_size"] == 3
    assert comb["is_health_verdict"] is False
    rollouts = comb["rollouts"]

    # Check 6-stage closed-loop repair chain order.
    stages = [s["stage"] for s in rollouts[0]["steps"]]
    assert stages == ["spec", "solve", "root_cause", "kb_diagnosis", "fix", "verify"]

    # Check reward ordering & hard penalty (-1.0) & cert weighting.
    assert rollouts[0]["certificate_weight"] == 1.0
    assert rollouts[1]["certificate_weight"] == 0.25
    assert rollouts[0]["reward"] > rollouts[1]["reward"] > 0.0
    assert rollouts[2]["reward"] == -1.0
    assert rollouts[2]["exit_code"] == 2
    assert rollouts[2]["failure_mode"] == "passivity_violation"

    # Check zero-mean standardized group advantages.
    advs = [r["group_advantage"] for r in rollouts]
    assert abs(sum(advs)) < 1e-4
    assert advs[0] > advs[1] > advs[2]

    # Alias 'rlvr' works identically via preview_trajectories.
    prev = preview_trajectories(store, format="rlvr", group_size=4)
    assert prev["format"] == "rlvr" and prev["emitted"] == 2

    # CLI smoke test.
    cli_out = tmp_path / "grpo_cli.jsonl"
    cli_res = runner.invoke(
        app,
        ["--home", str(lib_dir), "export-trajectories", "--format", "grpo", "--group-size", "3", "--out", str(cli_out), "--json"],
    )
    assert cli_res.exit_code == 0, cli_res.output
    assert json.loads(cli_res.stdout)["emitted"] == 2
    store.close()


def test_grpo_secret_firewall_refuses_with_zero_bytes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import design_kb.trajectory_export as tx

    lib_dir = tmp_path / "lib_sec"
    lib_dir.mkdir()
    store = Store.open(lib_dir / "dkb.sqlite3")
    store.upsert_root("r_pub", "pub", "pub", False, {})
    _seed_asset(
        store,
        root_id="r_pub",
        rel_path="leak.json",
        title="Token leak test",
        fields={
            "template_family": "wpd",
            "band_ghz": [2.4, 2.5],
            "params": {"arm_mm": 17.5},
            "contract_audit": {"physics_verified": True, "exit_code": 0, "margin_db": 3.0},
            "causal_receipt": {
                "receipt_id": "leak_1",
                "symptom_code": "bad_key",
                "action_key": "note sk-A1B2C3D4E5F6G7H8I9J0K1L2M3N4",
                "delta_params": {"arm_mm": 0.1},
            },
        },
        lib_dir=lib_dir,
    )
    store.commit()
    # 1) Normal path scrubs sensitive token completely.
    scrubbed_out = tmp_path / "scrubbed.jsonl"
    res = export_trajectories(store, scrubbed_out, format="grpo")
    assert res["emitted"] == 1
    assert "sk-A1B2C3D4E5F6G7H8I9J0K1L2M3N4" not in scrubbed_out.read_text(encoding="utf-8")

    # 2) Any residual hit after scrubbing refuses atomically with 0 bytes written and no secret echo.
    secret_val = "SENTINEL_SECRET_999"
    monkeypatch.setattr(
        tx,
        "clean_and_scan",
        lambda obj, **_kw: (obj, [{"where": "grpo", "pattern": "token", "sample": secret_val}]),
    )
    target = tmp_path / "must_not_exist.jsonl"
    with pytest.raises(TrajectoryExportRefused, match="zero bytes written") as exc_info:
        export_trajectories(store, target, format="grpo")
    assert "token=1" in str(exc_info.value)
    assert secret_val not in str(exc_info.value)
    assert not target.exists()
    store.close()


def test_verify_ui_polish_and_grpo_preview_endpoint(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    html_src = (root / "src/design_kb/web_static/index.html").read_text(encoding="utf-8")
    css_src = (root / "src/design_kb/web_static/app.css").read_text(encoding="utf-8")
    assert 'id="vCausalSym" class="w-lg"' in html_src
    assert "#vCausalSym" in css_src and "min-width: 220px" in css_src
    assert '<option value="grpo">GRPO</option>' in html_src
    assert "http://" not in html_src and "https://" not in html_src

    empty_home = tmp_path / "empty_web"
    empty_home.mkdir()
    server, store_handle = build_app(empty_home, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        with urllib.request.urlopen(f"{base}/api/trajectories/preview?format=grpo", timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        assert data["format"] == "grpo" and data["derived"] is True and data["emitted"] == 0
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
        store_handle.close()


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

    srv = build_server()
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
