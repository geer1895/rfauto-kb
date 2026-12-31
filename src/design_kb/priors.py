"""Prior parameter range derivation from historical design points.

Supports outlier-resistant quantile/IQR bounding as well as full min-max
envelope bounding, with explicit leakage filtering and provenance tracking.
"""

from __future__ import annotations

import copy
import json
import math
import re
import statistics
from collections.abc import Mapping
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


def _merge_outcome_and_metrics(fields: dict[str, Any]) -> dict[str, Any]:
    """Merge ``fields['outcome']`` and ``fields['metrics']`` without mutating input dicts."""
    merged: dict[str, Any] = {}
    outcome = fields.get("outcome")
    if isinstance(outcome, dict):
        merged.update(outcome)
    metrics = fields.get("metrics")
    if isinstance(metrics, dict):
        merged.update(metrics)
    return merged


def _observation_key(fields_or_pt: Mapping[str, Any], *, fallback_id: str = "") -> str:
    """Return the canonical independent physical observation deduplication key."""
    for src in (fields_or_pt, fields_or_pt.get("provenance_chain"), fields_or_pt.get("kb_provenance")):
        if not isinstance(src, Mapping):
            continue
        for key in ("observation_id", "solve_receipt_id"):
            val = src.get(key)
            if isinstance(val, str) and val.strip():
                tok = val.strip()
                if tok.lower().startswith("obs_sha256_"):
                    return f"sha:{tok[len('obs_sha256_'):].lower()}"
                return f"obs:{tok}"
    for sha_key in ("touchstone_sha256", "actual_touchstone_sha256"):
        sha = fields_or_pt.get(sha_key)
        if isinstance(sha, str) and sha.strip():
            return f"sha:{sha.strip().lower()}"
    aid = fallback_id or fields_or_pt.get("asset_id") or fields_or_pt.get("run_id") or ""
    return f"asset:{aid}"


def enrich_pack_metrics(store: Store, pack: dict[str, Any]) -> dict[str, Any]:
    """Attach merged ``fields.outcome`` and ``fields.metrics`` onto ``prior_pack`` points read-only."""
    out = copy.deepcopy(pack)
    points = out.get("points") or []
    aids = [pt["asset_id"] for pt in points if pt.get("asset_id")]
    metrics_by_id: dict[str, dict[str, Any]] = {}
    outcome_by_id: dict[str, dict[str, Any]] = {}
    prov_by_id: dict[str, dict[str, Any]] = {}
    for start in range(0, len(aids), 400):
        chunk = aids[start : start + 400]
        marks = ",".join("?" * len(chunk))
        for row in store.conn.execute(
            f"SELECT asset_id, fields_json FROM assets WHERE asset_id IN ({marks})", chunk
        ):
            data = json.loads(row["fields_json"] or "{}")
            if not isinstance(data, dict):
                continue
            merged = _merge_outcome_and_metrics(data)
            if merged:
                metrics_by_id[row["asset_id"]] = merged
            if isinstance(data.get("outcome"), dict):
                outcome_by_id[row["asset_id"]] = dict(data["outcome"])
            prov_info: dict[str, Any] = {}
            for pk in ("observation_id", "artifact_id", "design_id", "touchstone_sha256", "solve_receipt_id", "reexport_of", "derived_from"):
                if data.get(pk) is not None:
                    prov_info[pk] = data[pk]
            if isinstance(data.get("provenance_chain"), dict):
                prov_info["provenance_chain"] = dict(data["provenance_chain"])
            if prov_info:
                prov_by_id[row["asset_id"]] = prov_info
    for pt in points:
        aid = pt.get("asset_id")
        if not aid:
            continue
        if aid in metrics_by_id:
            existing = pt.get("metrics") if isinstance(pt.get("metrics"), dict) else {}
            merged_pt = dict(metrics_by_id[aid])
            merged_pt.update(existing)
            pt["metrics"] = merged_pt
        if aid in outcome_by_id and "outcome" not in pt:
            pt["outcome"] = outcome_by_id[aid]
        if aid in prov_by_id:
            for pk, pv in prov_by_id[aid].items():
                pt.setdefault(pk, pv)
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
    from .contract_bridge import is_contract_untrusted_for_prior
    from .nda import nda_asset_ids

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
        if not include_unverified and is_contract_untrusted_for_prior(fields):
            continue
        tier = str(fields.get("fidelity_tier") or fields.get("channel") or "")
        if not allow_fake and tier == "fake":
            continue
        if fidelity and tier != fidelity:
            continue
        params = fields.get("params")
        outcome = _merge_outcome_and_metrics(fields)
        if not isinstance(params, dict) or not outcome:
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
        pt_entry: dict[str, Any] = {
            "asset_id": row["asset_id"],
            "run_id": fields.get("run_id"),
            "fidelity_tier": tier or None,
            "channel": fields.get("channel"),
            "band_ghz": fields.get("band_ghz") or fields.get("freq_range_ghz"),
            "substrate": fields.get("substrate"),
            "cost": cost_val,
            "params": {str(k): v for k, v in params.items()},
            "metrics": {str(k): v for k, v in outcome.items()},
        }
        for pk in ("observation_id", "artifact_id", "design_id", "touchstone_sha256", "solve_receipt_id", "reexport_of"):
            if fields.get(pk) is not None:
                pt_entry[pk] = fields[pk]
        points.append(pt_entry)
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

    stats = {
        "given": 0,
        "excluded_leakage": 0,
        "excluded_incomplete": 0,
        "excluded_duplicate_observations": 0,
        "kept": 0,
        "n_artifacts": 0,
        "n_independent_observations": 0,
    }
    candidates: list[dict[str, Any]] = []
    seen_obs: dict[str, int] = {}
    for pt in pack.get("points") or []:
        stats["given"] += 1
        stats["n_artifacts"] += 1
        metrics = _merge_outcome_and_metrics(pt)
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
        cand = {"point": pt, "cost": cost_val, "metric": sort_metric}
        obs_key = _observation_key(pt)
        prev_idx = seen_obs.get(obs_key)
        if prev_idx is None:
            seen_obs[obs_key] = len(candidates)
            candidates.append(cand)
        else:
            stats["excluded_duplicate_observations"] += 1
            prev_pt = candidates[prev_idx]["point"]
            # Prefer non-reexport over repackaged copy, then lower cost / metric.
            if prev_pt.get("reexport_of") is not None and pt.get("reexport_of") is None:
                candidates[prev_idx] = cand
            elif (pt.get("reexport_of") is None) == (prev_pt.get("reexport_of") is None):
                if (cand["cost"], cand["metric"]) < (candidates[prev_idx]["cost"], candidates[prev_idx]["metric"]):
                    candidates[prev_idx] = cand

    stats["n_independent_observations"] = len(candidates)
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

