"""Tests for Wave 28A upgrades: failure_radar v2, em_manifold v2, robustness_atlas."""

from __future__ import annotations

import ast
import json
import math
import re
import sys
from pathlib import Path

from design_kb.em_manifold import MANIFOLD_DIMS, search_em_manifold
from design_kb.failure_radar import build_failure_radar
from design_kb.robustness import compute_robustness_atlas
from design_kb.store import Store

_NOW = "2026-12-21T00:00:00+00:00"
_STDLIB_NAMES = set(sys.stdlib_module_names)
_SRC_DIR = Path(__file__).resolve().parents[1] / "src" / "design_kb"


def _add_file(store: Store, *, file_id: str, rel_path: str) -> None:
    store.conn.execute(
        "INSERT OR IGNORE INTO roots (id, name, path, added_at) VALUES (?, ?, ?, ?)",
        ("root_1", "synth", "/synth", _NOW),
    )
    store.conn.execute(
        "INSERT OR IGNORE INTO files "
        "(file_id, root_id, rel_path, name, ext, size, mtime_ns, status, scanned_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (file_id, "root_1", rel_path, Path(rel_path).name, ".csv", 120, 1, "ok", _NOW),
    )


def _add_asset(
    store: Store,
    *,
    file_id: str,
    rel_path: str,
    asset_id: str,
    kind: str,
    title: str = "",
    text: str = "",
    fields: dict[str, object] | None = None,
    tags: list[str] | None = None,
    ordinal: int = 0,
) -> None:
    _add_file(store, file_id=file_id, rel_path=rel_path)
    store.conn.execute(
        "INSERT OR IGNORE INTO assets "
        "(asset_id, kind, title, text, fields_json, tags_json, level, method, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            asset_id,
            kind,
            title or asset_id,
            text,
            json.dumps(fields or {}, ensure_ascii=False),
            json.dumps(tags or [], ensure_ascii=False),
            2,
            "synth",
            _NOW,
        ),
    )
    store.conn.execute(
        "INSERT OR IGNORE INTO file_assets (file_id, asset_id, ordinal) VALUES (?, ?, ?)",
        (file_id, asset_id, ordinal),
    )


def _add_facet(
    store: Store,
    *,
    asset_id: str,
    kind: str = "design_point",
    template: str = "",
    run_id: str = "",
    band: str = "",
    substrate: str = "",
    er: float | None = None,
    h_mm: float | None = None,
    f_min_ghz: float | None = None,
    f_max_ghz: float | None = None,
    s11_max_db: float | None = None,
    s11_min_db: float | None = None,
    s21_min_db: float | None = None,
    s21_max_db: float | None = None,
    s21_ripple_db: float | None = None,
    feasible: int | None = 0,
    solver: str = "hfss",
    fidelity_tier: str = "hfss",
    status: str = "FAIL",
    contract_verified: int | None = 1,
    n_ports: int | None = 2,
    params: dict[str, float] | None = None,
    dimensionless: dict[str, object] | None = None,
) -> None:
    store.conn.execute(
        "INSERT INTO design_facets ("
        "asset_id, kind, template, run_id, band, substrate, er, h_mm, "
        "f_min_ghz, f_max_ghz, s11_max_db, s11_min_db, s21_min_db, s21_max_db, s21_ripple_db, "
        "feasible, solver, fidelity_tier, status, contract_verified, n_ports, "
        "params_json, dimensionless_json, updated_at"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            asset_id,
            kind,
            template,
            run_id,
            band,
            substrate,
            er,
            h_mm,
            f_min_ghz,
            f_max_ghz,
            s11_max_db,
            s11_min_db,
            s21_min_db,
            s21_max_db,
            s21_ripple_db,
            feasible,
            solver,
            fidelity_tier,
            status,
            contract_verified,
            n_ports,
            json.dumps(params or {}),
            json.dumps(dimensionless or {}),
            _NOW,
        ),
    )


def _add_wf(
    store: Store,
    *,
    asset_id: str,
    f_res_ghz: float | None = None,
    s11_min_db: float | None = None,
    fbw_10db_pct: float | None = None,
    q_loaded: float | None = None,
    s21_min_db: float | None = None,
    s21_ripple_db: float | None = None,
    gd_ripple_ns: float | None = None,
    n_ports: int | None = 2,
    features: dict[str, object] | None = None,
) -> None:
    store.conn.execute(
        "INSERT INTO waveform_features ("
        "asset_id, f_res_ghz, s11_min_db, fbw_10db_pct, q_loaded, "
        "s21_min_db, s21_ripple_db, gd_ripple_ns, n_ports, features_json, updated_at"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            asset_id,
            f_res_ghz,
            s11_min_db,
            fbw_10db_pct,
            q_loaded,
            s21_min_db,
            s21_ripple_db,
            gd_ripple_ns,
            n_ports,
            json.dumps(features or {}, ensure_ascii=False),
            _NOW,
        ),
    )


