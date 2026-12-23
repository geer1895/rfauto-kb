"""Bitemporal conflict detection and fidelity ranking for design notes.

Design notes live on two timelines:
- **System / record time** (``created_at``, ``updated_at``, ``invalid_at``):
  when the library learned or retired the note.
- **Event / validity time** (``event_time``, ``valid_from``, ``valid_until``):
  when the underlying simulation or measurement actually occurred.

This module provides deterministic, non-destructive conflict detection across
approved (or all) design notes. It never mutates or deletes rows; callers and
human reviewers decide whether to supersede an older note.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .causal_graph import nda_asset_ids
from .memory import _bands_overlap, _normalize_tpl, _note_columns, _parse_band, _scope_matches
from .store import Store
from .textutil import meaningful, tokenize

PATENT_DISCLAIMER = (
    "Local prior-art retrieval aid only; not a legal opinion, patentability ruling, or FTO clearance."
)

# Canonical fidelity hierarchy (higher number = stronger physical authority).
FIDELITY_RANK: dict[str, int] = {
    "fake": 0,
    "surrogate": 1,
    "openems": 2,
    "fem": 3,
    "hfss": 3,
    "cst": 3,
    "ads": 3,
    "sonnet": 3,
    "em": 3,
    "measured": 4,
    "vna": 4,
}

_TIER_ALIASES: dict[str, str] = {
    "measurement": "measured",
    "bench": "measured",
    "lab": "measured",
    "vna_measurement": "vna",
    "open_ems": "openems",
    "synthetic": "fake",
    "mock": "fake",
    "dummy": "fake",
}

_DIR_POS_EN: tuple[str, ...] = (
    "too high",
    "higher",
    "increase",
    "increases",
    "increased",
    "increasing",
    "raise",
    "lengthen",
    "longer",
    "widen",
    "wider",
)
_DIR_NEG_EN: tuple[str, ...] = (
    "too low",
    "lower",
    "decrease",
    "decreases",
    "decreased",
    "decreasing",
    "reduce",
    "shorten",
    "shorter",
    "narrow",
    "narrower",
)
_DIR_POS_ZH: tuple[str, ...] = ("偏高", "增大", "上移", "加长", "变长", "提高", "增加", "升高")
_DIR_NEG_ZH: tuple[str, ...] = ("偏低", "减小", "下移", "缩短", "变短", "降低", "减少")

_NEC_NEG_EN: tuple[str, ...] = (
    "not needed",
    "not required",
    "not necessary",
    "need not",
    "no need",
    "unnecessary",
    "avoid",
)
_NEC_POS_EN: tuple[str, ...] = (
    "needed",
    "required",
    "necessary",
    "must",
    "essential",
)
_NEC_NEG_ZH: tuple[str, ...] = ("不需要", "无需", "不必", "不用", "避免")
_NEC_POS_ZH: tuple[str, ...] = ("需要", "必须", "必需")


def _compile_en(phrases: tuple[str, ...]) -> re.Pattern[str]:
    ordered = sorted(phrases, key=len, reverse=True)
    return re.compile(r"\b(?:" + "|".join(re.escape(p) for p in ordered) + r")\b", re.IGNORECASE)


_DIR_POS_EN_RE = _compile_en(_DIR_POS_EN)
_DIR_NEG_EN_RE = _compile_en(_DIR_NEG_EN)
_NEC_NEG_EN_RE = _compile_en(_NEC_NEG_EN)
_NEC_POS_EN_RE = _compile_en(_NEC_POS_EN)

_UNIT_MAP: dict[str, str] = {
    "mm": "mm",
    "mil": "mil",
    "ghz": "ghz",
    "mhz": "mhz",
    "db": "db",
    "ohm": "ohm",
    "ohms": "ohm",
    "ω": "ohm",
    "Ω": "ohm",
    "deg": "deg",
    "°": "deg",
    "%": "%",
}

_NUMERIC_RE = re.compile(
    r"(?<![A-Za-z0-9_.])([+-]?\d+(?:\.\d+)?)\s*(mm|mil|ghz|mhz|db|ohms?|Ω|ω|deg|°|%)(?![A-Za-z0-9_])",
    re.IGNORECASE,
)

# Tokens corresponding to direction/necessity cues excluded from topic overlap.
_CUE_NOISE_WORDS: frozenset[str] = frozenset({
    "higher", "lower", "high", "low", "too",
    "increase", "increases", "increased", "increasing",
    "decrease", "decreases", "decreased", "decreasing",
    "raise", "reduce", "lengthen", "shorten", "longer", "shorter",
    "widen", "narrow", "wider", "narrower",
    "needed", "need", "required", "necessary", "unnecessary",
    "must", "essential", "avoid", "not", "no",
    "偏高", "偏低", "增大", "减小", "上移", "下移", "加长", "缩短",
    "变长", "变短", "提高", "降低", "增加", "减少", "升高",
    "需要", "必须", "必需", "避免", "无需", "不必", "不用",
    "偏", "高", "低", "增", "减", "大", "小", "上", "下", "移",
    "长", "短", "提", "降", "加", "缩", "需", "要", "必", "须", "避", "免",
    "无", "不", "用",
    "mm", "mil", "ghz", "mhz", "db", "ohm", "ohms", "deg",
})


def normalize_fidelity_tier(tier: str | None) -> str:
    """Normalize a fidelity tier string to a canonical lowercase key, or ``""``."""
    raw = str(tier or "").strip().lower()
    if not raw:
        return ""
    if raw in FIDELITY_RANK:
        return raw
    if raw in _TIER_ALIASES:
        return _TIER_ALIASES[raw]
    # Check delimited tokens so 'openems' is never misread as 'em'.
    tokens = [tok for tok in re.split(r"[^a-z0-9]+", raw) if tok]
    best_tier = ""
    best_rank = -1
    for tok in tokens:
        cand = _TIER_ALIASES.get(tok, tok)
        if cand in FIDELITY_RANK and FIDELITY_RANK[cand] > best_rank:
            best_tier = cand
            best_rank = FIDELITY_RANK[cand]
    return best_tier


def fidelity_rank(tier: str | None) -> int:
    """Return numeric fidelity rank (``-1`` when unknown/empty)."""
    norm = normalize_fidelity_tier(tier)
    return FIDELITY_RANK.get(norm, -1)


def _direction_cues(text: str) -> tuple[list[str], list[str]]:
    pos: list[str] = [m.group(0).lower() for m in _DIR_POS_EN_RE.finditer(text)]
    neg: list[str] = [m.group(0).lower() for m in _DIR_NEG_EN_RE.finditer(text)]
    for cue in _DIR_POS_ZH:
        if cue in text:
            pos.append(cue)
    for cue in _DIR_NEG_ZH:
        if cue in text:
            neg.append(cue)
    return sorted(set(pos)), sorted(set(neg))


def _necessity_cues(text: str) -> tuple[list[str], list[str]]:
    neg: list[str] = []
    pos: list[str] = []

    def _mask_en(match: re.Match[str]) -> str:
        neg.append(match.group(0).lower())
        return " " * len(match.group(0))

    masked = _NEC_NEG_EN_RE.sub(_mask_en, text)
    for cue in _NEC_NEG_ZH:
        if cue in masked:
            neg.append(cue)
            masked = masked.replace(cue, " ")

    for match in _NEC_POS_EN_RE.finditer(masked):
        pos.append(match.group(0).lower())
    for cue in _NEC_POS_ZH:
        if cue in masked:
            pos.append(cue)

    return sorted(set(pos)), sorted(set(neg))


def _extract_numeric_claims(text: str) -> dict[str, list[float]]:
    out: dict[str, list[float]] = {}
    for match in _NUMERIC_RE.finditer(text):
        num_str = match.group(1)
        start = match.start(1)
        # In ranges like "2.3-2.5 GHz", do not treat the hyphen as a minus sign.
        if num_str.startswith("-") and start > 0 and text[start - 1].isdigit():
            num_str = num_str[1:]
        try:
            val = float(num_str)
        except ValueError:
            continue
        unit_raw = match.group(2)
        unit = _UNIT_MAP.get(unit_raw.lower(), _UNIT_MAP.get(unit_raw, unit_raw.lower()))
        out.setdefault(unit, []).append(val)
    return out


def _numbers_conflict(v1: float, v2: float, unit: str) -> tuple[bool, float, float]:
    abs_diff = abs(v1 - v2)
    denom = max(abs(v1), abs(v2), 1e-12)
    rel_diff = abs_diff / denom
    min_abs = 2.0 if unit == "db" else 0.5
    return (rel_diff > 0.15 and abs_diff >= min_abs), rel_diff, abs_diff


def _find_numeric_conflicts(
    nums_a: dict[str, list[float]],
    nums_b: dict[str, list[float]],
) -> list[dict[str, Any]]:
    conflicts: list[dict[str, Any]] = []
    for unit in sorted(set(nums_a) & set(nums_b)):
        vals_a = sorted(set(nums_a[unit]))
        vals_b = sorted(set(nums_b[unit]))
        # Values that agree within threshold across notes are shared references (e.g. "at 2.4 GHz").
        unmatched_a = [
            va for va in vals_a if all(_numbers_conflict(va, vb, unit)[0] for vb in vals_b)
        ]
        unmatched_b = [
            vb for vb in vals_b if all(_numbers_conflict(va, vb, unit)[0] for va in vals_a)
        ]
        for va in unmatched_a:
            for vb in unmatched_b:
                bad, rel_diff, abs_diff = _numbers_conflict(va, vb, unit)
                if bad:
                    conflicts.append({
                        "type": "numeric_conflict",
                        "unit": unit,
                        "value_a": va,
                        "value_b": vb,
                        "abs_diff": round(abs_diff, 4),
                        "rel_diff": round(rel_diff, 4),
                    })
                    break
            else:
                continue
            break
    return conflicts


def _topic_keywords(text: str) -> set[str]:
    toks = tokenize(str(text or ""))
    filtered = [t for t in (meaningful(toks) or toks) if t not in _CUE_NOISE_WORDS]
    # Filter pure numeric tokens.
    return {t for t in filtered if not re.fullmatch(r"\d+(?:\.\d+)?", t)}


def _note_event_time(note: dict[str, Any]) -> str:
    return str(
        note.get("event_time")
        or note.get("valid_from")
        or note.get("valid_at")
        or note.get("created_at")
        or ""
    )


def _read_notes(store: Store, *, include_resolved: bool) -> list[dict[str, Any]]:
    cols = _note_columns(store)
    select_cols = [
        "note_id",
        "scope_template",
        "scope_band",
        "claim",
        "status",
        "origin",
        "model",
        "valid_at",
        "invalid_at",
        "superseded_by",
        "reason",
        "created_at",
        "updated_at",
    ]
    for optional_col in ("valid_from", "valid_until", "event_time", "fidelity_tier", "validated_count", "refuted_count"):
        if optional_col in cols:
            select_cols.append(optional_col)

    sql = f"SELECT {', '.join(select_cols)} FROM design_notes ORDER BY created_at, rowid"
    notes: list[dict[str, Any]] = []
    for row in store.conn.execute(sql):
        item = dict(row)
        item.setdefault("valid_from", item.get("valid_at"))
        item.setdefault("valid_until", item.get("invalid_at"))
        item["event_time"] = _note_event_time(item)
        item["fidelity_tier"] = normalize_fidelity_tier(item.get("fidelity_tier"))
        item["validated_count"] = int(item.get("validated_count") or 0)
        item["refuted_count"] = int(item.get("refuted_count") or 0)
        if not include_resolved:
            if item.get("status") != "approved":
                continue
            if item.get("invalid_at") or item.get("valid_until") or item.get("superseded_by"):
                continue
        notes.append(item)
    return notes


def detect_note_conflicts(
    store: Store,
    *,
    template: str = "",
    band: str = "",
    include_resolved: bool = False,
) -> dict[str, Any]:
    """Detect deterministic contradictions and fidelity overlaps among design notes.

    Never deletes or mutates any note. Always marks the result with
    ``derived=True`` and ``not_a_solver_result=True``.
    """
    notes = _read_notes(store, include_resolved=include_resolved)

    wanted_tpl = _normalize_tpl(template) if template else ""
    wanted_band = _parse_band(band) if band else None

    scoped_notes: list[dict[str, Any]] = []
    for note in notes:
        if wanted_tpl and not _scope_matches(str(note.get("scope_template") or ""), wanted_tpl):
            continue
        if wanted_band is not None:
            nb = _parse_band(str(note.get("scope_band") or ""))
            if nb is not None and not _bands_overlap(nb, wanted_band):
                continue
        scoped_notes.append(note)

    # Precompute features per note once.
    features: list[dict[str, Any]] = []
    for note in scoped_notes:
        claim = str(note.get("claim") or "")
        dir_pos, dir_neg = _direction_cues(claim)
        nec_pos, nec_neg = _necessity_cues(claim)
        features.append({
            "norm_tpl": _normalize_tpl(str(note.get("scope_template") or "")),
            "parsed_band": _parse_band(str(note.get("scope_band") or "")),
            "dir_pos": dir_pos,
            "dir_neg": dir_neg,
            "nec_pos": nec_pos,
            "nec_neg": nec_neg,
            "nums": _extract_numeric_claims(claim),
            "keywords": _topic_keywords(claim),
            "rank": fidelity_rank(note.get("fidelity_tier")),
            "sort_key": (
                str(note.get("event_time") or ""),
                str(note.get("created_at") or ""),
                str(note.get("note_id") or ""),
            ),
        })

    conflicts: list[dict[str, Any]] = []
    n = len(scoped_notes)
    for i in range(n):
        fa = features[i]
        na = scoped_notes[i]
        for j in range(i + 1, n):
            fb = features[j]
            nb = scoped_notes[j]

            # Band compatibility check.
            if fa["parsed_band"] is not None and fb["parsed_band"] is not None:
                if not _bands_overlap(fa["parsed_band"], fb["parsed_band"]):
                    continue

            shared_kw = sorted(fa["keywords"] & fb["keywords"])
            both_have_tpl = bool(fa["norm_tpl"] and fb["norm_tpl"])
            if both_have_tpl:
                if not _scope_matches(fa["norm_tpl"], fb["norm_tpl"]):
                    continue
            else:
                if not shared_kw:
                    continue

            # Order pair chronologically by event_time (fallback valid_from / created_at).
            if fa["sort_key"] <= fb["sort_key"]:
                older, fo = na, fa
                newer, fn = nb, fb
            else:
                older, fo = nb, fb
                newer, fn = na, fa

            reasons: list[str] = []
            details: list[dict[str, Any]] = []

            # 1. Direction contradiction (EN/ZH).
            dir_opp_1 = bool(fo["dir_pos"] and fn["dir_neg"] and not fo["dir_neg"] and not fn["dir_pos"])
            dir_opp_2 = bool(fo["dir_neg"] and fn["dir_pos"] and not fo["dir_pos"] and not fn["dir_neg"])
            if dir_opp_1 or dir_opp_2:
                reasons.append("direction_conflict")
                details.append({
                    "type": "direction_conflict",
                    "older_cues": fo["dir_pos"] if dir_opp_1 else fo["dir_neg"],
                    "newer_cues": fn["dir_neg"] if dir_opp_1 else fn["dir_pos"],
                })

            # 2. Necessity contradiction (EN/ZH).
            nec_opp_1 = bool(fo["nec_pos"] and fn["nec_neg"] and not fo["nec_neg"] and not fn["nec_pos"])
            nec_opp_2 = bool(fo["nec_neg"] and fn["nec_pos"] and not fo["nec_pos"] and not fn["nec_neg"])
            if nec_opp_1 or nec_opp_2:
                reasons.append("necessity_conflict")
                details.append({
                    "type": "necessity_conflict",
                    "older_cues": fo["nec_pos"] if nec_opp_1 else fo["nec_neg"],
                    "newer_cues": fn["nec_neg"] if nec_opp_1 else fn["nec_pos"],
                })

            # 3. Conflicting numeric claims.
            num_conflicts = _find_numeric_conflicts(fo["nums"], fn["nums"])
            if num_conflicts:
                reasons.append("numeric_conflict")
                details.extend(num_conflicts)

            # 4. Higher-fidelity upgrade or refuted older note in overlapping scope.
            allow_overlap_signal = both_have_tpl or len(shared_kw) >= 2
            fidelity_upgrade = (
                allow_overlap_signal and fn["rank"] > fo["rank"] and fn["rank"] > 0
            )
            older_refuted = allow_overlap_signal and int(older.get("refuted_count") or 0) > 0
            if fidelity_upgrade:
                reasons.append("fidelity_upgrade")
                details.append({
                    "type": "fidelity_upgrade",
                    "older_tier": older["fidelity_tier"],
                    "newer_tier": newer["fidelity_tier"],
                    "older_rank": fo["rank"],
                    "newer_rank": fn["rank"],
                })
            if older_refuted:
                reasons.append("older_refuted")
                details.append({
                    "type": "older_refuted",
                    "older_refuted_count": int(older.get("refuted_count") or 0),
                })

            if not reasons:
                continue

            suggested_action = (
                "supersede_older" if (fidelity_upgrade or older_refuted) else "human_review"
            )
            conflicts.append({
                "older_note_id": str(older["note_id"]),
                "newer_note_id": str(newer["note_id"]),
                "older_event_time": str(older.get("event_time") or ""),
                "newer_event_time": str(newer.get("event_time") or ""),
                "older_fidelity_tier": str(older.get("fidelity_tier") or ""),
                "newer_fidelity_tier": str(newer.get("fidelity_tier") or ""),
                "older_claim": str(older.get("claim") or ""),
                "newer_claim": str(newer.get("claim") or ""),
                "scope_template": str(newer.get("scope_template") or older.get("scope_template") or ""),
                "scope_band": str(newer.get("scope_band") or older.get("scope_band") or ""),
                "reasons": reasons,
                "details": details,
                "suggested_action": suggested_action,
                "shared_keywords": shared_kw,
            })

    return {
        "conflicts": conflicts,
        "n_notes_scanned": len(scoped_notes),
        "n_conflicts": len(conflicts),
        "derived": True,
        "not_a_solver_result": True,
    }


# ---------------------------------------------------------------------------
# Wave W11: Closed-interval arithmetic predicate DRC
# ---------------------------------------------------------------------------

_EXTRA_UNIT_MAP: dict[str, str] = {
    **_UNIT_MAP,
    "um": "um",
    "μm": "um",
    "µm": "um",
    "ns": "ns",
    "ps": "ps",
    "khz": "khz",
    "hz": "hz",
}

_UNIT_PATTERN = r"(?:mm|mil|um|μm|µm|ghz|mhz|khz|hz|db|ohms?|Ω|ω|deg|°|ns|ps|%)"
_NUM_PATTERN = r"[+-]?\d+(?:\.\d+)?"

_INTERVAL_PARAM_PREFIX_RE = re.compile(
    r"^\s*([A-Za-z_][A-Za-z0-9_.\-]{0,48})\s*(?::|=)?\s*"
)

_TOL_RE = re.compile(
    rf"({_NUM_PATTERN})\s*(?:\+/-|±|\+-)\s*({_NUM_PATTERN})\s*({_UNIT_PATTERN})?(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
_BRACKET_RE = re.compile(
    rf"\[\s*({_NUM_PATTERN})\s*,\s*({_NUM_PATTERN})\s*\]\s*({_UNIT_PATTERN})?(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
_BETWEEN_RE = re.compile(
    rf"\bbetween\s+({_NUM_PATTERN})\s+and\s+({_NUM_PATTERN})\s*({_UNIT_PATTERN})?(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
_RANGE_RE = re.compile(
    rf"(?<![A-Za-z0-9_.])({_NUM_PATTERN})\s*(?:-|–|to)\s*({_NUM_PATTERN})\s*({_UNIT_PATTERN})(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
_INEQ_RE = re.compile(
    rf"(>=|<=|≥|≤|>|<|at\s+least|at\s+most|min|max)\s*({_NUM_PATTERN})\s*({_UNIT_PATTERN})?(?![A-Za-z0-9_])",
    re.IGNORECASE,
)


def _norm_unit(unit: str | None) -> str:
    raw = str(unit or "").strip()
    if not raw:
        return ""
    return _EXTRA_UNIT_MAP.get(raw.lower(), _EXTRA_UNIT_MAP.get(raw, raw.lower()))


def _norm_param(param: str | None) -> str:
    raw = str(param or "").strip().lower()
    if not raw:
        return ""
    raw = re.sub(r"[^a-z0-9_]+", "_", raw).strip("_")
    return raw


def _nda_note_ids(store: Store, nda_assets: set[str]) -> set[str]:
    if not nda_assets:
        return set()
    try:
        rows = store.conn.execute(
            "SELECT DISTINCT note_id, asset_id FROM design_note_evidence"
        ).fetchall()
    except Exception:
        return set()
    return {str(row[0]) for row in rows if row and str(row[1]) in nda_assets}


@dataclass(frozen=True, slots=True)
class Interval:
    """Closed real interval ``[lo, hi]`` with Moore interval arithmetic."""

    lo: float
    hi: float
    unit: str = ""

    def __post_init__(self) -> None:
        lo_f = float(self.lo)
        hi_f = float(self.hi)
        if math.isnan(lo_f) or math.isnan(hi_f):
            raise ValueError("interval bounds must not be NaN")
        if lo_f > hi_f:
            raise ValueError(f"invalid interval [{lo_f}, {hi_f}]: lo > hi")
        object.__setattr__(self, "lo", lo_f)
        object.__setattr__(self, "hi", hi_f)
        object.__setattr__(self, "unit", _norm_unit(self.unit))

    def _check_unit(self, other: Interval) -> str:
        if self.unit and other.unit and self.unit != other.unit:
            raise ValueError(f"incompatible interval units: {self.unit!r} vs {other.unit!r}")
        return self.unit or other.unit

    @property
    def is_bounded(self) -> bool:
        return math.isfinite(self.lo) and math.isfinite(self.hi)

    @property
    def width(self) -> float:
        return self.hi - self.lo

    @property
    def midpoint(self) -> float | None:
        if not self.is_bounded:
            return None
        return 0.5 * (self.lo + self.hi)

    def contains(self, value: float) -> bool:
        v = float(value)
        return not math.isnan(v) and self.lo <= v <= self.hi

    def overlaps(self, other: Interval) -> bool:
        self._check_unit(other)
        return max(self.lo, other.lo) <= min(self.hi, other.hi)

    def is_subset_of(self, other: Interval) -> bool:
        self._check_unit(other)
        return other.lo <= self.lo and self.hi <= other.hi

    def intersect(self, other: Interval) -> Interval | None:
        unit = self._check_unit(other)
        lo = max(self.lo, other.lo)
        hi = min(self.hi, other.hi)
        if lo > hi:
            return None
        return Interval(lo, hi, unit=unit)

    def union_hull(self, other: Interval) -> Interval:
        unit = self._check_unit(other)
        return Interval(min(self.lo, other.lo), max(self.hi, other.hi), unit=unit)

    def union(self, other: Interval) -> list[Interval]:
        unit = self._check_unit(other)
        if max(self.lo, other.lo) <= min(self.hi, other.hi):
            return [Interval(min(self.lo, other.lo), max(self.hi, other.hi), unit=unit)]
        return sorted([Interval(self.lo, self.hi, unit=unit), Interval(other.lo, other.hi, unit=unit)], key=lambda x: (x.lo, x.hi))

    def __add__(self, other: Interval | float | int) -> Interval:
        if isinstance(other, (int, float)):
            return Interval(self.lo + float(other), self.hi + float(other), unit=self.unit)
        unit = self._check_unit(other)
        return Interval(self.lo + other.lo, self.hi + other.hi, unit=unit)

    def __sub__(self, other: Interval | float | int) -> Interval:
        if isinstance(other, (int, float)):
            return Interval(self.lo - float(other), self.hi - float(other), unit=self.unit)
        unit = self._check_unit(other)
        return Interval(self.lo - other.hi, self.hi - other.lo, unit=unit)

    def __mul__(self, other: Interval | float | int) -> Interval:
        if isinstance(other, (int, float)):
            c = float(other)
            if c >= 0:
                return Interval(self.lo * c, self.hi * c, unit=self.unit)
            return Interval(self.hi * c, self.lo * c, unit=self.unit)
        unit = self.unit if not other.unit else (other.unit if not self.unit else "")
        products = [self.lo * other.lo, self.lo * other.hi, self.hi * other.lo, self.hi * other.hi]
        return Interval(min(products), max(products), unit=unit)

    def __truediv__(self, other: Interval | float | int) -> Interval:
        if isinstance(other, (int, float)):
            c = float(other)
            if c == 0.0:
                raise ZeroDivisionError("division by zero scalar")
            return self.__mul__(1.0 / c)
        if other.contains(0.0):
            raise ZeroDivisionError(f"division by interval containing zero: [{other.lo}, {other.hi}]")
        inv = Interval(1.0 / other.hi, 1.0 / other.lo, unit="")
        out = self.__mul__(inv)
        if self.unit and other.unit and self.unit == other.unit:
            return Interval(out.lo, out.hi, unit="")
        return Interval(out.lo, out.hi, unit=self.unit)

    def to_dict(self) -> dict[str, Any]:
        return {
            "lo": self.lo if math.isfinite(self.lo) else None,
            "hi": self.hi if math.isfinite(self.hi) else None,
            "lo_inf": self.lo == -math.inf,
            "hi_inf": self.hi == math.inf,
            "unit": self.unit,
            "width": self.width if self.is_bounded else None,
        }


def parse_interval_predicate(
    text: str,
    *,
    default_unit: str = "",
    param: str = "",
) -> dict[str, Any] | None:
    """Parse a single closed-interval predicate expression.

    Supports ``x +/- tol [unit]``, ``[lo, hi] [unit]``, ``between lo and hi``,
    ``lo-hi unit``, and ``>=/<=/>/<`` (plus ``at least`` / ``at most``).
    """
    raw = str(text or "").strip()
    if not raw:
        return None
    inferred_param = _norm_param(param)
    body = raw
    if not inferred_param:
        pm = _INTERVAL_PARAM_PREFIX_RE.match(raw)
        if pm:
            cand = pm.group(1)
            if cand.lower() not in {"between", "at", "min", "max"}:
                rest = raw[pm.end():].lstrip()
                if rest and (rest[0] in "[+-<>≥≤0123456789" or rest.lower().startswith(("between ", "at ", "min ", "max "))):
                    inferred_param = _norm_param(cand)
                    body = rest

    def _finish(iv: Interval, op: str) -> dict[str, Any]:
        return {
            "param": inferred_param,
            "interval": iv,
            "operator": op,
            "raw": raw,
        }

    m = _TOL_RE.search(body)
    if m:
        center = float(m.group(1))
        tol = abs(float(m.group(2)))
        unit = _norm_unit(m.group(3) or default_unit)
        return _finish(Interval(center - tol, center + tol, unit=unit), "+/-")

    m = _BRACKET_RE.search(body)
    if m:
        a, b = float(m.group(1)), float(m.group(2))
        lo, hi = (a, b) if a <= b else (b, a)
        unit = _norm_unit(m.group(3) or default_unit)
        return _finish(Interval(lo, hi, unit=unit), "[]")

    m = _BETWEEN_RE.search(body)
    if m:
        a, b = float(m.group(1)), float(m.group(2))
        lo, hi = (a, b) if a <= b else (b, a)
        unit = _norm_unit(m.group(3) or default_unit)
        return _finish(Interval(lo, hi, unit=unit), "between")

    m = _RANGE_RE.search(body)
    if m:
        a, b = float(m.group(1)), float(m.group(2))
        lo, hi = (a, b) if a <= b else (b, a)
        unit = _norm_unit(m.group(3) or default_unit)
        return _finish(Interval(lo, hi, unit=unit), "range")

    m = _INEQ_RE.search(body)
    if m:
        op_raw = re.sub(r"\s+", " ", m.group(1).lower())
        val = float(m.group(2))
        unit = _norm_unit(m.group(3) or default_unit)
        if op_raw in {">=", "≥", ">", "at least", "min"}:
            return _finish(Interval(val, math.inf, unit=unit), ">=" if op_raw != ">" else ">")
        return _finish(Interval(-math.inf, val, unit=unit), "<=" if op_raw != "<" else "<")

    return None


def _split_clauses(text: str) -> list[str]:
    """Split text on ``;``, ``\\n``, or commas outside ``[...]`` brackets."""
    clauses: list[str] = []
    buf: list[str] = []
    depth = 0
    for ch in text:
        if ch == "[":
            depth += 1
        elif ch == "]" and depth > 0:
            depth -= 1
        if depth == 0 and ch in ";\n,":
            item = "".join(buf).strip()
            if item:
                clauses.append(item)
            buf = []
        else:
            buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        clauses.append(tail)
    return clauses


def extract_interval_predicates(text: str) -> list[dict[str, Any]]:
    """Extract all parseable interval predicates from a free-text note or rule."""
    out: list[dict[str, Any]] = []
    for clause in _split_clauses(str(text or "")):
        parsed = parse_interval_predicate(clause)
        if parsed is not None:
            out.append(parsed)
    return out


def _coerce_predicate_item(item: Mapping[str, Any], idx: int) -> tuple[dict[str, Any] | None, bool]:
    if bool(item.get("nda", False)):
        return None, True
    src_id = str(item.get("source_id") or item.get("id") or f"pred_{idx}")
    param = _norm_param(str(item.get("param") or ""))
    unit = _norm_unit(str(item.get("unit") or ""))
    raw = str(item.get("expr") or item.get("predicate") or item.get("raw") or "")
    iv_obj = item.get("interval")
    iv: Interval | None = None
    op = str(item.get("operator") or "")
    if isinstance(iv_obj, Interval):
        iv = iv_obj
        if unit and not iv.unit:
            iv = Interval(iv.lo, iv.hi, unit=unit)
    elif raw:
        parsed = parse_interval_predicate(raw, default_unit=unit, param=param)
        if parsed is not None:
            iv = parsed["interval"]
            param = param or parsed["param"]
            op = op or parsed["operator"]
    elif "lo" in item or "hi" in item:
        lo_raw = item.get("lo")
        hi_raw = item.get("hi")
        lo = -math.inf if lo_raw is None else float(lo_raw)
        hi = math.inf if hi_raw is None else float(hi_raw)
        iv = Interval(lo, hi, unit=unit)
        op = op or "[]"
    if iv is None:
        return None, False
    return {
        "source_id": src_id,
        "param": param,
        "interval": iv,
        "operator": op,
        "raw": raw or f"[{iv.lo}, {iv.hi}] {iv.unit}".strip(),
        "scope_template": _normalize_tpl(str(item.get("scope_template") or "")),
        "parsed_band": _parse_band(str(item.get("scope_band") or "")),
        "keywords": _topic_keywords(f"{param} {raw}"),
        "from_store": False,
    }, False


def _classify_interval_pair(ia: Interval, ib: Interval) -> tuple[str, Interval | None]:
    inter = ia.intersect(ib)
    if inter is None:
        return "disjoint_contradiction", None
    if ia.is_subset_of(ib) or ib.is_subset_of(ia):
        return "consistent_subset", inter
    return "partial_overlap_tightening", inter


def check_interval_predicate_drc(
    store: Store | None = None,
    *,
    predicates: Sequence[Mapping[str, Any]] | None = None,
    template: str = "",
    band: str = "",
    include_resolved: bool = False,
) -> dict[str, Any]:
    """Run non-destructive closed-interval predicate DRC across notes/rules.

    Detects ``disjoint_contradiction``, ``partial_overlap_tightening``, and
    ``consistent_subset`` pairs while hard-excluding ``roots.nda = 1`` notes.
    """
    records: list[dict[str, Any]] = []
    n_nda_excluded = 0

    if store is not None:
        nda_assets = nda_asset_ids(store)
        blocked_notes = _nda_note_ids(store, nda_assets)
        notes = _read_notes(store, include_resolved=include_resolved)
        wanted_tpl = _normalize_tpl(template) if template else ""
        wanted_band = _parse_band(band) if band else None
        for note in notes:
            nid = str(note["note_id"])
            if nid in blocked_notes:
                n_nda_excluded += 1
                continue
            if wanted_tpl and not _scope_matches(str(note.get("scope_template") or ""), wanted_tpl):
                continue
            nb = _parse_band(str(note.get("scope_band") or ""))
            if wanted_band is not None and nb is not None and not _bands_overlap(nb, wanted_band):
                continue
            claim = str(note.get("claim") or "")
            ntpl = _normalize_tpl(str(note.get("scope_template") or ""))
            nkw = _topic_keywords(claim)
            for p_idx, parsed in enumerate(extract_interval_predicates(claim)):
                records.append({
                    "source_id": f"{nid}#{p_idx}",
                    "note_id": nid,
                    "param": parsed["param"],
                    "interval": parsed["interval"],
                    "operator": parsed["operator"],
                    "raw": parsed["raw"],
                    "scope_template": ntpl,
                    "parsed_band": nb,
                    "keywords": nkw | (_topic_keywords(parsed["param"]) if parsed["param"] else set()),
                    "from_store": True,
                })

    if predicates:
        for idx, item in enumerate(predicates):
            rec, was_nda = _coerce_predicate_item(item, idx)
            if was_nda:
                n_nda_excluded += 1
                continue
            if rec is not None:
                records.append(rec)

    findings: list[dict[str, Any]] = []
    n_disjoint = 0
    n_partial = 0
    n_subset = 0
    n = len(records)

    for i in range(n):
        ra = records[i]
        ia: Interval = ra["interval"]
        for j in range(i + 1, n):
            rb = records[j]
            ib: Interval = rb["interval"]
            if ra["source_id"] == rb["source_id"]:
                continue
            if ra.get("note_id") and ra.get("note_id") == rb.get("note_id") and ra["param"] != rb["param"]:
                continue
            if ia.unit and ib.unit and ia.unit != ib.unit:
                continue
            # Require compatible param (if both named) or shared unit/topic.
            if ra["param"] and rb["param"]:
                if ra["param"] != rb["param"]:
                    continue
            elif ra["param"] or rb["param"]:
                continue
            else:
                if not ia.unit or ia.unit != ib.unit:
                    continue
                if ra["from_store"] and rb["from_store"]:
                    shared = ra["keywords"] & rb["keywords"]
                    if not shared:
                        continue
            # Scope compatibility when both come with template or band metadata.
            if ra["scope_template"] and rb["scope_template"]:
                if not _scope_matches(ra["scope_template"], rb["scope_template"]):
                    continue
            if ra["parsed_band"] is not None and rb["parsed_band"] is not None:
                if not _bands_overlap(ra["parsed_band"], rb["parsed_band"]):
                    continue

            status, inter = _classify_interval_pair(ia, ib)
            if status == "disjoint_contradiction":
                n_disjoint += 1
            elif status == "partial_overlap_tightening":
                n_partial += 1
            else:
                n_subset += 1

            findings.append({
                "status": status,
                "param": ra["param"] or rb["param"],
                "unit": ia.unit or ib.unit,
                "source_a": ra["source_id"],
                "source_b": rb["source_id"],
                "interval_a": ia.to_dict(),
                "interval_b": ib.to_dict(),
                "intersection": inter.to_dict() if inter is not None else None,
            })

    # Per-(param, unit) folded feasible intersection summary.
    summary_by_param: dict[str, dict[str, Any]] = {}
    grouped: dict[str, list[Interval]] = {}
    for rec in records:
        iv = rec["interval"]
        key = f"{rec['param'] or '_unnamed'}:{iv.unit}"
        grouped.setdefault(key, []).append(iv)
    for key, ivs in sorted(grouped.items()):
        acc: Interval | None = ivs[0]
        for nxt in ivs[1:]:
            if acc is None:
                break
            acc = acc.intersect(nxt)
        summary_by_param[key] = {
            "count": len(ivs),
            "feasible_intersection": acc.to_dict() if acc is not None else None,
            "consistent": acc is not None,
        }

    return {
        "findings": findings,
        "n_predicates": len(records),
        "n_nda_excluded": n_nda_excluded,
        "n_disjoint": n_disjoint,
        "n_partial_overlap": n_partial,
        "n_consistent_subset": n_subset,
        "summary_by_param": summary_by_param,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }


# ---------------------------------------------------------------------------
# Wave W11: Local patent prior-art element audit (non-legal retrieval aid)
# ---------------------------------------------------------------------------

def _flatten_field_strings(obj: Any, out: list[str], *, max_items: int = 64) -> None:
    if len(out) >= max_items:
        return
    if isinstance(obj, str):
        s = obj.strip()
        if s:
            out.append(s)
    elif isinstance(obj, dict):
        for val in obj.values():
            _flatten_field_strings(val, out, max_items=max_items)
    elif isinstance(obj, list):
        for val in obj:
            _flatten_field_strings(val, out, max_items=max_items)


def _extract_verbatim_excerpt(haystack: str, tokens: Sequence[str], *, max_len: int = 240) -> str:
    text = str(haystack or "").strip()
    if not text:
        return ""
    lower = text.lower()
    best_pos = -1
    for tok in sorted(tokens, key=len, reverse=True):
        if len(tok) < 2:
            continue
        pos = lower.find(tok.lower())
        if pos >= 0 and (best_pos < 0 or pos < best_pos):
            best_pos = pos
    if best_pos < 0:
        return text[:max_len]
    start = max(0, best_pos - 40)
    end = min(len(text), start + max_len)
    return text[start:end].strip()


def audit_patent_prior_art_elements(
    store: Store,
    elements: Sequence[str],
    *,
    max_matches_per_element: int = 5,
    min_score: float = 0.25,
) -> dict[str, Any]:
    """Audit claim feature elements against local non-NDA public assets.

    Strictly a local prior-art retrieval aid — never a legal opinion,
    patentability ruling, or FTO clearance. Hard-excludes ``roots.nda = 1``.
    """
    import json

    clean_elements = [str(e or "").strip() for e in elements if str(e or "").strip()]
    nda_assets = nda_asset_ids(store)

    rows = store.conn.execute(
        "SELECT asset_id, title, text, fields_json FROM assets ORDER BY asset_id"
    ).fetchall()

    public_docs: list[dict[str, Any]] = []
    n_nda_excluded = 0
    for row in rows:
        aid = str(row[0])
        if aid in nda_assets:
            n_nda_excluded += 1
            continue
        title = str(row[1] or "")
        body = str(row[2] or "")
        field_parts: list[str] = []
        raw_fields = row[3]
        if raw_fields:
            try:
                _flatten_field_strings(json.loads(str(raw_fields)), field_parts)
            except Exception:
                pass
        combined = "\n".join(part for part in (title, body, " ".join(field_parts)) if part)
        toks = set(tokenize(combined))
        public_docs.append({
            "asset_id": aid,
            "title": title,
            "combined": combined,
            "combined_lower": combined.lower(),
            "tokens": toks,
        })

    per_element: list[dict[str, Any]] = []
    n_covered = 0

    for idx, elem in enumerate(clean_elements):
        raw_toks = tokenize(elem)
        elem_toks = list(dict.fromkeys(meaningful(raw_toks) or raw_toks))
        elem_tok_set = set(elem_toks)
        elem_lower = elem.lower()

        matches: list[dict[str, Any]] = []
        if elem_tok_set:
            for doc in public_docs:
                hit_toks = sorted(elem_tok_set & doc["tokens"])
                if not hit_toks and elem_lower not in doc["combined_lower"]:
                    continue
                recall = len(hit_toks) / len(elem_tok_set)
                exact_bonus = 0.25 if elem_lower in doc["combined_lower"] else 0.0
                score = min(1.0, recall + exact_bonus)
                if score < min_score:
                    continue
                excerpt = _extract_verbatim_excerpt(doc["combined"], hit_toks or [elem])
                matches.append({
                    "asset_id": doc["asset_id"],
                    "title": doc["title"],
                    "score": round(score, 6),
                    "matched_tokens": hit_toks,
                    "excerpt": excerpt,
                })
            matches.sort(key=lambda m: (-m["score"], m["asset_id"]))
            matches = matches[: max(1, int(max_matches_per_element))]

        covered = bool(matches)
        if covered:
            n_covered += 1
        per_element.append({
            "index": idx,
            "element": elem,
            "tokens": elem_toks,
            "covered": covered,
            "n_matches": len(matches),
            "matches": matches,
        })

    coverage_ratio = round(n_covered / len(clean_elements), 6) if clean_elements else 0.0
    return {
        "elements": per_element,
        "n_elements": len(clean_elements),
        "n_elements_covered": n_covered,
        "element_coverage_ratio": coverage_ratio,
        "n_assets_scanned": len(public_docs),
        "n_nda_excluded_assets": n_nda_excluded,
        "is_legal_opinion": False,
        "disclaimer": PATENT_DISCLAIMER,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }
