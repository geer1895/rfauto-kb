"""Prior parameter range derivation from historical design points.

Supports outlier-resistant quantile/IQR bounding as well as full min-max
envelope bounding, with explicit leakage filtering and provenance tracking.
"""

from __future__ import annotations

import copy
import json
import math
from typing import Any

from .store import Store


def _is_num(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _linear_quantile(sorted_vals: list[float], q: float) -> float:
    """Compute linear-interpolated quantile ``q`` in ``[0, 1]`` for non-empty sorted values."""
    n = len(sorted_vals)
    if n == 1:
        return sorted_vals[0]
    pos = q * (n - 1)
    lo = int(math.floor(pos))
    hi = min(lo + 1, n - 1)
    frac = pos - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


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


def outcome_points_pack(
    store: Store,
    template_family: str,
    *,
    metric_key: str | None = "s11_db_max_in_band",
    fidelity: str | None = None,
    allow_fake: bool = False,
    include_unverified: bool = False,
) -> dict[str, Any]:
    """Collect historical single-run ``design_run`` assets that record both ``params`` and ``outcome`` metrics.

    ``metric_key`` names the outcome a point must record. ``None`` takes every run that
    recorded an outcome at all, for callers that only need the parameters and the band
    (runs record the same quantity under plain and band-suffixed names, such as
    ``s11_db_max_in_band@2.3-2.5``); such a point's cost is the run's own, or 0 when it has none.
    """
    from .causal_graph import nda_asset_ids
    from .contract_bridge import is_contract_verified

    nda_blocked = nda_asset_ids(store)
    n_nda_excluded = 0
    points: list[dict[str, Any]] = []
    recorded_bounds: dict[str, dict[str, float]] = {}
    rows: list[Any] | None = None
    try:
        has_facet = store.conn.execute(
            "SELECT 1 FROM design_facets WHERE kind = 'design_run' LIMIT 1"
        ).fetchone()
    except Exception:
        has_facet = None
    if has_facet is not None:
        facet_rows = store.query_facets(
            kinds=("design_run",),
            template=template_family,
            template_match="family",
            exclude_unverified=not include_unverified,
            exclude_nda=False,  # Counted and dropped immediately below via fail-closed nda_blocked.
            limit=100_000,
        )
        facet_ids = [str(r["asset_id"]) for r in facet_rows]
        rows = []
        for start in range(0, len(facet_ids), 400):
            chunk = facet_ids[start : start + 400]
            marks = ",".join("?" * len(chunk))
            rows.extend(
                store.conn.execute(
                    f"SELECT asset_id, fields_json FROM assets WHERE asset_id IN ({marks})",
                    chunk,
                ).fetchall()
            )
    else:
        rows = store.conn.execute(
            "SELECT asset_id, fields_json FROM assets WHERE kind = 'design_run' AND json_extract(fields_json, '$.template_family') = ?",
            (template_family,),
        ).fetchall()
    for row in rows:
        if str(row["asset_id"]) in nda_blocked:
            n_nda_excluded += 1
            continue
        fields = json.loads(row["fields_json"] or "{}")
        if fields.get("template_family") != template_family:
            continue
        if not include_unverified and is_contract_verified(fields) is False:
            continue
        tier = str(fields.get("fidelity_tier") or fields.get("channel") or "")
        if not allow_fake and tier == "fake":
            continue
        if fidelity and tier != fidelity:
            continue
        params = fields.get("params")
        outcome = fields.get("outcome")
        if not isinstance(params, dict) or not isinstance(outcome, dict):
            continue
        metric_val = outcome.get(metric_key) if metric_key else None
        if metric_key and not _is_num(metric_val):
            continue
        bounds = fields.get("bounds")
        if isinstance(bounds, dict):
            for k, span in bounds.items():
                if isinstance(span, dict) and _is_num(span.get("low")) and _is_num(span.get("high")):
                    cur = recorded_bounds.get(str(k))
                    lo, hi = float(span["low"]), float(span["high"])
                    recorded_bounds[str(k)] = (
                        {"low": min(cur["low"], lo), "high": max(cur["high"], hi)} if cur else {"low": lo, "high": hi}
                    )
        raw_cost = fields.get("cost")
        cost_val = float(raw_cost) if _is_num(raw_cost) else None
        points.append({
            "asset_id": row["asset_id"],
            "run_id": fields.get("run_id"),
            "fidelity_tier": tier or None,
            "channel": fields.get("channel"),
            "band_ghz": fields.get("band_ghz") or fields.get("freq_range_ghz"),
            "substrate": fields.get("substrate"),
            "cost": cost_val,
            "params": {str(k): v for k, v in params.items()},
            "metrics": {str(k): v for k, v in outcome.items()},
        })
    points.sort(key=lambda pt: (
        0 if _is_num(pt["cost"]) else 1,
        float(pt["cost"]) if _is_num(pt["cost"]) else (
            float(pt["metrics"][metric_key])
            if (metric_key and _is_num(pt["metrics"].get(metric_key)))
            else math.inf
        ),
        str(pt["asset_id"]),
    ))
    return {
        "template_family": template_family,
        "recorded_bounds": recorded_bounds,
        "points": points,
        "n_nda_excluded": n_nda_excluded,
    }


def _metric_value_for_leakage(metrics: dict[str, Any], metric_key: str) -> float | None:
    """Return exact metric value, or the minimum matching band-suffixed ``metric_key@*`` value."""
    direct = metrics.get(metric_key)
    if _is_num(direct):
        return float(direct)
    prefix = f"{metric_key}@"
    suffixed = [float(v) for k, v in metrics.items() if str(k).startswith(prefix) and _is_num(v)]
    return min(suffixed) if suffixed else None


def derive_prior_bounds(
    pack: dict[str, Any],
    *,
    param_names: list[str] | tuple[str, ...] | None = None,
    cold_bounds: dict[str, tuple[float, float]] | None = None,
    method: str = "iqr",
    margin_ratio: float = 0.15,
    top_k: int = 15,
    exclude_target_le: float | None = None,
    metric_key: str = "s11_db_max_in_band",
) -> dict[str, Any]:
    """Derive bounded search ranges from historical ``prior_pack`` points.

    Args:
        pack: Output of ``prior_pack`` (optionally enriched via ``enrich_pack_metrics``).
        param_names: Ordered parameter names to bound; defaults to recorded/cold bounds.
        cold_bounds: Fallback outer bounds ``{param: (low, high)}`` used for clipping/fallback.
        method: ``"iqr"`` (25th-75th quantile + adaptive margin when >= 4 points,
            falling back to ``"minmax"`` when fewer than 4 survive) or ``"minmax"``.
        margin_ratio: Fractional margin applied around the selected spread.
        top_k: Maximum top-ranked candidate points used to fit bounds.
        exclude_target_le: Optional anti-leakage threshold; points whose
            ``metric_key <= exclude_target_le`` are excluded before selection.
        metric_key: Metric name checked for ``exclude_target_le`` and tie-breaking.
    """
    if method not in ("iqr", "minmax"):
        raise ValueError(f"unknown bounds method {method!r}; expected 'iqr' or 'minmax'")

    recorded = pack.get("recorded_bounds") or {}
    base_bounds: dict[str, tuple[float, float]] = {}
    if cold_bounds:
        for k, (lo, hi) in cold_bounds.items():
            flo, fhi = float(lo), float(hi)
            if flo > fhi:
                flo, fhi = fhi, flo
            base_bounds[k] = (flo, fhi)
    for k, span in recorded.items():
        if isinstance(span, dict) and _is_num(span.get("low")) and _is_num(span.get("high")):
            if k not in base_bounds:
                flo, fhi = float(span["low"]), float(span["high"])
                if flo > fhi:
                    flo, fhi = fhi, flo
                base_bounds[k] = (flo, fhi)

    target_params = list(param_names) if param_names else list(base_bounds.keys())
    if not target_params:
        target_params = sorted(
            {
                str(k)
                for pt in (pack.get("points") or [])
                if isinstance(pt.get("params"), dict)
                for k, v in pt["params"].items()
                if _is_num(v)
            }
        )

    stats = {"given": 0, "excluded_leakage": 0, "excluded_incomplete": 0, "kept": 0}
    candidates: list[dict[str, Any]] = []
    for pt in pack.get("points") or []:
        stats["given"] += 1
        metrics = pt.get("metrics") or {}
        metric_val = _metric_value_for_leakage(metrics, metric_key)
        if exclude_target_le is not None and metric_val is not None and metric_val <= float(exclude_target_le):
            stats["excluded_leakage"] += 1
            continue
        params = pt.get("params") or {}
        if not target_params or not all(_is_num(params.get(name)) for name in target_params):
            stats["excluded_incomplete"] += 1
            continue
        cost_val = float(pt["cost"]) if _is_num(pt.get("cost")) else float("inf")
        sort_metric = metric_val if metric_val is not None else cost_val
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
        return {
            "method": "fallback",
            "bounds": derived,
            "fallback": True,
            "stats": stats,
            "sources": [],
            "provenance": [],
        }

    use_iqr = method == "iqr" and len(chosen) >= 4
    effective_method = "iqr" if use_iqr else "minmax"
    fallback_params: list[str] = []
    for name in target_params:
        vals = sorted(float(item["point"]["params"][name]) for item in chosen)
        vmin, vmax = vals[0], vals[-1]
        rec = recorded.get(name)
        if isinstance(rec, dict) and _is_num(rec.get("low")) and _is_num(rec.get("high")):
            clip_lo, clip_hi = float(rec["low"]), float(rec["high"])
        elif name in base_bounds:
            clip_lo, clip_hi = base_bounds[name]
        else:
            clip_lo, clip_hi = -float("inf"), float("inf")
        if clip_lo > clip_hi:
            clip_lo, clip_hi = clip_hi, clip_lo
        full_span = vmax - vmin
        box_w = (clip_hi - clip_lo) if math.isfinite(clip_hi - clip_lo) else max(full_span, 1.0)
        if use_iqr:
            core_lo = _linear_quantile(vals, 0.25)
            core_hi = _linear_quantile(vals, 0.75)
            pad = float(margin_ratio) * max(core_hi - core_lo, 0.08 * box_w)
        else:
            core_lo, core_hi = vmin, vmax
            pad = float(margin_ratio) * max(full_span, 0.05 * box_w)
        lo = max(clip_lo, core_lo - pad)
        hi = min(clip_hi, core_hi + pad)
        if lo > hi:
            if name in base_bounds:
                lo, hi = base_bounds[name]
                fallback_params.append(name)
            elif math.isfinite(clip_lo) and math.isfinite(clip_hi):
                lo, hi = clip_lo, clip_hi
                fallback_params.append(name)
            else:
                lo = hi = 0.5 * (core_lo + core_hi)
        derived[name] = {"low": round(lo, 6), "high": round(hi, 6)}

    sources = sorted({
        str(item["point"].get("run_id") or item["point"].get("asset_id") or "")
        for item in chosen
        if item["point"].get("run_id") or item["point"].get("asset_id")
    })
    provenance = [
        {
            "asset_id": pt.get("asset_id"),
            "run_id": pt.get("run_id"),
            "cost": pt.get("cost"),
            "fidelity_tier": pt.get("fidelity_tier"),
            "source_file": pt.get("source_file"),
        }
        for pt in (item["point"] for item in chosen[:20])
    ]
    result: dict[str, Any] = {
        "method": effective_method,
        "bounds": derived,
        "fallback": bool(fallback_params),
        "stats": stats,
        "sources": sources[:20],
        "provenance": provenance,
    }
    if fallback_params:
        result["fallback_params"] = fallback_params
    return result
