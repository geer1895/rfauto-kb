"""Multi-objective trade-offs between recorded metrics (Pareto fronts).

Takes recorded points (each carrying its ``params`` and ``metrics`` exactly as
some run wrote them) and orders them by non-dominated sorting with crowding
distance — the ordering NSGA-II made standard. The idea is borrowed from
pymoo (Apache-2.0) and the sensitivity-analysis literature (SALib, MIT); the
implementation here is plain NumPy, no new dependency.

What comes back is bookkeeping, not physics. Rank 0 is the set of points that
no recorded metric can improve on without another recorded metric getting
worse. The crowding distance says how isolated a point is among its rank:
``null`` marks a boundary point of its rank (an infinite distance in NSGA-II
terms). Front ranges and pairwise trade-offs are derived views of recorded
values: nothing is rescaled and no new performance number is invented. Every
returned point keeps its ``asset_id`` so each number on it can be checked
against the record it came from.

A point missing any objective metric, or carrying a non-finite one, is left
out of the analysis, counted, and reported back with the reason. A cost is
comparable only within the objective that produced it; mixing channels or
objectives in one front is the caller's decision and the caller's risk.
"""

from __future__ import annotations

import bisect
import json
import math
from typing import Any

from .priors import _is_num
from .store import Store

_DERIVED_METHOD = (
    "non_dominated_sorting_with_crowding_distance over recorded metric values; "
    "ranks, crowding and ranges are bookkeeping on recorded numbers, not physics"
)

# The pack gathers every candidate of the family when asked without a limit.
_UNCAPPED = 20000


def _parse_objectives(objectives: Any) -> list[tuple[str, str]]:
    if not isinstance(objectives, (list, tuple)) or len(objectives) < 2:
        raise ValueError("pareto analysis needs at least two objectives")
    parsed: list[tuple[str, str]] = []
    for obj in objectives:
        if not isinstance(obj, dict) or not str(obj.get("metric") or "").strip():
            raise ValueError(f"each objective needs a 'metric' name, got {obj!r}")
        direction = str(obj.get("direction") or "min").lower()
        if direction not in ("min", "max"):
            raise ValueError(f"objective direction must be 'min' or 'max', got {direction!r}")
        parsed.append((str(obj["metric"]).strip(), direction))
    return parsed


# What a point keeps beside its metrics. An objective may name a recorded metric ("cost" is the
# scalar a run was driven by) or a value inside ``metrics``.
_RECORDED_SCALARS = ("cost",)


def _metric_of(point: dict[str, Any], name: str) -> Any:
    """A recorded value by objective name: inside the point's ``metrics``, or beside them."""
    metrics = point.get("metrics")
    if isinstance(metrics, dict) and name in metrics:
        return metrics[name]
    return point.get(name) if name in _RECORDED_SCALARS else None


def _point_values(point: dict[str, Any], parsed: list[tuple[str, str]]) -> list[float] | None:
    """Objective values all turned to 'smaller is better'; None when any is unusable."""
    out: list[float] = []
    for name, direction in parsed:
        value = _metric_of(point, name)
        if not _is_num(value):
            return None
        value = float(value)
        out.append(-value if direction == "max" else value)
    return out


def _first_bad_metric(point: dict[str, Any], parsed: list[tuple[str, str]]) -> str:
    for name, _direction in parsed:
        if not _is_num(_metric_of(point, name)):
            return name
    return parsed[0][0]


def _point_label(point: dict[str, Any], index: int) -> str:
    return str(point.get("asset_id") or point.get("run_id") or f"point#{index}")


def _ranks_2d(f_mat: Any) -> list[int]:
    """Exact O(N log N) non-dominated sorting for two objectives (both minimized).

    Groups identical (x, y) vectors so duplicates always share the same rank.
    """
    n = f_mat.shape[0]
    order = sorted(range(n), key=lambda i: (float(f_mat[i, 0]), float(f_mat[i, 1])))
    ranks = [0] * n
    front_min_y: list[float] = []
    pos = 0
    while pos < n:
        x = float(f_mat[order[pos], 0])
        y = float(f_mat[order[pos], 1])
        end = pos + 1
        while end < n and float(f_mat[order[end], 0]) == x and float(f_mat[order[end], 1]) == y:
            end += 1
        # front_min_y is non-decreasing; first rank whose best y is strictly > y cannot dominate (x, y).
        r = bisect.bisect_right(front_min_y, y)
        if r == len(front_min_y):
            front_min_y.append(y)
        else:
            front_min_y[r] = y
        for k in range(pos, end):
            ranks[order[k]] = r
        pos = end
    return ranks


