"""The warm-start benchmark protocol, as pure functions.

The question: when a new tuning run starts from a few historical points of the
same task, does it reach a target in fewer evaluations than a run that starts
cold?

Three arms, all on the same task, the same solver channel and the same trial
budget:

``cold``
    Plain tuning.
``prior``
    Tuning started from the ``k`` historical points with the lowest recorded
    cost among those that have *not* reached the target.
``random``
    Tuning started from ``k`` random points of the search box.

The ``prior`` arm leaves out every point that already reached the target.
Without that, the best "prior" would be the answer itself, reaching the target
on the first trial: a saving on paper and nothing more. Points between the
optimum and the target are the ones that have to be removed as well, not just
the single best one.

The ``random`` arm is the control. A warm-started run spends its first ``k``
evaluations on the points it was given, so it has ``k`` fewer random probes
than a cold run. If history carried no information, ``prior`` would behave like
``random``. Any claim of a saving has to be measured against both.

Two things seen in rfauto's ``warm-start`` shape how pairs are made:

- It takes at most three points from a dataset, those with the lowest recorded
  cost. So ``k`` is at most 3, and the carrier given to it holds exactly the
  points selected here and no others: whatever else is in it would be taken
  too, by cost.
- It has no seed. Started from the same points twice, it makes the same run,
  trial for trial. So every pair gets a history of its own; with one history
  for all pairs the ``prior`` arm would be one run, copied.
"""

from __future__ import annotations

import itertools
import json
import math
import random
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class Point:
    """One evaluated point of the task, as some run recorded it."""

    params: dict[str, float]
    cost: float
    metrics: dict[str, Any]
    run_id: str
    trial_number: int
    study: str | None = None

    def vector(self) -> tuple[float, ...]:
        return tuple(round(self.params[name], 12) for name in sorted(self.params))


def _finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def to_target(costs: list[float], target: float) -> int | None:
    """The 1-based trial at which the cost first reached the target, or None."""
    if not _finite_number(target):
        return None
    for index, cost in enumerate(costs):
        if _finite_number(cost) and float(cost) <= float(target):
            return index + 1
    return None


def best_cost(costs: list[float]) -> float | None:
    finite = [float(c) for c in costs if _finite_number(c)]
    return min(finite) if finite else None


def select_prior(
    points: list[Point],
    bounds: dict[str, tuple[float, float]],
    *,
    target: float,
    k: int,
    margin: float = 0.0,
) -> tuple[list[Point], dict[str, int]]:
    """The k cheapest in-box points that have not reached the target, or fewer.

    One entry per distinct parameter vector: the same point evaluated by two
    runs is one piece of information.

    ``margin`` keeps out points recorded just above the target as well. The
    channel's answer for a point moves a little from one evaluation to the
    next, so a point recorded just above the target can come out at or below
    it when it is evaluated again. Reaching the target that way would look
    like a saving and carry no information.
    """
    report = {"given": len(points), "at_or_below_target": 0, "within_margin": 0, "out_of_box": 0,
              "duplicate": 0}
    invalid_cost = 0
    valid_points: list[Point] = []
    for point in points:
        if not _finite_number(point.cost):
            invalid_cost += 1
            continue
        valid_points.append(point)
    kept: dict[tuple[float, ...], Point] = {}
    for point in sorted(valid_points, key=lambda item: (float(item.cost), item.run_id, item.trial_number)):
        if point.cost <= target:
            report["at_or_below_target"] += 1
            continue
        if point.cost <= target + margin:
            report["within_margin"] += 1
            continue
        if not _in_box(point.params, bounds):
            report["out_of_box"] += 1
            continue
        vector = point.vector()
        if vector in kept:
            report["duplicate"] += 1
            continue
        kept[vector] = point
    selected = list(kept.values())[: max(k, 0)]
    if invalid_cost:
        report["invalid_cost"] = invalid_cost
    report["selected"] = len(selected)
    return selected, report


def region_of(
    points: list[Point], target: float, bounds: dict[str, tuple[float, float]]
) -> dict[str, Any] | None:
    """Where the points that reached the target lie, per parameter.

    A history that solved the task says where the solutions are. When they all
    sit against an edge of the search box, the box may be cutting them off,
    which is worth knowing before anything is concluded about the search.
    """
    reached = [point for point in points if _finite_number(point.cost) and float(point.cost) <= target]
    if not reached:
        return None
    region: dict[str, Any] = {"n": len(reached)}
    for name, (low, high) in bounds.items():
        values = [float(point.params[name]) for point in reached if _finite_number(point.params.get(name))]
        if not values:
            continue
        margin = 0.01 * (high - low)
        region[name] = {
            "min": min(values), "max": max(values),
            "on_lower_edge": abs(min(values) - low) <= margin,
            "on_upper_edge": abs(max(values) - high) <= margin,
        }
    return region


def _in_box(params: dict[str, Any], bounds: dict[str, tuple[float, float]]) -> bool:
    for name, (low, high) in bounds.items():
        value = params.get(name)
        if not _finite_number(value):
            return False
        if not (_finite_number(low) and _finite_number(high)):
            return False
        if not float(low) <= float(value) <= float(high):
            return False
    return True


def random_points(bounds: dict[str, tuple[float, float]], k: int, rng: random.Random) -> list[dict[str, float]]:
    return [
        {name: rng.uniform(low, high) for name, (low, high) in sorted(bounds.items())}
        for _ in range(max(k, 0))
    ]


def reach_table(
    runs: list[list[float]], thresholds: list[float], budgets: list[int]
) -> dict[str, Any]:
    """Of the given runs, how many reached each threshold within each budget.

    For sizing an experiment: a target that no cold run reaches, or that every
    cold run reaches at once, compares nothing.
    """
    return {
        "runs": len(runs),
        "thresholds": list(thresholds),
        "budgets": list(budgets),
        "reached": [
            [sum(1 for costs in runs if any(cost <= level for cost in costs[:budget])) for budget in budgets]
            for level in thresholds
        ],
    }


def spread_of(costs_by_point: dict[tuple[float, ...], list[float]]) -> dict[str, Any]:
    """How far one point's cost moved when it was evaluated more than once.

    ``costs_by_point`` maps a parameter vector to every cost recorded for it.
    The largest difference between two recordings of one point is the spread.
    """
    moves = []
    for values in costs_by_point.values():
        moves.extend(abs(first - second) for first, second in itertools.combinations(values, 2))
    return {
        "points": sum(1 for values in costs_by_point.values() if len(values) > 1),
        "evaluations": sum(len(values) for values in costs_by_point.values()),
        "largest_move": max(moves, default=0.0),
    }


# ------------------------------------------------------------------ carriers
_META_KEPT = (
    "git_sha", "package_version", "plugin_version", "schema_version", "aedt_version",
    "ads_version", "timestamp", "python_version", "os", "solver_versions",
)


def carrier_meta(template: dict[str, Any], *, run_id: str, study: str, seed: int, model: str) -> dict[str, Any]:
    """A run's ``meta.json`` for a set of points carried over from other runs.

    Built from a real run's metadata so that every field the consumer expects
    is there. Whatever identifies the machine is not copied.
    """
    meta = {key: template[key] for key in _META_KEPT if key in template}
    meta.update({
        "run_id": run_id, "study_name": study, "seed": seed, "status": "done",
        "adapter": "fake", "model": model, "algorithm": "design-kb_warm_start_carrier",
        "timestamp": datetime.now(UTC).isoformat(),
    })
    # The tool's record of who ran it and where is not the point's; it is not carried.
    for identifying in ("user", "hostname"):
        meta.pop(identifying, None)
    return meta


def write_carrier_run(
    runs_root: Path,
    run_id: str,
    *,
    study: str,
    seed: int,
    model: str,
    points: list[dict[str, Any]],
    template_meta: dict[str, Any],
    recipe_text: str,
) -> Path:
    """Write a run folder that holds exactly the given evaluated points.

    It is a carrier and says so: the points were evaluated by other runs and are
    copied here unchanged, each with the cost its own run recorded.
    """
    folder = runs_root / run_id
    (folder / "trials").mkdir(parents=True, exist_ok=False)
    (folder / "meta.json").write_text(
        json.dumps(carrier_meta(template_meta, run_id=run_id, study=study, seed=seed, model=model), indent=1),
        encoding="utf-8",
    )
    (folder / "recipe.snapshot.yaml").write_text(recipe_text, encoding="utf-8")
    for index, point in enumerate(points):
        payload = {
            "trial_number": index,
            "params": point["params"],
            "metrics": point.get("metrics") or {},
            "cost": point["cost"],
            "carried_from": {"run_id": point.get("run_id"), "trial_number": point.get("trial_number")},
        }
        (folder / "trials" / f"trial_{index}.json").write_text(
            json.dumps(payload, indent=1), encoding="utf-8"
        )
    return folder


