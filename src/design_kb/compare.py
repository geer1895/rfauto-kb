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


def compare_assets(
    store: Store,
    asset_ids: list[str],
    *,
    include_nda: bool = False,
) -> dict[str, Any]:
    """Compare parameters, recorded metrics, and empirical trends across 2..10 assets."""
    cleaned = [aid.strip() for aid in asset_ids if aid and aid.strip()]
    unique_ids = list(dict.fromkeys(cleaned))
    if len(unique_ids) < 2 or len(unique_ids) > 10:
        raise ValueError("compare requires between 2 and 10 distinct asset_id values")

    nda_blocked: set[str] = set()
    if not include_nda:
        from .causal_graph import nda_asset_ids

        nda_blocked = nda_asset_ids(store)

    entries: list[dict[str, Any]] = []
    raw_assets: list[dict[str, Any]] = []
    for aid in unique_ids:
        if aid in nda_blocked:
            raise ValueError(f"asset not found: {aid}")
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

    res: dict[str, Any] = {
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
    if len(unique_ids) == 2:
        from .causal_graph import nda_asset_ids

        blocked = nda_asset_ids(store)
        if unique_ids[0] not in blocked and unique_ids[1] not in blocked:
            res["physical_diff"] = diff_design_runs(store, unique_ids[0], unique_ids[1])
    return res


def _resolve_run_asset(store: Store, ref: str, blocked: set[str]) -> dict[str, Any]:
    """Resolve an ``asset_id`` or ``fields.run_id`` to a non-NDA asset dict."""
    token = str(ref or "").strip()
    if not token:
        raise ValueError("run reference must be a non-empty asset_id or run_id")
    if token in blocked:
        raise ValueError(f"asset is restricted by NDA root: {token}")
    direct = store.get_asset(token)
    if direct is not None:
        return direct
    rows = store.conn.execute(
        "SELECT asset_id FROM assets WHERE kind = 'design_run' "
        "AND json_extract(fields_json, '$.run_id') = ? ORDER BY asset_id ASC LIMIT 5",
        (token,),
    ).fetchall()
    for row in rows:
        aid = str(row["asset_id"])
        if aid in blocked:
            raise ValueError(f"run {token!r} is restricted by NDA root")
        asset = store.get_asset(aid)
        if asset is not None:
            return asset
    raise ValueError(f"run or asset not found: {token}")


def _contract_summary_of(fields: dict[str, Any]) -> dict[str, Any]:
    audit = fields.get("contract_audit")
    audit_map = audit if isinstance(audit, dict) else {}
    failed_raw = audit_map.get("failed_checks") or fields.get("failed_checks") or []
    failed = sorted({str(x) for x in failed_raw if str(x).strip()}) if isinstance(failed_raw, list) else []
    roots_raw = audit_map.get("root_causes") or fields.get("root_causes") or []
    roots = list(dict.fromkeys(str(x) for x in roots_raw if str(x).strip())) if isinstance(roots_raw, list) else []
    passivity_ok = audit_map.get("passivity_ok")
    if not isinstance(passivity_ok, bool):
        p_top = fields.get("passivity_ok")
        passivity_ok = p_top if isinstance(p_top, bool) else None
    reciprocity_ok = audit_map.get("reciprocity_ok")
    if not isinstance(reciprocity_ok, bool):
        r_top = fields.get("reciprocity_ok")
        reciprocity_ok = r_top if isinstance(r_top, bool) else None
    detected_active = audit_map.get("detected_active")
    if not isinstance(detected_active, bool):
        d_top = fields.get("detected_active")
        detected_active = d_top if isinstance(d_top, bool) else None
    return {
        "overall_status": audit_map.get("overall_status"),
        "physics_verified": audit_map.get("physics_verified") if isinstance(audit_map.get("physics_verified"), bool) else None,
        "passivity_ok": passivity_ok,
        "reciprocity_ok": reciprocity_ok,
        "detected_active": detected_active,
        "failed_checks": failed,
        "root_causes": roots,
    }


def _find_linked_waveform_id(store: Store, asset: dict[str, Any], blocked: set[str]) -> str | None:
    aid = str(asset["asset_id"])
    row = store.conn.execute(
        "SELECT asset_id FROM waveform_signatures WHERE asset_id = ?", (aid,)
    ).fetchone()
    if row is not None and aid not in blocked:
        return aid
    edge_rows = store.conn.execute(
        "SELECT dst_id AS target FROM asset_edges WHERE src_id = ? "
        "UNION SELECT src_id AS target FROM asset_edges WHERE dst_id = ?",
        (aid, aid),
    ).fetchall()
    for er in edge_rows:
        cand = str(er["target"])
        if cand in blocked:
            continue
        found = store.conn.execute(
            "SELECT asset_id FROM waveform_signatures WHERE asset_id = ?", (cand,)
        ).fetchone()
        if found is not None:
            return cand
    return None


def _compare_stored_waveforms(
    store: Store,
    wf_a_id: str | None,
    wf_b_id: str | None,
) -> dict[str, Any] | None:
    if not wf_a_id or not wf_b_id:
        return None
    from .waveforms import _finite_segments, _linear_resample, _linspace, _rmse, decode_f32

    row_a = store.conn.execute(
        "SELECT f_min_ghz, f_max_ghz, s11_db, s21_db FROM waveform_signatures WHERE asset_id = ?",
        (wf_a_id,),
    ).fetchone()
    row_b = store.conn.execute(
        "SELECT f_min_ghz, f_max_ghz, s11_db, s21_db FROM waveform_signatures WHERE asset_id = ?",
        (wf_b_id,),
    ).fetchone()
    if row_a is None or row_b is None:
        return None
    ov_lo = max(float(row_a["f_min_ghz"]), float(row_b["f_min_ghz"]))
    ov_hi = min(float(row_a["f_max_ghz"]), float(row_b["f_max_ghz"]))
    if ov_hi <= ov_lo:
        return {
            "waveform_a": wf_a_id,
            "waveform_b": wf_b_id,
            "overlap_ghz": None,
            "s11_rmse_db": None,
            "s21_rmse_db": None,
            "derived": True,
        }
    grid = _linspace(ov_lo, ov_hi, 32)
    out: dict[str, Any] = {
        "waveform_a": wf_a_id,
        "waveform_b": wf_b_id,
        "overlap_ghz": [round(ov_lo, 6), round(ov_hi, 6)],
        "s11_rmse_db": None,
        "s21_rmse_db": None,
        "derived": True,
    }
    for ch in ("s11_db", "s21_db"):
        va = decode_f32(row_a[ch])
        vb = decode_f32(row_b[ch])
        if not va or not vb or len(va) < 2 or len(vb) < 2:
            continue
        xa = _linspace(float(row_a["f_min_ghz"]), float(row_a["f_max_ghz"]), len(va))
        xb = _linspace(float(row_b["f_min_ghz"]), float(row_b["f_max_ghz"]), len(vb))
        sa_segs = _finite_segments(xa, va)
        sb_segs = _finite_segments(xb, vb)
        if not sa_segs or not sb_segs:
            continue
        # Sample on contiguous segments covering grid points.
        ea: list[float] = []
        eb: list[float] = []
        for sxa, sya in sa_segs:
            for sxb, syb in sb_segs:
                s_lo = max(ov_lo, sxa[0], sxb[0])
                s_hi = min(ov_hi, sxa[-1], sxb[-1])
                if s_hi <= s_lo:
                    continue
                sub_grid = [g for g in grid if s_lo <= g <= s_hi]
                if not sub_grid:
                    continue
                ya = _linear_resample(sxa, sya, sub_grid)
                yb = _linear_resample(sxb, syb, sub_grid)
                for pa, pb in zip(ya, yb, strict=True):
                    if math.isfinite(pa) and math.isfinite(pb):
                        ea.append(pa)
                        eb.append(pb)
        if ea:
            key = "s11_rmse_db" if ch == "s11_db" else "s21_rmse_db"
            out[key] = round(_rmse(ea, eb), 4)
    return out


def diff_design_runs(
    store: Store,
    run_a: str,
    run_b: str,
) -> dict[str, Any]:
    """Produce a run-to-run geometric, S-parameter, and contract verdict diff (NDA-safe)."""
    from .causal_graph import nda_asset_ids

    blocked = nda_asset_ids(store)
    asset_a = _resolve_run_asset(store, run_a, blocked)
    asset_b = _resolve_run_asset(store, run_b, blocked)
    fields_a = asset_a.get("fields") or {}
    fields_b = asset_b.get("fields") or {}

    params_a = _extract_params(fields_a)
    params_b = _extract_params(fields_b)
    all_p = sorted(set(params_a) | set(params_b))
    param_deltas: dict[str, dict[str, Any]] = {}
    added_params: dict[str, Any] = {}
    removed_params: dict[str, Any] = {}
    for pk in all_p:
        in_a = pk in params_a
        in_b = pk in params_b
        if in_a and not in_b:
            removed_params[pk] = params_a[pk]
            continue
        if in_b and not in_a:
            added_params[pk] = params_b[pk]
            continue
        va, vb = params_a[pk], params_b[pk]
        if _is_num(va) and _is_num(vb):
            fa, fb = float(va), float(vb)
            delta = fb - fa
            rel = round(100.0 * delta / max(abs(fa), 1e-9), 3) if abs(fa) > 1e-12 else None
            param_deltas[pk] = {
                "a": round(fa, 6),
                "b": round(fb, 6),
                "delta": round(delta, 6),
                "rel_pct": rel,
            }
        elif va != vb:
            param_deltas[pk] = {"a": va, "b": vb, "changed": True}

    metrics_a = _extract_metrics(fields_a)
    metrics_b = _extract_metrics(fields_b)
    metric_deltas: dict[str, dict[str, Any]] = {}
    for mk in sorted(set(metrics_a) | set(metrics_b)):
        ma = metrics_a.get(mk)
        mb = metrics_b.get(mk)
        metric_deltas[mk] = {
            "a": round(ma, 6) if ma is not None else None,
            "b": round(mb, 6) if mb is not None else None,
            "delta": round(mb - ma, 6) if (ma is not None and mb is not None) else None,
        }

    wf_diff = _compare_stored_waveforms(
        store,
        _find_linked_waveform_id(store, asset_a, blocked),
        _find_linked_waveform_id(store, asset_b, blocked),
    )

    verdict_a = fields_a.get("verdict")
    verdict_b = fields_b.get("verdict")
    ca = _contract_summary_of(fields_a)
    cb = _contract_summary_of(fields_b)
    set_fa = set(ca["failed_checks"])
    set_fb = set(cb["failed_checks"])

    return {
        "run_a": {"asset_id": asset_a["asset_id"], "run_id": fields_a.get("run_id"), "title": asset_a["title"]},
        "run_b": {"asset_id": asset_b["asset_id"], "run_id": fields_b.get("run_id"), "title": asset_b["title"]},
        "param_deltas": param_deltas,
        "added_params": added_params,
        "removed_params": removed_params,
        "metric_deltas": metric_deltas,
        "sparam_diff": wf_diff,
        "verdict_diff": {
            "verdict_a": verdict_a,
            "verdict_b": verdict_b,
            "changed": verdict_a != verdict_b,
            "contract_a": ca,
            "contract_b": cb,
            "new_failed_checks": sorted(set_fb - set_fa),
            "resolved_failed_checks": sorted(set_fa - set_fb),
        },
        "citations": [
            {"asset_id": asset_a["asset_id"], "quote": _pick_quote(asset_a, fields_a.get("run_id"))},
            {"asset_id": asset_b["asset_id"], "quote": _pick_quote(asset_b, fields_b.get("run_id"))},
        ],
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }
