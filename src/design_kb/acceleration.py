"""Empirical optimization acceleration plans and nearest-evaluation lookup.

Connects ``rfauto-kb`` directly to optimization / acceleration workflows (pure
stdlib, zero numpy hard dependency):
- robust parameter quantiles (``p10``/``median``/``p90``) over feasible facets
- multi-modal basin clustering so optimizers avoid averaging distinct topologies
- geometry-aware correlated basin models (shrinkage covariance, Cholesky,
  Jacobi PCA, Spearman rank pairs, Mahalanobis distance & OOD scoring)
- leave-one-run-out (LORO) self-calibrated prior confidence & negative-transfer guard
- sensitivity-based dimension-freezing hints
- negative-prior caution zones mined from infeasible/failed evaluations
- multi-fidelity delta map + space-mapping empirical parameter/metric offsets
- normalized k-NN historical evaluation lookup (``not_a_solver_result=True``)
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Mapping, Sequence
from statistics import median
from typing import Any

from .store import Store
from .worked_case import _top_sensitivities

_FIDELITY_RANK: dict[str, int] = {
    "fake": 0,
    "analytical": 1,
    "surrogate": 2,
    "circuit": 3,
    "coarse_em": 4,
    "openems": 5,
    "ads": 6,
    "cst": 7,
    "hfss": 8,
    "real_solver": 9,
    "measured": 10,
}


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


# ---------------------------------------------------------------------------
# Pure-Python linear algebra & robust statistics (zero required numpy)
# ---------------------------------------------------------------------------


def _solve_linear(matrix: Sequence[Sequence[float]], rhs: Sequence[float]) -> list[float]:
    """Solve ``A x = b`` via Gaussian elimination with partial pivoting."""
    n = len(rhs)
    if n == 0:
        return []
    aug = [[float(matrix[i][j]) for j in range(n)] + [float(rhs[i])] for i in range(n)]
    for col in range(n):
        pivot_row = max(range(col, n), key=lambda r: abs(aug[r][col]))
        pivot = aug[pivot_row][col]
        if abs(pivot) < 1e-15 or not math.isfinite(pivot):
            raise ValueError("matrix is singular or ill-conditioned")
        if pivot_row != col:
            aug[col], aug[pivot_row] = aug[pivot_row], aug[col]
        inv_p = 1.0 / aug[col][col]
        for j in range(col, n + 1):
            aug[col][j] *= inv_p
        for r in range(n):
            if r == col:
                continue
            factor = aug[r][col]
            if factor == 0.0:
                continue
            for j in range(col, n + 1):
                aug[r][j] -= factor * aug[col][j]
    return [aug[i][n] for i in range(n)]


def _regularized_covariance(
    rows: Sequence[Sequence[float]],
    *,
    shrinkage: float = 0.15,
    ridge: float = 1e-6,
) -> tuple[list[float], list[float], list[list[float]]]:
    """Return ``(mean, stds, cov)`` with Ledoit-Wolf-style diagonal shrinkage.

    Computes ``(shrinkage * diag(S) + (1 - shrinkage) * S + ridge * I)``.
    """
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
            row_s = sample[i]
            for j in range(i, d):
                row_s[j] += ci * centered[j]
    cov = [[0.0] * d for _ in range(d)]
    keep = 1.0 - shrinkage
    for i in range(d):
        for j in range(i, d):
            s_ij = sample[i][j] / denom
            if i == j:
                val = shrinkage * s_ij + keep * s_ij + ridge
                cov[i][i] = max(val, ridge)
            else:
                val = keep * s_ij
                cov[i][j] = val
                cov[j][i] = val
    stds = [math.sqrt(max(cov[i][i], 0.0)) for i in range(d)]
    return mu, stds, cov


def _cholesky_lower(cov: Sequence[Sequence[float]], *, max_tries: int = 6) -> list[list[float]]:
    """Compute lower-triangular Cholesky factor ``L`` with ``L @ L.T == cov``."""
    d = len(cov)
    jitter = 0.0
    for attempt in range(max_tries):
        low = [[0.0] * d for _ in range(d)]
        ok = True
        for i in range(d):
            for j in range(i + 1):
                acc = float(cov[i][j])
                if i == j:
                    acc += jitter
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
        jitter = 1e-9 if attempt == 0 else jitter * 10.0
    # Final diagonal fallback guarantees finite SPD factor.
    return [[math.sqrt(max(float(cov[i][i]), 1e-12)) if i == j else 0.0 for j in range(d)] for i in range(d)]


def _invert_spd(cov: Sequence[Sequence[float]]) -> list[list[float]]:
    """Invert a symmetric positive-definite matrix using its Cholesky factor."""
    d = len(cov)
    low = _cholesky_lower(cov)
    inv = [[0.0] * d for _ in range(d)]
    for col in range(d):
        # Forward solve L y = e_col
        y = [0.0] * d
        for i in range(d):
            acc = 1.0 if i == col else 0.0
            for k in range(i):
                acc -= low[i][k] * y[k]
            y[i] = acc / low[i][i]
        # Backward solve L.T x = y
        x = [0.0] * d
        for i in range(d - 1, -1, -1):
            acc = y[i]
            for k in range(i + 1, d):
                acc -= low[k][i] * x[k]
            x[i] = acc / low[i][i]
        for i in range(d):
            inv[i][col] = x[i]
    # Symmetrize rounding drift.
    for i in range(d):
        for j in range(i + 1, d):
            avg = 0.5 * (inv[i][j] + inv[j][i])
            inv[i][j] = avg
            inv[j][i] = avg
    return inv


def _mat_det_spd(cov: Sequence[Sequence[float]]) -> float:
    """Determinant of SPD matrix via Cholesky diagonal product squared."""
    low = _cholesky_lower(cov)
    prod = 1.0
    for i in range(len(low)):
        prod *= low[i][i]
    return prod * prod


def _jacobi_eigen(
    matrix: Sequence[Sequence[float]],
    *,
    max_sweeps: int = 60,
    tol: float = 1e-12,
) -> tuple[list[float], list[list[float]], list[float]]:
    """Jacobi symmetric eigendecomposition.

    Returns ``(eigenvalues_desc, pca_axes_desc, explained_variance_ratio)``
    where each entry in ``pca_axes_desc`` is a unit eigenvector row.
    """
    d = len(matrix)
    if d == 0:
        return [], [], []
    if d == 1:
        val = max(float(matrix[0][0]), 0.0)
        return [val], [[1.0]], [1.0]

    a = [[0.5 * (float(matrix[i][j]) + float(matrix[j][i])) for j in range(d)] for i in range(d)]
    v = [[1.0 if i == j else 0.0 for j in range(d)] for i in range(d)]

    for _ in range(max_sweeps):
        max_off = 0.0
        p = 0
        q = 1
        for i in range(d):
            for j in range(i + 1, d):
                val = abs(a[i][j])
                if val > max_off:
                    max_off = val
                    p, q = i, j
        if max_off <= tol:
            break
        app = a[p][p]
        aqq = a[q][q]
        apq = a[p][q]
        if abs(app - aqq) < 1e-15:
            theta = math.pi / 4.0 if apq >= 0.0 else -math.pi / 4.0
        else:
            theta = 0.5 * math.atan2(2.0 * apq, aqq - app)
        c = math.cos(theta)
        s = math.sin(theta)
        for k in range(d):
            if k == p or k == q:
                continue
            akp = a[k][p]
            akq = a[k][q]
            new_kp = c * akp - s * akq
            new_kq = s * akp + c * akq
            a[k][p] = new_kp
            a[p][k] = new_kp
            a[k][q] = new_kq
            a[q][k] = new_kq
        a[p][p] = c * c * app - 2.0 * s * c * apq + s * s * aqq
        a[q][q] = s * s * app + 2.0 * s * c * apq + c * c * aqq
        a[p][q] = 0.0
        a[q][p] = 0.0
        for k in range(d):
            vkp = v[k][p]
            vkq = v[k][q]
            v[k][p] = c * vkp - s * vkq
            v[k][q] = s * vkp + c * vkq

    pairs = sorted(
        [(a[i][i], [v[k][i] for k in range(d)]) for i in range(d)],
        key=lambda item: item[0],
        reverse=True,
    )
    evals = [max(item[0], 0.0) for item in pairs]
    axes: list[list[float]] = []
    for _, vec in pairs:
        norm = math.sqrt(sum(x * x for x in vec))
        if norm > 0.0:
            vec = [x / norm for x in vec]
        # Deterministic sign: largest-magnitude component is positive.
        lead = max(vec, key=abs)
        if lead < 0.0:
            vec = [-x for x in vec]
        axes.append(vec)
    total_var = sum(evals)
    evr = [(ev / total_var) if total_var > 0.0 else (1.0 / d) for ev in evals]
    return evals, axes, evr


def _average_ranks(values: Sequence[float]) -> list[float]:
    """Compute 1-based average ranks handling ties cleanly."""
    n = len(values)
    order = sorted(range(n), key=lambda idx: values[idx])
    ranks = [0.0] * n
    i = 0
    while i < n:
        j = i
        while j + 1 < n and values[order[j + 1]] == values[order[i]]:
            j += 1
        avg_rank = 0.5 * (i + j) + 1.0
        for k in range(i, j + 1):
            ranks[order[k]] = avg_rank
        i = j + 1
    return ranks


def _spearman_rank_pairs(
    rows: Sequence[Sequence[float]],
    names: Sequence[str],
    *,
    min_abs_rho: float = 0.5,
) -> list[dict[str, Any]]:
    """Compute pairwise Spearman rank correlations with ``|rho| >= min_abs_rho``."""
    n = len(rows)
    d = len(names)
    if n < 3 or d < 2:
        return []
    ranked_cols = [_average_ranks([float(r[j]) for r in rows]) for j in range(d)]
    means = [sum(col) / n for col in ranked_cols]
    centered = [[col[i] - means[j] for i in range(n)] for j, col in enumerate(ranked_cols)]
    norms = [math.sqrt(sum(x * x for x in col)) for col in centered]
    pairs: list[dict[str, Any]] = []
    for i in range(d):
        if norms[i] <= 1e-12:
            continue
        for j in range(i + 1, d):
            if norms[j] <= 1e-12:
                continue
            rho = sum(centered[i][k] * centered[j][k] for k in range(n)) / (norms[i] * norms[j])
            rho = max(-1.0, min(1.0, rho))
            if abs(rho) >= min_abs_rho:
                pairs.append({
                    "param_a": names[i],
                    "param_b": names[j],
                    "spearman_rho": round(rho, 4),
                })
    pairs.sort(key=lambda item: (-abs(item["spearman_rho"]), item["param_a"], item["param_b"]))
    return pairs


def _mahalanobis_distance(
    x: Sequence[float],
    mu: Sequence[float],
    cov_inv: Sequence[Sequence[float]],
) -> float:
    """Compute Mahalanobis distance ``sqrt((x - mu)^T Sigma^-1 (x - mu))``."""
    d = len(mu)
    diff = [float(x[i]) - float(mu[i]) for i in range(d)]
    quad = 0.0
    for i in range(d):
        row = cov_inv[i]
        s = 0.0
        for j in range(d):
            s += float(row[j]) * diff[j]
        quad += diff[i] * s
    return math.sqrt(max(0.0, quad))


def _unit_ball_volume(d: int) -> float:
    return (math.pi ** (d / 2.0)) / math.gamma(d / 2.0 + 1.0)


def _ellipsoid_volume_vs_box(
    cov: Sequence[Sequence[float]],
    radius: float,
    box_spans: Sequence[float],
) -> float | None:
    """Ratio of ellipsoid volume ``sqrt(det(Sigma)) * V_d * r^d`` to box volume."""
    d = len(cov)
    if d == 0 or len(box_spans) != d:
        return None
    box_vol = 1.0
    for sp in box_spans:
        if sp <= 0.0:
            return None
        box_vol *= sp
    if box_vol <= 0.0:
        return None
    det = _mat_det_spd(cov)
    ell_vol = math.sqrt(max(det, 0.0)) * _unit_ball_volume(d) * (max(radius, 0.0) ** d)
    return min(ell_vol / box_vol, 1.0)


def _round_vec(vec: Sequence[float], digits: int = 8) -> list[float]:
    return [round(float(x), digits) for x in vec]


def _round_mat(mat: Sequence[Sequence[float]], digits: int = 8) -> list[list[float]]:
    return [[round(float(x), digits) for x in row] for row in mat]


def _numeric_params(facet: Mapping[str, Any]) -> dict[str, float]:
    raw = facet.get("params")
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, float] = {}
    for k, v in raw.items():
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            continue
        fv = float(v)
        if math.isfinite(fv):
            out[str(k)] = fv
    return out


def _param_stats(rows: list[Mapping[str, Any]]) -> dict[str, dict[str, float]]:
    buckets: dict[str, list[float]] = defaultdict(list)
    for row in rows:
        for k, v in _numeric_params(row).items():
            buckets[k].append(v)
    stats: dict[str, dict[str, float]] = {}
    for key in sorted(buckets):
        vals = sorted(buckets[key])
        if not vals:
            continue
        stats[key] = {
            "count": float(len(vals)),
            "min": vals[0],
            "p10": _quantile(vals, 0.10),
            "median": _quantile(vals, 0.50),
            "p90": _quantile(vals, 0.90),
            "max": vals[-1],
            "span": vals[-1] - vals[0],
        }
    return stats


def _cluster_basins(
    rows: list[Mapping[str, Any]],
    stats: Mapping[str, Mapping[str, float]],
    *,
    radius: float = 0.45,
    max_basins: int = 5,
) -> tuple[list[dict[str, Any]], list[list[Mapping[str, Any]]]]:
    """Greedy normalized-space basin clustering (stdlib only, deterministic)."""
    dims = [k for k, st in sorted(stats.items()) if st["span"] > 1e-12]
    if not dims or not rows:
        return [], []

    def norm_vec(params: Mapping[str, float]) -> dict[str, float]:
        vec: dict[str, float] = {}
        for d in dims:
            if d in params:
                st = stats[d]
                vec[d] = (params[d] - st["min"]) / st["span"]
        return vec

    def dist(a: Mapping[str, float], b: Mapping[str, float]) -> float:
        shared = [d for d in dims if d in a and d in b]
        if not shared:
            return float("inf")
        sq = sum((a[d] - b[d]) ** 2 for d in shared)
        return math.sqrt(sq / len(shared))

    ordered = sorted(
        rows,
        key=lambda r: (
            0 if r.get("cost") is not None else 1,
            float(r["cost"]) if r.get("cost") is not None else float("inf"),
            str(r["asset_id"]),
        ),
    )
    clusters: list[dict[str, Any]] = []
    for row in ordered:
        params = _numeric_params(row)
        vec = norm_vec(params)
        if not vec:
            continue
        placed = False
        for cl in clusters:
            if dist(vec, cl["center_norm"]) <= radius:
                cl["members"].append(row)
                placed = True
                break
        if not placed and len(clusters) < max_basins:
            clusters.append({"seed": row, "center_norm": vec, "members": [row]})

    out: list[dict[str, Any]] = []
    member_groups: list[list[Mapping[str, Any]]] = []
    for idx, cl in enumerate(clusters, start=1):
        members = cl["members"]
        seed = cl["seed"]
        member_costs = [float(m["cost"]) for m in members if m.get("cost") is not None]
        out.append({
            "basin_id": f"B{idx}",
            "n_members": len(members),
            "representative_asset_id": seed["asset_id"],
            "best_cost": min(member_costs) if member_costs else None,
            "seed_params": _numeric_params(seed),
            "member_asset_ids": [m["asset_id"] for m in members[:10]],
        })
        member_groups.append(members)
    return out, member_groups


def _build_correlated_basin(
    basin_id: str,
    members: list[Mapping[str, Any]],
    *,
    max_dims: int = 12,
    shrinkage: float = 0.15,
    ridge: float = 1e-6,
) -> dict[str, Any] | None:
    """Fit a shrinkage-regularized Gaussian/PCA/Mahalanobis model for one basin."""
    if len(members) < 3:
        return None
    # Select numeric keys present in all members with non-zero variance.
    per_row = [_numeric_params(m) for m in members]
    common_keys = set(per_row[0].keys())
    for p in per_row[1:]:
        common_keys &= set(p.keys())
    if not common_keys:
        return None

    spans: list[tuple[float, str]] = []
    for key in sorted(common_keys):
        vals = [p[key] for p in per_row]
        sp = max(vals) - min(vals)
        if sp > 1e-12:
            spans.append((sp, key))
    if not spans:
        return None
    # Cap at max_dims, keeping most-varying parameters first (deterministic tie-break).
    spans.sort(key=lambda item: (-item[0], item[1]))
    dims = sorted(key for _, key in spans[:max_dims])
    d = len(dims)
    if len(members) < d + 2:
        return None

    matrix = [[p[k] for k in dims] for p in per_row]
    mu, stds, cov = _regularized_covariance(matrix, shrinkage=shrinkage, ridge=ridge)
    chol = _cholesky_lower(cov)
    cov_inv = _invert_spd(cov)
    _evals, pca_axes, evr = _jacobi_eigen(cov)
    dists = sorted(_mahalanobis_distance(row, mu, cov_inv) for row in matrix)
    m_p90 = _quantile(dists, 0.90)
    m_p95 = _quantile(dists, 0.95)
    box_spans = [max(row[j] for row in matrix) - min(row[j] for row in matrix) for j in range(d)]
    vol_ratio = _ellipsoid_volume_vs_box(cov, m_p95, box_spans)
    spearman_pairs = _spearman_rank_pairs(matrix, dims, min_abs_rho=0.5)

    return {
        "basin_id": basin_id,
        "n_members": len(members),
        "dims": dims,
        "mean": _round_vec(mu),
        "stds": _round_vec(stds),
        "cov": _round_mat(cov),
        "cholesky_lower": _round_mat(chol),
        "pca_axes": _round_mat(pca_axes),
        "explained_variance_ratio": _round_vec(evr, 6),
        "mahalanobis_p90": round(m_p90, 6),
        "mahalanobis_p95": round(m_p95, 6),
        "volume_ratio_vs_box": round(vol_ratio, 6) if vol_ratio is not None else None,
        "spearman_pairs": spearman_pairs,
        "member_asset_ids": [str(m["asset_id"]) for m in members[:10]],
    }


def _build_mixture_prior(correlated_basins: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Build a Gaussian mixture prior compatible with WS-CMA-ES / TuRBO / PriorBand."""
    if not correlated_basins:
        return None
    total_n = sum(max(int(b["n_members"]), 1) for b in correlated_basins)
    weights = [round(b["n_members"] / total_n, 6) for b in correlated_basins]
    # Ensure exact sum to 1.0 on the dominant component.
    if weights:
        drift = round(1.0 - sum(weights), 6)
        weights[0] = round(weights[0] + drift, 6)

    dims_sets = [tuple(b["dims"]) for b in correlated_basins]
    shared_dims = list(dims_sets[0]) if len(set(dims_sets)) == 1 else []
    components = [
        {
            "basin_id": b["basin_id"],
            "weight": w,
            "dims": b["dims"],
            "mean": b["mean"],
            "cov": b["cov"],
            "cholesky_lower": b["cholesky_lower"],
            "mahalanobis_p95": b["mahalanobis_p95"],
        }
        for b, w in zip(correlated_basins, weights, strict=True)
    ]
    return {
        "n_components": len(correlated_basins),
        "dims": shared_dims,
        "weights": weights,
        "means": [b["mean"] for b in correlated_basins],
        "covs": [b["cov"] for b in correlated_basins],
        "components": components,
        "valid_for": ["WS-CMA-ES", "TuRBO", "PriorBand"],
        "derived": True,
    }


