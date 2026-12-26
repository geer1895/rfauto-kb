"""Citation-locked side-by-side datasheet and laminate comparison matrix.

Queries recorded assets (plus ``design_facets`` and ``fields_json``) for each
requested part or laminate name and assembles a comparison matrix using ONLY
explicitly recorded values. Missing values are always ``None``; nothing is
interpolated, estimated, or copied across parts.

Every output carries ``derived=True`` and ``not_a_solver_result=True``.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Sequence
from typing import Any

from .store import STATUS_MISSING, Store

_MAX_SNIPPET = 220
_CONFLICT_REL_SPREAD = 0.10
_FLOAT_PAT = r"([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)"

# Canonical metric specifications:
# canonical_name -> (aliases, default_unit, conflict_sensitive)
_METRIC_SPECS: dict[str, tuple[tuple[str, ...], str, bool]] = {
    "dk": (("dk", "er", "eps_r", "epsilon_r", "permittivity", "dielectric_constant"), "", True),
    "df": (("df", "loss_tangent", "tan_d", "tand", "dissipation_factor"), "", True),
    "h_mm": (("h_mm", "thickness_mm", "substrate_thickness_mm", "thickness"), "mm", True),
    "freq_ghz": (("freq_ghz", "frequency_ghz", "f0_ghz"), "GHz", False),
    "f_min_ghz": (("f_min_ghz", "fmin_ghz"), "GHz", False),
    "f_max_ghz": (("f_max_ghz", "fmax_ghz"), "GHz", False),
    "gain_db": (("gain_db", "gain"), "dB", True),
    "nf_db": (("nf_db", "nf", "noise_figure", "noise_figure_db"), "dB", True),
    "p1db_dbm": (("p1db_dbm", "p1db", "op1db_dbm", "op1db"), "dBm", True),
    "oip3_dbm": (("oip3_dbm", "oip3"), "dBm", True),
    "iip3_dbm": (("iip3_dbm", "iip3"), "dBm", True),
    "ip3_dbm": (("ip3_dbm", "ip3"), "dBm", True),
    "s11_min_db": (("s11_min_db", "s11_db", "return_loss_db"), "dB", False),
    "s21_min_db": (("s21_min_db", "s21_db", "insertion_loss_db"), "dB", False),
    "power_w": (("power_w", "pout_w", "power"), "W", True),
    "z0_ohm": (("z0_ohm", "z0", "impedance_ohm", "impedance"), "ohm", True),
    "vswr": (("vswr",), "", True),
    "tg_c": (("tg_c", "tg"), "C", True),
    "cte": (("cte", "cte_ppm_c"), "ppm/C", True),
    "solder_mask_er": (("solder_mask_er", "mask_er", "lpi_er"), "", True),
    "solder_mask_tan_delta": (("solder_mask_tan_delta", "mask_tan_delta", "mask_df", "lpi_df"), "", True),
}

_ALIAS_TO_CANONICAL: dict[str, str] = {
    alias.lower(): canon
    for canon, (aliases, _, _) in _METRIC_SPECS.items()
    for alias in aliases
}

# Unit conversion factors to each metric's canonical unit.
_LENGTH_TO_MM: dict[str, float] = {
    "mm": 1.0,
    "cm": 10.0,
    "m": 1000.0,
    "um": 0.001,
    "µm": 0.001,
    "mil": 0.0254,
    "mils": 0.0254,
    "in": 25.4,
    "inch": 25.4,
}
_FREQ_TO_GHZ: dict[str, float] = {
    "ghz": 1.0,
    "mhz": 1e-3,
    "khz": 1e-6,
    "hz": 1e-9,
}

# Strict text regexes anchored to explicit key/value separators (`=` or `:`).
_TEXT_PATTERNS: list[tuple[str, re.Pattern[str], str]] = [
    (
        "dk",
        re.compile(
            rf"(?<![A-Za-z0-9_])(?:dk|d_k|er|e_r|eps_?r|ε\s*_?\s*r|dielectric\s+constant|permittivity)"
            rf"\s*[:=]\s*{_FLOAT_PAT}(?![A-Za-z0-9_])",
            re.IGNORECASE,
        ),
        "",
    ),
    (
        "df",
        re.compile(
            rf"(?<![A-Za-z0-9_])(?:df|d_f|tan\s*_?\s*[dδ]|tand|loss\s+tangent|dissipation\s+factor)"
            rf"\s*[:=]\s*{_FLOAT_PAT}(?![A-Za-z0-9_])",
            re.IGNORECASE,
        ),
        "",
    ),
    (
        "h_mm",
        re.compile(
            rf"(?<![A-Za-z0-9_])(?:h_mm|thickness_mm|substrate\s+thickness|thickness|height|h)"
            rf"\s*[:=]\s*{_FLOAT_PAT}\s*(mm|cm|um|µm|mils?|inch|in|m)?(?![A-Za-z0-9_])",
            re.IGNORECASE,
        ),
        "mm",
    ),
    (
        "f_min_ghz",
        re.compile(
            rf"(?<![A-Za-z0-9_])(?:f_min_ghz|fmin_ghz|f_min|fmin)"
            rf"\s*[:=]\s*{_FLOAT_PAT}\s*(ghz|mhz|khz|hz)?(?![A-Za-z0-9_])",
            re.IGNORECASE,
        ),
        "GHz",
    ),
    (
        "f_max_ghz",
        re.compile(
            rf"(?<![A-Za-z0-9_])(?:f_max_ghz|fmax_ghz|f_max|fmax)"
            rf"\s*[:=]\s*{_FLOAT_PAT}\s*(ghz|mhz|khz|hz)?(?![A-Za-z0-9_])",
            re.IGNORECASE,
        ),
        "GHz",
    ),
    (
        "freq_ghz",
        re.compile(
            rf"(?<![A-Za-z0-9_])(?:freq_ghz|frequency_ghz|frequency|freq|f0)"
            rf"\s*[:=]\s*{_FLOAT_PAT}\s*(ghz|mhz|khz|hz)?(?![A-Za-z0-9_])",
            re.IGNORECASE,
        ),
        "GHz",
    ),
    (
        "gain_db",
        re.compile(
            rf"(?<![A-Za-z0-9_])(?:gain_db|gain)"
            rf"\s*[:=]\s*{_FLOAT_PAT}\s*(db)?(?![A-Za-z0-9_])",
            re.IGNORECASE,
        ),
        "dB",
    ),
    (
        "nf_db",
        re.compile(
            rf"(?<![A-Za-z0-9_])(?:nf_db|noise\s+figure|nf)"
            rf"\s*[:=]\s*{_FLOAT_PAT}\s*(db)?(?![A-Za-z0-9_])",
            re.IGNORECASE,
        ),
        "dB",
    ),
    (
        "p1db_dbm",
        re.compile(
            rf"(?<![A-Za-z0-9_])(?:p1db_dbm|op1db_dbm|op1db|p1db)"
            rf"\s*[:=]\s*{_FLOAT_PAT}\s*(dbm)?(?![A-Za-z0-9_])",
            re.IGNORECASE,
        ),
        "dBm",
    ),
    (
        "oip3_dbm",
        re.compile(
            rf"(?<![A-Za-z0-9_])(?:oip3_dbm|oip3)"
            rf"\s*[:=]\s*{_FLOAT_PAT}\s*(dbm)?(?![A-Za-z0-9_])",
            re.IGNORECASE,
        ),
        "dBm",
    ),
    (
        "iip3_dbm",
        re.compile(
            rf"(?<![A-Za-z0-9_])(?:iip3_dbm|iip3)"
            rf"\s*[:=]\s*{_FLOAT_PAT}\s*(dbm)?(?![A-Za-z0-9_])",
            re.IGNORECASE,
        ),
        "dBm",
    ),
    (
        "ip3_dbm",
        re.compile(
            rf"(?<![A-Za-z0-9_])(?:ip3_dbm|ip3)"
            rf"\s*[:=]\s*{_FLOAT_PAT}\s*(dbm)?(?![A-Za-z0-9_])",
            re.IGNORECASE,
        ),
        "dBm",
    ),
    (
        "s11_min_db",
        re.compile(
            rf"(?<![A-Za-z0-9_])(?:s11_min_db|s11_db|s11_min|s11|return[_\s]+loss(?:_db)?)"
            rf"\s*[:=]\s*{_FLOAT_PAT}\s*(db)?(?![A-Za-z0-9_])",
            re.IGNORECASE,
        ),
        "dB",
    ),
    (
        "s21_min_db",
        re.compile(
            rf"(?<![A-Za-z0-9_])(?:s21_min_db|s21_db|s21_min|s21|insertion[_\s]+loss(?:_db)?)"
            rf"\s*[:=]\s*{_FLOAT_PAT}\s*(db)?(?![A-Za-z0-9_])",
            re.IGNORECASE,
        ),
        "dB",
    ),
    (
        "power_w",
        re.compile(
            rf"(?<![A-Za-z0-9_])(?:power_w|pout_w|power)"
            rf"\s*[:=]\s*{_FLOAT_PAT}\s*(w|mw)?(?![A-Za-z0-9_])",
            re.IGNORECASE,
        ),
        "W",
    ),
    (
        "z0_ohm",
        re.compile(
            rf"(?<![A-Za-z0-9_])(?:z0_ohm|z_?0|impedance)"
            rf"\s*[:=]\s*{_FLOAT_PAT}\s*(ohm|ohms|Ω)?(?![A-Za-z0-9_])",
            re.IGNORECASE,
        ),
        "ohm",
    ),
    (
        "vswr",
        re.compile(
            rf"(?<![A-Za-z0-9_])(?:vswr)\s*[:=]\s*{_FLOAT_PAT}(?![A-Za-z0-9_])",
            re.IGNORECASE,
        ),
        "",
    ),
    (
        "tg_c",
        re.compile(
            rf"(?<![A-Za-z0-9_])(?:tg_c|tg)\s*[:=]\s*{_FLOAT_PAT}\s*(?:°\s*)?(c)?(?![A-Za-z0-9_])",
            re.IGNORECASE,
        ),
        "C",
    ),
    (
        "cte",
        re.compile(
            rf"(?<![A-Za-z0-9_])(?:cte_ppm_c|cte)\s*[:=]\s*{_FLOAT_PAT}\s*(ppm/°?c|ppm/c)?",
            re.IGNORECASE,
        ),
        "ppm/C",
    ),
    (
        "solder_mask_er",
        re.compile(
            rf"(?<![A-Za-z0-9_])(?:solder_?mask_?er|mask_?er|lpi_?er)\s*[:=]\s*{_FLOAT_PAT}(?![A-Za-z0-9_])",
            re.IGNORECASE,
        ),
        "",
    ),
    (
        "solder_mask_tan_delta",
        re.compile(
            rf"(?<![A-Za-z0-9_])(?:solder_?mask_?(?:tan_?delta|df)|mask_?(?:tan_?delta|df)|lpi_?df)"
            rf"\s*[:=]\s*{_FLOAT_PAT}(?![A-Za-z0-9_])",
            re.IGNORECASE,
        ),
        "",
    ),
]

_IDENTITY_KEYS = (
    "substrate",
    "part",
    "part_name",
    "part_number",
    "material",
    "laminate",
    "device",
    "model",
    "name",
)


def _escape_like(term: str) -> str:
    """Escape SQL LIKE wildcards using backslash as the ESCAPE character."""
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _compile_part_regex(name: str) -> re.Pattern[str]:
    """Compile a case-insensitive matcher for a part name.

    Uses alphanumeric/hyphen/underscore boundaries when the name starts/ends
    with an alphanumeric character so ``FR4`` does not match ``XFR40`` or
    ``FR4-TG170``, while keeping literal substring matching for punctuation-only
    inputs like ``%``.
    """
    escaped = re.escape(name)
    prefix = r"(?<![A-Za-z0-9_-])" if name[0].isalnum() else ""
    suffix = r"(?![A-Za-z0-9_-])" if name[-1].isalnum() else ""
    return re.compile(f"{prefix}{escaped}{suffix}", re.IGNORECASE)


def _to_finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        return num if math.isfinite(num) else None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            num = float(text)
            return num if math.isfinite(num) else None
        except ValueError:
            return None
    return None


def _clip_snippet(text: str, limit: int = _MAX_SNIPPET) -> str:
    cleaned = " ".join(text.split()).strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 3].rstrip() + "..."


def _convert_unit(canon: str, value: float, raw_unit: str | None) -> tuple[float, str]:
    default_unit = _METRIC_SPECS[canon][1]
    if not raw_unit:
        return value, default_unit
    unit_low = raw_unit.strip().lower()
    if canon == "h_mm":
        factor = _LENGTH_TO_MM.get(unit_low)
        if factor is not None:
            return value * factor, "mm"
    elif canon in ("freq_ghz", "f_min_ghz", "f_max_ghz"):
        factor = _FREQ_TO_GHZ.get(unit_low)
        if factor is not None:
            return value * factor, "GHz"
    elif canon == "power_w":
        if unit_low == "mw":
            return value * 1e-3, "W"
        if unit_low == "w":
            return value, "W"
    elif canon == "z0_ohm" and unit_low in ("ohm", "ohms", "ω"):
        return value, "ohm"
    elif canon == "tg_c" and unit_low == "c":
        return value, "C"
    elif canon == "cte" and unit_low.startswith("ppm"):
        return value, "ppm/C"
    return value, default_unit


def _canonical_key(name: str) -> str | None:
    return _ALIAS_TO_CANONICAL.get(name.strip().lower())


def _extract_identity_strings(fields: dict[str, Any], facet_substrate: str) -> list[str]:
    found: list[str] = []
    if facet_substrate:
        found.append(facet_substrate)
    for key in _IDENTITY_KEYS:
        val = fields.get(key)
        if isinstance(val, str) and val.strip():
            found.append(val.strip())
        elif isinstance(val, dict):
            for sub_key in ("name", "material", "part", "model", "substrate"):
                sub_val = val.get(sub_key)
                if isinstance(sub_val, str) and sub_val.strip():
                    found.append(sub_val.strip())
    return found


def _table_exists(store: Store, name: str) -> bool:
    row = store.conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (name,),
    ).fetchone()
    return row is not None


def _asset_fields_belong_to_part(
    part_pat: re.Pattern[str],
    all_part_pats: list[tuple[str, re.Pattern[str]]],
    part_name: str,
    title: str,
    fields: dict[str, Any],
    facet_substrate: str,
) -> bool:
    """Guard against attributing one part's ``fields_json`` to another part mentioned in prose."""
    part_low = part_name.casefold()

    def _subsumed_in(text: str) -> bool:
        return any(
            len(other_name) > len(part_name)
            and part_low in other_name.casefold()
            and other_pat.search(text)
            for other_name, other_pat in all_part_pats
        )

    id_strings = _extract_identity_strings(fields, facet_substrate)
    if id_strings:
        return any(part_pat.search(s) and not _subsumed_in(s) for s in id_strings)
    if part_pat.search(title):
        other_in_title = any(
            other_name != part_name and other_pat.search(title)
            for other_name, other_pat in all_part_pats
        )
        return not other_in_title
    return False


