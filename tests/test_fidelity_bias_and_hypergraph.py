"""Tests for cross-fidelity bias profiling and deterministic RF hypergraph."""

from __future__ import annotations

import math
from pathlib import Path

from design_kb import fidelity_bias
from design_kb.contracts import AssetDraft
from design_kb.store import Store


def _make_store(tmp_path: Path) -> Store:
    store = Store.open(tmp_path / "lib.sqlite")
    store.upsert_root("root1", "synth", str(tmp_path), False, {})
    return store


def _seed_asset(
    store: Store,
    *,
    file_name: str,
    draft: AssetDraft,
    sha: str,
) -> str:
    file_id = f"file_{file_name}"
    store.conn.execute(
        "INSERT OR REPLACE INTO files "
        "(file_id, root_id, rel_path, name, ext, size, mtime_ns, content_sha256, depth, level, status, n_assets, scanned_at) "
        "VALUES (?, 'root1', ?, ?, '.json', 100, 1, ?, 0, 1, 'ok', 1, '2026-01-01T00:00:00+00:00')",
        (file_id, file_name, file_name, sha),
    )
    ids = store.replace_assets(
        file_id,
        [draft],
        content_sha256=sha,
        connector_id="synth",
        connector_version="1.0",
    )
    store.commit()
    return ids[0]


def _run_draft(
    *,
    asset_id: str,
    template: str,
    substrate: str,
    band_ghz: list[float],
    solver: str,
    fidelity_tier: str,
    cost: float,
    s11_max_db: float,
    s21_min_db: float,
    f_res_ghz: float,
    verdict: str = "PASS",
    status: str = "",
    failure_cluster: str = "",
    params: dict | None = None,
    contract_verified: bool | None = True,
) -> AssetDraft:
    fields: dict = {
        "template": template,
        "run_id": asset_id,
        "substrate": {"name": substrate, "er": 3.48 if "RO4350" in substrate else 4.4, "h_mm": 0.508},
        "band_ghz": band_ghz,
        "solver": solver,
        "fidelity_tier": fidelity_tier,
        "cost": cost,
        "verdict": verdict,
        "metrics": {
            "s11_max_db": s11_max_db,
            "s21_min_db": s21_min_db,
            "f_res_ghz": f_res_ghz,
        },
        "params": params or {},
    }
    if status:
        fields["status"] = status
    if failure_cluster:
        fields["failure_cluster"] = failure_cluster
    if contract_verified is not None:
        fields["contract_verified"] = contract_verified
    return AssetDraft(
        asset_id=asset_id,
        kind="design_run",
        title=f"Run {asset_id}",
        text=f"{template} on {substrate} using {solver} tier {fidelity_tier} verdict {verdict}",
        fields=fields,
        locator=f"run:{asset_id}",
        level=1,
        method="synth",
    )