def _leave_one_run_out_confidence(
    good_rows: list[Mapping[str, Any]],
    *,
    margin_ratio: float = 0.5,
) -> dict[str, Any]:
    """Self-calibrated Leave-One-Run-Out (LORO) prior confidence & negative-transfer check.

    Uses a calibrated IQR fence (``[q25 - margin_ratio*iqr, q75 + margin_ratio*iqr]``
    with default ``margin_ratio=0.5``) so independent runs from the same feasible
    basin maintain high retention even in multi-dimensional spaces, while disjoint
    or conflicting runs trigger ``negative_transfer_warning=True``.
    """
    by_run: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for row in good_rows:
        rid = str(row.get("run_id") or "").strip()
        if rid:
            by_run[rid].append(row)
    n_runs = len(by_run)
    if n_runs < 2:
        n_good = len(good_rows)
        conf = round(min(0.5, n_good / 20.0), 4)
        return {
            "method": "insufficient_runs",
            "n_runs": n_runs,
            "loso_target_retention_rate": None,
            "mean_volume_ratio": None,
            "prior_confidence": conf,
            "recommended_prior_weight": round(min(0.4, n_good / 25.0), 4),
            "negative_transfer_warning": False,
            "note": f"only {n_runs} distinct run(s) with good points; need >= 3 for full LORO calibration",
        }

    # Global parameter spans for normalized box volume ratio.
    global_stats = _param_stats(good_rows)
    varying_dims = [k for k, st in sorted(global_stats.items()) if st["span"] > 1e-12]
    if not varying_dims:
        return {
            "method": "leave_one_run_out",
            "n_runs": n_runs,
            "loso_target_retention_rate": 1.0,
            "mean_volume_ratio": 1.0,
            "prior_confidence": round(0.6 + 0.4 * min(1.0, n_runs / 5.0), 4),
            "recommended_prior_weight": 0.5,
            "negative_transfer_warning": False,
            "note": "all good points share identical parameters",
        }

    retained_total = 0
    tested_total = 0
    vol_ratios: list[float] = []
    for held_out in sorted(by_run):
        train = [r for rid, items in by_run.items() if rid != held_out for r in items]
        test = by_run[held_out]
        if not train or not test:
            continue
        train_buckets: dict[str, list[float]] = defaultdict(list)
        for r in train:
            for k, v in _numeric_params(r).items():
                if k in varying_dims:
                    train_buckets[k].append(v)

        iqr_bounds: dict[str, tuple[float, float]] = {}
        vol_ratio = 1.0
        for k in varying_dims:
            vals = sorted(train_buckets.get(k) or [])
            if not vals:
                continue
            g_span = global_stats[k]["span"]
            if len(vals) >= 4:
                core_lo = _quantile(vals, 0.25)
                core_hi = _quantile(vals, 0.75)
                pad = margin_ratio * max(core_hi - core_lo, 0.08 * g_span)
            else:
                core_lo, core_hi = vals[0], vals[-1]
                pad = margin_ratio * max(core_hi - core_lo, 0.05 * g_span)
            lo = max(global_stats[k]["min"], core_lo - pad)
            hi = min(global_stats[k]["max"], core_hi + pad)
            iqr_bounds[k] = (lo, hi)
            vol_ratio *= max(0.0, min(1.0, (hi - lo) / g_span))
        if not iqr_bounds:
            continue
        vol_ratios.append(vol_ratio)

        for r in test:
            params = _numeric_params(r)
            shared = [k for k in iqr_bounds if k in params]
            if not shared:
                continue
            tested_total += 1
            if all(iqr_bounds[k][0] <= params[k] <= iqr_bounds[k][1] for k in shared):
                retained_total += 1

    if tested_total == 0:
        return {
            "method": "insufficient_runs",
            "n_runs": n_runs,
            "loso_target_retention_rate": None,
            "mean_volume_ratio": None,
            "prior_confidence": 0.0,
            "recommended_prior_weight": 0.0,
            "negative_transfer_warning": False,
            "note": "runs do not share overlapping numeric parameters for LORO validation",
        }

    retention = retained_total / tested_total
    mean_vol = sum(vol_ratios) / len(vol_ratios) if vol_ratios else 1.0
    run_factor = min(1.0, n_runs / 5.0)
    prior_conf = max(0.0, min(1.0, retention * (0.6 + 0.4 * run_factor)))
    neg_warning = retention < 0.5 or prior_conf < 0.4
    rec_weight = 0.0 if retention < 0.25 else min(0.85, prior_conf)
    if n_runs == 2:
        note = "2-run leave-one-run-out cross-check (lower statistical power than >=3 runs)"
    else:
        note = f"leave-one-run-out over {n_runs} runs ({retained_total}/{tested_total} held-out points retained)"
    if neg_warning:
        note += "; warning: low cross-run retention suggests possible negative transfer or regime shift"
    return {
        "method": "leave_one_run_out",
        "n_runs": n_runs,
        "loso_target_retention_rate": round(retention, 4),
        "mean_volume_ratio": round(mean_vol, 4),
        "prior_confidence": round(prior_conf, 4),
        "recommended_prior_weight": round(rec_weight, 4),
        "negative_transfer_warning": neg_warning,
        "note": note,
    }


