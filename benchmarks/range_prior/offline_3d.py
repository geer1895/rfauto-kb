"""200-seed anti-leakage 3D offline FDTD replay benchmark (cold_wide vs minmax vs IQR).

Evaluates bounded search boxes derived from ``outcome_points_pack`` over real
recorded ``openems`` full-wave evaluations without re-running the solver.
"""

from __future__ import annotations

import argparse
import json
import math
import random
import re
import statistics
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import design_kb
from design_kb.connectors.rfauto_common import redact
from design_kb.priors import derive_prior_bounds, outcome_points_pack
from design_kb.store import Store

_LOCAL_PATH = re.compile(r"[A-Za-z]:[\\/]")

TASKS = (
    (
        "wilkinson_power_divider",
        {
            "arm_len_mm": (18.0, 23.0),
            "series_w_mm": (0.25, 0.45),
            "shunt_w_mm": (0.90, 1.30),
        },
        -15.0,
    ),
    (
        "branchline_coupler",
        {
            "arm_len_mm": (17.0, 21.0),
            "series_w_mm": (1.50, 2.50),
            "shunt_w_mm": (0.80, 1.50),
        },
        -15.0,
    ),
)


def _in_box(params: dict[str, Any], bounds: dict[str, dict[str, float]]) -> bool:
    for name, span in bounds.items():
        val = params.get(name)
        if not isinstance(val, (int, float)) or isinstance(val, bool) or not math.isfinite(float(val)):
            return False
        if float(val) < float(span["low"]) or float(val) > float(span["high"]):
            return False
    return True


def _box_volume(bounds: dict[str, dict[str, float]]) -> float:
    vol = 1.0
    for span in bounds.values():
        vol *= max(float(span["high"]) - float(span["low"]), 0.0)
    return vol


def evaluate_pool(
    points: list[dict[str, Any]],
    *,
    bounds: dict[str, dict[str, float]],
    target_le: float = -15.0,
    metric_key: str = "s11_db_max_in_band",
    budget: int = 15,
    seeds: int = 200,
    base_seed: int = 1000,
) -> dict[str, Any]:
    """Sample ``budget`` unique real evaluations across ``seeds`` random draws inside ``bounds``."""
    eligible = [
        pt
        for pt in points
        if _in_box(pt.get("params") or {}, bounds)
        and isinstance((pt.get("metrics") or {}).get(metric_key), (int, float))
    ]
    if not eligible:
        return {
            "pool_size": 0,
            "target_count_in_pool": 0,
            "hit_rate": 0.0,
            "best_s11_median": None,
            "best_s11_mean": None,
            "trials_to_target_median": None,
        }

    k = min(max(budget, 1), len(eligible))
    bests: list[float] = []
    hits = 0
    ttt: list[int] = []
    for i in range(seeds):
        rng = random.Random(base_seed + i)
        sample = rng.sample(eligible, k)
        vals = [float(pt["metrics"][metric_key]) for pt in sample]
        bests.append(min(vals))
        first_hit = next((pos for pos, v in enumerate(vals, start=1) if v <= target_le), None)
        if first_hit is not None:
            hits += 1
            ttt.append(first_hit)
    target_in_pool = sum(1 for pt in eligible if float(pt["metrics"][metric_key]) <= target_le)
    return {
        "pool_size": len(eligible),
        "target_count_in_pool": target_in_pool,
        "effective_budget": k,
        "hit_rate": round(hits / seeds, 4),
        "hits": hits,
        "seeds": seeds,
        "best_s11_median": round(statistics.median(bests), 4),
        "best_s11_mean": round(statistics.mean(bests), 4),
        "trials_to_target_median": round(statistics.median(ttt), 2) if ttt else None,
    }


