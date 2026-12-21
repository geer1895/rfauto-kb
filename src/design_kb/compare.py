"""Structured side-by-side comparison across recorded designs, trials, and S-parameters.

Compares parameters and recorded performance metrics across 2 to 10 stored
assets without inventing unrecorded values. Finite-difference slopes or
cross-asset correlations are labeled ``derived=True`` with explicit provenance.
"""

from __future__ import annotations

import json
import math
import statistics
from typing import Any

from .diagnose import _find_sensitivities, _pick_quote
from .priors import _is_num
from .store import Store


def _extract_params(fields: dict[str, Any]) -> dict[str, Any]:
    for key in ("params", "nominal_params"):
        raw = fields.get(key)
        if isinstance(raw, dict):
            return {str(k): v for k, v in raw.items()}
    return {}


def _extract_metrics(fields: dict[str, Any]) -> dict[str, float]:
    out: dict[str, float] = {}
    if _is_num(fields.get("cost")):
        out["cost"] = float(fields["cost"])
    for container_key in ("outcome", "metrics"):
        container = fields.get(container_key)
        if isinstance(container, dict):
            for k, v in container.items():
                if _is_num(v):
                    out[str(k)] = float(v)
    for direct in ("s11_min_db", "s11_max_db", "s21_max_db", "f_min_hz", "f_max_hz", "n_ports", "wall_s"):
        if _is_num(fields.get(direct)):
            out[direct] = float(fields[direct])
    return out


def _pearson(xs: list[float], ys: list[float]) -> float | None:
    if len(xs) != len(ys) or len(xs) < 2:
        return None
    mx, my = statistics.mean(xs), statistics.mean(ys)
    dx = [x - mx for x in xs]
    dy = [y - my for y in ys]
    vx = sum(a * a for a in dx)
    vy = sum(b * b for b in dy)
    if vx <= 1e-18 or vy <= 1e-18:
        return None
    return sum(a * b for a, b in zip(dx, dy, strict=True)) / math.sqrt(vx * vy)