def _dimension_hints(
    sensitivities: list[dict[str, Any]],
    stats: Mapping[str, Mapping[str, float]],
) -> list[dict[str, Any]]:
    if not sensitivities:
        return [
            {"param": k, "role": "unknown_sensitivity", "elasticity": None, "source_asset_id": None}
            for k in sorted(stats)
        ]
    max_abs = max((s["abs_score"] for s in sensitivities), default=0.0)
    hints: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in sensitivities:
        ratio = (item["abs_score"] / max_abs) if max_abs > 1e-12 else 0.0
        if ratio >= 0.4:
            role = "active_tune"
        elif ratio >= 0.12:
            role = "fine_tune"
        else:
            role = "freeze_candidate"
        hints.append({
            "param": item["param"],
            "role": role,
            "relative_importance": round(ratio, 4),
            "elasticity": item["score"],
            "target": item["target"],
            "source_asset_id": item["asset_id"],
        })
        seen.add(item["param"])
    for key in sorted(stats):
        if key not in seen:
            hints.append({
                "param": key,
                "role": "unranked",
                "relative_importance": None,
                "elasticity": None,
                "target": "",
                "source_asset_id": None,
            })
    return hints


def _caution_zones(bad_rows: list[Mapping[str, Any]], limit: int = 3) -> list[dict[str, Any]]:
    if not bad_rows:
        return []
    stats = _param_stats(bad_rows)
    if not stats:
        return []
    return [
        {
            "zone_id": f"C{idx + 1}",
            "n_failures": len(bad_rows),
            "bounds": {
                k: {"min": st["min"], "median": st["median"], "max": st["max"]}
                for k, st in stats.items()
            },
            "sample_asset_ids": [r["asset_id"] for r in bad_rows[:10]],
            "note": "empirical failure region (soft caution hint, not a hard physical ban)",
        }
        for idx in range(min(1, limit))
    ]


