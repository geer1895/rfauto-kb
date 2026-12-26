"""Empirical robustness atlas over recorded parameter-space neighbors.

Ranks feasible recorded designs by local flatness estimated strictly from
nearby recorded evaluations of the same template (both feasible and
infeasible). Pure stdlib; never fabricates solver results or tolerance
guarantees.
"""

from __future__ import annotations

import json
import math
import statistics
from collections import Counter
from collections.abc import Mapping
from typing import Any

from .store import Store

_WARNING = (
    "Empirical flatness estimated from recorded neighbor evaluations only; "
    "verify manufacturing tolerance with Monte Carlo EM simulation."
)
_DERIVED_METHOD = "empirical_local_neighbor_flatness_v1"
_MIN_NEIGHBORS = 2
_KNN_FALLBACK_K = 5
_GRAD_MIN_REL_DELTA = 1e-4


def _finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _safe_json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _table_exists(store: Store, name: str) -> bool:
    row = store.conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (name,),
    ).fetchone()
    return row is not None


def _table_columns(store: Store, name: str) -> set[str]:
    if not _table_exists(store, name):
        return set()
    return {str(row[1]) for row in store.conn.execute(f"PRAGMA table_info({name})")}


def _extract_template_from_fields(fields: Mapping[str, Any]) -> str:
    vr = fields.get("verdict_record")
    if isinstance(vr, Mapping):
        val = str(vr.get("template") or "").strip()
        if val:
            return val
    for key in ("template_family", "template", "campaign"):
        val = str(fields.get(key) or "").strip()
        if val:
            return val
    return ""


def _parse_numeric_params(raw_params: Any) -> dict[str, float]:
    parsed = _safe_json_dict(raw_params)
    out: dict[str, float] = {}
    for k, v in parsed.items():
        num = _finite_float(v)
        if num is not None:
            out[str(k)] = num
    return out


def _load_sibling_templates_by_run(
    store: Store,
    run_ids: list[str],
    *,
    nda_blocked: set[str] | None = None,
) -> dict[str, str]:
    if not run_ids:
        return {}
    df_cols = _table_columns(store, "design_facets")
    if "run_id" not in df_cols:
        return {}
    blocked = nda_blocked or set()
    counts: dict[str, Counter[str]] = {}
    chunk_size = 400
    for i in range(0, len(run_ids), chunk_size):
        chunk = run_ids[i : i + chunk_size]
        placeholders = ",".join("?" for _ in chunk)
        sql = (
            "SELECT asset_id, run_id, trim(coalesce(template, '')) AS tpl "
            "FROM design_facets "
            f"WHERE run_id IN ({placeholders}) AND trim(coalesce(template, '')) != ''"
        )
        for row in store.conn.execute(sql, chunk):
            src_aid = str(row[0] or "")
            rid = str(row[1] or "").strip()
            tpl = str(row[2] or "").strip()
            if rid and tpl and src_aid not in blocked:
                counts.setdefault(rid, Counter())[tpl] += 1
    return {
        rid: sorted(counter.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
        for rid, counter in counts.items()
    }


def _load_sibling_templates_by_file(
    store: Store,
    asset_ids: list[str],
    *,
    nda_blocked: set[str] | None = None,
) -> dict[str, str]:
    if not asset_ids or not _table_exists(store, "file_assets"):
        return {}
    blocked = nda_blocked or set()
    counts: dict[str, Counter[str]] = {}
    chunk_size = 400
    for i in range(0, len(asset_ids), chunk_size):
        chunk = asset_ids[i : i + chunk_size]
        placeholders = ",".join("?" for _ in chunk)
        sql = (
            "SELECT fa1.asset_id, fa2.asset_id, trim(coalesce(df2.template, '')) AS tpl "
            "FROM file_assets fa1 "
            "JOIN file_assets fa2 ON fa2.file_id = fa1.file_id AND fa2.asset_id != fa1.asset_id "
            "JOIN design_facets df2 ON df2.asset_id = fa2.asset_id "
            f"WHERE fa1.asset_id IN ({placeholders}) AND trim(coalesce(df2.template, '')) != ''"
        )
        for row in store.conn.execute(sql, chunk):
            aid = str(row[0])
            src_aid = str(row[1])
            tpl = str(row[2] or "").strip()
            if tpl and aid not in blocked and src_aid not in blocked:
                counts.setdefault(aid, Counter())[tpl] += 1
    return {
        aid: sorted(counter.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
        for aid, counter in counts.items()
    }


def _load_asset_meta(store: Store, asset_ids: list[str]) -> dict[str, dict[str, str]]:
    if not asset_ids or not _table_exists(store, "assets"):
        return {}
    has_files = _table_exists(store, "file_assets") and _table_exists(store, "files")
    meta: dict[str, dict[str, str]] = {}
    chunk_size = 400
    for i in range(0, len(asset_ids), chunk_size):
        chunk = asset_ids[i : i + chunk_size]
        placeholders = ",".join("?" for _ in chunk)
        if has_files:
            sql = (
                "SELECT a.asset_id, a.title, "
                "  (SELECT f.rel_path FROM file_assets fa "
                "   JOIN files f ON f.file_id = fa.file_id "
                "   WHERE fa.asset_id = a.asset_id "
                "   ORDER BY f.rel_path LIMIT 1) AS rel_path "
                f"FROM assets a WHERE a.asset_id IN ({placeholders})"
            )
        else:
            sql = (
                "SELECT a.asset_id, a.title, '' AS rel_path "
                f"FROM assets a WHERE a.asset_id IN ({placeholders})"
            )
        for row in store.conn.execute(sql, chunk):
            meta[str(row[0])] = {
                "title": str(row[1] or ""),
                "rel_path": str(row[2] or ""),
            }
    return meta


def _compute_param_fallback_scales(records: list[dict[str, Any]]) -> dict[str, float]:
    buckets: dict[str, list[float]] = {}
    for rec in records:
        for k, v in rec["params"].items():
            buckets.setdefault(k, []).append(v)
    scales: dict[str, float] = {}
    for k, vals in buckets.items():
        if not vals:
            continue
        span = max(vals) - min(vals)
        scales[k] = span if span > 1e-6 else 1.0
    return scales


def _rel_param_distance(
    center_params: Mapping[str, float],
    other_params: Mapping[str, float],
    fallback_scales: Mapping[str, float],
) -> float | None:
    shared = [k for k in center_params if k in other_params]
    if not shared:
        return None
    sq_sum = 0.0
    for k in shared:
        base = center_params[k]
        denom = abs(base) if abs(base) >= 1e-12 else max(fallback_scales.get(k, 1.0), 1e-6)
        rel = (other_params[k] - base) / denom
        sq_sum += rel * rel
    return math.sqrt(sq_sum / len(shared))


def _empty_atlas(template_clean: str, metric_clean: str, radius: float, allow_fake: bool) -> dict[str, Any]:
    return {
        "template": template_clean,
        "metric": metric_clean,
        "radius_pct": radius,
        "allow_fake": bool(allow_fake),
        "n_total_template_evals": 0,
        "n_feasible_candidates": 0,
        "n_ranked": 0,
        "tier_counts": {
            "plateau": 0,
            "moderate": 0,
            "cliff": 0,
            "insufficient_neighbors": 0,
        },
        "designs": [],
        "derived": True,
        "not_a_solver_result": True,
        "derived_method": _DERIVED_METHOD,
        "warning": _WARNING,
    }


def _extract_metric_value(row: Mapping[str, Any], wf: Mapping[str, Any], metric_name: str) -> float | None:
    if metric_name in row:
        val = _finite_float(row.get(metric_name))
        if val is not None:
            return val
    if metric_name in wf:
        val = _finite_float(wf.get(metric_name))
        if val is not None:
            return val
    return None


def _parse_feasible(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return (1 if value else 0) if isinstance(value, bool) else None
    try:
        iv = int(value)
    except (TypeError, ValueError):
        return None
    if iv in (0, 1):
        return iv
    return None


def compute_robustness_atlas(
    store: Store,
    *,
    template: str,
    metric: str = "s11_max_db",
    radius_pct: float = 0.08,
    top_k: int = 10,
    allow_fake: bool = False,
) -> dict[str, Any]:
    """Compute empirical robustness rankings over feasible recorded designs for a template."""
    template_clean = (template or "").strip()
    template_norm = template_clean.lower()
    metric_clean = (metric or "s11_max_db").strip()
    radius = max(1e-6, float(radius_pct))
    limit = max(1, int(top_k))

    if not template_norm or not _table_exists(store, "design_facets"):
        return _empty_atlas(template_clean, metric_clean, radius, allow_fake)

    df_cols = _table_columns(store, "design_facets")
    has_wf = _table_exists(store, "waveform_features")
    wf_cols = _table_columns(store, "waveform_features") if has_wf else set()
    has_assets = _table_exists(store, "assets")
    asset_cols = _table_columns(store, "assets") if has_assets else set()
    has_run_id = "run_id" in df_cols

    where_clauses: list[str] = []
    if not allow_fake:
        where_clauses.append("lower(coalesce(df.fidelity_tier, '')) != 'fake'")
    where_sql = f"WHERE {' AND '.join(where_clauses)} " if where_clauses else ""

    select_parts = [
        "df.asset_id",
        "df.template",
        "df.run_id" if has_run_id else "'' AS run_id",
        "df.feasible",
        "df.params_json",
        "df.s11_max_db" if "s11_max_db" in df_cols else "NULL AS s11_max_db",
        "df.s11_min_db" if "s11_min_db" in df_cols else "NULL AS s11_min_db",
        "df.s21_min_db" if "s21_min_db" in df_cols else "NULL AS s21_min_db",
        "df.s21_max_db" if "s21_max_db" in df_cols else "NULL AS s21_max_db",
        "df.s21_ripple_db" if "s21_ripple_db" in df_cols else "NULL AS s21_ripple_db",
        "df.bw_pct" if "bw_pct" in df_cols else "NULL AS bw_pct",
        "df.cost" if "cost" in df_cols else "NULL AS cost",
    ]
    join_parts: list[str] = []
    if metric_clean in df_cols and metric_clean not in {
        "asset_id",
        "template",
        "run_id",
        "feasible",
        "params_json",
        "s11_max_db",
        "s11_min_db",
        "s21_min_db",
        "s21_max_db",
        "s21_ripple_db",
        "bw_pct",
        "cost",
    }:
        select_parts.append(f"df.{metric_clean} AS metric_df_val")

    if has_wf:
        wf_select = [
            "wf.f_res_ghz AS wf_f_res_ghz",
            "wf.s11_min_db AS wf_s11_min_db",
            "wf.fbw_10db_pct AS wf_fbw_10db_pct",
            "wf.q_loaded AS wf_q_loaded",
            "wf.s21_min_db AS wf_s21_min_db",
            "wf.s21_ripple_db AS wf_s21_ripple_db" if "s21_ripple_db" in wf_cols else "NULL AS wf_s21_ripple_db",
            "wf.gd_mean_ns AS wf_gd_mean_ns" if "gd_mean_ns" in wf_cols else "NULL AS wf_gd_mean_ns",
            "wf.gd_ripple_ns AS wf_gd_ripple_ns",
        ]
        if metric_clean in wf_cols:
            wf_select.append(f"wf.{metric_clean} AS metric_wf_val")
        select_parts.extend(wf_select)
        join_parts.append("LEFT JOIN waveform_features wf ON wf.asset_id = df.asset_id")

    if has_assets and "fields_json" in asset_cols:
        select_parts.append("a.fields_json AS asset_fields_json")
        join_parts.append("LEFT JOIN assets a ON a.asset_id = df.asset_id")

    sql = (
        f"SELECT {', '.join(select_parts)} "
        "FROM design_facets df "
        f"{' '.join(join_parts)} "
        f"{where_sql}"
        "ORDER BY df.asset_id"
    )

    from .causal_graph import nda_asset_ids

    nda_blocked = nda_asset_ids(store)
    raw_rows = [dict(r) for r in store.conn.execute(sql) if str(r["asset_id"] or "") not in nda_blocked]

    need_tpl_ids: list[str] = []
    need_tpl_runs: list[str] = []
    for row in raw_rows:
        if str(row.get("template") or "").strip():
            continue
        aid = str(row.get("asset_id") or "")
        rid = str(row.get("run_id") or "").strip()
        if aid:
            need_tpl_ids.append(aid)
        if rid:
            need_tpl_runs.append(rid)

    tpl_by_run = _load_sibling_templates_by_run(store, sorted(set(need_tpl_runs)), nda_blocked=nda_blocked)
    tpl_by_file = _load_sibling_templates_by_file(store, sorted(set(need_tpl_ids)), nda_blocked=nda_blocked)

    pool: list[dict[str, Any]] = []
    for row in raw_rows:
        aid = str(row.get("asset_id") or "")
        rid = str(row.get("run_id") or "").strip()
        tpl = str(row.get("template") or "").strip()
        if not tpl:
            fields = _safe_json_dict(row.get("asset_fields_json"))
            tpl = (
                _extract_template_from_fields(fields)
                or (tpl_by_run.get(rid, "") if rid else "")
                or tpl_by_file.get(aid, "")
            )
        if tpl.strip().lower() != template_norm:
            continue

        params = _parse_numeric_params(row.get("params_json"))
        wf_map = {
            "f_res_ghz": row.get("wf_f_res_ghz"),
            "s11_min_db": row.get("wf_s11_min_db"),
            "fbw_10db_pct": row.get("wf_fbw_10db_pct"),
            "q_loaded": row.get("wf_q_loaded"),
            "s21_min_db": row.get("wf_s21_min_db"),
            "s21_ripple_db": row.get("wf_s21_ripple_db"),
            "gd_mean_ns": row.get("wf_gd_mean_ns"),
            "gd_ripple_ns": row.get("wf_gd_ripple_ns"),
        }
        if "metric_df_val" in row:
            metric_val = _finite_float(row.get("metric_df_val"))
        elif "metric_wf_val" in row and _finite_float(row.get("metric_wf_val")) is not None:
            metric_val = _finite_float(row.get("metric_wf_val"))
        else:
            metric_val = _extract_metric_value(row, wf_map, metric_clean)

        pool.append({
            "asset_id": aid,
            "template": tpl,
            "feasible": _parse_feasible(row.get("feasible")),
            "params": params,
            "metric_value": metric_val,
        })

    if not pool:
        return _empty_atlas(template_clean, metric_clean, radius, allow_fake)

    feasible_centers = [rec for rec in pool if rec["feasible"] == 1 and rec["params"]]
    if not feasible_centers:
        out = _empty_atlas(template_clean, metric_clean, radius, allow_fake)
        out["n_total_template_evals"] = len(pool)
        return out

    fallback_scales = _compute_param_fallback_scales(pool)
    tier_counts = {
        "plateau": 0,
        "moderate": 0,
        "cliff": 0,
        "insufficient_neighbors": 0,
    }

    evaluated: list[dict[str, Any]] = []
    for center in feasible_centers:
        distances: list[tuple[float, str, dict[str, Any]]] = []
        for other in pool:
            if other["asset_id"] == center["asset_id"] or not other["params"]:
                continue
            dist = _rel_param_distance(center["params"], other["params"], fallback_scales)
            if dist is None:
                continue
            distances.append((dist, other["asset_id"], other))

        distances.sort(key=lambda item: (item[0], item[1]))
        in_radius = [item for item in distances if item[0] <= radius]
        if len(in_radius) >= _MIN_NEIGHBORS:
            selected = in_radius
            neighbor_mode = "radius"
        else:
            selected = distances[:_KNN_FALLBACK_K]
            neighbor_mode = "knn_fallback"

        n_neighbors = len(selected)
        feasible_known = [item[2]["feasible"] for item in selected if item[2]["feasible"] in (0, 1)]
        local_feasible_rate = (
            round(sum(1 for f in feasible_known if f == 1) / len(feasible_known), 4)
            if feasible_known
            else None
        )

        metric_vals: list[float] = []
        if center["metric_value"] is not None:
            metric_vals.append(center["metric_value"])
        for _, _, nb in selected:
            if nb["metric_value"] is not None:
                metric_vals.append(nb["metric_value"])

        metric_std = round(float(statistics.pstdev(metric_vals)), 4) if len(metric_vals) >= 2 else None
        metric_range_db = round(max(metric_vals) - min(metric_vals), 4) if len(metric_vals) >= 2 else None

        grad_norm: float | None = None
        if center["metric_value"] is not None:
            grads: list[float] = []
            for dist, _, nb in selected:
                if nb["metric_value"] is not None and dist >= _GRAD_MIN_REL_DELTA:
                    grads.append(abs((nb["metric_value"] - center["metric_value"]) / dist))
            if grads:
                grad_norm = round(max(grads), 4)

        if n_neighbors < _MIN_NEIGHBORS:
            flatness_score: float | None = None
            tier = "insufficient_neighbors"
        else:
            feas_term = local_feasible_rate if local_feasible_rate is not None else 0.5
            std_term = 1.0 / (1.0 + (metric_std if metric_std is not None else 0.0) / 3.0)
            grad_term = 1.0 / (1.0 + (grad_norm if grad_norm is not None else 0.0) / 50.0)
            raw_score = 0.45 * feas_term + 0.30 * std_term + 0.25 * grad_term
            flatness_score = round(max(0.0, min(1.0, raw_score)), 4)
            if flatness_score >= 0.70:
                tier = "plateau"
            elif flatness_score >= 0.40:
                tier = "moderate"
            else:
                tier = "cliff"

        tier_counts[tier] += 1

        safe_window: dict[str, list[float]] = {}
        feasible_window_recs = [center] + [nb for _, _, nb in selected if nb["feasible"] == 1]
        for key in sorted(center["params"]):
            vals = [rec["params"][key] for rec in feasible_window_recs if key in rec["params"]]
            if vals:
                safe_window[key] = [round(min(vals), 6), round(max(vals), 6)]

        evaluated.append({
            "asset_id": center["asset_id"],
            "metric_value": round(center["metric_value"], 4) if center["metric_value"] is not None else None,
            "params": {k: round(v, 6) for k, v in sorted(center["params"].items())},
            "n_neighbors": n_neighbors,
            "neighbor_mode": neighbor_mode,
            "local_feasible_rate": local_feasible_rate,
            "metric_std": metric_std,
            "metric_range_db": metric_range_db,
            "empirical_grad_norm": grad_norm,
            "flatness_score": flatness_score,
            "robustness_tier": tier,
            "safe_window": safe_window,
            "_raw_neighbors": selected[:5],
        })

    evaluated.sort(
        key=lambda d: (
            1 if d["flatness_score"] is None else 0,
            -(d["flatness_score"] if d["flatness_score"] is not None else -1.0),
            d["metric_std"] if d["metric_std"] is not None else float("inf"),
            d["asset_id"],
        )
    )
    top_designs = evaluated[:limit]

    meta_ids: list[str] = []
    for d in top_designs:
        meta_ids.append(d["asset_id"])
        for _, _, nb in d["_raw_neighbors"]:
            meta_ids.append(nb["asset_id"])
    meta_map = _load_asset_meta(store, sorted(set(meta_ids)))

    for d in top_designs:
        info = meta_map.get(d["asset_id"], {"title": "", "rel_path": ""})
        d["rel_path"] = info["rel_path"]
        d["title"] = info["title"]
        raw_nbs = d.pop("_raw_neighbors")
        d["neighbor_citations"] = [
            {
                "asset_id": nb["asset_id"],
                "rel_path": meta_map.get(nb["asset_id"], {"rel_path": ""})["rel_path"],
                "feasible": nb["feasible"],
                "metric_value": round(nb["metric_value"], 4) if nb["metric_value"] is not None else None,
                "rel_distance": round(dist, 6),
            }
            for dist, _, nb in raw_nbs
        ]

    return {
        "template": template_clean,
        "metric": metric_clean,
        "radius_pct": radius,
        "allow_fake": bool(allow_fake),
        "n_total_template_evals": len(pool),
        "n_feasible_candidates": len(feasible_centers),
        "n_ranked": len(top_designs),
        "tier_counts": tier_counts,
        "designs": top_designs,
        "derived": True,
        "not_a_solver_result": True,
        "derived_method": _DERIVED_METHOD,
        "warning": _WARNING,
    }
