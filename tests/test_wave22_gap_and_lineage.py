from __future__ import annotations

import math
import sys
from pathlib import Path

from design_kb.contracts import AssetDraft
from design_kb.knowledge_gap import analyze_knowledge_gaps
from design_kb.lineage import build_design_lineage, what_if_preview
from design_kb.store import Store


def _open_seeded_store(tmp_path: Path, name: str, drafts: list[AssetDraft]) -> Store:
    store = Store.open(tmp_path / f"{name}.sqlite3")
    if drafts:
        store.replace_assets("f1", drafts, content_sha256=name, connector_id="test", connector_version="1")
        store.commit()
    return store


def _facet_draft(
    locator: str,
    *,
    kind: str = "eval_point",
    template: str = "wilkinson_power_divider",
    run_id: str = "run_a",
    band: str = "2.3-2.5",
    substrate: str = "ro4350b",
    solver: str = "hfss",
    fidelity_tier: str = "hfss",
    real_solver: bool = True,
    verdict: str = "PASS",
    status: str = "",
    cost: float | None = 0.5,
    s11_max_db: float | None = -18.0,
    s21_min_db: float | None = -3.3,
    params: dict[str, float] | None = None,
) -> AssetDraft:
    fields: dict[str, object] = {
        "template_family": template,
        "run_id": run_id,
        "band": band,
        "substrate": substrate,
        "solver": solver,
        "fidelity_tier": fidelity_tier,
        "real_solver": real_solver,
        "verdict": verdict,
        "status": status or verdict,
        "metrics": {},
        "params": params or {},
    }
    if cost is not None:
        fields["cost"] = cost
    metrics = fields["metrics"]
    assert isinstance(metrics, dict)
    if s11_max_db is not None:
        metrics["s11_db_max_in_band"] = s11_max_db
    if s21_min_db is not None:
        metrics["s21_db_min_in_band"] = s21_min_db
    return AssetDraft(
        kind=kind,
        title=f"{template} {locator}",
        locator=locator,
        text=f"{template} design point {locator}",
        fields=fields,
    )