def _space_mapping_offsets(
    by_tier: Mapping[str, list[Mapping[str, Any]]],
) -> list[dict[str, Any]]:
    """Compute empirical space-mapping median parameter & metric shifts between fidelity tiers."""
    if len(by_tier) < 2:
        return []
    ordered_tiers = sorted(
        by_tier.keys(),
        key=lambda t: (_FIDELITY_RANK.get(t.strip().lower(), 5), t.strip().lower()),
    )
    offsets: list[dict[str, Any]] = []
    for i in range(len(ordered_tiers)):
        for j in range(i + 1, len(ordered_tiers)):
            low_tier = ordered_tiers[i]
            high_tier = ordered_tiers[j]
            low_items = by_tier[low_tier]
            high_items = by_tier[high_tier]
            # Prefer feasible points when both tiers have them so offset tracks optimum shift.
            low_good = [r for r in low_items if r.get("feasible") == 1]
            high_good = [r for r in high_items if r.get("feasible") == 1]
            use_low = low_good if (low_good and high_good) else low_items
            use_high = high_good if (low_good and high_good) else high_items

            low_params: dict[str, list[float]] = defaultdict(list)
            high_params: dict[str, list[float]] = defaultdict(list)
            for r in use_low:
                for k, v in _numeric_params(r).items():
                    low_params[k].append(v)
            for r in use_high:
                for k, v in _numeric_params(r).items():
                    high_params[k].append(v)
            overlap = sorted(set(low_params) & set(high_params))
            if not overlap:
                continue
            delta_params = {
                k: round(float(median(high_params[k])) - float(median(low_params[k])), 6)
                for k in overlap
            }
            delta_metrics: dict[str, float] = {}
            for mkey in ("cost", "s11_max_db", "s21_min_db"):
                lv = [float(r[mkey]) for r in use_low if r.get(mkey) is not None and math.isfinite(float(r[mkey]))]
                hv = [float(r[mkey]) for r in use_high if r.get(mkey) is not None and math.isfinite(float(r[mkey]))]
                if lv and hv:
                    delta_metrics[mkey] = round(float(median(hv)) - float(median(lv)), 6)
            offsets.append({
                "low_tier": low_tier,
                "high_tier": high_tier,
                "delta_params_median": delta_params,
                "delta_metrics_median": delta_metrics,
                "n_high": len(use_high),
                "n_low": len(use_low),
                "derived": True,
            })
    return offsets