def test_wave28_pure_stdlib_and_clean_source() -> None:
    drive_re = re.compile(r"\b[A-Za-z]:\\")
    email_re = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
    for mod_name in ("failure_radar.py", "em_manifold.py", "robustness.py"):
        src = (_SRC_DIR / mod_name).read_text(encoding="utf-8")
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] in _STDLIB_NAMES
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                assert (node.module or "").split(".")[0] in _STDLIB_NAMES
        assert "\\\\" not in src
        assert not drive_re.search(src)
        assert not email_re.search(src)


def test_failure_radar_v2_same_file_sibling_wf_and_campaign_backfill(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "radar_v2.sqlite")
    try:
        # Reproduce real hairpin_calib shape: design_point + sibling s_param sharing one file_id.
        _add_asset(
            store,
            file_id="file_hp_1",
            rel_path="hairpin_calib/kgap2_g0500/sparams.csv",
            asset_id="dp_hp_1",
            kind="design_point",
            title="hairpin_calib fail",
            fields={
                "campaign": "hairpin_calib",
                "verdict": "FAIL",
                "recorded": {"f0_ghz": 2.5, "fbw": 0.05},
            },
            ordinal=0,
        )
        _add_facet(
            store,
            asset_id="dp_hp_1",
            kind="design_point",
            template="",
            run_id="",
            feasible=0,
            status="FAIL",
            contract_verified=1,
            params={"gap_mm": 0.5},
        )
        _add_asset(
            store,
            file_id="file_hp_1",
            rel_path="hairpin_calib/kgap2_g0500/sparams.csv",
            asset_id="sp_hp_1",
            kind="s_param",
            title="hairpin_calib sparams",
            ordinal=1,
        )
        _add_wf(
            store,
            asset_id="sp_hp_1",
            f_res_ghz=2.498,
            s11_min_db=-7.63,
            s21_min_db=-68.30,
            gd_ripple_ns=223.19,
            n_ports=2,
        )

        # Sibling waveform resolution via same non-empty run_id (distinct file_ids).
        _add_asset(
            store,
            file_id="file_run_dp",
            rel_path="runs/r99/point.json",
            asset_id="dp_run_99",
            kind="design_point",
            fields={"template": "coupled_line_bpf", "recorded": {"f0_ghz": 5.0}},
        )
        _add_facet(
            store,
            asset_id="dp_run_99",
            kind="design_point",
            template="",
            run_id="run_99",
            feasible=0,
            status="FAIL",
        )
        _add_asset(
            store,
            file_id="file_run_sp",
            rel_path="runs/r99/trace.s2p",
            asset_id="sp_run_99",
            kind="s_param",
        )
        _add_facet(
            store,
            asset_id="sp_run_99",
            kind="s_param",
            template="coupled_line_bpf",
            run_id="run_99",
            feasible=1,
            status="PASS",
        )
        _add_wf(
            store,
            asset_id="sp_run_99",
            f_res_ghz=5.6,
            s11_min_db=-18.0,
            s21_min_db=-1.2,
            gd_ripple_ns=0.1,
        )
        store.conn.commit()

        radar = build_failure_radar(store, allow_fake=False)
        assert radar["derived"] is True
        assert radar["not_a_solver_result"] is True
        assert radar["n_failures_scanned"] == 2
        assert radar["n_wf_resolved_via_sibling"] == 2
        assert radar["n_template_backfilled"] == 2

        hp_arch = next(a for a in radar["archetypes"] if "hairpin_calib" in a["templates"])
        assert hp_arch["symptom_signature"] == [
            "excessive_insertion_loss",
            "high_gd_ripple",
            "poor_return_loss",
        ]
        assert "unspecified_failure" not in hp_arch["symptom_signature"]

        r99_arch = next(a for a in radar["archetypes"] if "coupled_line_bpf" in a["templates"])
        assert r99_arch["symptom_signature"] == ["freq_shift_high"]
    finally:
        store.close()


