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
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import design_kb
from design_kb.connectors.rfauto_common import redact
from design_kb.priors import _metric_value_for_leakage, derive_prior_bounds, outcome_points_pack
from design_kb.store import Store


def _quantile(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        raise ValueError("empty sequence")
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = max(0.0, min(1.0, q)) * (len(sorted_vals) - 1)
    lo = int(math.floor(pos))
    hi = min(len(sorted_vals) - 1, lo + 1)
    frac = pos - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def _cholesky_lower(cov: Sequence[Sequence[float]], *, max_tries: int = 6) -> list[list[float]]:
    d = len(cov)
    jitter = 0.0
    for attempt in range(max_tries):
        low = [[0.0] * d for _ in range(d)]
        ok = True
        for i in range(d):
            for j in range(i + 1):
                acc = float(cov[i][j]) + (jitter if i == j else 0.0)
                for k in range(j):
                    acc -= low[i][k] * low[j][k]
                if i == j:
                    if acc <= 0.0 or not math.isfinite(acc):
                        ok = False
                        break
                    low[i][j] = math.sqrt(acc)
                else:
                    low[i][j] = acc / low[j][j]
            if not ok:
                break
        if ok:
            return low
        jitter = 1e-8 if jitter == 0.0 else jitter * 10.0 * (attempt + 1)
    raise ValueError("covariance matrix is not positive definite")


def _regularized_covariance(
    rows: Sequence[Sequence[float]],
    *,
    shrinkage: float = 0.15,
    ridge: float = 1e-6,
) -> tuple[list[float], list[float], list[list[float]]]:
    n = len(rows)
    if n == 0:
        raise ValueError("cannot compute covariance of empty data")
    d = len(rows[0])
    mu = [sum(float(r[j]) for r in rows) / n for j in range(d)]
    denom = float(max(n - 1, 1))
    sample = [[0.0] * d for _ in range(d)]
    for r in rows:
        centered = [float(r[j]) - mu[j] for j in range(d)]
        for i in range(d):
            ci = centered[i]
            for j in range(i, d):
                sample[i][j] += ci * centered[j]
    cov = [[0.0] * d for _ in range(d)]
    keep = 1.0 - shrinkage
    for i in range(d):
        for j in range(i, d):
            s_ij = sample[i][j] / denom
            if i == j:
                cov[i][i] = max(shrinkage * s_ij + keep * s_ij + ridge, ridge)
            else:
                val = keep * s_ij
                cov[i][j] = val
                cov[j][i] = val
    stds = [math.sqrt(max(cov[i][i], 0.0)) for i in range(d)]
    return mu, stds, cov


def _invert_spd(cov: Sequence[Sequence[float]]) -> list[list[float]]:
    d = len(cov)
    low = _cholesky_lower(cov)
    inv = [[0.0] * d for _ in range(d)]
    for col in range(d):
        y = [0.0] * d
        for i in range(d):
            acc = 1.0 if i == col else 0.0
            for k in range(i):
                acc -= low[i][k] * y[k]
            y[i] = acc / low[i][i]
        x = [0.0] * d
        for i in range(d - 1, -1, -1):
            acc = y[i]
            for k in range(i + 1, d):
                acc -= low[k][i] * x[k]
            x[i] = acc / low[i][i]
        for i in range(d):
            inv[i][col] = x[i]
    for i in range(d):
        for j in range(i + 1, d):
            avg = 0.5 * (inv[i][j] + inv[j][i])
            inv[i][j] = avg
            inv[j][i] = avg
    return inv


def _mahalanobis_distance(
    x: Sequence[float],
    mu: Sequence[float],
    cov_inv: Sequence[Sequence[float]],
) -> float:
    d = len(mu)
    diff = [float(x[i]) - float(mu[i]) for i in range(d)]
    quad = 0.0
    for i in range(d):
        row = cov_inv[i]
        quad += diff[i] * sum(float(row[j]) * diff[j] for j in range(d))
    return math.sqrt(max(0.0, quad))


def _ellipsoid_volume_vs_box(
    cov: Sequence[Sequence[float]],
    radius: float,
    box_spans: Sequence[float],
) -> float | None:
    d = len(cov)
    if d == 0 or len(box_spans) != d:
        return None
    box_vol = 1.0
    for sp in box_spans:
        if sp <= 0.0:
            return None
        box_vol *= sp
    low = _cholesky_lower(cov)
    det = 1.0
    for i in range(d):
        det *= low[i][i]
    ball_vol = (math.pi ** (d / 2.0)) / math.gamma(d / 2.0 + 1.0)
    ell_vol = abs(det) * ball_vol * (max(radius, 0.0) ** d)
    return min(ell_vol / box_vol, 1.0)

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


def _is_finite_num(value: Any) -> bool:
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


def _in_box(params: dict[str, Any], bounds: dict[str, dict[str, float]]) -> bool:
    for name, span in bounds.items():
        val = params.get(name)
        if not _is_finite_num(val):
            return False
        if float(val) < float(span["low"]) or float(val) > float(span["high"]):
            return False
    return True


def _box_volume(bounds: dict[str, dict[str, float]]) -> float:
    vol = 1.0
    for span in bounds.values():
        vol *= max(float(span["high"]) - float(span["low"]), 0.0)
    return vol


def _fit_mahalanobis_model(
    points: list[dict[str, Any]],
    param_names: list[str],
    cold_dict: dict[str, dict[str, float]],
    *,
    top_k: int = 15,
    exclude_target_le: float | None = None,
    metric_key: str = "s11_db_max_in_band",
    quantile: float = 0.95,
    mc_samples: int = 4000,
    mc_seed: int = 20261221,
) -> dict[str, Any] | None:
    """Fit a regularized Mahalanobis ellipsoid strictly on training points (zero leakage)."""
    candidates: list[tuple[float, float, str, list[float]]] = []
    for pt in points:
        metrics = pt.get("metrics") or {}
        mv = _metric_value_for_leakage(metrics, metric_key)
        if exclude_target_le is not None and mv is not None and mv <= float(exclude_target_le):
            continue
        params = pt.get("params") or {}
        if not all(_is_finite_num(params.get(name)) for name in param_names):
            continue
        cost_val = float(pt["cost"]) if _is_finite_num(pt.get("cost")) else float("inf")
        sort_m = mv if mv is not None else cost_val
        candidates.append((cost_val, sort_m, str(pt.get("asset_id") or ""), [float(params[n]) for n in param_names]))

    candidates.sort(key=lambda item: (item[0], item[1], item[2]))
    chosen = [row for *_, row in candidates[: max(top_k, 1)]]
    d = len(param_names)
    if d == 0 or len(chosen) < d + 2:
        return None

    mu, _stds, cov = _regularized_covariance(chosen, shrinkage=0.15, ridge=1e-6)
    cov_inv = _invert_spd(cov)
    dists = sorted(_mahalanobis_distance(row, mu, cov_inv) for row in chosen)
    radius = max(_quantile(dists, quantile), 1e-6)

    cold_spans = [float(cold_dict[n]["high"]) - float(cold_dict[n]["low"]) for n in param_names]
    unclipped_ratio = _ellipsoid_volume_vs_box(cov, radius, cold_spans)

    # Honest effective clipped volume ratio inside cold_wide box via deterministic Monte Carlo.
    rng = random.Random(mc_seed)
    hits = 0
    for _ in range(mc_samples):
        sample = [
            rng.uniform(float(cold_dict[n]["low"]), float(cold_dict[n]["high"]))
            for n in param_names
        ]
        if _mahalanobis_distance(sample, mu, cov_inv) <= radius:
            hits += 1
    clipped_ratio = hits / mc_samples if mc_samples > 0 else unclipped_ratio
    return {
        "dims": list(param_names),
        "mean": mu,
        "cov": cov,
        "cov_inv": cov_inv,
        "radius": radius,
        "n_fit": len(chosen),
        "volume_ratio": round(clipped_ratio, 4) if clipped_ratio is not None else None,
        "unclipped_volume_ratio": round(unclipped_ratio, 4) if unclipped_ratio is not None else None,
    }


def _in_ellipsoid(
    params: dict[str, Any],
    model: dict[str, Any],
    cold_dict: dict[str, dict[str, float]],
) -> bool:
    if not _in_box(params, cold_dict):
        return False
    dims = model["dims"]
    vec: list[float] = []
    for name in dims:
        val = params.get(name)
        if not _is_finite_num(val):
            return False
        vec.append(float(val))
    return _mahalanobis_distance(vec, model["mean"], model["cov_inv"]) <= float(model["radius"])


def evaluate_pool(
    points: list[dict[str, Any]],
    *,
    bounds: dict[str, dict[str, float]],
    target_le: float = -15.0,
    metric_key: str = "s11_db_max_in_band",
    budget: int = 15,
    seeds: int = 200,
    base_seed: int = 1000,
    total_targets: int | None = None,
    total_points: int | None = None,
    ellipsoid_model: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate bounded search region (box or Mahalanobis ellipsoid) over ``points``.

    In addition to randomized hit rate, reports:
    - ``feasibility_rate``: fraction of eligible points meeting ``target_le``;
    - ``target_retention_rate``: fraction of all targets (across ``points`` or
      ``total_targets``) retained inside the region;
    - ``is_exhaustive``: True when ``budget >= pool_size`` (sampling degenerates
      to examining 100% of the eligible pool).
    """
    valid_points = [
        pt for pt in points if _is_finite_num((pt.get("metrics") or {}).get(metric_key))
    ]
    denom_points = total_points if total_points is not None else len(valid_points)
    all_targets = (
        total_targets
        if total_targets is not None
        else sum(1 for pt in valid_points if float(pt["metrics"][metric_key]) <= target_le)
    )
    if ellipsoid_model is not None:
        eligible = [pt for pt in valid_points if _in_ellipsoid(pt.get("params") or {}, ellipsoid_model, bounds)]
    else:
        eligible = [pt for pt in valid_points if _in_box(pt.get("params") or {}, bounds)]
    if not eligible:
        return {
            "pool_size": 0,
            "target_count_in_pool": 0,
            "total_targets": all_targets,
            "box_coverage": 0.0 if denom_points > 0 else None,
            "feasibility_rate": 0.0,
            "target_retention_rate": 0.0 if all_targets > 0 else None,
            "effective_budget": 0,
            "sampling_fraction": 0.0,
            "is_exhaustive": False,
            "hit_rate": 0.0,
            "hits": 0,
            "seeds": seeds,
            "best_s11_median": None,
            "best_s11_mean": None,
            "trials_to_target_median": None,
        }

    k = min(max(budget, 1), len(eligible))
    is_exhaustive = k >= len(eligible)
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
    feasibility_rate = round(target_in_pool / len(eligible), 4)
    retention_rate = round(target_in_pool / all_targets, 4) if all_targets > 0 else None
    box_coverage = round(len(eligible) / denom_points, 4) if denom_points > 0 else None
    return {
        "pool_size": len(eligible),
        "target_count_in_pool": target_in_pool,
        "total_targets": all_targets,
        "box_coverage": box_coverage,
        "feasibility_rate": feasibility_rate,
        "target_retention_rate": retention_rate,
        "effective_budget": k,
        "sampling_fraction": round(k / len(eligible), 4),
        "is_exhaustive": is_exhaustive,
        "hit_rate": round(hits / seeds, 4),
        "hits": hits,
        "seeds": seeds,
        "best_s11_median": round(statistics.median(bests), 4),
        "best_s11_mean": round(statistics.mean(bests), 4),
        "trials_to_target_median": round(statistics.median(ttt), 2) if ttt else None,
    }


def _make_splits(
    points: list[dict[str, Any]],
    *,
    target_le: float,
    metric_key: str = "s11_db_max_in_band",
    k_folds: int = 5,
    split_seed: int = 20261128,
) -> tuple[str, list[tuple[str, list[dict[str, Any]], list[dict[str, Any]]]]]:
    """Build out-of-sample ``(split_name, train_points, test_points)`` folds.

    Uses Leave-One-Study/Run-Out (LOSO) whenever points form at least 2 groups
    sharing a ``study`` or ``run_id`` with multiple points; otherwise falls back
    to a deterministic stratified ``k_folds`` split so held-out test sets are
    never empty or single-point degenerate.
    """
    if len(points) < 2:
        return "single_pool", [("all", list(points), list(points))]

    # Prefer grouping by study/campaign, then run_id, when multi-point groups exist.
    for key in ("study", "campaign", "run_id"):
        groups: dict[str, list[dict[str, Any]]] = {}
        for pt in points:
            gid = str(pt.get(key) or "").strip()
            if gid:
                groups.setdefault(gid, []).append(pt)
        if len(groups) >= 2 and sum(len(g) for g in groups.values()) == len(points):
            multi_groups = sum(1 for g in groups.values() if len(g) >= 2)
            if multi_groups >= 2:
                folds = []
                for gid in sorted(groups):
                    test_pts = groups[gid]
                    train_pts = [pt for other, pts in sorted(groups.items()) if other != gid for pt in pts]
                    if train_pts and test_pts:
                        folds.append((f"loso:{key}={gid}", train_pts, test_pts))
                if len(folds) >= 2:
                    return f"loso_{key}", folds

    # Deterministic stratified K-fold split (target vs non-target interleaved).
    n_folds = max(2, min(k_folds, len(points)))
    rng = random.Random(split_seed)
    targets = [pt for pt in points if _is_finite_num((pt.get("metrics") or {}).get(metric_key)) and float(pt["metrics"][metric_key]) <= target_le]
    non_targets = [pt for pt in points if pt not in targets]
    rng.shuffle(targets)
    rng.shuffle(non_targets)
    buckets: list[list[dict[str, Any]]] = [[] for _ in range(n_folds)]
    for idx, pt in enumerate(targets):
        buckets[idx % n_folds].append(pt)
    for idx, pt in enumerate(non_targets):
        buckets[(idx + len(targets)) % n_folds].append(pt)
    folds = []
    for fidx in range(n_folds):
        test_pts = buckets[fidx]
        train_pts = [pt for j, bucket in enumerate(buckets) if j != fidx for pt in bucket]
        if train_pts and test_pts:
            folds.append((f"fold_{fidx + 1}", train_pts, test_pts))
    return f"deterministic_{len(folds)}fold", folds


def run_offline_replay(
    library: Path,
    *,
    budgets: tuple[int, ...] = (15, 20),
    seeds: int = 200,
    k_folds: int = 5,
    split_seed: int = 20261128,
) -> dict[str, Any]:
    """Run out-of-sample (LOSO / deterministic K-fold) 3D prior-box comparison.

    Every fold fits ``derive_prior_bounds`` strictly on ``train_points`` (with
    ``exclude_target_le`` anti-leakage filtering) and evaluates Target Retention
    Rate, Feasibility Rate, and hit rate strictly on the held-out ``test_points``.
    """
    store = Store.open(library / "dkb.sqlite3")
    records: list[dict[str, Any]] = []
    try:
        for tpl, cold_tuples, target_le in TASKS:
            pack = outcome_points_pack(
                store, tpl, metric_key="s11_db_max_in_band", fidelity="openems", allow_fake=False
            )
            points = pack["points"]
            cold_dict = {k: {"low": lo, "high": hi} for k, (lo, hi) in cold_tuples.items()}
            cold_vol = _box_volume(cold_dict)
            param_names = list(cold_tuples)
            split_strategy, folds = _make_splits(
                points, target_le=target_le, k_folds=k_folds, split_seed=split_seed
            )

            # Full-dataset box summary (volume ratio & provenance stats only; evaluation is out-of-sample).
            arms: dict[str, dict[str, Any]] = {
                "cold_wide": {
                    "bounds": cold_dict,
                    "volume_ratio": 1.0,
                    "stats": {"given": len(points), "excluded_leakage": 0, "kept": len(points)},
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
            full_ell = _fit_mahalanobis_model(
                points, param_names, cold_dict, top_k=15, exclude_target_le=target_le
            )
            arms["mahalanobis_ellipsoid"] = {
                "bounds": cold_dict,
                "volume_ratio": full_ell["volume_ratio"] if full_ell is not None else 1.0,
                "unclipped_volume_ratio": full_ell["unclipped_volume_ratio"] if full_ell is not None else 1.0,
                "stats": {
                    "given": len(points),
                    "kept": full_ell["n_fit"] if full_ell is not None else 0,
                    "radius_p95": round(full_ell["radius"], 4) if full_ell is not None else None,
                },
            }

            # Out-of-sample per-fold retention / feasibility / hit-rate evaluation.
            fold_bounds: list[dict[str, dict[str, dict[str, float]]]] = []
            fold_ellipsoids: list[dict[str, Any] | None] = []
            for fidx, (_fname, train_pts, _test_pts) in enumerate(folds):
                # Recompute recorded_bounds strictly from train_pts to avoid fold leakage.
                train_recorded_bounds: dict[str, dict[str, float]] = {}
                for pt in train_pts:
                    pt_bounds = pt.get("bounds")
                    if isinstance(pt_bounds, dict):
                        for k, span in pt_bounds.items():
                            if isinstance(span, dict) and _is_finite_num(span.get("low")) and _is_finite_num(span.get("high")):
                                lo, hi = float(span["low"]), float(span["high"])
                                cur = train_recorded_bounds.get(str(k))
                                train_recorded_bounds[str(k)] = (
                                    {"low": min(cur["low"], lo), "high": max(cur["high"], hi)}
                                    if cur
                                    else {"low": lo, "high": hi}
                                )
                    else:
                        for k, v in (pt.get("params") or {}).items():
                            if _is_finite_num(v):
                                fv = float(v)
                                cur = train_recorded_bounds.get(str(k))
                                train_recorded_bounds[str(k)] = (
                                    {"low": min(cur["low"], fv), "high": max(cur["high"], fv)}
                                    if cur
                                    else {"low": fv, "high": fv}
                                )
                train_pack = {
                    "template_family": tpl,
                    "recorded_bounds": train_recorded_bounds,
                    "points": train_pts,
                }
                fb: dict[str, dict[str, dict[str, float]]] = {"cold_wide": cold_dict}
                for method in ("minmax", "iqr"):
                    fb[f"prior_{method}"] = derive_prior_bounds(
                        train_pack,
                        param_names=param_names,
                        cold_bounds=cold_tuples,
                        method=method,
                        margin_ratio=0.15,
                        top_k=15,
                        exclude_target_le=target_le,
                    )["bounds"]
                fb["mahalanobis_ellipsoid"] = cold_dict
                fold_bounds.append(fb)
                fold_ellipsoids.append(
                    _fit_mahalanobis_model(
                        train_pts,
                        param_names,
                        cold_dict,
                        top_k=15,
                        exclude_target_le=target_le,
                        mc_seed=20261221 + fidx,
                    )
                )

            arm_names = ("cold_wide", "prior_minmax", "prior_iqr", "mahalanobis_ellipsoid")
            by_budget: dict[str, dict[str, Any]] = {}
            for budget in budgets:
                arm_out: dict[str, Any] = {}
                for arm_name in arm_names:
                    in_box_total = 0
                    target_in_box_total = 0
                    test_points_total = 0
                    test_targets_total = 0
                    weighted_hit_sum = 0.0
                    weighted_hit_den = 0
                    hits_sum = 0
                    seeds_sum = 0
                    exhaustive_folds = 0
                    best_medians: list[float] = []
                    best_means: list[float] = []
                    ttt_vals: list[float] = []
                    vol_ratios: list[float] = []
                    for fidx, (_fname, _train_pts, test_pts) in enumerate(folds):
                        bounds = fold_bounds[fidx][arm_name]
                        ell_model = fold_ellipsoids[fidx] if arm_name == "mahalanobis_ellipsoid" else None
                        if arm_name == "mahalanobis_ellipsoid":
                            if ell_model is not None and ell_model.get("volume_ratio") is not None:
                                vol_ratios.append(float(ell_model["volume_ratio"]))
                            else:
                                vol_ratios.append(1.0)
                        elif cold_vol > 0:
                            vol_ratios.append(_box_volume(bounds) / cold_vol)
                        valid_test = [
                            pt for pt in test_pts
                            if _is_finite_num((pt.get("metrics") or {}).get("s11_db_max_in_band"))
                        ]
                        t_targets = sum(
                            1 for pt in valid_test
                            if float(pt["metrics"]["s11_db_max_in_band"]) <= target_le
                        )
                        st = evaluate_pool(
                            valid_test,
                            bounds=bounds,
                            target_le=target_le,
                            budget=budget,
                            seeds=seeds,
                            base_seed=1000 + fidx * seeds,
                            total_targets=t_targets,
                            total_points=len(valid_test),
                            ellipsoid_model=ell_model,
                        )
                        in_box_total += st["pool_size"]
                        target_in_box_total += st["target_count_in_pool"]
                        test_points_total += len(valid_test)
                        test_targets_total += t_targets
                        if valid_test:
                            weighted_hit_sum += st["hit_rate"] * len(valid_test)
                            weighted_hit_den += len(valid_test)
                        hits_sum += st["hits"]
                        seeds_sum += st["seeds"]
                        if st["is_exhaustive"]:
                            exhaustive_folds += 1
                        if st["best_s11_median"] is not None:
                            best_medians.append(st["best_s11_median"])
                        if st["best_s11_mean"] is not None:
                            best_means.append(st["best_s11_mean"])
                        if st["trials_to_target_median"] is not None:
                            ttt_vals.append(st["trials_to_target_median"])

                    feasibility = round(target_in_box_total / in_box_total, 4) if in_box_total > 0 else 0.0
                    retention = round(target_in_box_total / test_targets_total, 4) if test_targets_total > 0 else None
                    coverage = round(in_box_total / test_points_total, 4) if test_points_total > 0 else None
                    hit_rate = round(weighted_hit_sum / weighted_hit_den, 4) if weighted_hit_den > 0 else 0.0
                    arm_out[arm_name] = {
                        "pool_size": in_box_total,
                        "target_count_in_pool": target_in_box_total,
                        "total_targets": test_targets_total,
                        "total_test_points": test_points_total,
                        "box_coverage": coverage,
                        "feasibility_rate": feasibility,
                        "target_retention_rate": retention,
                        "mean_volume_ratio": round(statistics.mean(vol_ratios), 4) if vol_ratios else None,
                        "effective_budget": budget,
                        "exhaustive_folds": exhaustive_folds,
                        "total_folds": len(folds),
                        "is_exhaustive": exhaustive_folds > 0,
                        "hit_rate": hit_rate,
                        "hits": hits_sum,
                        "seeds": seeds_sum,
                        "best_s11_median": round(statistics.median(best_medians), 4) if best_medians else None,
                        "best_s11_mean": round(statistics.mean(best_means), 4) if best_means else None,
                        "trials_to_target_median": round(statistics.median(ttt_vals), 2) if ttt_vals else None,
                    }
                cold_hr = arm_out["cold_wide"]["hit_rate"]
                cold_fr = arm_out["cold_wide"]["feasibility_rate"]
                for arm_name in arm_names:
                    arm_out[arm_name]["hit_rate_speedup_vs_cold"] = (
                        round(arm_out[arm_name]["hit_rate"] / cold_hr, 4) if cold_hr > 0 else None
                    )
                    arm_out[arm_name]["feasibility_speedup_vs_cold"] = (
                        round(arm_out[arm_name]["feasibility_rate"] / cold_fr, 4) if cold_fr > 0 else None
                    )
                by_budget[str(budget)] = arm_out
            records.append({
                "template_family": tpl,
                "target_s11_le": target_le,
                "total_real_openems_points": len(points),
                "split_strategy": split_strategy,
                "n_folds": len(folds),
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
        "k_folds": k_folds,
        "templates": records,
    }


def render_markdown(report: dict[str, Any]) -> str:
    lines = [
        "# Offline 3D Full-Wave OpenEMS Replay Benchmark",
        "",
        f"- Seeds per fold per arm: `{report['seeds']}`, anti-leakage threshold: `s11_db_max_in_band <= -15.0 dB` excluded when fitting prior bounds.",
        "- Out-of-sample evaluation: LOSO (when multi-point study/run groups exist) or deterministic stratified K-fold split; reports both **Target Retention Rate** and **Feasibility Rate**.",
        "- Ground-truth source: historical 3D single-run `openems` simulations recorded in the library (`allow_fake=False`).",
        "",
    ]
    for entry in report["templates"]:
        split_note = f"{entry.get('split_strategy', 'unknown')} ({entry.get('n_folds', '?')} folds)"
        lines.append(
            f"## `{entry['template_family']}` ({entry['total_real_openems_points']} real openEMS points, {split_note})"
        )
        lines.append("")
        lines.append(
            "| Budget | Arm | Volume ratio | In-box (targets / all targets) | Target Retention | Feasibility Rate | Hit rate <= -15 dB | Best S11 median (mean) | Exhaustive folds |"
        )
        lines.append("|---|---|---|---|---|---|---|---|---|")
        for b_str, arm_map in entry["by_budget"].items():
            for arm_name in ("cold_wide", "prior_minmax", "prior_iqr", "mahalanobis_ellipsoid"):
                if arm_name not in arm_map:
                    continue
                st = arm_map[arm_name]
                vr = st.get("mean_volume_ratio", entry["arms"][arm_name]["volume_ratio"])
                ret = f"{st['target_retention_rate']:.1%}" if st.get("target_retention_rate") is not None else "n/a"
                feas = f"{st['feasibility_rate']:.1%}" if st.get("feasibility_rate") is not None else "n/a"
                exh = f"{st.get('exhaustive_folds', 0)}/{st.get('total_folds', 1)}"
                lines.append(
                    f"| {b_str} | {arm_name} | {vr} | {st['pool_size']} ({st['target_count_in_pool']}/{st.get('total_targets', '?')}) | "
                    f"{ret} | {feas} | "
                    f"{st['hit_rate']:.1%} ({st.get('hits', 0)}/{st.get('seeds', report['seeds'])}) | "
                    f"{st['best_s11_median']} ({st['best_s11_mean']}) dB | {exh} |"
                )
        lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="Run out-of-sample 3D openEMS offline replay benchmark.")
    p.add_argument("--library", required=True)
    p.add_argument("--out", default="benchmarks/results")
    p.add_argument("--seeds", type=int, default=200)
    p.add_argument("--k-folds", type=int, default=5)
    args = p.parse_args(argv)

    rep = run_offline_replay(Path(args.library), seeds=args.seeds, k_folds=args.k_folds)
    safe = _sanitize_json(json.loads(json.dumps(redact(rep), ensure_ascii=False, default=str)))
    txt_json = json.dumps(safe, indent=2, ensure_ascii=False, allow_nan=False)
    txt_md = render_markdown(safe)
    if _LOCAL_PATH.search(txt_json) or _LOCAL_PATH.search(txt_md):
        raise SystemExit("refused to write report containing a local path")
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "offline_3d_iqr_openems_replay.json").write_text(txt_json, encoding="utf-8", newline="\n")
    (out_dir / "offline_3d_iqr_openems_replay.md").write_text(txt_md, encoding="utf-8", newline="\n")
    print(txt_md)


if __name__ == "__main__":
    main()