def _flatten_metric_fields(
    fields: dict[str, Any],
    *,
    prefix: str = "",
) -> list[tuple[str, str, float, str, str]]:
    """Yield ``(canonical_metric, raw_key, value, unit, snippet)`` from nested dicts."""
    out: list[tuple[str, str, float, str, str]] = []
    for raw_k, raw_v in fields.items():
        key_str = str(raw_k)
        full_key = f"{prefix}.{key_str}" if prefix else key_str
        if isinstance(raw_v, dict):
            out.extend(_flatten_metric_fields(raw_v, prefix=full_key))
            continue
        canon = _canonical_key(key_str)
        if canon is None:
            continue
        num = _to_finite_float(raw_v)
        if num is None:
            continue
        unit = _METRIC_SPECS[canon][1]
        snippet = _clip_snippet(f"{full_key} = {raw_v}")
        out.append((canon, full_key, num, unit, snippet))
    return out


def _nearest_anchor_for_span(
    line: str,
    match_start: int,
    part_pat: re.Pattern[str],
    all_part_pats: list[tuple[str, re.Pattern[str]]],
    part_name: str,
) -> bool:
    """Return True only when ``part_name`` is the closest queried anchor on ``line``."""
    anchors: list[tuple[int, int, str]] = []
    for other_name, other_pat in all_part_pats:
        for m in other_pat.finditer(line):
            anchors.append((m.start(), m.end(), other_name))
    if not anchors:
        return False
    # If only the target part appears on this line, every match on the line is anchored to it.
    distinct_parts = {name for _, _, name in anchors}
    if distinct_parts == {part_name}:
        return True
    # Multiple queried parts on one line: anchor to the closest preceding part mention,
    # preferring the longest match when two anchors share the same start position.
    preceding = [(start, end, name) for start, end, name in anchors if start <= match_start]
    if not preceding:
        return False
    preceding.sort(key=lambda item: (item[0], item[1]))
    return preceding[-1][2] == part_name