def test_failure_radar_v2_verdict_record_and_structured_reasons(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "radar_vr.sqlite")
    try:
        # Exact real-DB passivity failure pattern.
        _add_asset(
            store,
            file_id="f_ring",
            rel_path="ring/case1/verdict.json",
            asset_id="dp_ring_1",
            kind="design_point",
            fields={
                "verdict_record": {
                    "template": "ms_ring_patch",
                    "reason": "G3: 无源性 |S|>1.05",
                    "g3_passive_le_1p05": False,
                    "g3_finite": True,
                    "solve_success": True,
                }
            },
        )
        _add_facet(
            store,
            asset_id="dp_ring_1",
            kind="design_point",
            template="",
            run_id="",
            feasible=0,
            status="FAIL",
            contract_verified=1,
        )

        # Structured reasons: isolation, impedance mismatch, mesh fail, timeout, spec margin.
        _add_asset(
            store,
            file_id="f_struct",
            rel_path="div/case2/verdict.json",
            asset_id="dp_div_2",
            kind="design_point",
            fields={
                "template_family": "wilkinson_div",
                "failure_reason": "Poor isolation on port 3; impedance mismatch VSWR high",
                "error": "Mesh generation failed; solver timed out before convergence",
                "spec_violations": ["S21 margin below spec"],
            },
        )
        _add_facet(
            store,
            asset_id="dp_div_2",
            kind="design_point",
            template="",
            feasible=0,
            status="FAIL",
        )

        # Benign text must NOT trigger spurious structured failure symptoms.
        _add_asset(
            store,
            file_id="f_benign",
            rel_path="notes/benign.json",
            asset_id="dp_benign_3",
            kind="design_point",
            text="This design considers port isolation, mesh refinement, impedance tuning, timeout budget, and spec margin.",
        )
        _add_facet(
            store,
            asset_id="dp_benign_3",
            kind="design_point",
            template="patch_ant",
            feasible=0,
            status="INFEASIBLE",
            s11_max_db=-15.0,
            s21_min_db=-1.0,
        )
        store.conn.commit()

        # Template filter must work after backfill from verdict_record.template.
        ring_only = build_failure_radar(store, template="ms_ring_patch")
        assert ring_only["n_failures_scanned"] == 1
        assert ring_only["archetypes"][0]["templates"] == ["ms_ring_patch"]
        assert ring_only["archetypes"][0]["symptom_signature"] == ["passivity_or_contract_fail"]

        all_radar = build_failure_radar(store)
        div_arch = next(a for a in all_radar["archetypes"] if "wilkinson_div" in a["templates"])
        for sym in (
            "poor_isolation",
            "impedance_mismatch",
            "geometry_or_mesh_fail",
            "convergence_or_timeout",
            "spec_margin_fail",
        ):
            assert sym in div_arch["symptom_signature"]

        benign_arch = next(a for a in all_radar["archetypes"] if "patch_ant" in a["templates"])
        assert benign_arch["symptom_signature"] == ["unspecified_failure"]
    finally:
        store.close()


