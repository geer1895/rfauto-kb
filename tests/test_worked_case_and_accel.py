from __future__ import annotations

from pathlib import Path

from design_kb.acceleration import build_acceleration_plan, nearest_eval_lookup
from design_kb.contracts import AssetDraft
from design_kb.store import Store
from design_kb.worked_case import build_worked_case


def _seed_store(tmp_path: Path) -> Store:
    store = Store.open(tmp_path / "lib.sqlite3")
    drafts = [
        AssetDraft(
            kind="design_run",
            title="wilk run 1",
            locator="run1",
            text="pass run",
            fields={
                "run_id": "r1",
                "template_family": "wilkinson_power_divider",
                "band_ghz": [2.3, 2.5],
                "substrate": "rogers4350b",
                "verdict": "PASS",
                "fidelity_tier": "hfss",
                "real_solver": True,
                "cost": 0.3,
                "metrics_recorded": {"s11_db_max_in_band": -24.0, "s21_db_min_in_band": -3.15},
                "params": {"arm_len_mm": 19.0, "w_mm": 1.1},
            },
        ),
        AssetDraft(
            kind="eval_point",
            title="r1 pt 0",
            locator="p0",
            text="start point",
            fields={
                "run_id": "r1",
                "template_family": "wilkinson_power_divider",
                "band_ghz": [2.3, 2.5],
                "substrate": "rogers4350b",
                "verdict": "FAIL",
                "fidelity_tier": "fake",
                "real_solver": False,
                "cost": 3.5,
                "metrics": {"s11_db_max_in_band": -9.0, "s21_db_min_in_band": -4.2},
                "params": {"arm_len_mm": 22.0, "w_mm": 0.8},
            },
        ),
        AssetDraft(
            kind="eval_point",
            title="r1 pt 1",
            locator="p1",
            text="best point",
            fields={
                "run_id": "r1",
                "template_family": "wilkinson_power_divider",
                "band_ghz": [2.3, 2.5],
                "substrate": "rogers4350b",
                "verdict": "PASS",
                "fidelity_tier": "hfss",
                "real_solver": True,
                "cost": 0.25,
                "metrics": {"s11_db_max_in_band": -25.0, "s21_db_min_in_band": -3.1},
                "params": {"arm_len_mm": 18.8, "w_mm": 1.12},
            },
        ),
        AssetDraft(
            kind="eval_point",
            title="r1 alt basin",
            locator="p2",
            text="second basin",
            fields={
                "run_id": "r1",
                "template_family": "wilkinson_power_divider",
                "band_ghz": [2.3, 2.5],
                "substrate": "rogers4350b",
                "verdict": "PASS",
                "fidelity_tier": "fake",
                "real_solver": False,
                "cost": 0.4,
                "metrics": {"s11_db_max_in_band": -21.0, "s21_db_min_in_band": -3.25},
                "params": {"arm_len_mm": 14.0, "w_mm": 2.0},
            },
        ),
        AssetDraft(
            kind="eval_point",
            title="corrupted contract point",
            locator="p_bad_contract",
            text="should be filtered",
            fields={
                "run_id": "r1",
                "template_family": "wilkinson_power_divider",
                "band_ghz": [2.3, 2.5],
                "substrate": "rogers4350b",
                "verdict": "PASS",
                "cost": 0.01,
                "contract_audit": {"physics_verified": False},
                "params": {"arm_len_mm": 99.0, "w_mm": 9.9},
            },
        ),
        AssetDraft(
            kind="rule",
            title="R001 wilkinson arm",
            locator="rule:R001",
            text="quarter-wave arm formula",
            fields={
                "id": "R001",
                "category": "initial_value",
                "description": "Wilkinson arm length estimate",
                "formula": "c / (4 f sqrt(eps_eff))",
                "applicable_models": ["wilkinson_power_divider"],
            },
        ),
        AssetDraft(
            kind="sensitivity_ranking",
            title="sensitivity wilkinson",
            locator="sens:wilk",
            text="elasticity",
            fields={
                "template": "wilkinson",
                "method": "central_fd",
                "target_quantity": "s11_db_max",
                "ranking": [
                    {"param": "arm_len_mm", "elasticity": -2.5},
                    {"param": "w_mm", "elasticity": 0.1},
                ],
            },
        ),
    ]
    ids = store.replace_assets("f1", drafts, content_sha256="h1", connector_id="c", connector_version="1")
    store.add_note(
        "Keep arm near 18.8 mm on rogers4350b.",
        [(ids[2], "best point")],
        scope_template="wilkinson_power_divider",
        scope_band="2.3-2.5",
    )
    store.commit()
    return store


def test_worked_case_builds_cited_card_and_filters_unverified(tmp_path: Path) -> None:
    from design_kb.service import verify_answer_citations

    store = _seed_store(tmp_path)
    try:
        # Default excludes both contract-invalid and fake records.
        card = build_worked_case(store, "wilkinson_power_divider", band="2.3-2.5", max_chars=20_000)
        assert card["derived"] is True and card["not_a_solver_result"] is True
        assert card["best_examples"]
        assert all(ex["cost"] != 0.01 for ex in card["best_examples"])
        assert all(ex.get("fidelity_tier") != "fake" for ex in card["best_examples"])
        assert card["anti_patterns"] == []  # seeded FAIL point is fake
        assert card["rules"] and card["rules"][0]["rule_id"] == "R001"
        assert card["sensitivities"] and card["sensitivities"][0]["param"] == "arm_len_mm"
        assert card["notes"]
        assert card["citations"]
        assert all(c.get("quote") for c in card["citations"])
        ver = verify_answer_citations(store, card["citations"])
        assert ver["failed"] == 0 and ver["verified"] == len(card["citations"])
        assert card["budget"]["trimmed"] is False

        # allow_fake=True surfaces the fake anti-pattern and full trajectory.
        card_fake = build_worked_case(
            store, "wilkinson_power_divider", band="2.3-2.5", allow_fake=True, max_chars=20_000
        )
        assert card_fake["anti_patterns"]
        assert card_fake["tuning_trajectories"]
        assert card_fake["tuning_trajectories"][0]["cost_improvement"] > 3.0
        assert all(ex["cost"] != 0.01 for ex in card_fake["best_examples"])
    finally:
        store.close()


