"""Causal Remediation Graph (pure stdlib, zero optional dependencies).

Aggregates recorded ``(symptom_code, template_family) -> action/delta_params -> outcome``
evidence from:
- ``causal_receipt`` payloads (single dict or list of dicts on asset fields),
- ``outcome_receipts`` table (``validated`` / ``refuted`` links between assets),
- approved note/finding/lesson records carrying structured remediation fields.

Ranks candidate remediations using the exact 95% Wilson score lower confidence
bound (LCB, ``z = 1.959964``) so ``5/5`` strictly outranks ``1/1`` and refuted
edits are penalized. NDA roots (``roots.nda = 1``) are hard-excluded before
aggregation.

All outputs explicitly mark ``derived=True``, ``not_a_solver_result=True``, and
``is_health_verdict=False``.
"""

from __future__ import annotations

import json
import math
from collections import defaultdict
from collections.abc import Mapping, Sequence
from statistics import median
from typing import Any

from .store import Store

SCHEMA_VERSION = "dkb.causal_graph.v1"
WILSON_Z_95 = 1.959964

_VALIDATED_TOKENS = frozenset(
    {"validated", "validated_by", "pass", "passed", "improved", "verified", "ok", "accepted"}
)
_REFUTED_TOKENS = frozenset(
    {"refuted", "refuted_by", "fail", "failed", "blocked", "hard_violation", "rejected", "worse"}
)

# Default optimization direction per metric ("min" means lower is better).
_METRIC_DIRECTIONS: dict[str, str] = {
    "cost": "min",
    "s11_max_db": "min",
    "s11_min_db": "min",
    "s11_db_max_in_band": "min",
    "s11_worst_db": "min",
    "s21_ripple_db": "min",
    "s21_min_db": "max",
    "s21_db_min_in_band": "max",
    "s21_max_db": "max",
    "margin_db": "max",
}


def _finite_float(value: Any) -> float | None:
    if isinstance(value, (bool, str, bytes)) or value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def wilson_lcb(k: int, n: int, *, z: float = WILSON_Z_95) -> float:
    """Exact Wilson score lower confidence bound for ``k`` successes in ``n`` trials."""
    if n <= 0 or k <= 0:
        return 0.0
    k_clamped = min(int(k), int(n))
    n_f = float(n)
    p = k_clamped / n_f
    z2 = float(z) * float(z)
    denom = 1.0 + z2 / n_f
    center = p + z2 / (2.0 * n_f)
    margin = float(z) * math.sqrt((p * (1.0 - p)) / n_f + z2 / (4.0 * n_f * n_f))
    return round(max(0.0, min(1.0, (center - margin) / denom)), 6)


def _normalize_outcome(raw: Any) -> str | None:
    tok = str(raw or "").strip().lower()
    if tok in _VALIDATED_TOKENS:
        return "validated"
    if tok in _REFUTED_TOKENS:
        return "refuted"
    return None


def _numeric_dict(raw: Any) -> dict[str, float]:
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, float] = {}
    for k, v in raw.items():
        key = str(k).strip()
        if not key:
            continue
        fv = _finite_float(v)
        if fv is not None:
            out[key] = fv
    return out


def canonical_action_key(delta_params: Mapping[str, float], explicit_key: str | None = None) -> str:
    """Return a deterministic action key for a remediation parameter perturbation."""
    if isinstance(explicit_key, str) and explicit_key.strip():
        return explicit_key.strip().lower()
    if not delta_params:
        return "unspecified_action"
    parts = [f"{k}:{v:+.4g}" for k, v in sorted(delta_params.items())]
    return ";".join(parts)


def nda_asset_ids(store: Store) -> set[str]:
    """Return all ``asset_id`` values reachable from any ``roots.nda = 1`` root."""
    try:
        rows = store.conn.execute(
            """
            SELECT DISTINCT fa.asset_id
            FROM file_assets fa
            JOIN files f ON f.file_id = fa.file_id
            JOIN roots r ON r.id = f.root_id
            WHERE r.nda = 1
            """
        ).fetchall()
    except Exception:
        return set()
    return {str(row[0]) for row in rows if row and row[0]}


def _extract_template(fields: Mapping[str, Any]) -> str:
    for key in ("template_family", "template", "case", "model", "model_type"):
        val = str(fields.get(key) or "").strip()
        if val:
            return val
    return ""


def _extract_symptoms_from_fields(fields: Mapping[str, Any]) -> list[str]:
    out: list[str] = []
    for raw_key in ("symptom_code", "symptom"):
        val = fields.get(raw_key)
        if isinstance(val, str) and val.strip():
            out.append(val.strip().lower())
    for list_key in ("root_cause_rule_ids", "root_causes", "failed_checks"):
        raw = fields.get(list_key)
        if isinstance(raw, (list, tuple)):
            for item in raw:
                if isinstance(item, str) and item.strip():
                    out.append(item.strip().lower())
    audit = fields.get("contract_audit")
    if isinstance(audit, Mapping):
        for list_key in ("root_causes", "failed_checks"):
            raw = audit.get(list_key)
            if isinstance(raw, (list, tuple)):
                for item in raw:
                    if isinstance(item, str) and item.strip():
                        out.append(item.strip().lower())
    return list(dict.fromkeys(out))


def _template_matches(candidate: str, wanted_norm: str) -> bool:
    if not wanted_norm:
        return True
    cand = candidate.strip().lower()
    return bool(cand) and (cand == wanted_norm or wanted_norm in cand or cand in wanted_norm)


def _symptom_matches(symptom_code: str, terms: Sequence[str]) -> bool:
    if not terms:
        return True
    low = symptom_code.strip().lower()
    return any(term in low or low in term for term in terms if term)


