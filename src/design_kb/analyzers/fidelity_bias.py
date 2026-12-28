"""Cross-fidelity systematic bias profiling from recorded RF design facets.

Summarizes recorded per-tier distributions (median, mean, IQR, min, max) across
canonical fidelity tiers (``fake``, ``openems``, ``helm``, ``ads``, ``cst``,
``hfss``, ``meas``, ``other``) and computes pairwise median shifts plus derived
pre-compensation hints.

All queries enforce fail-closed NDA isolation via :func:`design_kb.nda.nda_asset_ids`.
All shifts and hints are strictly derived summaries of stored observations —
never EM solver results or physical verdicts.
"""

from __future__ import annotations

import json
import math
import sqlite3
import statistics
from collections.abc import Sequence
from typing import Any

from ..nda import nda_asset_ids
from ..store import Store, _chunks

SCHEMA = "dkb.fidelity_bias.v1"
DERIVED_METHOD = "cross_fidelity_median_shift_v1"

TRACKED_METRICS: tuple[str, ...] = ("cost", "s11_max_db", "s21_min_db", "f_res_ghz")

CANONICAL_TIERS: tuple[str, ...] = (
    "fake",
    "openems",
    "helm",
    "ads",
    "cst",
    "hfss",
    "meas",
    "other",
)
_TIER_RANK: dict[str, int] = {tier: idx for idx, tier in enumerate(CANONICAL_TIERS)}

_PRIORITY_REAL_PAIRS: tuple[tuple[str, str], ...] = (
    ("openems", "hfss"),
    ("helm", "hfss"),
    ("hfss", "meas"),
    ("openems", "meas"),
    ("helm", "meas"),
    ("openems", "helm"),
)
_PRIORITY_FAKE_PAIRS: tuple[tuple[str, str], ...] = (
    ("fake", "openems"),
    ("fake", "helm"),
    ("fake", "hfss"),
    ("fake", "meas"),
)

_MAX_SAMPLE_IDS = 20

_F_RES_KEYS: tuple[str, ...] = (
    "f_res_ghz",
    "f_res",
    "resonance_ghz",
    "f0_ghz",
    "f_center_ghz",
)


def _finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _tier_from_token(raw: str) -> str | None:
    tok = raw.strip().lower()
    if not tok:
        return None
    compact = tok.replace("-", "").replace("_", "").replace(" ", "")
    if compact in ("fake", "mock", "dummy", "synthetic", "surrogatefake") or "fake" in compact:
        return "fake"
    if compact in ("meas", "measured", "measurement", "vna", "lab", "bench") or compact.startswith("meas"):
        return "meas"
    if "openems" in compact:
        return "openems"
    if compact == "helm" or "rfautohelm" in compact:
        return "helm"
    if "hfss" in compact or compact == "ansys":
        return "hfss"
    if compact == "ads" or "momentum" in compact or "keysightads" in compact:
        return "ads"
    if "cst" in compact:
        return "cst"
    return None


def _normalize_tier(
    fidelity_tier: str | None = "",
    solver: str | None = "",
    real_solver: int | bool | None = None,
) -> str:
    """Map raw fidelity/solver labels into canonical buckets."""
    by_tier = _tier_from_token(str(fidelity_tier or ""))
    if by_tier is not None:
        return by_tier
    by_solver = _tier_from_token(str(solver or ""))
    if by_solver is not None:
        return by_solver
    if real_solver is False or real_solver == 0:
        return "fake"
    return "other"


def _percentile(sorted_vals: Sequence[float], p: float) -> float:
    """Linear-interpolation percentile for a non-empty sorted sequence."""
    n = len(sorted_vals)
    if n == 1:
        return float(sorted_vals[0])
    pos = (n - 1) * p
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return float(sorted_vals[lo])
    frac = pos - lo
    return float(sorted_vals[lo] + frac * (sorted_vals[hi] - sorted_vals[lo]))


