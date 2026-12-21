from __future__ import annotations

import math
import random
import sys
from pathlib import Path

from design_kb.acceleration import (
    _cholesky_lower,
    _invert_spd,
    _jacobi_eigen,
    _mahalanobis_distance,
    _regularized_covariance,
    build_acceleration_plan,
    score_candidate_ood,
)
from design_kb.contracts import AssetDraft
from design_kb.jacobian import build_empirical_jacobian
from design_kb.prior_export import build_prior_spec
from design_kb.store import Store
from design_kb.worked_case import build_worked_case


def _store_with_drafts(tmp_path: Path, name: str, drafts: list[AssetDraft]) -> Store:
    store = Store.open(tmp_path / f"{name}.sqlite3")
    store.replace_assets("f1", drafts, content_sha256=name, connector_id="test", connector_version="1")
    store.commit()
    return store


def test_mahalanobis_valley_volume_reduction_and_ood_detection(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setitem(sys.modules, "numpy", None)
    rng = random.Random(2026)
    pts: list[tuple[float, float]] = []
    drafts: list[AssetDraft] = []
    for i in range(120):
        x1 = rng.gauss(5.0, 2.0)
        x2 = 0.9 * x1 + rng.gauss(0.0, 0.15)
        pts.append((x1, x2))
        drafts.append(
            AssetDraft(
                kind="eval_point",
                title=f"valley {i}",
                locator=f"v{i}",
                text="correlated valley point",
                fields={
                    "run_id": f"r{i % 4}",
                    "template_family": "wilkinson_power_divider",
                    "band_ghz": [2.3, 2.5],
                    "substrate": "ro4350b",
                    "verdict": "PASS",
                    "fidelity_tier": "hfss",
                    "real_solver": True,
                    "cost": round(0.1 + 0.05 * abs(x2 - 0.9 * x1), 5),
                    "metrics": {"s11_db_max_in_band": -20.0},
                    "params": {"x1": x1, "x2": x2},
                },
            )
        )
    store = _store_with_drafts(tmp_path, "valley", drafts)
    try:
        # Use max_basins=1? No, check default clustering AND also direct helper for full valley.
        plan = build_acceleration_plan(store, "wilkinson_power_divider", band="2.3-2.5")
        assert plan["correlated_basins"], "expected correlated basin models"
        assert plan["mixture_prior"] is not None
        assert math.isclose(sum(plan["mixture_prior"]["weights"]), 1.0, abs_tol=1e-4)
        assert set(plan["mixture_prior"]["valid_for"]) >= {"WS-CMA-ES", "TuRBO", "PriorBand"}

        # Verify pure-Python covariance, Cholesky, PCA, volume reduction > 3x, >= 90% retention.
        mu, _stds, cov = _regularized_covariance(pts, shrinkage=0.15, ridge=1e-6)
        chol = _cholesky_lower(cov)
        for i in range(2):
            for j in range(2):
                rebuilt = sum(chol[i][k] * chol[j][k] for k in range(2))
                assert math.isclose(rebuilt, cov[i][j], abs_tol=1e-6)
        _evals, pca_axes, evr = _jacobi_eigen(cov)
        assert evr[0] > 0.90
        assert math.isclose(sum(evr), 1.0, abs_tol=1e-6)
        assert math.isclose(sum(x * x for x in pca_axes[0]), 1.0, abs_tol=1e-6)

        # Build a single-basin plan dict to verify exact >3x volume reduction and OOD corner catch.
        from design_kb.acceleration import _build_correlated_basin

        member_rows = [{"asset_id": f"a{i}", "params": {"x1": x1, "x2": x2}} for i, (x1, x2) in enumerate(pts)]
        cb = _build_correlated_basin("B_all", member_rows)
        assert cb is not None
        assert cb["volume_ratio_vs_box"] is not None
        assert cb["volume_ratio_vs_box"] < (1.0 / 3.0), f"expected >3x cut, got {cb['volume_ratio_vs_box']}"
        assert cb["spearman_pairs"] and cb["spearman_pairs"][0]["spearman_rho"] > 0.9

        cov_inv = _invert_spd(cb["cov"])
        retained = sum(
            1 for p in pts if _mahalanobis_distance(p, cb["mean"], cov_inv) <= cb["mahalanobis_p95"]
        )
        assert retained / len(pts) >= 0.90

        single_plan = {
            "parameter_ranges": {
                "x1": {"min": min(p[0] for p in pts), "max": max(p[0] for p in pts)},
                "x2": {"min": min(p[1] for p in pts), "max": max(p[1] for p in pts)},
            },
            "correlated_basins": [cb],
        }
        # Interior valley point: accepted.
        good_pt = {"x1": mu[0], "x2": 0.9 * mu[0]}
        res_good = score_candidate_ood(single_plan, good_pt)
        assert res_good["ood"] is False
        assert res_good["box_violations"] == []

        # Diagonal infeasible corner: inside axis-aligned box, caught by Mahalanobis!
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        corner = {"x1": min(xs) + 0.05 * (max(xs) - min(xs)), "x2": max(ys) - 0.05 * (max(ys) - min(ys))}
        res_corner = score_candidate_ood(single_plan, corner)
        assert res_corner["box_violations"] == []
        assert res_corner["ood"] is True
        assert res_corner["mahalanobis_min"] is not None and res_corner["threshold"] is not None
        assert res_corner["mahalanobis_min"] > res_corner["threshold"]

        # Outside box violation is also reported.
        out_box = {"x1": max(xs) + 5.0, "x2": mu[1]}
        res_box = score_candidate_ood(single_plan, out_box)
        assert res_box["ood"] is True
        assert any("x1" in msg for msg in res_box["box_violations"])

        # Confirm real clustered plan also exposes valid OOD scoring without numpy.
        real_ood = score_candidate_ood(plan, corner)
        assert real_ood["derived"] is True
        assert real_ood["ood"] is True
    finally:
        store.close()


def test_empirical_jacobian_recovers_fd_and_ridge_slopes_without_cross_run_leakage(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setitem(sys.modules, "numpy", None)
    drafts: list[AssetDraft] = []

    # Run 1: single-param FD perturbations around (x1=2.0, x2=1.0), exact linear model:
    #   cost = 2.5 * x1 - 1.2 * x2 + 0.5
    #   s11_max_db = -10.0 - 3.0 * x1 + 0.5 * x2
    #   f_res_ghz = 5.0 - 0.4 * x1 + 0.1 * x2
    def _pt(run_id: str, loc: str, x1: float, x2: float, *, offset: float = 0.0, **extra) -> AssetDraft:
        return AssetDraft(
            kind="eval_point",
            title=f"{run_id}:{loc}",
            locator=f"{run_id}:{loc}",
            text="eval",
            fields={
                "run_id": run_id,
                "template_family": "branchline_coupler",
                "solver": "hfss",
                "fidelity_tier": "hfss",
                "real_solver": True,
                "verdict": "PASS",
                "cost": offset + 2.5 * x1 - 1.2 * x2 + 0.5,
                "metrics": {
                    "s11_db_max_in_band": offset - 10.0 - 3.0 * x1 + 0.5 * x2,
                    "s21_db_min_in_band": -3.2 + 0.02 * x1,
                    "f_res_ghz": 5.0 - 0.4 * x1 + 0.1 * x2,
                },
                "params": {"x1": x1, "x2": x2},
                **extra,
            },
        )

    # Single-param FD pairs in r_fd (both x1 and x2 isolated).
    for idx, (x1, x2) in enumerate([(2.0, 1.0), (2.2, 1.0), (2.4, 1.0), (2.0, 1.2), (2.0, 1.4)]):
        drafts.append(_pt("r_fd", f"p{idx}", x1, x2))

    # Multi-param run r_ridge with HUGE cross-run offset (+500) to prove no cross-run spurious slope!
    rng = random.Random(7)
    for idx in range(12):
        x1 = 10.0 + rng.uniform(-1.5, 1.5)
        x2 = 3.0 + rng.uniform(-0.8, 0.8)
        drafts.append(_pt("r_ridge", f"p{idx}", x1, x2, offset=500.0))

    # Unverified and fake points with wild wrong sign — must be excluded by default.
    drafts.append(
        AssetDraft(
            kind="eval_point",
            title="bad contract",
            locator="bad_c",
            text="bad",
            fields={
                "run_id": "r_fd",
                "template_family": "branchline_coupler",
                "solver": "hfss",
                "fidelity_tier": "hfss",
                "cost": -9999.0,
                "contract_audit": {"physics_verified": False},
                "params": {"x1": 2.1, "x2": 1.0},
            },
        )
    )
    drafts.append(
        AssetDraft(
            kind="eval_point",
            title="fake pt",
            locator="bad_f",
            text="fake",
            fields={
                "run_id": "r_fd",
                "template_family": "branchline_coupler",
                "solver": "fake",
                "fidelity_tier": "fake",
                "real_solver": False,
                "cost": 9999.0,
                "params": {"x1": 2.3, "x2": 1.0},
            },
        )
    )

    store = _store_with_drafts(tmp_path, "jac", drafts)
    try:
        # Family match ("branchline" matches "branchline_coupler").
        jac = build_empirical_jacobian(store, "branchline")
        assert jac["schema"] == "dkb.jacobian.v1"
        assert jac["derived"] is True and jac["not_a_solver_result"] is True
        assert jac["n_groups"] == 2

        lookup = {(e["metric"], e["param"]): e for e in jac["entries"]}
        e_cx1 = lookup[("cost", "x1")]
        e_cx2 = lookup[("cost", "x2")]
        e_s11_x1 = lookup[("s11_max_db", "x1")]
        e_fres_x1 = lookup[("f_res_ghz", "x1")]

        assert math.isclose(e_cx1["median_slope"], 2.5, abs_tol=1e-2)
        assert math.isclose(e_cx2["median_slope"], -1.2, abs_tol=1e-2)
        assert math.isclose(e_s11_x1["median_slope"], -3.0, abs_tol=1e-2)
        assert math.isclose(e_fres_x1["median_slope"], -0.4, abs_tol=1e-2)
        assert e_cx1["sign_consistency"] == 1.0
        assert e_cx2["sign_consistency"] == 1.0
        assert e_cx1["method"] == "mixed"
        assert e_cx1["n_runs"] == 2
        assert 1 <= len(e_cx1["asset_ids"]) <= 10
        assert e_cx1["typical_step_hint"] is not None and e_cx1["typical_step_hint"] > 0

        # Worked-case card includes capped empirical_jacobian and obeys max_chars budget.
        card = build_worked_case(store, "branchline_coupler", max_chars=20_000)
        assert 1 <= len(card["empirical_jacobian"]) <= 6
        tight = build_worked_case(store, "branchline_coupler", max_chars=1200)
        assert tight["budget"]["used_chars"] <= 1200 or tight["empirical_jacobian"] == []
    finally:
        store.close()


def test_negative_transfer_loro_confidence_and_consistent_runs(tmp_path: Path) -> None:
    # Two conflicting disjoint runs -> low prior_confidence & negative_transfer_warning == True.
    disjoint_drafts: list[AssetDraft] = []
    for i in range(4):
        disjoint_drafts.append(
            AssetDraft(
                kind="eval_point",
                title=f"r1_{i}",
                locator=f"r1_{i}",
                text="run 1",
                fields={
                    "run_id": "run_A",
                    "template_family": "patch_antenna",
                    "verdict": "PASS",
                    "fidelity_tier": "hfss",
                    "real_solver": True,
                    "cost": 0.2 + i * 0.01,
                    "params": {"len_mm": 10.0 + i * 0.2, "w_mm": 2.0 + i * 0.05},
                },
            )
        )
        disjoint_drafts.append(
            AssetDraft(
                kind="eval_point",
                title=f"r2_{i}",
                locator=f"r2_{i}",
                text="run 2",
                fields={
                    "run_id": "run_B",
                    "template_family": "patch_antenna",
                    "verdict": "PASS",
                    "fidelity_tier": "hfss",
                    "real_solver": True,
                    "cost": 0.25 + i * 0.01,
                    "params": {"len_mm": 30.0 + i * 0.2, "w_mm": 8.0 + i * 0.05},
                },
            )
        )
    s_bad = _store_with_drafts(tmp_path, "disjoint", disjoint_drafts)
    try:
        plan_bad = build_acceleration_plan(s_bad, "patch_antenna")
        conf = plan_bad["confidence"]
        assert conf["method"] == "leave_one_run_out"
        assert conf["loso_target_retention_rate"] == 0.0
        assert conf["prior_confidence"] < 0.2
        assert conf["negative_transfer_warning"] is True
        assert conf["recommended_prior_weight"] == 0.0
    finally:
        s_bad.close()

    # Four consistent overlapping runs -> high confidence & no negative-transfer warning.
    rng = random.Random(11)
    good_drafts: list[AssetDraft] = []
    for r in range(4):
        for i in range(6):
            good_drafts.append(
                AssetDraft(
                    kind="eval_point",
                    title=f"g{r}_{i}",
                    locator=f"g{r}_{i}",
                    text="consistent",
                    fields={
                        "run_id": f"good_{r}",
                        "template_family": "patch_antenna",
                        "verdict": "PASS",
                        "fidelity_tier": "hfss",
                        "real_solver": True,
                        "cost": 0.1 + i * 0.02,
                        "params": {"len_mm": 15.0 + rng.uniform(-0.4, 0.4), "w_mm": 4.0 + rng.uniform(-0.2, 0.2)},
                    },
                )
            )
    s_good = _store_with_drafts(tmp_path, "consistent", good_drafts)
    try:
        plan_good = build_acceleration_plan(s_good, "patch_antenna")
        conf = plan_good["confidence"]
        assert conf["method"] == "leave_one_run_out"
        assert conf["n_runs"] == 4
        assert conf["loso_target_retention_rate"] >= 0.5
        assert conf["negative_transfer_warning"] is False
        assert conf["prior_confidence"] > 0.4

        # Verify prior_export surfaces additive correlated_basins, mixture_prior, confidence.
        spec = build_prior_spec(s_good, "patch_antenna")
        assert "correlated_basins" in spec and spec["correlated_basins"]
        assert "mixture_prior" in spec and spec["mixture_prior"] is not None
        assert "confidence" in spec and spec["confidence"]["method"] == "leave_one_run_out"
    finally:
        s_good.close()


def test_space_mapping_offset_recovers_openems_to_hfss_shift(tmp_path: Path) -> None:
    drafts: list[AssetDraft] = []
    for i, base_len in enumerate((18.0, 18.2, 18.4, 18.6, 18.8)):
        drafts.append(
            AssetDraft(
                kind="eval_point",
                title=f"openems_{i}",
                locator=f"oe_{i}",
                text="openems",
                fields={
                    "run_id": "r_oe",
                    "template_family": "wilkinson_power_divider",
                    "verdict": "PASS",
                    "fidelity_tier": "openems",
                    "real_solver": True,
                    "cost": 0.3 + i * 0.01,
                    "metrics": {"s11_db_max_in_band": -18.0},
                    "params": {"arm_len_mm": base_len, "w_mm": 1.0},
                },
            )
        )
        drafts.append(
            AssetDraft(
                kind="eval_point",
                title=f"hfss_{i}",
                locator=f"hf_{i}",
                text="hfss",
                fields={
                    "run_id": "r_hf",
                    "template_family": "wilkinson_power_divider",
                    "verdict": "PASS",
                    "fidelity_tier": "hfss",
                    "real_solver": True,
                    "cost": 0.25 + i * 0.01,
                    "metrics": {"s11_db_max_in_band": -20.5},
                    "params": {"arm_len_mm": base_len + 0.4, "w_mm": 1.0},
                },
            )
        )
    store = _store_with_drafts(tmp_path, "sm", drafts)
    try:
        plan = build_acceleration_plan(store, "wilkinson_power_divider")
        offsets = plan["multifidelity_map"]["space_mapping_offsets"]
        assert len(offsets) == 1
        sm = offsets[0]
        assert sm["low_tier"] == "openems"
        assert sm["high_tier"] == "hfss"
        assert sm["derived"] is True
        assert sm["n_low"] == 5 and sm["n_high"] == 5
        assert math.isclose(sm["delta_params_median"]["arm_len_mm"], 0.4, abs_tol=1e-5)
        assert math.isclose(sm["delta_params_median"]["w_mm"], 0.0, abs_tol=1e-5)
        assert math.isclose(sm["delta_metrics_median"]["s11_max_db"], -2.5, abs_tol=1e-5)
    finally:
        store.close()


def test_offline_3d_mahalanobis_ellipsoid_arm(tmp_path: Path, monkeypatch) -> None:
    import importlib.util

    monkeypatch.setitem(sys.modules, "numpy", None)
    bench_path = Path(__file__).resolve().parents[1] / "benchmarks" / "range_prior" / "offline_3d.py"
    spec = importlib.util.spec_from_file_location("offline_3d_test_mod", bench_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    rng = random.Random(123)
    drafts: list[AssetDraft] = []
    for i in range(60):
        arm = rng.uniform(18.5, 22.5)
        ser = 0.25 + 0.045 * (arm - 18.0) + rng.gauss(0.0, 0.01)
        shu = 0.90 + 0.08 * (arm - 18.0) + rng.gauss(0.0, 0.015)
        # Roughly ~35-45% meet -15 dB, leaving plenty of non-target points for anti-leakage fitting.
        s11 = -18.0 if abs(ser - (0.25 + 0.045 * (arm - 18.0))) < 0.005 else -11.0
        cost = 0.2 if s11 <= -15.0 else 1.5
        drafts.append(
            AssetDraft(
                kind="design_run",
                title=f"oe run {i}",
                locator=f"run_{i}",
                text="openems run",
                fields={
                    "run_id": f"r{i}",
                    "template_family": "wilkinson_power_divider",
                    "fidelity_tier": "openems",
                    "channel": "openems",
                    "real_solver": True,
                    "cost": cost,
                    "outcome": {"s11_db_max_in_band": s11},
                    "params": {"arm_len_mm": arm, "series_w_mm": ser, "shunt_w_mm": shu},
                    "bounds": {
                        "arm_len_mm": {"low": 18.0, "high": 23.0},
                        "series_w_mm": {"low": 0.25, "high": 0.45},
                        "shunt_w_mm": {"low": 0.90, "high": 1.30},
                    },
                },
            )
        )
    store = Store.open(tmp_path / "dkb.sqlite3")
    store.replace_assets("f1", drafts, content_sha256="oe", connector_id="test", connector_version="1")
    store.commit()
    store.close()

    report = mod.run_offline_replay(tmp_path, budgets=(10,), seeds=30, k_folds=3)
    wilk = report["templates"][0]
    assert "mahalanobis_ellipsoid" in wilk["arms"]
    b10 = wilk["by_budget"]["10"]
    assert "mahalanobis_ellipsoid" in b10
    ell = b10["mahalanobis_ellipsoid"]
    assert 0.0 < ell["mean_volume_ratio"] < 0.5
    assert ell["target_retention_rate"] is not None
    assert "hit_rate_speedup_vs_cold" in ell
    md = mod.render_markdown(report)
    assert "mahalanobis_ellipsoid" in md
