"""Offline verified RF design trajectory exporter for SFT and DPO JSONL datasets.

Pure standard library (zero optional dependencies). Hard-excludes every asset
linked to any root with ``roots.nda = 1``, classifies verification status via
``contract_bridge.is_contract_verified``, ``promotions``, ``reviews``,
``design_notes``, and ``outcome_receipts``, and enforces the mandatory
``security.clean_and_scan`` sanitization firewall before committing output
atomically. Every emitted record carries ``derived=True`` and
``not_a_solver_result=True``.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import secrets
from collections import Counter
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .contract_bridge import is_contract_verified
from .security import clean_and_scan, patterns_run
from .store import Store

_SUPPORTED_FORMATS = frozenset({"sft", "dpo", "grpo", "rlvr", "step_prm", "prm_dpo"})
_CANDIDATE_KINDS = (
    "verified_design",
    "design_point",
    "eval_point",
    "design_run",
    "design",
)
_SYSTEM_PROMPT = (
    "You are an RF/microwave design assistant grounded strictly in recorded, "
    "verified library entries. Report only recorded parameters, metrics, and "
    "evidence citations. Never fabricate solver results."
)
_FAILURE_MODE_ORDER = (
    "passivity_violation",
    "spec_miss",
    "refuted_note",
    "worse_margin",
)
_PASSIVITY_KEYWORDS = (
    "passiv",
    "non_passive",
    "non-passive",
    "sigma_max",
    "singular_value",
    "sv_max",
    "energy_gain",
    "energy_violation",
    "gain_gt_1",
    "gt_unity",
)
_SPEC_MISS_KEYWORDS = (
    "spec",
    "mask",
    "margin",
    "band",
    "s11",
    "s21",
    "return_loss",
    "insertion_loss",
    "isolation",
    "ripple",
    "bandwidth",
    "fbw",
    "vswr",
    "mismatch",
    "miss",
    "fail",
)


class TrajectoryExportRefused(RuntimeError):
    """Raised when the sanitization firewall finds residual sensitive patterns."""


def _is_finite_number(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _safe_json_loads(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


def _format_refusal_message(findings: list[dict[str, str]]) -> str:
    counts = Counter(str(item.get("pattern") or "unknown") for item in findings)
    detail = ", ".join(f"{name}={counts[name]}" for name in sorted(counts))
    return (
        f"trajectory export refused: {len(findings)} residual finding(s) remain after "
        f"sanitization ({detail}); zero bytes written"
    )


def _table_exists(store: Store, name: str) -> bool:
    row = store.conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (name,),
    ).fetchone()
    return row is not None


def _nda_asset_ids(store: Store) -> set[str]:
    rows = store.conn.execute(
        """
        SELECT DISTINCT fa.asset_id
        FROM file_assets fa
        JOIN files f ON f.file_id = fa.file_id
        JOIN roots r ON r.id = f.root_id
        WHERE r.nda = 1
        """
    ).fetchall()
    return {str(r[0]) for r in rows}


def _load_promotions(store: Store) -> dict[str, str]:
    if not _table_exists(store, "promotions"):
        return {}
    rows = store.conn.execute("SELECT asset_id, note FROM promotions").fetchall()
    return {str(r[0]): str(r[1] or "") for r in rows}


def _load_approved_reviews(store: Store) -> dict[str, list[str]]:
    if not _table_exists(store, "reviews"):
        return {}
    rows = store.conn.execute(
        "SELECT asset_id, content FROM reviews WHERE status = 'approved'"
    ).fetchall()
    out: dict[str, list[str]] = {}
    for aid, content in rows:
        out.setdefault(str(aid), []).append(str(content or "").strip())
    return out


def _load_outcome_receipts(store: Store) -> tuple[set[str], set[str], dict[str, list[str]]]:
    validated: set[str] = set()
    refuted: set[str] = set()
    notes_by_asset: dict[str, list[str]] = {}
    if not _table_exists(store, "outcome_receipts"):
        return validated, refuted, notes_by_asset
    rows = store.conn.execute(
        "SELECT source_asset_id, target_asset_id, outcome, notes FROM outcome_receipts"
    ).fetchall()
    for src, dst, outcome, note in rows:
        out_low = str(outcome or "").strip().lower()
        target_ids = [str(x) for x in (src, dst) if x]
        if out_low == "validated":
            for tid in target_ids:
                validated.add(tid)
                if note:
                    notes_by_asset.setdefault(tid, []).append(str(note).strip())
        elif out_low == "refuted":
            for tid in target_ids:
                refuted.add(tid)
                if note:
                    notes_by_asset.setdefault(tid, []).append(str(note).strip())
    return validated, refuted, notes_by_asset


def _load_approved_notes(
    store: Store,
    nda_ids: set[str],
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, list[dict[str, Any]]]]:
    by_asset: dict[str, list[dict[str, Any]]] = {}
    by_template: dict[str, list[dict[str, Any]]] = {}
    if not _table_exists(store, "design_notes"):
        return by_asset, by_template
    note_rows = store.conn.execute(
        """
        SELECT note_id, scope_template, scope_band, claim, reason
        FROM design_notes
        WHERE status = 'approved' AND (invalid_at IS NULL OR invalid_at = '')
        ORDER BY updated_at DESC, note_id ASC
        """
    ).fetchall()
    evidence_map: dict[str, list[tuple[str, str]]] = {}
    if _table_exists(store, "design_note_evidence"):
        ev_rows = store.conn.execute(
            "SELECT note_id, asset_id, quote FROM design_note_evidence ORDER BY note_id, ordinal"
        ).fetchall()
        for nid, aid, quote in ev_rows:
            evidence_map.setdefault(str(nid), []).append((str(aid), str(quote or "")))

    for nid, scope_tpl, scope_band, claim, reason in note_rows:
        note_id = str(nid)
        ev_pairs = evidence_map.get(note_id, [])
        if any(aid in nda_ids for aid, _ in ev_pairs):
            continue
        entry = {
            "note_id": note_id,
            "scope_template": str(scope_tpl or "").strip(),
            "scope_band": str(scope_band or "").strip(),
            "claim": str(claim or "").strip(),
            "reason": str(reason or "").strip(),
            "evidence_asset_ids": [aid for aid, _ in ev_pairs if aid],
        }
        for aid, _ in ev_pairs:
            by_asset.setdefault(aid, []).append(entry)
        tpl = entry["scope_template"].lower()
        if tpl:
            by_template.setdefault(tpl, []).append(entry)
    return by_asset, by_template


def _extract_template(fields: Mapping[str, Any], facet: Mapping[str, Any]) -> str:
    for raw in (
        facet.get("template"),
        fields.get("template_family"),
        fields.get("template"),
        fields.get("model"),
        fields.get("family"),
    ):
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return "unknown"


def _extract_metrics(fields: Mapping[str, Any], facet: Mapping[str, Any]) -> dict[str, float]:
    out: dict[str, float] = {}
    raw_metrics = fields.get("metrics")
    if isinstance(raw_metrics, Mapping):
        for k, v in raw_metrics.items():
            num = _is_finite_number(v)
            if num is not None:
                out[str(k)] = num
    for fkey, mkey in (
        ("cost", "cost"),
        ("s11_max_db", "s11_max_db"),
        ("s11_min_db", "s11_min_db"),
        ("s21_min_db", "s21_min_db"),
        ("s21_max_db", "s21_max_db"),
        ("s21_ripple_db", "s21_ripple_db"),
        ("bw_pct", "bw_pct"),
        ("f_min_ghz", "f_min_ghz"),
        ("f_max_ghz", "f_max_ghz"),
    ):
        val = _is_finite_number(facet.get(fkey))
        if val is None:
            val = _is_finite_number(fields.get(fkey))
        if val is not None and mkey not in out:
            out[mkey] = val
    for direct_key in ("s11_db_max_in_band", "s21_db_min_in_band", "isolation_db_max_in_band", "f0_ghz"):
        if direct_key not in out:
            val = _is_finite_number(fields.get(direct_key))
            if val is not None:
                out[direct_key] = val
    return out


def _extract_params(fields: Mapping[str, Any], facet: Mapping[str, Any]) -> dict[str, Any]:
    raw = fields.get("params")
    if isinstance(raw, Mapping) and raw:
        return dict(raw)
    fparams = _safe_json_loads(facet.get("params_json"), {})
    if isinstance(fparams, Mapping) and fparams:
        return dict(fparams)
    return {}


def _extract_band_text(fields: Mapping[str, Any], facet: Mapping[str, Any]) -> str:
    if facet.get("band"):
        return str(facet["band"]).strip()
    band = fields.get("band_ghz") or fields.get("band")
    if isinstance(band, (list, tuple)) and len(band) == 2:
        lo = _is_finite_number(band[0])
        hi = _is_finite_number(band[1])
        if lo is not None and hi is not None:
            return f"{lo:g}-{hi:g} GHz"
    if isinstance(band, str) and band.strip():
        return band.strip()
    f0 = _is_finite_number(fields.get("f0_ghz"))
    if f0 is not None:
        return f"f0={f0:g} GHz"
    fmin = _is_finite_number(facet.get("f_min_ghz"))
    fmax = _is_finite_number(facet.get("f_max_ghz"))
    if fmin is not None and fmax is not None:
        return f"{fmin:g}-{fmax:g} GHz"
    return "unspecified"


def _build_user_prompt(entry: Mapping[str, Any]) -> str:
    lines = [
        f"Template family: {entry['template_family']}",
        f"Target band: {entry['band']}",
    ]
    if entry["substrate"]:
        lines.append(f"Substrate: {entry['substrate']}")
    if entry["solver"]:
        tier = f" ({entry['fidelity_tier']})" if entry["fidelity_tier"] else ""
        lines.append(f"Solver context: {entry['solver']}{tier}")
    lines.append(
        "Provide a recorded, cited parameter configuration and observed metrics "
        "matching this RF design specification."
    )
    return "\n".join(lines)


def _build_assistant_content(
    entry: Mapping[str, Any],
    *,
    notes: list[dict[str, Any]],
    include_notes: bool,
    status_label: str = "verified",
) -> str:
    parts: list[str] = [
        f"Status: {status_label} (basis: {', '.join(entry['verification_basis']) or 'none'})",
        f"Title: {entry['title']}",
    ]
    if entry["params"]:
        parts.append(f"Parameters: {json.dumps(entry['params'], ensure_ascii=False, sort_keys=True)}")
    if entry["metrics"]:
        parts.append(f"Recorded metrics: {json.dumps(entry['metrics'], ensure_ascii=False, sort_keys=True)}")
    if entry["review_texts"]:
        parts.append("Approved review notes: " + "; ".join(entry["review_texts"][:3]))
    if entry["promotion_note"]:
        parts.append(f"Promotion note: {entry['promotion_note']}")
    if entry["receipt_notes"]:
        parts.append("Receipt notes: " + "; ".join(entry["receipt_notes"][:3]))
    if include_notes and notes:
        seen_claims: set[str] = set()
        note_lines: list[str] = []
        for n in notes:
            claim = n["claim"]
            if claim and claim not in seen_claims:
                seen_claims.add(claim)
                note_lines.append(f"- [note:{n['note_id']}] {claim}")
            if len(note_lines) >= 5:
                break
        if note_lines:
            parts.append("Design notes:\n" + "\n".join(note_lines))
    citations = ", ".join(entry["source_asset_ids"])
    parts.append(f"Citations: [{citations}]")
    parts.append("Note: derived export from recorded library entries; not a solver result.")
    return "\n".join(parts)


def _margin_delta(
    chosen: Mapping[str, Any],
    rejected: Mapping[str, Any],
) -> tuple[float | None, str | None]:
    """Return ``(delta, metric_name)`` where positive delta means ``chosen`` beats ``rejected``."""
    cm = chosen["metrics"]
    rm = rejected["metrics"]
    # Lower-is-better metrics.
    for key in ("cost", "s11_max_db", "s11_db_max_in_band", "s11_min_db"):
        if key in cm and key in rm:
            return round(rm[key] - cm[key], 6), key
    # Higher-is-better metrics.
    for key in ("s21_min_db", "s21_db_min_in_band"):
        if key in cm and key in rm:
            return round(cm[key] - rm[key], 6), key
    return None, None


def _canonicalize_value(val: Any) -> Any:
    if isinstance(val, bool) or val is None or isinstance(val, str):
        return val
    if isinstance(val, (int, float)):
        num = _is_finite_number(val)
        if num is None:
            return None
        rounded = round(num, 12)
        return 0.0 if rounded == 0.0 else rounded
    if isinstance(val, Mapping):
        return {str(k): _canonicalize_value(v) for k, v in sorted(val.items(), key=lambda item: str(item[0]))}
    if isinstance(val, (list, tuple)):
        return [_canonicalize_value(v) for v in val]
    return str(val)


def _content_fingerprint(entry: Mapping[str, Any]) -> str:
    """Compute a deterministic SHA-256 fingerprint over canonical evaluation content."""
    payload: dict[str, Any] = {
        "template_family": str(entry["template_family"]).strip().lower(),
        "band": str(entry["band"]).strip().lower(),
        "substrate": str(entry["substrate"]).strip().lower(),
        "params": _canonicalize_value(entry["params"]),
        "metrics": _canonicalize_value(entry["metrics"]),
    }
    if not entry["params"] and not entry["metrics"]:
        payload["title"] = str(entry["title"]).strip().lower()
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _verification_strength(entry: Mapping[str, Any]) -> int:
    basis = set(entry.get("verification_basis") or ())
    score = 0
    if "contract_physics_verified" in basis:
        score += 8
    if "receipt_validated" in basis:
        score += 4
    if "review_approved" in basis:
        score += 2
    if "human_promotion" in basis:
        score += 1
    return score


def _refutation_strength(entry: Mapping[str, Any]) -> int:
    score = 0
    if entry.get("failed_checks") or entry.get("root_causes"):
        score += 4
    if entry.get("rejection_reason") == "contract_physics_failed":
        score += 2
    if entry.get("has_receipt_refuted"):
        score += 1
    return score


def _extract_contract_details(fields: Mapping[str, Any]) -> tuple[list[str], list[str]]:
    audit = fields.get("contract_audit")
    if not isinstance(audit, Mapping):
        return [], []
    failed_checks: list[str] = []
    raw_fc = audit.get("failed_checks")
    if isinstance(raw_fc, (list, tuple)):
        for item in raw_fc:
            text = str(item).strip().lower()
            if text:
                failed_checks.append(text)
    root_causes: list[str] = []
    raw_rc = audit.get("root_causes")
    if isinstance(raw_rc, (list, tuple)):
        for item in raw_rc:
            if isinstance(item, Mapping):
                parts = [
                    str(item.get(k)).strip().lower()
                    for k in ("code", "rule_id", "name", "category", "kind", "message", "reason")
                    if item.get(k)
                ]
                if parts:
                    root_causes.append(" ".join(parts))
            else:
                text = str(item).strip().lower()
                if text:
                    root_causes.append(text)
    return failed_checks, root_causes


def _classify_failure_mode(cand: Mapping[str, Any]) -> str:
    """Classify a DPO rejected candidate into an honest physical failure mode."""
    tokens: list[str] = [
        *(str(x).lower() for x in (cand.get("failed_checks") or ())),
        *(str(x).lower() for x in (cand.get("root_causes") or ())),
    ]
    joined = " ".join(tokens)
    if any(kw in joined for kw in _PASSIVITY_KEYWORDS):
        return "passivity_violation"
    if any(kw in joined for kw in _SPEC_MISS_KEYWORDS):
        return "spec_miss"
    if cand.get("rejection_reason") == "contract_physics_failed":
        return "spec_miss"
    if cand.get("has_receipt_refuted"):
        return "refuted_note"
    return "worse_margin"


def _build_dpo_record(
    entry: Mapping[str, Any],
    rej: Mapping[str, Any],
    *,
    delta: float | None,
    metric_name: str | None,
    reason: str,
    failure_mode: str,
    include_notes: bool,
) -> dict[str, Any]:
    pair_sources = list(dict.fromkeys([*entry["source_asset_ids"], *rej["source_asset_ids"]]))
    return {
        "prompt": _build_user_prompt(entry),
        "chosen": _build_assistant_content(
            entry,
            notes=entry["notes"],
            include_notes=include_notes,
            status_label="verified",
        ),
        "rejected": _build_assistant_content(
            {**rej, "verification_basis": rej["verification_basis"] or ["rejected"]},
            notes=rej["notes"],
            include_notes=include_notes,
            status_label=f"rejected ({reason})",
        ),
        "margin_delta": delta,
        "margin_metric": metric_name,
        "rejection_reason": reason,
        "failure_mode": failure_mode,
        "template_family": entry["template_family"],
        "verification_basis": list(entry["verification_basis"]),
        "derived": True,
        "not_a_solver_result": True,
        "source_asset_ids": pair_sources,
    }


def _certificate_weight(fields: Mapping[str, Any]) -> float:
    """Derive a deterministic verifier confidence weight in ``[0.25, 1.0]`` from ``accuracy_certificate``."""
    cert = fields.get("accuracy_certificate")
    if not isinstance(cert, Mapping):
        return 0.65
    if cert.get("converged") is False or cert.get("ok") is False:
        return 0.25
    res = _is_finite_number(
        cert.get("rel_residual", cert.get("residual", cert.get("max_abs_err", cert.get("max_err"))))
    )
    if res is not None:
        if res <= 1e-6:
            return 1.0
        if res <= 1e-4:
            return 0.9
        if res <= 1e-2:
            return 0.75
        return 0.5
    if cert.get("converged") is True or cert.get("ok") is True:
        return 0.95
    return 0.7


def _extract_exit_code_and_margin(
    entry: Mapping[str, Any],
    fields: Mapping[str, Any],
) -> tuple[int, float | None]:
    """Extract deterministic verifier ``exit_code`` and continuous ``margin_db`` (if recorded)."""
    audit = fields.get("contract_audit") if isinstance(fields.get("contract_audit"), Mapping) else {}
    raw_ec = audit.get("exit_code", fields.get("exit_code"))
    exit_code: int
    if isinstance(raw_ec, int) and not isinstance(raw_ec, bool):
        exit_code = raw_ec
    elif entry.get("is_refuted"):
        # Passivity violations map to hard exit_code 2; other failures to 1.
        exit_code = 2 if _classify_failure_mode(entry) == "passivity_violation" else 1
    else:
        exit_code = 0

    margin_db = _is_finite_number(audit.get("margin_db", fields.get("margin_db")))
    if margin_db is None:
        cr = fields.get("causal_receipt")
        if isinstance(cr, Mapping):
            margin_db = _is_finite_number(cr.get("margin_after_db", cr.get("margin_gain_db")))
    return exit_code, margin_db


def _compute_rlvr_reward(
    entry: Mapping[str, Any],
    *,
    exit_code: int,
    margin_db: float | None,
    cert_weight: float,
) -> float:
    """Compute a bounded deterministic reward in ``[-1.0, 1.0]`` with hard violation penalty."""
    if exit_code == 2 or entry.get("is_refuted") or _classify_failure_mode(entry) == "passivity_violation":
        return -1.0
    if margin_db is not None:
        return round(cert_weight * max(-0.9, min(1.0, math.tanh(margin_db / 5.0))), 6)
    if entry.get("is_verified"):
        return round(cert_weight * 0.6, 6)
    return 0.0


def _classify_difficulty_tier(rollouts: list[Mapping[str, Any]]) -> str:
    """Assign a deterministic curriculum difficulty tier for a GRPO/RLVR prompt group."""
    for r in rollouts:
        if r.get("exit_code") == 2 or r.get("failure_mode") == "passivity_violation":
            return "hard"
        if r.get("n_params", 0) >= 5 or r.get("n_failed_checks", 0) >= 2:
            return "hard"
    for r in rollouts:
        if r.get("is_refuted") or r.get("n_params", 0) >= 3 or r.get("has_causal_receipt"):
            return "medium"
    return "easy"


def _build_grpo_rollout(
    entry: Mapping[str, Any],
    *,
    notes: list[dict[str, Any]],
    include_notes: bool,
) -> dict[str, Any]:
    """Build one 6-stage closed-loop repair rollout record strictly from recorded evidence."""
    fields = entry.get("_raw_fields") if isinstance(entry.get("_raw_fields"), Mapping) else {}
    cert_w = _certificate_weight(fields)
    exit_code, margin_db = _extract_exit_code_and_margin(entry, fields)
    failure_mode = _classify_failure_mode(entry) if entry.get("is_refuted") else None
    reward = _compute_rlvr_reward(
        entry, exit_code=exit_code, margin_db=margin_db, cert_weight=cert_w
    )
    cr = fields.get("causal_receipt") if isinstance(fields.get("causal_receipt"), Mapping) else {}
    delta_params = cr.get("delta_params") if isinstance(cr.get("delta_params"), Mapping) else {}
    action_key = str(cr.get("action_key") or "").strip() or None
    symptom_code = str(cr.get("symptom_code") or "").strip() or None
    note_claims = [n["claim"] for n in notes[:3] if n.get("claim")] if include_notes else []

    steps = [
        {
            "stage": "spec",
            "template_family": entry["template_family"],
            "band": entry["band"],
            "substrate": entry["substrate"],
        },
        {
            "stage": "solve",
            "solver": entry["solver"],
            "fidelity_tier": entry["fidelity_tier"],
            "params": entry["params"],
            "metrics": entry["metrics"],
            "certificate_weight": cert_w,
        },
        {
            "stage": "root_cause",
            "failed_checks": list(entry.get("failed_checks") or ()),
            "root_causes": list(entry.get("root_causes") or ()),
            "failure_mode": failure_mode,
            "exit_code": exit_code,
        },
        {
            "stage": "kb_diagnosis",
            "causal_symptom": symptom_code,
            "action_key": action_key,
            "notes": note_claims,
        },
        {
            "stage": "fix",
            "action_key": action_key,
            "delta_params": dict(delta_params),
        },
        {
            "stage": "verify",
            "passed": bool(entry.get("is_verified")) and exit_code == 0,
            "margin_db": margin_db,
            "exit_code": exit_code,
            "verification_basis": list(entry.get("verification_basis") or ()),
        },
    ]
    return {
        "steps": steps,
        "reward": reward,
        "group_advantage": 0.0,  # filled during group normalization
        "certificate_weight": cert_w,
        "exit_code": exit_code,
        "margin_db": margin_db,
        "failure_mode": failure_mode,
        "is_refuted": bool(entry.get("is_refuted")),
        "has_causal_receipt": bool(cr),
        "n_params": len(entry.get("params") or {}),
        "n_failed_checks": len(entry.get("failed_checks") or ()),
        "source_asset_ids": list(entry.get("source_asset_ids") or ()),
        "receipt_ids": [str(cr["receipt_id"])] if cr.get("receipt_id") else [],
    }


def _collect_records(
    store: Store,
    *,
    fmt: str,
    verified_only: bool,
    template: str | None,
    limit: int | None,
    include_notes: bool,
    dedupe: bool = True,
    stratify_dpo: bool = True,
    group_size: int = 4,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    nda_ids = _nda_asset_ids(store)
    promotions = _load_promotions(store)
    approved_reviews = _load_approved_reviews(store)
    validated_receipts, refuted_receipts, receipt_notes = _load_outcome_receipts(store)
    notes_by_asset, notes_by_template = _load_approved_notes(store, nda_ids)

    has_facets = _table_exists(store, "design_facets")
    placeholders = ",".join("?" for _ in _CANDIDATE_KINDS)
    rows = store.conn.execute(
        f"""
        SELECT asset_id, kind, title, text, fields_json
        FROM assets
        WHERE kind IN ({placeholders})
        ORDER BY created_at ASC, asset_id ASC
        """,
        _CANDIDATE_KINDS,
    ).fetchall()

    facet_by_id: dict[str, dict[str, Any]] = {}
    if has_facets:
        f_rows = store.conn.execute(
            """
            SELECT asset_id, template, band, substrate, f_min_ghz, f_max_ghz, bw_pct,
                   s11_max_db, s11_min_db, s21_min_db, s21_max_db, s21_ripple_db,
                   cost, solver, fidelity_tier, status, contract_verified, params_json
            FROM design_facets
            """
        ).fetchall()
        cols = (
            "asset_id", "template", "band", "substrate", "f_min_ghz", "f_max_ghz", "bw_pct",
            "s11_max_db", "s11_min_db", "s21_min_db", "s21_max_db", "s21_ripple_db",
            "cost", "solver", "fidelity_tier", "status", "contract_verified", "params_json",
        )
        for fr in f_rows:
            facet_by_id[str(fr[0])] = dict(zip(cols, fr, strict=True))

    target_tpl = template.strip().lower() if template and template.strip() else None

    stats: dict[str, Any] = {
        "candidates_scanned": 0,
        "excluded_nda": 0,
        "excluded_unverified": 0,
        "excluded_refuted": 0,
        "excluded_template_mismatch": 0,
        "deduped_count": 0,
        "failure_mode_counts": {},
    }

    classified: list[dict[str, Any]] = []
    for raw_aid, kind, title, text, fields_json in rows:
        asset_id = str(raw_aid)
        stats["candidates_scanned"] += 1
        if asset_id in nda_ids:
            stats["excluded_nda"] += 1
            continue

        fields = _safe_json_loads(fields_json, {})
        if not isinstance(fields, dict):
            fields = {}
        facet = facet_by_id.get(asset_id, {})

        tpl = _extract_template(fields, facet)
        if target_tpl is not None and tpl.lower() != target_tpl:
            stats["excluded_template_mismatch"] += 1
            continue

        physics_verdict = is_contract_verified(fields)
        if physics_verdict is None and facet.get("contract_verified") in (0, 1):
            physics_verdict = bool(facet["contract_verified"])

        is_promoted = asset_id in promotions
        rev_list = approved_reviews.get(asset_id, [])
        is_review_approved = bool(rev_list)
        has_validated = asset_id in validated_receipts
        has_refuted = asset_id in refuted_receipts

        basis: list[str] = []
        if physics_verdict is True:
            basis.append("contract_physics_verified")
        if is_promoted:
            basis.append("human_promotion")
        if is_review_approved:
            basis.append("review_approved")
        if has_validated:
            basis.append("receipt_validated")

        is_refuted = (physics_verdict is False) or has_refuted
        rejection_reason = ""
        if physics_verdict is False:
            rejection_reason = "contract_physics_failed"
        elif has_refuted:
            rejection_reason = "outcome_receipt_refuted"

        linked_notes: list[dict[str, Any]] = []
        if include_notes:
            seen_nid: set[str] = set()
            for n in (*notes_by_asset.get(asset_id, ()), *notes_by_template.get(tpl.lower(), ())):
                if n["note_id"] not in seen_nid:
                    seen_nid.add(n["note_id"])
                    linked_notes.append(n)

        src_ids = [asset_id]
        for n in linked_notes:
            for ev_id in n["evidence_asset_ids"]:
                if ev_id not in src_ids and ev_id not in nda_ids:
                    src_ids.append(ev_id)

        failed_checks, root_causes = _extract_contract_details(fields)
        entry_dict: dict[str, Any] = {
            "asset_id": asset_id,
            "kind": str(kind),
            "title": str(title or asset_id),
            "text": str(text or "").strip(),
            "template_family": tpl,
            "band": _extract_band_text(fields, facet),
            "substrate": str(facet.get("substrate") or fields.get("substrate") or "").strip(),
            "solver": str(facet.get("solver") or fields.get("solver") or "").strip(),
            "fidelity_tier": str(facet.get("fidelity_tier") or fields.get("fidelity_tier") or "").strip(),
            "params": _extract_params(fields, facet),
            "metrics": _extract_metrics(fields, facet),
            "verification_basis": basis,
            "is_verified": bool(basis) and not is_refuted,
            "is_refuted": is_refuted,
            "has_receipt_refuted": has_refuted,
            "failed_checks": failed_checks,
            "root_causes": root_causes,
            "rejection_reason": rejection_reason,
            "promotion_note": promotions.get(asset_id, ""),
            "review_texts": rev_list,
            "receipt_notes": receipt_notes.get(asset_id, []),
            "notes": linked_notes,
            "source_asset_ids": src_ids,
            "_raw_fields": fields,
        }
        entry_dict["content_fingerprint"] = _content_fingerprint(entry_dict)
        classified.append(entry_dict)

    if dedupe:
        winners: dict[tuple[bool, str], tuple[int, dict[str, Any]]] = {}
        for idx, entry in enumerate(classified):
            fp_key = (bool(entry["is_refuted"]), str(entry["content_fingerprint"]))
            entry_rank = (
                -(_refutation_strength(entry) if entry["is_refuted"] else _verification_strength(entry)),
                entry["asset_id"],
            )
            prev = winners.get(fp_key)
            if prev is None:
                winners[fp_key] = (idx, entry)
            else:
                prev_idx, prev_entry = prev
                prev_rank = (
                    -(
                        _refutation_strength(prev_entry)
                        if prev_entry["is_refuted"]
                        else _verification_strength(prev_entry)
                    ),
                    prev_entry["asset_id"],
                )
                if entry_rank < prev_rank:
                    winners[fp_key] = (prev_idx, entry)
                stats["deduped_count"] += 1
        classified = [item[1] for item in sorted(winners.values(), key=lambda pair: pair[0])]

    records: list[dict[str, Any]] = []
    if limit == 0:
        return records, stats
    if fmt == "sft":
        for entry in classified:
            if entry["is_refuted"]:
                stats["excluded_refuted"] += 1
                continue
            if verified_only and not entry["is_verified"]:
                stats["excluded_unverified"] += 1
                continue
            basis = list(entry["verification_basis"]) if entry["verification_basis"] else ["unverified"]
            entry_view = {**entry, "verification_basis": basis}
            records.append({
                "messages": [
                    {"role": "system", "content": _SYSTEM_PROMPT},
                    {"role": "user", "content": _build_user_prompt(entry_view)},
                    {
                        "role": "assistant",
                        "content": _build_assistant_content(
                            entry_view,
                            notes=entry["notes"],
                            include_notes=include_notes,
                            status_label="verified" if entry["is_verified"] else "unverified",
                        ),
                    },
                ],
                "derived": True,
                "not_a_solver_result": True,
                "verification_basis": basis,
                "source_asset_ids": list(entry["source_asset_ids"]),
                "template_family": entry["template_family"],
            })
            if limit is not None and len(records) >= limit:
                break
    elif fmt in ("grpo", "rlvr"):
        groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for entry in classified:
            gkey = (str(entry["template_family"]).lower(), str(entry["band"]).lower())
            groups.setdefault(gkey, []).append(entry)

        eff_group_size = max(1, min(int(group_size), 32))
        diff_counts: Counter[str] = Counter()
        total_rollouts = 0
        hard_penalty_count = 0

        for (_tpl_k, _band_k), entries_in_group in sorted(groups.items()):
            # Build rollouts keeping both verified and refuted/failed candidates for reward contrast.
            raw_rollouts: list[dict[str, Any]] = []
            for entry in entries_in_group:
                if verified_only and not entry["is_verified"] and not entry["is_refuted"]:
                    stats["excluded_unverified"] += 1
                    continue
                raw_rollouts.append(
                    _build_grpo_rollout(entry, notes=entry["notes"], include_notes=include_notes)
                )
            if not raw_rollouts:
                continue
            # Sort deterministically: strongest verified + hard violations included in chunk.
            raw_rollouts.sort(key=lambda r: (-float(r["reward"]), (r["source_asset_ids"] or [""])[0]))
            for start in range(0, len(raw_rollouts), eff_group_size):
                chunk = raw_rollouts[start : start + eff_group_size]
                rewards = [float(r["reward"]) for r in chunk]
                mean_r = sum(rewards) / len(rewards)
                var_r = sum((rv - mean_r) ** 2 for rv in rewards) / len(rewards)
                std_r = math.sqrt(var_r)
                for r in chunk:
                    adv = (float(r["reward"]) - mean_r) / (std_r + 1e-8) if std_r > 0.0 else 0.0
                    r["group_advantage"] = round(adv, 6)
                    if r["reward"] <= -1.0:
                        hard_penalty_count += 1
                diff_tier = _classify_difficulty_tier(chunk)
                diff_counts[diff_tier] += 1
                total_rollouts += len(chunk)
                # Strip internal helper keys before emission.
                emitted_rollouts = [
                    {
                        "steps": r["steps"],
                        "reward": r["reward"],
                        "group_advantage": r["group_advantage"],
                        "certificate_weight": r["certificate_weight"],
                        "exit_code": r["exit_code"],
                        "margin_db": r["margin_db"],
                        "failure_mode": r["failure_mode"],
                        "source_asset_ids": r["source_asset_ids"],
                        "receipt_ids": r["receipt_ids"],
                    }
                    for r in chunk
                ]
                prompt_entry = entries_in_group[0]
                all_sources = list(
                    dict.fromkeys(aid for r in emitted_rollouts for aid in r["source_asset_ids"])
                )
                records.append({
                    "schema_version": "1.0",
                    "format": fmt,
                    "prompt": _build_user_prompt(prompt_entry),
                    "template_family": prompt_entry["template_family"],
                    "band": prompt_entry["band"],
                    "difficulty_tier": diff_tier,
                    "group_size": len(emitted_rollouts),
                    "mean_reward": round(mean_r, 6),
                    "std_reward": round(std_r, 6),
                    "rollouts": emitted_rollouts,
                    "source_asset_ids": all_sources,
                    "derived": True,
                    "not_a_solver_result": True,
                    "is_health_verdict": False,
                })
                if limit is not None and len(records) >= limit:
                    break
            if limit is not None and len(records) >= limit:
                break

        stats["group_count"] = len(records)
        stats["total_rollouts"] = total_rollouts
        stats["hard_penalty_count"] = hard_penalty_count
        stats["difficulty_counts"] = dict(sorted(diff_counts.items()))
    else:  # dpo
        by_tpl: dict[str, list[dict[str, Any]]] = {}
        for entry in classified:
            by_tpl.setdefault(entry["template_family"].lower(), []).append(entry)

        failure_mode_counts: Counter[str] = Counter()
        if stratify_dpo:
            buckets: dict[str, list[tuple[int, dict[str, Any], dict[str, Any], float | None, str | None, str]]] = {}
            for entry_idx, entry in enumerate(classified):
                if entry["is_refuted"]:
                    stats["excluded_refuted"] += 1
                    continue
                if not entry["is_verified"]:
                    stats["excluded_unverified"] += 1
                    continue
                peers = by_tpl.get(entry["template_family"].lower(), [])
                best_by_mode: dict[str, tuple[int, float, str, dict[str, Any], float | None, str | None, str]] = {}
                for cand in peers:
                    if cand["asset_id"] == entry["asset_id"]:
                        continue
                    delta, metric_name = _margin_delta(entry, cand)
                    if cand["is_refuted"]:
                        priority = 2
                        sort_delta = delta if delta is not None else 0.0
                        reason = cand["rejection_reason"] or "refuted"
                    elif delta is not None and delta > 0:
                        priority = 1
                        sort_delta = delta
                        reason = "worse_margin"
                    else:
                        continue
                    mode = _classify_failure_mode({**cand, "rejection_reason": reason})
                    cand_key = (priority, sort_delta, cand["asset_id"])
                    prev = best_by_mode.get(mode)
                    if prev is None or (cand_key[0], cand_key[1]) > (prev[0], prev[1]) or (
                        (cand_key[0], cand_key[1]) == (prev[0], prev[1]) and cand_key[2] < prev[2]
                    ):
                        best_by_mode[mode] = (priority, sort_delta, cand["asset_id"], cand, delta, metric_name, reason)
                for mode, (_prio, _sd, _cid, rej, delta, metric_name, reason) in best_by_mode.items():
                    buckets.setdefault(mode, []).append((entry_idx, entry, rej, delta, metric_name, reason))

            mode_order = [m for m in _FAILURE_MODE_ORDER if m in buckets]
            mode_order.extend(sorted(m for m in buckets if m not in _FAILURE_MODE_ORDER))
            cursors = {m: 0 for m in mode_order}
            used_chosen_ids: set[str] = set()
            active_modes = list(mode_order)
            while active_modes and (limit is None or len(records) < limit):
                next_active: list[str] = []
                for mode in active_modes:
                    if limit is not None and len(records) >= limit:
                        break
                    queue = buckets[mode]
                    pos = cursors[mode]
                    emitted_one = False
                    while pos < len(queue):
                        _eidx, entry, rej, delta, metric_name, reason = queue[pos]
                        pos += 1
                        if entry["asset_id"] in used_chosen_ids:
                            continue
                        used_chosen_ids.add(entry["asset_id"])
                        records.append(
                            _build_dpo_record(
                                entry,
                                rej,
                                delta=delta,
                                metric_name=metric_name,
                                reason=reason,
                                failure_mode=mode,
                                include_notes=include_notes,
                            )
                        )
                        failure_mode_counts[mode] += 1
                        emitted_one = True
                        break
                    cursors[mode] = pos
                    if emitted_one and pos < len(queue):
                        next_active.append(mode)
                active_modes = next_active
        else:
            for entry in classified:
                if entry["is_refuted"]:
                    stats["excluded_refuted"] += 1
                    continue
                if not entry["is_verified"]:
                    stats["excluded_unverified"] += 1
                    continue
                peers = by_tpl.get(entry["template_family"].lower(), [])
                best_pair: tuple[int, float, dict[str, Any], float | None, str | None, str, str] | None = None
                for cand in peers:
                    if cand["asset_id"] == entry["asset_id"]:
                        continue
                    delta, metric_name = _margin_delta(entry, cand)
                    if cand["is_refuted"]:
                        priority = 2
                        sort_delta = delta if delta is not None else 0.0
                        reason = cand["rejection_reason"] or "refuted"
                    elif delta is not None and delta > 0:
                        priority = 1
                        sort_delta = delta
                        reason = "worse_margin"
                    else:
                        continue
                    mode = _classify_failure_mode({**cand, "rejection_reason": reason})
                    candidate_tuple = (priority, sort_delta, cand, delta, metric_name, reason, mode)
                    if best_pair is None or (candidate_tuple[0], candidate_tuple[1]) > (best_pair[0], best_pair[1]):
                        best_pair = candidate_tuple
                if best_pair is None:
                    continue
                _prio, _sd, rej, delta, metric_name, reason, mode = best_pair
                records.append(
                    _build_dpo_record(
                        entry,
                        rej,
                        delta=delta,
                        metric_name=metric_name,
                        reason=reason,
                        failure_mode=mode,
                        include_notes=include_notes,
                    )
                )
                failure_mode_counts[mode] += 1
                if limit is not None and len(records) >= limit:
                    break
        stats["failure_mode_counts"] = dict(sorted(failure_mode_counts.items()))

    return records, stats


def _collect_step_prm_records(
    store: Store,
    *,
    fmt: str,
    template: str | None,
    domain: str | None,
    limit: int | None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    from .step_prm import query_agent_episodes

    stats: dict[str, Any] = {
        "candidates_scanned": 0,
        "excluded_nda": 0,
        "excluded_unverified": 0,
        "excluded_refuted": 0,
        "excluded_template_mismatch": 0,
        "deduped_count": 0,
        "failure_mode_counts": {},
    }
    if not _table_exists(store, "agent_episodes") or not _table_exists(store, "episode_steps"):
        return [], stats

    rep = query_agent_episodes(
        store,
        domain=domain,
        template=template,
        include_steps=True,
        include_nda_dirty=False,
        limit=5000,
    )
    stats["excluded_nda"] = int(rep["n_nda_excluded"])
    records: list[dict[str, Any]] = []

    if fmt == "step_prm":
        for ep in rep["episodes"]:
            for step in ep.get("steps", []):
                stats["candidates_scanned"] += 1
                details = step.get("prm_details") if isinstance(step.get("prm_details"), Mapping) else {}
                records.append({
                    "schema_version": "1.0",
                    "format": "step_prm",
                    "episode_id": ep["episode_id"],
                    "step_id": step["step_id"],
                    "step_index": step["step_index"],
                    "domain": ep["domain"],
                    "template_family": ep["template"],
                    "band": ep["band"],
                    "action_kind": step["action_kind"],
                    "tool_name": step["tool_name"],
                    "input": step["input"],
                    "output": step["output"],
                    "signals": {
                        "signal_physics": step["signal_physics"],
                        "signal_margin_delta": step["signal_margin_delta"],
                        "signal_schema": step["signal_schema"],
                        "signal_provenance": step["signal_provenance"],
                        "signal_safety": step["signal_safety"],
                    },
                    "step_prm_score": step["step_prm_score"],
                    "hard_veto": bool(details.get("hard_veto", False)),
                    "hard_veto_reasons": list(details.get("hard_veto_reasons", [])),
                    "source_asset_ids": [step["evidence_asset_id"]] if step["evidence_asset_id"] else [],
                    "derived": True,
                    "not_a_solver_result": True,
                    "is_health_verdict": False,
                })
                if limit is not None and len(records) >= limit:
                    return records, stats
    else:  # prm_dpo
        grouped: dict[tuple[str, str], list[tuple[dict[str, Any], dict[str, Any]]]] = {}
        for ep in rep["episodes"]:
            for step in ep.get("steps", []):
                stats["candidates_scanned"] += 1
                key = (str(ep["domain"]).lower(), str(ep["template"]).lower())
                grouped.setdefault(key, []).append((ep, step))
        for (dom_k, tpl_k), items in sorted(grouped.items()):
            if len(items) < 2:
                continue
            ranked = sorted(
                items,
                key=lambda pair: (-float(pair[1]["step_prm_score"]), str(pair[1]["step_id"])),
            )
            chosen_ep, chosen = ranked[0]
            rejected_ep, rejected = ranked[-1]
            c_score = float(chosen["step_prm_score"])
            r_score = float(rejected["step_prm_score"])
            if c_score <= r_score:
                continue
            srcs: list[str] = []
            for aid in (chosen["evidence_asset_id"], rejected["evidence_asset_id"]):
                if aid and aid not in srcs:
                    srcs.append(aid)
            c_det = chosen.get("prm_details") if isinstance(chosen.get("prm_details"), Mapping) else {}
            r_det = rejected.get("prm_details") if isinstance(rejected.get("prm_details"), Mapping) else {}
            records.append({
                "schema_version": "1.0",
                "format": "prm_dpo",
                "domain": dom_k,
                "template_family": tpl_k,
                "prompt": f"Select the higher-reward {dom_k} step for template {tpl_k or 'general'}.",
                "chosen": {
                    "episode_id": chosen_ep["episode_id"],
                    "step_id": chosen["step_id"],
                    "action_kind": chosen["action_kind"],
                    "tool_name": chosen["tool_name"],
                    "input": chosen["input"],
                    "output": chosen["output"],
                    "signals": {
                        "signal_physics": chosen["signal_physics"],
                        "signal_margin_delta": chosen["signal_margin_delta"],
                        "signal_schema": chosen["signal_schema"],
                        "signal_provenance": chosen["signal_provenance"],
                        "signal_safety": chosen["signal_safety"],
                    },
                    "hard_veto": bool(c_det.get("hard_veto", False)),
                },
                "rejected": {
                    "episode_id": rejected_ep["episode_id"],
                    "step_id": rejected["step_id"],
                    "action_kind": rejected["action_kind"],
                    "tool_name": rejected["tool_name"],
                    "input": rejected["input"],
                    "output": rejected["output"],
                    "signals": {
                        "signal_physics": rejected["signal_physics"],
                        "signal_margin_delta": rejected["signal_margin_delta"],
                        "signal_schema": rejected["signal_schema"],
                        "signal_provenance": rejected["signal_provenance"],
                        "signal_safety": rejected["signal_safety"],
                    },
                    "hard_veto": bool(r_det.get("hard_veto", False)),
                    "hard_veto_reasons": list(r_det.get("hard_veto_reasons", [])),
                },
                "chosen_score": round(c_score, 6),
                "rejected_score": round(r_score, 6),
                "score_delta": round(c_score - r_score, 6),
                "source_asset_ids": srcs,
                "derived": True,
                "not_a_solver_result": True,
                "is_health_verdict": False,
            })
            if limit is not None and len(records) >= limit:
                break

    return records, stats


def preview_trajectories(
    store: Store,
    *,
    format: str = "sft",
    verified_only: bool = True,
    template: str | None = None,
    domain: str | None = None,
    limit: int = 10,
    include_notes: bool = True,
    dedupe: bool = True,
    stratify_dpo: bool = True,
    group_size: int = 4,
) -> dict[str, Any]:
    """Return a sanitized read-only preview of exportable trajectories (writes nothing)."""
    fmt = format.strip().lower()
    if fmt not in _SUPPORTED_FORMATS:
        raise ValueError(
            f"unsupported trajectory format {format!r} (expected one of {sorted(_SUPPORTED_FORMATS)})"
        )
    eff_limit = max(1, min(int(limit), 100))
    if fmt in ("step_prm", "prm_dpo"):
        records, stats = _collect_step_prm_records(
            store, fmt=fmt, template=template, domain=domain, limit=eff_limit
        )
    else:
        records, stats = _collect_records(
            store,
            fmt=fmt,
            verified_only=verified_only,
            template=template,
            limit=eff_limit,
            include_notes=include_notes,
            dedupe=dedupe,
            stratify_dpo=stratify_dpo,
            group_size=group_size,
        )
    cleaned, findings = clean_and_scan(records)
    if findings:
        raise TrajectoryExportRefused(_format_refusal_message(findings))
    return {
        "format": fmt,
        "verified_only": bool(verified_only),
        "template": template,
        "domain": domain,
        "dedupe": bool(dedupe),
        "stratify_dpo": bool(stratify_dpo),
        "emitted": len(cleaned),
        "records": cleaned,
        **stats,
        "patterns_run": patterns_run(),
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }


def export_trajectories(
    store: Store,
    out_path: Path,
    *,
    format: str = "sft",
    verified_only: bool = True,
    template: str | None = None,
    domain: str | None = None,
    limit: int | None = None,
    include_notes: bool = True,
    dedupe: bool = True,
    stratify_dpo: bool = True,
    group_size: int = 4,
) -> dict[str, Any]:
    """Export verified RF design trajectories (SFT/DPO/GRPO/RLVR/STEP_PRM/PRM_DPO) to JSONL."""
    fmt = format.strip().lower()
    if fmt not in _SUPPORTED_FORMATS:
        raise ValueError(
            f"unsupported trajectory format {format!r} (expected one of {sorted(_SUPPORTED_FORMATS)})"
        )
    if limit is not None and (isinstance(limit, bool) or int(limit) < 0):
        raise ValueError(f"limit must be >= 0, got {limit!r}")

    eff_limit = int(limit) if limit is not None else None
    if fmt in ("step_prm", "prm_dpo"):
        records, stats = _collect_step_prm_records(
            store, fmt=fmt, template=template, domain=domain, limit=eff_limit
        )
    else:
        records, stats = _collect_records(
            store,
            fmt=fmt,
            verified_only=verified_only,
            template=template,
            limit=eff_limit,
            include_notes=include_notes,
            dedupe=dedupe,
            stratify_dpo=stratify_dpo,
            group_size=group_size,
        )

    cleaned, findings = clean_and_scan(records)
    if findings:
        raise TrajectoryExportRefused(_format_refusal_message(findings))

    target = Path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_name(f".{target.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    bytes_written = 0
    try:
        lines = [json.dumps(rec, ensure_ascii=False, allow_nan=False) for rec in cleaned]
        payload = ("\n".join(lines) + "\n") if lines else ""
        # Double-check serialized payload through clean_and_scan before finalizing.
        if payload:
            _recheck, raw_findings = clean_and_scan(payload, where="jsonl")
            if raw_findings:
                raise TrajectoryExportRefused(_format_refusal_message(raw_findings))
        raw_bytes = payload.encode("utf-8")
        tmp_path.write_bytes(raw_bytes)
        bytes_written = len(raw_bytes)
        os.replace(tmp_path, target)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise

    return {
        "out_path": str(target),
        "format": fmt,
        "verified_only": bool(verified_only),
        "template": template,
        "domain": domain,
        "dedupe": bool(dedupe),
        "stratify_dpo": bool(stratify_dpo),
        "emitted": len(cleaned),
        "bytes_written": bytes_written,
        **stats,
        "patterns_run": patterns_run(),
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }
