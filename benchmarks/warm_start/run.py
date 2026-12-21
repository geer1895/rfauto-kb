"""Run the warm-start benchmark against a real rfauto installation.

    python -m benchmarks.warm_start.run \\
        --rfauto-python <interpreter that has rfauto> \\
        --rfauto-home <the rfauto repository, which stays read-only> \\
        --work <scratch folder> --out <results folder> --recipe <the task>

The question: does a tuning run that starts from a few points of earlier runs
of the same task reach a target in fewer evaluations than a cold run?

Per pair:

1. **History.** A few tuning runs of the task, made now, by the rfauto that is
   installed. Every pair gets its own. rfauto's warm start has no seed, so
   with one history for all pairs the warm runs would all be the same run.
2. **Three runs with the same budget.** ``cold`` is plain tuning. ``prior``
   starts from the few cheapest history points that have not reached the
   target. ``random`` starts from as many random points of the search box,
   each evaluated once beforehand so that it has a recorded cost.
3. **Checks, right after each call.** The run folder exists and holds the
   number of trials asked for. A warm run took the points it was given, and
   they were its first trials. Nothing tried to write into the rfauto
   repository.
4. **History is consistent with the channel.** The analytic channel draws a
   small variation for every evaluation, so a recorded cost is not expected
   back to the last digit: it depends on how many evaluations came before it
   in its own run. The benchmark measures how far one point's cost moves
   (``measure_spread``) and accepts the history if the costs it recorded are
   within twice that movement of what the warm runs measured.

A warm start has no seed. Every warm run of one recipe therefore contains the
same few random trials after the points it was given, trial for trial. The
``random`` arm has them too, which is one more reason to read the ``prior``
arm against it and not against ``cold`` alone. A target that those shared
trials reach is reached by every warm run at the same evaluation whatever the
history; the report says so when it is.

Every rfauto call runs in a scratch folder of its own, as a separate process,
with the write guard loaded. Nothing here imports rfauto.

``--pilot N`` runs N long cold runs and reports how fast the cost falls, then
stops. That is for choosing a budget and a target, before the pairs: a target
that no cold run reaches compares nothing, and neither does one that every
cold run reaches at once.
"""

from __future__ import annotations

import argparse
import json
import math
import platform
import random
import re
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

import design_kb
from benchmarks.warm_start.protocol import (
    ArmRecord,
    Point,
    paired_summary,
    point_payloads,
    random_points,
    reach_table,
    region_of,
    select_prior,
    spread_of,
    to_target,
    write_carrier_run,
)
from benchmarks.warm_start.rfauto_cli import (
    Call,
    RfautoCLI,
    RfautoError,
    repository_head,
    run_meta,
    start_check,
    trials_of,
)
from design_kb.connectors.rfauto_common import redact

PILOT_THRESHOLDS = (0.0, 1.0, 2.0, 2.4, 2.45, 2.5, 2.55, 2.6, 2.7, 2.8, 3.0, 4.0, 6.0, 10.0)
PILOT_BUDGETS = (10, 15, 20, 25, 30, 40, 50, 60, 90, 120, 200, 300)
_LOCAL_PATH = re.compile(r"[A-Za-z]:[\\/]")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="warm-start benchmark", description=__doc__.split("\n\n")[0])
    parser.add_argument("--rfauto-python", help="Interpreter that has rfauto installed.")
    parser.add_argument("--rfauto-home", help="The rfauto repository. It is only read.")
    parser.add_argument("--work", help="Scratch folder for rfauto's run folders.")
    parser.add_argument("--out", help="Where the results are written.")
    parser.add_argument("--recipe", help="The tuning task.")
    parser.add_argument("--rerender", help="A finished run's JSON: rebuild its Markdown from the recorded trial "
                                           "costs with this version of the code. rfauto is not called.")
    parser.add_argument("--tag", default="wilkinson_2g4_fake", help="Prefix for study and result names.")
    parser.add_argument("--pairs", type=int, default=20)
    parser.add_argument("--budget", type=int, default=30, help="Evaluations per run, a warm start's first ones included.")
    parser.add_argument("--history-runs", type=int, default=3, help="Tuning runs that stand in for 'what was tried before'.")
    parser.add_argument("--history-trials", type=int, default=20)
    parser.add_argument("--k", type=int, default=3, help="Points a warm start begins with. rfauto's takes at most 3.")
    parser.add_argument("--target", type=float, default=0.0,
                        help="A cost at or below this has reached the target. History points at or below it are never offered.")
    parser.add_argument("--margin", type=float, default=0.0,
                        help="History points recorded within this much above the target are not offered either. The "
                             "channel's answer for a point moves from one evaluation to the next, so such a point can "
                             "come out at or below the target when evaluated again, which is no saving.")
    parser.add_argument("--seed", type=int, default=20261125)
    parser.add_argument("--adapter", default="fake", help="Solver channel.")
    parser.add_argument("--spread-points", type=int, default=8,
                        help="History points used to measure how much the channel's answer for one point moves.")
    parser.add_argument("--pilot", type=int, default=0,
                        help="Only run this many long cold runs and report how fast the cost falls: for sizing the experiment.")
    parser.add_argument("--pilot-trials", type=int, default=150)
    args = parser.parse_args(argv)
    if not args.rerender and not all((args.rfauto_python, args.rfauto_home, args.work, args.out, args.recipe)):
        parser.error("--rfauto-python, --rfauto-home, --work, --out and --recipe are required unless --rerender is given")
    if not 1 <= args.k <= 3:
        parser.error("--k must be between 1 and 3: rfauto's warm start takes at most three points")
    if not args.rerender and not args.pilot and args.pairs < 1:
        parser.error("--pairs must be at least 1")
    if args.budget < 1:
        parser.error("--budget must be at least 1")
    return args


def rerender(path: Path) -> int:
    """Rebuild a finished run's report with this version of the code, from what was recorded."""
    report = json.loads(path.read_text(encoding="utf-8"))
    report["settings"].setdefault("margin", 0.0)
    report.setdefault("rfauto", {}).setdefault("commit", report["rfauto"].get("commit_at_start"))
    report["rfauto"].setdefault("git_sha_written_by_tool", [])
    pairs = report.get("pairs", [])
    target = float(report["settings"]["target"])
    budget = int(report["settings"]["budget"])

    def record(saved: dict[str, Any]) -> ArmRecord:
        return ArmRecord(
            saved["study"],
            saved["run_id"],
            saved["costs"],
            start_check=saved.get("start_check") or {},
        )

    summary: dict[str, Any] = {}
    cold_records = [record(pair["cold"]) for pair in pairs if pair.get("cold")]
    if cold_records:
        summary["cold"] = cold_summary(cold_records, target=target)
    for name in ("prior", "random"):
        present = [
            (record(pair["cold"]), record(pair[name]))
            for pair in pairs
            if pair.get("cold") and pair.get(name)
        ]
        if present:
            arm_sum = paired_summary(
                [cold_rec for cold_rec, _ in present],
                [arm_rec for _, arm_rec in present],
                target=target,
                budget=budget,
            )
            arm_sum["pairs_without_arm"] = len(pairs) - len(present)
            prev_offered = (report.get("summary") or {}).get(name, {}).get("reached_on_offered_point")
            computed_offered = sum(
                1
                for _, arm_rec in present
                if any(cost is not None and cost <= target for cost in (arm_rec.start_check or {}).get("costs", []))
            )
            has_start_check = any((arm_rec.start_check or {}).get("costs") for _, arm_rec in present)
            arm_sum["reached_on_offered_point"] = (
                computed_offered if has_start_check else (prev_offered if prev_offered is not None else 0)
            )
            summary[name] = arm_sum
    both = [
        (record(pair["random"]), record(pair["prior"]))
        for pair in pairs
        if pair.get("random") and pair.get("prior")
    ]
    if both:
        summary["prior_against_random"] = paired_summary(
            [random_rec for random_rec, _ in both],
            [prior_rec for _, prior_rec in both],
            target=target,
            budget=budget,
        )
    report["summary"] = summary
    write(path.parent, path.stem, report)
    print(markdown(report))
    return 0


@dataclass
class Pair:
    index: int
    cold: ArmRecord
    history_points: list[Point] = field(default_factory=list, repr=False)  # not written to the report
    history_meta: dict[str, Any] = field(default_factory=dict, repr=False)  # the first history run's meta.json
    history: dict[str, Any] = field(default_factory=dict)
    offered_costs: list[float] = field(default_factory=list)  # what history recorded for the points offered
    prior: ArmRecord | None = None
    random: ArmRecord | None = None
    prior_selection: dict[str, int] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.rerender:
        return rerender(Path(args.rerender))
    # rfauto runs from a scratch folder, so the recipe has to be an absolute path.
    args.recipe = str(Path(args.recipe).resolve())
    work = Path(args.work)
    work.mkdir(parents=True, exist_ok=True)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    recipe = yaml.safe_load(Path(args.recipe).read_text(encoding="utf-8"))
    recipe_text = Path(args.recipe).read_text(encoding="utf-8")
    bounds = {
        name: (float(spec["low"]), float(spec["high"]))
        for name, spec in recipe["optimization"]["params"].items()
    }
    cli = RfautoCLI(args.rfauto_python, work, protected=[args.rfauto_home])
    started = time.perf_counter()
    # The report is written to a repository that anyone can read: no path of this machine goes in.
    shown = {key: value for key, value in vars(args).items()
             if key not in ("rfauto_python", "rfauto_home", "work", "out")}
    shown["recipe"] = Path(args.recipe).name
    report: dict[str, Any] = {
        "benchmark": "warm-start, paired arms" if not args.pilot else "warm-start pilot: how fast a cold run improves",
        "channel": args.adapter,
        "task": {
            "model": str(recipe["model"]), "objectives": recipe.get("objectives"),
            "bounds": {name: {"low": low, "high": high} for name, (low, high) in bounds.items()},
        },
        "settings": shown,
        "design_kb_version": design_kb.__version__,
        "python": platform.python_version(),
        "started_at": datetime.now(UTC).isoformat(timespec="seconds"),
        # Which revision of rfauto is being measured, read from its own repository before anything runs.
        "rfauto": {"commit_at_start": repository_head(Path(args.rfauto_home))},
        "status": "running",
    }
    pairs: list[Pair] = []
    code = 0
    try:
        if args.pilot:
            report.update(pilot(args, cli))
            report["status"] = "done"
        else:
            for index in range(1, args.pairs + 1):
                pair = run_pair(args, cli, index, recipe, recipe_text, bounds)
                pairs.append(pair)
                if index == 1:
                    # Measured once, on the first pair's history: it is a property of the channel.
                    report["channel_movement"] = measure_spread(
                        args, cli, pair.history_points, bounds, recipe, recipe_text, pair.history_meta,
                    )
                print(f"pair {index}/{args.pairs} done", file=sys.stderr, flush=True)
            report["history_check"] = history_check(pairs, report.get("channel_movement") or {"largest_move": 0.0, "took_every_point": False})
            report["status"] = status_of(report["history_check"], report.get("channel_movement") or {"largest_move": 0.0, "took_every_point": False})
            code = 0 if report["status"] == "done" else 2
    except RfautoError as exc:
        report["status"] = f"failed: {exc}"
        report["rfauto_output_tail"] = exc.output[-2000:]
        print(f"rfauto call failed: {exc}", file=sys.stderr)
        code = 3
    if not args.pilot:
        finish(report, args, cli, pairs, started)
    report["rfauto"] = tool_versions(report, cli, args)
    write(out, args.tag, report)
    print(markdown(report))
    return code