# ---------------------------------------------------------------------------
# Prior spec export, negative priors & diverse seeds (merged from prior_export.py)
# ---------------------------------------------------------------------------


def _substrate_key(raw: Any) -> str:
    from .context import substrate_key

    return substrate_key(raw)


def _pick_quote_from_asset(asset: dict[str, Any] | None, preferred: str | None = None) -> str:
    from .diagnose import _pick_quote

    return _pick_quote(asset, preferred)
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


def _freq_band_bin(f0_ghz: float | None) -> str:
    if f0_ghz is None or not math.isfinite(f0_ghz) or f0_ghz <= 0.0:
        return "unknown"
    if f0_ghz < 1.0:
        return "sub_1g"
    if f0_ghz < 2.0:
        return "L"
    if f0_ghz < 4.0:
        return "S"
    if f0_ghz < 8.0:
        return "C"
    if f0_ghz < 12.0:
        return "X"
    if f0_ghz < 18.0:
        return "Ku"
    if f0_ghz < 26.5:
        return "K"
    if f0_ghz < 40.0:
        return "Ka"
    return "mmWave"


def _rel_bw_bin(bw_pct: float | None) -> str:
    if bw_pct is None or not math.isfinite(bw_pct) or bw_pct < 0.0:
        return "unknown"
    if bw_pct < 5.0:
        return "narrow"
    if bw_pct < 15.0:
        return "medium"
    if bw_pct < 40.0:
        return "wide"
    return "uwb"


def _load_facet_descriptors(store: Store, asset_ids: list[str]) -> dict[str, dict[str, Any]]:
    if not asset_ids:
        return {}
    row = store.conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='design_facets'"
    ).fetchone()
    if row is None:
        return {}
    out: dict[str, dict[str, Any]] = {}
    for start in range(0, len(asset_ids), 400):
        chunk = asset_ids[start : start + 400]
        marks = ",".join("?" * len(chunk))
        for r in store.conn.execute(
            f"SELECT asset_id, band, f_min_ghz, f_max_ghz, bw_pct, s21_max_db, s21_min_db, cost "
            f"FROM design_facets WHERE asset_id IN ({marks})",
            chunk,
        ):
            out[str(r["asset_id"])] = dict(r)
    return out


def _map_elites_cell(
    pt: dict[str, Any],
    facet: dict[str, Any] | None,
) -> tuple[str, str, str]:
    """Map one recorded point to a deterministic ``(freq_band, rel_bw_bin, loss_or_area_bin)`` cell."""
    f_lo: float | None = None
    f_hi: float | None = None
    if facet:
        if _is_num(facet.get("f_min_ghz")):
            f_lo = float(facet["f_min_ghz"])
        if _is_num(facet.get("f_max_ghz")):
            f_hi = float(facet["f_max_ghz"])
    pt_band = pt.get("band_ghz")
    if (f_lo is None or f_hi is None) and isinstance(pt_band, (list, tuple)) and len(pt_band) == 2:
        if _is_num(pt_band[0]) and _is_num(pt_band[1]):
            f_lo, f_hi = min(float(pt_band[0]), float(pt_band[1])), max(float(pt_band[0]), float(pt_band[1]))

    f0: float | None = None
    if f_lo is not None and f_hi is not None and f_hi >= f_lo > 0.0:
        f0 = 0.5 * (f_lo + f_hi)
    freq_bin = _freq_band_bin(f0)
    if freq_bin == "unknown" and facet and str(facet.get("band") or "").strip():
        freq_bin = str(facet["band"]).strip().upper()[:16]

    bw_pct: float | None = None
    if facet and _is_num(facet.get("bw_pct")):
        bw_pct = float(facet["bw_pct"])
    elif f0 is not None and f_lo is not None and f_hi is not None and f0 > 0.0:
        bw_pct = (f_hi - f_lo) / f0 * 100.0
    bw_bin = _rel_bw_bin(bw_pct)

    loss_bin = "unknown"
    metrics = pt.get("metrics") or {}
    params = pt.get("params") or {}
    s21_val: float | None = None
    if facet and _is_num(facet.get("s21_max_db")):
        s21_val = float(facet["s21_max_db"])
    elif _is_num(metrics.get("s21_max_db")):
        s21_val = float(metrics["s21_max_db"])
    elif _is_num(metrics.get("il_db")):
        s21_val = -abs(float(metrics["il_db"]))
    if s21_val is not None:
        if s21_val > 0.0:
            loss_bin = "active_gain"
        else:
            loss_db = -s21_val
            loss_bin = "low_loss" if loss_db <= 1.0 else ("mid_loss" if loss_db <= 3.0 else "high_loss")
    elif _is_num(params.get("area_mm2")) or _is_num(params.get("area")):
        area = float(params["area_mm2"] if _is_num(params["area_mm2"]) else params["area"])
        loss_bin = "compact_area" if area <= 25.0 else ("mid_area" if area <= 100.0 else "large_area")
    return (freq_bin, bw_bin, loss_bin)