def _confidence_grade(n_from: int, n_to: int) -> str:
    n_min = min(n_from, n_to)
    if n_min >= 10:
        return "high"
    if n_min >= 4:
        return "medium"
    if n_min >= 2:
        return "low"
    return "insufficient"


def _summarize_values(values: list[float], asset_ids: list[str]) -> dict[str, Any]:
    ordered = sorted(values)
    med = float(statistics.median(ordered))
    mean = float(statistics.fmean(ordered))
    q25 = _percentile(ordered, 0.25)
    q75 = _percentile(ordered, 0.75)
    sample_ids = sorted(set(asset_ids))[:_MAX_SAMPLE_IDS]
    return {
        "count": len(ordered),
        "median": round(med, 6),
        "mean": round(mean, 6),
        "iqr": round(q75 - q25, 6),
        "min": round(ordered[0], 6),
        "max": round(ordered[-1], 6),
        "asset_ids": sample_ids,
        "derived": True,
        "not_a_solver_result": True,
        "derived_method": DERIVED_METHOD,
    }


def _has_table(store: Store, name: str) -> bool:
    return (
        store.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (name,),
        ).fetchone()
        is not None
    )


def _load_f_res_map(
    store: Store,
    asset_ids: Sequence[str],
    *,
    nda_blocked: set[str],
) -> dict[str, float]:
    """Read ``f_res_ghz`` from ``waveform_features`` and fall back to ``assets.fields_json``."""
    out: dict[str, float] = {}
    safe_ids = [str(aid) for aid in asset_ids if str(aid) not in nda_blocked]
    if not safe_ids:
        return out
    if _has_table(store, "waveform_features"):
        for chunk in _chunks(safe_ids, 400):
            marks = ",".join("?" * len(chunk))
            try:
                rows = store.conn.execute(
                    f"SELECT asset_id, f_res_ghz FROM waveform_features WHERE asset_id IN ({marks})",
                    chunk,
                )
                for aid, val in rows:
                    aid_s = str(aid)
                    if aid_s in nda_blocked:
                        continue
                    num = _finite_float(val)
                    if num is not None:
                        out[aid_s] = num
            except sqlite3.OperationalError:
                break
    missing = [aid for aid in safe_ids if aid not in out]
    for chunk in _chunks(missing, 400):
        marks = ",".join("?" * len(chunk))
        for aid, fields_json in store.conn.execute(
            f"SELECT asset_id, fields_json FROM assets WHERE asset_id IN ({marks})",
            chunk,
        ):
            aid_s = str(aid)
            if aid_s in nda_blocked:
                continue
            try:
                fields = json.loads(fields_json or "{}")
            except (TypeError, ValueError):
                continue
            if not isinstance(fields, dict):
                continue
            num = _pick_f_res(fields)
            if num is not None:
                out[aid_s] = num
    return out


def _pick_f_res(fields: dict[str, Any]) -> float | None:
    sources: list[dict[str, Any]] = [fields]
    for sub_key in ("metrics", "outcome", "metrics_recorded"):
        sub = fields.get(sub_key)
        if isinstance(sub, dict):
            sources.append(sub)
    for src in sources:
        for key in _F_RES_KEYS:
            num = _finite_float(src.get(key))
            if num is not None:
                return num
    return None


def _shift_entry(
    from_summary: dict[str, Any],
    to_summary: dict[str, Any],
    confidence: str,
) -> dict[str, Any]:
    from_med = float(from_summary["median"])
    to_med = float(to_summary["median"])
    shift = to_med - from_med
    rel_shift: float | None = None
    if abs(from_med) > 1e-12:
        rel_shift = round(shift / abs(from_med), 6)
    return {
        "from_median": round(from_med, 6),
        "to_median": round(to_med, 6),
        "shift": round(shift, 6),
        "rel_shift": rel_shift,
        "n_from": int(from_summary["count"]),
        "n_to": int(to_summary["count"]),
        "confidence": confidence,
        "from_asset_ids": list(from_summary.get("asset_ids") or []),
        "to_asset_ids": list(to_summary.get("asset_ids") or []),
        "derived": True,
        "not_a_solver_result": True,
        "derived_method": DERIVED_METHOD,
    }