def build_causal_remediation_graph(
    store: Store,
    *,
    template: str | None = None,
    symptom: str | None = None,
    include_notes: bool = True,
    max_rows: int = 20000,
) -> dict[str, Any]:
    """Build a deterministic Causal Remediation Graph strictly excluding NDA roots."""
    tpl_norm = str(template or "").strip().lower()
    sym_terms = [
        t.strip().lower()
        for t in str(symptom or "").replace(",", " ").split()
        if t.strip()
    ]
    blocked_ids = nda_asset_ids(store)
    row_cap = max(100, min(int(max_rows), 100000))

    # Map bucket key -> aggregated evidence lists.
    buckets: dict[tuple[str, str, str], dict[str, Any]] = {}

    def _record_event(
        *,
        symptom_code: str,
        template_family: str,
        action_key: str,
        delta_params: Mapping[str, float],
        outcome: str,
        margin_gain_db: float | None,
        asset_id: str,
        receipt_id: str,
        source: str,
    ) -> None:
        sym_clean = symptom_code.strip().lower() or "unspecified_symptom"
        tpl_clean = template_family.strip()
        if not _template_matches(tpl_clean, tpl_norm):
            return
        if not _symptom_matches(sym_clean, sym_terms):
            return
        act_clean = canonical_action_key(delta_params, action_key)
        key = (sym_clean, tpl_clean, act_clean)
        entry = buckets.get(key)
        if entry is None:
            entry = {
                "symptom_code": sym_clean,
                "template": tpl_clean,
                "action_key": act_clean,
                "n_validated": 0,
                "n_refuted": 0,
                "margin_gains_db": [],
                "deltas_by_param": defaultdict(list),
                "source_asset_ids": [],
                "receipt_ids": [],
                "edge_sources": set(),
                "_seen_events": set(),
            }
            buckets[key] = entry
        ev_sig = (source, receipt_id, asset_id, outcome, act_clean)
        if ev_sig in entry["_seen_events"]:
            return
        entry["_seen_events"].add(ev_sig)

        if outcome == "validated":
            entry["n_validated"] += 1
        else:
            entry["n_refuted"] += 1
        if margin_gain_db is not None and math.isfinite(margin_gain_db):
            entry["margin_gains_db"].append(float(margin_gain_db))
        for pk, pv in delta_params.items():
            entry["deltas_by_param"][pk].append(float(pv))
        if asset_id and asset_id not in entry["source_asset_ids"]:
            entry["source_asset_ids"].append(asset_id)
        if receipt_id and receipt_id not in entry["receipt_ids"]:
            entry["receipt_ids"].append(receipt_id)
        entry["edge_sources"].add(source)

    # Load assets once (skipping NDA ids) into a compact lookup for receipt resolution.
    asset_fields: dict[str, tuple[str, str, dict[str, Any]]] = {}
    asset_rows = store.conn.execute(
        "SELECT asset_id, kind, title, fields_json FROM assets ORDER BY created_at DESC LIMIT ?",
        (row_cap,),
    ).fetchall()
    for row in asset_rows:
        aid = str(row["asset_id"])
        if aid in blocked_ids:
            continue
        try:
            fields = json.loads(row["fields_json"] or "{}")
        except (ValueError, TypeError):
            continue
        if not isinstance(fields, dict):
            continue
        kind = str(row["kind"] or "")
        title = str(row["title"] or "")
        asset_fields[aid] = (kind, title, fields)

        # 1) Direct causal_receipt payloads (single dict or list).
        raw_cr = fields.get("causal_receipt")
        receipts: list[Mapping[str, Any]] = []
        if isinstance(raw_cr, Mapping):
            receipts = [raw_cr]
        elif isinstance(raw_cr, list):
            receipts = [item for item in raw_cr if isinstance(item, Mapping)]
        if include_notes and kind in ("note", "finding", "lesson"):
            rem = fields.get("remediation")
            if isinstance(rem, Mapping):
                receipts.append(rem)

        tpl_default = _extract_template(fields)
        for idx, rec in enumerate(receipts):
            outcome = _normalize_outcome(rec.get("outcome") or rec.get("status"))
            if outcome is None:
                continue
            delta = _numeric_dict(rec.get("delta_params"))
            m_before = _finite_float(rec.get("margin_before_db"))
            m_after = _finite_float(rec.get("margin_after_db"))
            m_gain = _finite_float(rec.get("margin_gain_db"))
            if m_gain is None and m_before is not None and m_after is not None:
                m_gain = m_after - m_before
            sym_list = _extract_symptoms_from_fields(rec) or _extract_symptoms_from_fields(fields)
            if not sym_list:
                sym_list = ["unspecified_symptom"]
            tpl_rec = _extract_template(rec) or tpl_default
            rid = str(rec.get("receipt_id") or f"{aid}:cr:{idx}")
            explicit_key = rec.get("action_key") if isinstance(rec.get("action_key"), str) else None
            src_tag = "note_remediation" if kind in ("note", "finding", "lesson") else "causal_receipt"
            for sym_code in sym_list:
                _record_event(
                    symptom_code=sym_code,
                    template_family=tpl_rec,
                    action_key=explicit_key or "",
                    delta_params=delta,
                    outcome=outcome,
                    margin_gain_db=m_gain,
                    asset_id=aid,
                    receipt_id=rid,
                    source=src_tag,
                )

    # 2) outcome_receipts table linking source_asset_id -> target_asset_id.
    try:
        rec_rows = store.conn.execute(
            """
            SELECT receipt_id, source_asset_id, target_asset_id, outcome, run_id, notes
            FROM outcome_receipts
            ORDER BY created_at DESC
            LIMIT ?
            """,
            (row_cap,),
        ).fetchall()
    except Exception:
        rec_rows = []

    for row in rec_rows:
        rid = str(row["receipt_id"] or "")
        src_id = str(row["source_asset_id"] or "")
        dst_id = str(row["target_asset_id"] or "")
        if src_id in blocked_ids or dst_id in blocked_ids:
            continue
        outcome = _normalize_outcome(row["outcome"])
        if outcome is None:
            continue
        src_info = asset_fields.get(src_id)
        dst_info = asset_fields.get(dst_id)
        src_fields = src_info[2] if src_info is not None else {}
        dst_fields = dst_info[2] if dst_info is not None else {}
        # Derive delta_params from source -> target numeric params if not stored explicitly.
        src_params = _numeric_dict(src_fields.get("params"))
        dst_params = _numeric_dict(dst_fields.get("params"))
        delta: dict[str, float] = {}
        if src_params and dst_params:
            for k in sorted(set(src_params) & set(dst_params)):
                diff = dst_params[k] - src_params[k]
                if abs(diff) > 1e-12:
                    delta[k] = round(diff, 6)
        # Check optional JSON payload embedded in notes? Only accept clean JSON dicts.
        notes_raw = str(row["notes"] or "").strip()
        explicit_key = ""
        note_syms: list[str] = []
        m_gain: float | None = None
        parsed_note_map: Mapping[str, Any] = {}
        if notes_raw.startswith("{"):
            try:
                parsed_note = json.loads(notes_raw)
            except (ValueError, TypeError):
                parsed_note = None
            if isinstance(parsed_note, Mapping):
                parsed_note_map = parsed_note
                if not delta:
                    delta = _numeric_dict(parsed_note.get("delta_params"))
                if isinstance(parsed_note.get("action_key"), str):
                    explicit_key = parsed_note["action_key"]
                note_syms = _extract_symptoms_from_fields(parsed_note)
                m_gain = _finite_float(parsed_note.get("margin_gain_db"))
                if m_gain is None:
                    mb = _finite_float(parsed_note.get("margin_before_db"))
                    ma = _finite_float(parsed_note.get("margin_after_db"))
                    if mb is not None and ma is not None:
                        m_gain = ma - mb
        sym_list = note_syms or _extract_symptoms_from_fields(src_fields) or _extract_symptoms_from_fields(dst_fields)
        if not sym_list and notes_raw and not notes_raw.startswith("{"):
            sym_list = [notes_raw.lower()]
        if not sym_list:
            sym_list = ["unspecified_symptom"]
        tpl_rec = _extract_template(dst_fields) or _extract_template(src_fields) or _extract_template(parsed_note_map)
        if m_gain is None:
            s_m = _finite_float(src_fields.get("s11_max_db"))
            d_m = _finite_float(dst_fields.get("s11_max_db"))
            if s_m is not None and d_m is not None:
                m_gain = s_m - d_m  # lower S11_max_db is positive gain
        for sym_code in sym_list:
            _record_event(
                symptom_code=sym_code,
                template_family=tpl_rec,
                action_key=explicit_key,
                delta_params=delta,
                outcome=outcome,
                margin_gain_db=m_gain,
                asset_id=src_id or dst_id,
                receipt_id=rid,
                source="outcome_receipt",
            )

    edges: list[dict[str, Any]] = []
    for entry in buckets.values():
        nv = int(entry["n_validated"])
        nr = int(entry["n_refuted"])
        nt = nv + nr
        lcb = wilson_lcb(nv, nt)
        gains = entry["margin_gains_db"]
        med_gain = round(float(median(gains)), 4) if gains else None
        agg_deltas = {
            pk: round(float(median(vals)), 6)
            for pk, vals in sorted(entry["deltas_by_param"].items())
        }
        edges.append({
            "symptom_code": entry["symptom_code"],
            "template": entry["template"],
            "action_key": entry["action_key"],
            "delta_params": agg_deltas,
            "n_validated": nv,
            "n_refuted": nr,
            "n_total": nt,
            "success_rate": round(nv / nt, 6) if nt > 0 else 0.0,
            "wilson_lcb": lcb,
            "median_margin_gain_db": med_gain,
            "source_asset_ids": entry["source_asset_ids"][:20],
            "receipt_ids": entry["receipt_ids"][:20],
            "edge_sources": sorted(entry["edge_sources"]),
        })

    edges.sort(
        key=lambda e: (
            -float(e["wilson_lcb"]),
            -int(e["n_validated"]),
            int(e["n_refuted"]),
            -(float(e["median_margin_gain_db"]) if e["median_margin_gain_db"] is not None else -1e9),
            str(e["symptom_code"]),
            str(e["action_key"]),
        )
    )
    return {
        "schema": SCHEMA_VERSION,
        "template_filter": tpl_norm,
        "symptom_filter": sym_terms,
        "n_edges": len(edges),
        "n_nda_excluded_assets": len(blocked_ids),
        "edges": edges,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }


