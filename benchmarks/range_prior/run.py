"""Paired benchmark: cold wide search box vs historical-prior bounded box on a real solver.

    python -m benchmarks.range_prior.run \\
        --library <path/to/your/library> \\
        --rfauto-python <rfauto python> --rfauto-home <rfauto repo> \\
        --recipe benchmarks/recipes/mline_2g5_40db.yaml \\
        --work <scratch dir> --out benchmarks/results \\
        --tag mline_2g5_40db_openems_range_prior --adapter openems --pairs 4 --budget 6

No warm-start points are injected into the optimizer; the sole difference between
arms in each seed-matched pair is ``optimization.params`` bounds.
"""

from __future__ import annotations

import argparse
import copy
import json
import math
import re
import statistics
import time
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

import design_kb
from benchmarks.warm_start.protocol import to_target
from benchmarks.warm_start.rfauto_cli import (
    RfautoCLI,
    _refusals,
    repository_head,
    run_meta,
    trials_of,
)
from design_kb.connectors.rfauto_common import redact
from design_kb.service import prior_pack
from design_kb.store import Store

_LOCAL_PATH = re.compile(r"[A-Za-z]:[\\/]")
DEFAULT_SEEDS = (101, 202, 303, 404, 505, 606)


def _is_num(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def enrich_pack_metrics(store: Store, pack: dict[str, Any]) -> dict[str, Any]:
    """Attach stored ``fields.metrics`` onto ``prior_pack`` points from SQLite without mutating stored data."""
    out = copy.deepcopy(pack)
    points = out.get("points") or []
    aids = [pt["asset_id"] for pt in points if pt.get("asset_id")]
    metrics_by_id: dict[str, dict[str, Any]] = {}
    for start in range(0, len(aids), 400):
        chunk = aids[start : start + 400]
        marks = ",".join("?" * len(chunk))
        for row in store.conn.execute(
            f"SELECT asset_id, fields_json FROM assets WHERE asset_id IN ({marks})", chunk
        ):
            data = json.loads(row["fields_json"] or "{}")
            if isinstance(data.get("metrics"), dict):
                metrics_by_id[row["asset_id"]] = data["metrics"]
    for pt in points:
        aid = pt.get("asset_id")
        if aid and aid in metrics_by_id and "metrics" not in pt:
            pt["metrics"] = metrics_by_id[aid]
    return out


def derive_prior_bounds(
    pack: dict[str, Any],
    *,
    param_names: list[str] | tuple[str, ...] | None = None,
    cold_bounds: dict[str, tuple[float, float]] | None = None,
    margin_ratio: float = 0.15,
    top_k: int = 15,
    exclude_target_le: float | None = -35.0,
    metric_key: str = "s11_db_max_in_band",
) -> dict[str, Any]:
    """Derive bounded search ranges from historical ``prior_pack`` points with anti-leakage filtering.

    Points whose recorded ``metric_key`` already meets or exceeds ``exclude_target_le``
    (e.g. ``<= -35.0`` dB when benchmarking a ``-40 dB`` target) are excluded so
    the derived box uses only earlier, looser runs and never peeks at solutions
    that already solved the strict target.
    """
    recorded = pack.get("recorded_bounds") or {}
    base_bounds: dict[str, tuple[float, float]] = {}
    if cold_bounds:
        for k, (lo, hi) in cold_bounds.items():
            base_bounds[k] = (float(lo), float(hi))
    for k, span in recorded.items():
        if isinstance(span, dict) and _is_num(span.get("low")) and _is_num(span.get("high")):
            if k not in base_bounds:
                base_bounds[k] = (float(span["low"]), float(span["high"]))

    target_params = list(param_names) if param_names else list(base_bounds.keys())
    stats = {"given": 0, "excluded_leakage": 0, "excluded_incomplete": 0, "kept": 0}
    candidates: list[dict[str, Any]] = []
    for pt in pack.get("points") or []:
        stats["given"] += 1
        metrics = pt.get("metrics") or {}
        metric_val = metrics.get(metric_key)
        if exclude_target_le is not None and _is_num(metric_val) and float(metric_val) <= float(exclude_target_le):
            stats["excluded_leakage"] += 1
            continue
        params = pt.get("params") or {}
        if not all(_is_num(params.get(name)) for name in target_params):
            stats["excluded_incomplete"] += 1
            continue
        cost_val = float(pt["cost"]) if _is_num(pt.get("cost")) else float("inf")
        sort_metric = float(metric_val) if _is_num(metric_val) else cost_val
        candidates.append({"point": pt, "cost": cost_val, "metric": sort_metric})

    candidates.sort(key=lambda item: (item["cost"], item["metric"], str(item["point"].get("asset_id") or "")))
    chosen = candidates[: max(top_k, 1)]
    stats["kept"] = len(chosen)

    derived: dict[str, dict[str, float]] = {}
    if not chosen:
        for name in target_params:
            if name in base_bounds:
                lo, hi = base_bounds[name]
                derived[name] = {"low": round(lo, 6), "high": round(hi, 6)}
        return {"bounds": derived, "fallback": True, "stats": stats, "sources": []}

    for name in target_params:
        vals = [float(item["point"]["params"][name]) for item in chosen]
        vmin, vmax = min(vals), max(vals)
        span = vmax - vmin
        rec = recorded.get(name)
        if isinstance(rec, dict) and _is_num(rec.get("low")) and _is_num(rec.get("high")):
            clip_lo, clip_hi = float(rec["low"]), float(rec["high"])
        elif name in base_bounds:
            clip_lo, clip_hi = base_bounds[name]
        else:
            clip_lo, clip_hi = -float("inf"), float("inf")
        box_w = (clip_hi - clip_lo) if math.isfinite(clip_hi - clip_lo) else max(span, 1.0)
        pad = float(margin_ratio) * max(span, 0.05 * box_w)
        lo = max(clip_lo, vmin - pad)
        hi = min(clip_hi, vmax + pad)
        derived[name] = {"low": round(lo, 6), "high": round(hi, 6)}

    sources = sorted({
        str(item["point"].get("run_id") or item["point"].get("asset_id") or "")
        for item in chosen
        if item["point"].get("run_id") or item["point"].get("asset_id")
    })
    return {"bounds": derived, "fallback": False, "stats": stats, "sources": sources[:20]}


@dataclass
class ArmRun:
    arm: str
    seed: int
    bounds: dict[str, dict[str, float]]
    seconds: float
    trials: int
    costs: list[float]
    best_cost: float | None
    best_s11_db: float | None
    trials_to_target: int | None
    params_history: list[dict[str, float]] = field(default_factory=list)
    run_id: str | None = None
    refusals: int = 0


def summarize_pairs(pairs: list[dict[str, Any]], *, target: float = 0.0) -> dict[str, Any]:
    """Compare paired ``cold_wide`` vs ``prior_bounded`` runs across metrics and budget-to-target."""
    cold_bests, prior_bests = [], []
    cold_s11s, prior_s11s = [], []
    cold_hits, prior_hits = 0, 0
    cold_secs, prior_secs = [], []
    wins = ties = losses = 0
    for pair in pairs:
        c = pair["cold_wide"]
        p = pair["prior_bounded"]
        if _is_num(c.get("best_cost")) and _is_num(p.get("best_cost")):
            cb, pb = float(c["best_cost"]), float(p["best_cost"])
            cold_bests.append(cb)
            prior_bests.append(pb)
            if pb < cb - 1e-6:
                wins += 1
            elif cb < pb - 1e-6:
                losses += 1
            else:
                ties += 1
        if _is_num(c.get("best_s11_db")):
            cold_s11s.append(float(c["best_s11_db"]))
        if _is_num(p.get("best_s11_db")):
            prior_s11s.append(float(p["best_s11_db"]))
        if c.get("trials_to_target") is not None:
            cold_hits += 1
        if p.get("trials_to_target") is not None:
            prior_hits += 1
        cold_secs.append(float(c.get("seconds") or 0.0))
        prior_secs.append(float(p.get("seconds") or 0.0))

    return {
        "pairs": len(pairs),
        "target_cost": target,
        "wins_by_best_cost": wins,
        "ties_by_best_cost": ties,
        "losses_by_best_cost": losses,
        "cold_wide": {
            "reached_target": cold_hits,
            "best_cost_mean": round(statistics.mean(cold_bests), 4) if cold_bests else None,
            "best_cost_median": round(statistics.median(cold_bests), 4) if cold_bests else None,
            "best_s11_mean": round(statistics.mean(cold_s11s), 4) if cold_s11s else None,
            "best_s11_median": round(statistics.median(cold_s11s), 4) if cold_s11s else None,
            "seconds_mean": round(statistics.mean(cold_secs), 2) if cold_secs else None,
        },
        "prior_bounded": {
            "reached_target": prior_hits,
            "best_cost_mean": round(statistics.mean(prior_bests), 4) if prior_bests else None,
            "best_cost_median": round(statistics.median(prior_bests), 4) if prior_bests else None,
            "best_s11_mean": round(statistics.mean(prior_s11s), 4) if prior_s11s else None,
            "best_s11_median": round(statistics.median(prior_s11s), 4) if prior_s11s else None,
            "seconds_mean": round(statistics.mean(prior_secs), 2) if prior_secs else None,
        },
    }


def _bounded_recipe(recipe_raw: dict[str, Any], bounds: dict[str, dict[str, float]]) -> str:
    cfg = copy.deepcopy(recipe_raw)
    opt_params = cfg.setdefault("optimization", {}).setdefault("params", {})
    init_params = cfg.get("params") or {}
    for name, span in bounds.items():
        opt_params[name] = {"low": float(span["low"]), "high": float(span["high"])}
        if name in init_params and isinstance(init_params[name], dict) and _is_num(init_params[name].get("value")):
            val = float(init_params[name]["value"])
            if val < span["low"] or val > span["high"]:
                init_params[name]["value"] = round((span["low"] + span["high"]) / 2.0, 4)
    return yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True)