def _format_band_label(raw: str) -> str:
    cleaned = raw.strip()
    if not cleaned:
        return "unknown"
    if cleaned.lower().endswith(("ghz", "mhz", "khz")):
        return cleaned
    return f"{cleaned}GHz"


def _pair_band_note(bands_from: list[str], bands_to: list[str]) -> str:
    set_a = {_format_band_label(b) for b in bands_from if b.strip()}
    set_b = {_format_band_label(b) for b in bands_to if b.strip()}
    if not set_a and not set_b:
        return "unknown"
    if set_a and set_b:
        overlap = sorted(set_a & set_b)
        if len(set_a) == 1 and len(set_b) == 1 and set_a == set_b:
            return overlap[0]
        if overlap:
            return f"overlapping ({', '.join(overlap[:3])})"
        return f"mixed ({', '.join(sorted(set_a)[:2])} vs {', '.join(sorted(set_b)[:2])})"
    present = sorted(set_a | set_b)
    return f"partial ({', '.join(present[:3])})"


def _build_pre_compensation_hints(
    from_tier: str,
    to_tier: str,
    metric_shifts: dict[str, dict[str, Any]],
    confidence: str,
) -> list[dict[str, Any]]:
    hints: list[dict[str, Any]] = []
    rationale_templates = {
        "f_res_ghz": (
            f"Recorded resonance shifted by {{shift:+.4g}} GHz from {from_tier} to {to_tier}; "
            f"consider pre-offsetting the {from_tier} target by {{neg_shift:+.4g}} GHz before "
            f"verifying with {to_tier}."
        ),
        "s11_max_db": (
            f"Worst in-band S11 shifted by {{shift:+.4g}} dB from {from_tier} to {to_tier}; "
            f"consider keeping a return-loss margin offset of {{neg_shift:+.4g}} dB in {from_tier}."
        ),
        "s21_min_db": (
            f"Minimum in-band S21 shifted by {{shift:+.4g}} dB from {from_tier} to {to_tier}; "
            f"consider accounting for an insertion-loss margin of {{neg_shift:+.4g}} dB in {from_tier}."
        ),
        "cost": (
            f"Recorded cost shifted by {{shift:+.4g}} from {from_tier} to {to_tier}; "
            f"avoid comparing raw {from_tier} and {to_tier} costs without bias adjustment."
        ),
    }
    for metric, entry in metric_shifts.items():
        shift = float(entry["shift"])
        if abs(shift) <= 1e-9:
            continue
        direction = "increase" if shift > 0 else "decrease"
        tmpl = rationale_templates.get(
            metric,
            f"{metric} shifted by {{shift:+.4g}} from {from_tier} to {to_tier}.",
        )
        hints.append({
            "metric": metric,
            "from_tier": from_tier,
            "to_tier": to_tier,
            "observed_shift": round(shift, 6),
            "direction": direction,
            "suggested_pre_offset": round(-shift, 6),
            "rationale": tmpl.format(shift=shift, neg_shift=-shift),
            "confidence": confidence,
            "citations": {
                "from_asset_ids": list(entry.get("from_asset_ids") or []),
                "to_asset_ids": list(entry.get("to_asset_ids") or []),
            },
            "derived": True,
            "not_a_solver_result": True,
            "derived_method": DERIVED_METHOD,
            "solver_check_required": True,
        })
    return hints


