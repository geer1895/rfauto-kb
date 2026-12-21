"""First-order guided-wavelength dimensionless invariants and cross-band/substrate analog search.

This module projects recorded geometric design parameters into dimensionless ratios:

- Propagation-length ratios: ``L / lambda_g``, where ``lambda_g = c / (f0 * sqrt(er))``
  uses the laminate relative permittivity ``er`` as a first-order proxy for ``eps_eff``.
- Transverse width/gap ratios: ``W / h`` (or ``gap / h``), normalized by substrate
  thickness ``h_mm``.

Important physics boundaries:

- Every ratio and projected dimension is a **first-order derived estimate**, never a
  full-wave solver result. Discontinuities, microstrip dispersion, finite metal thickness,
  enclosure walls, and ``eps_eff < er`` all cause real designs to deviate from naive
  wavelength scaling.
- Every returned payload and derived entry carries ``derived=True``,
  ``not_a_solver_result=True``, ``derived_method=DERIVED_METHOD``, an explicit
  solver-check warning, and traceable ``asset_id`` citations.
- Pure Python standard library only (no ``numpy`` required).
"""

from __future__ import annotations

import json
import math
import re
import statistics
from collections.abc import Mapping
from typing import Any

from .store import Store

SCHEMA = "dkb.dimensionless.v1"
DERIVED_METHOD = "first_order_guided_wavelength_invariant_v1"
_C_MM_GHZ = 299.792458

_SOLVER_WARNING = (
    "Dimensionless ratios and projected dimensions are first-order guided-wavelength estimates "
    "using substrate er as a proxy for effective permittivity, not a full-wave solver result; "
    "every projected starting dimension must be verified in an EM solver."
)

# Published textbook nominal values for common RF laminates used only as fallback
# when neither the asset record nor caller-provided substrate_table states er/h_mm.
DEFAULT_SUBSTRATE_TABLE: dict[str, dict[str, float]] = {
    "ro4350b": {"er": 3.66, "h_mm": 0.508},
    "rogers4350b": {"er": 3.66, "h_mm": 0.508},
    "ro4003c": {"er": 3.55, "h_mm": 0.508},
    "fr4": {"er": 4.4, "h_mm": 1.6},
    "fr-4": {"er": 4.4, "h_mm": 1.6},
    "rt5880": {"er": 2.2, "h_mm": 0.508},
    "ro5880": {"er": 2.2, "h_mm": 0.508},
    "alumina": {"er": 9.8, "h_mm": 0.635},
    "taconic_rf35": {"er": 3.5, "h_mm": 0.508},
}

_REAL_SOLVERS = frozenset({
    "hfss", "openems", "ads", "comsol", "elmer", "cst", "sonnet", "palace",
})

_H_IN_NAME = re.compile(r"_h(\d+(?:\.\d+)?)(?:mm)?$", re.IGNORECASE)
_INLINE_ER = re.compile(r"(?:^|[,\s;])(?:er|eps_r|epr)\s*=\s*([0-9]+(?:\.[0-9]+)?)", re.IGNORECASE)
_INLINE_H = re.compile(r"(?:^|[,\s;])(?:h_mm|h)\s*=\s*([0-9]+(?:\.[0-9]+)?)", re.IGNORECASE)
_BAND_RANGE = re.compile(
    r"([0-9]+(?:\.[0-9]+)?)\s*[-–~]\s*([0-9]+(?:\.[0-9]+)?)\s*(ghz|mhz|khz|hz)?",
    re.IGNORECASE,
)
_BAND_SINGLE = re.compile(
    r"^\s*([0-9]+(?:\.[0-9]+)?)\s*(ghz|mhz|khz|hz)?\s*$",
    re.IGNORECASE,
)

_WIDTH_GAP_SUBSTRINGS = (
    "width", "gap", "slot", "space", "sep", "_w", "w_", "_s", "s_",
)
_WIDTH_GAP_EXCLUDES = ("loss", "bias", "s11", "s21")
_WIDTH_BARE = re.compile(r"^w\d*$", re.IGNORECASE)
_LENGTH_SUBSTRINGS = ("len", "length", "arm", "stub", "radius", "pitch", "l_")
_LENGTH_SUFFIXES = ("_l", "_len", "_mm")
_LENGTH_BARE = re.compile(r"^l\d*$", re.IGNORECASE)
_NON_GEOM_KEYS = frozenset({
    "h_mm", "h", "er", "eps_r", "epr", "tan_d", "tand", "loss_tan",
    "f0_ghz", "f_min_ghz", "f_max_ghz", "f_min_hz", "f_max_hz",
    "metal_t", "t_mm", "thickness", "sub_h", "sub_h_mm", "substrate_h",
    "substrate_h_mm", "freq_ghz", "freq_hz", "bw_pct", "n_ports",
})
_NON_GEOM_SUFFIXES = ("_db", "_ghz", "_mhz", "_khz", "_hz", "_deg", "_rad", "_ohm")


