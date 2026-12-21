"""Failure archetype radar and pre-simulation candidate risk checks.

Groups recorded failing design facets into deterministic symptom clusters
with parameter ranges, representative citations, and loosely linked rule
assets. Pure stdlib; never fabricates solver metrics or physical verdicts.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import statistics
from collections.abc import Mapping
from typing import Any

from .store import Store

_FAILED_STATUSES = frozenset({"failed", "fail", "error", "diverged", "crash", "timeout"})
_SOLVER_ERROR_STATUSES = frozenset({"error", "diverged", "crash", "timeout"})

_SYMPTOM_LABELS: dict[str, str] = {
    "freq_shift_high": "Frequency Shift High",
    "freq_shift_low": "Frequency Shift Low",
    "poor_return_loss": "Poor Return Loss",
    "excessive_insertion_loss": "Excessive Insertion Loss",
    "passivity_or_contract_fail": "Passivity / Contract Fail",
    "narrow_bandwidth": "Narrow Bandwidth",
    "high_gd_ripple": "High Group Delay Ripple",
    "solver_error": "Solver Error",
    "unspecified_failure": "Unspecified Failure",
}

_SYMPTOM_RULE_TERMS: dict[str, tuple[str, ...]] = {
    "freq_shift_high": ("freq", "frequency", "shift", "detune", "resonance", "high"),
    "freq_shift_low": ("freq", "frequency", "shift", "detune", "resonance", "low"),
    "poor_return_loss": ("return", "loss", "s11", "match", "matching", "mismatch", "vswr"),
    "excessive_insertion_loss": ("insertion", "loss", "s21", "attenuation", "throughput"),
    "passivity_or_contract_fail": ("passivity", "passive", "contract", "causality", "reciprocity", "audit"),
    "narrow_bandwidth": ("bandwidth", "bw", "fbw", "narrow", "coupling"),
    "high_gd_ripple": ("group", "delay", "ripple", "gd", "phase", "dispersion"),
    "solver_error": ("solver", "error", "converge", "convergence", "diverge", "mesh", "failed"),
    "unspecified_failure": ("fail", "failure", "infeasible"),
}

_TOKEN_RE = re.compile(r"[a-z0-9_]{2,}")
_BAND_RANGE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*[-–~to]+\s*(\d+(?:\.\d+)?)\s*(ghz|mhz|hz)?", re.I)
_BAND_SINGLE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(ghz|mhz|hz)?\s*$", re.I)

_FREQ_SHIFT_REL_THRESH = 0.03
_RETURN_LOSS_THRESH_DB = -10.0
_IL_THRESH_2PORT_DB = -3.0
_IL_THRESH_MULTIPORT_DB = -6.0
_NARROW_BW_PCT = 2.0
_HIGH_GD_RIPPLE_NS = 0.5
_MIN_WARNING_SCORE = 0.15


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


def _unit_to_ghz(value: float, unit: str | None) -> float:
    if not unit:
        return value
    u = unit.lower()
    if u == "mhz":
        return value / 1e3
    if u == "hz":
        return value / 1e9
    return value


def _band_center_ghz(row: Mapping[str, Any]) -> float | None:
    f_min = _finite_float(row.get("f_min_ghz"))
    f_max = _finite_float(row.get("f_max_ghz"))
    if f_min is not None and f_max is not None and f_min > 0 and f_max >= f_min:
        return 0.5 * (f_min + f_max)
    if f_min is not None and f_min > 0:
        return f_min
    if f_max is not None and f_max > 0:
        return f_max
    band = row.get("band")
    if isinstance(band, str) and band.strip():
        m_range = _BAND_RANGE_RE.search(band)
        if m_range:
            lo = _finite_float(m_range.group(1))
            hi = _finite_float(m_range.group(2))
            unit = m_range.group(3)
            if lo is not None and hi is not None and lo > 0 and hi >= lo:
                return _unit_to_ghz(0.5 * (lo + hi), unit)
        m_single = _BAND_SINGLE_RE.match(band)
        if m_single:
            val = _finite_float(m_single.group(1))
            if val is not None and val > 0:
                return _unit_to_ghz(val, m_single.group(2))
    return None


def _tokenize(text: str) -> set[str]:
    tokens: set[str] = set()
    for tok in _TOKEN_RE.findall((text or "").lower()):
        tokens.add(tok)
        if "_" in tok:
            tokens.update(part for part in tok.split("_") if len(part) >= 2)
    return tokens


def _derive_symptoms(
    facet: Mapping[str, Any],
    wf: Mapping[str, Any] | None = None,
    *,
    include_fallback: bool = True,
) -> tuple[str, ...]:
    """Deterministically tag failure symptoms strictly from recorded metrics and flags."""
    wf_map = wf or {}
    symptoms: set[str] = set()

    status = str(facet.get("status") or wf_map.get("status") or "").strip().lower()
    has_rf_metrics = any(
        _finite_float(facet.get(k)) is not None or _finite_float(wf_map.get(k)) is not None
        for k in ("s11_max_db", "s11_min_db", "s21_min_db")
    )
    if status in _SOLVER_ERROR_STATUSES or (status == "failed" and not has_rf_metrics):
        symptoms.add("solver_error")

    contract_verified = facet.get("contract_verified")
    if contract_verified is None:
        contract_verified = wf_map.get("contract_verified")
    if contract_verified is not None and not isinstance(contract_verified, bool):
        try:
            contract_verified = int(contract_verified)
        except (TypeError, ValueError):
            contract_verified = None
    if contract_verified in (0, False):
        symptoms.add("passivity_or_contract_fail")

    s11_max = _finite_float(facet.get("s11_max_db"))
    if s11_max is None:
        s11_max = _finite_float(wf_map.get("s11_max_db"))
    s11_min = _finite_float(facet.get("s11_min_db"))
    if s11_min is None:
        s11_min = _finite_float(wf_map.get("s11_min_db"))
    if (s11_max is not None and s11_max > _RETURN_LOSS_THRESH_DB) or (
        s11_min is not None and s11_min > _RETURN_LOSS_THRESH_DB
    ):
        symptoms.add("poor_return_loss")

    n_ports_raw = facet.get("n_ports")
    if n_ports_raw is None:
        n_ports_raw = wf_map.get("n_ports")
    n_ports = int(n_ports_raw) if isinstance(n_ports_raw, (int, float)) and not isinstance(n_ports_raw, bool) else None
    s21_min = _finite_float(facet.get("s21_min_db"))
    if s21_min is None:
        s21_min = _finite_float(wf_map.get("s21_min_db"))
    il_thresh = _IL_THRESH_MULTIPORT_DB if (n_ports is not None and n_ports >= 3) else _IL_THRESH_2PORT_DB
    if s21_min is not None and s21_min < il_thresh:
        symptoms.add("excessive_insertion_loss")

    f_res = _finite_float(wf_map.get("f_res_ghz"))
    if f_res is None:
        f_res = _finite_float(facet.get("f_res_ghz"))
    f_center = _band_center_ghz(facet)
    if f_center is None:
        f_center = _band_center_ghz(wf_map)
    if f_res is not None and f_center is not None and f_center > 0:
        rel_shift = (f_res - f_center) / f_center
        if rel_shift > _FREQ_SHIFT_REL_THRESH:
            symptoms.add("freq_shift_high")
        elif rel_shift < -_FREQ_SHIFT_REL_THRESH:
            symptoms.add("freq_shift_low")

    fbw = _finite_float(wf_map.get("fbw_10db_pct"))
    if fbw is None:
        fbw = _finite_float(facet.get("fbw_10db_pct"))
    if fbw is not None and fbw < _NARROW_BW_PCT:
        symptoms.add("narrow_bandwidth")

    gd_ripple = _finite_float(wf_map.get("gd_ripple_ns"))
    if gd_ripple is None:
        gd_ripple = _finite_float(facet.get("gd_ripple_ns"))
    if gd_ripple is not None and gd_ripple > _HIGH_GD_RIPPLE_NS:
        symptoms.add("high_gd_ripple")

    if not symptoms and include_fallback:
        symptoms.add("unspecified_failure")

    return tuple(sorted(symptoms))


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a and not b:
        return 1.0
    union = a | b
    if not union:
        return 0.0
    return len(a & b) / len(union)


def _archetype_id(signature: tuple[str, ...]) -> str:
    digest = hashlib.sha256("|".join(signature).encode("utf-8")).hexdigest()[:10]
    return f"fr_{digest}"


def _format_label(signature: tuple[str, ...]) -> str:
    if not signature:
        return "Unspecified Failure"
    return " + ".join(_SYMPTOM_LABELS.get(sym, sym.replace("_", " ").title()) for sym in signature)


def _compute_param_ranges(rows: list[dict[str, Any]]) -> dict[str, dict[str, float | int]]:
    buckets: dict[str, list[float]] = {}
    for row in rows:
        params = _safe_json_dict(row.get("params_json"))
        for key, val in params.items():
            num = _finite_float(val)
            if num is not None:
                buckets.setdefault(str(key), []).append(num)
    ranges: dict[str, dict[str, float | int]] = {}
    for key in sorted(buckets):
        vals = buckets[key]
        if not vals:
            continue
        ranges[key] = {
            "min": round(min(vals), 6),
            "median": round(float(statistics.median(vals)), 6),
            "max": round(max(vals), 6),
            "n": len(vals),
        }
    return ranges


def _load_asset_meta(store: Store, asset_ids: list[str]) -> dict[str, dict[str, str]]:
    if not asset_ids or not _table_exists(store, "assets"):
        return {}
    meta: dict[str, dict[str, str]] = {}
    has_files = _table_exists(store, "file_assets") and _table_exists(store, "files")
    chunk_size = 400
    for i in range(0, len(asset_ids), chunk_size):
        chunk = asset_ids[i : i + chunk_size]
        placeholders = ",".join("?" for _ in chunk)
        if has_files:
            sql = (
                "SELECT a.asset_id, a.kind, a.title, "
                "  (SELECT f.rel_path FROM file_assets fa "
                "   JOIN files f ON f.file_id = fa.file_id "
                "   WHERE fa.asset_id = a.asset_id "
                "   ORDER BY f.rel_path LIMIT 1) AS rel_path "
                f"FROM assets a WHERE a.asset_id IN ({placeholders})"
            )
        else:
            sql = (
                "SELECT a.asset_id, a.kind, a.title, '' AS rel_path "
                f"FROM assets a WHERE a.asset_id IN ({placeholders})"
            )
        for row in store.conn.execute(sql, chunk):
            meta[str(row[0])] = {
                "asset_id": str(row[0]),
                "kind": str(row[1] or ""),
                "title": str(row[2] or ""),
                "rel_path": str(row[3] or ""),
            }
    return meta


def _load_rules(store: Store) -> list[dict[str, Any]]:
    if not _table_exists(store, "assets"):
        return []
    has_files = _table_exists(store, "file_assets") and _table_exists(store, "files")
    if has_files:
        sql = (
            "SELECT a.asset_id, a.title, a.text, a.tags_json, "
            "  (SELECT f.rel_path FROM file_assets fa "
            "   JOIN files f ON f.file_id = fa.file_id "
            "   WHERE fa.asset_id = a.asset_id "
            "   ORDER BY f.rel_path LIMIT 1) AS rel_path "
            "FROM assets a WHERE a.kind = 'rule' ORDER BY a.asset_id"
        )
    else:
        sql = (
            "SELECT a.asset_id, a.title, a.text, a.tags_json, '' AS rel_path "
            "FROM assets a WHERE a.kind = 'rule' ORDER BY a.asset_id"
        )
    rules: list[dict[str, Any]] = []
    for row in store.conn.execute(sql):
        title = str(row[1] or "")
        text = str(row[2] or "")
        tags_raw = row[3] or "[]"
        try:
            tags = json.loads(tags_raw) if isinstance(tags_raw, str) else []
        except (ValueError, TypeError):
            tags = []
        tags_str = " ".join(str(t) for t in tags if isinstance(t, str))
        rules.append({
            "asset_id": str(row[0]),
            "title": title,
            "rel_path": str(row[4] or ""),
            "tokens": _tokenize(f"{title} {text} {tags_str}"),
        })
    return rules


def _match_rules(
    rules: list[dict[str, Any]],
    symptom_tags: set[str],
    templates: list[str],
    *,
    limit: int = 3,
) -> list[dict[str, Any]]:
    if not rules:
        return []
    query_tokens: set[str] = set()
    for sym in symptom_tags:
        query_tokens.update(_SYMPTOM_RULE_TERMS.get(sym, ()))
        query_tokens.update(_tokenize(sym))
    for tpl in templates:
        query_tokens.update(_tokenize(tpl))
    if not query_tokens:
        return []
    scored: list[tuple[int, str, dict[str, Any]]] = []
    for rule in rules:
        overlap = rule["tokens"] & query_tokens
        if overlap:
            scored.append((len(overlap), rule["asset_id"], {
                "asset_id": rule["asset_id"],
                "title": rule["title"],
                "rel_path": rule["rel_path"],
                "kind": "rule",
                "matched_terms": sorted(overlap)[:6],
            }))
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [item[2] for item in scored[:limit]]


def build_failure_radar(
    store: Store,
    *,
    template: str | None = None,
    max_clusters: int = 10,
    allow_fake: bool = False,
) -> dict[str, Any]:
    """Cluster recorded failing designs into deterministic symptom archetypes."""
    template_clean = (template or "").strip()
    max_k = max(1, int(max_clusters))

    if not _table_exists(store, "design_facets"):
        return {
            "archetypes": [],
            "n_failures_scanned": 0,
            "n_archetypes": 0,
            "allow_fake": bool(allow_fake),
            "template": template_clean,
            "derived": True,
            "not_a_solver_result": True,
        }

    has_wf = _table_exists(store, "waveform_features")
    where_clauses = [
        "(df.feasible = 0 OR lower(coalesce(df.status, '')) IN ('failed', 'fail', 'error', 'diverged') OR df.contract_verified = 0)"
    ]
    params: list[Any] = []
    if not allow_fake:
        where_clauses.append("lower(coalesce(df.fidelity_tier, '')) != 'fake'")
    if template_clean:
        where_clauses.append("lower(trim(coalesce(df.template, ''))) = lower(trim(?))")
        params.append(template_clean)

    if has_wf:
        sql = (
            "SELECT df.asset_id, df.kind, df.template, df.band, df.substrate, "
            "       df.f_min_ghz, df.f_max_ghz, df.s11_max_db, df.s11_min_db, "
            "       df.s21_min_db, df.feasible, df.solver, df.fidelity_tier, "
            "       df.status, df.contract_verified, df.n_ports, df.params_json, "
            "       wf.f_res_ghz AS wf_f_res_ghz, wf.s11_min_db AS wf_s11_min_db, "
            "       wf.fbw_10db_pct AS wf_fbw_10db_pct, wf.s21_min_db AS wf_s21_min_db, "
            "       wf.gd_ripple_ns AS wf_gd_ripple_ns, wf.n_ports AS wf_n_ports "
            "FROM design_facets df "
            "LEFT JOIN waveform_features wf ON wf.asset_id = df.asset_id "
            f"WHERE {' AND '.join(where_clauses)} "
            "ORDER BY df.asset_id"
        )
    else:
        sql = (
            "SELECT df.asset_id, df.kind, df.template, df.band, df.substrate, "
            "       df.f_min_ghz, df.f_max_ghz, df.s11_max_db, df.s11_min_db, "
            "       df.s21_min_db, df.feasible, df.solver, df.fidelity_tier, "
            "       df.status, df.contract_verified, df.n_ports, df.params_json "
            "FROM design_facets df "
            f"WHERE {' AND '.join(where_clauses)} "
            "ORDER BY df.asset_id"
        )

    grouped: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    n_scanned = 0
    for raw_row in store.conn.execute(sql, params):
        row = dict(raw_row)
        wf_map = {
            "f_res_ghz": row.get("wf_f_res_ghz"),
            "s11_min_db": row.get("wf_s11_min_db"),
            "fbw_10db_pct": row.get("wf_fbw_10db_pct"),
            "s21_min_db": row.get("wf_s21_min_db"),
            "gd_ripple_ns": row.get("wf_gd_ripple_ns"),
            "n_ports": row.get("wf_n_ports"),
        }
        sig = _derive_symptoms(row, wf_map, include_fallback=True)
        grouped.setdefault(sig, []).append(row)
        n_scanned += 1

    clusters: list[dict[str, Any]] = [
        {"signature": sig, "tags": set(sig), "rows": rows}
        for sig, rows in sorted(grouped.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    ]

    while len(clusters) > max_k:
        clusters.sort(key=lambda c: (len(c["rows"]), c["signature"]))
        smallest = clusters.pop(0)
        best_idx = 0
        best_key: tuple[float, int, tuple[str, ...]] = (-1.0, -1, ())
        for idx, candidate in enumerate(clusters):
            sim = _jaccard(smallest["tags"], candidate["tags"])
            key = (sim, len(candidate["rows"]), candidate["signature"])
            if key > best_key:
                best_key = key
                best_idx = idx
        target = clusters[best_idx]
        target["rows"].extend(smallest["rows"])
        target["tags"].update(smallest["tags"])

    clusters.sort(key=lambda c: (-len(c["rows"]), c["signature"]))

    rep_ids: list[str] = []
    for cluster in clusters:
        cluster["rows"].sort(key=lambda r: str(r.get("asset_id") or ""))
        for r in cluster["rows"][:5]:
            aid = str(r.get("asset_id") or "")
            if aid:
                rep_ids.append(aid)

    meta_map = _load_asset_meta(store, sorted(set(rep_ids)))
    rules = _load_rules(store)

    archetypes: list[dict[str, Any]] = []
    used_ids: set[str] = set()
    for idx, cluster in enumerate(clusters):
        sig: tuple[str, ...] = cluster["signature"]
        rows: list[dict[str, Any]] = cluster["rows"]
        aid = _archetype_id(sig)
        if aid in used_ids:
            aid = f"{aid}_{idx}"
        used_ids.add(aid)

        templates = sorted({str(r.get("template") or "").strip() for r in rows if str(r.get("template") or "").strip()})
        solvers = sorted({str(r.get("solver") or "").strip() for r in rows if str(r.get("solver") or "").strip()})
        representative_asset_ids = [str(r.get("asset_id") or "") for r in rows[:5] if r.get("asset_id")]
        citations = []
        for rep_id in representative_asset_ids:
            info = meta_map.get(rep_id)
            if info is not None:
                citations.append({
                    "asset_id": info["asset_id"],
                    "rel_path": info["rel_path"],
                    "kind": info["kind"],
                    "title": info["title"],
                })
            else:
                citations.append({
                    "asset_id": rep_id,
                    "rel_path": "",
                    "kind": "",
                    "title": "",
                })

        archetypes.append({
            "archetype_id": aid,
            "symptom_signature": list(sig),
            "label": _format_label(sig),
            "count": len(rows),
            "templates": templates,
            "solvers": solvers,
            "param_ranges": _compute_param_ranges(rows),
            "representative_asset_ids": representative_asset_ids,
            "citations": citations,
            "linked_rules": _match_rules(rules, cluster["tags"], templates, limit=3),
        })

    return {
        "archetypes": archetypes,
        "n_failures_scanned": n_scanned,
        "n_archetypes": len(archetypes),
        "allow_fake": bool(allow_fake),
        "template": template_clean,
        "derived": True,
        "not_a_solver_result": True,
    }


def _param_proximity(value: float, lo: float, med: float, hi: float) -> float:
    if lo <= value <= hi:
        return 1.0
    span = hi - lo
    margin = max(0.2 * span, 0.1 * abs(med), 1e-6)
    dist = (lo - value) if value < lo else (value - hi)
    if dist >= margin:
        return 0.0
    return max(0.0, 0.7 * (1.0 - dist / margin))


def check_candidate_risk(
    store: Store,
    *,
    template: str,
    params: Mapping[str, float] | None = None,
    waveform_features: Mapping[str, float] | None = None,
    allow_fake: bool = False,
) -> dict[str, Any]:
    """Score a candidate design against known failure archetypes from the radar."""
    radar = build_failure_radar(store, template=None, allow_fake=allow_fake)
    tpl_norm = (template or "").strip().lower()
    cand_params: dict[str, float] = {}
    if isinstance(params, Mapping):
        for k, v in params.items():
            num = _finite_float(v)
            if num is not None:
                cand_params[str(k)] = num

    wf_map = dict(waveform_features) if isinstance(waveform_features, Mapping) else {}
    cand_syms = set(_derive_symptoms(wf_map, wf_map, include_fallback=False))

    warnings: list[dict[str, Any]] = []
    for arch in radar["archetypes"]:
        arch_syms = set(arch["symptom_signature"])
        arch_tpls = {t.lower() for t in arch["templates"] if t}
        template_match = bool(tpl_norm) and tpl_norm in arch_tpls

        matched_symptoms = sorted(cand_syms & arch_syms)
        sym_overlap = (len(matched_symptoms) / len(arch_syms)) if arch_syms else 0.0

        matched_params: list[str] = []
        param_scores: list[float] = []
        if template_match and cand_params and arch["param_ranges"]:
            for key, bounds in arch["param_ranges"].items():
                if key not in cand_params:
                    continue
                prox = _param_proximity(
                    cand_params[key],
                    float(bounds["min"]),
                    float(bounds["median"]),
                    float(bounds["max"]),
                )
                if prox > 0.0:
                    matched_params.append(key)
                    param_scores.append(prox)

        param_overlap = (sum(param_scores) / len(param_scores)) if param_scores else 0.0

        if sym_overlap > 0.0 and param_overlap > 0.0:
            score = 0.6 * sym_overlap + 0.4 * param_overlap
        elif sym_overlap > 0.0:
            score = 0.75 * sym_overlap * (1.0 if template_match else 0.7)
        elif param_overlap > 0.0:
            score = 0.55 * param_overlap
        else:
            score = 0.0

        score = max(0.0, min(1.0, score))
        if score < _MIN_WARNING_SCORE:
            continue

        warnings.append({
            "archetype_id": arch["archetype_id"],
            "label": arch["label"],
            "risk_score": round(score, 4),
            "template_match": template_match,
            "matched_symptoms": matched_symptoms,
            "matched_params": sorted(matched_params),
            "count": arch["count"],
            "citations": arch["citations"],
            "linked_rules": arch["linked_rules"],
        })

    warnings.sort(key=lambda w: (-w["risk_score"], -w["count"], w["archetype_id"]))
    max_score = warnings[0]["risk_score"] if warnings else 0.0
    if max_score >= 0.70:
        overall_risk = "high"
    elif max_score >= 0.40:
        overall_risk = "moderate"
    elif max_score >= _MIN_WARNING_SCORE:
        overall_risk = "low"
    else:
        overall_risk = "none"

    return {
        "template": template,
        "overall_risk": overall_risk,
        "warnings": warnings,
        "n_archetypes_checked": radar["n_archetypes"],
        "allow_fake": bool(allow_fake),
        "derived": True,
        "not_a_solver_result": True,
    }