def _ordered_pairs(present_tiers: Sequence[str], *, allow_fake: bool) -> list[tuple[str, str]]:
    present = set(present_tiers)
    ordered: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    priority = list(_PRIORITY_REAL_PAIRS)
    if allow_fake:
        priority.extend(_PRIORITY_FAKE_PAIRS)
    for pair in priority:
        if pair[0] in present and pair[1] in present and pair not in seen:
            ordered.append(pair)
            seen.add(pair)

    sorted_tiers = sorted(present, key=lambda t: (_TIER_RANK.get(t, 99), t))
    for i, a in enumerate(sorted_tiers):
        for b in sorted_tiers[i + 1 :]:
            if (a, b) not in seen and (b, a) not in seen:
                ordered.append((a, b))
                seen.add((a, b))
    return ordered


def build_fidelity_bias_profile(
    store: Store,
    template: str,
    *,
    allow_fake: bool = False,
    include_unverified: bool = False,
    max_points: int = 5000,
) -> dict[str, Any]:
    """Build a cross-fidelity bias profile for ``template`` from non-NDA stored facets."""
    tpl = str(template or "").strip()
    if not tpl:
        raise ValueError("template must not be empty")
    nda_blocked = nda_asset_ids(store)
    limit = max(1, int(max_points))
    raw_facets = store.query_facets(
        kinds=("design_run", "eval_point"),
        template=tpl,
        template_match="family",
        exclude_unverified=not include_unverified,
        exclude_nda=True,
        limit=limit,
    )
    if not raw_facets:
        raw_facets = store.query_facets(
            kinds=("design_run", "eval_point"),
            template=tpl,
            template_match="exact",
            exclude_unverified=not include_unverified,
            exclude_nda=True,
            limit=limit,
        )
    # Defense-in-depth: re-filter with fail-closed nda_asset_ids set.
    facets = [f for f in raw_facets if str(f.get("asset_id") or "") not in nda_blocked]

    all_ids = [str(f["asset_id"]) for f in facets]
    f_res_map = _load_f_res_map(store, all_ids, nda_blocked=nda_blocked)

    buckets: dict[str, dict[str, Any]] = {}
    excluded_fake = 0
    considered = 0

    for facet in facets:
        tier = _normalize_tier(
            facet.get("fidelity_tier"),
            facet.get("solver"),
            facet.get("real_solver"),
        )
        if tier == "fake" and not allow_fake:
            excluded_fake += 1
            continue
        considered += 1
        aid = str(facet["asset_id"])
        bucket = buckets.setdefault(
            tier,
            {
                "asset_ids": [],
                "metrics": {m: ([], []) for m in TRACKED_METRICS},
                "params": {},
                "bands": set(),
            },
        )
        bucket["asset_ids"].append(aid)
        band_val = str(facet.get("band") or "").strip()
        if band_val:
            bucket["bands"].add(band_val)

        metric_values = {
            "cost": _finite_float(facet.get("cost")),
            "s11_max_db": _finite_float(facet.get("s11_max_db")),
            "s21_min_db": _finite_float(facet.get("s21_min_db")),
            "f_res_ghz": f_res_map.get(aid),
        }
        for m_name, m_val in metric_values.items():
            if m_val is not None:
                vals, ids = bucket["metrics"][m_name]
                vals.append(m_val)
                ids.append(aid)

        params = facet.get("params")
        if isinstance(params, dict):
            for pk, pv in params.items():
                p_num = _finite_float(pv)
                if p_num is not None:
                    vals, ids = bucket["params"].setdefault(str(pk), ([], []))
                    vals.append(p_num)
                    ids.append(aid)

    tier_summaries: dict[str, dict[str, Any]] = {}
    for tier in sorted(buckets, key=lambda t: (_TIER_RANK.get(t, 99), t)):
        bucket = buckets[tier]
        metric_summaries = {
            m_name: _summarize_values(vals, ids)
            for m_name, (vals, ids) in bucket["metrics"].items()
            if vals
        }
        param_summaries = {
            p_name: _summarize_values(vals, ids)
            for p_name, (vals, ids) in sorted(bucket["params"].items())
            if vals
        }
        tier_summaries[tier] = {
            "tier": tier,
            "count": len(bucket["asset_ids"]),
            "asset_ids": sorted(set(bucket["asset_ids"]))[:_MAX_SAMPLE_IDS],
            "bands": sorted(bucket["bands"]),
            "metrics": metric_summaries,
            "params": param_summaries,
            "derived": True,
            "not_a_solver_result": True,
            "derived_method": DERIVED_METHOD,
        }

    pairs: list[dict[str, Any]] = []
    for from_tier, to_tier in _ordered_pairs(list(tier_summaries), allow_fake=allow_fake):
        s_from = tier_summaries[from_tier]
        s_to = tier_summaries[to_tier]
        n_from = int(s_from["count"])
        n_to = int(s_to["count"])
        confidence = _confidence_grade(n_from, n_to)

        metric_shifts: dict[str, dict[str, Any]] = {}
        for m_name in TRACKED_METRICS:
            if m_name in s_from["metrics"] and m_name in s_to["metrics"]:
                metric_shifts[m_name] = _shift_entry(
                    s_from["metrics"][m_name],
                    s_to["metrics"][m_name],
                    confidence,
                )

        param_shifts: dict[str, dict[str, Any]] = {}
        shared_params = sorted(set(s_from["params"]) & set(s_to["params"]))
        for p_name in shared_params:
            param_shifts[p_name] = _shift_entry(
                s_from["params"][p_name],
                s_to["params"][p_name],
                confidence,
            )

        band_bucket = _pair_band_note(s_from["bands"], s_to["bands"])
        hints = _build_pre_compensation_hints(from_tier, to_tier, metric_shifts, confidence)
        pairs.append({
            "from_tier": from_tier,
            "to_tier": to_tier,
            "n_from": n_from,
            "n_to": n_to,
            "confidence": confidence,
            "band_bucket": band_bucket,
            "metric_shifts": metric_shifts,
            "param_shifts": param_shifts,
            "pre_compensation_hints": hints,
            "derived": True,
            "not_a_solver_result": True,
            "derived_method": DERIVED_METHOD,
        })

    return {
        "schema": SCHEMA,
        "derived": True,
        "not_a_solver_result": True,
        "derived_method": DERIVED_METHOD,
        "template": tpl,
        "allow_fake": bool(allow_fake),
        "include_unverified": bool(include_unverified),
        "facets_considered": considered,
        "excluded_fake": excluded_fake,
        "tier_summaries": tier_summaries,
        "pairs": pairs,
    }