def _multifidelity_delta(all_rows: list[Mapping[str, Any]]) -> dict[str, Any]:
    by_tier: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for row in all_rows:
        tier = str(row.get("fidelity_tier") or ("real_solver" if row.get("real_solver") == 1 else "unknown"))
        by_tier[tier].append(row)
    summary: dict[str, dict[str, Any]] = {}
    for tier, items in sorted(by_tier.items()):
        s11s = [float(i["s11_max_db"]) for i in items if i.get("s11_max_db") is not None]
        s21s = [float(i["s21_min_db"]) for i in items if i.get("s21_min_db") is not None]
        costs = [float(i["cost"]) for i in items if i.get("cost") is not None]
        summary[tier] = {
            "count": len(items),
            "median_s11_max_db": median(s11s) if s11s else None,
            "median_s21_min_db": median(s21s) if s21s else None,
            "median_cost": median(costs) if costs else None,
        }
    return {
        "tiers": summary,
        "n_tiers": len(summary),
        "space_mapping_offsets": _space_mapping_offsets(by_tier),
    }


def _filter_rows(
    rows: list[Mapping[str, Any]],
    *,
    allow_fake: bool,
    real_solver_only: bool,
    include_unverified: bool,
) -> list[dict[str, Any]]:
    """Defensively enforce contract-audit and fidelity filters over facet rows."""
    out: list[dict[str, Any]] = []
    for row in rows:
        if not include_unverified and row.get("contract_verified") == 0:
            continue
        tier = str(row.get("fidelity_tier") or "").strip().lower()
        if real_solver_only:
            if row.get("real_solver") != 1:
                continue
        elif not allow_fake and tier == "fake":
            continue
        out.append(dict(row))
    return out


