"""Tests for Wave 22 failure_radar and em_manifold modules."""

from __future__ import annotations

import ast
import json
import math
import sys
from pathlib import Path

from design_kb.em_manifold import MANIFOLD_DIMS, project_em_point, search_em_manifold
from design_kb.failure_radar import build_failure_radar, check_candidate_risk
from design_kb.store import Store

_NOW = "2026-12-21T00:00:00+00:00"
_STDLIB_NAMES = set(sys.stdlib_module_names)


def _insert_file_asset(
    store: Store,
    *,
    file_id: str,
    rel_path: str,
    asset_id: str,
    kind: str,
    title: str,
    text: str = "",
    tags: list[str] | None = None,
) -> None:
    store.conn.execute(
        "INSERT OR IGNORE INTO roots (id, name, path, added_at) VALUES (?, ?, ?, ?)",
        ("root_1", "synth", "/synth", _NOW),
    )
    store.conn.execute(
        "INSERT OR IGNORE INTO files "
        "(file_id, root_id, rel_path, name, ext, size, mtime_ns, status, scanned_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (file_id, "root_1", rel_path, Path(rel_path).name, ".json", 100, 1, "ok", _NOW),
    )
    store.conn.execute(
        "INSERT OR IGNORE INTO assets "
        "(asset_id, kind, title, text, tags_json, level, method, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (asset_id, kind, title, text, json.dumps(tags or []), 2, "synth", _NOW),
    )
    store.conn.execute(
        "INSERT OR IGNORE INTO file_assets (file_id, asset_id, ordinal) VALUES (?, ?, ?)",
        (file_id, asset_id, 0),
    )


def _insert_facet(
    store: Store,
    *,
    asset_id: str,
    rel_path: str,
    title: str,
    kind: str = "eval_point",
    template: str = "microstrip_bpf",
    band: str = "2.4-2.5",
    substrate: str = "RO4350B",
    er: float | None = 3.48,
    h_mm: float | None = 0.508,
    f_min_ghz: float | None = 2.4,
    f_max_ghz: float | None = 2.5,
    s11_max_db: float | None = None,
    s11_min_db: float | None = None,
    s21_min_db: float | None = None,
    s21_max_db: float | None = None,
    feasible: int | None = 0,
    solver: str = "hfss",
    fidelity_tier: str = "hfss",
    status: str = "FAIL",
    contract_verified: int | None = 1,
    n_ports: int | None = 2,
    params: dict[str, float] | None = None,
    dimensionless: dict[str, object] | None = None,
    wf: dict[str, float | int | None] | None = None,
) -> None:
    _insert_file_asset(
        store,
        file_id=f"f_{asset_id}",
        rel_path=rel_path,
        asset_id=asset_id,
        kind=kind,
        title=title,
    )
    store.conn.execute(
        "INSERT INTO design_facets ("
        "asset_id, kind, template, run_id, band, substrate, er, h_mm, "
        "f_min_ghz, f_max_ghz, s11_max_db, s11_min_db, s21_min_db, s21_max_db, "
        "feasible, solver, fidelity_tier, status, contract_verified, n_ports, "
        "params_json, dimensionless_json, updated_at"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            asset_id,
            kind,
            template,
            "run_1",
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
    if wf is not None:
        store.conn.execute(
            "INSERT INTO waveform_features ("
            "asset_id, f_res_ghz, s11_min_db, fbw_10db_pct, q_loaded, "
            "s21_min_db, gd_ripple_ns, n_ports, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                asset_id,
                wf.get("f_res_ghz"),
                wf.get("s11_min_db"),
                wf.get("fbw_10db_pct"),
                wf.get("q_loaded"),
                wf.get("s21_min_db"),
                wf.get("gd_ripple_ns"),
                wf.get("n_ports", n_ports),
                _NOW,
            ),
        )
    store.conn.commit()