_PART_HEADER_RE = re.compile(
    r"^\s*(?:[-*+]\s*)?(?:\*{1,2})?(?:part(?:\s+number|\s+no\.?|\s+name)?|model|device|laminate|substrate)(?:\*{1,2})?\s*[:=]",
    re.IGNORECASE,
)


def _extract_from_text_lines(
    text: str,
    part_name: str,
    part_pat: re.Pattern[str],
    all_part_pats: list[tuple[str, re.Pattern[str]]],
    allowed_canon: set[str] | None,
    *,
    asset_belongs_to_part: bool = False,
) -> list[tuple[str, float, str, str]]:
    """Extract ``(canonical_metric, value, unit, snippet)`` anchored to ``part_name``.

    Supports both single-line ``PART: metric = value`` entries and real multi-line
    datasheets / Markdown sections where ``Part Number: PART`` (or a heading / asset
    identity) establishes the active part for subsequent metric lines.
    """
    results: list[tuple[str, float, str, str]] = []
    other_pats = [(n, p) for n, p in all_part_pats if n != part_name]
    has_other_in_text = any(p.search(text) for _, p in other_pats)
    active_for_part = bool(asset_belongs_to_part and not has_other_in_text)

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        is_heading = line.startswith("#")
        is_part_decl = bool(_PART_HEADER_RE.match(line))
        has_self = bool(part_pat.search(line))
        matched_others = [n for n, p in other_pats if p.search(line)]

        if is_heading or is_part_decl:
            if has_self and not matched_others:
                active_for_part = True
            elif matched_others:
                active_for_part = False
            elif is_part_decl:
                # A different Part Number / Device / Substrate declaration started.
                active_for_part = False
            elif is_heading and not asset_belongs_to_part:
                active_for_part = False

        if has_self:
            for canon, pat, _ in _TEXT_PATTERNS:
                if allowed_canon is not None and canon not in allowed_canon:
                    continue
                for match in pat.finditer(line):
                    if not _nearest_anchor_for_span(
                        line, match.start(), part_pat, all_part_pats, part_name
                    ):
                        continue
                    num = _to_finite_float(match.group(1))
                    if num is None:
                        continue
                    raw_unit = match.group(2) if match.lastindex and match.lastindex >= 2 else None
                    conv_val, unit = _convert_unit(canon, num, raw_unit)
                    if not math.isfinite(conv_val):
                        continue
                    results.append((canon, conv_val, unit, _clip_snippet(line)))
        elif active_for_part and not matched_others:
            for canon, pat, _ in _TEXT_PATTERNS:
                if allowed_canon is not None and canon not in allowed_canon:
                    continue
                for match in pat.finditer(line):
                    num = _to_finite_float(match.group(1))
                    if num is None:
                        continue
                    raw_unit = match.group(2) if match.lastindex and match.lastindex >= 2 else None
                    conv_val, unit = _convert_unit(canon, num, raw_unit)
                    if not math.isfinite(conv_val):
                        continue
                    results.append((canon, conv_val, unit, _clip_snippet(line)))
    return results