class FidelityBiasAnalyzer:
    """AnalyzerPlugin wrapper for cross-fidelity bias profiling."""

    id = "fidelity_bias"
    version = "1"
    optional: tuple[str, ...] = ()
    summary = "Cross-fidelity systematic median/IQR bias profiling (openEMS/helm vs HFSS vs VNA)."

    def run(self, store: Store, **kwargs: Any) -> dict[str, Any]:
        template = str(kwargs.get("template") or "").strip()
        if not template:
            raise ValueError("fidelity_bias requires 'template'")
        raw_max = kwargs.get("max_points", kwargs.get("limit", 5000))
        if isinstance(raw_max, bool):
            raise ValueError("max_points must be an integer, not bool")
        return build_fidelity_bias_profile(
            store,
            template,
            allow_fake=bool(kwargs.get("allow_fake", False)),
            include_unverified=bool(kwargs.get("include_unverified", False)),
            max_points=int(raw_max),
        )


fidelity_bias_analyzer = FidelityBiasAnalyzer()

__all__ = [
    "CANONICAL_TIERS",
    "DERIVED_METHOD",
    "FidelityBiasAnalyzer",
    "SCHEMA",
    "TRACKED_METRICS",
    "build_fidelity_bias_profile",
    "fidelity_bias_analyzer",
]
