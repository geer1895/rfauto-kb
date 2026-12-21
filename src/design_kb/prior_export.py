"""Optimizer prior specification export (PiBO/PrBO priors, drift guard, and diverse warm-start seeds).

Synthesizes empirical Optuna/Bayesian-optimization search-space specs strictly
from recorded library points, checks for cross-vintage parameter box drift
against a target recipe, and selects diverse warm-start seeds via farthest-point
(k-center) sampling. All outputs are marked ``derived=True`` with citations.
"""

from __future__ import annotations

import json
import math
import statistics
from typing import Any

from .context import substrate_key
from .diagnose import _pick_quote
from .priors import (
    _is_num,
    _linear_quantile,
    _metric_value_for_leakage,
    derive_prior_bounds,
    enrich_pack_metrics,
    outcome_points_pack,
)
from .store import Store


def _parse_target_bounds(raw: dict[str, Any] | None) -> dict[str, tuple[float, float]]:
    if not raw:
        return {}
    out: dict[str, tuple[float, float]] = {}
    for key, span in raw.items():
        if isinstance(span, (list, tuple)) and len(span) == 2 and _is_num(span[0]) and _is_num(span[1]):
            lo, hi = float(span[0]), float(span[1])
        elif isinstance(span, dict) and _is_num(span.get("low")) and _is_num(span.get("high")):
            lo, hi = float(span["low"]), float(span["high"])
        else:
            raise ValueError(f"invalid target_bounds entry for {key!r}: expected (low, high) or {{'low', 'high'}}")
        if lo > hi:
            lo, hi = hi, lo
        out[str(key)] = (lo, hi)
    return out


def parse_bound_flag(text: str) -> tuple[str, tuple[float, float]]:
    """Parse CLI ``PARAM=LOW:HIGH`` target bound string."""
    name, sep, rhs = text.partition("=")
    if not sep or not name.strip():
        raise ValueError(f"expected PARAM=LOW:HIGH, got {text!r}")
    parts = [p.strip() for p in rhs.split(":")]
    if len(parts) != 2:
        raise ValueError(f"expected PARAM=LOW:HIGH, got {text!r}")
    lo, hi = float(parts[0]), float(parts[1])
    if not (math.isfinite(lo) and math.isfinite(hi)):
        raise ValueError(f"bounds must be finite for {name!r}")
    if lo > hi:
        lo, hi = hi, lo
    return name.strip(), (lo, hi)


def pibo_prior_density(point: dict[str, float], pibo_priors: dict[str, dict[str, Any]]) -> float:
    """Evaluate unnormalized truncated-Gaussian PiBO prior density (0.0 outside derived bounds)."""
    weight = 1.0
    used = 0
    for name, spec in pibo_priors.items():
        if name not in point or not _is_num(point[name]):
            continue
        x = float(point[name])
        lo, hi = float(spec["low"]), float(spec["high"])
        if x < lo or x > hi:
            return 0.0
        mu = float(spec["mu"])
        sigma = max(float(spec["sigma"]), 1e-9)
        weight *= math.exp(-0.5 * ((x - mu) / sigma) ** 2)
        used += 1
    return weight if used else 0.0


def _bimodal_hint(sorted_vals: list[float]) -> bool:
    if len(sorted_vals) < 4:
        return False
    span = sorted_vals[-1] - sorted_vals[0]
    if span <= 1e-12:
        return False
    max_gap = max(b - a for a, b in zip(sorted_vals, sorted_vals[1:], strict=False))
    return max_gap > 0.45 * span


def _select_diverse_seeds(
    candidates: list[dict[str, Any]],
    param_names: list[str],
    bounds: dict[str, dict[str, float]],
    n_seeds: int,
) -> list[dict[str, Any]]:
    """Select ``n_seeds`` diverse points via normalized k-center farthest-point sampling."""
    if n_seeds <= 0 or not candidates or not param_names:
        return []
    unique: list[dict[str, Any]] = []
    seen_coords: set[tuple[float, ...]] = set()
    for pt in candidates:
        params = pt.get("params") or {}
        if not all(_is_num(params.get(k)) for k in param_names):
            continue
        coord = tuple(round(float(params[k]), 6) for k in param_names)
        if coord in seen_coords:
            continue
        seen_coords.add(coord)
        unique.append(pt)
    if not unique:
        return []

    spans = {
        k: max(float((bounds.get(k) or {}).get("high", 1.0)) - float((bounds.get(k) or {}).get("low", 0.0)), 1e-9)
        for k in param_names
    }

    def _dist(a: dict[str, Any], b: dict[str, Any]) -> float:
        pa, pb = a["params"], b["params"]
        return math.sqrt(sum(((float(pa[k]) - float(pb[k])) / spans[k]) ** 2 for k in param_names))

    chosen = [unique[0]]
    remaining = unique[1:]
    while remaining and len(chosen) < n_seeds:
        best_idx = max(
            range(len(remaining)),
            key=lambda i: min(_dist(remaining[i], sel) for sel in chosen),
        )
        chosen.append(remaining.pop(best_idx))
    return chosen