def test_knowledge_gaps_counts_fake_exclusion_and_types(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setitem(sys.modules, "numpy", None)
    drafts: list[AssetDraft] = []

    # Cell 1: openEMS only -> cross_fidelity_gap + sparse_cell (3 < 5)
    for i, w in enumerate((1.0, 1.1, 2.0)):  # void [1.1, 2.0] / 1.0 = 0.90 >= 0.35
        drafts.append(
            _facet_draft(
                f"o{i}",
                template="wilkinson_power_divider",
                run_id="r_open",
                band="2.4-2.5",
                substrate="fr4",
                solver="openems",
                fidelity_tier="openems",
                params={"w_mm": w},
            )
        )

    # Cell 2: fake rows excluded by default
    for i in range(4):
        drafts.append(
            _facet_draft(
                f"fake{i}",
                template="wilkinson_power_divider",
                run_id="r_fake",
                band="2.4-2.5",
                substrate="fr4",
                solver="hfss",
                fidelity_tier="fake",
                real_solver=False,
                params={"w_mm": 1.5 + 0.1 * i},
            )
        )

    # Cell 3: covered (5 real facets incl. measured anchor)
    for i in range(4):
        drafts.append(
            _facet_draft(
                f"h{i}",
                template="wilkinson_power_divider",
                run_id="r_hfss",
                band="5.1-5.9",
                substrate="ro4350b",
                solver="hfss",
                fidelity_tier="hfss",
                params={"l_mm": 10.0 + 0.2 * i},
            )
        )
    drafts.append(
        _facet_draft(
            "m0",
            template="wilkinson_power_divider",
            run_id="r_meas",
            band="5.1-5.9",
            substrate="ro4350b",
            solver="vna",
            fidelity_tier="measured",
            params={"l_mm": 10.5},
        )
    )

    store = _open_seeded_store(tmp_path, "gaps", drafts)
    try:
        res = analyze_knowledge_gaps(store, template="wilkinson", sparse_threshold=5, top_recommendations=5)
        assert res["derived"] is True
        assert res["not_a_solver_result"] is True
        assert res["n_real_facets"] == 8
        assert res["n_excluded_fake"] == 4
        assert set(res["bands"]) == {"2.4-2.5", "5.1-5.9"}
        assert set(res["substrates"]) == {"fr4", "ro4350b"}

        by_key = {(c["band"], c["substrate"]): c for c in res["coverage_matrix"]}
        fr4_cell = by_key[("2.4-2.5", "fr4")]
        assert fr4_cell["total_real"] == 3
        assert fr4_cell["openems_count"] == 3
        assert fr4_cell["high_fidelity_count"] == 0
        assert fr4_cell["coverage_status"] == "uncalibrated_low_fidelity"

        ro_cell = by_key[("5.1-5.9", "ro4350b")]
        assert ro_cell["total_real"] == 5
        assert ro_cell["high_fidelity_count"] == 5
        assert ro_cell["measured_count"] == 1
        assert ro_cell["coverage_status"] == "covered"

        gap_types = {g["gap_type"] for g in res["gaps"]}
        assert gap_types == {"cross_fidelity_gap", "sparse_cell", "parameter_void"}

        voids = [g for g in res["gaps"] if g["gap_type"] == "parameter_void"]
        assert any(g["param"] == "w_mm" and g["gap_ratio"] >= 0.89 for g in voids)
        assert all(g["asset_ids"] for g in res["gaps"])

        recs = res["recommended_anchors"]
        assert 1 <= len(recs) <= 5
        scores = [r["info_value_score"] for r in recs]
        assert scores == sorted(scores, reverse=True)
        assert recs[0]["gap_type"] == "cross_fidelity_gap"
        assert recs[0]["target_band"] == "2.4-2.5"
        assert recs[0]["target_substrate"] == "fr4"
        assert recs[0]["asset_ids"]

        # Including fake rows lifts the excluded count to 0 and changes cell totals.
        res_fake = analyze_knowledge_gaps(store, template="wilkinson", allow_fake=True, sparse_threshold=5)
        assert res_fake["n_excluded_fake"] == 0
        assert res_fake["n_real_facets"] == 12
    finally:
        store.close()


def test_design_lineage_chronological_stages_deltas_and_filters(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setitem(sys.modules, "numpy", None)
    drafts = [
        _facet_draft(
            "p_coarse",
            kind="eval_point",
            template="branchline_coupler",
            run_id="r1",
            solver="openems",
            fidelity_tier="openems",
            cost=1.20,
            s11_max_db=-12.0,
            s21_min_db=-4.2,
            params={"w": 1.0},
        ),
        _facet_draft(
            "p_fail",
            kind="eval_point",
            template="branchline_coupler",
            run_id="r1",
            solver="hfss",
            fidelity_tier="hfss",
            verdict="FAIL",
            status="failed",
            cost=2.50,
            s11_max_db=-6.0,
            s21_min_db=-5.5,
            params={"w": 1.8},
        ),
        _facet_draft(
            "p_fine",
            kind="eval_point",
            template="branchline_coupler",
            run_id="r1",
            solver="hfss",
            fidelity_tier="hfss",
            verdict="PASS",
            cost=0.40,
            s11_max_db=-22.0,
            s21_min_db=-3.1,
            params={"w": 1.3},
        ),
        _facet_draft(
            "p_meas",
            kind="s_param",
            template="branchline_coupler",
            run_id="r2",
            solver="vna",
            fidelity_tier="measured",
            verdict="PASS",
            cost=0.35,
            s11_max_db=-20.5,
            s21_min_db=-3.3,
            params={"w": 1.3},
        ),
        _facet_draft(
            "p_ver",
            kind="verified_design",
            template="branchline_coupler",
            run_id="r2",
            solver="hfss",
            fidelity_tier="hfss",
            verdict="PASS",
            cost=0.30,
            s11_max_db=-24.0,
            s21_min_db=-3.0,
            params={"w": 1.3},
        ),
        _facet_draft(
            "p_fake",
            kind="eval_point",
            template="branchline_coupler",
            run_id="r1",
            solver="fake",
            fidelity_tier="fake",
            real_solver=False,
            cost=0.01,
        ),
    ]
    store = _open_seeded_store(tmp_path, "lineage", drafts)
    try:
        # Assign deterministic ascending timestamps so ordering is strictly verified.
        ids = {
            row["locator"]: row["asset_id"]
            for row in store.conn.execute("SELECT asset_id, locator FROM assets").fetchall()
        }
        stamps = {
            "p_coarse": "2026-01-01T10:00:00+00:00",
            "p_fail": "2026-01-02T10:00:00+00:00",
            "p_fine": "2026-01-03T10:00:00+00:00",
            "p_meas": "2026-01-04T10:00:00+00:00",
            "p_ver": "2026-01-05T10:00:00+00:00",
            "p_fake": "2026-01-06T10:00:00+00:00",
        }
        for loc, ts in stamps.items():
            store.conn.execute("UPDATE assets SET created_at = ? WHERE asset_id = ?", (ts, ids[loc]))

        note_id = store.add_note(
            "Use w=1.3 mm for branchline coupler matching",
            [(ids["p_fine"], "branchline_coupler")],
            scope_template="branchline_coupler",
            valid_at="2026-01-03T12:00:00+00:00",
        )
        receipt_id = store.record_outcome_receipt(
            ids["p_fine"],
            ids["p_ver"],
            "validated",
            run_id="r2",
            notes="Verified in follow-up HFSS check",
        )
        store.conn.execute(
            "UPDATE outcome_receipts SET created_at = ? WHERE receipt_id = ?",
            ("2026-01-05T12:00:00+00:00", receipt_id),
        )
        store.commit()

        # Prefix/family normalized template matching ("branch-line" matches "branchline_coupler").
        res = build_design_lineage(store, "branch-line", limit=60)
        assert res["derived"] is True
        assert res["not_a_solver_result"] is True
        assert res["n_total"] == 7
        assert res["truncated"] is False

        stages = [m["stage"] for m in res["milestones"]]
        assert stages == ["coarse_sim", "failure", "fine_sim", "note", "measurement", "verified", "receipt"]
        assert res["milestones"][3]["asset_id"] == note_id
        assert res["milestones"][-1]["receipt_id"] == receipt_id

        # Step-over-step numeric deltas between consecutive milestones.
        assert res["milestones"][0]["delta_s11_db"] is None
        assert math.isclose(res["milestones"][1]["delta_s11_db"], 6.0, abs_tol=1e-6)
        assert math.isclose(res["milestones"][1]["delta_cost"], 1.3, abs_tol=1e-6)
        assert math.isclose(res["milestones"][2]["delta_s11_db"], -16.0, abs_tol=1e-6)
        assert math.isclose(res["milestones"][2]["delta_s21_db"], 2.4, abs_tol=1e-6)
        assert math.isclose(res["milestones"][2]["delta_cost"], -2.1, abs_tol=1e-6)
        # Note carries no metrics; measurement compares against fine_sim.
        assert res["milestones"][3]["delta_s11_db"] is None
        assert math.isclose(res["milestones"][4]["delta_s11_db"], 1.5, abs_tol=1e-6)

        # Truncation keeps earliest + latest milestones.
        trunc = build_design_lineage(store, "branchline", limit=4)
        assert trunc["n_total"] == 7
        assert trunc["truncated"] is True
        assert len(trunc["milestones"]) == 4
        assert trunc["milestones"][0]["stage"] == "coarse_sim"
        assert trunc["milestones"][-1]["stage"] == "receipt"

        # run_id filter isolates r1 points (plus r1-evidenced note).
        r1 = build_design_lineage(store, "branchline", run_id="r1")
        assert {m["stage"] for m in r1["milestones"]} == {"coarse_sim", "failure", "fine_sim", "note"}

        # Empty template gracefully returns empty milestones.
        empty = build_design_lineage(store, "nonexistent_topology")
        assert empty["milestones"] == []
        assert empty["n_total"] == 0
        assert empty["truncated"] is False
        assert empty["derived"] is True
    finally:
        store.close()


def test_what_if_preview_matches_analytical_jacobian_and_empty_case(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setitem(sys.modules, "numpy", None)
    # Synthetic linear within-run sweep:
    #   cost = 1.0 + 2.0 * (w - 1.0) - 0.5 * (l - 10.0)
    #   s11_max_db = -20.0 - 4.0 * (w - 1.0) + 1.0 * (l - 10.0)
    #   s21_min_db = -3.0 - 0.2 * (w - 1.0)
    drafts: list[AssetDraft] = []
    idx = 0
    for w in (1.0, 1.5, 2.0):
        for l_val in (10.0, 11.0, 12.0):
            cost = 1.0 + 2.0 * (w - 1.0) - 0.5 * (l_val - 10.0)
            s11 = -20.0 - 4.0 * (w - 1.0) + 1.0 * (l_val - 10.0)
            s21 = -3.0 - 0.2 * (w - 1.0)
            drafts.append(
                _facet_draft(
                    f"j{idx}",
                    template="patch_antenna",
                    run_id="r_sweep",
                    solver="hfss",
                    fidelity_tier="hfss",
                    cost=cost,
                    s11_max_db=s11,
                    s21_min_db=s21,
                    params={"w": w, "l": l_val},
                )
            )
            idx += 1

    store = _open_seeded_store(tmp_path, "whatif", drafts)
    try:
        preview = what_if_preview(
            store,
            "patch_antenna",
            base_params={"w": 1.0, "l": 10.0},
            deltas={"w": 0.25, "l": 0.5},
        )
        assert preview["derived"] is True
        assert preview["not_a_solver_result"] is True
        assert math.isclose(preview["predicted_metric_deltas"]["cost"], 2.0 * 0.25 - 0.5 * 0.5, abs_tol=1e-4)
        assert math.isclose(preview["predicted_metric_deltas"]["s11_max_db"], -4.0 * 0.25 + 1.0 * 0.5, abs_tol=1e-4)
        assert math.isclose(preview["predicted_metric_deltas"]["s21_min_db"], -0.2 * 0.25, abs_tol=1e-4)
        assert math.isclose(preview["projected_metrics"]["cost"], 1.25, abs_tol=1e-3)
        assert preview["neighbor_anchors"]
        assert len(preview["neighbor_anchors"]) <= 3
        assert all(nb["asset_id"] and nb["params"] and nb["metrics"] for nb in preview["neighbor_anchors"])
        assert preview["asset_ids"]
        assert preview["uncertainty_note"]

        # Graceful empty case when template has no within-run Jacobian pairs.
        empty = what_if_preview(
            store,
            "unknown_filter",
            base_params={"w": 1.0},
            deltas={"w": 0.2},
        )
        assert empty["derived"] is True
        assert empty["not_a_solver_result"] is True
        assert empty["predicted_metric_deltas"] == {}
        assert empty["projected_metrics"] == {}
        assert empty["reason"]
    finally:
        store.close()
