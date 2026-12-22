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

_SUPPORTED_FORMATS = frozenset({"sft", "dpo"})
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


def _collect_records(
    store: Store,
    *,
    fmt: str,
    verified_only: bool,
    template: str | None,
    limit: int | None,
    include_notes: bool,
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

    stats = {
        "candidates_scanned": 0,
        "excluded_nda": 0,
        "excluded_unverified": 0,
        "excluded_refuted": 0,
        "excluded_template_mismatch": 0,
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

        classified.append({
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
            "rejection_reason": rejection_reason,
            "promotion_note": promotions.get(asset_id, ""),
            "review_texts": rev_list,
            "receipt_notes": receipt_notes.get(asset_id, []),
            "notes": linked_notes,
            "source_asset_ids": src_ids,
        })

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
    else:  # dpo
        by_tpl: dict[str, list[dict[str, Any]]] = {}
        for entry in classified:
            by_tpl.setdefault(entry["template_family"].lower(), []).append(entry)

        for entry in classified:
            if entry["is_refuted"]:
                stats["excluded_refuted"] += 1
                continue
            if not entry["is_verified"]:
                stats["excluded_unverified"] += 1
                continue
            peers = by_tpl.get(entry["template_family"].lower(), [])
            best_pair: tuple[int, float, dict[str, Any], float | None, str | None, str] | None = None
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
                candidate_tuple = (priority, sort_delta, cand, delta, metric_name, reason)
                if best_pair is None or (candidate_tuple[0], candidate_tuple[1]) > (best_pair[0], best_pair[1]):
                    best_pair = candidate_tuple
            if best_pair is None:
                continue
            _prio, _sd, rej, delta, metric_name, reason = best_pair
            pair_sources = list(dict.fromkeys([*entry["source_asset_ids"], *rej["source_asset_ids"]]))
            records.append({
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
                "template_family": entry["template_family"],
                "verification_basis": list(entry["verification_basis"]),
                "derived": True,
                "not_a_solver_result": True,
                "source_asset_ids": pair_sources,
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
    limit: int = 10,
    include_notes: bool = True,
) -> dict[str, Any]:
    """Return a sanitized read-only preview of exportable trajectories (writes nothing)."""
    fmt = format.strip().lower()
    if fmt not in _SUPPORTED_FORMATS:
        raise ValueError(f"unsupported trajectory format {format!r} (expected 'sft' or 'dpo')")
    eff_limit = max(1, min(int(limit), 100))
    records, stats = _collect_records(
        store,
        fmt=fmt,
        verified_only=verified_only,
        template=template,
        limit=eff_limit,
        include_notes=include_notes,
    )
    cleaned, findings = clean_and_scan(records)
    if findings:
        raise TrajectoryExportRefused(_format_refusal_message(findings))
    return {
        "format": fmt,
        "verified_only": bool(verified_only),
        "template": template,
        "emitted": len(cleaned),
        "records": cleaned,
        **stats,
        "patterns_run": patterns_run(),
        "derived": True,
        "not_a_solver_result": True,
    }


def export_trajectories(
    store: Store,
    out_path: Path,
    *,
    format: str = "sft",
    verified_only: bool = True,
    template: str | None = None,
    limit: int | None = None,
    include_notes: bool = True,
) -> dict[str, Any]:
    """Export verified RF design trajectories to JSONL with mandatory sanitization."""
    fmt = format.strip().lower()
    if fmt not in _SUPPORTED_FORMATS:
        raise ValueError(f"unsupported trajectory format {format!r} (expected 'sft' or 'dpo')")
    if limit is not None and (isinstance(limit, bool) or int(limit) < 0):
        raise ValueError(f"limit must be >= 0, got {limit!r}")

    eff_limit = int(limit) if limit is not None else None
    records, stats = _collect_records(
        store,
        fmt=fmt,
        verified_only=verified_only,
        template=template,
        limit=eff_limit,
        include_notes=include_notes,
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
        "emitted": len(cleaned),
        "bytes_written": bytes_written,
        **stats,
        "patterns_run": patterns_run(),
        "derived": True,
        "not_a_solver_result": True,
    }