def tool_versions(report: dict[str, Any], cli: RfautoCLI, args: argparse.Namespace) -> dict[str, Any]:
    """Which revision of rfauto ran, and what it wrote down as its revision.

    The commit is read from rfauto's own repository before and after. If the
    two differ, its owner committed while the benchmark ran and no single
    revision describes the run. What rfauto wrote into its records as
    ``git_sha`` is kept apart: it is the head of the repository around the
    working folder, which here is not rfauto's.
    """
    before = report["rfauto"].get("commit_at_start")
    after = repository_head(Path(args.rfauto_home))
    written = sorted({
        run_meta(call.run_dir).get("git_sha") for call in cli.calls if call.run_dir is not None
    } - {None})
    return {
        **report["rfauto"], "commit_at_end": after,
        "commit": before if before == after else None,
        "git_sha_written_by_tool": written,
    }


def finish(report: dict[str, Any], args: argparse.Namespace, cli: RfautoCLI, pairs: list[Pair],
           started: float) -> None:
    """Summaries over the pairs that ran; called on success and on failure alike."""
    report["pairs"] = [pair_data(pair) for pair in pairs]
    cold = [pair.cold for pair in pairs]
    summary: dict[str, Any] = {"cold": cold_summary(cold, target=args.target)}
    for name in ("prior", "random"):
        present = [(pair.cold, getattr(pair, name)) for pair in pairs if getattr(pair, name) is not None]
        if present:
            summary[name] = paired_summary(
                [cold_record for cold_record, _ in present], [arm for _, arm in present],
                target=args.target, budget=args.budget,
            )
            summary[name]["pairs_without_arm"] = len(pairs) - len(present)
            summary[name]["reached_on_offered_point"] = sum(
                1 for _, arm in present
                if any(cost is not None and cost <= args.target for cost in arm.start_check.get("costs", []))
            )
    both = [(pair.random, pair.prior) for pair in pairs if pair.prior is not None and pair.random is not None]
    if both:
        # The control: history is worth something only if it beats the same warm start from points
        # that carry nothing.
        summary["prior_against_random"] = paired_summary(
            [random_record for random_record, _ in both], [prior for _, prior in both],
            target=args.target, budget=args.budget,
        )
    report["summary"] = summary
    report["shared_trials"] = shared_trials(pairs, args.k)
    histories = [pair.history for pair in pairs]
    report["history"] = {
        "pairs": len(histories),
        "points": sum(item["points"] for item in histories),
        "at_or_below_target": sum(item["at_or_below_target"] for item in histories),
        "within_margin": sum(item.get("within_margin", 0) for item in histories),
        "best_above_target_median": median(
            [item["best_above_target"] for item in histories if item["best_above_target"] is not None]),
        "target_region": merged_regions(histories),
    }
    report["rfauto"] = {
        **report.get("rfauto", {}),
        "versions": versions_of(pairs[0].history_meta if pairs else None),
    }
    report["guard"] = {"calls": len(cli.calls), "refused_writes": sum(len(call.refusals) for call in cli.calls)}
    report["reused_evaluations"] = sum(
        record.cache_hits for pair in pairs for record in (pair.cold, pair.prior, pair.random) if record is not None
    )
    report["seconds"] = round(time.perf_counter() - started, 1)