def point_payloads(points: list[Point]) -> list[dict[str, Any]]:
    return [asdict(point) for point in points]


# ------------------------------------------------------------------ summary
@dataclass
class ArmRecord:
    study: str
    run_id: str | None
    costs: list[float]
    cache_hits: int = 0
    seconds: float = 0.0
    start_check: dict[str, Any] = field(default_factory=dict)  # what the run made of its offered points
    git_sha: str | None = None  # the revision of the tool that ran it


def _censored(value: int | None, budget: int) -> int:
    return budget + 1 if value is None else value


def paired_summary(cold: list[ArmRecord], arm: list[ArmRecord], *, target: float, budget: int) -> dict[str, Any]:
    """Compare one arm with the cold arm, pair by pair.

    Two readings of "reached it sooner":

    - against the fixed target: the trial at which each run first had
      ``cost <= target``;
    - against the cold run of the same pair: the trial at which the arm first
      matched that cold run's best cost. This is the paired reference: the bar
      is what a cold run achieved, pair by pair.

    A run that never gets there counts as one trial past the budget. That
    understates a miss, so the number of misses is reported next to the median.
    """
    if len(cold) != len(arm):
        raise ValueError(f"paired_summary requires equal-length arms, got {len(cold)} and {len(arm)}")
    arm_ttt = [_censored(to_target(record.costs, target), budget) for record in arm]
    cold_ttt = [_censored(to_target(record.costs, target), budget) for record in cold]
    arm_to_cold_best = [
        _censored(to_target(record.costs, reference) if reference is not None else None, budget)
        for record, reference in zip(arm, (best_cost(record.costs) for record in cold), strict=True)
    ]
    cold_to_own_best = [
        record.costs.index(best) + 1 if (best := best_cost(record.costs)) is not None and best in record.costs else budget + 1
        for record in cold
    ]
    return {
        "n_pairs": len(arm),
        "trials_to_target": _versus(cold_ttt, arm_ttt),
        "trials_to_cold_best": _versus(cold_to_own_best, arm_to_cold_best),
        "missed_target": sum(1 for record in arm if to_target(record.costs, target) is None),
        "best_cost_median": _median([best for record in arm if (best := best_cost(record.costs)) is not None]),
    }


def _versus(reference: list[int], other: list[int]) -> dict[str, Any]:
    savings = [ref - own for ref, own in zip(reference, other, strict=True)]
    wins = sum(1 for value in savings if value > 0)
    losses = sum(1 for value in savings if value < 0)
    return {
        "reference_median": _median(reference),
        "arm_median": _median(other),
        "saving_median": _median(savings),
        "saving_mean": sum(savings) / len(savings) if savings else None,
        "wins": wins,
        "ties": len(savings) - wins - losses,
        "losses": losses,
        "sign_test_p": sign_test_p(wins, losses),
        "per_pair_saving": savings,
    }


def _median(values: list[float]) -> float | None:
    ordered = sorted(values)
    n = len(ordered)
    if n == 0:
        return None
    return ordered[n // 2] if n % 2 else (ordered[n // 2 - 1] + ordered[n // 2]) / 2


def sign_test_p(wins: int, losses: int) -> float | None:
    """Two-sided exact sign test on the pairs that were not ties."""
    decided = wins + losses
    if decided == 0:
        return None
    tail_sum = sum(math.comb(decided, i) for i in range(max(wins, losses), decided + 1))
    try:
        tail = math.ldexp(tail_sum, -decided)
    except OverflowError:
        # Exact log-space fallback for very large decided counts (> 1023).
        tail = math.exp(math.log(tail_sum) - decided * math.log(2.0))
    return min(1.0, 2.0 * tail)