def _select_diverse_seeds(
    candidates: list[dict[str, Any]],
    param_names: list[str],
    bounds: dict[str, dict[str, float]],
    n_seeds: int,
    *,
    facet_by_id: dict[str, dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Select ``n_seeds`` diverse points via deterministic MAP-Elites + k-center sampling."""
    empty_meta = {
        "selection_mode": "map_elites",
        "occupied_cells": 0,
        "seed_cells_covered": 0,
        "coverage_ratio": 0.0,
    }
    if n_seeds <= 0 or not candidates or not param_names:
        return [], empty_meta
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
        return [], empty_meta

    facets = facet_by_id or {}

    def _rank_key(pt: dict[str, Any]) -> tuple[float, str]:
        return (float(pt["cost"]) if _is_num(pt.get("cost")) else float("inf"), str(pt.get("asset_id") or ""))

    cell_by_idx: list[tuple[str, str, str]] = []
    elites: dict[tuple[str, str, str], int] = {}
    for idx, pt in enumerate(unique):
        cell = _map_elites_cell(pt, facets.get(str(pt.get("asset_id") or "")))
        cell_by_idx.append(cell)
        prev_idx = elites.get(cell)
        if prev_idx is None or _rank_key(pt) < _rank_key(unique[prev_idx]):
            elites[cell] = idx

    spans = {
        k: max(float((bounds.get(k) or {}).get("high", 1.0)) - float((bounds.get(k) or {}).get("low", 0.0)), 1e-9)
        for k in param_names
    }

    def _dist(a: dict[str, Any], b: dict[str, Any]) -> float:
        pa, pb = a["params"], b["params"]
        return math.sqrt(sum(((float(pa[k]) - float(pb[k])) / spans[k]) ** 2 for k in param_names))

    # Stage 1: seed with best overall candidate (unique[0]), then pick farthest elites from uncovered cells.
    chosen_idx = [0]
    covered_cells: set[tuple[str, str, str]] = {cell_by_idx[0]}
    elite_pool = [i for c, i in sorted(elites.items()) if i != 0 and c not in covered_cells]
    while elite_pool and len(chosen_idx) < n_seeds:
        best_pos = max(
            range(len(elite_pool)),
            key=lambda p: (
                min(_dist(unique[elite_pool[p]], unique[sel]) for sel in chosen_idx),
                -_rank_key(unique[elite_pool[p]])[0],
            ),
        )
        picked = elite_pool.pop(best_pos)
        chosen_idx.append(picked)
        covered_cells.add(cell_by_idx[picked])

    # Stage 2: fill any remaining slots via normalized k-center farthest-point sampling.
    remaining = [i for i in range(len(unique)) if i not in chosen_idx]
    while remaining and len(chosen_idx) < n_seeds:
        best_pos = max(
            range(len(remaining)),
            key=lambda p: min(_dist(unique[remaining[p]], unique[sel]) for sel in chosen_idx),
        )
        chosen_idx.append(remaining.pop(best_pos))

    chosen_out = [{**unique[i], "_map_elites_cell": list(cell_by_idx[i])} for i in chosen_idx]
    occ = len(elites)
    cov = len(covered_cells)
    meta = {
        "selection_mode": "map_elites",
        "occupied_cells": occ,
        "seed_cells_covered": cov,
        "coverage_ratio": round(cov / occ, 4) if occ else 0.0,
    }
    return chosen_out, meta


_FAIL_VERDICTS = frozenset({"fail", "failed", "infeasible", "rejected", "hard_violation", "error"})


def collect_negative_priors(
    store: Store,
    *,
    template_family: str | None = None,
    f0_ghz: float | None = None,
    band_ghz: list[float] | None = None,
    substrate: str | None = None,
    allow_fake: bool = False,
    limit: int = 10,
) -> tuple[list[dict[str, Any]], int]:
    """Collect failed ``design_run`` post-mortems strictly excluding NDA roots BEFORE aggregation.

    Returns ``(negative_priors, n_nda_excluded)``.
    """
    from .nda import nda_asset_ids

    nda_blocked = nda_asset_ids(store)
    n_nda_excluded = 0
    tpl_norm = str(template_family or "").strip().lower()
    want_sub = _substrate_key(substrate) if substrate else ""
    want_band: tuple[float, float] | None = None
    if band_ghz and len(band_ghz) == 2 and _is_num(band_ghz[0]) and _is_num(band_ghz[1]):
        want_band = (
            min(float(band_ghz[0]), float(band_ghz[1])),
            max(float(band_ghz[0]), float(band_ghz[1])),
        )
    elif f0_ghz is not None and _is_num(f0_ghz):
        want_band = (float(f0_ghz), float(f0_ghz))

    rows = store.conn.execute(
        "SELECT asset_id, title, fields_json FROM assets WHERE kind = 'design_run' ORDER BY asset_id ASC"
    ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        aid = str(row["asset_id"])
        if aid in nda_blocked:
            n_nda_excluded += 1
            continue
        try:
            fields = json.loads(row["fields_json"] or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(fields, dict):
            continue
        verdict = str(fields.get("verdict") or "").strip().lower()
        status = str(fields.get("status") or "").strip().lower()
        if verdict not in _FAIL_VERDICTS and status not in _FAIL_VERDICTS:
            continue
        tier = str(fields.get("fidelity_tier") or fields.get("channel") or "").strip().lower()
        if not allow_fake and tier == "fake":
            continue
        rec_tpl = str(fields.get("template_family") or fields.get("template") or "").strip()
        if tpl_norm and rec_tpl.lower() != tpl_norm:
            continue
        if want_sub:
            rec_sub = fields.get("substrate")
            if not rec_sub or want_sub not in _substrate_key(rec_sub):
                continue
        band_val = fields.get("band_ghz") or fields.get("freq_range_ghz")
        if want_band is not None:
            if (
                isinstance(band_val, (list, tuple))
                and len(band_val) == 2
                and _is_num(band_val[0])
                and _is_num(band_val[1])
            ):
                p_lo = min(float(band_val[0]), float(band_val[1]))
                p_hi = max(float(band_val[0]), float(band_val[1]))
                if p_hi < want_band[0] - 1e-6 or p_lo > want_band[1] + 1e-6:
                    continue

        root_causes: list[str] = []
        for lk in ("root_causes", "root_cause_rule_ids", "failed_checks"):
            raw = fields.get(lk)
            if isinstance(raw, list):
                for item in raw:
                    tok = str(item or "").strip()
                    if tok and tok not in root_causes:
                        root_causes.append(tok)
        audit = fields.get("contract_audit")
        if isinstance(audit, dict):
            for lk in ("root_causes", "failed_checks"):
                raw = audit.get(lk)
                if isinstance(raw, list):
                    for item in raw:
                        tok = str(item or "").strip()
                        if tok and tok not in root_causes:
                            root_causes.append(tok)
        for rk in ("failure_reason", "verdict_reason", "error", "reason"):
            rv = str(fields.get(rk) or "").strip()
            if rv and rv not in root_causes:
                root_causes.append(rv[:200])

        f_row = store.conn.execute(
            "SELECT f.rel_path FROM file_assets fa JOIN files f ON f.file_id = fa.file_id "
            "WHERE fa.asset_id = ? ORDER BY fa.ordinal LIMIT 1",
            (aid,),
        ).fetchone()
        entry: dict[str, Any] = {
            "asset_id": aid,
            "run_id": fields.get("run_id"),
            "title": str(row["title"] or aid),
            "template_family": rec_tpl or None,
            "verdict": verdict or status,
            "fidelity_tier": tier or None,
            "substrate": fields.get("substrate"),
            "band_ghz": band_val if isinstance(band_val, list) else None,
            "cost": float(fields["cost"]) if _is_num(fields.get("cost")) else None,
            "params": fields.get("params") if isinstance(fields.get("params"), dict) else {},
            "root_causes": root_causes,
            "derived": True,
            "is_health_verdict": False,
        }
        if f_row and f_row["rel_path"]:
            entry["expected_path"] = str(f_row["rel_path"])
        out.append(entry)
    return out[: max(0, int(limit))], n_nda_excluded


def build_survey_and_schematic_seed(
    store: Store,
    template_family: str,
    *,
    band_ghz: list[float] | None = None,
    f0_ghz: float | None = None,
    substrate: str | None = None,
    er: float | None = None,
    h_mm: float | None = None,
    top_k: int = 10,
    fidelity: str | None = None,
    allow_fake: bool = False,
) -> dict[str, Any]:
    """Assemble a provenance-cited paper-survey & schematic seed bundle (no solver calls).

    Combines recorded parameter priors, indexed PCB/IPC-2581 controlled-impedance
    constraints, substrate/stackup metadata (including optional ``foil_type``,
    ``glass_style``, ``solder_mask_er``, ``solder_mask_tan_delta``), component BOM
    hints, and NDA-safe ``negative_priors`` cautions. Always marked
    ``derived=True, not_a_solver_result=True, is_health_verdict=False``.
    """
    from .nda import nda_asset_ids

    nda_blocked = nda_asset_ids(store)
    spec = build_prior_spec(
        store,
        template_family,
        fidelity=fidelity,
        band_ghz=band_ghz,
        f0_ghz=f0_ghz,
        substrate=substrate,
        er=er,
        h_mm=h_mm,
        top_k=top_k,
        allow_fake=allow_fake,
        include_schematic_seed=False,
    )
    target_f0 = f0_ghz
    if target_f0 is None and band_ghz and len(band_ghz) == 2 and _is_num(band_ghz[0]) and _is_num(band_ghz[1]):
        target_f0 = 0.5 * (float(band_ghz[0]) + float(band_ghz[1]))
    want_band: tuple[float, float] | None = None
    if band_ghz and len(band_ghz) == 2 and _is_num(band_ghz[0]) and _is_num(band_ghz[1]):
        want_band = (
            min(float(band_ghz[0]), float(band_ghz[1])),
            max(float(band_ghz[0]), float(band_ghz[1])),
        )
    elif target_f0 is not None and _is_num(target_f0):
        want_band = (float(target_f0), float(target_f0))
    want_sub_key = _substrate_key(substrate) if substrate else ""
    want_tpl_key = re.sub(r"[^a-z0-9]+", "", str(template_family or "").lower())

    def _compat_record(fields: dict[str, Any], *, kind: str = "", title: str = "") -> bool:
        """Enforce band/template/substrate compatibility so unrelated boards never pollute seeds."""
        rec_sub_raw = fields.get("substrate") or fields.get("material")
        if isinstance(rec_sub_raw, dict):
            rec_sub_name = str(rec_sub_raw.get("name") or rec_sub_raw.get("material") or "")
        else:
            rec_sub_name = str(rec_sub_raw or "")
        if not rec_sub_name and kind == "substrate":
            rec_sub_name = str(fields.get("name") or title or "")
        rec_sub_key = _substrate_key(rec_sub_name) if rec_sub_name else ""
        rec_tpl_raw = str(
            fields.get("template_family")
            or fields.get("template")
            or fields.get("device_type")
            or fields.get("board_type")
            or ""
        )
        rec_tpl_key = re.sub(r"[^a-z0-9]+", "", rec_tpl_raw.lower())
        rec_band_raw = fields.get("band_ghz") or fields.get("freq_range_ghz")
        rec_band: tuple[float, float] | None = None
        if isinstance(rec_band_raw, (list, tuple)) and len(rec_band_raw) == 2 and _is_num(rec_band_raw[0]) and _is_num(rec_band_raw[1]):
            rec_band = (min(float(rec_band_raw[0]), float(rec_band_raw[1])), max(float(rec_band_raw[0]), float(rec_band_raw[1])))
        elif _is_num(fields.get("f0_ghz")):
            f_c = float(fields["f0_ghz"])
            rec_band = (f_c, f_c)
        elif _is_num(fields.get("f_min_hz")) and _is_num(fields.get("f_max_hz")):
            rec_band = (float(fields["f_min_hz"]) * 1e-9, float(fields["f_max_hz"]) * 1e-9)

        if want_sub_key and rec_sub_key and (want_sub_key not in rec_sub_key and rec_sub_key not in want_sub_key):
            return False
        if want_tpl_key and rec_tpl_key and (want_tpl_key not in rec_tpl_key and rec_tpl_key not in want_tpl_key):
            return False
        if want_band is not None and rec_band is not None:
            if rec_band[1] < want_band[0] - 1e-6 or rec_band[0] > want_band[1] + 1e-6:
                return False
        # When caller constrains substrate/band, require at least one explicit matching cue on PCB rows.
        if (want_sub_key or want_band is not None) and not (rec_sub_key or rec_tpl_key or rec_band is not None):
            return False
        return True

    sub_rows: list[dict[str, Any]] = []
    stk_rows: list[dict[str, Any]] = []
    seen_subs: set[str] = set()

    def _add_substrate_candidate(aid: str, name: str, fields: Mapping[str, Any], source_kind: str) -> None:
        clean_name = name.strip()
        if not clean_name:
            return
        sk = _substrate_key(clean_name) or clean_name.lower()
        if sk in seen_subs or len(sub_rows) >= 12:
            return
        seen_subs.add(sk)
        entry: dict[str, Any] = {"name": clean_name, "source_kind": source_kind, "asset_id": aid}
        for fk in ("er", "dk", "tan_d", "df", "h_mm", "thickness_mm", "foil_type", "glass_style", "solder_mask_er", "solder_mask_tan_delta"):
            if fields.get(fk) is not None:
                entry[fk] = fields[fk]
        sub_rows.append(entry)

    # Filter NDA roots BEFORE truncating so NDA rows can never mask public candidates.
    non_nda_clause = (
        "AND NOT EXISTS ("
        "SELECT 1 FROM file_assets fa JOIN files f ON f.file_id = fa.file_id "
        "JOIN roots r ON r.id = f.root_id WHERE fa.asset_id = a.asset_id AND r.nda = 1)"
    )

    # Collect compatible substrate candidates from substrate/template/design_run records.
    sub_assets = store.conn.execute(
        f"SELECT a.asset_id, a.kind, a.title, a.fields_json FROM assets a "
        f"WHERE a.kind IN ('substrate', 'template', 'design_run') {non_nda_clause} "
        f"ORDER BY a.created_at DESC"
    ).fetchall()
    for srow in sub_assets:
        if len(sub_rows) >= 12:
            break
        said = str(srow["asset_id"])
        if said in nda_blocked:
            continue
        try:
            sfields = json.loads(srow["fields_json"] or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(sfields, dict) or not _compat_record(
            sfields, kind=str(srow["kind"]), title=str(srow["title"] or "")
        ):
            continue
        sub_obj = sfields.get("substrate")
        if isinstance(sub_obj, dict):
            sname = str(sub_obj.get("name") or sub_obj.get("material") or "")
            merged_sub = {**sfields, **sub_obj}
            _add_substrate_candidate(said, sname, merged_sub, str(srow["kind"]))
        elif isinstance(sub_obj, str) and sub_obj.strip():
            _add_substrate_candidate(said, sub_obj, sfields, str(srow["kind"]))
        elif srow["kind"] == "substrate":
            sname = str(sfields.get("name") or sfields.get("material") or srow["title"] or "")
            _add_substrate_candidate(said, sname, sfields, "substrate")

    # Collect compatible PCB/IPC-2581 stackups, impedance constraints & component hints (strictly NDA-filtered).
    impedance_rules: list[dict[str, Any]] = []
    bom_hints: list[dict[str, Any]] = []
    pcb_citations: list[dict[str, Any]] = []
    seen_bom: set[tuple[str, str]] = set()
    rows = store.conn.execute(
        f"SELECT a.asset_id, a.kind, a.title, a.fields_json FROM assets a "
        f"WHERE a.kind IN ('pcb', 'pcb_stackup') {non_nda_clause} "
        f"ORDER BY a.created_at DESC"
    ).fetchall()
    for row in rows:
        aid = str(row["asset_id"])
        if aid in nda_blocked:
            continue
        try:
            fields = json.loads(row["fields_json"] or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(fields, dict) or not _compat_record(
            fields, kind=str(row["kind"]), title=str(row["title"] or "")
        ):
            continue
        used = False
        sub_raw = fields.get("substrate")
        if isinstance(sub_raw, dict):
            _add_substrate_candidate(aid, str(sub_raw.get("name") or sub_raw.get("material") or ""), {**fields, **sub_raw}, str(row["kind"]))
            used = True
        elif isinstance(sub_raw, str) and sub_raw.strip():
            _add_substrate_candidate(aid, sub_raw, fields, str(row["kind"]))
            used = True
        if row["kind"] == "pcb_stackup" or fields.get("layers") or fields.get("stackup"):
            if len(stk_rows) < 12:
                stk_entry: dict[str, Any] = {
                    "asset_id": aid,
                    "title": str(row["title"] or aid),
                    "substrate": fields.get("substrate"),
                }
                for sk_key in ("layers", "stackup", "foil_type", "glass_style", "solder_mask_er", "solder_mask_tan_delta", "h_mm", "total_thickness_mm"):
                    if fields.get(sk_key) is not None:
                        stk_entry[sk_key] = fields[sk_key]
                stk_rows.append(stk_entry)
                used = True
        for imp in fields.get("impedance_constraints") or ():
            if isinstance(imp, dict) and len(impedance_rules) < 20:
                impedance_rules.append({**imp, "asset_id": aid})
                used = True
        for comp in fields.get("components") or fields.get("footprints") or ():
            if not isinstance(comp, dict) or len(bom_hints) >= 25:
                continue
            ref = str(comp.get("ref") or comp.get("reference") or "").strip()
            val = str(comp.get("part") or comp.get("value") or "").strip()
            pkg = str(comp.get("package") or comp.get("footprint") or "").strip()
            key = (val, pkg)
            if ref and key not in seen_bom:
                seen_bom.add(key)
                bom_hints.append({"ref": ref, "value": val, "package": pkg, "asset_id": aid})
                used = True
        if used:
            pcb_citations.append({"asset_id": aid, "claim": f"PCB/stackup seed from {row['title']}"})

    citations = list(spec.get("citations") or []) + pcb_citations
    return {
        "schema": "dkb.schematic_seed.v1",
        "template_family": template_family,
        "band_ghz": band_ghz,
        "f0_ghz": target_f0,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
        "advisory_only": True,
        "cross_band_projected": bool(spec.get("cross_band_projected", False)),
        "param_starting_space": spec.get("optuna_search_space") or {},
        "diverse_seeds": spec.get("diverse_seeds") or [],
        "substrate_candidates": sub_rows,
        "stackup_candidates": stk_rows,
        "impedance_constraints": impedance_rules,
        "component_bom_hints": bom_hints,
        "cautions_negative_priors": spec.get("negative_priors") or [],
        "citations": citations,
        "notes": [
            "Derived survey-to-schematic seed from recorded precedents, public substrates, and PCB assets; "
            "verify dimensions, impedance targets, and parasitics in an EM/circuit solver."
        ],
    }


def build_prior_spec(
    store: Store,
    template_family: str,
    *,
    target_bounds: dict[str, Any] | None = None,
    band_ghz: list[float] | None = None,
    f0_ghz: float | None = None,
    substrate: str | None = None,
    er: float | None = None,
    h_mm: float | None = None,
    enable_pi_cold_start: bool = True,
    include_schematic_seed: bool = False,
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
    from .contract_bridge import is_contract_untrusted_for_prior
    from .nda import nda_asset_ids
    from .service import prior_pack

    nda_blocked = nda_asset_ids(store)
    n_nda_excluded = 0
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
    n_nda_excluded += int((pack.get("excluded") or {}).get("nda", 0))
    enriched = enrich_pack_metrics(store, pack)
    if nda_blocked and enriched.get("points"):
        kept_non_nda = []
        for pt in enriched["points"]:
            if str(pt.get("asset_id") or "") in nda_blocked:
                n_nda_excluded += 1
            else:
                kept_non_nda.append(pt)
        enriched["points"] = kept_non_nda
    if not include_unverified and enriched.get("points"):
        p_aids = [str(pt["asset_id"]) for pt in enriched["points"] if pt.get("asset_id")]
        unverified_ids: set[str] = set()
        for start in range(0, len(p_aids), 400):
            chunk = p_aids[start : start + 400]
            marks = ",".join("?" * len(chunk))
            for r in store.conn.execute(
                f"SELECT asset_id, fields_json FROM assets WHERE asset_id IN ({marks})", chunk
            ):
                if is_contract_untrusted_for_prior(json.loads(r["fields_json"] or "{}")):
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
        n_nda_excluded += int(out_pack.get("n_nda_excluded", 0))
        seen = {pt.get("asset_id") for pt in enriched.get("points") or []}
        want_sub = _substrate_key(substrate) if substrate else ""
        want_band: tuple[float, float] | None = None
        if band_ghz and len(band_ghz) == 2 and _is_num(band_ghz[0]) and _is_num(band_ghz[1]):
            want_band = (min(float(band_ghz[0]), float(band_ghz[1])), max(float(band_ghz[0]), float(band_ghz[1])))
        elif f0_ghz is not None and _is_num(f0_ghz):
            want_band = (float(f0_ghz), float(f0_ghz))
        for pt in out_pack["points"]:
            if str(pt.get("asset_id") or "") in nda_blocked:
                n_nda_excluded += 1
                continue
            if pt.get("asset_id") in seen:
                continue
            if want_sub:
                rec_sub = pt.get("substrate")
                if not rec_sub or want_sub not in _substrate_key(rec_sub):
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

    # Reconstruct surviving ordered candidates matching derived["bounds"] parameters,
    # deduplicating repackaged artifacts by independent observation_id.
    kept_points: list[dict[str, Any]] = []
    seen_kept_obs: dict[str, int] = {}
    for pt in points:
        metrics = _merge_outcome_and_metrics(pt)
        mv = _metric_value_for_leakage(metrics, metric_key)
        if exclude_target_le is not None and mv is not None and mv <= float(exclude_target_le):
            continue
        params = pt.get("params") or {}
        if bounds and not all(_is_num(params.get(name)) for name in bounds):
            continue
        obs_key = _observation_key(pt)
        prev_idx = seen_kept_obs.get(obs_key)
        if prev_idx is None:
            seen_kept_obs[obs_key] = len(kept_points)
            kept_points.append(pt)
        elif kept_points[prev_idx].get("reexport_of") is not None and pt.get("reexport_of") is None:
            kept_points[prev_idx] = pt
    def _kept_sort_key(pt: dict[str, Any]) -> tuple[float, float, str]:
        cost_val = float(pt["cost"]) if _is_num(pt.get("cost")) else float("inf")
        mv = _metric_value_for_leakage(_merge_outcome_and_metrics(pt), metric_key)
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

    facet_by_id = _load_facet_descriptors(
        store, [str(pt["asset_id"]) for pt in kept_points if pt.get("asset_id")]
    )
    seeds_raw, map_elites_meta = _select_diverse_seeds(
        kept_points, list(bounds.keys()), bounds, n_diverse_seeds, facet_by_id=facet_by_id
    )
    map_elites_meta["n_nda_excluded"] = n_nda_excluded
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
            "map_elites_cell": pt.get("_map_elites_cell"),
        })
        if aid and aid not in seen_cites and asset is not None:
            seen_cites.add(aid)
            pref = f"cost: {pt['cost']}" if pt.get("cost") is not None else None
            entry: dict[str, Any] = {
                "claim": f"Seed point {aid} ({pt.get('fidelity_tier') or 'recorded'})",
                "asset_id": aid,
                "quote": _pick_quote_from_asset(asset, pref),
            }
            if files:
                entry["expected_path"] = files[0]["path"]
            citations.append(entry)

    negative_priors, n_neg_nda = collect_negative_priors(
        store,
        template_family=template_family,
        f0_ghz=f0_ghz,
        band_ghz=band_ghz,
        substrate=substrate,
        allow_fake=allow_fake,
        limit=10,
    )
    map_elites_meta["n_nda_excluded"] = n_nda_excluded + n_neg_nda

    cross_band_projected = False
    pi_projection: dict[str, Any] | None = None
    fallback_flag = bool(derived["fallback"])
    notes_out = list(enriched.get("notes") or [])

    # Cold-start wavelength-scaling fallback when exact band/substrate has no recorded bounds.
    if enable_pi_cold_start and not optuna_search_space and (f0_ghz is not None or band_ghz is not None):
        target_band: list[float] | float = band_ghz if (band_ghz and len(band_ghz) == 2) else float(f0_ghz)  # type: ignore[arg-type]
        target_sub: str | dict[str, Any] | None = None
        if _is_num(er) and _is_num(h_mm):
            target_sub = {"name": substrate, "er": float(er), "h_mm": float(h_mm)}
        elif substrate:
            target_sub = substrate
        try:
            scaled = suggest_scaled_bounds(
                store,
                template_family,
                target_band_ghz=target_band,
                target_substrate=target_sub,
                real_only=not allow_fake,
            )
            for pname, entry in (scaled.get("scaled_params") or {}).items():
                if entry.get("scaled") and isinstance(entry.get("suggested_range"), dict):
                    lo = float(entry["suggested_range"]["low"])
                    hi = float(entry["suggested_range"]["high"])
                    if lo < hi:
                        optuna_search_space[pname] = {
                            "type": "float", "low": lo, "high": hi, "cross_band_projected": True,
                        }
            if optuna_search_space:
                cross_band_projected = True
                fallback_flag = True
                pi_projection = {
                    "derived_method": scaled.get("derived_method"),
                    "f_target_ghz": scaled.get("f_target_ghz"),
                    "n_sources_used": scaled.get("n_sources_used", 0),
                }
                notes_out.append("first-order guided-wavelength scaling applied for cold-start bounds")
        except ValueError:
            pass

    return {
        "schema": "dkb.prior_spec.v1",
        "template_family": template_family,
        "band_ghz": band_ghz,
        "f0_ghz": f0_ghz,
        "substrate": substrate,
        "method": derived["method"],
        "fallback": fallback_flag,
        "cross_band_projected": cross_band_projected,
        "pi_projection": pi_projection,
        "optuna_search_space": optuna_search_space,
        "pibo_priors": pibo_priors,
        "diverse_seeds": diverse_seeds,
        "map_elites": map_elites_meta,
        "negative_priors": negative_priors,
        "drift_guard": {
            "safe_to_tighten": safe_to_tighten,
            "overlap_ratio": round(overlap_prod, 4) if per_param_overlap else None,
            "per_param_overlap": per_param_overlap,
            "warnings": drift_warnings,
        },
        "stats": derived["stats"],
        "sources": derived["sources"],
        "provenance": derived["provenance"],
        "citations": citations,
        "notes": notes_out,
        "derived": True,
        "not_a_solver_result": True,
    }


# ---------------------------------------------------------------------------
# Wavelength-scaling transfer core (slimmed from transfer.py, fail-closed NDA)
# ---------------------------------------------------------------------------

_H_IN_NAME = re.compile(r"_h(\d+(?:\.\d+)?)$")
_THICK_LIKE = re.compile(r"(?:^|_)h_mm$|thick|substrate|sub_", re.IGNORECASE)
_WIDTH_OR_GAP_LIKE = re.compile(
    r"(?:^|_)(?:w|width|series_w|shunt_w|gap|slot_w|feed_w|trace_w)(?:_|$)",
    re.IGNORECASE,
)
_ELEC_LEN_LIKE = re.compile(
    r"(?:len|length|^l_|_l_|_l$|stub_l|radius|pitch|spacing)",
    re.IGNORECASE,
)
_SCALING_METHOD = "first_order_guided_wavelength_scaling"
_SOLVER_WARNING = (
    "Suggested dimensions are first-order guided-wavelength estimates, not a full-wave result; "
    "every suggested dimension must be checked with a solver before it is trusted."
)
_ER_PROXY_WARNING = (
    "The factor uses the recorded substrate er in place of the effective permittivity; for "
    "microstrip eps_eff is lower than er and depends on line width, so the factor is approximate."
)


def _template_substrate_map(store: Store) -> dict[str, dict[str, Any]]:
    """Family name -> the substrate record its non-NDA ``template`` assets carry (er, h_mm)."""
    from .nda import nda_asset_ids

    blocked = nda_asset_ids(store)
    out: dict[str, dict[str, Any]] = {}
    rows = store.conn.execute("SELECT asset_id, fields_json FROM assets WHERE kind = 'template'").fetchall()
    for row in rows:
        if str(row["asset_id"]) in blocked:
            continue
        fields = json.loads(row["fields_json"] or "{}")
        name = fields.get("template") or fields.get("template_family") or fields.get("family")
        sub = fields.get("substrate")
        if not name or not isinstance(sub, dict):
            continue
        er, h = sub.get("er"), sub.get("h_mm")
        entry = {
            "family": str(name),
            "name": str(sub["name"]) if sub.get("name") else None,
            "er": float(er) if _is_num(er) else None,
            "h_mm": float(h) if _is_num(h) else None,
            "template_asset_id": row["asset_id"],
        }
        current = out.get(str(name))
        score = sum(1 for key in ("er", "h_mm") if entry[key] is not None)
        best = sum(1 for key in ("er", "h_mm") if (current or {}).get(key) is not None)
        if current is None or score > best:
            out[str(name)] = entry
    return out


def _name_without_thickness(name: str) -> str:
    return _H_IN_NAME.sub("", name)


def _table_substrate(
    name: str | None, table: dict[str, dict[str, Any]] | None
) -> tuple[float | None, float | None, list[str]]:
    if not name or not table:
        return None, None, []
    material = _name_without_thickness(name)
    for key, how in ((name, "its full name"), (material, "its name without the thickness suffix")):
        if key and key in table:
            entry = table[key] if isinstance(table[key], dict) else {}
            er, h = entry.get("er"), entry.get("h_mm")
            return (
                float(er) if _is_num(er) else None,
                float(h) if _is_num(h) else None,
                [f"from the library configuration [substrates], matched by {how}"],
            )
    return None, None, []


def substrate_numbers(
    name: Any,
    template: dict[str, Any] | None = None,
    table: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Resolve ``er`` and ``h_mm`` from [substrates], family template, or recorded name."""
    info: dict[str, Any] = {"name": None, "er": None, "h_mm": None, "how": []}
    if isinstance(name, dict):
        if name.get("name"):
            info["name"] = str(name["name"]).strip() or None
        if _is_num(name.get("er")):
            info["er"] = float(name["er"])
            info["how"].append("er recorded with the design")
        if _is_num(name.get("h_mm")):
            info["h_mm"] = float(name["h_mm"])
            info["how"].append("h_mm recorded with the design")
    elif isinstance(name, str) and name.strip():
        info["name"] = name.strip()
    elif name:
        info["name"] = str(name)
    er, h, how = _table_substrate(info["name"], table)
    if info["er"] is None:
        info["er"] = er
    if info["h_mm"] is None:
        info["h_mm"] = h
    info["how"].extend(how)
    if template and (template.get("er") is not None or template.get("h_mm") is not None):
        own = template.get("name")
        another_laminate = bool(info["name"]) and isinstance(own, str) and bool(own) and not (
            _substrate_key(own) in _substrate_key(info["name"]) or _substrate_key(info["name"]) in _substrate_key(own)
        )
        if not another_laminate:
            why = ("taken because the design records no substrate of its own" if not info["name"]
                   else "the family's recipe; it names no laminate of its own" if not own
                   else "whose substrate carries this name")
            if info["er"] is None and template.get("er") is not None:
                info["er"] = float(template["er"])
                info["how"].append(f"er from the family's template asset, {why}")
            if info["h_mm"] is None and template.get("h_mm") is not None:
                info["h_mm"] = float(template["h_mm"])
                info["how"].append(f"h_mm from the family's template asset, {why}")
    from_name = _H_IN_NAME.search(info["name"]) if info["name"] else None
    if from_name and info["h_mm"] is None:
        info["h_mm"] = float(from_name.group(1))
        info["how"].append("h_mm parsed from the recorded name")
    return info


def _resolve_substrate(
    store: Store,
    substrate: str | dict[str, Any] | None,
    tmap: dict[str, dict[str, Any]],
    table: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    info: dict[str, Any] = {"name": None, "er": None, "h_mm": None, "er_known": False, "h_known": False, "how": []}
    if isinstance(substrate, dict):
        info["name"] = str(substrate["name"]).strip() if substrate.get("name") else None
        if _is_num(substrate.get("er")):
            info["er"] = float(substrate["er"])
            info["how"].append("er given directly")
        if _is_num(substrate.get("h_mm")):
            info["h_mm"] = float(substrate["h_mm"])
            info["how"].append("h_mm given directly")
    elif isinstance(substrate, str) and substrate.strip():
        info["name"] = substrate.strip()
    if info["name"]:
        er, h, how = _table_substrate(info["name"], table)
        if info["er"] is None and er is not None:
            info["er"] = er
            info["how"].extend(how)
        if info["h_mm"] is None and h is not None:
            info["h_mm"] = h
            info["how"].extend(how)
        if info["er"] is None or info["h_mm"] is None:
            key = _substrate_key(info["name"])
            for entry in tmap.values():
                ename = entry.get("name")
                if ename and key and (key in _substrate_key(ename) or _substrate_key(ename) in key):
                    if info["er"] is None and entry.get("er") is not None:
                        info["er"] = float(entry["er"])
                        info["how"].append("er from matching non-NDA template asset")
                    if info["h_mm"] is None and entry.get("h_mm") is not None:
                        info["h_mm"] = float(entry["h_mm"])
                        info["how"].append("h_mm from matching non-NDA template asset")
                    break
        from_name = _H_IN_NAME.search(info["name"])
        if from_name and info["h_mm"] is None:
            info["h_mm"] = float(from_name.group(1))
            info["how"].append("h_mm parsed from the recorded name")
    info["er_known"] = info["er"] is not None
    info["h_known"] = info["h_mm"] is not None
    return info


def _center_ghz(band_ghz: list[float] | tuple[float, ...] | float | None) -> float | None:
    if isinstance(band_ghz, (int, float)) and not isinstance(band_ghz, bool):
        v = float(band_ghz)
        return v if math.isfinite(v) and v > 0 else None
    if isinstance(band_ghz, (list, tuple)) and len(band_ghz) == 2 and _is_num(band_ghz[0]) and _is_num(band_ghz[1]):
        lo, hi = float(band_ghz[0]), float(band_ghz[1])
        mid = 0.5 * (lo + hi)
        return mid if math.isfinite(mid) and mid > 0 else None
    return None


def suggest_scaled_bounds(
    store: Store,
    template: str,
    *,
    target_band_ghz: list[float] | float,
    target_substrate: str | dict[str, Any] | None = None,
    real_only: bool = True,
    substrates: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """First-order guided-wavelength scaling of a family's recorded lengths (NDA-filtered)."""
    from .nda import nda_asset_ids

    f_target = _center_ghz(target_band_ghz)
    if f_target is None or not math.isfinite(f_target) or f_target <= 0.0:
        raise ValueError("target_band_ghz must be a positive frequency or [low, high] band in GHz")
    blocked = nda_asset_ids(store)
    pack = outcome_points_pack(store, template, metric_key=None, allow_fake=not real_only)
    sources = [pt for pt in (pack.get("points") or []) if str(pt.get("asset_id") or "") not in blocked]
    if not sources:
        raise ValueError(f"no recorded design points for template {template!r}")
    tmap = _template_substrate_map(store)
    family_sub = tmap.get(str(template))
    target_sub = _resolve_substrate(store, target_substrate, tmap, substrates)
    substrate_change = target_substrate is not None
    if substrate_change and target_sub["er_known"]:
        if not math.isfinite(target_sub["er"]) or target_sub["er"] <= 0.0:
            raise ValueError(f"target substrate er must be > 0, got {target_sub['er']!r}")

    source_subs = [substrate_numbers(pt.get("substrate"), family_sub, substrates) for pt in sources]
    substrate_ready = True
    reasons: list[str] = []
    if substrate_change:
        for label, known in (("target er", target_sub["er_known"]), ("target h_mm", target_sub["h_known"])):
            if not known:
                substrate_ready = False
                reasons.append(f"{label} of the substrate is unknown, so affected dimensions are left unscaled")

    warnings: list[str] = [_SOLVER_WARNING, _ER_PROXY_WARNING, *reasons]
    scaled_params: dict[str, dict[str, Any]] = {}
    unscaled_params: dict[str, str] = {}
    source_asset_ids: list[str] = []

    names: set[str] = set()
    for pt in sources:
        names.update(str(k) for k, v in (pt.get("params") or {}).items() if _is_num(v))

    def _source_factor(pt: dict[str, Any], info: dict[str, Any]) -> float | None:
        from .finder import _extract_band_ghz

        band = _extract_band_ghz(pt)
        f_src = _center_ghz(band)
        if f_src is None:
            params = pt.get("params") or {}
            f_src = float(params["f0_ghz"]) if _is_num(params.get("f0_ghz")) else None
        if f_src is None or f_src <= 0:
            return None
        if substrate_change:
            if info["er"] is None or info["h_mm"] is None:
                return None
            if not math.isfinite(float(info["er"])) or float(info["er"]) <= 0.0:
                raise ValueError(f"source substrate er must be > 0, got {info['er']!r}")
            return (f_src * math.sqrt(info["er"])) / (f_target * math.sqrt(target_sub["er"]))
        return f_src / f_target

    param_roles: dict[str, str] = {}
    for pt in sources:
        roles = pt.get("param_roles")
        if isinstance(roles, dict):
            for k, r in roles.items():
                if isinstance(r, str) and r.strip():
                    param_roles.setdefault(str(k), r.strip().lower())

    for name in sorted(names):
        role = param_roles.get(name)
        if _THICK_LIKE.search(name) or role == "thickness":
            unscaled_params[name] = "thickness-like parameter; not wavelength-scaled"
            continue
        if _WIDTH_OR_GAP_LIKE.search(name) or role in ("width", "gap"):
            policy = "requires_impedance_synthesis" if substrate_change else "unchanged_first_order"
            unscaled_params[name] = f"width/gap parameter ({policy})"
            scaled_params[name] = {
                "kind": "width_or_gap_mm", "n_sources": 0, "scaled": False,
                "scaling_policy": policy, "reason": unscaled_params[name], "suggested_range": None,
            }
            continue
        if not name.endswith("_mm") and role != "electrical_length":
            unscaled_params[name] = "not a recorded length in mm"
            continue
        if role != "electrical_length" and not _ELEC_LEN_LIKE.search(name):
            unscaled_params[name] = "ambiguous physical role; only electrical lengths are scaled"
            continue
        raw_vals: list[float] = []
        scaled_vals: list[float] = []
        factors: list[float] = []
        for pt, info in zip(sources, source_subs, strict=True):
            value = (pt.get("params") or {}).get(name)
            if not _is_num(value):
                continue
            factor = _source_factor(pt, info) if substrate_ready else None
            if factor is None:
                continue
            aid = pt.get("asset_id")
            if aid and str(aid) not in source_asset_ids:
                source_asset_ids.append(str(aid))
            raw_vals.append(float(value))
            factors.append(factor)
            scaled_vals.append(float(value) * factor)
        if scaled_vals:
            ordered = sorted(factors)
            mid = len(ordered) // 2
            med = ordered[mid] if len(ordered) % 2 else 0.5 * (ordered[mid - 1] + ordered[mid])
            scaled_params[name] = {
                "kind": "length_mm",
                "n_sources": len(scaled_vals),
                "source_range": {"low": min(raw_vals), "high": max(raw_vals)},
                "scale_factor": {"low": round(ordered[0], 6), "high": round(ordered[-1], 6), "median": round(med, 6)},
                "suggested_range": {"low": round(min(scaled_vals), 6), "high": round(max(scaled_vals), 6)},
                "scaled": True,
            }
        else:
            scaled_params[name] = {
                "kind": "length_mm", "n_sources": 0, "scaled": False,
                "reason": "; ".join(reasons) if reasons else "no source with both parameter and band",
                "suggested_range": None,
            }

    return {
        "template": template,
        "f_target_ghz": round(f_target, 6),
        "n_sources": len(sources),
        "n_sources_used": len(source_asset_ids),
        "scaled_params": scaled_params,
        "unscaled_params": unscaled_params,
        "substrate": {"change_requested": substrate_change, "target": target_sub},
        "source_asset_ids": sorted(source_asset_ids),
        "warnings": warnings,
        "derived": True,
        "cross_task_transfer": True,
        "derived_method": _SCALING_METHOD,
    }