def build_prior_spec(
    store: Store,
    template_family: str,
    *,
    target_bounds: dict[str, Any] | None = None,
    band_ghz: list[float] | None = None,
    f0_ghz: float | None = None,
    substrate: str | None = None,
    fidelity: str | None = None,
    allow_fake: bool = False,
    include_unverified: bool = False,
    include_outcomes: bool = True,
    method: str = "iqr",
    margin_ratio: float = 0.15,
    top_k: int = 15,
    n_diverse_seeds: int = 3,
    metric_key: str = "s11_db_max_in_band",
    exclude_target_le: float | None = None,
) -> dict[str, Any]:
    """Build an optimizer-ready prior spec with PiBO distributions, drift guard, and diverse seeds."""
    from .contract_bridge import is_contract_verified
    from .service import prior_pack

    parsed_targets = _parse_target_bounds(target_bounds)
    pack = prior_pack(
        store,
        template_family,
        band_ghz=band_ghz,
        f0_ghz=f0_ghz,
        substrate=substrate,
        top_k=max(top_k, 50),
        fidelity=fidelity,
        allow_fake=allow_fake,
    )
    enriched = enrich_pack_metrics(store, pack)
    if not include_unverified and enriched.get("points"):
        p_aids = [str(pt["asset_id"]) for pt in enriched["points"] if pt.get("asset_id")]
        unverified_ids: set[str] = set()
        for start in range(0, len(p_aids), 400):
            chunk = p_aids[start : start + 400]
            marks = ",".join("?" * len(chunk))
            for r in store.conn.execute(
                f"SELECT asset_id, fields_json FROM assets WHERE asset_id IN ({marks})", chunk
            ):
                if is_contract_verified(json.loads(r["fields_json"] or "{}")) is False:
                    unverified_ids.add(str(r["asset_id"]))
        if unverified_ids:
            enriched["points"] = [
                pt for pt in enriched["points"] if str(pt.get("asset_id") or "") not in unverified_ids
            ]

    if include_outcomes:
        out_pack = outcome_points_pack(
            store,
            template_family,
            metric_key=metric_key,
            fidelity=fidelity,
            allow_fake=allow_fake,
            include_unverified=include_unverified,
        )
        seen = {pt.get("asset_id") for pt in enriched.get("points") or []}
        want_sub = substrate_key(substrate) if substrate else ""
        want_band: tuple[float, float] | None = None
        if band_ghz and len(band_ghz) == 2 and _is_num(band_ghz[0]) and _is_num(band_ghz[1]):
            want_band = (min(float(band_ghz[0]), float(band_ghz[1])), max(float(band_ghz[0]), float(band_ghz[1])))
        elif f0_ghz is not None and _is_num(f0_ghz):
            want_band = (float(f0_ghz), float(f0_ghz))
        for pt in out_pack["points"]:
            if pt.get("asset_id") in seen:
                continue
            if want_sub:
                rec_sub = pt.get("substrate")
                if not rec_sub or want_sub not in substrate_key(rec_sub):
                    continue
            if want_band is not None:
                pt_band_raw = pt.get("band_ghz")
                if not (
                    isinstance(pt_band_raw, (list, tuple))
                    and len(pt_band_raw) == 2
                    and _is_num(pt_band_raw[0])
                    and _is_num(pt_band_raw[1])
                ):
                    continue
                p_lo, p_hi = min(float(pt_band_raw[0]), float(pt_band_raw[1])), max(float(pt_band_raw[0]), float(pt_band_raw[1]))
                if p_hi < want_band[0] - 1e-6 or p_lo > want_band[1] + 1e-6:
                    continue
            enriched.setdefault("points", []).append(pt)
            seen.add(pt.get("asset_id"))
        for k, span in (out_pack.get("recorded_bounds") or {}).items():
            enriched.setdefault("recorded_bounds", {}).setdefault(k, span)

    effective_top_k = max(int(top_k), 1)
    points = enriched.get("points") or []
    if parsed_targets:
        param_names = list(parsed_targets.keys())
    else:
        recorded_keys = list((enriched.get("recorded_bounds") or {}).keys())
        varying = sorted({
            str(k)
            for pt in points
            if isinstance(pt.get("params"), dict)
            for k, v in pt["params"].items()
            if _is_num(v) and str(k) not in ("f0_ghz", "z0_ohm")
        })
        param_names = recorded_keys or varying

    # Derive unclipped historical bounds first so drift_guard measures true overlap before clipping.
    unclipped = derive_prior_bounds(
        enriched,
        param_names=param_names or None,
        cold_bounds=None,
        method=method,
        margin_ratio=margin_ratio,
        top_k=effective_top_k,
        exclude_target_le=exclude_target_le,
        metric_key=metric_key,
    )
    unclipped_bounds = unclipped["bounds"]

    drift_warnings: list[str] = []
    per_param_overlap: dict[str, float] = {}
    safe_to_tighten = not unclipped["fallback"] and bool(unclipped_bounds)
    overlap_prod = 1.0
    if parsed_targets and unclipped_bounds:
        for name, (t_lo, t_hi) in parsed_targets.items():
            if name not in unclipped_bounds:
                continue
            p_lo, p_hi = float(unclipped_bounds[name]["low"]), float(unclipped_bounds[name]["high"])
            inter = max(0.0, min(p_hi, t_hi) - max(p_lo, t_lo))
            ratio_p = inter / max(p_hi - p_lo, 1e-9)
            per_param_overlap[name] = round(ratio_p, 4)
            overlap_prod *= ratio_p
            if ratio_p < 0.25:
                safe_to_tighten = False
                drift_warnings.append(
                    f"parameter {name} prior [{p_lo:g}, {p_hi:g}] has low overlap ({ratio_p:.1%}) "
                    f"with target [{t_lo:g}, {t_hi:g}]; possible vintage or synthesis drift"
                )

    derived = (
        derive_prior_bounds(
            enriched,
            param_names=param_names or None,
            cold_bounds=parsed_targets,
            method=method,
            margin_ratio=margin_ratio,
            top_k=effective_top_k,
            exclude_target_le=exclude_target_le,
            metric_key=metric_key,
        )
        if parsed_targets
        else unclipped
    )
    bounds = derived["bounds"]
    if derived["fallback"]:
        safe_to_tighten = False
        if not drift_warnings:
            drift_warnings.append("no qualifying historical points matched; fell back to outer bounds")

    # Reconstruct surviving ordered candidates matching derived["bounds"] parameters
    kept_points: list[dict[str, Any]] = []
    for pt in points:
        metrics = pt.get("metrics") or {}
        mv = _metric_value_for_leakage(metrics, metric_key)
        if exclude_target_le is not None and mv is not None and mv <= float(exclude_target_le):
            continue
        params = pt.get("params") or {}
        if bounds and not all(_is_num(params.get(name)) for name in bounds):
            continue
        kept_points.append(pt)
    def _kept_sort_key(pt: dict[str, Any]) -> tuple[float, float, str]:
        cost_val = float(pt["cost"]) if _is_num(pt.get("cost")) else float("inf")
        mv = _metric_value_for_leakage(pt.get("metrics") or {}, metric_key)
        sort_metric = mv if mv is not None else cost_val
        return (cost_val, sort_metric, str(pt.get("asset_id") or ""))

    kept_points.sort(key=_kept_sort_key)
    chosen = kept_points[:effective_top_k]

    pibo_priors: dict[str, dict[str, Any]] = {}
    optuna_search_space: dict[str, dict[str, Any]] = {}
    for name, span in bounds.items():
        lo, hi = float(span["low"]), float(span["high"])
        optuna_search_space[name] = {"type": "float", "low": lo, "high": hi}
        vals = sorted(float(pt["params"][name]) for pt in chosen if _is_num((pt.get("params") or {}).get(name)))
        if vals:
            mu = round(statistics.mean(vals), 6)
            std_raw = statistics.stdev(vals) if len(vals) >= 2 else 0.0
            sigma = round(max(std_raw, 0.1 * max(hi - lo, 1e-6), 1e-6), 6)
            q25 = round(_linear_quantile(vals, 0.25), 6)
            med = round(_linear_quantile(vals, 0.5), 6)
            q75 = round(_linear_quantile(vals, 0.75), 6)
        else:
            mu = round(0.5 * (lo + hi), 6)
            sigma = round(max(0.25 * (hi - lo), 1e-6), 6)
            q25 = round(lo + 0.25 * (hi - lo), 6)
            med = mu
            q75 = round(lo + 0.75 * (hi - lo), 6)
        conf = round(min(1.0, len(vals) / 15.0) * (0.5 if derived["fallback"] else 1.0), 3)
        pibo_priors[name] = {
            "distribution": "truncnorm",
            "low": lo,
            "high": hi,
            "mu": mu,
            "sigma": sigma,
            "q25": q25,
            "median": med,
            "q75": q75,
            "n_points": len(vals),
            "confidence": conf,
            "bimodal_hint": _bimodal_hint(vals),
        }

    seeds_raw = _select_diverse_seeds(chosen, list(bounds.keys()), bounds, n_diverse_seeds)
    diverse_seeds: list[dict[str, Any]] = []
    citations: list[dict[str, Any]] = []
    seen_cites: set[str] = set()
    for pt in seeds_raw:
        aid = pt.get("asset_id")
        asset = store.get_asset(aid) if aid else None
        files = [{"root": f["root"], "path": f["rel_path"]} for f in (asset or {}).get("files", [])[:1]]
        diverse_seeds.append({
            "asset_id": aid,
            "run_id": pt.get("run_id"),
            "fidelity_tier": pt.get("fidelity_tier"),
            "cost": pt.get("cost"),
            "params": {k: pt["params"][k] for k in bounds if k in (pt.get("params") or {})},
            "metrics": pt.get("metrics"),
        })
        if aid and aid not in seen_cites and asset is not None:
            seen_cites.add(aid)
            pref = f"cost: {pt['cost']}" if pt.get("cost") is not None else None
            entry: dict[str, Any] = {
                "claim": f"Seed point {aid} ({pt.get('fidelity_tier') or 'recorded'})",
                "asset_id": aid,
                "quote": _pick_quote(asset, pref),
            }
            if files:
                entry["expected_path"] = files[0]["path"]
            citations.append(entry)

    # Geometry-aware correlated basin models, mixture prior, and LORO confidence (additive, pure Python).
    from .acceleration import (
        _build_correlated_basin,
        _build_mixture_prior,
        _cluster_basins,
        _leave_one_run_out_confidence,
        _param_stats,
    )

    accel_rows = [
        {
            "asset_id": str(pt.get("asset_id") or ""),
            "run_id": str(pt.get("run_id") or ""),
            "cost": pt.get("cost"),
            "params": {k: pt["params"][k] for k in bounds if k in (pt.get("params") or {})},
        }
        for pt in kept_points
        if isinstance(pt.get("params"), dict)
    ]
    correlated_basins: list[dict[str, Any]] = []
    if accel_rows and bounds:
        a_stats = _param_stats(accel_rows)
        a_basins, a_members = _cluster_basins(accel_rows, a_stats)
        for basin_meta, members in zip(a_basins, a_members, strict=True):
            cb = _build_correlated_basin(basin_meta["basin_id"], members)
            if cb is not None:
                correlated_basins.append(cb)
    mixture_prior = _build_mixture_prior(correlated_basins)
    confidence = _leave_one_run_out_confidence(accel_rows) if accel_rows else None

    return {
        "template_family": template_family,
        "derived": True,
        "derived_method": "empirical_prior_from_recorded_runs",
        "bounds_method": derived["method"],
        "fallback": derived["fallback"],
        "stats": derived["stats"],
        "optuna_search_space": optuna_search_space,
        "pibo_priors": pibo_priors,
        "drift_guard": {
            "target_bounds_provided": bool(parsed_targets),
            "safe_to_tighten": safe_to_tighten,
            "overlap_ratio": round(overlap_prod, 4) if per_param_overlap else None,
            "per_param_overlap": per_param_overlap,
            "warnings": drift_warnings,
        },
        "correlated_basins": correlated_basins,
        "mixture_prior": mixture_prior,
        "confidence": confidence,
        "diverse_seeds": diverse_seeds,
        "sources": derived["sources"],
        "citations": citations,
        "notes": enriched.get("notes") or [],
    }
