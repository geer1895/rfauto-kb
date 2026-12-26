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

import hashlib
import json
import math
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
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
    """Return all ``asset_id`` values reachable from any ``roots.nda = 1`` root.

    Fails closed: database/schema errors propagate instead of silently returning
    an empty set and disabling NDA isolation.
    """
    rows = store.conn.execute(
        """
        SELECT DISTINCT fa.asset_id
        FROM file_assets fa
        JOIN files f ON f.file_id = fa.file_id
        JOIN roots r ON r.id = f.root_id
        WHERE r.nda = 1
        """
    ).fetchall()
    return {str(row[0]) for row in rows if row and row[0]}


def nda_file_ids(store: Store) -> set[str]:
    """Return all ``file_id`` values belonging to any ``roots.nda = 1`` root (fail-closed)."""
    rows = store.conn.execute(
        """
        SELECT DISTINCT f.file_id
        FROM files f
        JOIN roots r ON r.id = f.root_id
        WHERE r.nda = 1
        """
    ).fetchall()
    return {str(row[0]) for row in rows if row and row[0]}


def nda_note_ids(store: Store, nda_blocked: set[str] | None = None) -> set[str]:
    """Return all ``note_id`` values whose evidence references any NDA asset (fail-closed)."""
    blocked = nda_asset_ids(store) if nda_blocked is None else nda_blocked
    if not blocked:
        return set()
    if not _table_exists(store, "design_note_evidence"):
        return set()
    out: set[str] = set()
    ids = sorted(blocked)
    for start in range(0, len(ids), 400):
        chunk = ids[start : start + 400]
        marks = ",".join("?" * len(chunk))
        rows = store.conn.execute(
            f"SELECT DISTINCT note_id FROM design_note_evidence WHERE asset_id IN ({marks})",
            chunk,
        ).fetchall()
        for row in rows:
            if row and row[0]:
                out.add(str(row[0]))
    return out


def nda_root_names(store: Store) -> set[str]:
    """Return all root names marked ``nda = 1`` (fail-closed)."""
    rows = store.conn.execute("SELECT name FROM roots WHERE nda = 1").fetchall()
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


def _causal_edge_id(symptom_code: str, template_family: str, action_key: str) -> str:
    digest = hashlib.sha256(
        f"{symptom_code.strip().lower()}\x00{template_family.strip()}\x00{action_key.strip().lower()}".encode()
    ).hexdigest()
    return f"ce_{digest[:20]}"


def _table_exists(store: Store, name: str) -> bool:
    try:
        row = store.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (name,),
        ).fetchone()
    except Exception:
        return False
    return row is not None