def test_em_manifold_v2_backfill_require_template_and_invariants(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "manifold_v2.sqlite")
    try:
        # 1) Backfill via run_id sibling design_facets
        _add_asset(store, file_id="f_r1_src", rel_path="r1/dp.json", asset_id="r1_dp", kind="design_point")
        _add_facet(store, asset_id="r1_dp", template="siw_filter", run_id="run_a", feasible=1, status="PASS")
        _add_asset(store, file_id="f_r1_sp", rel_path="r1/sp.s2p", asset_id="r1_sp", kind="s_param")
        _add_facet(
            store,
            asset_id="r1_sp",
            kind="s_param",
            template="",
            run_id="run_a",
            er=3.55,
            h_mm=0.508,
            f_min_ghz=27.0,
            f_max_ghz=29.0,
            feasible=1,
            status="PASS",
        )
        _add_wf(
            store,
            asset_id="r1_sp",
            f_res_ghz=28.0,
            fbw_10db_pct=5.0,
            q_loaded=20.0,
            s11_min_db=-20.0,
            s21_min_db=-1.2,
            s21_ripple_db=0.45,
            gd_ripple_ns=0.1,
            features={"transmission_zeros_ghz": [25.5, 30.8], "passband_slope_db_per_ghz": -0.25},
        )

        # 2) Backfill via shared file_id sibling design_facets
        _add_asset(store, file_id="f_shared", rel_path="shared/case.csv", asset_id="sh_dp", kind="design_point", ordinal=0)
        _add_facet(store, asset_id="sh_dp", template="hairpin_bpf", run_id="", feasible=1, status="PASS")
        _add_asset(store, file_id="f_shared", rel_path="shared/case.csv", asset_id="sh_sp", kind="s_param", ordinal=1)
        _add_facet(
            store,
            asset_id="sh_sp",
            kind="s_param",
            template="",
            run_id="",
            er=3.55,
            f_min_ghz=27.0,
            f_max_ghz=29.0,
            feasible=1,
            status="PASS",
        )
        _add_wf(store, asset_id="sh_sp", f_res_ghz=28.0, fbw_10db_pct=4.8, q_loaded=21.0, s11_min_db=-19.0)

        # 3) Backfill via own fields_json verdict_record.template
        _add_asset(
            store,
            file_id="f_fj",
            rel_path="fj/case.json",
            asset_id="fj_dp",
            kind="design_point",
            fields={"verdict_record": {"template": "ms_ring_patch"}},
        )
        _add_facet(
            store,
            asset_id="fj_dp",
            template="",
            run_id="",
            er=3.55,
            f_min_ghz=27.0,
            f_max_ghz=29.0,
            feasible=1,
            status="PASS",
        )
        _add_wf(store, asset_id="fj_dp", f_res_ghz=28.0, fbw_10db_pct=5.1, q_loaded=19.5, s11_min_db=-18.0)

        # 4) Truly orphaned row with no template anywhere
        _add_asset(store, file_id="f_orphan", rel_path="orphan/x.s2p", asset_id="orphan_sp", kind="s_param")
        _add_facet(
            store,
            asset_id="orphan_sp",
            kind="s_param",
            template="",
            run_id="",
            er=3.55,
            f_min_ghz=27.0,
            f_max_ghz=29.0,
            feasible=1,
            status="PASS",
        )
        _add_wf(store, asset_id="orphan_sp", f_res_ghz=28.0, fbw_10db_pct=5.0, q_loaded=20.0, s11_min_db=-20.0)
        store.conn.commit()

        assert len(MANIFOLD_DIMS) == 9
        res_all = search_em_manifold(
            store,
            target_features={"er": 3.55, "fbw_10db_pct": 5.0, "q_loaded": 20.0, "s11_min_db": -20.0},
            exclude_template="ms_ring_patch",
            require_template=False,
        )
        assert res_all["derived"] is True
        assert res_all["not_a_solver_result"] is True
        assert res_all["n_template_backfilled"] >= 3
        by_id = {a["asset_id"]: a for a in res_all["analogs"]}
        # Backfilled ms_ring_patch excluded by exclude_template!
        assert "fj_dp" not in by_id
        assert by_id["r1_sp"]["template"] == "siw_filter"
        assert by_id["sh_sp"]["template"] == "hairpin_bpf"
        assert "orphan_sp" in by_id

        inv = by_id["r1_sp"]["shape_invariants"]
        assert inv["derived"] is True
        assert math.isclose(inv["q_bw_product"], 20.0 * 0.05, rel_tol=1e-5)
        assert inv["passband_flatness_db"] == 0.45
        assert inv["tz_count"] == 2
        assert inv["passband_slope_db_per_ghz"] == -0.25

        res_req = search_em_manifold(
            store,
            target_features={"er": 3.55, "fbw_10db_pct": 5.0, "q_loaded": 20.0, "s11_min_db": -20.0},
            exclude_template="ms_ring_patch",
            require_template=True,
        )
        req_ids = [a["asset_id"] for a in res_req["analogs"]]
        assert "orphan_sp" not in req_ids
        assert "r1_sp" in req_ids
        assert "sh_sp" in req_ids
    finally:
        store.close()


def test_robustness_atlas_plateau_vs_cliff_fake_filter_and_edges(tmp_path: Path) -> None:
    empty_store = Store.open(tmp_path / "empty_rob.sqlite")
    try:
        empty = compute_robustness_atlas(empty_store, template="hairpin_bpf")
        assert empty["derived"] is True
        assert empty["not_a_solver_result"] is True
        assert empty["n_total_template_evals"] == 0
        assert empty["designs"] == []
        assert "Monte Carlo" in empty["warning"]
    finally:
        empty_store.close()

    store = Store.open(tmp_path / "rob.sqlite")
    try:
        # Plateau cluster around w=2.0, g=0.40: all neighbors feasible, tiny S11 variation.
        plateau_pts = [
            ("plat_c", 2.00, 0.400, -22.0, 1, "hfss"),
            ("plat_1", 2.04, 0.410, -21.8, 1, "hfss"),
            ("plat_2", 1.96, 0.390, -22.2, 1, "hfss"),
            ("plat_3", 2.06, 0.415, -21.9, 1, "hfss"),
        ]
        # Cliff cluster around w=4.0, g=0.80: nearby points fail with sharp S11 jumps.
        cliff_pts = [
            ("cliff_c", 4.00, 0.800, -20.0, 1, "hfss"),
            ("cliff_1", 4.08, 0.820, -6.0, 0, "hfss"),
            ("cliff_2", 3.92, 0.780, -5.5, 0, "hfss"),
            ("cliff_3", 4.10, 0.825, -14.0, 1, "hfss"),
        ]
        # Isolated feasible point far from both clusters (knn_fallback with >= 2 global neighbors).
        # Fake points near cliff that would distort results if allow_fake=True.
        fake_pts = [
            ("fake_1", 4.01, 0.802, -20.1, 1, "fake"),
            ("fake_2", 3.99, 0.798, -19.9, 1, "fake"),
            ("fake_3", 4.02, 0.804, -20.0, 1, "fake"),
        ]
        for aid, w, g, s11, feas, tier in plateau_pts + cliff_pts + fake_pts:
            _add_asset(store, file_id=f"f_{aid}", rel_path=f"runs/{aid}.json", asset_id=aid, kind="eval_point")
            _add_facet(
                store,
                asset_id=aid,
                kind="eval_point",
                template="hairpin_bpf",
                s11_max_db=s11,
                feasible=feas,
                fidelity_tier=tier,
                solver=tier,
                status="PASS" if feas else "FAIL",
                params={"w_mm": w, "g_mm": g},
            )
        store.conn.commit()

        atlas = compute_robustness_atlas(
            store,
            template="HAIRPIN_BPF",
            metric="s11_max_db",
            radius_pct=0.08,
            top_k=10,
            allow_fake=False,
        )
        assert atlas["derived"] is True
        assert atlas["not_a_solver_result"] is True
        assert atlas["derived_method"]
        assert "Monte Carlo" in atlas["warning"]
        assert atlas["n_total_template_evals"] == 8  # fake excluded
        assert atlas["n_feasible_candidates"] == 6

        by_id = {d["asset_id"]: d for d in atlas["designs"]}
        plat = by_id["plat_c"]
        cliff = by_id["cliff_c"]

        assert plat["neighbor_mode"] == "radius"
        assert plat["robustness_tier"] == "plateau"
        assert plat["local_feasible_rate"] == 1.0
        assert plat["flatness_score"] >= 0.70
        assert plat["safe_window"]["w_mm"][0] <= 1.96
        assert plat["safe_window"]["w_mm"][1] >= 2.06
        assert len(plat["neighbor_citations"]) == 3
        assert plat["neighbor_citations"][0]["rel_path"].startswith("runs/")

        assert cliff["neighbor_mode"] == "radius"
        assert cliff["robustness_tier"] == "cliff"
        assert cliff["local_feasible_rate"] < 0.5
        assert cliff["flatness_score"] < 0.40
        assert cliff["empirical_grad_norm"] > plat["empirical_grad_norm"]
        assert plat["flatness_score"] > cliff["flatness_score"]
        assert atlas["designs"][0]["robustness_tier"] == "plateau"

        # Fake rows included when allow_fake=True
        atlas_all = compute_robustness_atlas(store, template="hairpin_bpf", allow_fake=True)
        assert atlas_all["n_total_template_evals"] == 11

        # Insufficient neighbors test (single evaluation in its own template)
        _add_asset(store, file_id="f_solo", rel_path="runs/solo.json", asset_id="solo_1", kind="eval_point")
        _add_facet(
            store,
            asset_id="solo_1",
            kind="eval_point",
            template="solo_tpl",
            s11_max_db=-18.0,
            feasible=1,
            status="PASS",
            params={"w_mm": 1.5},
        )
        store.conn.commit()
        solo = compute_robustness_atlas(store, template="solo_tpl")
        assert solo["n_feasible_candidates"] == 1
        assert solo["designs"][0]["robustness_tier"] == "insufficient_neighbors"
        assert solo["designs"][0]["flatness_score"] is None
        assert solo["tier_counts"]["insufficient_neighbors"] == 1
    finally:
        store.close()