def portable(text: str) -> bool:
    """Ensure the output mentions no local drive path."""
    return not _LOCAL_PATH.search(text)


def render_markdown(report: dict[str, Any]) -> str:
    s = report["summary"]
    cw, pb = s["cold_wide"], s["prior_bounded"]
    lines = [
        f"# Range-prior benchmark ({report['tag']})",
        "",
        f"- Model: `{report['task']['model']}` (`adapter={report['adapter']}`), pairs={report['pairs']}, budget={report['budget']} trials/arm.",
        f"- Cold box: `{report['cold_bounds']}`",
        f"- Prior-derived box: `{report['prior_bounds']}` (excluded_leakage={report['prior_stats']['excluded_leakage']}, kept={report['prior_stats']['kept']})",
        f"- rfauto commit: `{report.get('rfauto_commit') or 'unknown'}` | guard refused writes: `{report['guard_refusals']}` across `{report['guard_calls']}` calls.",
        "",
        "## Summary",
        "",
        "| Arm | Reached target | Best cost median (mean) | Best S11 max in-band median (mean) | Mean wall seconds |",
        "|---|---|---|---|---|",
        f"| cold_wide | {cw['reached_target']}/{s['pairs']} | {cw['best_cost_median']} ({cw['best_cost_mean']}) | {cw['best_s11_median']} ({cw['best_s11_mean']}) dB | {cw['seconds_mean']} s |",
        f"| prior_bounded | {pb['reached_target']}/{s['pairs']} | {pb['best_cost_median']} ({pb['best_cost_mean']}) | {pb['best_s11_median']} ({pb['best_s11_mean']}) dB | {pb['seconds_mean']} s |",
        "",
        f"Pairwise best-cost comparison (`prior_bounded` vs `cold_wide`): **{s['wins_by_best_cost']} wins / {s['ties_by_best_cost']} ties / {s['losses_by_best_cost']} losses**.",
        "",
        "## Per-pair breakdown",
        "",
        "| Pair | Seed | Cold best cost (best S11 dB) | Prior best cost (best S11 dB) | Prior params tried |",
        "|---|---|---|---|---|",
    ]
    for idx, pair in enumerate(report["pair_records"], 1):
        c, p = pair["cold_wide"], pair["prior_bounded"]
        p_ws = ", ".join(str(round(pt.get("w_mm", 0.0), 4)) for pt in p.get("params_history", []))
        lines.append(
            f"| {idx} | {c['seed']} | {c['best_cost']} ({c['best_s11_db']} dB) | "
            f"{p['best_cost']} ({p['best_s11_db']} dB) | {p_ws} |"
        )
    lines.append("")
    return "\n".join(lines)