def compare_assets(store: Store, asset_ids: list[str]) -> dict[str, Any]:
    """Compare parameters, recorded metrics, and empirical trends across 2..10 assets."""
    cleaned = [aid.strip() for aid in asset_ids if aid and aid.strip()]
    unique_ids = list(dict.fromkeys(cleaned))
    if len(unique_ids) < 2 or len(unique_ids) > 10:
        raise ValueError("compare requires between 2 and 10 distinct asset_id values")

    entries: list[dict[str, Any]] = []
    raw_assets: list[dict[str, Any]] = []
    for aid in unique_ids:
        asset = store.get_asset(aid)
        if asset is None:
            raise ValueError(f"asset not found: {aid}")
        raw_assets.append(asset)
        fields = asset.get("fields") or {}
        files = [{"root": f["root"], "path": f["rel_path"]} for f in (asset.get("files") or [])[:3]]
        params = _extract_params(fields)
        metrics = _extract_metrics(fields)
        entries.append({
            "asset_id": aid,
            "kind": asset["kind"],
            "title": asset["title"],
            "locator": asset["locator"],
            "files": files,
            "template_family": fields.get("template_family") or fields.get("template"),
            "fidelity_tier": fields.get("fidelity_tier") or fields.get("channel"),
            "substrate": fields.get("substrate"),
            "band_ghz": fields.get("band_ghz") or fields.get("freq_range_ghz"),
            "run_id": fields.get("run_id"),
            "verdict": fields.get("verdict"),
            "params": params,
            "metrics": metrics,
        })

    all_param_keys = sorted({k for item in entries for k in item["params"]})
    common_params: dict[str, Any] = {}
    varying_params: dict[str, dict[str, Any]] = {}
    for key in all_param_keys:
        vals = [item["params"].get(key) for item in entries]
        num_vals = [float(v) for v in vals if _is_num(v)]
        if len(num_vals) == len(entries):
            vmin, vmax = min(num_vals), max(num_vals)
            if vmax - vmin <= 1e-12:
                common_params[key] = vals[0]
            else:
                denom = max(abs(vmin), abs(vmax), 1e-9)
                varying_params[key] = {
                    "values": [round(v, 6) for v in num_vals],
                    "min": round(vmin, 6),
                    "max": round(vmax, 6),
                    "delta": round(vmax - vmin, 6),
                    "rel_span_pct": round(100.0 * (vmax - vmin) / denom, 2),
                }
        else:
            serialized = {json.dumps(v, sort_keys=True, ensure_ascii=False) for v in vals}
            if len(serialized) == 1 and vals[0] is not None:
                common_params[key] = vals[0]
            else:
                varying_params[key] = {"values": vals}

    all_metric_keys = sorted({k for item in entries for k in item["metrics"]})
    metrics_comparison: dict[str, dict[str, Any]] = {}
    for mkey in all_metric_keys:
        mvals = [item["metrics"].get(mkey) for item in entries]
        num_m = [float(v) for v in mvals if v is not None]
        metrics_comparison[mkey] = {
            "values": [round(v, 6) if v is not None else None for v in mvals],
            "min": round(min(num_m), 6) if num_m else None,
            "max": round(max(num_m), 6) if num_m else None,
            "delta": round(max(num_m) - min(num_m), 6) if len(num_m) >= 2 else None,
        }

    confounded = len(varying_params) > 1
    empirical_deltas: list[dict[str, Any]] = []
    for pkey in varying_params:
        for mkey in all_metric_keys:
            pairs = [
                (float(item["params"][pkey]), float(item["metrics"][mkey]))
                for item in entries
                if _is_num(item["params"].get(pkey)) and item["metrics"].get(mkey) is not None
            ]
            if len(pairs) < 2:
                continue
            xs = [p[0] for p in pairs]
            ys = [p[1] for p in pairs]
            if max(xs) - min(xs) <= 1e-12 or max(ys) - min(ys) <= 1e-12:
                continue
            if len(pairs) == 2:
                slope = (ys[1] - ys[0]) / (xs[1] - xs[0])
                empirical_deltas.append({
                    "param": pkey,
                    "metric": mkey,
                    "n_assets": 2,
                    "delta_param": round(xs[1] - xs[0], 6),
                    "delta_metric": round(ys[1] - ys[0], 6),
                    "slope": round(slope, 6),
                    "confounded_multivariate": confounded,
                    "derived": True,
                    "derived_method": "empirical_delta_across_recorded_assets",
                })
            else:
                corr = _pearson(xs, ys)
                if corr is not None:
                    empirical_deltas.append({
                        "param": pkey,
                        "metric": mkey,
                        "n_assets": len(pairs),
                        "pearson_r": round(corr, 4),
                        "confounded_multivariate": confounded,
                        "derived": True,
                        "derived_method": "empirical_delta_across_recorded_assets",
                    })
    # Keep Pearson correlation and two-point finite-difference slopes ordered separately.
    empirical_deltas.sort(
        key=lambda d: (
            0 if "pearson_r" in d else 1,
            -(abs(d["pearson_r"]) if "pearson_r" in d else abs(d["slope"])),
        )
    )

    templates = sorted({str(item["template_family"]) for item in entries if item.get("template_family")})
    shared_template = templates[0] if len(templates) == 1 else None
    sensitivities = (
        _find_sensitivities(
            store,
            resolved_template=shared_template,
            query_text="",
            encoder=None,
            reranker=None,
            expand=False,
            extra_synonyms=(),
            limit=2,
        )
        if shared_template
        else []
    )

    citations: list[dict[str, Any]] = []
    for item, asset in zip(entries, raw_assets, strict=True):
        cost_val = item["metrics"].get("cost")
        pref = f"cost: {cost_val}" if cost_val is not None else item["run_id"]
        cite: dict[str, Any] = {
            "claim": f"Compared {item['kind']} {item['asset_id']}",
            "asset_id": item["asset_id"],
            "quote": _pick_quote(asset, pref),
        }
        if item["files"]:
            cite["expected_path"] = item["files"][0]["path"]
        citations.append(cite)

    return {
        "n_assets": len(entries),
        "shared_template_family": shared_template,
        "items": entries,
        "common_params": common_params,
        "varying_params": varying_params,
        "confounded_multivariate": confounded,
        "metrics_comparison": metrics_comparison,
        "empirical_deltas": empirical_deltas[:20],
        "sensitivities": sensitivities,
        "citations": citations,
    }