def evaluate_adjoint_alignment(
    delta_params: Mapping[str, float],
    calibrated_jacobian: Mapping[str, Any] | None,
    *,
    metric_directions: Mapping[str, str] | None = None,
) -> tuple[bool | None, float]:
    """Check whether ``delta_params`` moves along the improving direction of a Jacobian.

    Returns ``(aligned, score_adjustment)`` where ``score_adjustment`` is
    ``+0.15`` on net agreement, ``-0.15`` on net conflict, or ``0.0`` when
    no overlapping sensitivity entries exist.
    """
    if not delta_params or not isinstance(calibrated_jacobian, Mapping):
        return None, 0.0
    entries = calibrated_jacobian.get("entries")
    if not isinstance(entries, Sequence):
        return None, 0.0
    dirs = dict(_METRIC_DIRECTIONS)
    if metric_directions:
        for k, v in metric_directions.items():
            dirs[str(k)] = str(v).strip().lower()

    agree = 0
    conflict = 0
    for item in entries:
        if not isinstance(item, Mapping):
            continue
        param = str(item.get("param") or "")
        if param not in delta_params:
            continue
        dp = float(delta_params[param])
        if abs(dp) <= 1e-12:
            continue
        metric = str(item.get("metric") or "")
        slope = _finite_float(item.get("calibrated_slope"))
        if slope is None:
            slope = _finite_float(item.get("adjoint_slope"))
        if slope is None:
            slope = _finite_float(item.get("median_slope"))
        if slope is None or abs(slope) <= 1e-12:
            continue
        direction = dirs.get(metric, "min")
        delta_metric = slope * dp
        improved = delta_metric < 0.0 if direction == "min" else delta_metric > 0.0
        if improved:
            agree += 1
        else:
            conflict += 1

    if agree == 0 and conflict == 0:
        return None, 0.0
    if agree > conflict:
        return True, 0.15
    if conflict > agree:
        return False, -0.15
    return None, 0.0


