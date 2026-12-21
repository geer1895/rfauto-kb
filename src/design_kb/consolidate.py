"""Deterministic offline library consolidation: summarize what the records show.

Zero model calls, zero solver calls, zero physics computed. Every report carries
``derived: True`` and ``not_a_solver_result: True`` so downstream callers know
the numbers are deterministic aggregations over recorded facets, design notes,
and outcome receipts.
"""

from __future__ import annotations

import json
import math
import statistics
from collections import Counter
from typing import Any

from .memory import _enrich_confidence, _normalize_tpl, _scope_matches
from .store import Store

SCHEMA = "dkb.consolidate.v1"
DERIVED_METHOD = (
    "deterministic offline aggregation over design_facets, design_notes, and outcome_receipts"
)
_DRIFT_REL_THRESHOLD = 0.25


def _has_table(store: Store, name: str) -> bool:
    return (
        store.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
        ).fetchone()
        is not None
    )


def _finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    val = float(value)
    return val if math.isfinite(val) else None


def _chrono_key(facet: dict[str, Any]) -> tuple[str, str, str]:
    return (
        str(facet.get("updated_at") or ""),
        str(facet.get("run_id") or ""),
        str(facet.get("asset_id") or ""),
    )


def _best_cost_timeline(facets: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Chronological running-best cost improvements over runs (falling back to all facets)."""
    runs = [f for f in facets if f.get("kind") == "design_run" and _finite_float(f.get("cost")) is not None]
    pool = runs if runs else [f for f in facets if _finite_float(f.get("cost")) is not None]
    ordered = sorted(pool, key=_chrono_key)
    timeline: list[dict[str, Any]] = []
    best: float | None = None
    for row in ordered:
        cost = float(row["cost"])
        if best is None or cost < best:
            best = cost
            s11 = _finite_float(row.get("s11_max_db"))
            timeline.append({
                "run_id": str(row.get("run_id") or ""),
                "cost": cost,
                "s11_max_db": s11,
                "asset_id": str(row.get("asset_id") or ""),
            })
    return timeline


def _verdict_map(store: Store, asset_ids: list[str]) -> dict[str, str]:
    """Read optional ``fields.verdict`` for facets lacking an explicit ``status``."""
    out: dict[str, str] = {}
    for start in range(0, len(asset_ids), 400):
        chunk = asset_ids[start : start + 400]
        marks = ",".join("?" * len(chunk))
        for aid, raw in store.conn.execute(
            f"SELECT asset_id, json_extract(fields_json, '$.verdict') FROM assets "
            f"WHERE asset_id IN ({marks})",
            chunk,
        ):
            if isinstance(raw, str) and raw.strip():
                out[str(aid)] = raw.strip()
    return out


def _failure_clusters(store: Store, facets: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Count status/verdict buckets across non-passing / labeled facets."""
    missing_status_ids = [
        str(f["asset_id"]) for f in facets if not str(f.get("status") or "").strip()
    ]
    verdicts = _verdict_map(store, missing_status_ids) if missing_status_ids else {}
    counts: Counter[str] = Counter()
    for f in facets:
        label = str(f.get("status") or "").strip()
        if not label:
            label = verdicts.get(str(f["asset_id"]), "")
        if not label and f.get("feasible") == 0:
            label = "infeasible"
        if label:
            counts[label] += 1
    return [
        {"cluster": label, "count": count}
        for label, count in sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    ]


def _notes_summary(store: Store, template: str) -> tuple[dict[str, Any], set[str]]:
    """Summarize design notes applicable to ``template`` by temporal confidence state."""
    wanted = _normalize_tpl(template)
    counts = {"active": 0, "validated": 0, "contested": 0, "superseded": 0}
    contested_warnings: list[dict[str, Any]] = []
    note_node_ids: set[str] = set()
    for raw_note in store.list_notes(retired=True, limit=100_000):
        if wanted and not _scope_matches(str(raw_note.get("scope_template") or ""), wanted):
            continue
        note = _enrich_confidence(raw_note)
        state = note["confidence_state"]
        counts[state] = counts.get(state, 0) + 1
        note_node_ids.add(f"note:{note['note_id']}")
        if state == "contested":
            contested_warnings.append({
                "note_id": note["note_id"],
                "claim": note["claim"],
                "validated_count": note["validated_count"],
                "refuted_count": note["refuted_count"],
            })
    summary = {
        **counts,
        "total": sum(counts.values()),
        "contested_warnings": contested_warnings,
    }
    return summary, note_node_ids


def _outcome_receipts_summary(
    store: Store,
    asset_ids: set[str],
    note_node_ids: set[str],
    run_ids: set[str],
) -> dict[str, int]:
    """Count durable ``validated_by`` / ``refuted_by`` receipts scoped to this template."""
    if not _has_table(store, "outcome_receipts"):
        return {"validated": 0, "refuted": 0, "total": 0}
    relevant = asset_ids | note_node_ids
    validated = 0
    refuted = 0
    for src_id, dst_id, outcome, run_id in store.conn.execute(
        "SELECT source_asset_id, target_asset_id, outcome, run_id FROM outcome_receipts"
    ):
        if (
            src_id in relevant
            or dst_id in relevant
            or (run_id and str(run_id) in run_ids)
        ):
            if outcome == "validated_by":
                validated += 1
            elif outcome == "refuted_by":
                refuted += 1
    return {"validated": validated, "refuted": refuted, "total": validated + refuted}


def _parameter_drift_alert(facets: list[dict[str, Any]]) -> dict[str, Any]:
    """Compare earliest vs latest quartile median parameter values across runs."""
    runs = sorted(
        (f for f in facets if f.get("kind") == "design_run"),
        key=_chrono_key,
    )
    param_rows: list[dict[str, float]] = []
    for run in runs:
        raw_params = run.get("params")
        if isinstance(raw_params, str):
            try:
                raw_params = json.loads(raw_params or "{}")
            except ValueError:
                raw_params = {}
        if not isinstance(raw_params, dict):
            continue
        cleaned = {
            str(k): val
            for k, v in raw_params.items()
            if (val := _finite_float(v)) is not None
        }
        if cleaned:
            param_rows.append(cleaned)
    n_runs = len(param_rows)
    if n_runs < 4:
        return {
            "detected": False,
            "reason": "insufficient_runs",
            "n_runs_compared": n_runs,
            "drifts": [],
        }
    q = max(1, n_runs // 4)
    early = param_rows[:q]
    late = param_rows[-q:]
    keys = sorted({k for row in early for k in row} & {k for row in late for k in row})
    drifts: list[dict[str, Any]] = []
    for key in keys:
        early_vals = [row[key] for row in early if key in row]
        late_vals = [row[key] for row in late if key in row]
        if not early_vals or not late_vals:
            continue
        early_med = float(statistics.median(early_vals))
        late_med = float(statistics.median(late_vals))
        denom = max(abs(early_med), 1e-9)
        rel_shift = abs(late_med - early_med) / denom
        if rel_shift >= _DRIFT_REL_THRESHOLD:
            drifts.append({
                "param": key,
                "early_median": round(early_med, 6),
                "late_median": round(late_med, 6),
                "rel_shift": round(rel_shift, 4),
            })
    drifts.sort(key=lambda item: (-item["rel_shift"], item["param"]))
    return {
        "detected": bool(drifts),
        "n_runs_compared": n_runs,
        "quartile_size": q,
        "drifts": drifts,
    }


def _try_empirical_jacobian(store: Store, template: str) -> Any:
    try:
        from .jacobian import build_empirical_jacobian  # type: ignore[import-not-found]
    except Exception:
        return None
    try:
        return build_empirical_jacobian(store, template)
    except Exception:
        return None


def consolidate_template(
    store: Store,
    template: str,
    *,
    max_points: int = 5000,
) -> dict[str, Any]:
    """Deterministically summarize recorded runs, curves, failures, notes, and drift."""
    facets = store.query_facets(template=template, template_match="family", limit=max_points)
    if not facets:
        facets = store.query_facets(template=template, template_match="exact", limit=max_points)

    n_runs = sum(1 for f in facets if f.get("kind") == "design_run")
    n_eval_points = sum(1 for f in facets if f.get("kind") == "eval_point")
    n_s_params = sum(1 for f in facets if f.get("kind") == "s_param")
    asset_ids = {str(f["asset_id"]) for f in facets if f.get("asset_id")}
    run_ids = {str(f["run_id"]) for f in facets if f.get("run_id")}

    notes_summary, note_node_ids = _notes_summary(store, template)
    receipts_summary = _outcome_receipts_summary(store, asset_ids, note_node_ids, run_ids)

    return {
        "schema": SCHEMA,
        "derived": True,
        "not_a_solver_result": True,
        "derived_method": DERIVED_METHOD,
        "template": template,
        "n_facets": len(facets),
        "n_runs": n_runs,
        "n_eval_points": n_eval_points,
        "n_s_params": n_s_params,
        "best_cost_timeline": _best_cost_timeline(facets),
        "top_failure_clusters": _failure_clusters(store, facets),
        "notes_summary": notes_summary,
        "outcome_receipts_summary": receipts_summary,
        "empirical_jacobian": _try_empirical_jacobian(store, template),
        "parameter_drift_alert": _parameter_drift_alert(facets),
    }


def consolidate_library(
    store: Store,
    *,
    limit_templates: int = 20,
) -> dict[str, Any]:
    """Consolidate top templates in the library sorted by total facet count descending."""
    rows = store.conn.execute(
        "SELECT template, COUNT(*) AS n FROM design_facets "
        "WHERE template != '' GROUP BY template ORDER BY n DESC, template ASC LIMIT ?",
        (max(1, int(limit_templates)),),
    ).fetchall()
    summaries = [consolidate_template(store, str(row[0])) for row in rows]
    return {
        "schema": SCHEMA,
        "derived": True,
        "not_a_solver_result": True,
        "derived_method": DERIVED_METHOD,
        "n_templates": len(summaries),
        "templates": summaries,
    }