def test_acceleration_plan_and_nearest_eval_lookup(tmp_path: Path) -> None:
    store = _seed_store(tmp_path)
    try:
        # Default excludes fake records.
        plan_real = build_acceleration_plan(store, "wilkinson_power_divider", band="2.3-2.5")
        assert plan_real["derived"] is True and plan_real["not_a_solver_result"] is True
        assert plan_real["good_basis"] == "explicitly_feasible"
        assert "arm_len_mm" in plan_real["parameter_ranges"]
        roles = {h["param"]: h["role"] for h in plan_real["dimension_hints"]}
        assert roles["arm_len_mm"] == "active_tune"
        assert roles["w_mm"] == "freeze_candidate"
        assert plan_real["caution_zones"] == []
        assert plan_real["multifidelity_map"]["n_tiers"] == 1
        assert "correlated_basins" in plan_real
        assert "mixture_prior" in plan_real
        assert "confidence" in plan_real
        assert "space_mapping_offsets" in plan_real["multifidelity_map"]

        # allow_fake=True includes the fake alt basin, failure caution zone, and tier.
        plan = build_acceleration_plan(store, "wilkinson_power_divider", band="2.3-2.5", allow_fake=True)
        assert len(plan["basins"]) >= 2
        assert plan["caution_zones"]
        assert plan["multifidelity_map"]["n_tiers"] >= 2

        nn = nearest_eval_lookup(
            store, "wilkinson_power_divider", {"arm_len_mm": 18.85, "w_mm": 1.11}, k=2
        )
        assert nn["not_a_solver_result"] is True and nn["derived"] is True
        assert nn["neighbors"] and nn["neighbors"][0]["cost"] == 0.25
        assert all(n["fidelity_tier"] != "fake" for n in nn["neighbors"])
        assert "cost" in nn["estimate"]
    finally:
        store.close()


def test_nearest_eval_idw_averages_db_in_linear_power_domain(tmp_path: Path) -> None:
    import math

    store = Store.open(tmp_path / "idw.sqlite3")
    try:
        store.replace_assets(
            "f1",
            [
                AssetDraft(
                    kind="eval_point", title="a", locator="a", text="a",
                    fields={
                        "template_family": "tpl", "fidelity_tier": "hfss", "real_solver": True,
                        "cost": 1.0, "metrics": {"s11_db_max_in_band": -10.0}, "params": {"x": 0.0},
                    },
                ),
                AssetDraft(
                    kind="eval_point", title="b", locator="b", text="b",
                    fields={
                        "template_family": "tpl", "fidelity_tier": "hfss", "real_solver": True,
                        "cost": 2.0, "metrics": {"s11_db_max_in_band": -20.0}, "params": {"x": 2.0},
                    },
                ),
            ],
            content_sha256="h", connector_id="c", connector_version="1",
        )
        store.commit()
        nn = nearest_eval_lookup(store, "tpl", {"x": 1.0}, k=2)
        expected_db = 10.0 * math.log10(0.5 * (10.0 ** -1.0 + 10.0 ** -2.0))
        assert math.isclose(nn["estimate"]["s11_max_db"], expected_db, abs_tol=1e-4)
        assert math.isclose(nn["estimate"]["cost"], 1.5, abs_tol=1e-4)
    finally:
        store.close()


def test_worked_case_skips_flat_cost_runs_for_trajectories(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "flat.sqlite3")
    try:
        drafts = [
            # Flat smoke run with better (0.0) cost — must NOT crowd out improving trajectories.
            AssetDraft(
                kind="eval_point", title="flat 0", locator="f0", text="flat",
                fields={"run_id": "r_flat", "template_family": "wilkinson_power_divider", "cost": 0.0, "params": {"w": 1.0}},
            ),
            AssetDraft(
                kind="eval_point", title="flat 1", locator="f1", text="flat",
                fields={"run_id": "r_flat", "template_family": "wilkinson_power_divider", "cost": 0.0, "params": {"w": 1.1}},
            ),
            # Real improving run with higher minimum cost.
            AssetDraft(
                kind="eval_point", title="imp 0", locator="i0", text="imp",
                fields={"run_id": "r_imp", "template_family": "wilkinson_power_divider", "cost": 5.0, "params": {"w": 0.9}},
            ),
            AssetDraft(
                kind="eval_point", title="imp 1", locator="i1", text="imp",
                fields={"run_id": "r_imp", "template_family": "wilkinson_power_divider", "cost": 0.5, "params": {"w": 1.2}},
            ),
            AssetDraft(
                kind="sensitivity_ranking", title="sens short", locator="s1", text="sens",
                fields={"template": "wilkinson", "ranking": [{"param": "w", "elasticity": 1.5}]},
            ),
        ]
        store.replace_assets("f1", drafts, content_sha256="hf", connector_id="c", connector_version="1")
        store.commit()
        card = build_worked_case(store, "wilkinson_power_divider", max_chars=20_000)
        assert card["sensitivities"] and card["sensitivities"][0]["param"] == "w"
        # Flat run still may appear from best_examples run_ids, so assert the improving run is also surfaced.
        traj_ids = {t["run_id"] for t in card["tuning_trajectories"]}
        assert "r_imp" in traj_ids
    finally:
        store.close()