def _run_arm(
    cli: RfautoCLI,
    recipe_raw: dict[str, Any],
    *,
    arm_name: str,
    bounds: dict[str, dict[str, float]],
    adapter: str,
    budget: int,
    seed: int,
    where: str,
    target_cost: float,
) -> ArmRun:
    folder = cli.workdir / where
    folder.mkdir(parents=True, exist_ok=True)
    recipe_path = folder / "recipe.yaml"
    recipe_path.write_text(_bounded_recipe(recipe_raw, bounds), encoding="utf-8")
    call = cli.tune(recipe_path, adapter=adapter, max_trials=budget, study=f"rp_{where}_s{seed}", seed=seed, where=where)
    run_dir = call.run_dir
    if run_dir is None and isinstance(call.envelope, dict) and call.envelope.get("run_dir"):
        run_dir = Path(str(call.envelope["run_dir"]))
    trials = trials_of(run_dir) if run_dir else []
    costs = [float(t["cost"]) for t in trials if _is_num(t.get("cost"))]
    s11s = [
        float((t.get("metrics") or {}).get("s11_db_max_in_band"))
        for t in trials
        if _is_num((t.get("metrics") or {}).get("s11_db_max_in_band"))
    ]
    params_hist = [
        {k: round(float(v), 6) for k, v in (t.get("params") or {}).items() if _is_num(v)}
        for t in trials
    ]
    meta = run_meta(run_dir)
    return ArmRun(
        arm=arm_name,
        seed=seed,
        bounds=bounds,
        seconds=round(call.seconds, 2),
        trials=len(trials),
        costs=[round(c, 4) for c in costs],
        best_cost=round(min(costs), 4) if costs else None,
        best_s11_db=round(min(s11s), 4) if s11s else None,
        trials_to_target=to_target(costs, target_cost),
        params_history=params_hist,
        run_id=meta.get("run_id") or (call.envelope or {}).get("run_id"),
        refusals=len(call.refusals),
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Run range-prior vs cold-box paired experiment.")
    p.add_argument("--library", required=True)
    p.add_argument("--rfauto-python", required=True)
    p.add_argument("--rfauto-home", required=True)
    p.add_argument("--recipe", required=True)
    p.add_argument("--work", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--tag", default="mline_2g5_40db_openems_range_prior")
    p.add_argument("--adapter", default="openems")
    p.add_argument("--pairs", type=int, default=4)
    p.add_argument("--budget", type=int, default=6)
    p.add_argument("--margin-ratio", type=float, default=0.15)
    p.add_argument("--top-k", type=int, default=15)
    p.add_argument("--exclude-target-le", type=float, default=-35.0)
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    recipe_raw = yaml.safe_load(Path(args.recipe).read_text(encoding="utf-8"))
    cold_opt = recipe_raw.get("optimization", {}).get("params", {})
    cold_bounds_tuples = {k: (float(v["low"]), float(v["high"])) for k, v in cold_opt.items()}
    cold_bounds = {k: {"low": v[0], "high": v[1]} for k, v in cold_bounds_tuples.items()}

    store = Store.open(Path(args.library) / "dkb.sqlite3")
    raw_pack = prior_pack(store, str(recipe_raw["model"]), f0_ghz=2.5, top_k=500, allow_fake=False)
    enriched = enrich_pack_metrics(store, raw_pack)
    store.close()

    derived = derive_prior_bounds(
        enriched,
        param_names=list(cold_bounds.keys()),
        cold_bounds=cold_bounds_tuples,
        margin_ratio=args.margin_ratio,
        top_k=args.top_k,
        exclude_target_le=args.exclude_target_le,
    )
    prior_bounds = derived["bounds"]
    print(f"Cold bounds: {cold_bounds}", flush=True)
    print(f"Prior bounds: {prior_bounds} (stats={derived['stats']})", flush=True)

    rfauto_home = Path(args.rfauto_home)
    head_before = repository_head(rfauto_home)
    work_dir = Path(args.work)
    work_dir.mkdir(parents=True, exist_ok=True)
    cli = RfautoCLI(python=args.rfauto_python, workdir=work_dir, protected=[str(rfauto_home)])
    ckpt_path = work_dir / "checkpoint.json"

    seeds = list(DEFAULT_SEEDS[: args.pairs])
    while len(seeds) < args.pairs:
        seeds.append(101 * (len(seeds) + 1))

    pair_records: list[dict[str, Any]] = []
    for idx, seed in enumerate(seeds, 1):
        t0 = time.perf_counter()
        print(f"\n--- Pair {idx}/{args.pairs} (seed={seed}) ---", flush=True)
        cold_res = _run_arm(
            cli, recipe_raw, arm_name="cold_wide", bounds=cold_bounds, adapter=args.adapter,
            budget=args.budget, seed=seed, where=f"pair_{idx}_cold", target_cost=0.0,
        )
        print(f"  cold_wide    : best_cost={cold_res.best_cost} best_s11={cold_res.best_s11_db}dB ({cold_res.seconds}s)", flush=True)
        prior_res = _run_arm(
            cli, recipe_raw, arm_name="prior_bounded", bounds=prior_bounds, adapter=args.adapter,
            budget=args.budget, seed=seed, where=f"pair_{idx}_prior", target_cost=0.0,
        )
        print(f"  prior_bounded: best_cost={prior_res.best_cost} best_s11={prior_res.best_s11_db}dB ({prior_res.seconds}s)", flush=True)
        pair_records.append({"pair": idx, "cold_wide": asdict(cold_res), "prior_bounded": asdict(prior_res),
                             "pair_seconds": round(time.perf_counter() - t0, 2)})
        ckpt_path.write_text(json.dumps(pair_records, indent=2, ensure_ascii=False), encoding="utf-8")

    head_after = repository_head(rfauto_home)
    rfauto_commit = head_before if head_before == head_after else None
    report = {
        "tag": args.tag,
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "design_kb_version": design_kb.__version__,
        "rfauto_commit": rfauto_commit,
        "adapter": args.adapter,
        "pairs": args.pairs,
        "budget": args.budget,
        "task": {"model": recipe_raw["model"], "objectives": recipe_raw["objectives"]},
        "cold_bounds": cold_bounds,
        "prior_bounds": prior_bounds,
        "prior_stats": derived["stats"],
        "guard_refusals": len(_refusals(cli.guard_log)),
        "guard_calls": len(cli.calls),
        "summary": summarize_pairs(pair_records, target=0.0),
        "pair_records": pair_records,
    }
    safe = json.loads(json.dumps(redact(report), ensure_ascii=False, default=str))
    text_json = json.dumps(safe, indent=2, ensure_ascii=False)
    text_md = render_markdown(safe)
    if not portable(text_json) or not portable(text_md):
        raise SystemExit("refused to write benchmark report containing a local path")
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / f"{args.tag}.json").write_text(text_json, encoding="utf-8")
    (out_dir / f"{args.tag}.md").write_text(text_md, encoding="utf-8")
    print(f"\nWrote {args.tag}.json and {args.tag}.md; guard_refusals={report['guard_refusals']}", flush=True)


if __name__ == "__main__":
    main()