def run_offline_replay(
    library: Path,
    *,
    budgets: tuple[int, ...] = (15, 20),
    seeds: int = 200,
) -> dict[str, Any]:
    """Run offline 3D prior-box comparison against real recorded ``openems`` ground-truth datasets."""
    store = Store.open(library / "dkb.sqlite3")
    records: list[dict[str, Any]] = []
    try:
        for tpl, cold_tuples, target_le in TASKS:
            pack = outcome_points_pack(
                store, tpl, metric_key="s11_db_max_in_band", fidelity="openems", allow_fake=False
            )
            cold_dict = {k: {"low": lo, "high": hi} for k, (lo, hi) in cold_tuples.items()}
            cold_vol = _box_volume(cold_dict)
            param_names = list(cold_tuples)
            arms: dict[str, dict[str, Any]] = {
                "cold_wide": {
                    "bounds": cold_dict,
                    "volume_ratio": 1.0,
                    "stats": {"given": len(pack["points"]), "excluded_leakage": 0, "kept": len(pack["points"])},
                }
            }
            for method in ("minmax", "iqr"):
                derived = derive_prior_bounds(
                    pack,
                    param_names=param_names,
                    cold_bounds=cold_tuples,
                    method=method,
                    margin_ratio=0.15,
                    top_k=15,
                    exclude_target_le=target_le,
                )
                vol = _box_volume(derived["bounds"])
                arms[f"prior_{method}"] = {
                    "bounds": derived["bounds"],
                    "volume_ratio": round(vol / cold_vol, 4) if cold_vol > 0 else None,
                    "stats": derived["stats"],
                }

            by_budget: dict[str, dict[str, Any]] = {}
            for budget in budgets:
                by_budget[str(budget)] = {
                    arm_name: evaluate_pool(
                        pack["points"],
                        bounds=arm_info["bounds"],
                        target_le=target_le,
                        budget=budget,
                        seeds=seeds,
                    )
                    for arm_name, arm_info in arms.items()
                }
            records.append({
                "template_family": tpl,
                "target_s11_le": target_le,
                "total_real_openems_points": len(pack["points"]),
                "arms": arms,
                "by_budget": by_budget,
            })
    finally:
        store.close()

    return {
        "tag": "offline_3d_iqr_openems_replay",
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "design_kb_version": design_kb.__version__,
        "seeds": seeds,
        "budgets": list(budgets),
        "templates": records,
    }


def render_markdown(report: dict[str, Any]) -> str:
    lines = [
        "# Offline 3D Full-Wave OpenEMS Replay Benchmark",
        "",
        f"- Seeds per arm: `{report['seeds']}`, anti-leakage threshold: `s11_db_max_in_band <= -15.0 dB` excluded when fitting prior bounds.",
        "- Ground-truth source: historical 3D single-run `openems` simulations recorded in the library (`allow_fake=False`).",
        "",
    ]
    for entry in report["templates"]:
        lines.append(f"## `{entry['template_family']}` ({entry['total_real_openems_points']} real openEMS points)")
        lines.append("")
        lines.append("| Budget | Arm | Volume ratio | In-box pool (targets) | Hit rate <= -15 dB | Best S11 median (mean) | Median trials-to-target |")
        lines.append("|---|---|---|---|---|---|---|")
        for b_str, arm_map in entry["by_budget"].items():
            for arm_name in ("cold_wide", "prior_minmax", "prior_iqr"):
                st = arm_map[arm_name]
                vr = entry["arms"][arm_name]["volume_ratio"]
                lines.append(
                    f"| {b_str} | {arm_name} | {vr} | {st['pool_size']} ({st['target_count_in_pool']}) | "
                    f"{st['hit_rate']:.1%} ({st.get('hits', 0)}/{st.get('seeds', report['seeds'])}) | "
                    f"{st['best_s11_median']} ({st['best_s11_mean']}) dB | {st['trials_to_target_median']} |"
                )
        lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="Run 200-seed 3D openEMS offline replay benchmark.")
    p.add_argument("--library", required=True)
    p.add_argument("--out", default="benchmarks/results")
    p.add_argument("--seeds", type=int, default=200)
    args = p.parse_args(argv)

    rep = run_offline_replay(Path(args.library), seeds=args.seeds)
    safe = json.loads(json.dumps(redact(rep), ensure_ascii=False, default=str))
    txt_json = json.dumps(safe, indent=2, ensure_ascii=False)
    txt_md = render_markdown(safe)
    if _LOCAL_PATH.search(txt_json) or _LOCAL_PATH.search(txt_md):
        raise SystemExit("refused to write report containing a local path")
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "offline_3d_iqr_openems_replay.json").write_text(txt_json, encoding="utf-8")
    (out_dir / "offline_3d_iqr_openems_replay.md").write_text(txt_md, encoding="utf-8")
    print(txt_md)


if __name__ == "__main__":
    main()
