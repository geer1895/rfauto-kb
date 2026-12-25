"""Wave W3 contract tests for rfauto-kb 0.6.0 (C-060-1).

Covers:
1. Exact 95% Wilson score LCB math and ordering (5/5 > 1/1, refuted penalized).
2. Causal Remediation Graph aggregation from causal_receipt, outcome_receipts,
   and approved notes with hard roots.nda = 1 exclusion and honest provenance.
3. Adjoint-calibrated Jacobian (calibrate_jacobian_with_adjoint) preserving raw
   empirical slopes, computing scale ratio gamma, and flagging sign_conflict.
4. Upgraded family_exchange.diagnose_symptom removing legacy LIMIT 300 scan,
   fusing PPR + EM manifold + Wilson LCB + adjoint alignment, and achieving
   Top-3 hit rate == 1.0 on a historical-failure replay benchmark.
5. Zero optional dependency import isolation, 2 mandatory core deps, and MCP 56 parity.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tomllib
from pathlib import Path

from typer.testing import CliRunner

from design_kb import __version__
from design_kb import causal_graph as cg
from design_kb.cli import app
from design_kb.contracts import AssetDraft, FileRecord, Level
from design_kb.family_exchange import diagnose_symptom
from design_kb.jacobian import build_empirical_jacobian, calibrate_jacobian_with_adjoint
from design_kb.mcp_content import TOOL_META
from design_kb.mcp_server import build_server
from design_kb.orchestrator import _EXPLICIT_TOOL_CATEGORIES
from design_kb.store import Store, file_id_for

runner = CliRunner()


def _add_asset_in_root(
    store: Store,
    *,
    root_id: str,
    rel_path: str,
    kind: str,
    title: str,
    fields: dict,
    text: str = "",
    lib_dir: Path,
) -> str:
    fid = file_id_for(root_id, rel_path)
    store.upsert_file(
        FileRecord(
            path=None,
            rel_path=rel_path,
            name=Path(rel_path).name,
            ext=Path(rel_path).suffix.lstrip(".") or "json",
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
            text=text or title,
            fields=fields,
            level=Level.PARSED,
            method="parser",
        ),
        connector_id="test",
        connector_version="1",
        content_sha256=f"sha_{root_id}_{rel_path}",
    )


def test_version_is_060() -> None:
    assert __version__ == "0.10.0"


def test_wilson_lcb_math_and_ranking() -> None:
    assert cg.wilson_lcb(0, 0) == 0.0
    assert cg.wilson_lcb(0, 5) == 0.0
    lcb_1_1 = cg.wilson_lcb(1, 1)
    lcb_5_5 = cg.wilson_lcb(5, 5)
    lcb_4_5 = cg.wilson_lcb(4, 5)
    lcb_1_5 = cg.wilson_lcb(1, 5)
    assert 0.20 < lcb_1_1 < 0.22
    assert 0.56 < lcb_5_5 < 0.57
    assert lcb_5_5 > lcb_4_5 > lcb_1_1 > lcb_1_5 > 0.0


def test_causal_graph_receipts_notes_and_nda_exclusion(tmp_path: Path) -> None:
    lib_dir = tmp_path / "lib_cg"
    lib_dir.mkdir()
    store = Store.open(lib_dir / "dkb.sqlite3")
    store.upsert_root("r_pub", "pub", "pub", False, {})
    store.upsert_root("r_nda", "secret", "secret", True, {})

    # 5 validated runs for action A (arm_len_mm:+0.6) -> should beat 1 validated action B.
    for i in range(5):
        _add_asset_in_root(
            store,
            root_id="r_pub",
            rel_path=f"val_a_{i}.json",
            kind="design_run",
            title=f"Validated fix A #{i}",
            fields={
                "template_family": "wilkinson_power_divider",
                "causal_receipt": {
                    "schema_version": "1.0",
                    "receipt_id": f"cr_a_{i}",
                    "symptom_code": "s11_high_freq_shift",
                    "action_key": "lengthen_arm",
                    "delta_params": {"arm_len_mm": 0.6},
                    "outcome": "validated",
                    "margin_before_db": -2.5,
                    "margin_after_db": 4.2,
                },
            },
            lib_dir=lib_dir,
        )

    # 1 validated run for action B (should rank below 5/5 under Wilson LCB).
    _add_asset_in_root(
        store,
        root_id="r_pub",
        rel_path="val_b_0.json",
        kind="design_run",
        title="Validated fix B",
        fields={
            "template_family": "wilkinson_power_divider",
            "causal_receipt": {
                "schema_version": "1.0",
                "receipt_id": "cr_b_0",
                "symptom_code": "s11_high_freq_shift",
                "action_key": "widen_stub",
                "delta_params": {"w_mm": 0.2},
                "outcome": "validated",
                "margin_before_db": -1.0,
                "margin_after_db": 1.0,
            },
        },
        lib_dir=lib_dir,
    )

    # 1 validated + 3 refuted via approved note + outcome_receipts -> should rank last.
    src_id = _add_asset_in_root(
        store,
        root_id="r_pub",
        rel_path="bad_src.json",
        kind="design_run",
        title="Bad seed run",
        fields={
            "template_family": "wilkinson_power_divider",
            "params": {"arm_len_mm": 18.0},
            "s11_max_db": -9.0,
            "contract_audit": {"root_causes": ["s11_high_freq_shift"], "physics_verified": False},
        },
        lib_dir=lib_dir,
    )
    dst_id = _add_asset_in_root(
        store,
        root_id="r_pub",
        rel_path="bad_dst.json",
        kind="design_run",
        title="Refuted shorten arm",
        fields={
            "template_family": "wilkinson_power_divider",
            "params": {"arm_len_mm": 17.2},
            "s11_max_db": -7.5,
        },
        lib_dir=lib_dir,
    )
    for j in range(3):
        store.conn.execute(
            """
            INSERT INTO outcome_receipts (receipt_id, source_asset_id, target_asset_id, outcome, run_id, notes, created_at)
            VALUES (?, ?, ?, 'refuted', 'run_r', ?, '2026-12-22T00:00:00Z')
            """,
            (
                f"or_ref_{j}",
                src_id,
                dst_id,
                json.dumps({"symptom_code": "s11_high_freq_shift", "action_key": "shorten_arm", "delta_params": {"arm_len_mm": -0.8}}),
            ),
        )

    # Approved note carrying a remediation entry.
    _add_asset_in_root(
        store,
        root_id="r_pub",
        rel_path="note_ok.json",
        kind="note",
        title="Approved lab note",
        fields={
            "template_family": "wilkinson_power_divider",
            "remediation": {
                "receipt_id": "note_r_1",
                "symptom_code": "s11_high_freq_shift",
                "action_key": "lengthen_arm",
                "delta_params": {"arm_len_mm": 0.58},
                "outcome": "validated",
                "margin_gain_db": 5.0,
            },
        },
        lib_dir=lib_dir,
    )

    # NDA root record MUST be hard-excluded even if it has 10 validated receipts.
    for k in range(10):
        _add_asset_in_root(
            store,
            root_id="r_nda",
            rel_path=f"nda_fix_{k}.json",
            kind="design_run",
            title=f"NDA secret fix #{k}",
            fields={
                "template_family": "wilkinson_power_divider",
                "causal_receipt": {
                    "schema_version": "1.0",
                    "receipt_id": f"nda_cr_{k}",
                    "symptom_code": "s11_high_freq_shift",
                    "action_key": "secret_nda_action",
                    "delta_params": {"secret_mm": 1.0},
                    "outcome": "validated",
                    "margin_gain_db": 20.0,
                },
            },
            lib_dir=lib_dir,
        )
    store.commit()

    graph = cg.build_causal_remediation_graph(store, template="wilkinson_power_divider", symptom="s11_high_freq_shift")
    store.close()

    assert graph["derived"] is True and graph["not_a_solver_result"] is True
    assert graph["is_health_verdict"] is False
    assert graph["n_nda_excluded_assets"] == 10
    keys = [e["action_key"] for e in graph["edges"]]
    assert "secret_nda_action" not in keys
    assert keys == ["lengthen_arm", "widen_stub", "shorten_arm"]
    top = graph["edges"][0]
    assert top["n_validated"] == 6  # 5 causal_receipts + 1 approved note
    assert top["n_refuted"] == 0
    assert top["wilson_lcb"] > graph["edges"][1]["wilson_lcb"] > graph["edges"][2]["wilson_lcb"]
    assert "note_remediation" in top["edge_sources"] and "causal_receipt" in top["edge_sources"]


def test_calibrate_jacobian_with_adjoint_gamma_and_sign_conflict(tmp_path: Path) -> None:
    lib_dir = tmp_path / "lib_jac"
    lib_dir.mkdir()
    store = Store.open(lib_dir / "dkb.sqlite3")
    store.upsert_root("r_pub", "pub", "pub", False, {})

    # Two single-param FD pairs inside one consistent run_id.
    pts = [
        {"arm_len_mm": 18.0, "gap_mm": 0.4, "s11_max_db": -12.0, "cost": 0.40},
        {"arm_len_mm": 19.0, "gap_mm": 0.4, "s11_max_db": -16.0, "cost": 0.20},  # slope s11/arm = -4.0
        {"arm_len_mm": 18.0, "gap_mm": 0.6, "s11_max_db": -11.0, "cost": 0.50},  # slope s11/gap = +5.0
    ]
    for idx, p in enumerate(pts):
        _add_asset_in_root(
            store,
            root_id="r_pub",
            rel_path=f"eval_{idx}.json",
            kind="eval_point",
            title=f"eval {idx}",
            fields={
                "template_family": "wilkinson_power_divider",
                "run_id": "run_fd_1",
                "solver": "hfss",
                "fidelity_tier": "hfss",
                "real_solver": True,
                "params": {"arm_len_mm": p["arm_len_mm"], "gap_mm": p["gap_mm"]},
                "s11_max_db": p["s11_max_db"],
                "cost": p["cost"],
            },
            lib_dir=lib_dir,
        )
    store.commit()

    emp = build_empirical_jacobian(store, "wilkinson_power_divider", target_metrics=("s11_max_db", "cost"))
    grad_payload = {
        "gradients": [
            {"metric": "s11_max_db", "param": "arm_len_mm", "value": -8.0},  # agrees, gamma = 2.0
            {"metric": "s11_max_db", "param": "gap_mm", "value": -2.5},  # sign conflict!
            {"metric": "s11_max_db", "param": "stub_mm", "value": 1.25},  # adjoint_only
        ]
    }
    cal = calibrate_jacobian_with_adjoint(emp, grad_payload)
    assert cal["derived"] is True and cal["not_a_solver_result"] is True
    assert cal["is_health_verdict"] is False
    assert cal["n_matched"] == 2
    assert cal["n_sign_agree"] == 1
    assert cal["n_sign_conflict"] == 1
    assert cal["sign_agreement_rate"] == 0.5

    by_key = {(e["metric"], e["param"]): e for e in cal["entries"]}
    arm_e = by_key[("s11_max_db", "arm_len_mm")]
    assert arm_e["empirical_slope"] == -4.0  # preserved verbatim!
    assert arm_e["adjoint_slope"] == -8.0
    assert arm_e["gamma"] == 2.0
    assert arm_e["sign_conflict"] is False
    assert arm_e["calibration_source"] == "adjoint_calibrated"

    gap_e = by_key[("s11_max_db", "gap_mm")]
    assert gap_e["empirical_slope"] == 5.0
    assert gap_e["adjoint_slope"] == -2.5
    assert gap_e["sign_conflict"] is True

    stub_e = by_key[("s11_max_db", "stub_mm")]
    assert stub_e["calibration_source"] == "adjoint_only"

    # CLI smoke test with --adjoint-gradients
    grad_path = tmp_path / "gradients.json"
    grad_path.write_text(json.dumps(grad_payload), encoding="utf-8")
    cli_res = runner.invoke(
        app,
        [
            "--home", str(lib_dir),
            "jacobian", "wilkinson_power_divider",
            "--adjoint-gradients", str(grad_path),
            "--json",
        ],
    )
    store.close()
    assert cli_res.exit_code == 0, cli_res.output
    data = json.loads(cli_res.stdout)
    assert data["adjoint_calibration"]["n_sign_conflict"] == 1


def test_diagnose_symptom_no_300_cap_ppr_adjoint_and_top3_replay(tmp_path: Path) -> None:
    lib_dir = tmp_path / "lib_diag"
    lib_dir.mkdir()
    store = Store.open(lib_dir / "dkb.sqlite3")
    store.upsert_root("r_pub", "pub", "pub", False, {})

    # Insert an OLD failure asset (>350 rows behind newest assets!) to prove LIMIT 300 is gone.
    old_fail_id = _add_asset_in_root(
        store,
        root_id="r_pub",
        rel_path="old_fail.json",
        kind="design_run",
        title="Old deep failure passivity_violation",
        fields={
            "template_family": "combline_filter",
            "contract_audit": {"root_causes": ["passivity_violation"], "failed_checks": ["passivity"], "physics_verified": False},
            "causal_receipt": {
                "receipt_id": "cr_old_passivity",
                "symptom_code": "passivity_violation",
                "action_key": "refine_mesh_and_pml",
                "delta_params": {"mesh_cells_per_wl": 8.0},
                "outcome": "validated",
                "margin_gain_db": 6.0,
            },
        },
        lib_dir=lib_dir,
    )
    # Force old created_at timestamp so it sits past position #300.
    store.conn.execute(
        "UPDATE assets SET created_at = '2020-01-01T00:00:00Z' WHERE asset_id = ?",
        (old_fail_id,),
    )

    # Seed historical replay benchmark across 3 distinct symptoms with validated + refuted fixes.
    replay_cases = [
        ("s11_high_freq_shift", "lengthen_resonator", {"res_len_mm": 0.5}, "shorten_resonator", {"res_len_mm": -0.5}),
        ("poor_isolation", "increase_r_iso", {"r_iso_ohm": 10.0}, "shrink_gap", {"gap_mm": -0.2}),
        ("insertion_loss_excess", "widen_line", {"w_mm": 0.3}, "narrow_line", {"w_mm": -0.3}),
    ]
    for sym, good_act, good_dp, bad_act, bad_dp in replay_cases:
        for i in range(4):
            gid = _add_asset_in_root(
                store,
                root_id="r_pub",
                rel_path=f"{sym}_good_{i}.json",
                kind="design_run",
                title=f"{sym} good {i}",
                fields={
                    "template_family": "combline_filter",
                    "causal_receipt": {
                        "receipt_id": f"{sym}_g_{i}",
                        "symptom_code": sym,
                        "action_key": good_act,
                        "delta_params": good_dp,
                        "outcome": "validated",
                        "margin_gain_db": 4.5,
                    },
                },
                lib_dir=lib_dir,
            )
            store.conn.execute(
                "INSERT OR IGNORE INTO asset_edges (src_id, dst_id, rel, weight, source_method, updated_at) "
                "VALUES (?, ?, 'validated_by', 1.0, 'test', '2026-12-22T00:00:00Z')",
                (old_fail_id, gid),
            )
        _add_asset_in_root(
            store,
            root_id="r_pub",
            rel_path=f"{sym}_bad.json",
            kind="design_run",
            title=f"{sym} bad",
            fields={
                "template_family": "combline_filter",
                "causal_receipt": {
                    "receipt_id": f"{sym}_b_0",
                    "symptom_code": sym,
                    "action_key": bad_act,
                    "delta_params": bad_dp,
                    "outcome": "refuted",
                    "margin_gain_db": -2.0,
                },
            },
            lib_dir=lib_dir,
        )

    # Insert 350 newer filler assets so legacy ORDER BY created_at DESC LIMIT 300 would miss old_fail_id.
    for n in range(350):
        _add_asset_in_root(
            store,
            root_id="r_pub",
            rel_path=f"filler_{n}.json",
            kind="doc",
            title=f"Filler doc {n}",
            fields={"template_family": "other_family"},
            lib_dir=lib_dir,
        )
    store.commit()

    # Verify old failure past #300 IS retrieved AND PPR expands linked validated runs.
    deep_res = diagnose_symptom(store, symptom="passivity_violation", template="combline_filter", limit=5)
    assert deep_res["derived"] is True and deep_res["not_a_solver_result"] is True
    assert deep_res["is_health_verdict"] is False
    assert any(a["asset_id"] == old_fail_id for a in deep_res["matching_assets"])
    assert deep_res["n_ppr_expanded"] > 0
    assert deep_res["recommended_remediations"][0]["action_key"] == "refine_mesh_and_pml"

    # Historical-failure replay Top-3 (and Top-1) hit rate == 1.0, plus adjoint direction alignment.
    top3_hits = 0
    adjoint_grads = {
        "gradients": [
            {"metric": "s11_max_db", "param": "res_len_mm", "value": -5.0},  # +res_len improves s11_max_db!
            {"metric": "cost", "param": "r_iso_ohm", "value": -0.2},
            {"metric": "s21_min_db", "param": "w_mm", "value": 1.5},
        ]
    }
    for sym, good_act, _good_dp, _bad_act, _bad_dp in replay_cases:
        res = diagnose_symptom(
            store,
            symptom=sym,
            template="combline_filter",
            adjoint_gradients=adjoint_grads,
            limit=5,
        )
        rems = res["recommended_remediations"]
        top3_keys = [r["action_key"] for r in rems[:3]]
        assert good_act in top3_keys, f"{sym}: expected {good_act} in {top3_keys}"
        assert rems[0]["action_key"] == good_act
        assert rems[0]["adjoint_aligned"] is True
        assert res["adjoint_calibrated"] is True
        top3_hits += 1

    store.close()
    assert top3_hits == len(replay_cases)


def test_zero_optional_deps_import_and_mcp_56_parity() -> None:
    root = Path(__file__).resolve().parents[1]
    pp = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    assert pp["project"]["dependencies"] == ["typer>=0.12", "pyyaml>=6.0"]

    code = (
        "import sys\n"
        "for mod in ('numpy', 'scipy', 'PIL', 'pypdfium2', 'rapidocr_onnxruntime', 'rfauto_contract', 'rfauto'):\n"
        "    sys.modules[mod] = None\n"
        "import design_kb.causal_graph, design_kb.jacobian, design_kb.family_exchange\n"
        "print('OK')\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "OK" in proc.stdout

    srv = build_server(profile="full")
    t_srv = {t.name for t in srv._tool_manager.list_tools()}
    t_meta = set(TOOL_META.keys())
    t_orch = set(_EXPLICIT_TOOL_CATEGORIES.keys())
    assert len(t_srv) == 56
    assert t_srv == t_meta == t_orch


def test_helm_canonical_gradients_json_params_format() -> None:
    emp = {
        "template": "wr90_waveguide",
        "entries": [
            {"metric": "s11_max_db", "param": "iris_gap_mm", "median_slope": 2.0},
            {"metric": "s21_min_db", "param": "iris_gap_mm", "median_slope": 1.0},
        ],
    }
    helm_grads = {
        "schema_version": "1.0",
        "params": {
            "iris_gap_mm": {
                "max_abs_dS": 0.85,
                "mean_abs_dS11": 0.42,
                "mean_abs_dS21": 0.31,
                "dS_real": [0.1, -0.2],
                "dS_imag": [0.05, 0.15],
            },
            "post_r_mm": {
                "dS_db": -1.5,
                "max_abs_dS": 2.5,
                "mean_abs_dS11": 0.9,
            },
        },
    }
    cal = calibrate_jacobian_with_adjoint(emp, helm_grads, default_metric="cost")
    assert cal["derived"] is True and cal["not_a_solver_result"] is True
    assert cal["n_matched"] == 2
    by_key = {(e["metric"], e["param"]): e for e in cal["entries"]}
    assert by_key[("s11_max_db", "iris_gap_mm")]["adjoint_slope"] == 0.42
    assert by_key[("s11_max_db", "iris_gap_mm")]["empirical_slope"] == 2.0
    assert by_key[("s21_min_db", "iris_gap_mm")]["adjoint_slope"] == 0.31
    assert by_key[("cost", "iris_gap_mm")]["adjoint_slope"] == 0.85
    # Explicit signed dS_db takes precedence over unsigned max_abs_dS.
    assert by_key[("cost", "post_r_mm")]["adjoint_slope"] == -1.5
    assert by_key[("s11_max_db", "post_r_mm")]["adjoint_slope"] == 0.9


def test_rfauto_spi_causal_receipt_to_causal_graph_round_trip(tmp_path: Path) -> None:
    from design_kb.plugins.rfauto import RfAutoKbHook

    lib_dir = tmp_path / "lib_spi_cg"
    lib_dir.mkdir()
    store = Store.open(lib_dir / "dkb.sqlite3")
    store.upsert_root("r_pub", "pub", "pub", False, {})
    store.commit()
    store.close()

    hook = RfAutoKbHook()
    ok_res = hook.on_event(
        "run_completed",
        {
            "dkb_home": str(lib_dir),
            "template": "cavity_filter",
            "outcome_receipt": {
                "prior_asset_id": "seed_fail_01",
                "outcome_asset_id": "run_fix_01",
                "validated": True,
                "run_id": "run_fix_01",
            },
            "causal_receipt": {
                "schema_version": "1.0",
                "symptom_code": "s11_band_shift",
                "action_key": "tune_iris",
                "delta_params": {"iris_mm": 0.25},
                "outcome": "validated",
                "margin_before_db": -2.0,
                "margin_after_db": 3.5,
            },
        },
    )
    bad_res = hook.on_event(
        "run_completed",
        {
            "dkb_home": str(lib_dir),
            "template": "cavity_filter",
            "outcome_receipt": {
                "prior_asset_id": "seed_fail_01",
                "outcome_asset_id": "run_bad_01",
                "validated": False,
                "run_id": "run_bad_01",
            },
            "causal_receipt": {
                "schema_version": "1.0",
                "symptom_code": "s11_band_shift",
                "action_key": "shrink_post",
                "delta_params": {"post_mm": -0.3},
                "outcome": "refuted",
                "margin_before_db": -2.0,
                "margin_after_db": -4.0,
            },
        },
    )
    assert ok_res["outcome_receipt"]["recorded"] is True
    assert ok_res["outcome_receipt"]["rel"] == "validated_by"
    assert bad_res["outcome_receipt"]["recorded"] is True
    assert bad_res["outcome_receipt"]["rel"] == "refuted_by"

    store = Store.open(lib_dir / "dkb.sqlite3")
    graph = cg.build_causal_remediation_graph(store, template="cavity_filter", symptom="s11_band_shift")
    store.close()
    assert graph["n_edges"] == 2
    by_act = {e["action_key"]: e for e in graph["edges"]}
    assert by_act["tune_iris"]["n_validated"] == 1
    assert by_act["tune_iris"]["n_refuted"] == 0
    assert by_act["tune_iris"]["template"] == "cavity_filter"
    assert by_act["tune_iris"]["delta_params"] == {"iris_mm": 0.25}
    assert by_act["tune_iris"]["median_margin_gain_db"] == 5.5
    assert by_act["tune_iris"]["wilson_lcb"] > 0.2
    assert by_act["shrink_post"]["n_validated"] == 0
    assert by_act["shrink_post"]["n_refuted"] == 1
    assert by_act["shrink_post"]["median_margin_gain_db"] == -2.0
    assert graph["edges"][0]["action_key"] == "tune_iris"
