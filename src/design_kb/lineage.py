"""Chronological design lineage & local what-if sensitivity preview.

Pure stdlib implementation (zero numpy or optional dependencies). Reuses:
- ``design_kb.jacobian.build_empirical_jacobian`` for traceable within-run
  parameter-to-metric slopes.
- ``design_kb.acceleration.nearest_eval_lookup`` for real historical neighbor
  anchor points.

All outputs carry ``derived=True`` and ``not_a_solver_result=True`` and cite
real ``asset_id`` values stored in the library.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from typing import Any

from .acceleration import nearest_eval_lookup
from .jacobian import build_empirical_jacobian
from .store import Store

_FINE_SOLVERS = frozenset({"hfss", "cst", "ads", "sonnet", "fem"})
_COARSE_SOLVERS = frozenset({"openems", "fdtd"})
_MEASURED_TIERS = frozenset({"measured", "vna"})
_FAILURE_STATUSES = frozenset({"failed", "fail", "error", "infeasible", "rejected"})

_STAGE_ORDER: dict[str, int] = {
    "spec": 0,
    "coarse_sim": 1,
    "fine_sim": 2,
    "failure": 3,
    "measurement": 4,
    "verified": 5,
    "note": 6,
    "receipt": 7,
}


def _norm_template_family(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", name.lower())


def _template_family_matches(candidate: str, requested: str) -> bool:
    req = _norm_template_family(requested)
    if not req:
        return True
    cand = _norm_template_family(candidate)
    if not cand:
        return False
    return cand == req or cand.startswith(req) or req.startswith(cand)


def _table_exists(store: Store, name: str) -> bool:
    row = store.conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (name,),
    ).fetchone()
    return row is not None


def _parse_json(raw: Any, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


def _finite(val: Any) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    fv = float(val)
    return fv if math.isfinite(fv) else None


def _classify_stage(
    *,
    kind: str,
    fidelity_tier: str,
    solver: str,
    feasible: int | None,
    status: str,
) -> str:
    if kind == "note":
        return "note"
    if kind == "receipt":
        return "receipt"
    if kind == "verified_design":
        return "verified"
    status_low = status.strip().lower()
    if feasible == 0 or status_low in _FAILURE_STATUSES:
        return "failure"
    tier_low = fidelity_tier.strip().lower()
    solver_low = solver.strip().lower()
    if tier_low in _MEASURED_TIERS or solver_low in _MEASURED_TIERS:
        return "measurement"
    if solver_low in _FINE_SOLVERS or tier_low in _FINE_SOLVERS:
        return "fine_sim"
    if solver_low in _COARSE_SOLVERS or tier_low in _COARSE_SOLVERS:
        return "coarse_sim"
    return "spec"


def build_design_lineage(
    store: Store,
    template: str,
    *,
    run_id: str | None = None,
    limit: int = 60,
    allow_fake: bool = False,
) -> dict[str, Any]:
    """Build a chronological design timeline across facets, notes, and receipts."""
    tpl = template.strip()
    if not tpl:
        raise ValueError("template must not be empty")
    run_filter = (run_id or "").strip() or None

    clauses: list[str] = []
    params: list[Any] = []
    if not allow_fake:
        clauses.append("LOWER(TRIM(COALESCE(df.fidelity_tier, ''))) != 'fake'")
    if run_filter:
        clauses.append("df.run_id = ?")
        params.append(run_filter)
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""

    facet_rows = store.conn.execute(
        f"""
        SELECT
            df.asset_id, df.kind, df.template, df.run_id, df.band, df.substrate,
            df.s11_max_db, df.s21_min_db, df.feasible, df.cost, df.solver,
            df.fidelity_tier, df.status, df.params_json, df.updated_at,
            a.title AS asset_title, a.created_at AS asset_created_at
        FROM design_facets df
        LEFT JOIN assets a ON a.asset_id = df.asset_id
        {where_sql}
        """,
        params,
    ).fetchall()

    from .causal_graph import nda_asset_ids, nda_note_ids

    nda_blocked = nda_asset_ids(store)
    blocked_notes = nda_note_ids(store, nda_blocked)
    milestones: list[dict[str, Any]] = []
    collected_asset_ids: set[str] = set()

    for row in facet_rows:
        aid = str(row["asset_id"])
        if aid in nda_blocked:
            continue
        row_tpl = str(row["template"] or "")
        if not _template_family_matches(row_tpl, tpl):
            continue
        collected_asset_ids.add(aid)
        kind = str(row["kind"] or "")
        tier = str(row["fidelity_tier"] or "")
        solver = str(row["solver"] or "")
        feasible = int(row["feasible"]) if row["feasible"] is not None else None
        status = str(row["status"] or "")
        ts = str(row["asset_created_at"] or row["updated_at"] or "")
        stage = _classify_stage(
            kind=kind,
            fidelity_tier=tier,
            solver=solver,
            feasible=feasible,
            status=status,
        )
        milestones.append({
            "timestamp": ts,
            "stage": stage,
            "asset_id": aid,
            "kind": kind,
            "title": str(row["asset_title"] or aid),
            "template": row_tpl,
            "run_id": str(row["run_id"] or ""),
            "band": str(row["band"] or ""),
            "substrate": str(row["substrate"] or ""),
            "solver": solver,
            "fidelity_tier": tier,
            "feasible": feasible,
            "status": status,
            "s11_max_db": _finite(row["s11_max_db"]),
            "s21_min_db": _finite(row["s21_min_db"]),
            "cost": _finite(row["cost"]),
            "params": _parse_json(row["params_json"], {}),
            "delta_s11_db": None,
            "delta_s21_db": None,
            "delta_cost": None,
        })

    # Attach matching design_notes (if table exists).
    if _table_exists(store, "design_notes"):
        has_ev_table = _table_exists(store, "design_note_evidence")
        note_rows = store.conn.execute(
            "SELECT note_id, scope_template, scope_band, claim, status, valid_at, created_at "
            "FROM design_notes"
        ).fetchall()
        for nrow in note_rows:
            scope_tpl = str(nrow["scope_template"] or "")
            if not _template_family_matches(scope_tpl, tpl):
                continue
            note_id = str(nrow["note_id"])
            if note_id in blocked_notes:
                continue
            ev_ids: list[str] = []
            if has_ev_table:
                ev_rows = store.conn.execute(
                    "SELECT asset_id FROM design_note_evidence WHERE note_id = ? ORDER BY ordinal",
                    (note_id,),
                ).fetchall()
                ev_ids = [str(r[0]) for r in ev_rows if r[0]]
            if run_filter and not (set(ev_ids) & collected_asset_ids):
                continue
            ts = str(nrow["valid_at"] or nrow["created_at"] or "")
            milestones.append({
                "timestamp": ts,
                "stage": "note",
                "asset_id": note_id,
                "kind": "note",
                "title": str(nrow["claim"] or "")[:160],
                "template": scope_tpl,
                "run_id": run_filter or "",
                "band": str(nrow["scope_band"] or ""),
                "substrate": "",
                "solver": "",
                "fidelity_tier": "",
                "feasible": None,
                "status": str(nrow["status"] or ""),
                "s11_max_db": None,
                "s21_min_db": None,
                "cost": None,
                "params": {},
                "evidence_asset_ids": ev_ids,
                "delta_s11_db": None,
                "delta_s21_db": None,
                "delta_cost": None,
            })

    # Attach outcome_receipts touching any collected asset_id (if table exists).
    if collected_asset_ids and _table_exists(store, "outcome_receipts"):
        seen_receipts: set[str] = set()
        aid_list = sorted(collected_asset_ids)
        for start in range(0, len(aid_list), 400):
            chunk = aid_list[start : start + 400]
            marks = ",".join("?" * len(chunk))
            r_rows = store.conn.execute(
                f"SELECT receipt_id, source_asset_id, target_asset_id, outcome, run_id, notes, created_at "
                f"FROM outcome_receipts "
                f"WHERE source_asset_id IN ({marks}) OR target_asset_id IN ({marks})",
                (*chunk, *chunk),
            ).fetchall()
            for rrow in r_rows:
                rid = str(rrow["receipt_id"])
                if rid in seen_receipts:
                    continue
                if run_filter and str(rrow["run_id"] or "") not in ("", run_filter):
                    # Keep receipts that explicitly belong to the filtered run or have empty run_id.
                    continue
                seen_receipts.add(rid)
                target_aid = str(rrow["target_asset_id"] or "")
                source_aid = str(rrow["source_asset_id"] or "")
                if target_aid in nda_blocked or source_aid in nda_blocked:
                    continue
                outcome = str(rrow["outcome"] or "")
                note_txt = str(rrow["notes"] or "")
                title = f"{outcome}: {note_txt}" if note_txt else outcome
                milestones.append({
                    "timestamp": str(rrow["created_at"] or ""),
                    "stage": "receipt",
                    "asset_id": target_aid or source_aid or rid,
                    "receipt_id": rid,
                    "source_asset_id": source_aid,
                    "target_asset_id": target_aid,
                    "kind": "receipt",
                    "title": title[:160],
                    "template": tpl,
                    "run_id": str(rrow["run_id"] or ""),
                    "band": "",
                    "substrate": "",
                    "solver": "",
                    "fidelity_tier": "",
                    "feasible": None,
                    "status": outcome,
                    "s11_max_db": None,
                    "s21_min_db": None,
                    "cost": None,
                    "params": {},
                    "delta_s11_db": None,
                    "delta_s21_db": None,
                    "delta_cost": None,
                })

    milestones.sort(
        key=lambda m: (
            str(m.get("timestamp") or ""),
            _STAGE_ORDER.get(str(m.get("stage") or ""), 99),
            str(m.get("asset_id") or ""),
        )
    )

    n_total = len(milestones)
    truncated = False
    cap = max(0, int(limit))
    if cap > 0 and n_total > cap:
        if cap == 1:
            milestones = [milestones[-1]]
        else:
            head_n = cap // 2
            tail_n = cap - head_n
            milestones = milestones[:head_n] + milestones[-tail_n:]
        truncated = True
    elif cap == 0 and n_total > 0:
        milestones = []
        truncated = True

    # Compute step-over-step numeric deltas between consecutive milestones carrying each metric.
    prev_s11: float | None = None
    prev_s21: float | None = None
    prev_cost: float | None = None
    for m in milestones:
        s11 = _finite(m.get("s11_max_db"))
        if s11 is not None:
            if prev_s11 is not None:
                m["delta_s11_db"] = round(s11 - prev_s11, 6)
            prev_s11 = s11
        s21 = _finite(m.get("s21_min_db"))
        if s21 is not None:
            if prev_s21 is not None:
                m["delta_s21_db"] = round(s21 - prev_s21, 6)
            prev_s21 = s21
        cost = _finite(m.get("cost"))
        if cost is not None:
            if prev_cost is not None:
                m["delta_cost"] = round(cost - prev_cost, 6)
            prev_cost = cost

    return {
        "template": tpl,
        "run_id": run_filter,
        "milestones": milestones,
        "n_total": n_total,
        "truncated": truncated,
        "derived": True,
        "not_a_solver_result": True,
    }


def _clean_numeric_map(raw: Mapping[str, Any]) -> dict[str, float]:
    out: dict[str, float] = {}
    for k, v in raw.items():
        fv = _finite(v)
        if fv is not None:
            out[str(k)] = fv
    return out


def _format_neighbors(nn_result: Mapping[str, Any], limit: int = 3) -> list[dict[str, Any]]:
    anchors: list[dict[str, Any]] = []
    for nb in (nn_result.get("neighbors") or [])[:limit]:
        metrics = {
            mk: nb[mk]
            for mk in ("cost", "s11_max_db", "s21_min_db")
            if nb.get(mk) is not None
        }
        anchors.append({
            "asset_id": nb["asset_id"],
            "kind": nb.get("kind") or "",
            "run_id": nb.get("run_id") or "",
            "distance": nb.get("distance"),
            "fidelity_tier": nb.get("fidelity_tier") or "",
            "params": nb.get("params") or {},
            "metrics": metrics,
        })
    return anchors


def what_if_preview(
    store: Store,
    template: str,
    *,
    base_params: Mapping[str, float],
    deltas: Mapping[str, float],
    allow_fake: bool = False,
) -> dict[str, Any]:
    """First-order linear sensitivity projection alongside nearest real anchors.

    Reuses ``build_empirical_jacobian`` and ``nearest_eval_lookup``. Never
    presents linear extrapolation as a physics solver result.
    """
    tpl = template.strip()
    if not tpl:
        raise ValueError("template must not be empty")

    clean_base = _clean_numeric_map(base_params)
    clean_deltas = _clean_numeric_map(deltas)
    target_params = dict(clean_base)
    for key, dv in clean_deltas.items():
        target_params[key] = target_params.get(key, 0.0) + dv

    neighbor_anchors: list[dict[str, Any]] = []
    if target_params:
        nn_target = nearest_eval_lookup(
            store,
            tpl,
            target_params,
            allow_fake=allow_fake,
            k=3,
        )
        neighbor_anchors = _format_neighbors(nn_target, limit=3)

    jac = build_empirical_jacobian(store, tpl, allow_fake=allow_fake)
    entries = list(jac.get("entries") or [])
    if not entries:
        return {
            "template": tpl,
            "base_params": clean_base,
            "deltas": clean_deltas,
            "target_params": target_params,
            "predicted_metric_deltas": {},
            "projected_metrics": {},
            "baseline_metrics": {},
            "neighbor_anchors": neighbor_anchors,
            "jacobian_entries_used": [],
            "uncertainty_note": (
                "No empirical within-run Jacobian available; rely on neighbor_anchors "
                "or run a physics solver sweep."
            ),
            "reason": "insufficient within-run pairs for empirical Jacobian estimation",
            "asset_ids": [a["asset_id"] for a in neighbor_anchors if a.get("asset_id")],
            "derived": True,
            "not_a_solver_result": True,
        }

    baseline_metrics: dict[str, float] = {}
    baseline_anchor_ids: list[str] = []
    if clean_base:
        nn_base = nearest_eval_lookup(
            store,
            tpl,
            clean_base,
            allow_fake=allow_fake,
            k=3,
        )
        for mk, mv in (nn_base.get("estimate") or {}).items():
            fv = _finite(mv)
            if fv is not None:
                baseline_metrics[str(mk)] = round(fv, 6)
        baseline_anchor_ids = [
            str(nb["asset_id"])
            for nb in (nn_base.get("neighbors") or [])[:3]
            if nb.get("asset_id")
        ]

    predicted_deltas: dict[str, float] = {}
    projected_metrics: dict[str, float] = {}
    used_entries: list[dict[str, Any]] = []
    consistencies: list[float] = []
    cited_ids: list[str] = []
    seen_ids: set[str] = set()

    def _add_cite(aid: str) -> None:
        if aid and aid not in seen_ids:
            seen_ids.add(aid)
            cited_ids.append(aid)

    by_metric = jac.get("by_metric") or {}
    for metric in sorted(by_metric):
        total_delta = 0.0
        matched_any = False
        for entry in by_metric[metric]:
            pname = str(entry.get("param") or "")
            if pname not in clean_deltas:
                continue
            slope = _finite(entry.get("median_slope"))
            if slope is None:
                continue
            dp = clean_deltas[pname]
            contrib = slope * dp
            total_delta += contrib
            matched_any = True
            sc = _finite(entry.get("sign_consistency"))
            if sc is not None:
                consistencies.append(sc)
            entry_aids = [str(a) for a in (entry.get("asset_ids") or []) if a]
            for aid in entry_aids:
                _add_cite(aid)
            used_entries.append({
                "metric": metric,
                "param": pname,
                "median_slope": slope,
                "delta_param": dp,
                "contribution": round(contrib, 6),
                "sign_consistency": sc,
                "n_pairs": entry.get("n_pairs"),
                "asset_ids": entry_aids,
            })
        if matched_any:
            rounded_delta = round(total_delta, 6)
            predicted_deltas[metric] = rounded_delta
            if metric in baseline_metrics:
                projected_metrics[metric] = round(baseline_metrics[metric] + rounded_delta, 6)

    for a in neighbor_anchors:
        _add_cite(str(a.get("asset_id") or ""))
    for aid in baseline_anchor_ids:
        _add_cite(aid)

    if not predicted_deltas:
        reason = "no Jacobian entries overlap with requested delta parameter names"
        uncertainty_note = (
            "Empirical Jacobian exists for this template, but none of its parameters "
            "matched the requested deltas."
        )
    else:
        reason = ""
        min_sc = min(consistencies) if consistencies else 0.0
        nearest_dist = neighbor_anchors[0]["distance"] if neighbor_anchors else None
        dist_note = (
            f"nearest recorded anchor normalized distance={nearest_dist}"
            if nearest_dist is not None
            else "no nearby recorded anchor"
        )
        uncertainty_note = (
            f"First-order linear local extrapolation (not a physics solve); "
            f"min Jacobian sign_consistency={min_sc:.2f}; {dist_note}. "
            f"Validate significant moves with a real EM solver."
        )

    out: dict[str, Any] = {
        "template": tpl,
        "base_params": clean_base,
        "deltas": clean_deltas,
        "target_params": target_params,
        "predicted_metric_deltas": predicted_deltas,
        "projected_metrics": projected_metrics,
        "baseline_metrics": baseline_metrics,
        "neighbor_anchors": neighbor_anchors,
        "jacobian_entries_used": used_entries,
        "uncertainty_note": uncertainty_note,
        "asset_ids": cited_ids,
        "derived": True,
        "not_a_solver_result": True,
    }
    if reason:
        out["reason"] = reason
    return out


__all__ = ["build_design_lineage", "what_if_preview"]
