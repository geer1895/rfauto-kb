"""Empirical optimization acceleration plans and nearest-evaluation lookup.

Connects ``rfauto-kb`` directly to optimization / acceleration workflows (pure
stdlib, zero numpy hard dependency):
- robust parameter quantiles (``p10``/``median``/``p90``) over feasible facets
- multi-modal basin clustering so optimizers avoid averaging distinct topologies
- sensitivity-based dimension-freezing hints
- negative-prior caution zones mined from infeasible/failed evaluations
- multi-fidelity delta map comparing low-fidelity vs high-fidelity recorded runs
- normalized k-NN historical evaluation lookup (``not_a_solver_result=True``)
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Mapping
from statistics import median
from typing import Any

from .store import Store
from .worked_case import _top_sensitivities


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
) -> list[dict[str, Any]]:
    """Greedy normalized-space basin clustering (stdlib only, deterministic)."""
    dims = [k for k, st in sorted(stats.items()) if st["span"] > 1e-12]
    if not dims or not rows:
        return []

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
    return out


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
    return {"tiers": summary, "n_tiers": len(summary)}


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
    basins = _cluster_basins(good_rows, stats, max_basins=max_basins)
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
        "dimension_hints": hints,
        "caution_zones": caution,
        "multifidelity_map": mf_delta,
        "source_asset_ids": [r["asset_id"] for r in good_rows[:25]],
        "derived": True,
        "not_a_solver_result": True,
        "derived_method": "facet_quantiles+greedy_basin_clustering+elasticity_hints",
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