def test_fidelity_bias_profile_shifts_and_fake_gating(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    try:
        # 4 openems runs (medium confidence when paired with 4 hfss)
        for i, (cost, s11, s21, fres, l_mm) in enumerate([
            (1.0, -18.0, -3.2, 2.40, 10.0),
            (1.2, -17.0, -3.3, 2.42, 10.2),
            (1.4, -16.0, -3.4, 2.44, 10.4),
            (1.6, -15.0, -3.5, 2.46, 10.6),
        ]):
            _seed_asset(
                store,
                file_name=f"oe_{i}.json",
                sha=f"sha_oe_{i}",
                draft=_run_draft(
                    asset_id=f"a_oe_{i}",
                    template="wilkinson_power_divider",
                    substrate="RO4350B",
                    band_ghz=[2.3, 2.5],
                    solver="openems",
                    fidelity_tier="openems",
                    cost=cost,
                    s11_max_db=s11,
                    s21_min_db=s21,
                    f_res_ghz=fres,
                    params={"L_mm": l_mm},
                ),
            )
        # 4 hfss runs (shifted medians)
        for i, (cost, s11, s21, fres, l_mm) in enumerate([
            (2.0, -15.0, -3.7, 2.35, 10.5),
            (2.2, -14.0, -3.8, 2.37, 10.7),
            (2.4, -13.0, -3.9, 2.39, 10.9),
            (2.6, -12.0, -4.0, 2.41, 11.1),
        ]):
            _seed_asset(
                store,
                file_name=f"hfss_{i}.json",
                sha=f"sha_hfss_{i}",
                draft=_run_draft(
                    asset_id=f"a_hfss_{i}",
                    template="wilkinson_power_divider",
                    substrate="RO4350B",
                    band_ghz=[2.3, 2.5],
                    solver="hfss",
                    fidelity_tier="hfss",
                    cost=cost,
                    s11_max_db=s11,
                    s21_min_db=s21,
                    f_res_ghz=fres,
                    params={"L_mm": l_mm},
                ),
            )
        # 2 measured/vna runs (canonicalized to "meas")
        for i, (tier, cost, s11, s21, fres, l_mm) in enumerate([
            ("measured", 3.0, -13.0, -4.1, 2.32, 10.8),
            ("vna", 3.4, -12.0, -4.3, 2.34, 11.0),
        ]):
            _seed_asset(
                store,
                file_name=f"meas_{i}.json",
                sha=f"sha_meas_{i}",
                draft=_run_draft(
                    asset_id=f"a_meas_{i}",
                    template="wilkinson_power_divider",
                    substrate="RO4350B",
                    band_ghz=[2.3, 2.5],
                    solver="vna",
                    fidelity_tier=tier,
                    cost=cost,
                    s11_max_db=s11,
                    s21_min_db=s21,
                    f_res_ghz=fres,
                    params={"L_mm": l_mm},
                ),
            )
        # 2 fake runs (excluded by default)
        for i, cost in enumerate([0.1, 0.3]):
            _seed_asset(
                store,
                file_name=f"fake_{i}.json",
                sha=f"sha_fake_{i}",
                draft=_run_draft(
                    asset_id=f"a_fake_{i}",
                    template="wilkinson_power_divider",
                    substrate="RO4350B",
                    band_ghz=[2.3, 2.5],
                    solver="fake",
                    fidelity_tier="fake",
                    cost=cost,
                    s11_max_db=-30.0,
                    s21_min_db=-3.0,
                    f_res_ghz=2.50,
                    params={"L_mm": 9.0},
                ),
            )

        prof = fidelity_bias.build_fidelity_bias_profile(store, "wilkinson")
        assert prof["schema"] == fidelity_bias.SCHEMA
        assert prof["derived"] is True
        assert prof["not_a_solver_result"] is True
        assert prof["derived_method"] == fidelity_bias.DERIVED_METHOD
        assert prof["allow_fake"] is False
        assert prof["excluded_fake"] == 2
        assert "fake" not in prof["tier_summaries"]
        assert set(prof["tier_summaries"]) == {"openems", "hfss", "meas"}
        assert prof["tier_summaries"]["meas"]["count"] == 2

        pair_map = {(p["from_tier"], p["to_tier"]): p for p in prof["pairs"]}
        assert ("openems", "hfss") in pair_map
        assert ("hfss", "meas") in pair_map
        assert ("openems", "meas") in pair_map
        assert ("fake", "hfss") not in pair_map

        oe_hfss = pair_map[("openems", "hfss")]
        assert oe_hfss["confidence"] == "medium"
        assert oe_hfss["band_bucket"] == "2.3-2.5GHz"
        assert oe_hfss["derived"] is True
        assert oe_hfss["not_a_solver_result"] is True
        assert math.isclose(oe_hfss["metric_shifts"]["cost"]["shift"], 1.0, rel_tol=1e-6)
        assert math.isclose(oe_hfss["metric_shifts"]["s11_max_db"]["shift"], 3.0, rel_tol=1e-6)
        assert math.isclose(oe_hfss["metric_shifts"]["s21_min_db"]["shift"], -0.5, rel_tol=1e-6)
        assert math.isclose(oe_hfss["metric_shifts"]["f_res_ghz"]["shift"], -0.05, rel_tol=1e-6)
        assert math.isclose(oe_hfss["param_shifts"]["L_mm"]["shift"], 0.5, rel_tol=1e-6)
        assert oe_hfss["pre_compensation_hints"]
        for hint in oe_hfss["pre_compensation_hints"]:
            assert hint["derived"] is True
            assert hint["not_a_solver_result"] is True
            assert hint["solver_check_required"] is True
            assert hint["citations"]["from_asset_ids"]
            assert hint["citations"]["to_asset_ids"]

        hfss_meas = pair_map[("hfss", "meas")]
        assert hfss_meas["confidence"] == "low"
        assert math.isclose(hfss_meas["metric_shifts"]["cost"]["shift"], 0.9, rel_tol=1e-6)

        # allow_fake=True includes fake tier and fake pairs
        prof_fake = fidelity_bias.build_fidelity_bias_profile(store, "wilkinson", allow_fake=True)
        assert prof_fake["excluded_fake"] == 0
        assert "fake" in prof_fake["tier_summaries"]
        fake_pairs = {(p["from_tier"], p["to_tier"]) for p in prof_fake["pairs"]}
        assert ("fake", "openems") in fake_pairs
        assert ("fake", "hfss") in fake_pairs
        assert ("fake", "meas") in fake_pairs
    finally:
        store.close()


def test_fidelity_bias_empty_template_and_confidence_grades(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    try:
        empty = fidelity_bias.build_fidelity_bias_profile(store, "nonexistent_tpl")
        assert empty["schema"] == fidelity_bias.SCHEMA
        assert empty["derived"] is True
        assert empty["not_a_solver_result"] is True
        assert empty["tier_summaries"] == {}
        assert empty["pairs"] == []
        assert empty["excluded_fake"] == 0

        # 1 openems + 1 hfss => insufficient; 10 openems + 10 hfss => high
        _seed_asset(
            store,
            file_name="o0.json",
            sha="sha_o0",
            draft=_run_draft(
                asset_id="a_o0",
                template="patch_ant",
                substrate="FR-4",
                band_ghz=[5.8, 5.8],
                solver="openems",
                fidelity_tier="openems",
                cost=1.0,
                s11_max_db=-12.0,
                s21_min_db=-1.0,
                f_res_ghz=5.8,
            ),
        )
        _seed_asset(
            store,
            file_name="h0.json",
            sha="sha_h0",
            draft=_run_draft(
                asset_id="a_h0",
                template="patch_ant",
                substrate="FR-4",
                band_ghz=[5.8, 5.8],
                solver="hfss",
                fidelity_tier="hfss",
                cost=1.5,
                s11_max_db=-10.0,
                s21_min_db=-1.2,
                f_res_ghz=5.75,
            ),
        )
        low = fidelity_bias.build_fidelity_bias_profile(store, "patch_ant")
        assert low["pairs"][0]["confidence"] == "insufficient"

        for i in range(1, 10):
            _seed_asset(
                store,
                file_name=f"o{i}.json",
                sha=f"sha_o{i}",
                draft=_run_draft(
                    asset_id=f"a_o{i}",
                    template="patch_ant",
                    substrate="FR-4",
                    band_ghz=[5.8, 5.8],
                    solver="openems",
                    fidelity_tier="openems",
                    cost=1.0 + i * 0.1,
                    s11_max_db=-12.0,
                    s21_min_db=-1.0,
                    f_res_ghz=5.8,
                ),
            )
            _seed_asset(
                store,
                file_name=f"h{i}.json",
                sha=f"sha_h{i}",
                draft=_run_draft(
                    asset_id=f"a_h{i}",
                    template="patch_ant",
                    substrate="FR-4",
                    band_ghz=[5.8, 5.8],
                    solver="hfss",
                    fidelity_tier="hfss",
                    cost=1.5 + i * 0.1,
                    s11_max_db=-10.0,
                    s21_min_db=-1.2,
                    f_res_ghz=5.75,
                ),
            )
        high = fidelity_bias.build_fidelity_bias_profile(store, "patch_ant")
        assert high["pairs"][0]["confidence"] == "high"
    finally:
        store.close()