def _pos_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num) or num <= 0.0:
        return None
    return num


def _norm_key(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", text.lower())


def _norm_family(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (name or "").lower())


def _family_matches(left: str, right: str) -> bool:
    a = _norm_family(left)
    b = _norm_family(right)
    if not a or not b:
        return False
    if a == b:
        return True
    if len(a) >= 3 and len(b) >= 3 and (a.startswith(b) or b.startswith(a)):
        return True
    return False


def _unit_to_ghz(value: float, unit: str | None) -> float:
    if not unit:
        return value
    low = unit.lower()
    if low == "mhz":
        return value * 1e-3
    if low == "khz":
        return value * 1e-6
    if low == "hz":
        return value * 1e-9
    return value


def _parse_inline_substrate(raw: str) -> tuple[float | None, float | None]:
    er_match = _INLINE_ER.search(raw)
    h_match = _INLINE_H.search(raw)
    er = _pos_float(er_match.group(1)) if er_match else None
    h_mm = _pos_float(h_match.group(1)) if h_match else None
    return er, h_mm


def _lookup_substrate_table(
    name: str,
    table: Mapping[str, Mapping[str, float]],
) -> tuple[float | None, float | None]:
    raw_low = name.strip().lower()
    material = _H_IN_NAME.sub("", raw_low)
    norm_full = _norm_key(raw_low)
    norm_mat = _norm_key(material)

    normalized: dict[str, Mapping[str, float]] = {}
    for key, entry in table.items():
        if not isinstance(entry, Mapping):
            continue
        k_low = str(key).strip().lower()
        normalized.setdefault(k_low, entry)
        normalized.setdefault(_norm_key(k_low), entry)

    for candidate in (raw_low, material, norm_full, norm_mat):
        if candidate and candidate in normalized:
            entry = normalized[candidate]
            return _pos_float(entry.get("er")), _pos_float(entry.get("h_mm"))
    return None, None


def resolve_substrate_constants(
    substrate: Any,
    *,
    er: float | None = None,
    h_mm: float | None = None,
    substrate_table: Mapping[str, Mapping[str, float]] | None = None,
) -> tuple[float | None, float | None, str | None]:
    """Resolve ``(er, h_mm, source)`` from recorded values, inline strings, overrides, or defaults.

    Resolution order:
    1. Explicitly recorded positive numeric ``er`` / ``h_mm``.
    2. Dict payload ``{"name": ..., "er": ..., "h_mm": ...}`` or inline string ``"er=3.66,h=0.508"``.
    3. Caller-supplied ``substrate_table`` override (matched before built-in defaults).
    4. Thickness suffix in name (e.g., ``ro4350b_h0.762`` -> ``h_mm=0.762``).
    5. Built-in :data:`DEFAULT_SUBSTRATE_TABLE` published textbook fallback values.
    """
    resolved_er = _pos_float(er)
    resolved_h = _pos_float(h_mm)
    sources: list[str] = []
    if resolved_er is not None or resolved_h is not None:
        sources.append("recorded")

    name: str | None = None
    if isinstance(substrate, Mapping):
        if resolved_er is None:
            cand_er = _pos_float(substrate.get("er"))
            if cand_er is not None:
                resolved_er = cand_er
                sources.append("recorded_dict")
        if resolved_h is None:
            cand_h = _pos_float(substrate.get("h_mm"))
            if cand_h is not None:
                resolved_h = cand_h
                sources.append("recorded_dict")
        raw_name = substrate.get("name") or substrate.get("material")
        if isinstance(raw_name, str) and raw_name.strip():
            name = raw_name.strip()
    elif isinstance(substrate, str) and substrate.strip():
        name = substrate.strip()

    if name:
        inline_er, inline_h = _parse_inline_substrate(name)
        if resolved_er is None and inline_er is not None:
            resolved_er = inline_er
            sources.append("inline_string")
        if resolved_h is None and inline_h is not None:
            resolved_h = inline_h
            sources.append("inline_string")

        # Parse trailing thickness suffix like ro4350b_h0.762 before applying fallback defaults.
        suffix_h_match = _H_IN_NAME.search(name)
        suffix_h = _pos_float(suffix_h_match.group(1)) if suffix_h_match else None

        if substrate_table and (resolved_er is None or resolved_h is None):
            tab_er, tab_h = _lookup_substrate_table(name, substrate_table)
            if resolved_er is None and tab_er is not None:
                resolved_er = tab_er
                sources.append("substrate_table")
            if resolved_h is None and suffix_h is not None:
                resolved_h = suffix_h
                sources.append("name_thickness_suffix")
            elif resolved_h is None and tab_h is not None:
                resolved_h = tab_h
                sources.append("substrate_table")

        if resolved_h is None and suffix_h is not None:
            resolved_h = suffix_h
            sources.append("name_thickness_suffix")

        if resolved_er is None or resolved_h is None:
            def_er, def_h = _lookup_substrate_table(name, DEFAULT_SUBSTRATE_TABLE)
            if resolved_er is None and def_er is not None:
                resolved_er = def_er
                sources.append("default_substrate_table")
            if resolved_h is None and def_h is not None:
                resolved_h = def_h
                sources.append("default_substrate_table")

    dedup_sources = list(dict.fromkeys(sources))
    return resolved_er, resolved_h, ("+".join(dedup_sources) if dedup_sources else None)


def _is_width_gap_key(key_low: str) -> bool:
    if key_low in _NON_GEOM_KEYS or key_low.endswith(_NON_GEOM_SUFFIXES):
        return False
    if any(bad in key_low for bad in _WIDTH_GAP_EXCLUDES):
        return False
    if _WIDTH_BARE.match(key_low):
        return True
    return any(cue in key_low for cue in _WIDTH_GAP_SUBSTRINGS)


def _is_length_key(key_low: str) -> bool:
    if key_low in _NON_GEOM_KEYS or key_low.endswith(_NON_GEOM_SUFFIXES):
        return False
    if any(bad in key_low for bad in _WIDTH_GAP_EXCLUDES):
        return False
    if _LENGTH_BARE.match(key_low):
        return True
    if any(cue in key_low for cue in _LENGTH_SUBSTRINGS):
        return True
    return key_low.endswith(_LENGTH_SUFFIXES)


def compute_invariants(
    params: Mapping[str, Any],
    *,
    f0_ghz: float | None,
    er: float | None,
    h_mm: float | None = None,
) -> dict[str, Any]:
    """Compute first-order guided-wavelength dimensionless ratios for numeric geometry params.

    - ``length_over_lambda_g[k] = round(v / lambda_g_mm, 6)`` for length-like keys when
      ``f0_ghz > 0`` and ``er > 0``.
    - ``width_over_h[k] = round(v / h_mm, 6)`` for width/gap-like keys when ``h_mm > 0``.
    """
    f0 = _pos_float(f0_ghz)
    er_val = _pos_float(er)
    h_val = _pos_float(h_mm)

    lambda_0_raw = (_C_MM_GHZ / f0) if f0 is not None else None
    lambda_g_raw = (lambda_0_raw / math.sqrt(er_val)) if (lambda_0_raw is not None and er_val is not None) else None

    length_over_lambda_g: dict[str, float] = {}
    width_over_h: dict[str, float] = {}

    if isinstance(params, Mapping):
        for raw_key, raw_val in params.items():
            val = _pos_float(raw_val)
            if val is None:
                continue
            key = str(raw_key)
            key_low = key.lower()
            if _is_width_gap_key(key_low):
                if h_val is not None:
                    width_over_h[key] = round(val / h_val, 6)
            elif _is_length_key(key_low) and lambda_g_raw is not None:
                length_over_lambda_g[key] = round(val / lambda_g_raw, 6)

    return {
        "schema": SCHEMA,
        "derived": True,
        "not_a_solver_result": True,
        "derived_method": DERIVED_METHOD,
        "f0_ghz": f0,
        "er": er_val,
        "h_mm": h_val,
        "lambda_0_mm": round(lambda_0_raw, 6) if lambda_0_raw is not None else None,
        "lambda_g_mm": round(lambda_g_raw, 6) if lambda_g_raw is not None else None,
        "length_over_lambda_g": length_over_lambda_g,
        "width_over_h": width_over_h,
        "warning": _SOLVER_WARNING,
    }


def _parse_band_center_ghz(band_str: str | None) -> float | None:
    if not band_str:
        return None
    m_range = _BAND_RANGE.search(band_str)
    if m_range:
        lo = _pos_float(m_range.group(1))
        hi = _pos_float(m_range.group(2))
        unit = m_range.group(3)
        if lo is not None and hi is not None:
            return _unit_to_ghz(0.5 * (lo + hi), unit)
    m_single = _BAND_SINGLE.match(band_str)
    if m_single:
        val = _pos_float(m_single.group(1))
        if val is not None:
            return _unit_to_ghz(val, m_single.group(2))
    return None


def _extract_f0_ghz(
    f_min_ghz: Any,
    f_max_ghz: Any,
    band: str | None,
    fields: Mapping[str, Any] | None,
) -> float | None:
    lo = _pos_float(f_min_ghz)
    hi = _pos_float(f_max_ghz)
    if lo is not None and hi is not None:
        return 0.5 * (lo + hi)
    if lo is not None:
        return lo
    if hi is not None:
        return hi

    from_band = _parse_band_center_ghz(band)
    if from_band is not None:
        return from_band

    if isinstance(fields, Mapping):
        for key in ("f0_ghz", "center_ghz", "fc_ghz"):
            val = _pos_float(fields.get(key))
            if val is not None:
                return val
        for key in ("band_ghz", "freq_range_ghz"):
            b = fields.get(key)
            if isinstance(b, (list, tuple)) and len(b) >= 2:
                b_lo = _pos_float(b[0])
                b_hi = _pos_float(b[1])
                if b_lo is not None and b_hi is not None:
                    return 0.5 * (b_lo + b_hi)
            elif isinstance(b, str):
                parsed = _parse_band_center_ghz(b)
                if parsed is not None:
                    return parsed
        f_min_hz = _pos_float(fields.get("f_min_hz"))
        f_max_hz = _pos_float(fields.get("f_max_hz"))
        if f_min_hz is not None and f_max_hz is not None:
            return 0.5 * (f_min_hz + f_max_hz) * 1e-9
        params = fields.get("params")
        if isinstance(params, Mapping):
            val = _pos_float(params.get("f0_ghz"))
            if val is not None:
                return val
    return None


def _decode_json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not raw or not isinstance(raw, str):
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _facet_columns(store: Store) -> set[str]:
    try:
        rows = store.conn.execute("PRAGMA table_info(design_facets)").fetchall()
    except Exception:
        return set()
    return {str(row[1]) for row in rows}


def _extract_row_inputs(
    row: Mapping[str, Any],
    *,
    substrate_table: Mapping[str, Mapping[str, float]] | None = None,
) -> tuple[dict[str, Any], float | None, float | None, float | None, str | None]:
    params = _decode_json_dict(row.get("params_json"))
    fields = _decode_json_dict(row.get("fields_json"))
    f0_ghz = _extract_f0_ghz(row.get("f_min_ghz"), row.get("f_max_ghz"), row.get("band"), fields)

    substrate_raw: Any = row.get("substrate") or fields.get("substrate")
    if isinstance(row.get("substrate"), str) and row.get("substrate") and isinstance(fields.get("substrate"), Mapping):
        substrate_raw = fields.get("substrate")
    er, h_mm, sub_source = resolve_substrate_constants(
        substrate_raw,
        er=row.get("er"),
        h_mm=row.get("h_mm"),
        substrate_table=substrate_table,
    )
    return params, f0_ghz, er, h_mm, sub_source


def rebuild_dimensionless_invariants(
    store: Store,
    *,
    substrate_table: Mapping[str, Mapping[str, float]] | None = None,
    limit: int | None = None,
) -> dict[str, int]:
    """Compute and persist ``design_facets.dimensionless_json`` in batches of 500.

    Gracefully returns zero counts if ``design_facets`` or its ``dimensionless_json``
    column is absent (e.g., an older v9 library database).
    """
    cols = _facet_columns(store)
    if "dimensionless_json" not in cols:
        return {"scanned": 0, "updated": 0, "skipped": 0}
    if limit is not None and int(limit) <= 0:
        return {"scanned": 0, "updated": 0, "skipped": 0}

    sql = (
        "SELECT df.asset_id, df.band, df.substrate, df.er, df.h_mm, "
        "df.f_min_ghz, df.f_max_ghz, df.params_json, a.fields_json "
        "FROM design_facets df "
        "LEFT JOIN assets a ON a.asset_id = df.asset_id "
        "WHERE df.params_json IS NOT NULL AND df.params_json != '' AND df.params_json != '{}' "
        "ORDER BY df.asset_id"
    )
    sql_params: tuple[Any, ...] = ()
    if limit is not None:
        sql += " LIMIT ?"
        sql_params = (int(limit),)

    rows = store.conn.execute(sql, sql_params).fetchall()
    scanned = 0
    updated = 0
    skipped = 0
    batch: list[tuple[str, str]] = []
    update_sql = "UPDATE design_facets SET dimensionless_json = ? WHERE asset_id = ?"

    for row in rows:
        scanned += 1
        params, f0_ghz, er, h_mm, sub_source = _extract_row_inputs(
            dict(row),
            substrate_table=substrate_table,
        )
        if not params or (f0_ghz is None and h_mm is None):
            skipped += 1
            continue
        inv = compute_invariants(params, f0_ghz=f0_ghz, er=er, h_mm=h_mm)
        if not inv["length_over_lambda_g"] and not inv["width_over_h"]:
            skipped += 1
            continue
        if sub_source is not None:
            inv["substrate_source"] = sub_source
        payload = json.dumps(inv, ensure_ascii=False, sort_keys=True)
        batch.append((payload, str(row["asset_id"])))
        if len(batch) >= 500:
            store.conn.executemany(update_sql, batch)
            store.conn.commit()
            updated += len(batch)
            batch.clear()

    if batch:
        store.conn.executemany(update_sql, batch)
        store.conn.commit()
        updated += len(batch)

    return {"scanned": scanned, "updated": updated, "skipped": skipped}


def _solver_tier_score(solver: str, fidelity_tier: str, real_solver: Any) -> float:
    tier_low = (fidelity_tier or "").strip().lower()
    solver_low = (solver or "").strip().lower()
    if tier_low == "hfss" or solver_low == "hfss" or "hfss" in tier_low:
        return 0.15
    if tier_low == "openems" or solver_low == "openems" or "openems" in tier_low:
        return 0.12
    if tier_low in _REAL_SOLVERS or solver_low in _REAL_SOLVERS or real_solver == 1:
        return 0.05
    return 0.0


def _valid_precomputed(raw: Any) -> dict[str, Any] | None:
    parsed = _decode_json_dict(raw)
    if not parsed:
        return None
    f0 = _pos_float(parsed.get("f0_ghz"))
    er = _pos_float(parsed.get("er"))
    lg = _pos_float(parsed.get("lambda_g_mm"))
    if f0 is None or er is None or lg is None:
        return None
    l_map = parsed.get("length_over_lambda_g")
    w_map = parsed.get("width_over_h")
    if not isinstance(l_map, dict) or not isinstance(w_map, dict):
        return None
    return parsed


def search_dimensionless_analogs(
    store: Store,
    *,
    template: str | None = None,
    target_f0_ghz: float,
    target_er: float,
    target_h_mm: float | None = None,
    top_k: int = 10,
    allow_fake: bool = False,
    substrate_table: Mapping[str, Mapping[str, float]] | None = None,
) -> dict[str, Any]:
    """Find prior RF designs and project first-order starting-range hints to a target spec.

    Every analog and projected range explicitly marks ``derived=True``,
    ``not_a_solver_result=True``, ``derived_method=DERIVED_METHOD``,
    ``solver_check_required=True``, and traceable ``asset_id`` citations.
    """
    target_f0 = _pos_float(target_f0_ghz)
    if target_f0 is None:
        raise ValueError("target_f0_ghz must be a positive finite number")
    target_er_val = _pos_float(target_er)
    if target_er_val is None:
        raise ValueError("target_er must be a positive finite number")
    target_h_val: float | None = None
    if target_h_mm is not None:
        target_h_val = _pos_float(target_h_mm)
        if target_h_val is None:
            raise ValueError("target_h_mm must be a positive finite number when provided")

    k = max(0, int(top_k))
    target_lambda_0_raw = _C_MM_GHZ / target_f0
    target_lambda_g_raw = target_lambda_0_raw / math.sqrt(target_er_val)

    base_result: dict[str, Any] = {
        "schema": SCHEMA,
        "derived": True,
        "not_a_solver_result": True,
        "derived_method": DERIVED_METHOD,
        "solver_check_required": True,
        "warning": _SOLVER_WARNING,
        "query": {
            "template": template,
            "target_f0_ghz": target_f0,
            "target_er": target_er_val,
            "target_h_mm": target_h_val,
            "target_lambda_0_mm": round(target_lambda_0_raw, 6),
            "target_lambda_g_mm": round(target_lambda_g_raw, 6),
            "top_k": k,
            "allow_fake": bool(allow_fake),
        },
        "analogs": [],
        "projected_starting_ranges": {},
        "citations": [],
        "candidate_count": 0,
        "returned_count": 0,
    }

    cols = _facet_columns(store)
    if not cols:
        return base_result
    has_dim_col = "dimensionless_json" in cols

    dim_select = "df.dimensionless_json" if has_dim_col else "NULL AS dimensionless_json"
    where_clauses = [
        "df.params_json IS NOT NULL",
        "df.params_json != ''",
        "df.params_json != '{}'",
    ]
    if not allow_fake:
        where_clauses.append("LOWER(COALESCE(df.fidelity_tier, '')) != 'fake'")
        where_clauses.append("LOWER(COALESCE(df.solver, '')) != 'fake'")

    sql = (
        f"SELECT df.asset_id, df.kind, df.template, df.run_id, df.band, df.substrate, "
        f"df.er, df.h_mm, df.f_min_ghz, df.f_max_ghz, df.feasible, df.solver, "
        f"df.fidelity_tier, df.real_solver, df.params_json, {dim_select}, a.fields_json "
        f"FROM design_facets df "
        f"LEFT JOIN assets a ON a.asset_id = df.asset_id "
        f"WHERE {' AND '.join(where_clauses)}"
    )

    rows = store.conn.execute(sql).fetchall()
    analogs: list[dict[str, Any]] = []

    for row in rows:
        data = dict(row)
        row_template = str(data.get("template") or "")
        tpl_match = bool(template and _family_matches(template, row_template))
        if template and not tpl_match:
            continue

        params, f0_ghz, er, h_mm, sub_source = _extract_row_inputs(
            data,
            substrate_table=substrate_table,
        )
        precomputed = _valid_precomputed(data.get("dimensionless_json")) if has_dim_col else None
        if precomputed is not None:
            inv = precomputed
            src_f0 = _pos_float(inv.get("f0_ghz"))
            src_er = _pos_float(inv.get("er"))
            src_h = _pos_float(inv.get("h_mm")) or h_mm
            src_lambda_g = _pos_float(inv.get("lambda_g_mm"))
            length_ratios = {
                str(pk): float(pv)
                for pk, pv in inv["length_over_lambda_g"].items()
                if _pos_float(pv) is not None
            }
            width_ratios = {
                str(pk): float(pv)
                for pk, pv in inv["width_over_h"].items()
                if _pos_float(pv) is not None
            }
        else:
            if f0_ghz is None or er is None or not params:
                continue
            inv = compute_invariants(params, f0_ghz=f0_ghz, er=er, h_mm=h_mm)
            src_f0 = _pos_float(inv.get("f0_ghz"))
            src_er = _pos_float(inv.get("er"))
            src_h = _pos_float(inv.get("h_mm"))
            src_lambda_g = _pos_float(inv.get("lambda_g_mm"))
            length_ratios = inv["length_over_lambda_g"]
            width_ratios = inv["width_over_h"]

        if src_f0 is None or src_er is None or src_lambda_g is None:
            continue
        if not length_ratios and not width_ratios:
            continue

        # Recompute unrounded source lambda_g for accurate scaling ratio.
        src_lambda_g_exact = _C_MM_GHZ / (src_f0 * math.sqrt(src_er))
        scale_factor = target_lambda_g_raw / src_lambda_g_exact
        h_scale = (target_h_val / src_h) if (target_h_val is not None and src_h is not None and src_h > 0) else None

        tpl_score = 0.45 if tpl_match else 0.0
        tier_score = _solver_tier_score(
            str(data.get("solver") or ""),
            str(data.get("fidelity_tier") or ""),
            data.get("real_solver"),
        )
        feas_score = 0.15 if data.get("feasible") == 1 else 0.0
        freq_log_dist = abs(math.log10(target_f0 / src_f0))
        er_rel_dist = abs(target_er_val - src_er) / target_er_val
        prox_score = 0.25 * math.exp(-1.5 * (freq_log_dist + er_rel_dist))
        total_score = round(tpl_score + tier_score + feas_score + prox_score, 6)

        projected_params: dict[str, dict[str, Any]] = {}
        for pk, ratio in length_ratios.items():
            projected_params[pk] = {
                "value_mm": round(ratio * target_lambda_g_raw, 6),
                "ratio": ratio,
                "basis": "length_over_lambda_g",
                "scale_factor": round(scale_factor, 6),
                "source_value": _pos_float(params.get(pk)),
                "derived": True,
                "not_a_solver_result": True,
                "derived_method": DERIVED_METHOD,
            }
        if target_h_val is not None and h_scale is not None:
            for pk, ratio in width_ratios.items():
                projected_params[pk] = {
                    "value_mm": round(ratio * target_h_val, 6),
                    "ratio": ratio,
                    "basis": "width_over_h",
                    "scale_factor": round(h_scale, 6),
                    "source_value": _pos_float(params.get(pk)),
                    "derived": True,
                    "not_a_solver_result": True,
                    "derived_method": DERIVED_METHOD,
                }

        analogs.append({
            "asset_id": str(data["asset_id"]),
            "kind": str(data.get("kind") or ""),
            "template": row_template,
            "run_id": str(data.get("run_id") or ""),
            "substrate": str(data.get("substrate") or ""),
            "substrate_source": inv.get("substrate_source") or sub_source,
            "solver": str(data.get("solver") or ""),
            "fidelity_tier": str(data.get("fidelity_tier") or ""),
            "real_solver": data.get("real_solver"),
            "feasible": data.get("feasible"),
            "src_f0_ghz": src_f0,
            "src_er": src_er,
            "src_h_mm": src_h,
            "src_lambda_g_mm": round(src_lambda_g_exact, 6),
            "scale_factor": round(scale_factor, 6),
            "h_scale": round(h_scale, 6) if h_scale is not None else None,
            "compatibility_score": total_score,
            "score_breakdown": {
                "template": round(tpl_score, 6),
                "solver_tier": round(tier_score, 6),
                "feasible": round(feas_score, 6),
                "proximity": round(prox_score, 6),
                "freq_log_distance": round(freq_log_dist, 6),
                "er_rel_distance": round(er_rel_dist, 6),
            },
            "length_over_lambda_g": length_ratios,
            "width_over_h": width_ratios,
            "projected_params": projected_params,
            "derived": True,
            "not_a_solver_result": True,
            "derived_method": DERIVED_METHOD,
            "solver_check_required": True,
        })

    analogs.sort(
        key=lambda item: (
            -item["compatibility_score"],
            item["score_breakdown"]["freq_log_distance"],
            item["asset_id"],
        )
    )
    top_analogs = analogs[:k]

    grouped: dict[str, list[tuple[float, str, str]]] = {}
    for item in top_analogs:
        aid = item["asset_id"]
        for pk, pinfo in item["projected_params"].items():
            grouped.setdefault(pk, []).append((float(pinfo["value_mm"]), aid, str(pinfo["basis"])))

    projected_starting_ranges: dict[str, dict[str, Any]] = {}
    for pk in sorted(grouped):
        entries = grouped[pk]
        vals = [e[0] for e in entries]
        bases = sorted({e[2] for e in entries})
        citations = sorted({e[1] for e in entries})
        projected_starting_ranges[pk] = {
            "min_mm": round(min(vals), 6),
            "median_mm": round(float(statistics.median(vals)), 6),
            "max_mm": round(max(vals), 6),
            "count": len(vals),
            "basis": bases[0] if len(bases) == 1 else "mixed",
            "asset_ids": citations,
            "derived": True,
            "not_a_solver_result": True,
            "derived_method": DERIVED_METHOD,
            "solver_check_required": True,
        }

    base_result["analogs"] = top_analogs
    base_result["projected_starting_ranges"] = projected_starting_ranges
    base_result["citations"] = sorted({item["asset_id"] for item in top_analogs})
    base_result["candidate_count"] = len(analogs)
    base_result["returned_count"] = len(top_analogs)
    return base_result