def merged_regions(histories: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Where the histories reached the target, taken together over the pairs."""
    merged: dict[str, Any] | None = None
    for item in histories:
        region = item.get("target_region")
        if not region:
            continue
        merged = merged or {"pairs": 0}
        merged["pairs"] += 1
        for name, span in region.items():
            if name == "n":
                continue
            current = merged.setdefault(
                name, {"min": span["min"], "max": span["max"], "on_lower_edge": False, "on_upper_edge": False}
            )
            current["min"] = min(current["min"], span["min"])
            current["max"] = max(current["max"], span["max"])
            current["on_lower_edge"] = current["on_lower_edge"] or span["on_lower_edge"]
            current["on_upper_edge"] = current["on_upper_edge"] or span["on_upper_edge"]
    return merged


def shared_trials(pairs: list[Pair], k: int) -> dict[str, Any]:
    """The evaluations that come after the given points in a warm run.

    A warm start has no seed, so they should be the same in every warm run.
    This reads whether they are, and how good they are: if they reach the
    target, every warm run gets there at that evaluation, history or not.
    """
    tails = [record.costs[k:10] for pair in pairs for record in (pair.prior, pair.random)
             if record is not None and len(record.costs) >= 10]
    if not tails:
        return {"runs": 0, "same_in_every_warm_run": None}
    best = min(tails[0])
    return {
        "runs": len(tails), "per_run": len(tails[0]),
        "same_in_every_warm_run": all(tail == tails[0] for tail in tails),
        "best_cost": best, "best_at_evaluation": k + tails[0].index(best) + 1,
    }


# --------------------------------------------------------------------- pilot
def pilot(args: argparse.Namespace, cli: RfautoCLI) -> dict[str, Any]:
    """Long cold runs: how fast does the best cost fall, and what do they reach?"""
    runs = [
        arm_of(cli.tune(
            args.recipe, adapter=args.adapter, max_trials=args.pilot_trials,
            study=f"{args.tag}_pilot_{index:02d}", seed=args.seed + index, where=f"pilot_{index:02d}",
        ), expect=args.pilot_trials)
        for index in range(1, args.pilot + 1)
    ]
    costs = [record.costs for record in runs]
    budgets = [budget for budget in PILOT_BUDGETS if budget <= args.pilot_trials]
    return {
        "runs": [{"seed": args.seed + index, "best_cost": min(record.costs) if record.costs else None,
                  "costs": record.costs} for index, record in enumerate(runs, start=1)],
        "reach": reach_table(costs, list(PILOT_THRESHOLDS), budgets),
        "guard": {"calls": len(cli.calls), "refused_writes": sum(len(call.refusals) for call in cli.calls)},
        "seconds": round(sum(record.seconds for record in runs), 1),
    }


# ------------------------------------------------------------------- history
def make_history(args: argparse.Namespace, cli: RfautoCLI, index: int) -> list[dict[str, Any]]:
    """This pair's 'what was tried before': tuning runs of the task."""
    runs = []
    for number in range(args.history_runs):
        call = cli.tune(
            args.recipe, adapter=args.adapter, max_trials=args.history_trials,
            study=f"{args.tag}_hist_{index:02d}_{number + 1:02d}",
            seed=args.seed + 1000 + 10 * index + number, where=f"hist_{index:02d}_{number + 1:02d}",
        )
        runs.append({
            "meta": run_meta(call.run_dir),
            "trials": trials_of(call.run_dir) if call.run_dir else [],
        })
        if len(runs[-1]["trials"]) != args.history_trials:
            raise RfautoError(
                f"history run {number + 1} of pair {index} recorded {len(runs[-1]['trials'])} trials "
                f"where {args.history_trials} were asked for", call.envelope, call.output,
            )
    return runs


def points_of(runs: list[dict[str, Any]], study_prefix: str) -> list[Point]:
    points = []
    for number, run in enumerate(runs, start=1):
        for trial in run["trials"]:
            if _is_number(trial.get("cost")) and isinstance(trial.get("params"), dict):
                points.append(Point(
                    params=trial["params"], cost=float(trial["cost"]), metrics=trial.get("metrics") or {},
                    run_id=str(run["meta"].get("run_id", f"{study_prefix}_{number}")),
                    trial_number=int(trial["trial_number"]) if _is_number(trial.get("trial_number")) else 0,
                    study=run["meta"].get("study_name"),
                ))
    return points


def versions_of(a_history_run_meta: dict[str, Any] | None) -> dict[str, Any]:
    meta = a_history_run_meta or {}
    return {key: meta.get(key) for key in ("package_version", "plugin_version", "aedt_version")}


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _sanitize_json(value: Any) -> Any:
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {str(k): _sanitize_json(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_json(v) for v in value]
    return value


# --------------------------------------------------------------------- pairs
def run_pair(
    args: argparse.Namespace, cli: RfautoCLI, index: int, recipe: dict, recipe_text: str,
    bounds: dict[str, tuple[float, float]],
) -> Pair:
    history_runs = make_history(args, cli, index)
    history = points_of(history_runs, "history")
    pair = Pair(
        index=index, history_points=history, history_meta=history_runs[0]["meta"],
        history={
            "runs": len(history_runs), "points": len(history),
            "at_or_below_target": sum(1 for point in history if point.cost <= args.target),
            "best_above_target": None,
        },
        cold=arm_of(cli.tune(
            args.recipe, adapter=args.adapter, max_trials=args.budget,
            study=f"{args.tag}_cold_{index:02d}", seed=args.seed + 2000 + index, where=f"cold_{index:02d}",
        ), expect=args.budget),
    )
    offer, pair.prior_selection = select_prior(
        history, bounds, target=args.target, k=args.k, margin=args.margin
    )
    pair.history["target_region"] = region_of(history, args.target, bounds)
    pair.history["within_margin"] = pair.prior_selection["within_margin"]
    pair.offered_costs = [point.cost for point in offer]
    pair.history["best_above_target"] = offer[0].cost if offer else None
    if offer:
        pair.prior = warm_run(
            args, cli, "prior", index, point_payloads(offer), recipe, recipe_text, pair.history_meta,
            budget=args.budget,
        )
    else:
        pair.notes.append("prior: the history has no point above the target inside the search box")
    rng = random.Random(args.seed + 500 + index)
    carried = []
    for number, params in enumerate(random_points(bounds, args.k, rng)):
        call = cli.evaluate(
            with_params(recipe, params), f"random_{index:02d}_{number}", adapter=args.adapter,
            where=f"random_point_{index:02d}_{number}",
        )
        cost = evaluated_cost(call)
        if cost is None:
            raise RfautoError("a random point could not be evaluated", call.envelope, call.output)
        carried.append({"params": params, "cost": cost, "metrics": {}, "run_id": None, "trial_number": number})
    pair.random = warm_run(
        args, cli, "random", index, carried, recipe, recipe_text, pair.history_meta, budget=args.budget,
    )
    return pair


def warm_run(
    args: argparse.Namespace, cli: RfautoCLI, name: str, index: int, points: list[dict[str, Any]],
    recipe: dict, recipe_text: str, template_meta: dict[str, Any], *, budget: int,
) -> ArmRecord:
    """A tuning run that starts from the given points: carried in a run folder, made a dataset."""
    where = f"{name}_{index:02d}"
    study = f"{args.tag}_{where}"
    model = str(recipe["model"])
    carrier = write_carrier_run(
        cli.workdir / where / "runs", "carrier", study=study, seed=args.seed + index, model=model,
        points=points, template_meta=template_meta, recipe_text=recipe_text,
    )
    dataset = f"dkb_{where}"
    cli.materialize(dataset, [carrier.name], where=where)
    call = cli.warm_start(
        dataset, args.recipe, adapter=args.adapter, max_trials=budget, study=study, model=model, where=where,
    )
    record = arm_of(call, expect=budget)
    record.start_check = start_check(call.run_dir, points)
    return record


def measure_spread(
    args: argparse.Namespace, cli: RfautoCLI, history: list[Point], bounds: dict[str, tuple[float, float]],
    recipe: dict, recipe_text: str, template_meta: dict[str, Any],
) -> dict[str, Any]:
    """How much does the channel's own answer for one point move?

    The analytic channel draws a small variation for every evaluation, from a
    generator that is created once per run. So the answer for a point depends
    on how many evaluations came before it in the same run: a cost history
    recorded at the 15th trial of its run is not what the same point costs
    as the first trial of the next run.

    To see how far it moves, the cheapest points of a history are offered
    again in short runs, each in a folder of its own and each stopping once it
    has evaluated what it was given. rfauto evaluates what it is given in cost
    order and takes at most three points, so each point is offered alone
    (first evaluation), behind one cheaper point (second) and behind two
    (third). Nothing else differs between these runs. The largest difference
    between two recordings of one point is the channel's movement.
    """
    points, _ = select_prior(history, bounds, target=args.target, k=args.spread_points, margin=args.margin)
    windows: list[tuple[int, int]] = []
    for last in range(1, len(points)):
        windows.append((last, last + 1))  # alone: first evaluation
        windows.append((last - 1, last + 1))  # behind one cheaper point: second
        if last >= 2:
            windows.append((max(0, last - 2), last + 1))  # behind two: third
    costs_by_point: dict[tuple[float, ...], list[float]] = {}
    took_every_point = True
    for number, (start, stop) in enumerate(windows, start=1):
        offered = point_payloads(points[start:stop])
        record = warm_run(
            args, cli, "spread", number, offered, recipe, recipe_text, template_meta, budget=len(offered),
        )
        check = record.start_check
        took_every_point = (
            took_every_point and check["taken"] == len(offered) and check["first"] and len(record.costs) == len(offered)
        )
        for point, cost in zip(points[start:stop], check["costs"], strict=True):
            if cost is not None:
                costs_by_point.setdefault(point.vector(), []).append(cost)
    result = spread_of(costs_by_point)
    result.update({"runs": len(windows), "took_every_point": bool(windows) and took_every_point})
    return result


def history_check(pairs: list[Pair], spread: dict[str, Any]) -> dict[str, Any]:
    """Did the warm runs start with the offered points, and did history's costs hold?

    A warm run re-evaluates the points it is given. Their re-evaluated costs
    are compared with the ones history recorded. They are expected to differ a
    little, by the channel's movement, and not more than twice that.
    """
    checks = [pair.prior.start_check for pair in pairs if pair.prior is not None]
    took_all = bool(checks) and all(check["taken"] == check["offered"] and check["first"] for check in checks)
    largest = max((check["max_cost_difference"] for check in checks), default=None)
    tolerance = 2.0 * spread["largest_move"]
    return {
        "runs": len(checks),
        "took_every_point_first": took_all,
        "largest_difference": largest,
        "tolerance": tolerance,
        "consistent": (
            took_all and spread["took_every_point"] and largest is not None and largest <= tolerance
        ),
    }


def status_of(check: dict[str, Any], spread: dict[str, Any]) -> str:
    if not spread["took_every_point"]:
        return "aborted: the channel's movement could not be measured"
    if not check["runs"]:
        return "aborted: no run was started from history"
    if not check["took_every_point_first"]:
        return "aborted: a run started from history did not begin with the points it was given"
    if not check["consistent"]:
        return "aborted: history's recorded costs differ from the re-evaluated ones by more than the channel's movement"
    return "done"


def with_params(recipe: dict, params: dict[str, float]) -> str:
    copy = json.loads(json.dumps(recipe))
    target = copy.setdefault("params", {})
    for name, value in params.items():
        if isinstance(target.get(name), dict) and "value" in target[name]:
            target[name]["value"] = value
        else:
            target[name] = value
    return yaml.safe_dump(copy, allow_unicode=True, sort_keys=False)


def evaluated_cost(call: Call) -> float | None:
    path = call.run_dir / "results/metrics.json" if call.run_dir else None
    if path and path.is_file():
        metrics = json.loads(path.read_text(encoding="utf-8"))
        if _is_number(metrics.get("cost")):
            return float(metrics["cost"])
    return None


def arm_of(call: Call, *, expect: int | None = None) -> ArmRecord:
    """Read what a tuning call produced, and make sure it is what was asked for."""
    trials = trials_of(call.run_dir) if call.run_dir else []
    if expect is not None and len(trials) != expect:
        raise RfautoError(
            f"rfauto recorded {len(trials)} trials where {expect} were asked for", call.envelope, call.output,
        )
    envelope = call.envelope or {}
    meta = run_meta(call.run_dir)
    return ArmRecord(
        study=str(envelope.get("study_name") or meta.get("study_name")),
        run_id=envelope.get("run_id") or meta.get("run_id"),
        costs=[float(trial["cost"]) for trial in trials if _is_number(trial.get("cost"))],
        cache_hits=sum(1 for trial in trials if trial.get("cache_hit") is True),
        seconds=round(call.seconds, 2),
        git_sha=meta.get("git_sha"),
    )


def cold_summary(cold: list[ArmRecord], *, target: float) -> dict[str, Any]:
    reached = [to_target(record.costs, target) for record in cold]
    return {
        "pairs": len(cold),
        "trials_to_target_median": median([value for value in reached if value is not None]),
        "missed_target": sum(1 for value in reached if value is None),
        "best_cost_median": median([min(record.costs) for record in cold if record.costs]),
    }


def median(values: list[float]) -> float | None:
    ordered = sorted(values)
    n = len(ordered)
    if n == 0:
        return None
    return ordered[n // 2] if n % 2 else (ordered[n // 2 - 1] + ordered[n // 2]) / 2


def pair_data(pair: Pair) -> dict[str, Any]:
    return {
        "index": pair.index, "history": pair.history, "offered_costs": pair.offered_costs,
        "cold": asdict(pair.cold), "prior": _optional(pair.prior), "random": _optional(pair.random),
        "prior_selection": pair.prior_selection, "notes": pair.notes,
    }


def _optional(arm: ArmRecord | None) -> dict[str, Any] | None:
    return asdict(arm) if arm else None


# -------------------------------------------------------------------- report
def portable(text: str) -> bool:
    """False if the text names a place by drive letter. Such a report is not written."""
    return not _LOCAL_PATH.search(text)


def write(out: Path, tag: str, report: dict[str, Any]) -> None:
    safe = _sanitize_json(json.loads(json.dumps(redact(report), ensure_ascii=False, default=str)))
    text = json.dumps(safe, ensure_ascii=False, indent=1, allow_nan=False)
    if not portable(text):
        raise SystemExit("the report names a place on this machine; it was not written")
    (out / f"{tag}.json").write_text(text, encoding="utf-8", newline="\n")
    (out / f"{tag}.md").write_text(markdown(safe), encoding="utf-8", newline="\n")


def markdown(report: dict[str, Any]) -> str:
    if report["settings"]["pilot"]:
        return pilot_markdown(report)
    settings = report["settings"]
    budget, target, channel = settings["budget"], settings["target"], report["channel"]
    rfauto = report.get("rfauto", {})
    history = report.get("history", {})
    check, spread = report.get("history_check", {}), report.get("channel_movement", {})
    lines = [
        f"# Warm-start benchmark: {settings['tag']}", "",
        f"Status: {report['status']}.", "",
        "## Setup", "",
        f"- Task: `{report['task']['model']}` with objectives "
        f"`{json.dumps(report['task']['objectives'], ensure_ascii=False)}`.",
        "- Search box: " + ", ".join(
            f"`{name}` {spec['low']} to {spec['high']}" for name, spec in report["task"]["bounds"].items()) + ".",
        f"- Solver channel: **{channel}**." + (
            " This is the analytic stand-in: it shows whether the pipeline works, not what a full-wave solver would do."
            if channel == "fake" else ""),
        f"- Budget per run: {budget} evaluations, the {settings['k']} a warm start begins with included. "
        f"Target: cost <= {target}." + (
            f" History points recorded at up to {settings['margin']} above the target are not offered either."
            if settings.get("margin") else ""),
        f"- Pairs: {settings['pairs']} planned, {history.get('pairs', 0)} run. Each has its own history: "
        f"{settings['history_runs']} tuning runs of {settings['history_trials']} evaluations, made just before by the "
        "same rfauto.",
        f"- rfauto revision `{rfauto.get('commit') or 'not recorded: it changed during the run, or could not be read'}`"
        + (" (read from its repository; uncommitted edits cannot be seen)."
           if rfauto.get("commit") else ".")
        + f" design-kb {report['design_kb_version']}."
        + f" The revision rfauto wrote into its own run records is {rfauto.get('git_sha_written_by_tool')}: "
        "that is the head of the repository around the working folder it ran in, not its own.",
        "",
        "## Checks", "",
        f"- Warm runs from history: {check.get('runs', 0)}. "
        + ("Every one began with all the points it was given." if check.get("took_every_point_first")
           else "NOT every one began with all the points it was given."),
        f"- History against the channel: the largest difference between a cost history recorded and the cost the "
        f"warm run measured for the same point is {fmt(check.get('largest_difference'))}. The channel's own "
        f"movement, measured on {spread.get('points', '?')} points in {spread.get('runs', '?')} short runs, is "
        f"{fmt(spread.get('largest_move'))}; anything up to "
        f"{fmt(check.get('tolerance'))} is treated as that movement. "
        + ("They agree." if check.get("consistent") else "They DO NOT agree: no result below is claimed."),
        f"- Writes into the rfauto repository: {report.get('guard', {}).get('refused_writes', '?')} refused by the "
        f"guard in {report.get('guard', {}).get('calls', '?')} calls. Every call ran in a scratch folder of its own.",
        f"- Evaluations taken from a cache instead of computed: {report.get('reused_evaluations', '?')}. With a "
        "folder per run there should be none.",
        "",
    ]
    if report["status"] != "done":
        lines += ["No result is claimed: the checks above did not all pass.", ""]
    lines += ["## Result", ""]
    summary = report.get("summary", {})
    cold = summary.get("cold")
    if cold:
        lines += [
            f"Cold runs reached the target after a median of {fmt(cold['trials_to_target_median'])} evaluations; "
            f"{cold['missed_target']} of {cold['pairs']} never did. Median best cost {fmt(cold['best_cost_median'])}.",
            f"The best point history had above the target, median over the pairs: cost "
            f"{fmt(history.get('best_above_target_median'))}. {history.get('at_or_below_target', '?')} of "
            f"{history.get('points', '?')} history points were at or below the target and were never offered"
            + (f"; {history['within_margin']} more were within the margin." if history.get("within_margin") else "."),
            "",
        ]
        region = history.get("target_region")
        if region:
            edges = [f"`{name}` {spec['min']:.4g} to {spec['max']:.4g}"
                     + (" (against the lower edge of the search box)" if spec["on_lower_edge"] else "")
                     + (" (against the upper edge of the search box)" if spec["on_upper_edge"] else "")
                     for name, spec in region.items() if name != "pairs"]
            against = any(spec["on_lower_edge"] or spec["on_upper_edge"]
                          for name, spec in region.items() if name != "pairs")
            lines += [
                f"Where history reached the target, over the {region['pairs']} pair(s) whose history did: "
                + "; ".join(edges) + "."
                + (" When the solutions sit against an edge of the box, the box may be cutting them off."
                   if against else ""),
                "",
            ]
    if cold:
        lines += [
            "| Arm | Evaluations to the target: median (missed) | Saving vs cold: median (mean) | Better / same / worse "
            "| Sign test p | To the paired cold run's best: median | Saving: median (mean) | Better / same / worse "
            "| Sign test p |",
            "|---|---|---|---|---|---|---|---|---|",
        ]
        for name, label in (("prior", "warm from history"), ("random", "warm from random points")):
            if name not in summary:
                continue
            to_t, to_c = summary[name]["trials_to_target"], summary[name]["trials_to_cold_best"]
            lines.append(
                f"| {label} | {fmt(to_t['arm_median'])} ({summary[name]['missed_target']}) "
                f"| {fmt(to_t['saving_median'])} ({fmt(to_t['saving_mean'])}) | {to_t['wins']} / {to_t['ties']} / "
                f"{to_t['losses']} | {fmt(to_t['sign_test_p'])} | {fmt(to_c['arm_median'])} "
                f"| {fmt(to_c['saving_median'])} ({fmt(to_c['saving_mean'])}) | {to_c['wins']} / {to_c['ties']} / "
                f"{to_c['losses']} | {fmt(to_c['sign_test_p'])} |"
            )
        lines += [
            "",
            "A saving is the cold run's evaluations minus the arm's, within one pair; positive means the arm got "
            "there sooner. A run that never arrives counts as one evaluation past the budget, so a miss is "
            "understated: read the number of misses next to the median. The sign test is two-sided and exact, on the "
            "pairs that differ. Only pairs where the arm ran are compared.",
            "",
        ]
        offered_hits = summary.get("prior", {}).get("reached_on_offered_point", 0)
        lines += [
            f"Warm runs from history that were already at the target on a point they were given: {offered_hits}. "
            "Those points were above the target as history recorded them, and came out at or below it when "
            "evaluated again.",
            "",
        ]
        against = summary.get("prior_against_random")
        if against:
            to_r = against["trials_to_target"]
            lines += [
                "**History against the control.** Warm from history compared with warm from random points, "
                f"pair by pair: saving to the target, median {fmt(to_r['saving_median'])} and mean "
                f"{fmt(to_r['saving_mean'])} evaluations (positive means history got there sooner); history "
                f"sooner / same / later in {to_r['wins']} / {to_r['ties']} / {to_r['losses']} pairs; sign test "
                f"p {fmt(to_r['sign_test_p'])}.",
                "",
            ]
    shared = report.get("shared_trials", {})
    if shared.get("runs"):
        reaches = shared.get("best_cost") is not None and shared["best_cost"] <= target
        lines += [
            f"- After the points it is given, every warm run makes the same {shared['per_run']} evaluations "
            + ("(they were identical in every warm run here)." if shared["same_in_every_warm_run"]
               else "(they were NOT identical in every warm run here).")
            + f" Their best cost is {fmt(shared.get('best_cost'))}, at evaluation {shared.get('best_at_evaluation')}. "
            + ("**That reaches the target: every warm run gets there at that evaluation whatever its history.**"
               if reaches else "That does not reach the target."),
            "",
        ]
    lines += pair_table(report.get("pairs", []), target, budget)
    lines += [
        "## What this does not show", "",
        "- Nothing about full-wave solvers: the channel is the analytic stand-in."
        if channel == "fake" else "- Nothing about solver channels other than the one used.",
        "- Nothing about a task, band or substrate other than this one.",
        "- Nothing about history from another version of the tool: every history here was made by the version that "
        "was warm-started, moments earlier.",
        "- Nothing about a history larger than "
        f"{settings['history_runs'] * settings['history_trials']} evaluations.",
        "- A point's cost moves with its position in a run (by up to "
        f"{fmt(spread.get('largest_move'))} here), so single evaluations cannot be compared to the last digit.",
        "",
    ]
    return "\n".join(lines)


def pair_table(pairs: list[dict[str, Any]], target: float, budget: int) -> list[str]:
    if not pairs:
        return []
    lines = [
        "## Pairs", "",
        "| Pair | History: best cost above target | cold: evaluations to target, best cost | warm from history "
        "| warm from random | points offered |",
        "|---|---|---|---|---|---|",
    ]

    def cell(arm: dict[str, Any] | None) -> str:
        if not arm:
            return "-"
        first = to_target(arm["costs"], target)
        best = fmt(min(arm["costs"])) if arm["costs"] else "-"
        return f"{first if first is not None else f'>{budget}'}, {best}"

    for pair in pairs:
        offered = pair["prior_selection"].get("selected", 0)
        recorded = pair.get("offered_costs") or []
        lines.append(
            f"| {pair['index']} | {fmt(min(recorded)) if recorded else '-'} | {cell(pair['cold'])} "
            f"| {cell(pair['prior'])} | {cell(pair['random'])} | {offered} |"
        )
    return lines + [""]


def pilot_markdown(report: dict[str, Any]) -> str:
    reach = report.get("reach")
    lines = [
        f"# Pilot: how fast a cold run improves ({report['settings']['tag']})", "",
        f"Status: {report['status']}.", "",
        f"Channel **{report['channel']}**. {len(report.get('runs', []))} cold tuning runs of "
        f"{report['settings']['pilot_trials']} evaluations each, on `{report['task']['model']}`. rfauto revision "
        f"`{report.get('rfauto', {}).get('commit') or 'not recorded'}`.", "",
    ]
    if not reach:
        return "\n".join(lines)
    lines += ["Runs whose best cost got down to the row's value within the column's evaluations:", "",
              "| cost at most | " + " | ".join(str(budget) for budget in reach["budgets"]) + " |",
              "|---|" + "---|" * len(reach["budgets"])]
    for level, row in zip(reach["thresholds"], reach["reached"], strict=True):
        lines.append(f"| {level:g} | " + " | ".join(f"{count} of {reach['runs']}" for count in row) + " |")
    lines += ["", "Best cost at the end of each run: "
              + ", ".join(fmt(run["best_cost"]) for run in report.get("runs", [])), ""]
    return "\n".join(lines)


def fmt(value: float | int | None) -> str:
    if value is None:
        return "-"
    return f"{value:.3g}" if isinstance(value, float) else str(value)


if __name__ == "__main__":
    sys.exit(main())