def _aggregate_causal_edges_unbounded(
    store: Store,
    *,
    template: str | None = None,
    symptom: str | None = None,
    include_notes: bool = True,
    page_size: int = 1000,
) -> tuple[list[dict[str, Any]], set[str], int, int]:
    """Aggregate causal remediation edges across ALL rows using rowid pagination (zero LIMIT 20000 cap)."""
    tpl_norm = str(template or "").strip().lower()
    sym_terms = [
        t.strip().lower()
        for t in str(symptom or "").replace(",", " ").split()
        if t.strip()
    ]
    blocked_ids = nda_asset_ids(store)
    batch = max(1, min(int(page_size), 5000))

    buckets: dict[tuple[str, str, str], dict[str, Any]] = {}
    n_assets_scanned = 0
    n_receipts_scanned = 0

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
        if asset_id and asset_id not in blocked_ids and asset_id not in entry["source_asset_ids"]:
            entry["source_asset_ids"].append(asset_id)
        if receipt_id and receipt_id not in entry["receipt_ids"]:
            entry["receipt_ids"].append(receipt_id)
        entry["edge_sources"].add(source)

    # 1) Keyset-paginated scan of ALL non-NDA assets.
    asset_fields: dict[str, tuple[str, str, dict[str, Any]]] = {}
    last_asset_rowid = 0
    while True:
        asset_rows = store.conn.execute(
            "SELECT rowid, asset_id, kind, title, fields_json FROM assets "
            "WHERE rowid > ? ORDER BY rowid ASC LIMIT ?",
            (last_asset_rowid, batch),
        ).fetchall()
        if not asset_rows:
            break
        last_asset_rowid = int(asset_rows[-1]["rowid"])
        for row in asset_rows:
            n_assets_scanned += 1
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

    # 2) Keyset-paginated scan of ALL outcome_receipts rows.
    if _table_exists(store, "outcome_receipts"):
        last_rec_rowid = 0
        while True:
            try:
                rec_rows = store.conn.execute(
                    """
                    SELECT rowid, receipt_id, source_asset_id, target_asset_id, outcome, run_id, notes
                    FROM outcome_receipts
                    WHERE rowid > ?
                    ORDER BY rowid ASC
                    LIMIT ?
                    """,
                    (last_rec_rowid, batch),
                ).fetchall()
            except Exception:
                break
            if not rec_rows:
                break
            last_rec_rowid = int(rec_rows[-1]["rowid"])
            for row in rec_rows:
                n_receipts_scanned += 1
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
                src_params = _numeric_dict(src_fields.get("params"))
                dst_params = _numeric_dict(dst_fields.get("params"))
                delta: dict[str, float] = {}
                if src_params and dst_params:
                    for k in sorted(set(src_params) & set(dst_params)):
                        diff = dst_params[k] - src_params[k]
                        if abs(diff) > 1e-12:
                            delta[k] = round(diff, 6)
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
                sym_list = (
                    note_syms
                    or _extract_symptoms_from_fields(src_fields)
                    or _extract_symptoms_from_fields(dst_fields)
                )
                if not sym_list and notes_raw and not notes_raw.startswith("{"):
                    sym_list = [notes_raw.lower()]
                if not sym_list:
                    sym_list = ["unspecified_symptom"]
                tpl_rec = (
                    _extract_template(dst_fields)
                    or _extract_template(src_fields)
                    or _extract_template(parsed_note_map)
                )
                if m_gain is None:
                    s_m = _finite_float(src_fields.get("s11_max_db"))
                    d_m = _finite_float(dst_fields.get("s11_max_db"))
                    if s_m is not None and d_m is not None:
                        m_gain = s_m - d_m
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
            "edge_id": _causal_edge_id(entry["symptom_code"], entry["template"], entry["action_key"]),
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
            "source_asset_ids": [aid for aid in entry["source_asset_ids"] if aid not in blocked_ids][:20],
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
    return edges, blocked_ids, n_assets_scanned, n_receipts_scanned


def rebuild_causal_remediation_edges(
    store: Store,
    *,
    page_size: int = 1000,
    include_notes: bool = True,
) -> dict[str, Any]:
    """Rebuild materialized ``causal_remediation_edges`` with zero ``LIMIT 20000`` truncation."""
    if not _table_exists(store, "causal_remediation_edges"):
        return {
            "ok": False,
            "reason": "missing_causal_remediation_edges_table",
            "n_edges": 0,
            "n_assets_scanned": 0,
            "n_receipts_scanned": 0,
            "n_nda_excluded_assets": 0,
            "derived": True,
            "not_a_solver_result": True,
            "is_health_verdict": False,
        }
    edges, blocked_ids, n_assets, n_receipts = _aggregate_causal_edges_unbounded(
        store,
        template=None,
        symptom=None,
        include_notes=include_notes,
        page_size=page_size,
    )
    now = datetime.now(UTC).isoformat(timespec="seconds")
    store.conn.execute("DELETE FROM causal_remediation_edges")
    store.conn.executemany(
        """
        INSERT OR REPLACE INTO causal_remediation_edges (
            edge_id, symptom_code, template_family, action_key, delta_params_json,
            n_validated, n_refuted, n_total, wilson_lcb, median_margin_gain_db,
            source_asset_ids_json, receipt_ids_json, edge_sources_json, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                str(e["edge_id"]),
                str(e["symptom_code"]),
                str(e["template"]),
                str(e["action_key"]),
                json.dumps(e["delta_params"], ensure_ascii=False),
                int(e["n_validated"]),
                int(e["n_refuted"]),
                int(e["n_total"]),
                float(e["wilson_lcb"]),
                e["median_margin_gain_db"],
                json.dumps(e["source_asset_ids"], ensure_ascii=False),
                json.dumps(e["receipt_ids"], ensure_ascii=False),
                json.dumps(e["edge_sources"], ensure_ascii=False),
                now,
            )
            for e in edges
        ],
    )
    store.conn.commit()
    return {
        "ok": True,
        "n_edges": len(edges),
        "n_assets_scanned": n_assets,
        "n_receipts_scanned": n_receipts,
        "n_nda_excluded_assets": len(blocked_ids),
        "truncated": False,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }


def _read_materialized_edges(
    store: Store,
    *,
    tpl_norm: str,
    sym_terms: Sequence[str],
    blocked_ids: set[str],
) -> list[dict[str, Any]] | None:
    """Read edges from materialized ``causal_remediation_edges`` if populated; else return ``None``."""
    if not _table_exists(store, "causal_remediation_edges"):
        return None
    count_row = store.conn.execute("SELECT COUNT(*) FROM causal_remediation_edges").fetchone()
    if not count_row or int(count_row[0]) == 0:
        return None
    rows = store.conn.execute(
        """
        SELECT edge_id, symptom_code, template_family, action_key, delta_params_json,
               n_validated, n_refuted, n_total, wilson_lcb, median_margin_gain_db,
               source_asset_ids_json, receipt_ids_json, edge_sources_json
        FROM causal_remediation_edges
        ORDER BY wilson_lcb DESC, n_validated DESC, n_refuted ASC, symptom_code ASC, action_key ASC
        """
    ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        sym_code = str(row["symptom_code"] or "")
        tpl_val = str(row["template_family"] or "")
        if not _template_matches(tpl_val, tpl_norm):
            continue
        if not _symptom_matches(sym_code, sym_terms):
            continue
        # Fail-closed defense-in-depth: skip ANY edge tainted by any NDA-blocked source asset.
        try:
            raw_source_ids = json.loads(row["source_asset_ids_json"] or "[]")
        except (ValueError, TypeError):
            raw_source_ids = []
        if not isinstance(raw_source_ids, list):
            raw_source_ids = []
        if any(str(aid) in blocked_ids for aid in raw_source_ids):
            continue
        source_ids = [str(aid) for aid in raw_source_ids]
        nv = int(row["n_validated"] or 0)
        nr = int(row["n_refuted"] or 0)
        nt = int(row["n_total"] or (nv + nr))
        try:
            delta_params = json.loads(row["delta_params_json"] or "{}")
        except (ValueError, TypeError):
            delta_params = {}
        try:
            receipt_ids = json.loads(row["receipt_ids_json"] or "[]")
        except (ValueError, TypeError):
            receipt_ids = []
        try:
            edge_sources = json.loads(row["edge_sources_json"] or "[]")
        except (ValueError, TypeError):
            edge_sources = []
        out.append({
            "edge_id": str(row["edge_id"]),
            "symptom_code": sym_code,
            "template": tpl_val,
            "action_key": str(row["action_key"]),
            "delta_params": delta_params if isinstance(delta_params, dict) else {},
            "n_validated": nv,
            "n_refuted": nr,
            "n_total": nt,
            "success_rate": round(nv / nt, 6) if nt > 0 else 0.0,
            "wilson_lcb": float(row["wilson_lcb"] or 0.0),
            "median_margin_gain_db": row["median_margin_gain_db"],
            "source_asset_ids": source_ids[:20],
            "receipt_ids": receipt_ids[:20] if isinstance(receipt_ids, list) else [],
            "edge_sources": edge_sources if isinstance(edge_sources, list) else [],
        })
    return out


def build_causal_remediation_graph(
    store: Store,
    *,
    template: str | None = None,
    symptom: str | None = None,
    include_notes: bool = True,
    max_rows: int | None = None,
    use_materialized: bool = True,
    page_size: int = 1000,
) -> dict[str, Any]:
    """Build a deterministic Causal Remediation Graph strictly excluding NDA roots.

    Reads directly from Schema v14 materialized ``causal_remediation_edges`` when
    populated; otherwise falls back seamlessly to unbounded keyset-paginated
    aggregation (eliminating the legacy ``LIMIT 20000`` silent truncation).
    """
    _ = max_rows  # Kept for signature backward compatibility; never silently truncates.
    tpl_norm = str(template or "").strip().lower()
    sym_terms = [
        t.strip().lower()
        for t in str(symptom or "").replace(",", " ").split()
        if t.strip()
    ]
    blocked_ids = nda_asset_ids(store)
    materialized_edges: list[dict[str, Any]] | None = None
    if use_materialized and include_notes:
        materialized_edges = _read_materialized_edges(
            store, tpl_norm=tpl_norm, sym_terms=sym_terms, blocked_ids=blocked_ids
        )
    if materialized_edges is not None:
        edges = materialized_edges
        source_mode = "materialized"
    else:
        edges, blocked_ids, _n_assets, _n_receipts = _aggregate_causal_edges_unbounded(
            store,
            template=template,
            symptom=symptom,
            include_notes=include_notes,
            page_size=page_size,
        )
        source_mode = "paginated_live"

    return {
        "schema": SCHEMA_VERSION,
        "template_filter": tpl_norm,
        "symptom_filter": sym_terms,
        "n_edges": len(edges),
        "n_nda_excluded_assets": len(blocked_ids),
        "source": source_mode,
        "materialized": source_mode == "materialized",
        "truncated": False,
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


_BOARD_KINDS = frozenset({"board", "layout", "pcb", "verified_design", "design_run", "project", "assembly"})


def component_lineage(
    store: Store,
    query: str,
    *,
    max_hops: int = 4,
    direction: str = "both",
    max_nodes: int = 60,
) -> dict[str, Any]:
    """Trace component-to-board provenance lineage across ``asset_edges`` (NDA-safe).

    Accepts either an exact ``asset_id`` or a component/part name substring.
    NDA-restricted assets (and notes backed by NDA evidence) are hard-excluded
    before and during traversal.
    """
    from collections import deque

    target = str(query or "").strip()
    if not target:
        raise ValueError("component lineage query must be non-empty")
    dir_norm = str(direction or "both").strip().lower()
    if dir_norm not in ("out", "in", "both"):
        raise ValueError(f"unsupported direction {direction!r} (expected 'out', 'in', or 'both')")
    hops_cap = max(1, min(int(max_hops), 8))
    node_cap = max(1, min(int(max_nodes), 200))

    blocked_ids = nda_asset_ids(store)
    n_nda_excluded = 0
    seeds: list[str] = []

    if target in blocked_ids:
        n_nda_excluded += 1
    else:
        exact = store.conn.execute(
            "SELECT asset_id FROM assets WHERE asset_id = ?", (target,)
        ).fetchone()
        if exact is not None:
            seeds.append(str(exact["asset_id"]))
        else:
            like = f"%{target}%"
            rows = store.conn.execute(
                "SELECT asset_id FROM assets "
                "WHERE title LIKE ? OR fields_json LIKE ? "
                "ORDER BY asset_id ASC LIMIT 25",
                (like, like),
            ).fetchall()
            for r in rows:
                aid = str(r["asset_id"])
                if aid in blocked_ids:
                    n_nda_excluded += 1
                    continue
                if aid not in seeds:
                    seeds.append(aid)
                    if len(seeds) >= 10:
                        break

    def _note_is_nda(note_id: str) -> bool:
        if not _table_exists(store, "design_note_evidence"):
            return False
        ev_rows = store.conn.execute(
            "SELECT asset_id FROM design_note_evidence WHERE note_id = ?", (note_id,)
        ).fetchall()
        return any(str(r[0]) in blocked_ids for r in ev_rows)

    def _node_record(node_id: str, hop: int, path: list[dict[str, str]]) -> dict[str, Any] | None:
        if node_id.startswith("note:"):
            nid = node_id[5:]
            if _note_is_nda(nid):
                return None
            if not _table_exists(store, "design_notes"):
                return None
            nrow = store.conn.execute(
                "SELECT note_id, claim, status FROM design_notes WHERE note_id = ?", (nid,)
            ).fetchone()
            if nrow is None:
                return None
            return {
                "id": node_id,
                "kind": "design_note",
                "title": str(nrow["claim"] or "")[:160],
                "status": str(nrow["status"] or ""),
                "hop": hop,
                "path": path,
            }
        arow = store.conn.execute(
            "SELECT asset_id, kind, title, fields_json FROM assets WHERE asset_id = ?",
            (node_id,),
        ).fetchone()
        if arow is None:
            return None
        try:
            fmap = json.loads(arow["fields_json"] or "{}")
        except (ValueError, TypeError):
            fmap = {}
        if not isinstance(fmap, dict):
            fmap = {}
        return {
            "id": str(arow["asset_id"]),
            "kind": str(arow["kind"] or ""),
            "title": str(arow["title"] or ""),
            "template_family": fmap.get("template_family") or fmap.get("template"),
            "run_id": fmap.get("run_id"),
            "substrate": fmap.get("substrate"),
            "hop": hop,
            "path": path,
        }

    visited: set[str] = set()
    nodes: list[dict[str, Any]] = []
    edges: list[dict[str, str]] = []
    seen_edges: set[tuple[str, str, str]] = set()
    queue: deque[tuple[str, int, list[dict[str, str]]]] = deque()

    for seed in seeds:
        if seed in visited or len(nodes) >= node_cap:
            continue
        rec = _node_record(seed, 0, [])
        if rec is None:
            continue
        visited.add(seed)
        nodes.append(rec)
        queue.append((seed, 0, []))

    has_edges = _table_exists(store, "asset_edges")
    while queue and has_edges and len(nodes) < node_cap:
        cur, depth, path = queue.popleft()
        if depth >= hops_cap:
            continue
        neighbors: list[tuple[str, str, str, str]] = []
        if dir_norm in ("out", "both"):
            for r in store.conn.execute(
                "SELECT dst_id, rel FROM asset_edges WHERE src_id = ? LIMIT 64", (cur,)
            ).fetchall():
                neighbors.append((cur, str(r["dst_id"]), str(r["rel"]), str(r["dst_id"])))
        if dir_norm in ("in", "both"):
            for r in store.conn.execute(
                "SELECT src_id, rel FROM asset_edges WHERE dst_id = ? LIMIT 64", (cur,)
            ).fetchall():
                neighbors.append((str(r["src_id"]), cur, str(r["rel"]), str(r["src_id"])))
        for src_id, dst_id, rel, nxt in neighbors:
            if nxt in blocked_ids:
                n_nda_excluded += 1
                continue
            if nxt.startswith("note:") and _note_is_nda(nxt[5:]):
                n_nda_excluded += 1
                continue
            ekey = (src_id, dst_id, rel)
            if ekey not in seen_edges:
                seen_edges.add(ekey)
                edges.append({"src_id": src_id, "dst_id": dst_id, "rel": rel})
            if nxt in visited or len(nodes) >= node_cap:
                continue
            next_path = [*path, {"id": nxt, "rel": rel}]
            rec = _node_record(nxt, depth + 1, next_path)
            if rec is None:
                continue
            visited.add(nxt)
            nodes.append(rec)
            queue.append((nxt, depth + 1, next_path))

    # Drop any dangling edges whose endpoint was excluded or not recorded.
    kept_edges = [e for e in edges if e["src_id"] in visited and e["dst_id"] in visited]
    boards = [n for n in nodes if n["kind"] in _BOARD_KINDS]
    return {
        "query": target,
        "direction": dir_norm,
        "max_hops": hops_cap,
        "seeds": seeds,
        "nodes": nodes,
        "edges": kept_edges,
        "boards": boards,
        "n_nda_excluded": n_nda_excluded,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }


__all__ = [
    "SCHEMA_VERSION",
    "WILSON_Z_95",
    "build_causal_remediation_graph",
    "canonical_action_key",
    "component_lineage",
    "evaluate_adjoint_alignment",
    "nda_asset_ids",
    "rank_remediations_for_symptom",
    "rebuild_causal_remediation_edges",
    "wilson_lcb",
]
