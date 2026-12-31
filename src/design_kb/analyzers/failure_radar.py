"""Failure archetype radar and pre-simulation candidate risk checks.

Groups recorded failing design facets into deterministic symptom clusters
with parameter ranges, representative citations, sibling waveform lookup,
template/frequency backfill, structured failure-reason parsing, and loosely
linked rule assets. Enforces fail-closed NDA isolation via
:func:`design_kb.nda.nda_asset_ids`. Pure stdlib; never fabricates solver
metrics or physical verdicts.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import re
import statistics
import weakref
from collections import Counter
from collections.abc import Mapping
from typing import Any

from ..nda import nda_asset_ids
from ..store import Store

_SOLVER_ERROR_STATUSES = frozenset({"error", "diverged", "crash", "timeout"})
_CONFOUNDER_SYMPTOMS = frozenset({"solver_error", "convergence_or_timeout", "unspecified_failure"})
_FIDELITY_RANK: dict[str, int] = {
    "vna": 4,
    "measured": 4,
    "measurement": 4,
    "lab": 4,
    "l4": 4,
    "hfss": 3,
    "cst": 3,
    "ads": 3,
    "em_commercial": 3,
    "l3": 3,
    "helm": 2,
    "rfauto-helm": 2,
    "rfauto_helm": 2,
    "fem": 2,
    "full_wave": 2,
    "l2": 2,
    "openems": 1,
    "fdtd": 1,
    "l1": 1,
    "analytic": 0,
    "surrogate": 0,
    "coarse": 0,
    "l0": 0,
}


def _fidelity_score(solver: Any, fidelity_tier: Any) -> int:
    for raw in (fidelity_tier, solver):
        tok = str(raw or "").strip().lower()
        if not tok:
            continue
        if tok in _FIDELITY_RANK:
            return _FIDELITY_RANK[tok]
        for key, rank in _FIDELITY_RANK.items():
            if key in tok:
                return rank
    return 1


_STATUS_SYNONYMS: dict[str, str] = {
    "fail": "failed",
    "err": "error",
    "timed_out": "timeout",
}


def _observation_key(row: Mapping[str, Any]) -> str:
    """Gold-5 canonical deduplication key preventing repeated copies inflating risk counts."""
    tpl = str(row.get("template") or "").strip().lower()
    slv = str(row.get("solver") or "").strip().lower()
    rid = str(row.get("run_id") or "").strip().lower()
    raw_status = str(row.get("status") or "").strip().lower()
    norm_status = _STATUS_SYNONYMS.get(raw_status, raw_status)
    raw_params = _safe_json_dict(row.get("params_json"))
    canon_items: list[tuple[str, Any]] = []
    for k, v in raw_params.items():
        ck = str(k).strip().lower()
        if isinstance(v, bool):
            canon_items.append((ck, ["bool", v]))
        elif isinstance(v, str):
            canon_items.append((ck, ["str", v.strip().lower()]))
        else:
            fv = _finite_float(v)
            if fv is not None:
                canon_items.append((ck, ["num", round(fv, 6)]))
    canon_items.sort(key=lambda item: item[0])
    payload = json.dumps(
        {
            "tpl": tpl,
            "slv": slv,
            "rid": rid,
            "status": norm_status,
            "params": canon_items,
        },
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _classify_failure_domain(
    row: Mapping[str, Any],
    sig: tuple[str, ...],
    *,
    contract_evidence_incomplete: bool = False,
) -> str:
    """Separate transient execution confounders from physics axioms and spec misses."""
    status = str(row.get("status") or "").strip().lower()
    cv = row.get("contract_verified")
    sig_set = set(sig)
    if (not contract_evidence_incomplete and cv == 0) or "passivity_or_contract_fail" in sig_set:
        return "physics_axiom"
    if status in {"timeout", "crash", "error"} and not (sig_set - _CONFOUNDER_SYMPTOMS):
        return "execution_confounder"
    if (
        status in {"failed", "fail"}
        and "convergence_or_timeout" in sig_set
        and sig_set.issubset(_CONFOUNDER_SYMPTOMS)
    ):
        return "execution_confounder"
    return "physical_spec"


def _load_refuting_passes(
    store: Store,
    *,
    nda_blocked: set[str],
    allow_fake: bool = False,
) -> list[dict[str, Any]]:
    """Read-only load of unique non-NDA passing observations for FAMA forgetting decay."""
    if not _table_exists(store, "design_facets"):
        return []
    df_cols = _table_columns(store, "design_facets")
    has_run_id = "run_id" in df_cols
    where_parts = [
        "df.feasible = 1",
        "lower(coalesce(df.status, 'ok')) NOT IN ('failed', 'fail', 'error', 'diverged', 'crash', 'timeout')",
        "coalesce(df.contract_verified, 1) != 0",
    ]
    if not allow_fake:
        where_parts.append("lower(trim(coalesce(df.fidelity_tier, ''))) != 'fake'")
        where_parts.append("lower(trim(coalesce(df.solver, ''))) != 'fake'")
    sql = (
        "SELECT df.asset_id, df.template, df.solver, df.fidelity_tier, df.status, "
        + ("df.run_id, " if has_run_id else "'' AS run_id, ")
        + "df.params_json "
        f"FROM design_facets df WHERE {' AND '.join(where_parts)} ORDER BY df.asset_id"
    )
    seen_keys: set[str] = set()
    passes: list[dict[str, Any]] = []
    for raw_row in store.conn.execute(sql):
        row = dict(raw_row)
        aid = str(row.get("asset_id") or "")
        if aid in nda_blocked:
            continue
        obs_k = _observation_key(row)
        if obs_k in seen_keys:
            continue
        seen_keys.add(obs_k)
        p_map: dict[str, float] = {}
        for k, v in _safe_json_dict(row.get("params_json")).items():
            fv = _finite_float(v)
            if fv is not None:
                p_map[str(k)] = fv
        passes.append({
            "asset_id": aid,
            "template": str(row.get("template") or "").strip().lower(),
            "solver": str(row.get("solver") or "").strip().lower(),
            "fidelity_rank": _fidelity_score(row.get("solver"), row.get("fidelity_tier")),
            "params": p_map,
        })
    return passes

_SYMPTOM_LABELS: dict[str, str] = {
    "freq_shift_high": "Frequency Shift High",
    "freq_shift_low": "Frequency Shift Low",
    "poor_return_loss": "Poor Return Loss",
    "excessive_insertion_loss": "Excessive Insertion Loss",
    "passivity_or_contract_fail": "Passivity / Contract Fail",
    "narrow_bandwidth": "Narrow Bandwidth",
    "high_gd_ripple": "High Group Delay Ripple",
    "solver_error": "Solver Error",
    "poor_isolation": "Poor Isolation",
    "impedance_mismatch": "Impedance Mismatch",
    "geometry_or_mesh_fail": "Geometry / Mesh Fail",
    "convergence_or_timeout": "Convergence / Timeout",
    "mesh_non_convergence": "Mesh Non-Convergence",
    "fdtd_energy_trapped": "FDTD Energy Trapped",
    "spec_margin_fail": "Spec Margin Fail",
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
    "poor_isolation": ("isolation", "crosstalk", "s41", "s14", "s32", "s23", "leakage"),
    "impedance_mismatch": ("impedance", "mismatch", "vswr", "matching", "z0"),
    "geometry_or_mesh_fail": ("geometry", "mesh", "meshing", "overlap", "intersect", "port"),
    "convergence_or_timeout": ("converge", "convergence", "diverge", "timeout", "adaptive", "pass"),
    "mesh_non_convergence": (
        "mesh",
        "non_convergence",
        "adaptive",
        "pass",
        "delta",
        "tetrahedra",
        "converge",
        "convergence",
    ),
    "fdtd_energy_trapped": (
        "fdtd",
        "openems",
        "energy",
        "trapped",
        "decay",
        "timestep",
        "cavity",
    ),
    "spec_margin_fail": ("margin", "spec", "violation", "tolerance", "threshold"),
    "unspecified_failure": ("fail", "failure", "infeasible"),
}

_TOKEN_RE = re.compile(r"[a-z0-9_]{2,}")
_BAND_RANGE_RE = re.compile(
    r"(\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)\s*(?:[-–~]+|\.{2,}|\bto\b)\s*(\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)\s*(ghz|mhz|khz|hz)?",
    re.I,
)
_BAND_SINGLE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(ghz|mhz|hz)?\s*$", re.I)

_REASON_PASSIVITY_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"无源性"),
    re.compile(r"passiv(?:ity|e\s+(?:fail|violat))", re.I),
    re.compile(r"non[\s_-]?passive", re.I),
    re.compile(r"\|\s*s\s*\|\s*>\s*1", re.I),
    re.compile(r"因果性"),
    re.compile(r"causality\s+(?:fail|violat)", re.I),
    re.compile(r"reciprocity\s+(?:fail|violat)", re.I),
    re.compile(r"contract\s+(?:fail|violat)", re.I),
    re.compile(r"g3_passive", re.I),
    re.compile(r"g3_finite", re.I),
    re.compile(r"non[\s_-]?finite", re.I),
)

_REASON_ISOLATION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"隔离度|隔离不足|串扰"),
    re.compile(r"isolation", re.I),
    re.compile(r"crosstalk", re.I),
    re.compile(r"\bs(?:23|32|41|14)\b", re.I),
)

_REASON_IMPEDANCE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"阻抗失配|失配"),
    re.compile(r"impedance\s+mismatch", re.I),
    re.compile(r"\bmismatch\b", re.I),
    re.compile(r"\bvswr\b", re.I),
)

_REASON_GEOM_MESH_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"网格失败|网格错误|网格剖分失败|建模失败|几何错误|几何干涉|模型重叠"),
    re.compile(r"mesh(?:ing)?\s*(?:fail|error|generat)", re.I),
    re.compile(r"geometry\s*(?:fail|error|invalid)", re.I),
    re.compile(r"invalid\s+geometry", re.I),
    re.compile(r"self[\s_-]?intersect", re.I),
    re.compile(r"\bacis\b", re.I),
    re.compile(r"\boverlap(?:ping)?\b", re.I),
)

_REASON_CONVERGE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"超时|不收敛|未收敛|收敛失败|发散"),
    re.compile(r"time\s*out|timed\s+out", re.I),
    re.compile(r"non[\s_-]?converg", re.I),
    re.compile(r"(?:did\s+not|failed\s+to|not)\s+converg", re.I),
    re.compile(r"convergence\s*(?:fail|error)", re.I),
    re.compile(r"\bdiverg(?:e|ed|ence|ing)\b", re.I),
    re.compile(r"adaptive\s+pass(?:es)?\s+(?:fail|exceed|exhaust)", re.I),
)

_REASON_SPEC_MARGIN_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"余量|未达标|指标未满足|超标"),
    re.compile(r"\bmargin\b", re.I),
    re.compile(r"spec[\s_-]*violat", re.I),
    re.compile(r"(?:below|above|out\s+of|failed)\s+spec", re.I),
)

_REASON_MESH_NON_CONV_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"网格不收敛|自适应网格未收敛"),
    re.compile(r"\bmesh[\s_-]+non[\s_-]?converg", re.I),
    re.compile(r"\bdelta[\s_-]*s[\s_-]*stall", re.I),
    re.compile(
        r"adaptive\s+pass(?:es)?\b.{0,40}(?:did\s+not\s+converg|not\s+converg|stall|exhaust|max(?:imum)?\s+pass)",
        re.I,
    ),
    re.compile(r"delta\s*s\b.{0,30}\bstall(?:ed|ing)?\b", re.I),
)

_REASON_FDTD_TRAPPED_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"能量未衰减|能量滞留|能量陷波"),
    re.compile(r"\bfdtd[\s_-]+energy[\s_-]+trapped\b", re.I),
    re.compile(r"\benergy[\s_-]+trapped\b", re.I),
    re.compile(r"max\.?\s+number\s+of\s+timesteps\s+(?:was\s+)?reached", re.I),
    re.compile(r"openems\b.{0,50}(?:high|residual|trapped)\s+energy", re.I),
)

_TEXT_PASSIVITY_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"无源性"),
    re.compile(r"\|\s*s\s*\|\s*>\s*1", re.I),
    re.compile(r"passivity\s+(?:fail|error|violation)", re.I),
    re.compile(r"non[\s_-]?passive", re.I),
    re.compile(r"g3_passive_le_1p05\s*[:=]\s*false", re.I),
    re.compile(r"g3_finite\s*[:=]\s*false", re.I),
)

_TEXT_ISOLATION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"隔离度不足|隔离不足"),
    re.compile(r"(?:poor|low|failed)\s+isolation", re.I),
    re.compile(r"isolation\s+(?:fail|violation|below)", re.I),
)

_TEXT_IMPEDANCE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"阻抗失配"),
    re.compile(r"impedance\s+mismatch", re.I),
    re.compile(r"vswr\s+(?:fail|violation|>)", re.I),
)

_TEXT_GEOM_MESH_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"网格剖分失败|网格失败|网格错误|建模失败|几何错误"),
    re.compile(r"mesh(?:ing)?\s+(?:generation\s+)?(?:fail|error)", re.I),
    re.compile(r"geometry\s+(?:fail|error)", re.I),
    re.compile(r"self[\s_-]?intersect", re.I),
    re.compile(r"acis\s+error", re.I),
)

_TEXT_CONVERGE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"求解超时|未收敛|不收敛|收敛失败|计算发散"),
    re.compile(r"(?:failed\s+to|did\s+not)\s+converg", re.I),
    re.compile(r"convergence\s+(?:fail|error)", re.I),
    re.compile(r"solver\s+timeout|timed\s+out", re.I),
)

_TEXT_SPEC_MARGIN_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"余量不足|指标未达标"),
    re.compile(r"spec[\s_-]*violation", re.I),
    re.compile(r"(?:out\s+of|below)\s+spec", re.I),
    re.compile(r"margin\s+(?:fail|violation)", re.I),
)

_TEXT_MESH_NON_CONV_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"网格不收敛|自适应网格未收敛"),
    re.compile(r"\bmesh[\s_-]+non[\s_-]?converg", re.I),
    re.compile(r"\bdelta[\s_-]*s[\s_-]*stall", re.I),
    re.compile(
        r"adaptive\s+pass(?:es)?\b.{0,40}(?:did\s+not\s+converg|not\s+converg|stall|exhaust)",
        re.I,
    ),
)

_TEXT_FDTD_TRAPPED_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"能量未衰减|能量滞留"),
    re.compile(r"\bfdtd[\s_-]+energy[\s_-]+trapped\b", re.I),
    re.compile(r"\benergy[\s_-]+trapped\b", re.I),
    re.compile(r"max\.?\s+number\s+of\s+timesteps\s+(?:was\s+)?reached", re.I),
)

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


def _pos_float(value: Any) -> float | None:
    num = _finite_float(value)
    return num if (num is not None and num > 0.0) else None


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


def _unit_to_ghz(value: float, unit: str | None) -> float:
    if not unit:
        return value
    u = unit.lower()
    if u == "mhz":
        return value / 1e3
    if u == "khz":
        return value / 1e6
    if u == "hz":
        return value / 1e9
    return value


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


def _extract_f0_from_fields(fields: Mapping[str, Any]) -> float | None:
    recorded = fields.get("recorded")
    if isinstance(recorded, Mapping):
        val = _pos_float(recorded.get("f0_ghz"))
        if val is not None:
            return val
    return None


def _band_center_ghz(row: Mapping[str, Any], fields: Mapping[str, Any] | None = None) -> float | None:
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
    if isinstance(fields, Mapping):
        return _extract_f0_from_fields(fields)
    return None


def _tokenize(text: str) -> set[str]:
    tokens: set[str] = set()
    for tok in _TOKEN_RE.findall((text or "").lower()):
        tokens.add(tok)
        if "_" in tok:
            tokens.update(part for part in tok.split("_") if len(part) >= 2)
    return tokens


def _matches_any(patterns: tuple[re.Pattern[str], ...], text: str) -> bool:
    return any(pat.search(text) for pat in patterns)


def _collect_reason_strings(fields: Mapping[str, Any]) -> tuple[list[str], bool]:
    reasons: list[str] = []
    has_spec_entries = False

    vr = fields.get("verdict_record")
    if isinstance(vr, Mapping):
        vr_reason = vr.get("reason")
        if isinstance(vr_reason, str) and vr_reason.strip():
            reasons.append(vr_reason.strip())

    for key in ("error", "verdict_reason", "failure_reason", "reason", "status_reason"):
        val = fields.get(key)
        if isinstance(val, str) and val.strip():
            reasons.append(val.strip())
        elif isinstance(val, Mapping):
            reasons.append(json.dumps(val, ensure_ascii=False))

    for key in ("spec_violations", "failed_specs"):
        val = fields.get(key)
        if isinstance(val, list) and val:
            has_spec_entries = True
            for item in val:
                if isinstance(item, str) and item.strip():
                    reasons.append(item.strip())
                elif isinstance(item, Mapping):
                    reasons.append(json.dumps(item, ensure_ascii=False))
        elif isinstance(val, Mapping) and val:
            has_spec_entries = True
            reasons.append(json.dumps(val, ensure_ascii=False))
        elif isinstance(val, str) and val.strip():
            has_spec_entries = True
            reasons.append(val.strip())

    return reasons, has_spec_entries


def _derive_structured_symptoms(fields: Mapping[str, Any], asset_text: str) -> set[str]:
    symptoms: set[str] = set()
    vr = fields.get("verdict_record") if isinstance(fields.get("verdict_record"), Mapping) else {}

    if vr.get("g3_passive_le_1p05") is False or vr.get("g3_finite") is False:
        symptoms.add("passivity_or_contract_fail")
    if vr.get("solve_success") is False:
        symptoms.add("solver_error")

    reasons, has_spec_entries = _collect_reason_strings(fields)
    if reasons:
        joined = "\n".join(reasons)
        matched_specific = False
        if _matches_any(_REASON_PASSIVITY_PATTERNS, joined):
            symptoms.add("passivity_or_contract_fail")
            matched_specific = True
        if _matches_any(_REASON_ISOLATION_PATTERNS, joined):
            symptoms.add("poor_isolation")
            matched_specific = True
        if _matches_any(_REASON_IMPEDANCE_PATTERNS, joined):
            symptoms.add("impedance_mismatch")
            matched_specific = True
        if _matches_any(_REASON_GEOM_MESH_PATTERNS, joined):
            symptoms.add("geometry_or_mesh_fail")
            matched_specific = True
        if _matches_any(_REASON_CONVERGE_PATTERNS, joined):
            symptoms.add("convergence_or_timeout")
            matched_specific = True
        if _matches_any(_REASON_MESH_NON_CONV_PATTERNS, joined):
            symptoms.add("mesh_non_convergence")
            matched_specific = True
        if _matches_any(_REASON_FDTD_TRAPPED_PATTERNS, joined):
            symptoms.add("fdtd_energy_trapped")
            matched_specific = True
        if _matches_any(_REASON_SPEC_MARGIN_PATTERNS, joined):
            symptoms.add("spec_margin_fail")
            matched_specific = True
        if has_spec_entries and not matched_specific:
            symptoms.add("spec_margin_fail")
    elif has_spec_entries:
        symptoms.add("spec_margin_fail")

    snippet = (asset_text or "")[:2000]
    if snippet:
        if _matches_any(_TEXT_PASSIVITY_PATTERNS, snippet):
            symptoms.add("passivity_or_contract_fail")
        if _matches_any(_TEXT_ISOLATION_PATTERNS, snippet):
            symptoms.add("poor_isolation")
        if _matches_any(_TEXT_IMPEDANCE_PATTERNS, snippet):
            symptoms.add("impedance_mismatch")
        if _matches_any(_TEXT_GEOM_MESH_PATTERNS, snippet):
            symptoms.add("geometry_or_mesh_fail")
        if _matches_any(_TEXT_CONVERGE_PATTERNS, snippet):
            symptoms.add("convergence_or_timeout")
        if _matches_any(_TEXT_MESH_NON_CONV_PATTERNS, snippet):
            symptoms.add("mesh_non_convergence")
        if _matches_any(_TEXT_FDTD_TRAPPED_PATTERNS, snippet):
            symptoms.add("fdtd_energy_trapped")
        if _matches_any(_TEXT_SPEC_MARGIN_PATTERNS, snippet):
            symptoms.add("spec_margin_fail")

    return symptoms


def _derive_symptoms(
    facet: Mapping[str, Any],
    wf: Mapping[str, Any] | None = None,
    *,
    fields: Mapping[str, Any] | None = None,
    asset_text: str = "",
    include_fallback: bool = True,
    suppress_contract_fail: bool = False,
) -> tuple[str, ...]:
    wf_map = wf or {}
    fields_map = fields if isinstance(fields, Mapping) else {}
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
    if not suppress_contract_fail and contract_verified in (0, False):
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
    n_ports_f = _finite_float(n_ports_raw)
    n_ports = int(n_ports_f) if n_ports_f is not None else None
    s21_min = _finite_float(facet.get("s21_min_db"))
    if s21_min is None:
        s21_min = _finite_float(wf_map.get("s21_min_db"))
    il_thresh = _IL_THRESH_MULTIPORT_DB if (n_ports is not None and n_ports >= 3) else _IL_THRESH_2PORT_DB
    if s21_min is not None and s21_min < il_thresh:
        symptoms.add("excessive_insertion_loss")

    f_res = _finite_float(wf_map.get("f_res_ghz"))
    if f_res is None:
        f_res = _finite_float(facet.get("f_res_ghz"))
    f_center = _band_center_ghz(facet, fields_map)
    if f_center is None:
        f_center = _band_center_ghz(wf_map, fields_map)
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

    if fields_map or asset_text:
        symptoms.update(_derive_structured_symptoms(fields_map, asset_text))

    if suppress_contract_fail:
        symptoms.discard("passivity_or_contract_fail")
        if not symptoms:
            audit = fields_map.get("contract_audit") if isinstance(fields_map.get("contract_audit"), Mapping) else {}
            ov_up = str(audit.get("overall_status") or fields_map.get("verdict") or "").strip().upper()
            br_low = {str(x).strip().lower() for x in (audit.get("blocking_reasons") or []) if isinstance(x, str)}
            if audit.get("spec_satisfied") is False or ov_up == "FAIL" or "overall_status_failed" in br_low:
                symptoms.add("spec_margin_fail")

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


def _linear_quantile(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = q * (len(sorted_vals) - 1)
    lo = int(math.floor(pos))
    hi = min(lo + 1, len(sorted_vals) - 1)
    frac = pos - lo
    return sorted_vals[lo] + frac * (sorted_vals[hi] - sorted_vals[lo])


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
        vals = sorted(buckets[key])
        if not vals:
            continue
        med = float(statistics.median(vals))
        abs_devs = sorted(abs(v - med) for v in vals)
        mad = 1.4826 * float(statistics.median(abs_devs))
        iqr = (_linear_quantile(vals, 0.75) - _linear_quantile(vals, 0.25)) if len(vals) >= 4 else 0.0
        scale = max(mad, iqr / 1.349, 0.05 * abs(med), 1e-6)
        ranges[key] = {
            "min": round(vals[0], 6),
            "median": round(med, 6),
            "max": round(vals[-1], 6),
            "mad": round(mad, 6),
            "iqr": round(iqr, 6),
            "scale": round(scale, 6),
            "n": len(vals),
        }
    return ranges


def _wf_has_signal(wf_map: Mapping[str, Any]) -> bool:
    return any(
        _finite_float(wf_map.get(k)) is not None
        for k in ("s11_min_db", "f_res_ghz", "s21_min_db", "gd_ripple_ns")
    )


def _load_sibling_wf_by_file(
    store: Store,
    asset_ids: list[str],
    *,
    nda_blocked: set[str],
) -> dict[str, dict[str, Any]]:
    if not asset_ids or not _table_exists(store, "file_assets") or not _table_exists(store, "waveform_features"):
        return {}
    result: dict[str, dict[str, Any]] = {}
    for i in range(0, len(asset_ids), 400):
        chunk = [aid for aid in asset_ids[i : i + 400] if aid not in nda_blocked]
        if not chunk:
            continue
        placeholders = ",".join("?" for _ in chunk)
        sql = (
            "SELECT fa1.asset_id, wf.f_res_ghz, wf.s11_min_db, wf.fbw_10db_pct, "
            "       wf.s21_min_db, wf.gd_ripple_ns, wf.n_ports, wf.asset_id AS wf_asset_id "
            "FROM file_assets fa1 "
            "JOIN file_assets fa2 ON fa2.file_id = fa1.file_id AND fa2.asset_id != fa1.asset_id "
            "JOIN waveform_features wf ON wf.asset_id = fa2.asset_id "
            f"WHERE fa1.asset_id IN ({placeholders}) "
            "  AND (wf.f_res_ghz IS NOT NULL OR wf.s11_min_db IS NOT NULL "
            "       OR wf.s21_min_db IS NOT NULL OR wf.gd_ripple_ns IS NOT NULL "
            "       OR wf.fbw_10db_pct IS NOT NULL) "
            "ORDER BY fa1.asset_id, wf.asset_id"
        )
        for row in store.conn.execute(sql, chunk):
            aid = str(row[0])
            src_aid = str(row[7] or "")
            if aid in result or aid in nda_blocked or src_aid in nda_blocked:
                continue
            result[aid] = {
                "f_res_ghz": row[1],
                "s11_min_db": row[2],
                "fbw_10db_pct": row[3],
                "s21_min_db": row[4],
                "gd_ripple_ns": row[5],
                "n_ports": row[6],
                "_source_asset_id": src_aid,
            }
    return result


def _load_sibling_wf_by_run(
    store: Store,
    run_ids: list[str],
    *,
    nda_blocked: set[str],
) -> dict[tuple[str, str], dict[str, Any]]:
    if not run_ids or not _table_exists(store, "waveform_features"):
        return {}
    df_cols = _table_columns(store, "design_facets")
    if "run_id" not in df_cols:
        return {}
    buckets: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for i in range(0, len(run_ids), 400):
        chunk = run_ids[i : i + 400]
        placeholders = ",".join("?" for _ in chunk)
        sql = (
            "SELECT df.run_id, lower(trim(coalesce(df.template, ''))), lower(coalesce(df.kind, '')), "
            "       wf.f_res_ghz, wf.s11_min_db, wf.fbw_10db_pct, "
            "       wf.s21_min_db, wf.gd_ripple_ns, wf.n_ports, wf.asset_id AS wf_asset_id "
            "FROM design_facets df "
            "JOIN waveform_features wf ON wf.asset_id = df.asset_id "
            f"WHERE df.run_id IN ({placeholders}) "
            "  AND (wf.f_res_ghz IS NOT NULL OR wf.s11_min_db IS NOT NULL "
            "       OR wf.s21_min_db IS NOT NULL OR wf.gd_ripple_ns IS NOT NULL "
            "       OR wf.fbw_10db_pct IS NOT NULL) "
            "ORDER BY df.run_id, wf.asset_id"
        )
        for row in store.conn.execute(sql, chunk):
            rid = str(row[0] or "").strip()
            src_aid = str(row[9] or "")
            if not rid or src_aid in nda_blocked:
                continue
            tpl_norm = str(row[1] or "").strip()
            kind_norm = str(row[2] or "").strip()
            buckets.setdefault((rid, tpl_norm), []).append({
                "kind": kind_norm,
                "f_res_ghz": row[3],
                "s11_min_db": row[4],
                "fbw_10db_pct": row[5],
                "s21_min_db": row[6],
                "gd_ripple_ns": row[7],
                "n_ports": row[8],
                "_source_asset_id": src_aid,
            })
    result: dict[tuple[str, str], dict[str, Any]] = {}
    for key, candidates in buckets.items():
        s_params = [c for c in candidates if c["kind"] == "s_param"]
        if len(s_params) == 1:
            result[key] = s_params[0]
        elif len(candidates) == 1:
            result[key] = candidates[0]
    return result


def _load_sibling_templates_by_file(
    store: Store,
    asset_ids: list[str],
    *,
    nda_blocked: set[str],
) -> dict[str, str]:
    if not asset_ids or not _table_exists(store, "file_assets"):
        return {}
    counts: dict[str, Counter[str]] = {}
    for i in range(0, len(asset_ids), 400):
        chunk = [aid for aid in asset_ids[i : i + 400] if aid not in nda_blocked]
        if not chunk:
            continue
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
            if tpl and aid not in nda_blocked and src_aid not in nda_blocked:
                counts.setdefault(aid, Counter())[tpl] += 1
    out: dict[str, str] = {}
    for aid, counter in counts.items():
        best = sorted(counter.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
        out[aid] = best
    return out


def _load_asset_meta(
    store: Store,
    asset_ids: list[str],
    *,
    nda_blocked: set[str],
) -> dict[str, dict[str, str]]:
    safe_ids = [aid for aid in asset_ids if aid not in nda_blocked]
    if not safe_ids or not _table_exists(store, "assets"):
        return {}
    meta: dict[str, dict[str, str]] = {}
    has_files = (
        _table_exists(store, "file_assets")
        and _table_exists(store, "files")
        and _table_exists(store, "roots")
    )
    for i in range(0, len(safe_ids), 400):
        chunk = safe_ids[i : i + 400]
        placeholders = ",".join("?" for _ in chunk)
        if has_files:
            sql = (
                "SELECT a.asset_id, a.kind, a.title, "
                "  (SELECT f.rel_path FROM file_assets fa "
                "   JOIN files f ON f.file_id = fa.file_id "
                "   JOIN roots r ON r.id = f.root_id "
                "   WHERE fa.asset_id = a.asset_id AND r.nda = 0 "
                "   ORDER BY f.rel_path LIMIT 1) AS rel_path "
                f"FROM assets a WHERE a.asset_id IN ({placeholders})"
            )
        else:
            sql = (
                "SELECT a.asset_id, a.kind, a.title, '' AS rel_path "
                f"FROM assets a WHERE a.asset_id IN ({placeholders})"
            )
        for row in store.conn.execute(sql, chunk):
            aid = str(row[0])
            if aid in nda_blocked:
                continue
            meta[aid] = {
                "asset_id": aid,
                "kind": str(row[1] or ""),
                "title": str(row[2] or ""),
                "rel_path": str(row[3] or ""),
            }
    return meta


def _load_rules(store: Store, *, nda_blocked: set[str]) -> list[dict[str, Any]]:
    if not _table_exists(store, "assets"):
        return []
    has_files = (
        _table_exists(store, "file_assets")
        and _table_exists(store, "files")
        and _table_exists(store, "roots")
    )
    if has_files:
        sql = (
            "SELECT a.asset_id, a.title, a.text, a.tags_json, "
            "  (SELECT f.rel_path FROM file_assets fa "
            "   JOIN files f ON f.file_id = fa.file_id "
            "   JOIN roots r ON r.id = f.root_id "
            "   WHERE fa.asset_id = a.asset_id AND r.nda = 0 "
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
        aid = str(row[0])
        if aid in nda_blocked:
            continue
        title = str(row[1] or "")
        text = str(row[2] or "")
        tags_raw = row[3] or "[]"
        try:
            tags = json.loads(tags_raw) if isinstance(tags_raw, str) else []
        except (ValueError, TypeError):
            tags = []
        tags_str = " ".join(str(t) for t in tags if isinstance(t, str))
        rules.append({
            "asset_id": aid,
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


_RADAR_CACHE: dict[tuple[Any, ...], tuple[weakref.ref[Any], dict[str, Any]]] = {}
_RADAR_CACHE_MAX = 64

_INCOMPLETE_EVIDENCE_REASONS = frozenset({
    "partial_measured_mask",
    "overall_out_of_scope",
    "core_forensics_out_of_scope",
    "incomplete_forensics_evidence",
    "incomplete_evidence_blocks_signoff",
    "missing_evidence",
    "missing_physics_verified",
})
_CONFIRMED_CONTRACT_FAIL_REASONS = frozenset({
    "passivity_failed",
    "reciprocity_failed",
    "forensics_failed",
    "physical_bound_failed",
    "hard_violation",
    "forensics_not_clean",
    "result_error",
})


def clear_failure_radar_cache() -> None:
    """Clear the in-process failure radar memoization cache."""
    _RADAR_CACHE.clear()


def _radar_db_fingerprint(store: Store) -> tuple[Any, ...]:
    conn = store.conn
    data_ver = int(conn.execute("PRAGMA data_version").fetchone()[0])
    total_changes = int(getattr(conn, "total_changes", 0))
    if _table_exists(store, "design_facets"):
        stat = conn.execute("SELECT COUNT(*), COALESCE(MAX(rowid), 0) FROM design_facets").fetchone()
        df_sig = (int(stat[0]), int(stat[1]))
    else:
        df_sig = (0, 0)
    return (data_ver, total_changes, df_sig)


def _normalize_band_ghz(
    band_ghz: tuple[float, float] | list[float] | None,
) -> tuple[float, float] | None:
    if band_ghz is None:
        return None
    if not isinstance(band_ghz, (tuple, list)) or len(band_ghz) != 2:
        raise ValueError("band_ghz must be a 2-element (f_min_ghz, f_max_ghz) sequence")
    lo = _finite_float(band_ghz[0])
    hi = _finite_float(band_ghz[1])
    if lo is None or hi is None or lo < 0.0 or hi < 0.0:
        raise ValueError("band_ghz bounds must be finite non-negative numbers")
    return (min(lo, hi), max(lo, hi))


def _row_band_span_ghz(
    row: Mapping[str, Any],
    fields: Mapping[str, Any],
) -> tuple[float, float] | None:
    # Prefer explicit spec band label (df.band) over full Touchstone sweep span
    # (f_min_ghz..f_max_ghz) so far-band queries do not falsely match wideband sweeps.
    band = row.get("band")
    if isinstance(band, str) and band.strip():
        m_range = _BAND_RANGE_RE.search(band)
        if m_range:
            lo = _finite_float(m_range.group(1))
            hi = _finite_float(m_range.group(2))
            unit = m_range.group(3)
            if lo is not None and hi is not None and lo >= 0.0 and hi >= lo:
                return (_unit_to_ghz(lo, unit), _unit_to_ghz(hi, unit))
        m_single = _BAND_SINGLE_RE.match(band)
        if m_single:
            val = _finite_float(m_single.group(1))
            if val is not None and val > 0.0:
                g = _unit_to_ghz(val, m_single.group(2))
                return (g, g)
    for fk in ("passband_ghz", "spec_band_ghz"):
        raw = fields.get(fk)
        if isinstance(raw, (list, tuple)) and len(raw) == 2:
            lo = _finite_float(raw[0])
            hi = _finite_float(raw[1])
            if lo is not None and hi is not None and lo >= 0.0 and hi >= lo:
                return (lo, hi)
    f_min = _finite_float(row.get("f_min_ghz"))
    f_max = _finite_float(row.get("f_max_ghz"))
    if f_min is not None and f_max is not None and f_min >= 0.0 and f_max >= f_min:
        return (f_min, f_max)
    if f_min is not None and f_min > 0.0:
        return (f_min, f_min)
    if f_max is not None and f_max > 0.0:
        return (f_max, f_max)
    for fk in ("band_ghz", "freq_range_ghz"):
        raw = fields.get(fk)
        if isinstance(raw, (list, tuple)) and len(raw) >= 2:
            lo = _finite_float(raw[0])
            hi = _finite_float(raw[1])
            if lo is not None and hi is not None and lo >= 0.0 and hi >= lo:
                return (lo, hi)
    f0 = _extract_f0_from_fields(fields)
    if f0 is not None:
        return (f0, f0)
    return None


def _contract_evidence_incomplete(row: Mapping[str, Any], fields: Mapping[str, Any]) -> bool:
    """Return True when contract/passivity evidence is incomplete (and not a confirmed axiom failure)."""
    status_low = str(row.get("status") or "").strip().lower()
    audit = fields.get("contract_audit") if isinstance(fields.get("contract_audit"), Mapping) else {}
    ov_up = str(audit.get("overall_status") or fields.get("verdict") or "").strip().upper()
    ev_complete = audit.get("evidence_complete")
    br_low = {str(x).strip().lower() for x in (audit.get("blocking_reasons") or []) if isinstance(x, str)}
    has_confirmed_contract_fail = bool(br_low & _CONFIRMED_CONTRACT_FAIL_REASONS) or ov_up in (
        "HARD_VIOLATION",
        "ERROR",
    )
    if has_confirmed_contract_fail:
        return False
    return (
        status_low == "out_of_scope"
        or ov_up in ("OUT_OF_SCOPE", "UNVERIFIED")
        or ev_complete is False
        or bool(br_low & _INCOMPLETE_EVIDENCE_REASONS)
    )


_HEURISTIC_WF_SYMPTOMS = frozenset({
    "freq_shift_high",
    "freq_shift_low",
    "narrow_bandwidth",
    "high_gd_ripple",
})


def _has_independent_confirmed_failure(
    row: Mapping[str, Any],
    fields: Mapping[str, Any],
    *,
    wf_map: Mapping[str, Any] | None = None,
    asset_text: str = "",
) -> bool:
    """Return True when a row has confirmed spec/solver failure independent of incomplete contract audit."""
    status_low = str(row.get("status") or "").strip().lower()
    audit = fields.get("contract_audit") if isinstance(fields.get("contract_audit"), Mapping) else {}
    ov_up = str(audit.get("overall_status") or fields.get("verdict") or "").strip().upper()
    br_low = {str(x).strip().lower() for x in (audit.get("blocking_reasons") or []) if isinstance(x, str)}
    if (
        ov_up == "FAIL"
        or "overall_status_failed" in br_low
        or status_low in (_SOLVER_ERROR_STATUSES | {"failed", "fail"})
    ):
        return True
    # When the audit itself reports OUT_OF_SCOPE (incomplete evidence),
    # spec_satisfied=False / stopband S-param extrema inside that same record
    # must NOT promote it into a confirmed failure.
    if ov_up == "OUT_OF_SCOPE":
        return False
    if audit.get("spec_satisfied") is False:
        return True
    indep_syms = set(
        _derive_symptoms(
            row,
            wf_map,
            fields=fields,
            asset_text=asset_text,
            include_fallback=False,
            suppress_contract_fail=True,
        )
    )
    # Exclude waveform-only shape heuristics (e.g. f_res endpoint shift on a clean
    # broadband 2-point sweep) so pure OUT_OF_SCOPE bundles are not misclassified as failures.
    return bool(indep_syms - _HEURISTIC_WF_SYMPTOMS)


def _is_evidence_incomplete_row(
    row: Mapping[str, Any],
    fields: Mapping[str, Any],
    *,
    wf_map: Mapping[str, Any] | None = None,
    asset_text: str = "",
) -> bool:
    """Return True when a row reflects only OUT_OF_SCOPE / incomplete evidence with no confirmed failure."""
    if not _contract_evidence_incomplete(row, fields):
        return False
    return not _has_independent_confirmed_failure(row, fields, wf_map=wf_map, asset_text=asset_text)


def build_failure_radar(
    store: Store,
    *,
    template: str | None = None,
    max_clusters: int = 10,
    allow_fake: bool = False,
    band_ghz: tuple[float, float] | list[float] | None = None,
) -> dict[str, Any]:
    """Cluster recorded non-NDA failing designs into deterministic symptom archetypes."""
    nda_blocked = nda_asset_ids(store)
    template_clean = (template or "").strip()
    template_norm = template_clean.lower()
    max_k = max(1, int(max_clusters))
    target_band = _normalize_band_ghz(band_ghz)

    store_ref: weakref.ref[Any] | None
    try:
        store_ref = weakref.ref(store)
    except TypeError:
        store_ref = None
    cache_key: tuple[Any, ...] | None = None
    if store_ref is not None:
        fp = _radar_db_fingerprint(store)
        nda_sig = hashlib.blake2b("|".join(sorted(nda_blocked)).encode("utf-8"), digest_size=8).hexdigest() if nda_blocked else ""
        cache_key = (id(store), fp, nda_sig, template_norm, max_k, bool(allow_fake), target_band)
        cached_entry = _RADAR_CACHE.get(cache_key)
        if cached_entry is not None and cached_entry[0]() is store:
            return copy.deepcopy(cached_entry[1])

    if not _table_exists(store, "design_facets"):
        empty_res = {
            "archetypes": [],
            "operational_advisories": [],
            "n_failures_scanned": 0,
            "n_unique_failures": 0,
            "n_duplicates_deduped": 0,
            "n_evidence_incomplete_skipped": 0,
            "n_archetypes": 0,
            "n_operational_advisories": 0,
            "n_wf_resolved_via_sibling": 0,
            "n_template_backfilled": 0,
            "allow_fake": bool(allow_fake),
            "template": template_clean,
            "band_ghz": list(target_band) if target_band is not None else None,
            "derived": True,
            "not_a_solver_result": True,
            "advisory_only": True,
        }
        if store_ref is not None and cache_key is not None:
            if len(_RADAR_CACHE) >= _RADAR_CACHE_MAX:
                _RADAR_CACHE.pop(next(iter(_RADAR_CACHE)), None)
            _RADAR_CACHE[cache_key] = (store_ref, copy.deepcopy(empty_res))
        return empty_res

    df_cols = _table_columns(store, "design_facets")
    has_wf = _table_exists(store, "waveform_features")
    has_assets = _table_exists(store, "assets")
    asset_cols = _table_columns(store, "assets") if has_assets else set()
    has_run_id = "run_id" in df_cols

    where_clauses = [
        "(df.feasible = 0 OR lower(coalesce(df.status, '')) IN ('failed', 'fail', 'error', 'diverged', 'crash', 'timeout') OR df.contract_verified = 0)"
    ]
    if not allow_fake:
        where_clauses.append("lower(trim(coalesce(df.fidelity_tier, ''))) != 'fake'")
        where_clauses.append("lower(trim(coalesce(df.solver, ''))) != 'fake'")

    select_parts = [
        "df.asset_id",
        "df.kind",
        "df.template",
        "df.run_id" if has_run_id else "'' AS run_id",
        "df.band",
        "df.substrate",
        "df.f_min_ghz",
        "df.f_max_ghz",
        "df.s11_max_db",
        "df.s11_min_db",
        "df.s21_min_db",
        "df.feasible",
        "df.solver",
        "df.fidelity_tier",
        "df.status",
        "df.contract_verified",
        "df.n_ports",
        "df.params_json",
    ]
    join_parts: list[str] = []

    if has_wf:
        select_parts.extend([
            "wf.f_res_ghz AS wf_f_res_ghz",
            "wf.s11_min_db AS wf_s11_min_db",
            "wf.fbw_10db_pct AS wf_fbw_10db_pct",
            "wf.s21_min_db AS wf_s21_min_db",
            "wf.gd_ripple_ns AS wf_gd_ripple_ns",
            "wf.n_ports AS wf_n_ports",
        ])
        join_parts.append("LEFT JOIN waveform_features wf ON wf.asset_id = df.asset_id")

    if has_assets:
        select_parts.append(
            "a.fields_json AS asset_fields_json" if "fields_json" in asset_cols else "'{}' AS asset_fields_json"
        )
        select_parts.append(
            "a.text AS asset_text" if "text" in asset_cols else "'' AS asset_text"
        )
        join_parts.append("LEFT JOIN assets a ON a.asset_id = df.asset_id")

    sql = (
        f"SELECT {', '.join(select_parts)} "
        "FROM design_facets df "
        f"{' '.join(join_parts)} "
        f"WHERE {' AND '.join(where_clauses)} "
        "ORDER BY df.asset_id"
    )

    raw_rows = [
        dict(raw_row)
        for raw_row in store.conn.execute(sql)
        if str(raw_row["asset_id"] or "") not in nda_blocked
    ]

    need_wf_ids: list[str] = []
    need_wf_runs: list[str] = []
    need_tpl_ids: list[str] = []
    parsed_fields_list: list[dict[str, Any]] = []

    for row in raw_rows:
        fields = _safe_json_dict(row.get("asset_fields_json"))
        parsed_fields_list.append(fields)
        wf_map = {
            "f_res_ghz": row.get("wf_f_res_ghz"),
            "s11_min_db": row.get("wf_s11_min_db"),
            "fbw_10db_pct": row.get("wf_fbw_10db_pct"),
            "s21_min_db": row.get("wf_s21_min_db"),
            "gd_ripple_ns": row.get("wf_gd_ripple_ns"),
            "n_ports": row.get("wf_n_ports"),
        }
        aid = str(row.get("asset_id") or "")
        rid = str(row.get("run_id") or "").strip()
        if not _wf_has_signal(wf_map):
            if aid:
                need_wf_ids.append(aid)
            if rid:
                need_wf_runs.append(rid)
        if not str(row.get("template") or "").strip() and not _extract_template_from_fields(fields):
            if aid:
                need_tpl_ids.append(aid)

    sibling_wf_by_file = _load_sibling_wf_by_file(store, sorted(set(need_wf_ids)), nda_blocked=nda_blocked)
    sibling_wf_by_run = _load_sibling_wf_by_run(store, sorted(set(need_wf_runs)), nda_blocked=nda_blocked)
    sibling_tpl_by_file = _load_sibling_templates_by_file(store, sorted(set(need_tpl_ids)), nda_blocked=nda_blocked)

    grouped: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    operational_rows: list[dict[str, Any]] = []
    seen_obs_keys: set[str] = set()
    n_scanned = 0
    n_dups_deduped = 0
    n_evidence_incomplete_skipped = 0
    n_wf_sibling = 0
    n_tpl_backfilled = 0

    for row, fields in zip(raw_rows, parsed_fields_list, strict=True):
        aid = str(row.get("asset_id") or "")
        rid = str(row.get("run_id") or "").strip()

        orig_tpl = str(row.get("template") or "").strip()
        resolved_tpl = orig_tpl
        if not resolved_tpl:
            resolved_tpl = _extract_template_from_fields(fields) or sibling_tpl_by_file.get(aid, "")
            if resolved_tpl:
                n_tpl_backfilled += 1
        row["template"] = resolved_tpl

        if template_norm and resolved_tpl.strip().lower() != template_norm:
            continue

        if target_band is not None:
            r_span = _row_band_span_ghz(row, fields)
            if r_span is not None and (r_span[1] < target_band[0] or r_span[0] > target_band[1]):
                continue

        wf_map = {
            "f_res_ghz": row.get("wf_f_res_ghz"),
            "s11_min_db": row.get("wf_s11_min_db"),
            "fbw_10db_pct": row.get("wf_fbw_10db_pct"),
            "s21_min_db": row.get("wf_s21_min_db"),
            "gd_ripple_ns": row.get("wf_gd_ripple_ns"),
            "n_ports": row.get("wf_n_ports"),
        }
        used_sibling_wf = False
        if not _wf_has_signal(wf_map):
            sib = sibling_wf_by_file.get(aid)
            if sib is None and rid:
                tpl_key = resolved_tpl.strip().lower()
                sib = sibling_wf_by_run.get((rid, tpl_key))
            if sib is not None:
                wf_map = {
                    "f_res_ghz": sib.get("f_res_ghz"),
                    "s11_min_db": sib.get("s11_min_db"),
                    "fbw_10db_pct": sib.get("fbw_10db_pct"),
                    "s21_min_db": sib.get("s21_min_db"),
                    "gd_ripple_ns": sib.get("gd_ripple_ns"),
                    "n_ports": sib.get("n_ports"),
                }
                used_sibling_wf = True

        asset_text = str(row.get("asset_text") or "")

        # v3.4 seven-state separation: pure OUT_OF_SCOPE / incomplete-evidence rows
        # without an independent confirmed spec/solver failure are skipped.
        # When BOTH hold, keep the row for its real spec/solver symptoms while
        # suppressing false "passivity_or_contract_fail" / "physics_axiom".
        ev_incomplete = _contract_evidence_incomplete(row, fields)
        if ev_incomplete and not _has_independent_confirmed_failure(
            row, fields, wf_map=wf_map, asset_text=asset_text
        ):
            n_evidence_incomplete_skipped += 1
            continue

        obs_key = _observation_key(row)
        if obs_key in seen_obs_keys:
            n_dups_deduped += 1
            n_scanned += 1
            continue
        seen_obs_keys.add(obs_key)
        row["_fidelity_rank"] = _fidelity_score(row.get("solver"), row.get("fidelity_tier"))
        if used_sibling_wf:
            n_wf_sibling += 1

        sig = _derive_symptoms(
            row,
            wf_map,
            fields=fields,
            asset_text=asset_text,
            include_fallback=True,
            suppress_contract_fail=ev_incomplete,
        )
        domain = _classify_failure_domain(row, sig, contract_evidence_incomplete=ev_incomplete)
        row["_failure_domain"] = domain
        if domain == "execution_confounder":
            operational_rows.append({
                "asset_id": aid,
                "template": resolved_tpl,
                "solver": str(row.get("solver") or "").strip(),
                "status": str(row.get("status") or "").strip().lower(),
                "failure_domain": "execution_confounder",
                "symptom_signature": list(sig),
                "physical_risk_weight": 0.0,
            })
        else:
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

    meta_map = _load_asset_meta(store, sorted(set(rep_ids)), nda_blocked=nda_blocked)
    rules = _load_rules(store, nda_blocked=nda_blocked)
    refuting_passes = _load_refuting_passes(store, nda_blocked=nda_blocked, allow_fake=allow_fake)

    archetypes: list[dict[str, Any]] = []
    used_ids: set[str] = set()
    for idx, cluster in enumerate(clusters):
        sig = cluster["signature"]
        rows = cluster["rows"]
        aid = _archetype_id(sig)
        if aid in used_ids:
            aid = f"{aid}_{idx}"
        used_ids.add(aid)

        templates = sorted({str(r.get("template") or "").strip() for r in rows if str(r.get("template") or "").strip()})
        tpl_lower_set = {t.lower() for t in templates}
        solvers = sorted({str(r.get("solver") or "").strip() for r in rows if str(r.get("solver") or "").strip()})
        param_ranges = _compute_param_ranges(rows)
        max_fail_fid = max((int(r.get("_fidelity_rank", 1)) for r in rows), default=1)
        domains = {str(r.get("_failure_domain") or "physical_spec") for r in rows}
        dom_label = "physics_axiom" if "physics_axiom" in domains else "physical_spec"

        # FAMA forgetting decay: higher-or-equal-fidelity passing evidence in same template
        # & parameter neighbourhood attenuates stale lower-fidelity failure scores.
        # Physics axiom violations can never be refuted by ordinary passing runs.
        n_refutes = 0
        if dom_label != "physics_axiom":
            for p_obs in refuting_passes:
                if p_obs["fidelity_rank"] < max_fail_fid:
                    continue
                if tpl_lower_set and p_obs["template"] not in tpl_lower_set:
                    continue
                if param_ranges:
                    if not p_obs["params"]:
                        continue
                    shared_keys = [k for k in param_ranges if k in p_obs["params"]]
                    if not shared_keys:
                        continue
                    if not all(
                        _robust_param_proximity(p_obs["params"][k], param_ranges[k]) >= 0.5
                        for k in shared_keys
                    ):
                        continue
                n_refutes += 1
        decay_factor = round(math.exp(-0.7 * float(n_refutes)), 4) if n_refutes > 0 else 1.0
        if decay_factor <= 0.30:
            epistemic_state = "refuted"
        elif n_refutes > 0:
            epistemic_state = "contested"
        else:
            epistemic_state = "active"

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
            "failure_domain": dom_label,
            "epistemic_state": epistemic_state,
            "decay_factor": decay_factor,
            "n_refuting_passes": n_refutes,
            "max_failure_fidelity": max_fail_fid,
            "count": len(rows),
            "templates": templates,
            "solvers": solvers,
            "param_ranges": param_ranges,
            "representative_asset_ids": representative_asset_ids,
            "citations": citations,
            "linked_rules": _match_rules(rules, cluster["tags"], templates, limit=3),
        })

    result = {
        "archetypes": archetypes,
        "operational_advisories": operational_rows,
        "n_failures_scanned": n_scanned,
        "n_unique_failures": len(seen_obs_keys),
        "n_duplicates_deduped": n_dups_deduped,
        "n_evidence_incomplete_skipped": n_evidence_incomplete_skipped,
        "n_archetypes": len(archetypes),
        "n_operational_advisories": len(operational_rows),
        "n_wf_resolved_via_sibling": n_wf_sibling,
        "n_template_backfilled": n_tpl_backfilled,
        "allow_fake": bool(allow_fake),
        "template": template_clean,
        "band_ghz": list(target_band) if target_band is not None else None,
        "derived": True,
        "not_a_solver_result": True,
        "advisory_only": True,
    }
    if store_ref is not None and cache_key is not None:
        if len(_RADAR_CACHE) >= _RADAR_CACHE_MAX:
            _RADAR_CACHE.pop(next(iter(_RADAR_CACHE)), None)
        _RADAR_CACHE[cache_key] = (store_ref, copy.deepcopy(result))
    return result


def _param_proximity(value: float, lo: float, med: float, hi: float) -> float:
    if lo <= value <= hi:
        return 1.0
    span = hi - lo
    margin = max(0.2 * span, 0.1 * abs(med), 1e-6)
    dist = (lo - value) if value < lo else (value - hi)
    if dist >= margin:
        return 0.0
    return max(0.0, 0.7 * (1.0 - dist / margin))


def _robust_param_proximity(value: float, bounds: Mapping[str, Any]) -> float:
    """Continuous Gaussian kernel around failure centroid using robust MAD/IQR scale."""
    med = float(bounds["median"])
    scale = _finite_float(bounds.get("scale"))
    if scale is None or scale <= 0.0:
        mad = _finite_float(bounds.get("mad")) or 0.0
        iqr = _finite_float(bounds.get("iqr")) or 0.0
        scale = max(mad, iqr / 1.349, 0.05 * abs(med), 1e-6)
    z = abs(value - med) / scale
    if z <= 0.5:
        return 1.0
    val = math.exp(-0.5 * (z - 0.5) ** 2)
    return val if val >= 0.01 else 0.0


def check_candidate_risk(
    store: Store,
    *,
    template: str,
    params: Mapping[str, float] | None = None,
    waveform_features: Mapping[str, float] | None = None,
    allow_fake: bool = False,
    band_ghz: tuple[float, float] | list[float] | None = None,
) -> dict[str, Any]:
    """Score a candidate design against known non-NDA failure archetypes."""
    radar = build_failure_radar(store, template=None, allow_fake=allow_fake, band_ghz=band_ghz)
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
        expected_param_keys: set[str] = set()
        if template_match and cand_params and arch["param_ranges"]:
            expected_param_keys = set(arch["param_ranges"].keys()) | set(cand_params.keys())
            for key, bounds in sorted(arch["param_ranges"].items()):
                if key not in cand_params:
                    continue
                prox = _robust_param_proximity(cand_params[key], bounds)
                if prox > 0.0:
                    matched_params.append(key)
                    param_scores.append(prox)

        # Divide by total expected/queried parameters so partial 1/N matches never inflate to 1.0.
        param_overlap = (
            (sum(param_scores) / len(expected_param_keys)) if expected_param_keys else 0.0
        )

        if sym_overlap > 0.0 and param_overlap > 0.0:
            score = 0.6 * sym_overlap + 0.4 * param_overlap
        elif sym_overlap > 0.0:
            score = 0.75 * sym_overlap * (1.0 if template_match else 0.7)
        elif param_overlap > 0.0:
            score = 0.55 * param_overlap
        else:
            score = 0.0

        score = max(0.0, min(1.0, score))
        decay = float(arch.get("decay_factor", 1.0))
        score_eff = round(score * decay, 4)
        if score_eff < _MIN_WARNING_SCORE:
            continue

        warnings.append({
            "archetype_id": arch["archetype_id"],
            "label": arch["label"],
            "failure_domain": arch.get("failure_domain", "physical_spec"),
            "epistemic_state": arch.get("epistemic_state", "active"),
            "decay_factor": decay,
            "risk_score_raw": round(score, 4),
            "risk_score": score_eff,
            "score_eff": score_eff,
            "template_match": template_match,
            "matched_symptoms": matched_symptoms,
            "matched_params": sorted(matched_params),
            "count": arch["count"],
            "citations": arch["citations"],
            "linked_rules": arch["linked_rules"],
        })

    warnings.sort(key=lambda w: (-w["score_eff"], -w["count"], w["archetype_id"]))
    max_score = warnings[0]["score_eff"] if warnings else 0.0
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
        "risk_score": round(float(max_score), 4),
        "warnings": warnings,
        "n_archetypes_checked": radar["n_archetypes"],
        "band_ghz": list(_normalize_band_ghz(band_ghz)) if band_ghz is not None else None,
        "allow_fake": bool(allow_fake),
        "derived": True,
        "not_a_solver_result": True,
        "advisory_only": True,
    }


class FailureRadarAnalyzer:
    """AnalyzerPlugin wrapper for historical failure clustering & pre-sim risk checks."""

    id = "failure_radar"
    version = "1"
    optional: tuple[str, ...] = ()
    summary = "Historical failure archetype clustering and pre-simulation candidate risk checks."

    def run(self, store: Store, **kwargs: Any) -> dict[str, Any]:
        mode = str(kwargs.get("mode") or "radar").strip().lower()
        if mode == "check":
            template = str(kwargs.get("template") or "").strip()
            if not template:
                raise ValueError("failure_radar mode='check' requires 'template'")
            return check_candidate_risk(
                store,
                template=template,
                params=kwargs.get("params"),
                waveform_features=kwargs.get("waveform_features"),
                allow_fake=bool(kwargs.get("allow_fake", False)),
                band_ghz=kwargs.get("band_ghz"),
            )
        if mode != "radar":
            raise ValueError(f"unsupported failure_radar mode {mode!r}; expected 'radar' or 'check'")
        raw_max = kwargs.get("max_clusters", kwargs.get("limit", 10))
        if isinstance(raw_max, bool):
            raise ValueError("max_clusters must be an integer, not bool")
        return build_failure_radar(
            store,
            template=kwargs.get("template"),
            max_clusters=int(raw_max),
            allow_fake=bool(kwargs.get("allow_fake", False)),
            band_ghz=kwargs.get("band_ghz"),
        )


failure_radar_analyzer = FailureRadarAnalyzer()

__all__ = [
    "FailureRadarAnalyzer",
    "build_failure_radar",
    "check_candidate_risk",
    "clear_failure_radar_cache",
    "failure_radar_analyzer",
]