def _query_candidate_assets(
    store: Store,
    name: str,
    part_pat: re.Pattern[str],
    limit: int,
    *,
    nda_blocked: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Fetch matching assets for ``name`` using escaped parameterized SQL LIKE."""
    if not _table_exists(store, "assets"):
        return []
    if nda_blocked is None:
        from .causal_graph import nda_asset_ids

        nda_blocked = nda_asset_ids(store)
    has_facets = _table_exists(store, "design_facets")
    has_files = _table_exists(store, "file_assets") and _table_exists(store, "files")
    like_arg = f"%{_escape_like(name)}%"
    fetch_limit = max(limit * 4, 50)
    if has_files:
        rel_path_sql = """COALESCE(
                (
                    SELECT f.rel_path
                    FROM file_assets fa
                    JOIN files f ON f.file_id = fa.file_id
                    WHERE fa.asset_id = a.asset_id AND f.status != ?
                    ORDER BY fa.ordinal ASC
                    LIMIT 1
                ),
                ''
            ) AS rel_path"""
        params: tuple[Any, ...] = (STATUS_MISSING,)
    else:
        rel_path_sql = "'' AS rel_path"
        params = ()

    if has_facets:
        sql = f"""
            SELECT
                a.asset_id,
                a.title,
                a.text,
                a.fields_json,
                COALESCE(df.substrate, '') AS facet_substrate,
                {rel_path_sql}
            FROM assets a
            LEFT JOIN design_facets df ON df.asset_id = a.asset_id
            WHERE a.title LIKE ? ESCAPE '\\'
               OR a.text LIKE ? ESCAPE '\\'
               OR a.fields_json LIKE ? ESCAPE '\\'
               OR COALESCE(df.substrate, '') LIKE ? ESCAPE '\\'
            ORDER BY a.asset_id ASC
            LIMIT ?
        """
        params = (*params, like_arg, like_arg, like_arg, like_arg, fetch_limit)
    else:
        sql = f"""
            SELECT
                a.asset_id,
                a.title,
                a.text,
                a.fields_json,
                '' AS facet_substrate,
                {rel_path_sql}
            FROM assets a
            WHERE a.title LIKE ? ESCAPE '\\'
               OR a.text LIKE ? ESCAPE '\\'
               OR a.fields_json LIKE ? ESCAPE '\\'
            ORDER BY a.asset_id ASC
            LIMIT ?
        """
        params = (*params, like_arg, like_arg, like_arg, fetch_limit)
    rows = store.conn.execute(sql, params).fetchall()

    matched: list[dict[str, Any]] = []
    for row in rows:
        aid = str(row["asset_id"])
        if aid in nda_blocked:
            continue
        title = str(row["title"] or "")
        text = str(row["text"] or "")
        fields_raw = str(row["fields_json"] or "{}")
        facet_substrate = str(row["facet_substrate"] or "")
        haystack = "\n".join((title, text, fields_raw, facet_substrate))
        if not part_pat.search(haystack):
            continue
        try:
            fields = json.loads(fields_raw)
        except json.JSONDecodeError:
            fields = {}
        if not isinstance(fields, dict):
            fields = {}
        matched.append({
            "asset_id": str(row["asset_id"]),
            "title": title,
            "text": text,
            "fields": fields,
            "facet_substrate": facet_substrate,
            "rel_path": str(row["rel_path"] or ""),
        })
        if len(matched) >= limit:
            break
    return matched


def _dedupe_observations(obs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collapse identical ``(value, asset_id)`` hits while preserving distinct values."""
    # Prefer structured "fields" entries over regex "text" entries for the same asset/value.
    ordered = sorted(
        obs,
        key=lambda item: (0 if item["source"] == "fields" else 1, item["asset_id"], item["value"]),
    )
    seen_exact: set[tuple[str, float]] = set()
    kept: list[dict[str, Any]] = []
    for item in ordered:
        key = (item["asset_id"], round(item["value"], 9))
        if key in seen_exact:
            continue
        seen_exact.add(key)
        kept.append(item)
    return kept


def _distinct_values(obs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    distinct: list[dict[str, Any]] = []
    for item in obs:
        if any(
            math.isclose(item["value"], prev["value"], rel_tol=1e-6, abs_tol=1e-9)
            for prev in distinct
        ):
            continue
        distinct.append(item)
    return distinct


def _relative_spread(values: Sequence[float]) -> float:
    if len(values) < 2:
        return 0.0
    vmin = min(values)
    vmax = max(values)
    if not (math.isfinite(vmin) and math.isfinite(vmax)):
        return 0.0
    denom = max(max(abs(v) for v in values), 1e-12)
    if not math.isfinite(denom):
        return 0.0
    # Half-scale before subtracting to prevent overflow on extreme finite values.
    spread = (0.5 * vmax - 0.5 * vmin) / (0.5 * denom)
    return spread if math.isfinite(spread) else 0.0


def compare_parts(
    store: Store,
    names: Sequence[str],
    *,
    metrics: Sequence[str] | None = None,
    limit_per_part: int = 20,
) -> dict[str, Any]:
    """Build a citation-locked comparison matrix for parts/laminates in ``store``.

    Parameters
    ----------
    store:
        Open :class:`~design_kb.store.Store` to query.
    names:
        Part or laminate names to compare (e.g. ``["RO4350B", "FR4"]``).
    metrics:
        Optional explicit metric names to include in the matrix. Aliases such as
        ``"er"``/``"dk"`` or ``"loss_tangent"``/``"df"`` are resolved while
        preserving the requested key names in the returned matrix. When omitted,
        all canonical metrics with at least one recorded citation are returned.
    limit_per_part:
        Maximum matched assets inspected per part name.
    """
    cleaned_names: list[str] = []
    seen_lower: set[str] = set()
    for raw in names:
        name = str(raw or "").strip()
        if not name:
            continue
        key = name.casefold()
        if key not in seen_lower:
            seen_lower.add(key)
            cleaned_names.append(name)

    if metrics is not None:
        requested_metrics: list[str] = []
        canon_to_output_keys: dict[str, list[str]] = {}
        seen_m: set[str] = set()
        for raw_m in metrics:
            m_name = str(raw_m or "").strip()
            if not m_name or m_name in seen_m:
                continue
            seen_m.add(m_name)
            requested_metrics.append(m_name)
            canon = _canonical_key(m_name)
            if canon is not None:
                canon_to_output_keys.setdefault(canon, []).append(m_name)
        allowed_canon: set[str] | None = set(canon_to_output_keys)
    else:
        requested_metrics = []
        canon_to_output_keys = {canon: [canon] for canon in _METRIC_SPECS}
        allowed_canon = None

    if not cleaned_names or limit_per_part <= 0:
        matrix = {m: {p: None for p in cleaned_names} for m in requested_metrics}
        coverage = {
            p: {
                "matched_assets": 0,
                "populated_metrics": 0,
                "missing_metrics": list(requested_metrics),
            }
            for p in cleaned_names
        }
        return {
            "parts": cleaned_names,
            "metrics": requested_metrics,
            "matrix": matrix,
            "coverage": coverage,
            "conflicts": [],
            "derived": True,
            "not_a_solver_result": True,
        }

    limit = max(1, int(limit_per_part))
    part_pats = [(name, _compile_part_regex(name)) for name in cleaned_names]

    # part_name -> canonical_metric -> list[observation]
    observations: dict[str, dict[str, list[dict[str, Any]]]] = {name: {} for name in cleaned_names}
    matched_counts: dict[str, int] = {name: 0 for name in cleaned_names}
    part_substrates: dict[str, str | None] = {name: None for name in cleaned_names}

    nda_blocked: set[str] | None = None
    if _table_exists(store, "assets"):
        from .causal_graph import nda_asset_ids

        nda_blocked = nda_asset_ids(store)

    for part_name, part_pat in part_pats:
        assets = _query_candidate_assets(store, part_name, part_pat, limit, nda_blocked=nda_blocked)
        matched_counts[part_name] = len(assets)
        for asset in assets:
            aid = asset["asset_id"]
            title = asset["title"]
            rel_path = asset["rel_path"]
            belongs = _asset_fields_belong_to_part(
                part_pat,
                part_pats,
                part_name,
                title,
                asset["fields"],
                asset["facet_substrate"],
            )
            if belongs:
                if part_substrates[part_name] is None:
                    raw_sub = asset["facet_substrate"] or asset["fields"].get("substrate")
                    if isinstance(raw_sub, str) and raw_sub.strip():
                        part_substrates[part_name] = raw_sub.strip()
                for canon, _raw_k, num, unit, snippet in _flatten_metric_fields(asset["fields"]):
                    if allowed_canon is not None and canon not in allowed_canon:
                        continue
                    observations[part_name].setdefault(canon, []).append({
                        "value": num,
                        "unit": unit,
                        "asset_id": aid,
                        "title": title,
                        "rel_path": rel_path,
                        "snippet": snippet,
                        "source": "fields",
                    })

            if asset["text"]:
                if part_substrates[part_name] is None and belongs:
                    m_sub = re.search(
                        r"^\s*(?:[-*+]\s*)?(?:\*{1,2})?substrate(?:\*{1,2})?\s*[:=]\s*([A-Za-z0-9][A-Za-z0-9._/\- ]{0,48}?)\s*$",
                        asset["text"],
                        re.IGNORECASE | re.MULTILINE,
                    )
                    if m_sub:
                        part_substrates[part_name] = m_sub.group(1).strip()
                for canon, num, unit, snippet in _extract_from_text_lines(
                    asset["text"],
                    part_name,
                    part_pat,
                    part_pats,
                    allowed_canon,
                    asset_belongs_to_part=belongs,
                ):
                    observations[part_name].setdefault(canon, []).append({
                        "value": num,
                        "unit": unit,
                        "asset_id": aid,
                        "title": title,
                        "rel_path": rel_path,
                        "snippet": snippet,
                        "source": "text",
                    })

            # Also accept anchored metric patterns from title when title matches part_name.
            if title and part_pat.search(title):
                for canon, num, unit, snippet in _extract_from_text_lines(
                    title, part_name, part_pat, part_pats, allowed_canon
                ):
                    observations[part_name].setdefault(canon, []).append({
                        "value": num,
                        "unit": unit,
                        "asset_id": aid,
                        "title": title,
                        "rel_path": rel_path,
                        "snippet": snippet,
                        "source": "text",
                    })

    if metrics is not None:
        out_metrics = requested_metrics
    else:
        present_canons = {
            canon
            for by_canon in observations.values()
            for canon, hits in by_canon.items()
            if hits
        }
        out_metrics = [canon for canon in _METRIC_SPECS if canon in present_canons]

    matrix: dict[str, dict[str, dict[str, Any] | None]] = {}
    conflicts: list[dict[str, Any]] = []

    for out_key in out_metrics:
        canon = _canonical_key(out_key)
        row: dict[str, dict[str, Any] | None] = {}
        for part_name in cleaned_names:
            raw_obs = observations[part_name].get(canon, []) if canon is not None else []
            if not raw_obs:
                row[part_name] = None
                continue
            deduped = _dedupe_observations(raw_obs)
            distinct = _distinct_values(deduped)
            primary = dict(deduped[0])
            if len(distinct) > 1:
                primary["all_values"] = [dict(item) for item in distinct]
                vals = [item["value"] for item in distinct]
                spread = _relative_spread(vals)
                is_sensitive = _METRIC_SPECS[canon][2] if canon is not None else True
                if is_sensitive and spread > _CONFLICT_REL_SPREAD:
                    primary["conflict"] = True
                    conflicts.append({
                        "part": part_name,
                        "metric": out_key,
                        "min": min(vals),
                        "max": max(vals),
                        "rel_spread": round(spread, 4),
                        "values": vals,
                        "asset_ids": [item["asset_id"] for item in distinct],
                    })
            row[part_name] = primary
        matrix[out_key] = row

    coverage: dict[str, dict[str, Any]] = {}
    tradeoff_matrix: list[dict[str, Any]] = []
    for part_name in cleaned_names:
        missing = [m for m in out_metrics if matrix[m][part_name] is None]
        coverage[part_name] = {
            "matched_assets": matched_counts[part_name],
            "populated_metrics": len(out_metrics) - len(missing),
            "missing_metrics": missing,
        }
        part_obs = observations[part_name]

        def _val(canon: str, _obs: dict[str, list[dict[str, Any]]] = part_obs) -> float | None:
            lst = _obs.get(canon)
            return float(lst[0]["value"]) if lst else None

        f_lo = _val("f_min_ghz")
        f_hi = _val("f_max_ghz")
        bw_ghz = round(f_hi - f_lo, 6) if (f_lo is not None and f_hi is not None and f_hi > f_lo) else None
        il_obs = _val("s21_min_db")
        s11_obs = _val("s11_min_db")
        src_ids: list[str] = []
        topology: str | None = None
        substrate_val: str | None = part_substrates.get(part_name)
        area_mm2: float | None = None
        for canon_list in part_obs.values():
            for obs in canon_list:
                aid = str(obs.get("asset_id") or "")
                if aid and aid not in src_ids:
                    src_ids.append(aid)
        tradeoff_matrix.append({
            "part": part_name,
            "substrate": substrate_val,
            "topology": topology,
            "dk": _val("dk"),
            "df": _val("df"),
            "h_mm": _val("h_mm"),
            "il_db": il_obs,
            "s11_min_db": s11_obs,
            "bw_ghz": bw_ghz,
            "f_min_ghz": f_lo,
            "f_max_ghz": f_hi,
            "area_mm2": area_mm2,
            "gain_db": _val("gain_db"),
            "nf_db": _val("nf_db"),
            "matched_assets": matched_counts[part_name],
            "populated_metrics": len(out_metrics) - len(missing),
            "has_conflict": any(c["part"] == part_name for c in conflicts),
            "source_asset_ids": src_ids[:10],
            "derived": True,
            "not_a_solver_result": True,
        })

    return {
        "parts": cleaned_names,
        "metrics": out_metrics,
        "matrix": matrix,
        "tradeoff_matrix": tradeoff_matrix,
        "coverage": coverage,
        "conflicts": conflicts,
        "derived": True,
        "not_a_solver_result": True,
    }


def compare_digitized_curve(
    store: Store,
    part_name: str,
    digitized: dict[str, Any],
    *,
    limit_per_part: int = 20,
) -> dict[str, Any]:
    """Compare a digitized plot curve summary against recorded datasheet metrics for ``part_name``."""
    freqs = [float(f) for f in (digitized.get("freqs_ghz") or ()) if isinstance(f, (int, float))]
    vals = [float(v) for v in (digitized.get("values_db") or ()) if isinstance(v, (int, float))]
    param = str(digitized.get("param") or "S11").strip().upper()
    dig_summary: dict[str, Any] = {
        "param": param,
        "f_min_ghz": round(min(freqs), 6) if freqs else None,
        "f_max_ghz": round(max(freqs), 6) if freqs else None,
        "min_db": round(min(vals), 4) if vals else None,
        "max_db": round(max(vals), 4) if vals else None,
        "confidence": dict(digitized.get("confidence") or {})
        if isinstance(digitized.get("confidence"), dict)
        else {},
        "source": digitized.get("source", "digitized_plot"),
    }

    ds = compare_parts(
        store,
        [part_name],
        metrics=["f_min_ghz", "f_max_ghz", "s11_min_db", "s21_min_db"],
        limit_per_part=limit_per_part,
    )
    matrix = ds.get("matrix") or {}

    def _recorded_val(metric_key: str) -> float | None:
        cell = (matrix.get(metric_key) or {}).get(part_name)
        if isinstance(cell, dict) and isinstance(cell.get("value"), (int, float)):
            return float(cell["value"])
        return None

    deltas: dict[str, float | None] = {
        "f_min_ghz": None,
        "f_max_ghz": None,
        "s11_min_db": None,
        "s21_min_db": None,
    }
    rec_fmin = _recorded_val("f_min_ghz")
    rec_fmax = _recorded_val("f_max_ghz")
    if rec_fmin is not None and dig_summary["f_min_ghz"] is not None:
        deltas["f_min_ghz"] = round(dig_summary["f_min_ghz"] - rec_fmin, 6)
    if rec_fmax is not None and dig_summary["f_max_ghz"] is not None:
        deltas["f_max_ghz"] = round(dig_summary["f_max_ghz"] - rec_fmax, 6)
    if param in ("S11", "S22"):
        rec_s11 = _recorded_val("s11_min_db")
        if rec_s11 is not None and dig_summary["min_db"] is not None:
            deltas["s11_min_db"] = round(dig_summary["min_db"] - rec_s11, 4)
    elif param in ("S21", "S12"):
        rec_s21 = _recorded_val("s21_min_db")
        if rec_s21 is not None and dig_summary["min_db"] is not None:
            deltas["s21_min_db"] = round(dig_summary["min_db"] - rec_s21, 4)

    return {
        "part": part_name,
        "digitized_summary": dig_summary,
        "recorded_matrix": matrix,
        "deltas": deltas,
        "coverage": ds.get("coverage", {}).get(part_name),
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }
