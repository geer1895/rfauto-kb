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

import re
from typing import Any

from .memory import _bands_overlap, _normalize_tpl, _note_columns, _parse_band, _scope_matches
from .store import Store
from .textutil import meaningful, tokenize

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