def rank_remediations_for_symptom(
    store: Store,
    *,
    symptoms: Sequence[str],
    template: str | None = None,
    ppr_scores: Mapping[str, float] | None = None,
    manifold_scores: Mapping[str, float] | None = None,
    calibrated_jacobian: Mapping[str, Any] | None = None,
    metric_directions: Mapping[str, str] | None = None,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """Fuse Causal Remediation Graph Wilson LCB, PPR, manifold similarity, and adjoint sign."""
    sym_query = " ".join(s for s in symptoms if isinstance(s, str) and s.strip())
    graph_rep = build_causal_remediation_graph(store, template=template, symptom=sym_query or None)
    edges = graph_rep["edges"]
    if not edges and sym_query:
        # Fallback to template-scoped edges if exact symptom tokens didn't match.
        edges = build_causal_remediation_graph(store, template=template)["edges"]

    ppr_map = dict(ppr_scores or {})
    max_ppr = max((float(v) for v in ppr_map.values() if math.isfinite(float(v)) and float(v) > 0.0), default=0.0)
    man_map = dict(manifold_scores or {})

    ranked: list[dict[str, Any]] = []
    for edge in edges:
        aids = edge.get("source_asset_ids") or []
        raw_ppr = max((float(ppr_map.get(aid, 0.0)) for aid in aids), default=0.0)
        norm_ppr = (raw_ppr / max_ppr) if max_ppr > 0.0 else 0.0
        man_sim = max((float(man_map.get(aid, 0.0)) for aid in aids), default=0.0)
        aligned, adj_boost = evaluate_adjoint_alignment(
            edge.get("delta_params") or {},
            calibrated_jacobian,
            metric_directions=metric_directions,
        )
        lcb = float(edge["wilson_lcb"])
        composite = round(0.65 * lcb + 0.20 * norm_ppr + 0.15 * man_sim + adj_boost, 6)
        ranked.append({
            **edge,
            "ppr_score": round(norm_ppr, 6),
            "manifold_sim": round(man_sim, 6),
            "adjoint_aligned": aligned,
            "adjoint_adjustment": adj_boost,
            "composite_score": composite,
            "derived": True,
            "not_a_solver_result": True,
            "is_health_verdict": False,
        })

    ranked.sort(
        key=lambda r: (
            -float(r["composite_score"]),
            -float(r["wilson_lcb"]),
            -int(r["n_validated"]),
            int(r["n_refuted"]),
            str(r["action_key"]),
        )
    )
    return ranked[: max(1, min(int(limit), 50))]


__all__ = [
    "SCHEMA_VERSION",
    "WILSON_Z_95",
    "build_causal_remediation_graph",
    "canonical_action_key",
    "evaluate_adjoint_alignment",
    "nda_asset_ids",
    "rank_remediations_for_symptom",
    "wilson_lcb",
]