def _ranks_nd(f_mat: Any, np: Any) -> Any:
    """Chunked non-dominated sorting for >=3 objectives without (N, N, M) OOM broadcast."""
    n, m = f_mat.shape
    ranks = np.full(n, -1, dtype=int)
    block = max(16, min(256, int(250_000 // max(m, 1))))
    active = np.arange(n)
    rank_no = 0
    while active.size:
        cnt = active.size
        dominated = np.zeros(cnt, dtype=bool)
        act_mat = f_mat[active]
        for i_start in range(0, cnt, block):
            i_end = min(i_start + block, cnt)
            sub_i = act_mat[i_start:i_end]
            dom_chunk = np.zeros(i_end - i_start, dtype=bool)
            for j_start in range(0, cnt, block):
                j_end = min(j_start + block, cnt)
                sub_j = act_mat[j_start:j_end]
                # sub_j dominates sub_i iff all <= and any <
                le = (sub_j[:, None, :] <= sub_i[None, :, :]).all(axis=2)
                lt = (sub_j[:, None, :] < sub_i[None, :, :]).any(axis=2)
                dom_chunk |= (le & lt).any(axis=0)
                if dom_chunk.all():
                    break
            dominated[i_start:i_end] = dom_chunk
        front_mask = ~dominated
        ranks[active[front_mask]] = rank_no
        active = active[dominated]
        rank_no += 1
    return ranks


def pareto_front(points: list[dict[str, Any]], objectives: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rank every input point by non-dominated sorting with crowding distance.

    A point is ``{"params": {...}, "metrics": {...}, ...}``; an objective is
    ``{"metric": name, "direction": "min" | "max"}`` and at least two are
    needed. Returns every input point, augmented:

    - ``rank``: 0 is the Pareto front; higher ranks are progressively dominated.
    - ``crowding``: NSGA-II crowding distance within the point's rank, or
      ``None`` for a boundary point of its rank (an infinite distance).
    - ``on_front``: whether ``rank == 0``.
    - ``objective_values``: the recorded values used, per objective.
    - ``extreme_of``: objective names for which this front point is the best
      recorded value (front points only, when it is extreme of any).
    - ``excluded_reason``: set instead of ``rank`` when a metric was missing or
      non-finite; the point takes no part in the analysis.

    Output is ordered by rank, then by descending crowding (boundary points
    first within a rank); excluded points come after everything, input order.
    Pure function: the input is not mutated. Fewer points than objectives,
    duplicate points, and any number of objectives are all handled; duplicates
    share their rank (identical vectors do not dominate each other).
    """
    parsed = _parse_objectives(objectives)
    inputs = list(points)
    if not inputs:
        return []
    import numpy as np

    values: dict[int, list[float]] = {}
    raws: dict[int, dict[str, float]] = {}
    reasons: dict[int, str] = {}
    for i, pt in enumerate(inputs):
        vals = _point_values(pt, parsed)
        if vals is None:
            name = _first_bad_metric(pt, parsed)
            reasons[i] = f"objective metric {name!r} is missing or not a finite recorded number"
        else:
            values[i] = vals
            raws[i] = {name: float(_metric_of(pt, name)) for name, _d in parsed}

    idxs = sorted(values)
    n = len(idxs)
    ranks = np.full(n, -1, dtype=int)
    crowd = np.zeros(n)
    extreme_of: dict[int, list[str]] = {}
    if n:
        f_mat = np.array([values[i] for i in idxs], dtype=float)
        if f_mat.shape[1] == 2:
            ranks = np.asarray(_ranks_2d(f_mat), dtype=int)
        else:
            ranks = _ranks_nd(f_mat, np)
        for r in range(int(ranks.max()) + 1):
            members = np.flatnonzero(ranks == r)
            if members.size <= 2:
                crowd[members] = math.inf  # every member is a boundary point
                continue
            for j in range(f_mat.shape[1]):
                order = members[np.argsort(f_mat[members, j], kind="stable")]
                crowd[order[0]] = math.inf  # boundary of this rank on this objective
                crowd[order[-1]] = math.inf
                span = float(f_mat[order[-1], j] - f_mat[order[0], j])
                if span <= 0.0:
                    continue  # the whole rank shares one value here: no distance to add
                for k in range(1, order.size - 1):
                    crowd[order[k]] += float(f_mat[order[k + 1], j] - f_mat[order[k - 1], j]) / span
        front_rows = np.flatnonzero(ranks == 0)
        if front_rows.size:
            for j, (name, _d) in enumerate(parsed):
                col = f_mat[front_rows, j]
                best = float(col.min())
                tol = 1e-12 * max(1.0, abs(best))
                for row in front_rows[col <= best + tol]:
                    extreme_of.setdefault(int(row), []).append(name)

    def sort_key(row: int) -> tuple[int, int, float]:
        finite = math.isfinite(crowd[row])
        return (int(ranks[row]), 1 if finite else 0, -crowd[row] if finite else 0.0)

    out: list[dict[str, Any]] = []
    for row in sorted(range(n), key=sort_key):
        i = idxs[row]
        entry = dict(inputs[i])
        entry["rank"] = int(ranks[row])
        entry["crowding"] = round(float(crowd[row]), 6) if math.isfinite(crowd[row]) else None
        entry["on_front"] = int(ranks[row]) == 0
        entry["objective_values"] = raws[i]
        if entry["on_front"] and extreme_of.get(row):
            entry["extreme_of"] = sorted(extreme_of[row])
        out.append(entry)
    for i in sorted(reasons):
        entry = dict(inputs[i])
        entry["rank"] = None
        entry["crowding"] = None
        entry["on_front"] = False
        entry["excluded_reason"] = reasons[i]
        out.append(entry)
    return out


def pareto_front_summary(front: list[dict[str, Any]], objectives: list[dict[str, Any]]) -> dict[str, Any]:
    """Per-objective ranges on the front and the trade-off between each pair.

    ``front`` is the rank-0 part of what :func:`pareto_front` returned (raw
    points with a ``metrics`` dict work too). For each pair of objectives the
    front is projected onto the two axes, both normalised to ``[0, 1]`` with
    smaller-is-better, and classified: ``bowed_toward_ideal`` when the middle
    front points beat the straight line between the two extremes (the front
    bends toward the corner where both objectives are at their best),
    ``bowed_away_from_ideal`` when they fall short of it, ``mixed`` when both
    happen, and ``two_point_extremes`` when the pair has only two points.
    Derived, like everything here: ranges and slopes are views of recorded
    values.
    """
    parsed = _parse_objectives(objectives)
    import numpy as np

    rows: list[tuple[str, list[float]]] = []
    for i, pt in enumerate(front):
        vals = _point_values(pt, parsed)
        if vals is not None:
            rows.append((_point_label(pt, i), vals))
    per_objective: dict[str, dict[str, Any]] = {}
    if rows:
        # Recorded values for the ranges; the min/max direction flip below is only used
        # to normalise the trade-off projections to smaller-is-better.
        f_rec = np.array([
            [float(_metric_of(pt, name)) for name, _d in parsed]
            for pt in front
            if _point_values(pt, parsed) is not None
        ], dtype=float)
        for j, (name, direction) in enumerate(parsed):
            col = f_rec[:, j]
            best = float(col.min() if direction == "min" else col.max())
            tol = 1e-12 * max(1.0, abs(best))
            per_objective[name] = {
                "direction": direction,
                "min": round(float(col.min()), 6),
                "max": round(float(col.max()), 6),
                "range": round(float(col.max() - col.min()), 6),
                "extreme_points": [rows[int(r)][0] for r in np.flatnonzero(
                    np.abs(col - best) <= tol
                )],
            }

    tradeoffs: list[dict[str, Any]] = []
    for a in range(len(parsed)):
        for b in range(a + 1, len(parsed)):
            name_a, name_b = parsed[a][0], parsed[b][0]
            entry: dict[str, Any] = {"objectives": [name_a, name_b]}
            if len(rows) < 2:
                entry["bend"] = "not_enough_points"
                tradeoffs.append(entry)
                continue
            # vals from _point_values() are already normalized to smaller-is-better.
            u = np.array([vals[a] for _label, vals in rows], dtype=float)
            w = np.array([vals[b] for _label, vals in rows], dtype=float)
            uspan, wspan = float(u.max() - u.min()), float(w.max() - w.min())
            extremes = {
                name_a: rows[int(np.argmin(u))][0],
                name_b: rows[int(np.argmin(w))][0],
            }
            entry["extreme_points"] = extremes
            if uspan <= 0.0 or wspan <= 0.0:
                entry["bend"] = "degenerate_constant_objective"
                entry["end_to_end_slope"] = None
                tradeoffs.append(entry)
                continue
            un = (u - u.min()) / uspan
            wn = (w - w.min()) / wspan
            order = np.argsort(un, kind="stable")
            entry["end_to_end_slope"] = round(float((wn[order[-1]] - wn[order[0]]) / (un[order[-1]] - un[order[0]])), 6)
            if order.size < 3:
                entry["bend"] = "two_point_extremes"
                tradeoffs.append(entry)
                continue
            chord = wn[order[0]] + (wn[order[-1]] - wn[order[0]]) * (un[order[1:-1]] - un[order[0]])
            dev = wn[order[1:-1]] - chord
            tol = 1e-9
            if (dev < -tol).all():
                entry["bend"] = "bowed_toward_ideal"
            elif (dev > tol).all():
                entry["bend"] = "bowed_away_from_ideal"
            else:
                entry["bend"] = "mixed"
            tradeoffs.append(entry)

    return {
        "derived": True,
        "derived_method": _DERIVED_METHOD,
        "n_front": len(rows),
        "per_objective": per_objective,
        "tradeoffs": tradeoffs,
        **({"note": "no point carried every objective metric; the front is empty"} if not rows else {}),
    }


def _with_outcome_metrics(store: Store, points: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Give a point its run's recorded ``outcome`` metrics when it carries none of its own.

    A trial records ``metrics``; a whole run keeps what it measured under ``outcome``.
    Both are what the record says, and a run is read here the way ``priors.outcome_points_pack``
    reads it, so a family whose runs have no trial records still has points to compare.
    """
    wanted = [pt["asset_id"] for pt in points if pt.get("asset_id") and not isinstance(pt.get("metrics"), dict)]
    found: dict[str, dict[str, Any]] = {}
    for start in range(0, len(wanted), 400):
        chunk = wanted[start : start + 400]
        marks = ",".join("?" * len(chunk))
        for row in store.conn.execute(
            f"SELECT asset_id, json_extract(fields_json, '$.outcome') FROM assets WHERE asset_id IN ({marks})",
            chunk,
        ):
            if row[1]:
                try:
                    outcome = json.loads(row[1])
                except ValueError:
                    continue
                if isinstance(outcome, dict):
                    found[row[0]] = outcome
    for pt in points:
        if not isinstance(pt.get("metrics"), dict) and pt.get("asset_id") in found:
            pt["metrics"] = dict(found[pt["asset_id"]])
    return points


def _drop_unrecorded_cost(store: Store, points: list[dict[str, Any]]) -> None:
    """Take ``cost`` off a point whose run never recorded one.

    The outcome pack gives a run without a recorded cost the cost 0, so that its points can still be
    sorted. A front over ``cost`` must not be told that run was free: without the key the point is
    left out with the reason, like any other missing metric.
    """
    wanted = [str(pt["asset_id"]) for pt in points if "cost" in pt and pt.get("asset_id")]
    recorded: set[str] = set()
    for start in range(0, len(wanted), 400):
        chunk = wanted[start : start + 400]
        marks = ",".join("?" * len(chunk))
        for row in store.conn.execute(
            f"SELECT asset_id, json_extract(fields_json, '$.cost') FROM assets WHERE asset_id IN ({marks})", chunk
        ):
            if _is_num(row[1]):
                recorded.add(str(row[0]))
    for pt in points:
        if "cost" in pt and str(pt.get("asset_id")) not in recorded:
            pt.pop("cost")


def _gather_points(
    store: Store,
    template: str,
    *,
    real_only: bool,
    limit: int | None,
    require_cost: bool = False,
) -> tuple[list[dict[str, Any]], int]:
    """Every recorded design point of a family, with what each one measured.

    Two kinds of record hold design points, and both are read:

    - a whole run (``design_run``) that recorded its parameters and an ``outcome`` with several
      metrics — read through :func:`priors.outcome_points_pack`. Measured on a real library, this
      is where nearly all the multi-metric points are;
    - the candidates the cost prior is built from (``prior_pack``: trials and other records with a
      recorded cost), each with its own metrics, for the families that record trials and no
      whole-run outcome. A record already read as a whole run is not repeated.

    The count returned is that of the stand-in channel candidates the real-solver filter left out.
    """
    from .priors import enrich_pack_metrics, outcome_points_pack
    from .service import prior_pack

    points = [dict(pt) for pt in outcome_points_pack(store, template, metric_key=None, allow_fake=not real_only).get("points") or []]
    seen = {pt.get("asset_id") for pt in points}
    pack = prior_pack(store, template, top_k=_UNCAPPED, allow_fake=not real_only)
    for pt in _with_outcome_metrics(store, enrich_pack_metrics(store, pack).get("points") or []):
        if pt.get("asset_id") not in seen:
            points.append(dict(pt))
            seen.add(pt.get("asset_id"))
    if require_cost:
        _drop_unrecorded_cost(store, points)
    points.sort(key=lambda pt: (
        0 if _is_num(pt.get("cost")) else 1,
        float(pt["cost"]) if _is_num(pt.get("cost")) else math.inf,
        str(pt.get("asset_id")),
    ))
    if limit:
        if require_cost:
            points = [pt for pt in points if _is_num(pt.get("cost"))]
        points = points[: max(int(limit), 1)]
    return points, int((pack.get("excluded") or {}).get("fake_channel") or 0)


def compute_pareto_front(
    store: Store,
    template: str,
    objectives: list[dict[str, Any]],
    *,
    real_only: bool = True,
    limit: int | None = None,
) -> dict[str, Any]:
    """Pareto analysis over one template family's recorded points.

    The points are the family's whole runs that recorded parameters and an
    outcome, plus the trials and other records the cost prior is built from,
    each with the metrics its own record holds (see :func:`_gather_points`).
    ``real_only`` keeps the stand-in (``fake``) channel out; set it to False
    only to look at a pipeline. ``limit`` caps the analysis at the first
    ``limit`` points, cheapest recorded cost first.

    Returns ``{"template", "objectives", "n_points", "n_excluded", "front",
    "ranks", "summary", "excluded", "derived", "derived_method", "notes"}``:
    ``front`` lists the rank-0 points in full (each with ``asset_id``,
    ``run_id`` and ``study`` as recorded), ``ranks`` lists every analysed
    point compactly, ``summary`` carries the front's ranges and pairwise
    trade-offs (see :func:`pareto_front_summary`).
    """
    parsed = _parse_objectives(objectives)
    want_cost = "cost" in {name for name, _direction in parsed}
    points, fake_excluded = _gather_points(store, template, real_only=real_only, limit=limit, require_cost=want_cost)

    augmented = pareto_front(points, objectives)
    front = [pt for pt in augmented if pt.get("on_front")]
    summary = pareto_front_summary(front, objectives)
    excluded = [
        {"asset_id": pt.get("asset_id"), "run_id": pt.get("run_id"), "reason": pt.get("excluded_reason")}
        for pt in augmented
        if pt.get("excluded_reason")
    ]

    notes = [
        "Metrics are copied from the records; ranks and crowding are bookkeeping on them, not physics.",
        "Each cost was computed by its own run under its own objective and is comparable only "
        "within one objective; mixing metrics from different channels or objectives in one front "
        "is the caller's decision.",
    ]
    if fake_excluded and real_only:
        notes.append(
            f"{fake_excluded} point(s) from the stand-in channel were left out by the real-solver "
            "filter. They validate a pipeline, not a design."
        )
    if not real_only:
        notes.append(
            "Stand-in (fake) channel points are included by request. They validate a pipeline, "
            "not a design, and a cost recorded there is tied to the tool commit that produced it."
        )
    if excluded:
        notes.append(f"{len(excluded)} point(s) were left out: an objective metric was missing or not finite.")

    return {
        "template": template,
        "objectives": [{"metric": name, "direction": direction} for name, direction in parsed],
        "n_points": len(augmented) - len(excluded),
        "n_candidates": len(augmented),
        "n_excluded": len(excluded),
        "front": front,
        "ranks": [
            {
                "asset_id": pt.get("asset_id"),
                "run_id": pt.get("run_id"),
                "study": pt.get("study"),
                "rank": pt.get("rank"),
                "crowding": pt.get("crowding"),
                "on_front": bool(pt.get("on_front")),
            }
            for pt in augmented
            if not pt.get("excluded_reason")
        ],
        "excluded": excluded,
        "summary": summary,
        "derived": True,
        "derived_method": _DERIVED_METHOD,
        "notes": notes,
    }
