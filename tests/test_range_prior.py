from __future__ import annotations

from pathlib import Path

from benchmarks.range_prior.run import (
    derive_prior_bounds,
    portable,
    render_markdown,
    summarize_pairs,
)


def _pt(w: float, cost: float, s11: float, aid: str = "a1") -> dict:
    return {
        "asset_id": aid,
        "run_id": f"run_{aid}",
        "params": {"w_mm": w},
        "cost": cost,
        "metrics": {"s11_db_max_in_band": s11},
    }


def test_derive_prior_bounds_filters_leakage_and_clamps_to_recorded_box() -> None:
    pack = {
        "recorded_bounds": {"w_mm": {"low": 0.5, "high": 2.0}},
        "points": [
            _pt(0.909, 0.0, -51.3, "leak1"),  # excluded: <= -35 dB
            _pt(0.915, 0.0, -41.0, "leak2"),  # excluded: <= -35 dB
            _pt(0.85, 0.0, -34.0, "keep1"),
            _pt(1.05, 0.0, -32.0, "keep2"),
            _pt(1.40, 2.5, -21.5, "keep3"),
        ],
    }
    res = derive_prior_bounds(pack, param_names=["w_mm"], margin_ratio=0.15, top_k=2, exclude_target_le=-35.0)
    assert res["fallback"] is False
    assert res["stats"]["excluded_leakage"] == 2
    assert res["stats"]["kept"] == 2  # keep1 (0.85) and keep2 (1.05) only; keep3 dropped by top_k=2
    lo, hi = res["bounds"]["w_mm"]["low"], res["bounds"]["w_mm"]["high"]
    # span = 0.20, margin = 0.15 * 0.20 = 0.03 -> [0.82, 1.08]
    assert abs(lo - 0.82) < 1e-6 and abs(hi - 1.08) < 1e-6


def test_derive_prior_bounds_falls_back_when_no_points_survive() -> None:
    pack = {
        "recorded_bounds": {"w_mm": {"low": 0.5, "high": 2.0}},
        "points": [_pt(0.909, 0.0, -50.0, "leak")],
    }
    res = derive_prior_bounds(pack, param_names=["w_mm"], exclude_target_le=-35.0)
    assert res["fallback"] is True
    assert res["bounds"]["w_mm"] == {"low": 0.5, "high": 2.0}


def test_summarize_pairs_and_markdown_are_portable(tmp_path: Path) -> None:
    pairs = [
        {
            "cold_wide": {"seed": 101, "best_cost": 5.0, "best_s11_db": -35.0, "trials_to_target": None, "seconds": 10.0},
            "prior_bounded": {
                "seed": 101,
                "best_cost": 0.5,
                "best_s11_db": -39.5,
                "trials_to_target": None,
                "seconds": 9.5,
                "params_history": [{"w_mm": 0.91}],
            },
        },
        {
            "cold_wide": {"seed": 202, "best_cost": 2.0, "best_s11_db": -38.0, "trials_to_target": None, "seconds": 11.0},
            "prior_bounded": {
                "seed": 202,
                "best_cost": 0.0,
                "best_s11_db": -42.0,
                "trials_to_target": 3,
                "seconds": 9.0,
                "params_history": [{"w_mm": 0.909}],
            },
        },
    ]
    summary = summarize_pairs(pairs, target=0.0)
    assert summary["wins_by_best_cost"] == 2 and summary["prior_bounded"]["reached_target"] == 1
    md = render_markdown({
        "tag": "test_tag",
        "task": {"model": "mline", "objectives": []},
        "adapter": "fake",
        "pairs": 2,
        "budget": 6,
        "cold_bounds": {"w_mm": {"low": 0.5, "high": 2.0}},
        "prior_bounds": {"w_mm": {"low": 0.82, "high": 1.08}},
        "prior_stats": {"excluded_leakage": 1, "kept": 2},
        "rfauto_commit": "abc123",
        "guard_refusals": 0,
        "guard_calls": 4,
        "summary": summary,
        "pair_records": pairs,
    })
    assert portable(md) and "prior_bounded" in md and "2 wins / 0 ties / 0 losses" in md