def build_acceleration_plan(
    store: Store,
    template: str,
    *,
    band: str | None = None,
    substrate: str | None = None,
    real_solver_only: bool = False,
    allow_fake: bool = False,
    include_unverified: bool = False,
    max_points: int = 5000,
    max_basins: int = 5,
) -> dict[str, Any]:
    """Build an empirical optimization acceleration plan for ``template``."""
    tpl = template.strip()
    if not tpl:
        raise ValueError("template must not be empty")

    raw_rows = store.query_facets(
        kinds=("design_run", "eval_point", "design_point", "verified_design"),
        template=tpl,
        band=band or None,
        substrate=substrate or None,
        exclude_unverified=not include_unverified,
        real_solver_only=real_solver_only,
        limit=max_points,
    )
    all_rows = _filter_rows(
        raw_rows,
        allow_fake=allow_fake,
        real_solver_only=real_solver_only,
        include_unverified=include_unverified,
    )
    good_rows = [r for r in all_rows if r.get("feasible") == 1]
    if not good_rows:
        # Fall back to non-failed rows with recorded cost, explicitly noted.
        costed = [r for r in all_rows if r.get("feasible") != 0 and r.get("cost") is not None]
        costed.sort(key=lambda r: float(r["cost"]))
        good_rows = costed[: max(1, len(costed) // 4)] if costed else []
        good_basis = "lowest_cost_quartile_non_failed"
    else:
        good_basis = "explicitly_feasible"
    bad_rows = [r for r in all_rows if r.get("feasible") == 0]

    stats = _param_stats(good_rows)
    basins, basin_members = _cluster_basins(good_rows, stats, max_basins=max_basins)
    correlated_basins: list[dict[str, Any]] = []
    for b, members in zip(basins, basin_members, strict=True):
        cb = _build_correlated_basin(b["basin_id"], members)
        if cb is not None:
            correlated_basins.append(cb)
    mixture_prior = _build_mixture_prior(correlated_basins)
    confidence = _leave_one_run_out_confidence(good_rows)
    sensitivities = _top_sensitivities(store, tpl, limit=16)
    hints = _dimension_hints(sensitivities, stats)
    caution = _caution_zones(bad_rows)
    mf_delta = _multifidelity_delta(all_rows)

    return {
        "schema": "dkb.acceleration_plan.v1",
        "template": tpl,
        "band": band or "",
        "substrate": substrate or "",
        "real_solver_only": real_solver_only,
        "allow_fake": allow_fake,
        "include_unverified": include_unverified,
        "n_total_facets": len(all_rows),
        "n_good_facets": len(good_rows),
        "n_bad_facets": len(bad_rows),
        "good_basis": good_basis,
        "parameter_ranges": stats,
        "basins": basins,
        "correlated_basins": correlated_basins,
        "mixture_prior": mixture_prior,
        "confidence": confidence,
        "dimension_hints": hints,
        "caution_zones": caution,
        "multifidelity_map": mf_delta,
        "source_asset_ids": [r["asset_id"] for r in good_rows[:25]],
        "derived": True,
        "not_a_solver_result": True,
        "derived_method": "facet_quantiles+greedy_basin_clustering+shrinkage_mahalanobis+loro_confidence+elasticity_hints",
    }


def score_candidate_ood(plan: Mapping[str, Any], params: Mapping[str, float]) -> dict[str, Any]:
    """Score a candidate point for out-of-distribution risk against box bounds and Mahalanobis ellipsoids."""
    cand = {
        str(k): float(v)
        for k, v in params.items()
        if not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(float(v))
    }
    box_violations: list[str] = []
    param_ranges = plan.get("parameter_ranges") or {}
    if isinstance(param_ranges, Mapping):
        for key in sorted(param_ranges):
            if key not in cand:
                continue
            st = param_ranges[key]
            if not isinstance(st, Mapping):
                continue
            lo = st.get("min")
            hi = st.get("max")
            if lo is None or hi is None:
                continue
            if cand[key] < float(lo) or cand[key] > float(hi):
                box_violations.append(f"{key}={cand[key]:g} outside [{float(lo):g}, {float(hi):g}]")

    min_dist: float | None = None
    min_thresh: float | None = None
    for basin in plan.get("correlated_basins") or []:
        if not isinstance(basin, Mapping):
            continue
        dims = basin.get("dims") or []
        mean = basin.get("mean") or []
        cov = basin.get("cov") or []
        if not dims or len(dims) != len(mean) or len(cov) != len(dims):
            continue
        if not all(d in cand for d in dims):
            continue
        cov_inv = _invert_spd(cov)
        vec = [cand[d] for d in dims]
        dist = _mahalanobis_distance(vec, mean, cov_inv)
        thresh_raw = basin.get("mahalanobis_p95")
        if thresh_raw is None:
            thresh_raw = basin.get("mahalanobis_p90")
        thresh = float(thresh_raw) if thresh_raw is not None else None
        if min_dist is None or dist < min_dist:
            min_dist = dist
            min_thresh = thresh

    mahal_ood = min_dist is not None and min_thresh is not None and min_dist > min_thresh
    return {
        "ood": bool(box_violations) or mahal_ood,
        "mahalanobis_min": round(min_dist, 6) if min_dist is not None else None,
        "threshold": round(min_thresh, 6) if min_thresh is not None else None,
        "box_violations": box_violations,
        "derived": True,
    }


def nearest_eval_lookup(
    store: Store,
    template: str,
    params: Mapping[str, float],
    *,
    band: str | None = None,
    substrate: str | None = None,
    real_solver_only: bool = False,
    allow_fake: bool = False,
    include_unverified: bool = False,
    k: int = 5,
    max_points: int = 5000,
) -> dict[str, Any]:
    """Normalized Euclidean k-NN lookup over historical evaluations (stdlib only)."""
    tpl = template.strip()
    if not tpl:
        raise ValueError("template must not be empty")
    query = {
        str(key): float(val)
        for key, val in params.items()
        if not isinstance(val, bool) and isinstance(val, (int, float)) and math.isfinite(float(val))
    }
    if not query:
        raise ValueError("params must contain at least one finite numeric value")

    raw_rows = store.query_facets(
        kinds=("eval_point", "design_run", "design_point", "verified_design"),
        template=tpl,
        band=band or None,
        substrate=substrate or None,
        exclude_unverified=not include_unverified,
        real_solver_only=real_solver_only,
        limit=max_points,
    )
    rows = _filter_rows(
        raw_rows,
        allow_fake=allow_fake,
        real_solver_only=real_solver_only,
        include_unverified=include_unverified,
    )
    stats = _param_stats(rows)
    dims = [d for d in sorted(query) if d in stats]
    if not dims:
        return {
            "schema": "dkb.nearest_eval.v1",
            "template": tpl,
            "query": query,
            "shared_dims": [],
            "neighbors": [],
            "estimate": {},
            "derived": True,
            "not_a_solver_result": True,
            "warning": "no historical evaluations share numeric parameter names with query",
        }

    scored: list[tuple[float, dict[str, Any], dict[str, float]]] = []
    for row in rows:
        rparams = _numeric_params(row)
        shared = [d for d in dims if d in rparams]
        if not shared:
            continue
        sq = 0.0
        deltas: dict[str, float] = {}
        for d in shared:
            span = stats[d]["span"]
            diff = rparams[d] - query[d]
            deltas[d] = diff
            norm_diff = (diff / span) if span > 1e-12 else (0.0 if abs(diff) <= 1e-12 else 1.0)
            sq += norm_diff * norm_diff
        dist = math.sqrt(sq / len(shared))
        scored.append((dist, dict(row), deltas))

    scored.sort(key=lambda item: (item[0], str(item[1]["asset_id"])))
    top = scored[: max(1, int(k))]
    neighbors: list[dict[str, Any]] = []
    for dist, row, deltas in top:
        neighbors.append({
            "asset_id": row["asset_id"],
            "kind": row["kind"],
            "run_id": row["run_id"],
            "distance": round(dist, 6),
            "cost": row["cost"],
            "s11_max_db": row["s11_max_db"],
            "s21_min_db": row["s21_min_db"],
            "verdict": row["status"],
            "fidelity_tier": row["fidelity_tier"],
            "real_solver": bool(row["real_solver"]) if row["real_solver"] is not None else None,
            "params": _numeric_params(row),
            "deltas": deltas,
        })

    # Inverse-distance weighted empirical estimate (explicitly flagged non-solver).
    # dB quantities are averaged in linear power domain (10**(dB/10)) then converted back to dB.
    estimate: dict[str, float] = {}
    for metric in ("cost", "s11_max_db", "s21_min_db"):
        pairs = [
            (1.0 / (n["distance"] + 1e-6), float(n[metric]))
            for n in neighbors
            if n.get(metric) is not None and math.isfinite(float(n[metric]))
        ]
        if pairs:
            w_sum = sum(w for w, _ in pairs)
            if metric in ("s11_max_db", "s21_min_db"):
                mean_pwr = sum(w * (10.0 ** (v / 10.0)) for w, v in pairs) / w_sum
                estimate[metric] = 10.0 * math.log10(max(mean_pwr, 1e-24))
            else:
                estimate[metric] = sum(w * v for w, v in pairs) / w_sum

    return {
        "schema": "dkb.nearest_eval.v1",
        "template": tpl,
        "band": band or "",
        "substrate": substrate or "",
        "real_solver_only": real_solver_only,
        "allow_fake": allow_fake,
        "include_unverified": include_unverified,
        "query": query,
        "shared_dims": dims,
        "n_candidates": len(scored),
        "neighbors": neighbors,
        "estimate": estimate,
        "derived": True,
        "not_a_solver_result": True,
        "derived_method": "normalized_euclidean_idw_knn",
        "warning": "empirical interpolation from historical evaluations; verify with a physics solver",
    }
