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
