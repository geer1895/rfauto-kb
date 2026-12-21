"""Tests for first-order guided-wavelength dimensionless invariants and analog search."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from design_kb.contracts import AssetDraft, FileRecord
from design_kb.dimensionless import (
    DERIVED_METHOD,
    SCHEMA,
    compute_invariants,
    rebuild_dimensionless_invariants,
    resolve_substrate_constants,
    search_dimensionless_analogs,
)
from design_kb.store import Store


def _seed_design(
    store: Store,
    file_id: str,
    *,
    asset_id: str,
    template: str,
    band_ghz: list[float],
    substrate: str | dict[str, object],
    params: dict[str, object],
    solver: str = "hfss",
    fidelity_tier: str = "hfss",
    verdict: str = "PASS",
    real_solver: bool | None = True,
    kind: str = "design_run",
) -> str:
    fields: dict[str, object] = {
        "template_family": template,
        "run_id": f"run-{asset_id}",
        "band_ghz": band_ghz,
        "substrate": substrate,
        "params": params,
        "solver": solver,
        "fidelity_tier": fidelity_tier,
        "verdict": verdict,
    }
    if real_solver is not None:
        fields["real_solver"] = real_solver
    draft = AssetDraft(
        kind=kind,
        title=f"{template} {band_ghz}",
        text=f"Synthetic {template} design",
        fields=fields,
        locator=f"runs/{asset_id}",
        level=2,
        method="test_seed",
        asset_id=asset_id,
    )
    return store.add_asset(
        file_id,
        draft,
        connector_id="test",
        connector_version="1",
        content_sha256=f"sha-{asset_id}",
    )


def _open_store(tmp_path: Path, name: str = "kb.sqlite") -> Store:
    store = Store.open(tmp_path / name)
    root_dir = tmp_path / "root"
    store.upsert_root("root-synth", "synth", str(root_dir), False, {})
    file_id = store.upsert_file(
        FileRecord(
            root_id="root-synth",
            root_path=root_dir,
            path=root_dir / "runs" / "manifest.json",
            rel_path="runs/manifest.json",
            name="manifest.json",
            ext="json",
            size=10,
            mtime_ns=1,
            content_sha256="sha-manifest",
            container=None,
            depth=0,
        )
    )
    store.conn.commit()
    store._test_file_id = file_id  # type: ignore[attr-defined]
    return store


def _ensure_dim_column(store: Store) -> None:
    cols = {str(r[1]) for r in store.conn.execute("PRAGMA table_info(design_facets)").fetchall()}
    if "dimensionless_json" not in cols:
        store.conn.execute("ALTER TABLE design_facets ADD COLUMN dimensionless_json TEXT NOT NULL DEFAULT '{}'")
        store.conn.commit()


def test_compute_invariants_exact_ratios_and_classification() -> None:
    params = {
        "arm_len_mm": 15.0,
        "stub_l": 7.5,
        "patch_mm": 20.0,
        "trace_width": 2.4,
        "gap_mm": 0.4,
        "slot_w": 0.6,
        "s11_db": -18.5,
        "s21_db": -0.5,
        "loss_db": 0.4,
        "v_bias": 3.3,
        "h_mm": 1.6,
        "er": 4.4,
        "neg_len": -5.0,
        "zero_len": 0.0,
        "flag_len": True,
        "label_mm": "abc",
    }
    inv = compute_invariants(params, f0_ghz=2.4, er=4.4, h_mm=1.6)
    expected_l0 = 299.792458 / 2.4
    expected_lg = expected_l0 / math.sqrt(4.4)

    assert inv["schema"] == SCHEMA
    assert inv["derived"] is True
    assert inv["not_a_solver_result"] is True
    assert inv["derived_method"] == DERIVED_METHOD
    assert inv["lambda_0_mm"] == pytest.approx(expected_l0, abs=1e-5)
    assert inv["lambda_g_mm"] == pytest.approx(expected_lg, abs=1e-5)

    l_ratios = inv["length_over_lambda_g"]
    w_ratios = inv["width_over_h"]
    assert l_ratios["arm_len_mm"] == pytest.approx(15.0 / expected_lg, abs=1e-6)
    assert l_ratios["stub_l"] == pytest.approx(7.5 / expected_lg, abs=1e-6)
    assert l_ratios["patch_mm"] == pytest.approx(20.0 / expected_lg, abs=1e-6)
    assert w_ratios["trace_width"] == pytest.approx(2.4 / 1.6, abs=1e-6)
    assert w_ratios["gap_mm"] == pytest.approx(0.4 / 1.6, abs=1e-6)
    assert w_ratios["slot_w"] == pytest.approx(0.6 / 1.6, abs=1e-6)

    for excluded in ("s11_db", "s21_db", "loss_db", "v_bias", "h_mm", "er", "neg_len", "zero_len", "flag_len", "label_mm"):
        assert excluded not in l_ratios
        assert excluded not in w_ratios


def test_resolve_substrate_constants_inline_defaults_and_override() -> None:
    er, h, src = resolve_substrate_constants("er=3.66,h=0.508")
    assert er == pytest.approx(3.66)
    assert h == pytest.approx(0.508)
    assert src == "inline_string"

    er, h, src = resolve_substrate_constants("er=4.2")
    assert er == pytest.approx(4.2)
    assert h is None
    assert src == "inline_string"

    er, h, src = resolve_substrate_constants("RO4350B_h0.762")
    assert er == pytest.approx(3.66)
    assert h == pytest.approx(0.762)
    assert "name_thickness_suffix" in (src or "")
    assert "default_substrate_table" in (src or "")

    er, h, src = resolve_substrate_constants(
        "ro4350b",
        substrate_table={"ro4350b": {"er": 3.48, "h_mm": 0.254}},
    )
    assert er == pytest.approx(3.48)
    assert h == pytest.approx(0.254)
    assert src == "substrate_table"

    er, h, _ = resolve_substrate_constants("FR-4")
    assert er == pytest.approx(4.4)
    assert h == pytest.approx(1.6)


def test_rebuild_dimensionless_invariants_and_old_v9_guard(tmp_path: Path) -> None:
    store = _open_store(tmp_path, "v10.sqlite")
    _ensure_dim_column(store)
    fid = store._test_file_id  # type: ignore[attr-defined]
    a1 = _seed_design(
        store,
        fid,
        asset_id="asset-fr4-24",
        template="wilkinson_divider",
        band_ghz=[2.3, 2.5],
        substrate="FR-4",
        params={"arm_len": 15.0, "line_width": 3.0},
    )
    a2 = _seed_design(
        store,
        fid,
        asset_id="asset-no-params",
        template="wilkinson_divider",
        band_ghz=[2.3, 2.5],
        substrate="FR-4",
        params={},
    )
    store.conn.commit()

    stats = rebuild_dimensionless_invariants(store)
    assert stats["scanned"] == 1
    assert stats["updated"] == 1
    assert stats["skipped"] == 0

    raw = store.conn.execute(
        "SELECT dimensionless_json FROM design_facets WHERE asset_id = ?",
        (a1,),
    ).fetchone()[0]
    parsed = json.loads(raw)
    assert parsed["derived"] is True
    assert parsed["not_a_solver_result"] is True
    assert parsed["derived_method"] == DERIVED_METHOD
    assert parsed["f0_ghz"] == pytest.approx(2.4)
    assert parsed["er"] == pytest.approx(4.4)
    assert parsed["h_mm"] == pytest.approx(1.6)
    assert "arm_len" in parsed["length_over_lambda_g"]
    assert "line_width" in parsed["width_over_h"]
    assert a2

    # Simulate an older v9 database without dimensionless_json column.
    old_store = _open_store(tmp_path, "v9.sqlite")
    old_store.conn.execute("DROP TABLE design_facets")
    old_store.conn.execute(
        "CREATE TABLE design_facets ("
        "asset_id TEXT PRIMARY KEY, kind TEXT NOT NULL, params_json TEXT NOT NULL DEFAULT '{}')"
    )
    old_store.conn.commit()
    old_stats = rebuild_dimensionless_invariants(old_store)
    assert old_stats == {"scanned": 0, "updated": 0, "skipped": 0}
    store.close()
    old_store.close()


def test_search_scaling_2p4_fr4_to_5p8_ro4350b_and_fake_filtering(tmp_path: Path) -> None:
    store = _open_store(tmp_path, "scale.sqlite")
    _ensure_dim_column(store)
    fid = store._test_file_id  # type: ignore[attr-defined]

    src_id = _seed_design(
        store,
        fid,
        asset_id="asset-hfss-24",
        template="wilkinson_power_divider",
        band_ghz=[2.3, 2.5],
        substrate="FR-4",
        params={"arm_len": 15.0, "gap_w": 0.8},
        solver="hfss",
        fidelity_tier="hfss",
        verdict="PASS",
    )
    openems_id = _seed_design(
        store,
        fid,
        asset_id="asset-openems-50",
        template="wilkinson_power_divider",
        band_ghz=[4.8, 5.2],
        substrate="ro4350b",
        params={"arm_len": 8.0, "gap_w": 0.3},
        solver="openems",
        fidelity_tier="openems",
        verdict="PASS",
    )
    fake_id = _seed_design(
        store,
        fid,
        asset_id="asset-fake-58",
        template="wilkinson_power_divider",
        band_ghz=[5.7, 5.9],
        substrate="ro4350b",
        params={"arm_len": 7.0, "gap_w": 0.25},
        solver="fake",
        fidelity_tier="fake",
        verdict="PASS",
        real_solver=False,
    )
    other_tpl_id = _seed_design(
        store,
        fid,
        asset_id="asset-patch-58",
        template="patch_antenna",
        band_ghz=[5.7, 5.9],
        substrate="ro4350b",
        params={"arm_len": 12.0},
        solver="hfss",
        fidelity_tier="hfss",
        verdict="PASS",
    )
    store.conn.commit()
    rebuild_dimensionless_invariants(store)

    res = search_dimensionless_analogs(
        store,
        template="wilkinson",
        target_f0_ghz=5.8,
        target_er=3.66,
        target_h_mm=0.508,
        top_k=5,
        allow_fake=False,
    )

    assert res["schema"] == SCHEMA
    assert res["derived"] is True
    assert res["not_a_solver_result"] is True
    assert res["derived_method"] == DERIVED_METHOD
    assert res["solver_check_required"] is True
    assert "solver" in res["warning"].lower()

    returned_ids = {item["asset_id"] for item in res["analogs"]}
    assert src_id in returned_ids
    assert openems_id in returned_ids
    assert fake_id not in returned_ids
    assert other_tpl_id not in returned_ids
    assert res["citations"] == sorted(returned_ids)

    # Verify exact scaling math for 2.4 GHz FR-4 (er=4.4, h=1.6) -> 5.8 GHz RO4350B (er=3.66, h=0.508).
    src_item = next(item for item in res["analogs"] if item["asset_id"] == src_id)
    src_lg = 299.792458 / (2.4 * math.sqrt(4.4))
    tgt_lg = 299.792458 / (5.8 * math.sqrt(3.66))
    expected_scale = tgt_lg / src_lg
    expected_arm_len = (15.0 / src_lg) * tgt_lg
    expected_gap_w = (0.8 / 1.6) * 0.508

    assert src_item["scale_factor"] == pytest.approx(expected_scale, abs=1e-5)
    assert src_item["h_scale"] == pytest.approx(0.508 / 1.6, abs=1e-5)
    assert src_item["projected_params"]["arm_len"]["value_mm"] == pytest.approx(expected_arm_len, abs=1e-4)
    assert src_item["projected_params"]["arm_len"]["derived"] is True
    assert src_item["projected_params"]["arm_len"]["not_a_solver_result"] is True
    assert src_item["projected_params"]["gap_w"]["value_mm"] == pytest.approx(expected_gap_w, abs=1e-4)
    assert src_item["derived"] is True
    assert src_item["not_a_solver_result"] is True
    assert src_item["solver_check_required"] is True

    agg = res["projected_starting_ranges"]
    assert set(agg["arm_len"]["asset_ids"]) == {src_id, openems_id}
    assert agg["arm_len"]["min_mm"] <= agg["arm_len"]["median_mm"] <= agg["arm_len"]["max_mm"]
    assert agg["arm_len"]["derived"] is True
    assert agg["arm_len"]["not_a_solver_result"] is True
    assert agg["arm_len"]["solver_check_required"] is True

    # With allow_fake=True, the fake design is included.
    res_with_fake = search_dimensionless_analogs(
        store,
        template="wilkinson",
        target_f0_ghz=5.8,
        target_er=3.66,
        target_h_mm=0.508,
        allow_fake=True,
    )
    assert fake_id in {item["asset_id"] for item in res_with_fake["analogs"]}

    # Works on the fly even when dimensionless_json has not been precomputed.
    store.conn.execute("UPDATE design_facets SET dimensionless_json = '{}'")
    store.conn.commit()
    res_otf = search_dimensionless_analogs(
        store,
        template="wilkinson",
        target_f0_ghz=5.8,
        target_er=3.66,
        target_h_mm=0.508,
        allow_fake=False,
    )
    assert res_otf["citations"] == res["citations"]
    otf_src = next(item for item in res_otf["analogs"] if item["asset_id"] == src_id)
    assert otf_src["projected_params"]["arm_len"]["value_mm"] == pytest.approx(expected_arm_len, abs=1e-4)
    store.close()


@pytest.mark.parametrize(
    ("f0", "er", "h_mm"),
    [
        (0.0, 3.66, 0.508),
        (-2.4, 3.66, 0.508),
        (float("nan"), 3.66, 0.508),
        (float("inf"), 3.66, 0.508),
        (5.8, 0.0, 0.508),
        (5.8, -3.66, 0.508),
        (5.8, float("nan"), 0.508),
        (5.8, 3.66, 0.0),
        (5.8, 3.66, -0.508),
        (5.8, 3.66, float("inf")),
    ],
)
def test_search_rejects_invalid_target_inputs(
    tmp_path: Path,
    f0: float,
    er: float,
    h_mm: float,
) -> None:
    store = _open_store(tmp_path, "invalid.sqlite")
    with pytest.raises(ValueError):
        search_dimensionless_analogs(
            store,
            target_f0_ghz=f0,
            target_er=er,
            target_h_mm=h_mm,
        )
    store.close()