def test_pure_stdlib_imports() -> None:
    src_dir = Path(__file__).resolve().parents[1] / "src" / "design_kb"
    for mod_name in ("failure_radar.py", "em_manifold.py"):
        tree = ast.parse((src_dir / mod_name).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    assert top in _STDLIB_NAMES, f"{mod_name} imports non-stdlib {alias.name}"
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    continue
                top = (node.module or "").split(".")[0]
                assert top in _STDLIB_NAMES, f"{mod_name} imports non-stdlib {node.module}"
                assert top != "rfauto"


def test_failure_radar_empty_db(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "empty.sqlite")
    try:
        res = build_failure_radar(store)
        assert res["derived"] is True
        assert res["not_a_solver_result"] is True
        assert res["n_failures_scanned"] == 0
        assert res["n_archetypes"] == 0
        assert res["archetypes"] == []

        risk = check_candidate_risk(store, template="microstrip_bpf", params={"gap_mm": 0.2})
        assert risk["overall_risk"] == "none"
        assert risk["warnings"] == []
        assert risk["derived"] is True
        assert risk["not_a_solver_result"] is True
    finally:
        store.close()


def test_failure_radar_fake_filter_clustering_rules_and_ranges(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "radar.sqlite")
    try:
        _insert_file_asset(
            store,
            file_id="f_rule_1",
            rel_path="rules/coupling_gap.md",
            asset_id="rule_rl",
            kind="rule",
            title="Return loss and narrow bandwidth tuning",
            text="Increase coupling gap margin to fix poor S11 return loss in microstrip_bpf.",
            tags=["s11", "return_loss", "microstrip_bpf"],
        )
        _insert_file_asset(
            store,
            file_id="f_rule_2",
            rel_path="rules/passivity.md",
            asset_id="rule_pass",
            kind="rule",
            title="Passivity contract audit",
            text="Re-mesh ports when passivity or contract verification fails.",
            tags=["passivity", "contract"],
        )

        # Cluster A (2 real failures): poor_return_loss + narrow_bandwidth
        _insert_facet(
            store,
            asset_id="fail_a1",
            rel_path="runs/fail_a1.json",
            title="BPF fail A1",
            status="INFEASIBLE",
            s11_max_db=-6.5,
            params={"gap_mm": 0.15, "arm_len_mm": 12.0},
            wf={"fbw_10db_pct": 1.1, "f_res_ghz": 2.45, "s11_min_db": -8.0},
        )
        _insert_facet(
            store,
            asset_id="fail_a2",
            rel_path="runs/fail_a2.json",
            title="BPF fail A2",
            status="INFEASIBLE",
            s11_max_db=-5.0,
            params={"gap_mm": 0.25, "arm_len_mm": 12.4},
            wf={"fbw_10db_pct": 1.5, "f_res_ghz": 2.46, "s11_min_db": -7.5},
        )
        # Cluster B (1 real failure): freq_shift_high + high_gd_ripple
        _insert_facet(
            store,
            asset_id="fail_b1",
            rel_path="runs/fail_b1.json",
            title="BPF fail B1",
            status="INFEASIBLE",
            s11_max_db=-15.0,
            s21_min_db=-1.2,
            params={"gap_mm": 0.6, "arm_len_mm": 10.0},
            wf={"f_res_ghz": 2.75, "gd_ripple_ns": 0.9, "fbw_10db_pct": 4.0},
        )
        # Cluster C (1 real failure): passivity_or_contract_fail + solver_error + excessive_insertion_loss
        _insert_facet(
            store,
            asset_id="fail_c1",
            rel_path="runs/fail_c1.json",
            title="Divider fail C1",
            template="wilkinson_divider",
            n_ports=3,
            status="diverged",
            contract_verified=0,
            s21_min_db=-7.5,
            params={"arm_len_mm": 18.0},
        )
        # Cluster D (1 fake failure): should be excluded when allow_fake=False
        _insert_facet(
            store,
            asset_id="fail_fake",
            rel_path="runs/fail_fake.json",
            title="Fake failure",
            fidelity_tier="fake",
            solver="fake",
            status="error",
            contract_verified=0,
            params={"gap_mm": 0.05},
        )
        # Healthy point: must not appear in radar
        _insert_facet(
            store,
            asset_id="pass_ok",
            rel_path="runs/pass_ok.json",
            title="Healthy BPF",
            feasible=1,
            status="PASS",
            s11_max_db=-18.0,
            s21_min_db=-0.8,
            contract_verified=1,
            params={"gap_mm": 0.4},
            wf={"f_res_ghz": 2.45, "fbw_10db_pct": 5.0, "gd_ripple_ns": 0.1},
        )

        radar_real = build_failure_radar(store, allow_fake=False)
        assert radar_real["derived"] is True
        assert radar_real["not_a_solver_result"] is True
        assert radar_real["allow_fake"] is False
        assert radar_real["n_failures_scanned"] == 4
        assert radar_real["n_archetypes"] == 3

        top = radar_real["archetypes"][0]
        assert top["count"] == 2
        assert top["symptom_signature"] == ["narrow_bandwidth", "poor_return_loss"]
        assert top["param_ranges"]["gap_mm"] == {"min": 0.15, "median": 0.2, "max": 0.25, "n": 2}
        assert top["representative_asset_ids"] == ["fail_a1", "fail_a2"]
        assert top["citations"][0]["rel_path"] == "runs/fail_a1.json"
        assert top["citations"][0]["kind"] == "eval_point"
        assert any(r["asset_id"] == "rule_rl" for r in top["linked_rules"])

        divider_arch = next(a for a in radar_real["archetypes"] if "wilkinson_divider" in a["templates"])
        assert divider_arch["symptom_signature"] == [
            "excessive_insertion_loss",
            "passivity_or_contract_fail",
            "solver_error",
        ]
        assert any(r["asset_id"] == "rule_pass" for r in divider_arch["linked_rules"])

        # Fake included
        radar_all = build_failure_radar(store, allow_fake=True)
        assert radar_all["n_failures_scanned"] == 5
        assert radar_all["allow_fake"] is True

        # max_clusters merges rare singletons deterministically via Jaccard
        radar_capped = build_failure_radar(store, max_clusters=2, allow_fake=False)
        assert radar_capped["n_archetypes"] == 2
        assert sum(a["count"] for a in radar_capped["archetypes"]) == 4

        # High-risk candidate matching cluster A symptoms & params
        risk_hi = check_candidate_risk(
            store,
            template="microstrip_bpf",
            params={"gap_mm": 0.20, "arm_len_mm": 12.2},
            waveform_features={"s11_min_db": -6.0, "fbw_10db_pct": 1.2},
        )
        assert risk_hi["derived"] is True
        assert risk_hi["not_a_solver_result"] is True
        assert risk_hi["overall_risk"] == "high"
        assert risk_hi["warnings"][0]["archetype_id"] == top["archetype_id"]
        assert risk_hi["warnings"][0]["matched_params"] == ["arm_len_mm", "gap_mm"]
        assert risk_hi["warnings"][0]["matched_symptoms"] == ["narrow_bandwidth", "poor_return_loss"]
        assert risk_hi["warnings"][0]["citations"]
        assert risk_hi["warnings"][0]["linked_rules"]

        # Healthy unrelated candidate -> none
        risk_none = check_candidate_risk(
            store,
            template="siw_filter",
            params={"via_pitch_mm": 1.1},
            waveform_features={"s11_min_db": -22.0, "s21_min_db": -0.9, "fbw_10db_pct": 6.5, "gd_ripple_ns": 0.08},
        )
        assert risk_none["overall_risk"] == "none"
        assert risk_none["warnings"] == []
    finally:
        store.close()


def test_project_em_point_and_finite_masking() -> None:
    facet = {
        "er": 3.55,
        "h_mm": 0.508,
        "f_min_ghz": 27.0,
        "f_max_ghz": 29.0,
        "n_ports": 2,
        "s21_max_db": -1.1,
        "params_json": json.dumps({"arm_len_mm": 1.42}),
    }
    wf = {
        "f_res_ghz": 28.0,
        "fbw_10db_pct": 4.5,
        "q_loaded": 22.0,
        "gd_ripple_ns": 0.12,
        "s11_min_db": -21.5,
        "s21_min_db": -1.4,
    }
    vec = project_em_point(facet, wf)
    assert set(vec.keys()) == set(MANIFOLD_DIMS)
    lambda_g = 299.792458 / (28.0 * math.sqrt(3.55))
    assert math.isclose(vec["h_over_lambda_g"], 0.508 / lambda_g, rel_tol=1e-5)
    assert math.isclose(vec["theta_elec_rad"], 2.0 * math.pi * (1.42 / lambda_g), rel_tol=1e-5)
    assert math.isclose(vec["gd_ripple_norm"], 0.12 * 28.0, rel_tol=1e-5)
    assert vec["s21_pass_db"] == -1.4

    # Missing/non-finite fields are strictly omitted
    sparse = project_em_point({"er": float("nan"), "h_mm": 0.5, "n_ports": 2}, {"q_loaded": float("inf")})
    assert sparse == {"n_ports": 2.0}
    assert "h_over_lambda_g" not in sparse


def test_search_em_manifold_cross_topology_analogy(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "manifold.sqlite")
    try:
        _insert_file_asset(
            store,
            file_id="f_rule_hp",
            rel_path="rules/hairpin.md",
            asset_id="rule_hp",
            kind="rule",
            title="Hairpin Q factor rule",
            text="Keep hairpin_bpf resonator coupling balanced for target q_loaded.",
            tags=["hairpin_bpf"],
        )

        # Target topology (SIW at 28 GHz) - excluded when exclude_template='siw_bpf'
        _insert_facet(
            store,
            asset_id="siw_target",
            rel_path="runs/siw_target.json",
            title="28 GHz SIW BPF",
            template="siw_bpf",
            band="27-29",
            substrate="RO4003C",
            er=3.55,
            h_mm=0.508,
            f_min_ghz=27.0,
            f_max_ghz=29.0,
            feasible=1,
            status="PASS",
            wf={
                "f_res_ghz": 28.0,
                "fbw_10db_pct": 4.2,
                "q_loaded": 24.0,
                "gd_ripple_ns": 0.10,
                "s11_min_db": -20.0,
                "s21_min_db": -1.3,
            },
        )
        # Close cross-topology analog: microstrip hairpin at 3.5 GHz with matching dimensionless shape!
        _insert_facet(
            store,
            asset_id="hp_close",
            rel_path="runs/hp_close.json",
            title="3.5 GHz Hairpin BPF",
            template="hairpin_bpf",
            band="3.4-3.6",
            substrate="RO4003C",
            er=3.55,
            h_mm=0.813,
            f_min_ghz=3.4,
            f_max_ghz=3.6,
            feasible=1,
            status="PASS",
            params={"arm_len_mm": 11.4},
            wf={
                "f_res_ghz": 3.5,
                "fbw_10db_pct": 4.3,
                "q_loaded": 23.5,
                "gd_ripple_ns": 0.80,  # 0.80 * 3.5 = 2.80 == 0.10 * 28.0!
                "s11_min_db": -19.5,
                "s21_min_db": -1.4,
            },
        )
        # Far analog: broadband coupler
        _insert_facet(
            store,
            asset_id="coupler_far",
            rel_path="runs/coupler_far.json",
            title="Wideband coupler",
            template="branchline_coupler",
            band="2.0-3.0",
            er=9.8,
            h_mm=1.27,
            f_min_ghz=2.0,
            f_max_ghz=3.0,
            n_ports=4,
            feasible=1,
            status="PASS",
            wf={
                "f_res_ghz": 2.5,
                "fbw_10db_pct": 35.0,
                "q_loaded": 2.8,
                "gd_ripple_ns": 3.2,
                "s11_min_db": -11.0,
                "s21_min_db": -3.5,
            },
        )
        # Sparse candidate with only 1 shared dimension (must be rejected when min_shared_dims=2)
        _insert_facet(
            store,
            asset_id="sparse_only_er",
            rel_path="runs/sparse_only_er.json",
            title="Sparse record",
            template="stub_filter",
            er=3.55,
            h_mm=None,
            f_min_ghz=None,
            f_max_ghz=None,
            n_ports=None,
            feasible=1,
            status="PASS",
            wf=None,
        )
        # Fake candidate (excluded when allow_fake=False)
        _insert_facet(
            store,
            asset_id="hp_fake",
            rel_path="runs/hp_fake.json",
            title="Fake Hairpin",
            template="hairpin_bpf",
            fidelity_tier="fake",
            er=3.55,
            f_min_ghz=3.4,
            f_max_ghz=3.6,
            feasible=1,
            status="PASS",
            wf={
                "f_res_ghz": 3.5,
                "fbw_10db_pct": 4.2,
                "q_loaded": 24.0,
                "gd_ripple_ns": 0.80,
            },
        )

        res = search_em_manifold(
            store,
            target_features={
                "f_center_ghz": 28.0,
                "er": 3.55,
                "fbw_10db_pct": 4.2,
                "q_loaded": 24.0,
                "gd_ripple_ns": 0.10,  # gd_ripple_norm = 2.8
            },
            exclude_template="siw_bpf",
            min_shared_dims=2,
            allow_fake=False,
        )
        assert res["derived"] is True
        assert res["not_a_solver_result"] is True
        ids = [a["asset_id"] for a in res["analogs"]]
        assert "siw_target" not in ids
        assert "hp_fake" not in ids
        assert "sparse_only_er" not in ids
        assert ids[0] == "hp_close"
        best = res["analogs"][0]
        assert 0.0 < best["similarity"] <= 1.0
        assert best["similarity"] > res["analogs"][1]["similarity"]
        assert "gd_ripple_norm" in best["shared_dims"]
        assert best["rel_path"] == "runs/hp_close.json"
        assert any(r["asset_id"] == "rule_hp" for r in best["linked_rules"])

        # Strict min_shared_dims rejects all when target only has 2 dims and threshold is 5
        strict = search_em_manifold(
            store,
            target_features={"fbw_10db_pct": 4.2, "q_loaded": 24.0},
            min_shared_dims=5,
        )
        assert strict["analogs"] == []
    finally:
        store.close()