def test_multidim_iqr_bounds_and_best_params_markdown() -> None:
    pts = [
        {
            "asset_id": f"p{i}",
            "run_id": "r1",
            "cost": float(i),
            "params": {"patch_len_mm": 38.0 + i * 0.4, "patch_w_mm": 47.0 + i * 0.3, "feed_offset_mm": 7.0 + i * 0.2},
            "metrics": {},
        }
        for i in range(6)
    ]
    pts.append(
        {
            "asset_id": "p_out",
            "run_id": "r2",
            "cost": 6.5,
            "params": {"patch_len_mm": 44.9, "patch_w_mm": 59.0, "feed_offset_mm": 19.0},
            "metrics": {},
        }
    )
    cold = {"patch_len_mm": (35.0, 45.0), "patch_w_mm": (40.0, 60.0), "feed_offset_mm": (3.0, 20.0)}
    derived = derive_prior_bounds(
        {"recorded_bounds": {}, "points": pts},
        param_names=list(cold),
        cold_bounds=cold,
        method="iqr",
        exclude_target_le=None,
    )
    assert derived["method"] == "iqr"
    assert derived["bounds"]["feed_offset_mm"]["high"] < 12.0
    pairs = [
        {
            "cold_wide": {"seed": 101, "best_cost": 4.2, "best_s11_db": -6.0, "trials_to_target": None, "seconds": 12.0},
            "prior_bounded": {
                "seed": 101,
                "best_cost": 0.4,
                "best_s11_db": -14.2,
                "trials_to_target": None,
                "seconds": 11.5,
                "best_params": {"patch_len_mm": 40.5, "patch_w_mm": 48.0, "feed_offset_mm": 7.8},
            },
        }
    ]
    md = render_markdown({
        "tag": "patch_3d",
        "task": {"model": "patch_antenna", "objectives": []},
        "adapter": "openems",
        "pairs": 1,
        "budget": 15,
        "bounds_method": "iqr",
        "prior_volume_ratio": 0.0138,
        "cold_bounds": {k: {"low": v[0], "high": v[1]} for k, v in cold.items()},
        "prior_bounds": derived["bounds"],
        "prior_stats": derived["stats"],
        "rfauto_commit": "abc123",
        "guard_refusals": 0,
        "guard_calls": 2,
        "summary": summarize_pairs(pairs, target=0.0),
        "pair_records": pairs,
    })
    assert portable(md) and "patch_len_mm=40.5" in md and "volume_ratio=0.0138" in md


def test_outcome_points_pack_collects_single_run_outcomes(tmp_path: Path) -> None:
    from design_kb.contracts import AssetDraft, FileRecord
    from design_kb.priors import outcome_points_pack
    from design_kb.store import Store

    store = Store.open(tmp_path / "dkb.sqlite3")
    root = tmp_path / "runs"
    root.mkdir()
    store.upsert_root("runs", "runs", str(root), False, {})

    def _add(rel: str, tier: str, s11: float, w: float) -> None:
        rec = FileRecord(
            path=root / rel,
            rel_path=rel,
            name="meta.json",
            ext="json",
            size=10,
            mtime_ns=1,
            content_sha256=rel.ljust(64, "0")[:64],
            root_id="runs",
            root_path=root,
        )
        fid = store.upsert_file(rec)
        store.replace_assets(
            fid,
            [
                AssetDraft(
                    kind="design_run",
                    title=rel,
                    locator="run",
                    text=rel,
                    fields={
                        "run_id": rel,
                        "template_family": "wilkinson_power_divider",
                        "fidelity_tier": tier,
                        "channel": tier,
                        "cost": None,
                        "params": {"arm_len_mm": 20.5, "series_w_mm": w, "shunt_w_mm": 1.1},
                        "outcome": {"s11_db_max_in_band": s11},
                    },
                )
            ],
            content_sha256=rel.ljust(64, "0")[:64],
            connector_id="test",
            connector_version="1",
        )

    _add("r_fake/meta.json", "fake", -25.0, 0.30)
    _add("r_oe_1/meta.json", "openems", -14.2, 0.39)
    _add("r_oe_2/meta.json", "openems", -16.0, 0.40)
    store.commit()

    pack = outcome_points_pack(store, "wilkinson_power_divider", allow_fake=False)
    assert len(pack["points"]) == 2
    assert pack["points"][0]["asset_id"] != pack["points"][1]["asset_id"]
    assert pack["points"][0]["metrics"]["s11_db_max_in_band"] == -16.0
    derived = derive_prior_bounds(pack, param_names=["arm_len_mm", "series_w_mm", "shunt_w_mm"], exclude_target_le=-15.0)
    assert derived["stats"]["excluded_leakage"] == 1 and derived["stats"]["kept"] == 1
    store.close()


def test_offline_3d_evaluate_pool_computes_hit_rate_and_volume() -> None:
    from benchmarks.range_prior.offline_3d import evaluate_pool

    pts = [
        {"params": {"x": 1.0, "y": 1.0}, "metrics": {"s11_db_max_in_band": -8.0}},
        {"params": {"x": 1.1, "y": 1.0}, "metrics": {"s11_db_max_in_band": -9.0}},
        {"params": {"x": 2.0, "y": 2.0}, "metrics": {"s11_db_max_in_band": -16.2}},
        {"params": {"x": 2.1, "y": 2.1}, "metrics": {"s11_db_max_in_band": -17.0}},
    ]
    cold = evaluate_pool(pts, bounds={"x": {"low": 0.5, "high": 2.5}, "y": {"low": 0.5, "high": 2.5}}, budget=1, seeds=40)
    narrow = evaluate_pool(pts, bounds={"x": {"low": 1.8, "high": 2.2}, "y": {"low": 1.8, "high": 2.2}}, budget=1, seeds=40)
    assert cold["pool_size"] == 4 and narrow["pool_size"] == 2
    assert narrow["hit_rate"] == 1.0 and narrow["hit_rate"] > cold["hit_rate"]
