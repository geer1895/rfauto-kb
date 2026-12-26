"""Dimensionless 9-D electromagnetic manifold projection and analogy search.

Maps RF design facets and waveform features into a dimensionless feature space
for cross-topology nearest-neighbor lookup, with template backfill via run_id,
shared file_id, and asset fields_json, plus optional shape invariants. Pure
stdlib core with optional lazy NumPy vectorization; never fabricates solver
metrics or physical verdicts.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
from collections import Counter
from collections.abc import Mapping, Sequence
from importlib import import_module
from typing import Any

from .store import Store

_C_MM_GHZ = 299.792458

MANIFOLD_DIMS: tuple[str, ...] = (
    "theta_elec_rad",
    "fbw_10db_pct",
    "q_loaded",
    "h_over_lambda_g",
    "er",
    "gd_ripple_norm",
    "s11_min_db",
    "s21_pass_db",
    "n_ports",
)

_DIM_WEIGHTS: dict[str, float] = {
    "theta_elec_rad": 1.2,
    "fbw_10db_pct": 1.3,
    "q_loaded": 1.3,
    "h_over_lambda_g": 1.0,
    "er": 0.7,
    "gd_ripple_norm": 1.1,
    "s11_min_db": 0.8,
    "s21_pass_db": 0.8,
    "n_ports": 0.6,
}

_FALLBACK_SCALES: dict[str, float] = {
    "theta_elec_rad": math.pi / 2.0,
    "fbw_10db_pct": 5.0,
    "q_loaded": 20.0,
    "h_over_lambda_g": 0.05,
    "er": 2.0,
    "gd_ripple_norm": 1.0,
    "s11_min_db": 10.0,
    "s21_pass_db": 2.0,
    "n_ports": 1.0,
}

_LENGTH_PARAM_PRIORITY: tuple[str, ...] = (
    "arm_len_mm",
    "arm_length_mm",
    "length_mm",
    "resonator_len_mm",
    "slot_len_mm",
    "stub_len_mm",
    "patch_len_mm",
    "l_mm",
    "len_mm",
)

_TOKEN_RE = re.compile(r"[a-z0-9_]{2,}")
_BAND_RANGE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*[-–~to]+\s*(\d+(?:\.\d+)?)\s*(ghz|mhz|hz)?", re.I)
_BAND_SINGLE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(ghz|mhz|hz)?\s*$", re.I)
_DIM_WEIGHTS_TUPLE: tuple[float, ...] = tuple(_DIM_WEIGHTS[d] for d in MANIFOLD_DIMS)
_FALLBACK_SCALES_TUPLE: tuple[float, ...] = tuple(_FALLBACK_SCALES[d] for d in MANIFOLD_DIMS)
_N_DIMS = len(MANIFOLD_DIMS)
_SQRT = math.sqrt
_TWO_PI = 2.0 * math.pi
_ISFINITE = math.isfinite
_NAN = float("nan")


def _try_numpy() -> Any | None:
    """Lazily import NumPy without adding a hard dependency or static import."""
    try:
        return import_module("numpy")
    except Exception:
        return None


def _fetch_all_tuples(
    conn: Any,
    sql: str,
    params: Sequence[Any] = (),
) -> list[tuple[Any, ...]]:
    """Execute SQL and fetch raw tuples, bypassing sqlite3.Row allocation overhead."""
    prev = getattr(conn, "row_factory", None)
    if prev is None:
        return conn.execute(sql, params).fetchall()
    conn.row_factory = None
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.row_factory = prev


def _schema_snapshot(store: Store) -> tuple[set[str], dict[str, set[str]]]:
    """Read table existence and column sets once per search call."""
    conn = store.conn
    rows = _fetch_all_tuples(
        conn,
        "SELECT name FROM sqlite_master WHERE type = 'table' "
        "AND name IN ('design_facets', 'waveform_features', 'assets', 'file_assets', 'files')",
    )
    tables = {str(r[0]) for r in rows}
    cols: dict[str, set[str]] = {}
    for name in ("design_facets", "waveform_features", "assets"):
        if name in tables:
            cols[name] = {str(r[1]) for r in _fetch_all_tuples(conn, f"PRAGMA table_info({name})")}
        else:
            cols[name] = set()
    return tables, cols


def _has_json1(conn: Any) -> bool:
    try:
        row = conn.execute("SELECT json_valid('{}')").fetchone()
        return bool(row and row[0] == 1)
    except sqlite3.Error:
        return False


def _sql_json_template_slot(col: str, path: str) -> str:
    return (
        f"CASE WHEN json_type({col}, '{path}') = 'text' "
        f"THEN NULLIF(trim(json_extract({col}, '{path}')), '') "
        f"WHEN json_type({col}, '{path}') IN ('integer', 'real') "
        f"AND json_extract({col}, '{path}') != 0 "
        f"THEN trim(CAST(json_extract({col}, '{path}') AS TEXT)) "
        "ELSE NULL END"
    )


def _sql_template_expr(alias: str, *, guard_empty_col: str | None = None) -> str:
    """Build a SQLite JSON1 expression matching _extract_template_from_fields."""
    col = f"{alias}.fields_json"
    slots = ", ".join(
        _sql_json_template_slot(col, path)
        for path in ("$.verdict_record.template", "$.template", "$.template_family", "$.campaign")
    )
    guard = f"WHEN trim(coalesce({guard_empty_col}, '')) != '' THEN '' " if guard_empty_col else ""
    return (
        "CASE "
        f"{guard}"
        f"WHEN {col} IS NULL OR {col} = '' OR {col} = '{{}}' THEN '' "
        f"WHEN json_valid({col}) THEN coalesce({slots}, '') "
        "ELSE '' END"
    )


def _finite_float(value: Any) -> float | None:
    if value is None:
        return None
    t = type(value)
    if t is float:
        return value if _ISFINITE(value) else None
    if t is int:
        return float(value)
    if t is bool:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if _ISFINITE(num) else None


def _pos_float(value: Any) -> float | None:
    num = _finite_float(value)
    return num if (num is not None and num > 0.0) else None


def _safe_json_dict(raw: Any) -> dict[str, Any]:
    if type(raw) is str:
        if not raw or raw == "{}" or not raw.strip():
            return {}
        try:
            parsed = json.loads(raw)
        except (ValueError, TypeError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    if isinstance(raw, dict):
        return raw
    return {}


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
    if u == "hz":
        return value / 1e9
    return value


def _extract_template_from_fields(fields: Mapping[str, Any]) -> str:
    """Extract template name from fields_json using deterministic priority order."""
    vr = fields.get("verdict_record")
    if isinstance(vr, Mapping):
        val = str(vr.get("template") or "").strip()
        if val:
            return val
    for key in ("template", "template_family", "campaign"):
        val = str(fields.get(key) or "").strip()
        if val:
            return val
    return ""


def _extract_f_center_ghz(
    facet_row: Mapping[str, Any],
    wf_row: Mapping[str, Any],
    dim_map: Mapping[str, Any],
) -> float | None:
    for key in ("f_center_ghz", "f0_ghz", "f_res_ghz"):
        val = _pos_float(wf_row.get(key))
        if val is not None:
            return val
        val = _pos_float(facet_row.get(key))
        if val is not None:
            return val

    f_min = _pos_float(facet_row.get("f_min_ghz"))
    f_max = _pos_float(facet_row.get("f_max_ghz"))
    if f_min is not None and f_max is not None and f_max >= f_min:
        return 0.5 * (f_min + f_max)
    if f_min is not None:
        return f_min
    if f_max is not None:
        return f_max

    band = facet_row.get("band")
    if isinstance(band, str) and band.strip():
        m_range = _BAND_RANGE_RE.search(band)
        if m_range:
            lo = _pos_float(m_range.group(1))
            hi = _pos_float(m_range.group(2))
            unit = m_range.group(3)
            if lo is not None and hi is not None and hi >= lo:
                return _unit_to_ghz(0.5 * (lo + hi), unit)
        m_single = _BAND_SINGLE_RE.match(band)
        if m_single:
            val = _pos_float(m_single.group(1))
            if val is not None:
                return _unit_to_ghz(val, m_single.group(2))

    return _pos_float(dim_map.get("f0_ghz"))


def _pick_length_ratio(dim_map: Mapping[str, Any]) -> float | None:
    raw = dim_map.get("length_over_lambda_g")
    if not isinstance(raw, Mapping) or not raw:
        return None
    lower_map = {str(k).lower(): v for k, v in raw.items()}
    for key in _LENGTH_PARAM_PRIORITY:
        if key in lower_map:
            ratio = _pos_float(lower_map[key])
            if ratio is not None:
                return ratio
    for key in sorted(lower_map):
        ratio = _pos_float(lower_map[key])
        if ratio is not None:
            return ratio
    return None


def _pick_length_mm(params_map: Mapping[str, Any], facet_row: Mapping[str, Any]) -> float | None:
    lower_params = {str(k).lower(): v for k, v in params_map.items()}
    for key in _LENGTH_PARAM_PRIORITY:
        if key in lower_params:
            val = _pos_float(lower_params[key])
            if val is not None:
                return val
        if key in facet_row:
            val = _pos_float(facet_row.get(key))
            if val is not None:
                return val
    return None


def _compute_shape_invariants(
    facet_row: Mapping[str, Any],
    wf_row: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Compute optional shape invariants strictly from recorded values."""
    dim_map = _safe_json_dict(facet_row.get("dimensionless_json"))
    wf_extra = _safe_json_dict(wf_row.get("features_json"))
    inv: dict[str, Any] = {}

    q_loaded = _pos_float(wf_row.get("q_loaded"))
    if q_loaded is None:
        q_loaded = _pos_float(facet_row.get("q_loaded"))
    fbw = _pos_float(wf_row.get("fbw_10db_pct"))
    if fbw is None:
        fbw = _pos_float(facet_row.get("fbw_10db_pct"))
    if q_loaded is not None and fbw is not None:
        inv["q_bw_product"] = round(q_loaded * (fbw / 100.0), 6)

    flatness = _finite_float(wf_row.get("s21_ripple_db"))
    if flatness is None:
        flatness = _finite_float(facet_row.get("s21_ripple_db"))
    if flatness is None:
        flatness = _finite_float(wf_extra.get("passband_flatness_db"))
    if flatness is None:
        flatness = _finite_float(wf_extra.get("s21_ripple_db"))
    if flatness is None:
        flatness = _finite_float(dim_map.get("passband_flatness_db"))
    if flatness is not None and flatness >= 0.0:
        inv["passband_flatness_db"] = round(flatness, 6)

    tz_count: int | None = None
    for src in (wf_extra, dim_map):
        raw_cnt = src.get("tz_count")
        if isinstance(raw_cnt, int) and not isinstance(raw_cnt, bool) and raw_cnt >= 0:
            tz_count = raw_cnt
            break
        raw_f = _finite_float(raw_cnt)
        if raw_f is not None and raw_f >= 0.0 and raw_f.is_integer():
            tz_count = int(raw_f)
            break
        for list_key in ("transmission_zeros_ghz", "tz_freqs_ghz", "notch_freqs_ghz"):
            raw_list = src.get(list_key)
            if isinstance(raw_list, list):
                tz_count = len(raw_list)
                break
        if tz_count is not None:
            break
    if tz_count is not None:
        inv["tz_count"] = tz_count

    slope = None
    for key in ("passband_slope_db_per_ghz", "s21_slope_db_per_ghz"):
        slope = _finite_float(wf_extra.get(key))
        if slope is None:
            slope = _finite_float(dim_map.get(key))
        if slope is not None:
            break
    if slope is not None:
        inv["passband_slope_db_per_ghz"] = round(slope, 6)

    if not inv:
        return None
    inv["derived"] = True
    return inv


def project_em_point(
    facet_row: Mapping[str, Any],
    wf_row: Mapping[str, Any] | None = None,
) -> dict[str, float]:
    """Project a design facet and optional waveform feature row into the 9-D EM manifold.

    Only finite values derived from recorded fields are returned.
    """
    wf = wf_row or {}
    dim_map = _safe_json_dict(facet_row.get("dimensionless_json"))
    params_map = _safe_json_dict(facet_row.get("params_json"))
    if not params_map and isinstance(facet_row.get("params"), Mapping):
        params_map = dict(facet_row["params"])

    f_center = _extract_f_center_ghz(facet_row, wf, dim_map)
    er = _pos_float(facet_row.get("er"))
    if er is None:
        er = _pos_float(dim_map.get("er"))
    h_mm = _pos_float(facet_row.get("h_mm"))
    if h_mm is None:
        h_mm = _pos_float(dim_map.get("h_mm"))

    lambda_g_mm: float | None = None
    if f_center is not None and er is not None:
        denom = f_center * math.sqrt(er)
        if denom > 0.0 and math.isfinite(denom):
            cand_lg = _C_MM_GHZ / denom
            if math.isfinite(cand_lg) and cand_lg > 0.0:
                lambda_g_mm = cand_lg

    vec: dict[str, float] = {}

    # 1. theta_elec_rad
    theta = _finite_float(facet_row.get("theta_elec_rad"))
    if theta is None:
        theta = _finite_float(wf.get("theta_elec_rad"))
    if theta is None:
        theta = _finite_float(dim_map.get("theta_elec_rad"))
    if theta is None:
        ratio = _pick_length_ratio(dim_map)
        if ratio is not None:
            theta = 2.0 * math.pi * ratio
    if theta is None and lambda_g_mm is not None and lambda_g_mm > 0.0:
        len_mm = _pick_length_mm(params_map, facet_row)
        if len_mm is not None:
            theta = 2.0 * math.pi * (len_mm / lambda_g_mm)
    if theta is not None and math.isfinite(theta) and theta >= 0.0:
        vec["theta_elec_rad"] = round(theta, 6)

    # 2. fbw_10db_pct
    fbw = _finite_float(wf.get("fbw_10db_pct"))
    if fbw is None:
        fbw = _finite_float(facet_row.get("fbw_10db_pct"))
    if fbw is not None and fbw >= 0.0:
        vec["fbw_10db_pct"] = round(fbw, 6)

    # 3. q_loaded
    q_loaded = _pos_float(wf.get("q_loaded"))
    if q_loaded is None:
        q_loaded = _pos_float(facet_row.get("q_loaded"))
    if q_loaded is not None:
        vec["q_loaded"] = round(q_loaded, 6)

    # 4. h_over_lambda_g
    h_over_lg = _pos_float(facet_row.get("h_over_lambda_g"))
    if h_over_lg is None:
        h_over_lg = _pos_float(dim_map.get("h_over_lambda_g"))
    if h_over_lg is None and h_mm is not None and lambda_g_mm is not None and lambda_g_mm > 0.0:
        h_over_lg = h_mm / lambda_g_mm
    if h_over_lg is not None and math.isfinite(h_over_lg):
        vec["h_over_lambda_g"] = round(h_over_lg, 6)

    # 5. er
    if er is not None:
        vec["er"] = round(er, 6)

    # 6. gd_ripple_norm = gd_ripple_ns * f_center_ghz
    gd_norm = _finite_float(facet_row.get("gd_ripple_norm"))
    if gd_norm is None:
        gd_norm = _finite_float(wf.get("gd_ripple_norm"))
    if gd_norm is None:
        gd_ns = _finite_float(wf.get("gd_ripple_ns"))
        if gd_ns is None:
            gd_ns = _finite_float(facet_row.get("gd_ripple_ns"))
        if gd_ns is not None and gd_ns >= 0.0 and f_center is not None:
            gd_norm = gd_ns * f_center
    if gd_norm is not None and gd_norm >= 0.0 and math.isfinite(gd_norm):
        vec["gd_ripple_norm"] = round(gd_norm, 6)

    # 7. s11_min_db
    s11_min = _finite_float(wf.get("s11_min_db"))
    if s11_min is None:
        s11_min = _finite_float(facet_row.get("s11_min_db"))
    if s11_min is not None:
        vec["s11_min_db"] = round(s11_min, 6)

    # 8. s21_pass_db
    s21_pass = _finite_float(facet_row.get("s21_pass_db"))
    if s21_pass is None:
        s21_pass = _finite_float(wf.get("s21_pass_db"))
    if s21_pass is None:
        s21_pass = _finite_float(wf.get("s21_min_db"))
    if s21_pass is None:
        s21_pass = _finite_float(facet_row.get("s21_min_db"))
    if s21_pass is None:
        s21_pass = _finite_float(facet_row.get("s21_max_db"))
    if s21_pass is not None:
        vec["s21_pass_db"] = round(s21_pass, 6)

    # 9. n_ports
    n_ports = _pos_float(facet_row.get("n_ports"))
    if n_ports is None:
        n_ports = _pos_float(wf.get("n_ports"))
    if n_ports is not None:
        vec["n_ports"] = round(n_ports, 6)

    return vec


def _tokenize(text: str) -> set[str]:
    tokens: set[str] = set()
    for tok in _TOKEN_RE.findall((text or "").lower()):
        tokens.add(tok)
        if "_" in tok:
            tokens.update(part for part in tok.split("_") if len(part) >= 2)
    return tokens


def _extract_f_center_fast(
    f_min_raw: Any,
    f_max_raw: Any,
    band: Any,
    wf_f_res_raw: Any,
    dim_map: Mapping[str, Any],
) -> float | None:
    val = _pos_float(wf_f_res_raw)
    if val is not None:
        return val
    f_min = _pos_float(f_min_raw)
    f_max = _pos_float(f_max_raw)
    if f_min is not None and f_max is not None and f_max >= f_min:
        return 0.5 * (f_min + f_max)
    if f_min is not None:
        return f_min
    if f_max is not None:
        return f_max
    if type(band) is str and band.strip():
        m_range = _BAND_RANGE_RE.search(band)
        if m_range:
            lo = _pos_float(m_range.group(1))
            hi = _pos_float(m_range.group(2))
            unit = m_range.group(3)
            if lo is not None and hi is not None and hi >= lo:
                return _unit_to_ghz(0.5 * (lo + hi), unit)
        m_single = _BAND_SINGLE_RE.match(band)
        if m_single:
            val = _pos_float(m_single.group(1))
            if val is not None:
                return _unit_to_ghz(val, m_single.group(2))
    return _pos_float(dim_map.get("f0_ghz")) if dim_map else None


def _project_candidate_tuple(
    er_raw: Any,
    h_mm_raw: Any,
    f_min_raw: Any,
    f_max_raw: Any,
    band: Any,
    df_s11_min: Any,
    df_s21_min: Any,
    df_s21_max: Any,
    df_n_ports: Any,
    params_json: Any,
    dim_json: Any,
    wf_f_res: Any,
    wf_s11_min: Any,
    wf_fbw: Any,
    wf_q_loaded: Any,
    wf_s21_min: Any,
    wf_gd_ns: Any,
    wf_n_ports: Any,
) -> tuple[float, ...]:
    """Project a DB row tuple directly to a 9-D float tuple (NaN for missing dims)."""
    dim_map = _safe_json_dict(dim_json) if (dim_json and dim_json != "{}") else {}

    f_center = _extract_f_center_fast(f_min_raw, f_max_raw, band, wf_f_res, dim_map)
    er = _pos_float(er_raw)
    if er is None and dim_map:
        er = _pos_float(dim_map.get("er"))
    h_mm = _pos_float(h_mm_raw)
    if h_mm is None and dim_map:
        h_mm = _pos_float(dim_map.get("h_mm"))

    lambda_g_mm: float | None = None
    if f_center is not None and er is not None:
        denom = f_center * _SQRT(er)
        if denom > 0.0 and _ISFINITE(denom):
            cand_lg = _C_MM_GHZ / denom
            if _ISFINITE(cand_lg) and cand_lg > 0.0:
                lambda_g_mm = cand_lg

    # 1. theta_elec_rad (lazy-parse params_json only when needed)
    theta: float | None = None
    if dim_map:
        theta = _finite_float(dim_map.get("theta_elec_rad"))
        if theta is None:
            ratio = _pick_length_ratio(dim_map)
            if ratio is not None:
                theta = _TWO_PI * ratio
    if theta is None and lambda_g_mm is not None and lambda_g_mm > 0.0 and params_json and params_json != "{}":
        params_map = _safe_json_dict(params_json)
        if params_map:
            len_mm = _pick_length_mm(params_map, {})
            if len_mm is not None:
                theta = _TWO_PI * (len_mm / lambda_g_mm)
    v_theta = round(theta, 6) if (theta is not None and _ISFINITE(theta) and theta >= 0.0) else _NAN

    # 2. fbw_10db_pct
    fbw = _finite_float(wf_fbw)
    v_fbw = round(fbw, 6) if (fbw is not None and fbw >= 0.0) else _NAN

    # 3. q_loaded
    q_loaded = _pos_float(wf_q_loaded)
    v_q = round(q_loaded, 6) if q_loaded is not None else _NAN

    # 4. h_over_lambda_g
    h_over_lg = _pos_float(dim_map.get("h_over_lambda_g")) if dim_map else None
    if h_over_lg is None and h_mm is not None and lambda_g_mm is not None and lambda_g_mm > 0.0:
        h_over_lg = h_mm / lambda_g_mm
    v_h_lg = round(h_over_lg, 6) if (h_over_lg is not None and _ISFINITE(h_over_lg)) else _NAN

    # 5. er
    v_er = round(er, 6) if er is not None else _NAN

    # 6. gd_ripple_norm = gd_ripple_ns * f_center_ghz
    gd_ns = _finite_float(wf_gd_ns)
    if gd_ns is not None and gd_ns >= 0.0 and f_center is not None:
        gd_norm = gd_ns * f_center
        v_gd = round(gd_norm, 6) if (gd_norm >= 0.0 and _ISFINITE(gd_norm)) else _NAN
    else:
        v_gd = _NAN

    # 7. s11_min_db
    s11_min = _finite_float(wf_s11_min)
    if s11_min is None:
        s11_min = _finite_float(df_s11_min)
    v_s11 = round(s11_min, 6) if s11_min is not None else _NAN

    # 8. s21_pass_db
    s21_pass = _finite_float(wf_s21_min)
    if s21_pass is None:
        s21_pass = _finite_float(df_s21_min)
    if s21_pass is None:
        s21_pass = _finite_float(df_s21_max)
    v_s21 = round(s21_pass, 6) if s21_pass is not None else _NAN

    # 9. n_ports
    n_ports = _pos_float(df_n_ports)
    if n_ports is None:
        n_ports = _pos_float(wf_n_ports)
    v_n_ports = round(n_ports, 6) if n_ports is not None else _NAN

    return (v_theta, v_fbw, v_q, v_h_lg, v_er, v_gd, v_s11, v_s21, v_n_ports)


def _load_sibling_templates_by_run(
    store: Store,
    run_ids: list[str],
    *,
    has_run_id: bool | None = None,
) -> dict[str, str]:
    if not run_ids:
        return {}
    if has_run_id is None:
        has_run_id = "run_id" in _table_columns(store, "design_facets")
    if not has_run_id:
        return {}
    counts: dict[str, Counter[str]] = {}
    chunk_size = 400
    for i in range(0, len(run_ids), chunk_size):
        chunk = run_ids[i : i + chunk_size]
        placeholders = ",".join("?" for _ in chunk)
        sql = (
            "SELECT run_id, trim(coalesce(template, '')) "
            "FROM design_facets "
            f"WHERE run_id IN ({placeholders}) AND trim(coalesce(template, '')) != ''"
        )
        for rid_raw, tpl_raw in _fetch_all_tuples(store.conn, sql, chunk):
            rid = str(rid_raw or "").strip()
            tpl = str(tpl_raw or "").strip()
            if rid and tpl:
                counts.setdefault(rid, Counter())[tpl] += 1
    return {
        rid: sorted(counter.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
        for rid, counter in counts.items()
    }


def _record_first_two(
    bucket: dict[str, list[tuple[str, str]]],
    fid: str,
    aid: str,
    tpl: str,
) -> None:
    """Keep the two lexicographically smallest distinct (asset_id, tpl) pairs per file_id."""
    items = bucket.get(fid)
    if items is None:
        bucket[fid] = [(aid, tpl)]
        return
    if len(items) == 1:
        first_aid = items[0][0]
        if aid == first_aid:
            return
        if aid < first_aid:
            items.insert(0, (aid, tpl))
        else:
            items.append((aid, tpl))
        return
    first_aid, second_aid = items[0][0], items[1][0]
    if aid == first_aid or aid == second_aid:
        return
    if aid < first_aid:
        items[1] = items[0]
        items[0] = (aid, tpl)
    elif aid < second_aid:
        items[1] = (aid, tpl)


def _load_sibling_templates_by_file(
    store: Store,
    asset_ids: list[str],
    *,
    has_file_assets: bool | None = None,
    has_asset_fields: bool | None = None,
    has_json1: bool | None = None,
) -> dict[str, str]:
    if not asset_ids:
        return {}
    if has_file_assets is None:
        has_file_assets = _table_exists(store, "file_assets")
    if not has_file_assets:
        return {}

    conn = store.conn
    chunk_size = 400

    # Step 1: map target asset_ids -> file_ids (avoids O(k^2) self-join on file_assets).
    aid_to_fids: dict[str, list[str]] = {}
    all_fids: set[str] = set()
    for i in range(0, len(asset_ids), chunk_size):
        chunk = asset_ids[i : i + chunk_size]
        placeholders = ",".join("?" for _ in chunk)
        sql = f"SELECT asset_id, file_id FROM file_assets WHERE asset_id IN ({placeholders})"
        for aid_raw, fid_raw in _fetch_all_tuples(conn, sql, chunk):
            aid = str(aid_raw)
            fid = str(fid_raw)
            fids = aid_to_fids.get(aid)
            if fids is None:
                aid_to_fids[aid] = [fid]
            elif fid not in fids:
                fids.append(fid)
            all_fids.add(fid)

    if not all_fids:
        return {}

    # Step 2: count sibling design_facets templates per file_id in a single pass.
    fid_list = sorted(all_fids)
    fid_counts: dict[str, Counter[str]] = {}
    for i in range(0, len(fid_list), chunk_size):
        chunk = fid_list[i : i + chunk_size]
        placeholders = ",".join("?" for _ in chunk)
        sql = (
            "SELECT fa.file_id, trim(coalesce(df.template, '')) "
            "FROM file_assets fa "
            "JOIN design_facets df ON df.asset_id = fa.asset_id "
            f"WHERE fa.file_id IN ({placeholders}) AND trim(coalesce(df.template, '')) != ''"
        )
        for fid_raw, tpl_raw in _fetch_all_tuples(conn, sql, chunk):
            tpl = str(tpl_raw or "").strip()
            if tpl:
                fid_counts.setdefault(str(fid_raw), Counter())[tpl] += 1

    out: dict[str, str] = {}
    for aid, fids in aid_to_fids.items():
        if len(fids) == 1:
            counter = fid_counts.get(fids[0])
            if counter:
                out[aid] = sorted(counter.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
        else:
            merged: Counter[str] = Counter()
            for fid in fids:
                counter = fid_counts.get(fid)
                if counter:
                    merged.update(counter)
            if merged:
                out[aid] = sorted(merged.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]

    # Step 3: for assets still missing a template, extract sibling templates from assets.fields_json.
    missing = [aid for aid in asset_ids if aid not in out and aid in aid_to_fids]
    if not missing:
        return out
    if has_asset_fields is None:
        has_asset_fields = _table_exists(store, "assets") and "fields_json" in _table_columns(store, "assets")
    if not has_asset_fields:
        return out

    if has_json1 is None:
        has_json1 = _has_json1(conn)

    missing_fids = sorted({fid for aid in missing for fid in aid_to_fids[aid]})
    fid_top2: dict[str, list[tuple[str, str]]] = {}
    if has_json1:
        tpl_expr = _sql_template_expr("a")
        for i in range(0, len(missing_fids), chunk_size):
            chunk = missing_fids[i : i + chunk_size]
            placeholders = ",".join("?" for _ in chunk)
            sql = (
                f"SELECT fa.file_id, a.asset_id, {tpl_expr} "
                "FROM file_assets fa "
                "JOIN assets a ON a.asset_id = fa.asset_id "
                f"WHERE fa.file_id IN ({placeholders}) "
                "AND a.fields_json IS NOT NULL AND a.fields_json != '' AND a.fields_json != '{}'"
            )
            for fid_raw, aid_raw, tpl_raw in _fetch_all_tuples(conn, sql, chunk):
                tpl = str(tpl_raw or "").strip()
                if tpl:
                    _record_first_two(fid_top2, str(fid_raw), str(aid_raw), tpl)
    else:
        for i in range(0, len(missing_fids), chunk_size):
            chunk = missing_fids[i : i + chunk_size]
            placeholders = ",".join("?" for _ in chunk)
            sql = (
                "SELECT fa.file_id, a.asset_id, a.fields_json "
                "FROM file_assets fa "
                "JOIN assets a ON a.asset_id = fa.asset_id "
                f"WHERE fa.file_id IN ({placeholders}) "
                "AND a.fields_json IS NOT NULL AND a.fields_json != '' AND a.fields_json != '{}'"
            )
            for fid_raw, aid_raw, fj_raw in _fetch_all_tuples(conn, sql, chunk):
                tpl = _extract_template_from_fields(_safe_json_dict(fj_raw))
                if tpl:
                    _record_first_two(fid_top2, str(fid_raw), str(aid_raw), tpl)

    for aid in missing:
        best_aid: str | None = None
        best_tpl = ""
        for fid in aid_to_fids[aid]:
            for cand_aid, cand_tpl in fid_top2.get(fid, ()):
                if cand_aid == aid:
                    continue
                if best_aid is None or cand_aid < best_aid:
                    best_aid = cand_aid
                    best_tpl = cand_tpl
        if best_tpl:
            out[aid] = best_tpl
    return out


def _load_asset_meta(
    store: Store,
    asset_ids: list[str],
    *,
    has_assets: bool | None = None,
    has_files: bool | None = None,
) -> dict[str, dict[str, str]]:
    if not asset_ids:
        return {}
    if has_assets is None:
        has_assets = _table_exists(store, "assets")
    if not has_assets:
        return {}
    if has_files is None:
        has_files = _table_exists(store, "file_assets") and _table_exists(store, "files")
    meta: dict[str, dict[str, str]] = {}
    chunk_size = 400
    for i in range(0, len(asset_ids), chunk_size):
        chunk = asset_ids[i : i + chunk_size]
        placeholders = ",".join("?" for _ in chunk)
        if has_files:
            sql = (
                "SELECT a.asset_id, a.title, "
                "  (SELECT f.rel_path FROM file_assets fa "
                "   JOIN files f ON f.file_id = fa.file_id "
                "   WHERE fa.asset_id = a.asset_id "
                "   ORDER BY f.rel_path LIMIT 1) "
                f"FROM assets a WHERE a.asset_id IN ({placeholders})"
            )
        else:
            sql = (
                "SELECT a.asset_id, a.title, '' "
                f"FROM assets a WHERE a.asset_id IN ({placeholders})"
            )
        for aid_raw, title_raw, rel_raw in _fetch_all_tuples(store.conn, sql, chunk):
            meta[str(aid_raw)] = {
                "title": str(title_raw or ""),
                "rel_path": str(rel_raw or ""),
            }
    return meta


def _load_rules(
    store: Store,
    *,
    has_assets: bool | None = None,
    has_files: bool | None = None,
    nda_blocked: set[str] | None = None,
) -> list[dict[str, Any]]:
    if has_assets is None:
        has_assets = _table_exists(store, "assets")
    if not has_assets:
        return []
    if nda_blocked is None:
        from .causal_graph import nda_asset_ids

        nda_blocked = nda_asset_ids(store)
    if has_files is None:
        has_files = _table_exists(store, "file_assets") and _table_exists(store, "files")
    if has_files:
        sql = (
            "SELECT a.asset_id, a.title, a.text, a.tags_json, "
            "  (SELECT f.rel_path FROM file_assets fa "
            "   JOIN files f ON f.file_id = fa.file_id "
            "   WHERE fa.asset_id = a.asset_id "
            "   ORDER BY f.rel_path LIMIT 1) "
            "FROM assets a WHERE a.kind = 'rule' ORDER BY a.asset_id"
        )
    else:
        sql = (
            "SELECT a.asset_id, a.title, a.text, a.tags_json, '' "
            "FROM assets a WHERE a.kind = 'rule' ORDER BY a.asset_id"
        )
    rules: list[dict[str, Any]] = []
    for aid_raw, title_raw, text_raw, tags_raw, rel_raw in _fetch_all_tuples(store.conn, sql):
        aid = str(aid_raw)
        if aid in nda_blocked:
            continue
        title = str(title_raw or "")
        text = str(text_raw or "")
        try:
            tags = json.loads(tags_raw or "[]") if isinstance(tags_raw, str) else []
        except (ValueError, TypeError):
            tags = []
        tags_str = " ".join(str(t) for t in tags if isinstance(t, str))
        rules.append({
            "asset_id": str(aid_raw),
            "title": title,
            "rel_path": str(rel_raw or ""),
            "tokens": _tokenize(f"{title} {text} {tags_str}"),
        })
    return rules


def _match_rules(
    rules: list[dict[str, Any]],
    template: str,
    substrate: str,
    band: str,
    *,
    limit: int = 3,
) -> list[dict[str, Any]]:
    if not rules:
        return []
    query_tokens = _tokenize(f"{template} {substrate} {band}")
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


def _compute_scales(
    target_vector: Mapping[str, float],
    candidates: list[dict[str, Any]],
) -> dict[str, float]:
    scales: dict[str, float] = {}
    for dim in MANIFOLD_DIMS:
        vals: list[float] = []
        if dim in target_vector:
            vals.append(target_vector[dim])
        for cand in candidates:
            if dim in cand["vector"]:
                vals.append(cand["vector"][dim])
        if len(vals) >= 2:
            mean = sum(vals) / len(vals)
            var = sum((v - mean) ** 2 for v in vals) / len(vals)
            std = math.sqrt(var)
            scales[dim] = std if std > 1e-6 else _FALLBACK_SCALES[dim]
        else:
            scales[dim] = _FALLBACK_SCALES[dim]
    return scales


def _score_candidates_python(
    target_vector: Mapping[str, float],
    vectors: list[tuple[float, ...]],
    cand_ids: list[str],
    min_dims: int,
    limit: int,
) -> list[tuple[int, float, float]]:
    """Pure-Python scoring returning (cand_idx, effective_dist, similarity) for top-K."""
    n = len(vectors)
    if n == 0:
        return []
    t_vals = [target_vector.get(dim) for dim in MANIFOLD_DIMS]
    t_present = [j for j, v in enumerate(t_vals) if v is not None]
    if len(t_present) < min_dims:
        return []

    scales: list[float] = []
    for j in range(_N_DIMS):
        vals: list[float] = []
        tv = t_vals[j]
        if tv is not None:
            vals.append(tv)
        for vec in vectors:
            v = vec[j]
            if _ISFINITE(v):
                vals.append(v)
        count = len(vals)
        if count >= 2:
            mean = sum(vals) / count
            var = sum((v - mean) ** 2 for v in vals) / count
            std = _SQRT(var)
            scales.append(std if std > 1e-6 else _FALLBACK_SCALES_TUPLE[j])
        else:
            scales.append(_FALLBACK_SCALES_TUPLE[j])

    inv_n_dims = 1.0 / float(_N_DIMS)
    scored: list[tuple[float, int, str, int, float]] = []
    for idx, vec in enumerate(vectors):
        n_shared = 0
        w_sum = 0.0
        sq_sum = 0.0
        for j in t_present:
            cv = vec[j]
            if _ISFINITE(cv):
                n_shared += 1
                w = _DIM_WEIGHTS_TUPLE[j]
                w_sum += w
                diff = (t_vals[j] - cv) / scales[j]  # type: ignore[operator]
                sq_sum += w * (diff * diff)
        if n_shared < min_dims:
            continue
        raw_dist = _SQRT(sq_sum / w_sum)
        coverage = n_shared * inv_n_dims
        effective_dist = raw_dist / (0.5 + 0.5 * coverage)
        similarity = 1.0 / (1.0 + effective_dist)
        scored.append((effective_dist, -n_shared, cand_ids[idx], idx, similarity))

    scored.sort(key=lambda item: (item[0], item[1], item[2]))
    return [(item[3], item[0], item[4]) for item in scored[:limit]]


def _score_candidates_numpy(
    np: Any,
    target_vector: Mapping[str, float],
    vectors: list[tuple[float, ...]],
    cand_ids: list[str],
    min_dims: int,
    limit: int,
    *,
    ids_sorted: bool = False,
) -> list[tuple[int, float, float]]:
    """Vectorized NumPy (N, 9) masked scoring returning top-K (cand_idx, dist, sim)."""
    n = len(vectors)
    if n == 0:
        return []
    t_vec = np.array([target_vector.get(dim, _NAN) for dim in MANIFOLD_DIMS], dtype=np.float64)
    t_mask = np.isfinite(t_vec)
    if int(t_mask.sum()) < min_dims:
        return []

    mat = np.asarray(vectors, dtype=np.float64)
    mask = np.isfinite(mat)
    weights = np.asarray(_DIM_WEIGHTS_TUPLE, dtype=np.float64)
    fallbacks = np.asarray(_FALLBACK_SCALES_TUPLE, dtype=np.float64)

    counts = mask.sum(axis=0, dtype=np.int64) + t_mask.astype(np.int64)
    safe_vals = np.where(mask, mat, 0.0)
    t_safe = np.where(t_mask, t_vec, 0.0)
    sums = safe_vals.sum(axis=0) + t_safe
    means = np.divide(sums, counts, out=np.zeros(_N_DIMS, dtype=np.float64), where=counts > 0)
    diffs_m = np.where(mask, mat - means, 0.0)
    diffs_t = np.where(t_mask, t_vec - means, 0.0)
    var_sums = (diffs_m * diffs_m).sum(axis=0) + diffs_t * diffs_t
    vars_ = np.divide(var_sums, counts, out=np.zeros(_N_DIMS, dtype=np.float64), where=counts >= 2)
    stds = np.sqrt(vars_)
    scales = np.where((counts >= 2) & (stds > 1e-6), stds, fallbacks)

    shared_mask = mask & t_mask[None, :]
    n_shared = shared_mask.sum(axis=1)
    eligible_idx = np.flatnonzero(n_shared >= min_dims)
    if eligible_idx.size == 0:
        return []

    el_shared = shared_mask[eligible_idx]
    el_n_shared = n_shared[eligible_idx]
    el_mat = np.where(el_shared, mat[eligible_idx], 0.0)
    el_t = np.where(el_shared, t_vec[None, :], 0.0)
    norm_diff = (el_mat - el_t) / scales[None, :]
    w_mat = np.where(el_shared, weights[None, :], 0.0)
    w_sum = w_mat.sum(axis=1)
    sq_sum = (w_mat * norm_diff * norm_diff).sum(axis=1)
    raw_dist = np.sqrt(sq_sum / w_sum)
    coverage = el_n_shared / float(_N_DIMS)
    effective_dist = raw_dist / (0.5 + 0.5 * coverage)
    similarity = 1.0 / (1.0 + effective_dist)

    order = np.lexsort((eligible_idx, -el_n_shared, effective_dist))
    if not ids_sorted and order.size > 0:
        top_k_end = min(limit, int(order.size))
        cut_pos = int(order[top_k_end - 1])
        cut_d = effective_dist[cut_pos]
        cut_n = el_n_shared[cut_pos]
        end = top_k_end
        while end < int(order.size):
            p = int(order[end])
            if effective_dist[p] == cut_d and el_n_shared[p] == cut_n:
                end += 1
            else:
                break
        chosen = [int(p) for p in order[:end]]
        chosen.sort(
            key=lambda p: (
                float(effective_dist[p]),
                -int(el_n_shared[p]),
                cand_ids[int(eligible_idx[p])],
            )
        )
        top_positions = chosen[:limit]
    else:
        top_positions = [int(p) for p in order[:limit]]

    return [
        (int(eligible_idx[p]), float(effective_dist[p]), float(similarity[p]))
        for p in top_positions
    ]


def _has_manifold_index(store: Store) -> bool:
    row = store.conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'em_manifold_index'"
    ).fetchone()
    return row is not None


def _log_bin(val: float | None, *, base: float = 1.6, lo: float = 0.2, hi: float = 500.0) -> str:
    if val is None or not _ISFINITE(val) or val <= 0.0:
        return "*"
    clamped = max(lo, min(hi, float(val)))
    idx = int(math.floor(math.log(clamped / lo) / math.log(base)))
    return str(idx)


def _lin_bin(val: float | None, *, step: float = 1.5, lo: float = 1.0, hi: float = 20.0) -> str:
    if val is None or not _ISFINITE(val):
        return "*"
    clamped = max(lo, min(hi, float(val)))
    idx = int(math.floor((clamped - lo) / step))
    return str(idx)


def manifold_bucket_key(vec: Mapping[str, Any] | Sequence[float]) -> str:
    """Compute a deterministic coarse 3-axis bucket key ``er|fbw|q`` for index pruning."""
    if isinstance(vec, Mapping):
        er = _finite_float(vec.get("er"))
        fbw = _finite_float(vec.get("fbw_10db_pct"))
        q_val = _finite_float(vec.get("q_loaded"))
    else:
        # Tuple order matches MANIFOLD_DIMS: (theta, fbw, q, h/lg, er, gd, s11, s21, n_ports)
        fbw = float(vec[1]) if len(vec) > 1 and _ISFINITE(vec[1]) else None
        q_val = float(vec[2]) if len(vec) > 2 and _ISFINITE(vec[2]) else None
        er = float(vec[4]) if len(vec) > 4 and _ISFINITE(vec[4]) else None
    return f"{_lin_bin(er, step=2.0)}|{_log_bin(fbw, base=2.0, lo=0.5, hi=200.0)}|{_log_bin(q_val, base=2.0, lo=0.5, hi=2000.0)}"


def _neighbor_bucket_keys(target_vec: Mapping[str, float], *, radius: int = 1) -> list[str]:
    """Generate target + 1-hop coarse neighbor bucket keys (plus ``er|*|*`` fallback)."""
    b0 = manifold_bucket_key(target_vec)
    parts = b0.split("|")
    axes: list[list[str]] = []
    for p in parts:
        if p == "*":
            axes.append(["*"])
        else:
            c = int(p)
            vals = [str(c + d) for d in range(-radius, radius + 1) if c + d >= 0]
            axes.append(vals)
    keys: list[str] = []
    seen: set[str] = set()
    for a in axes[0]:
        for b in axes[1]:
            for c in axes[2]:
                k = f"{a}|{b}|{c}"
                if k not in seen:
                    seen.add(k)
                    keys.append(k)
    # Include wildcard fbw/q buckets for facets stored without waveform_features.
    if parts[0] != "*":
        for a in axes[0]:
            for k in (f"{a}|*|*", f"{a}|{parts[1]}|*" if parts[1] != "*" else f"{a}|*|*"):
                if k not in seen:
                    seen.add(k)
                    keys.append(k)
    return keys


def _build_manifold_index_rows(
    store: Store,
    *,
    asset_ids: Sequence[str] | None = None,
) -> list[tuple[Any, ...]]:
    """Build exact materialized ``em_manifold_index`` row tuples for all or selected assets."""
    import hashlib
    from datetime import UTC, datetime

    tables, cols = _schema_snapshot(store)
    if "design_facets" not in tables or not _has_manifold_index(store):
        return []
    if asset_ids is not None and len(asset_ids) == 0:
        return []

    df_cols = cols["design_facets"]
    has_wf = "waveform_features" in tables
    wf_cols = cols.get("waveform_features", set())
    has_assets = "assets" in tables
    asset_cols = cols.get("assets", set())
    has_file_assets = "file_assets" in tables
    has_run_id = "run_id" in df_cols
    has_df_ripple = "s21_ripple_db" in df_cols
    has_wf_ripple = has_wf and "s21_ripple_db" in wf_cols
    has_wf_features = has_wf and "features_json" in wf_cols
    has_asset_fields = has_assets and "fields_json" in asset_cols
    has_json1 = _has_json1(store.conn) if has_asset_fields else False

    select_parts = [
        "df.asset_id",
        "df.template",
        "df.run_id" if has_run_id else "''",
        "df.band",
        "df.substrate",
        "df.er",
        "df.h_mm",
        "df.f_min_ghz",
        "df.f_max_ghz",
        "df.s11_min_db",
        "df.s21_min_db",
        "df.s21_max_db",
        "df.s21_ripple_db" if has_df_ripple else "NULL",
        "df.solver",
        "df.fidelity_tier",
        "df.n_ports",
        "df.params_json",
        "df.dimensionless_json",
    ]
    joins: list[str] = []
    if has_wf:
        select_parts.extend([
            "wf.f_res_ghz",
            "wf.s11_min_db",
            "wf.fbw_10db_pct",
            "wf.q_loaded",
            "wf.s21_min_db",
            "wf.s21_ripple_db" if has_wf_ripple else "NULL",
            "wf.gd_ripple_ns",
            "wf.n_ports",
            "wf.features_json" if has_wf_features else "'{}'",
        ])
        joins.append("LEFT JOIN waveform_features wf ON wf.asset_id = df.asset_id")
    asset_tpl_idx = -1
    if has_asset_fields:
        asset_tpl_idx = len(select_parts)
        select_parts.append(_sql_template_expr("a", guard_empty_col="df.template") if has_json1 else "a.fields_json")
        joins.append("LEFT JOIN assets a ON a.asset_id = df.asset_id")

    where_sql = ""
    params: list[Any] = []
    if asset_ids is not None:
        unique_ids = sorted({str(a) for a in asset_ids if a})
        if not unique_ids:
            return []
        marks = ",".join("?" * len(unique_ids))
        where_sql = f"WHERE df.asset_id IN ({marks})"
        params = unique_ids

    sql = f"SELECT {', '.join(select_parts)} FROM design_facets df {' '.join(joins)} {where_sql} ORDER BY df.asset_id"
    if params:
        raw_rows = store.conn.execute(sql, params).fetchall()
    else:
        raw_rows = _fetch_all_tuples(store.conn, sql)

    need_tpl_runs = {
        str(r[2]).strip() for r in raw_rows if has_run_id and not (r[1] and str(r[1]).strip()) and str(r[2] or "").strip()
    }
    tpl_by_run = (
        _load_sibling_templates_by_run(store, sorted(need_tpl_runs), has_run_id=has_run_id)
        if need_tpl_runs
        else {}
    )
    need_tpl_ids = sorted({
        str(r[0]) for r in raw_rows
        if r[0] and not (r[1] and str(r[1]).strip()) and not (has_run_id and tpl_by_run.get(str(r[2] or "").strip()))
    })
    tpl_by_file = (
        _load_sibling_templates_by_file(
            store, need_tpl_ids, has_file_assets=has_file_assets, has_asset_fields=has_asset_fields, has_json1=has_json1
        )
        if need_tpl_ids
        else {}
    )

    now_iso = datetime.now(UTC).isoformat(timespec="seconds")
    from .causal_graph import nda_asset_ids

    nda_blocked = nda_asset_ids(store)
    batch: list[tuple[Any, ...]] = []
    for row in raw_rows:
        aid = str(row[0] or "")
        if not aid or aid in nda_blocked:
            continue
        resolved_tpl = str(row[1] or "").strip()
        if not resolved_tpl:
            rid = str(row[2] or "").strip() if has_run_id else ""
            resolved_tpl = tpl_by_run.get(rid, "") if rid else ""
            if not resolved_tpl:
                resolved_tpl = tpl_by_file.get(aid, "")
            if not resolved_tpl and asset_tpl_idx >= 0 and row[asset_tpl_idx]:
                resolved_tpl = (
                    str(row[asset_tpl_idx]).strip()
                    if has_json1
                    else _extract_template_from_fields(_safe_json_dict(row[asset_tpl_idx]))
                )
        if has_wf:
            vec = _project_candidate_tuple(
                row[5], row[6], row[7], row[8], row[3],
                row[9], row[10], row[11], row[15], row[16], row[17],
                row[18], row[19], row[20], row[21], row[22], row[24], row[25],
            )
        else:
            vec = _project_candidate_tuple(
                row[5], row[6], row[7], row[8], row[3],
                row[9], row[10], row[11], row[15], row[16], row[17],
                None, None, None, None, None, None, None,
            )
        bkey = manifold_bucket_key(vec)
        vals_db = tuple(float(v) if _ISFINITE(v) else None for v in vec)
        n_ports_int = int(round(vals_db[8])) if vals_db[8] is not None and vals_db[8] > 0 else (
            int(row[15]) if row[15] is not None else None
        )
        fhash = hashlib.sha256(
            f"{resolved_tpl.lower()}|{bkey}|{vals_db[:8]}".encode()
        ).hexdigest()[:16]
        batch.append((
            aid,
            resolved_tpl.lower(),
            resolved_tpl,
            n_ports_int,
            str(row[14] or "").strip().lower(),
            bkey,
            vals_db[0],
            vals_db[1],
            vals_db[2],
            vals_db[3],
            vals_db[4],
            vals_db[5],
            vals_db[6],
            vals_db[7],
            str(row[3] or ""),
            str(row[4] or ""),
            str(row[13] or ""),
            fhash,
            now_iso,
        ))
    return batch


def rebuild_em_manifold_index(store: Store) -> int:
    """Materialize 9-D dimensionless vectors into ``em_manifold_index`` (Schema v13+)."""
    tables, _ = _schema_snapshot(store)
    if "design_facets" not in tables or not _has_manifold_index(store):
        return 0
    batch = _build_manifold_index_rows(store, asset_ids=None)
    store.conn.execute("DELETE FROM em_manifold_index")
    if batch:
        store.conn.executemany(
            """
            INSERT OR REPLACE INTO em_manifold_index (
                asset_id, template_norm, template_raw, n_ports, fidelity_tier,
                bucket_key, theta_elec_rad, fbw_10db_pct, q_loaded, h_over_lambda_g,
                er, gd_ripple_norm, s11_min_db, s21_pass_db, band, substrate, solver,
                feature_hash, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            batch,
        )
    store.conn.commit()
    return len(batch)


def incremental_update_manifold_index(
    store: Store,
    *,
    upsert_asset_ids: Sequence[str] | None = None,
    delete_asset_ids: Sequence[str] | None = None,
) -> dict[str, Any]:
    """O(Delta) incremental update for ``em_manifold_index`` matching full rebuild exactly."""
    tables, _ = _schema_snapshot(store)
    if "design_facets" not in tables or not _has_manifold_index(store):
        return {
            "ok": False,
            "n_upserted": 0,
            "n_deleted": 0,
            "n_total": 0,
            "derived": True,
            "not_a_solver_result": True,
            "is_health_verdict": False,
        }

    del_ids = sorted({str(a) for a in (delete_asset_ids or ()) if a})
    up_ids = sorted({str(a) for a in (upsert_asset_ids or ()) if a and str(a) not in set(del_ids)})

    n_deleted = 0
    if del_ids:
        for i in range(0, len(del_ids), 500):
            chunk = del_ids[i : i + 500]
            marks = ",".join("?" * len(chunk))
            cur = store.conn.execute(f"DELETE FROM em_manifold_index WHERE asset_id IN ({marks})", chunk)
            n_deleted += max(0, cur.rowcount)

    n_upserted = 0
    if up_ids:
        batch = _build_manifold_index_rows(store, asset_ids=up_ids)
        present_ids = {str(row[0]) for row in batch}
        stale_ids = [aid for aid in up_ids if aid not in present_ids]
        if stale_ids:
            for i in range(0, len(stale_ids), 500):
                chunk = stale_ids[i : i + 500]
                marks = ",".join("?" * len(chunk))
                cur = store.conn.execute(f"DELETE FROM em_manifold_index WHERE asset_id IN ({marks})", chunk)
                n_deleted += max(0, cur.rowcount)
        if batch:
            store.conn.executemany(
                """
                INSERT OR REPLACE INTO em_manifold_index (
                    asset_id, template_norm, template_raw, n_ports, fidelity_tier,
                    bucket_key, theta_elec_rad, fbw_10db_pct, q_loaded, h_over_lambda_g,
                    er, gd_ripple_norm, s11_min_db, s21_pass_db, band, substrate, solver,
                    feature_hash, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                batch,
            )
            n_upserted = len(batch)

    store.conn.commit()
    total_row = store.conn.execute("SELECT COUNT(*) FROM em_manifold_index").fetchone()
    return {
        "ok": True,
        "n_upserted": n_upserted,
        "n_deleted": n_deleted,
        "n_total": int(total_row[0]) if total_row else 0,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }


def search_em_manifold(
    store: Store,
    *,
    target_features: Mapping[str, float],
    exclude_template: str | None = None,
    top_k: int = 10,
    min_shared_dims: int = 2,
    allow_fake: bool = False,
    require_template: bool = False,
    use_index: bool = True,
    allow_rebuild: bool | None = None,
) -> dict[str, Any]:
    """Find cross-topology analogs nearest to ``target_features`` in the 9-D EM manifold."""
    exclude_clean = (exclude_template or "").strip()
    exclude_norm = exclude_clean.lower()
    min_dims = max(1, int(min_shared_dims))
    limit = max(1, int(top_k))

    target_vector = project_em_point(target_features, target_features)
    pos_dims = ("er", "q_loaded", "h_over_lambda_g", "n_ports")
    nonneg_dims = ("theta_elec_rad", "fbw_10db_pct", "gd_ripple_norm")
    for dim in MANIFOLD_DIMS:
        raw_val = _finite_float(target_features.get(dim))
        if raw_val is None:
            continue
        if dim in pos_dims and raw_val <= 0.0:
            continue
        if dim in nonneg_dims and raw_val < 0.0:
            continue
        target_vector[dim] = round(raw_val, 6)

    tables, cols = _schema_snapshot(store)
    if not target_vector or "design_facets" not in tables:
        return {
            "analogs": [],
            "n_candidates_scanned": 0,
            "n_template_backfilled": 0,
            "target_vector": target_vector,
            "exclude_template": exclude_clean,
            "min_shared_dims": min_dims,
            "allow_fake": bool(allow_fake),
            "require_template": bool(require_template),
            "index_used": False,
            "bucket_probes": 0,
            "derived": True,
            "not_a_solver_result": True,
        }

    from .causal_graph import nda_asset_ids

    nda_blocked = nda_asset_ids(store)

    # Fast Schema v13 materialized-index bucket-pruned path (zero JSON parsing!).
    # Never mutate a read-only connection (or when allow_rebuild=False).
    if use_index and _has_manifold_index(store):
        idx_cnt = int(store.conn.execute("SELECT COUNT(*) FROM em_manifold_index").fetchone()[0])
        is_readonly = bool(getattr(store, "readonly", False))
        can_rebuild = (not is_readonly) if allow_rebuild is None else (bool(allow_rebuild) and not is_readonly)
        if idx_cnt == 0 and can_rebuild:
            df_cnt = int(store.conn.execute("SELECT COUNT(*) FROM design_facets").fetchone()[0])
            if df_cnt > 0:
                idx_cnt = rebuild_em_manifold_index(store)
        if idx_cnt > 0:
            conds: list[str] = []
            params: list[Any] = []
            if not allow_fake:
                conds.append("fidelity_tier != 'fake'")
            if exclude_norm:
                conds.append("template_norm != ?")
                params.append(exclude_norm)
            if require_template:
                conds.append("template_norm != ''")
            base_where = (" AND ".join(conds)) if conds else "1=1"
            sel = (
                "SELECT asset_id, template_raw, band, substrate, solver, "
                "theta_elec_rad, fbw_10db_pct, q_loaded, h_over_lambda_g, er, "
                "gd_ripple_norm, s11_min_db, s21_pass_db, n_ports "
                "FROM em_manifold_index "
            )
            bucket_probes = 0
            idx_rows: list[tuple[Any, ...]] = []
            has_bucket_axes = any(k in target_vector for k in ("er", "fbw_10db_pct", "q_loaded"))
            if has_bucket_axes:
                for radius in (0, 1):
                    keys = _neighbor_bucket_keys(target_vector, radius=radius)
                    bucket_probes = len(keys)
                    marks = ",".join("?" * len(keys))
                    idx_rows = _fetch_all_tuples(
                        store.conn,
                        f"{sel} WHERE {base_where} AND bucket_key IN ({marks}) ORDER BY asset_id",
                        (*params, *keys),
                    )
                    if len(idx_rows) >= max(limit, 8):
                        break
            if len(idx_rows) < limit:
                idx_rows = _fetch_all_tuples(
                    store.conn,
                    f"{sel} WHERE {base_where} ORDER BY asset_id",
                    tuple(params),
                )
            i_ids: list[str] = []
            i_tpls: list[str] = []
            i_vecs: list[tuple[float, ...]] = []
            i_rows_kept: list[tuple[Any, ...]] = []
            for r in idx_rows:
                r_aid = str(r[0])
                if r_aid in nda_blocked:
                    continue
                i_ids.append(r_aid)
                i_tpls.append(str(r[1] or ""))
                i_vecs.append(tuple(float(v) if v is not None else _NAN for v in r[5:14]))
                i_rows_kept.append(r)
            idx_rows = i_rows_kept
            np_mod = _try_numpy()
            if np_mod is not None:
                top_scored = _score_candidates_numpy(
                    np_mod, target_vector, i_vecs, i_ids, min_dims, limit, ids_sorted=True
                )
            else:
                top_scored = _score_candidates_python(
                    target_vector, i_vecs, i_ids, min_dims, limit
                )
            t_present = [j for j, dim in enumerate(MANIFOLD_DIMS) if dim in target_vector]
            top_items: list[dict[str, Any]] = []
            for cand_idx, effective_dist, similarity in top_scored:
                r = idx_rows[cand_idx]
                vt = i_vecs[cand_idx]
                top_items.append({
                    "asset_id": i_ids[cand_idx],
                    "template": i_tpls[cand_idx],
                    "band": str(r[2] or ""),
                    "substrate": str(r[3] or ""),
                    "solver": str(r[4] or ""),
                    "distance": round(effective_dist, 6),
                    "similarity": round(similarity, 6),
                    "shared_dims": [MANIFOLD_DIMS[j] for j in t_present if _ISFINITE(vt[j])],
                    "vector": {MANIFOLD_DIMS[j]: vt[j] for j in range(_N_DIMS) if _ISFINITE(vt[j])},
                })
            has_assets = "assets" in tables
            has_files = ("file_assets" in tables) and ("files" in tables)
            top_ids = [it["asset_id"] for it in top_items]
            meta_map = _load_asset_meta(store, top_ids, has_assets=has_assets, has_files=has_files)
            rules = _load_rules(store, has_assets=has_assets, has_files=has_files, nda_blocked=nda_blocked)
            # Attach shape_invariants strictly for the top_k winners (zero cost on pruned rows).
            if top_ids:
                has_wf = "waveform_features" in tables
                df_cols = cols.get("design_facets", set())
                wf_cols = cols.get("waveform_features", set())
                marks_top = ",".join("?" * len(top_ids))
                df_rip = "df.s21_ripple_db" if "s21_ripple_db" in df_cols else "NULL"
                if has_wf:
                    wf_rip = "wf.s21_ripple_db" if "s21_ripple_db" in wf_cols else "NULL"
                    wf_fj = "wf.features_json" if "features_json" in wf_cols else "'{}'"
                    inv_rows = _fetch_all_tuples(
                        store.conn,
                        f"SELECT df.asset_id, df.dimensionless_json, {df_rip}, "
                        f"wf.q_loaded, wf.fbw_10db_pct, {wf_rip}, {wf_fj} "
                        "FROM design_facets df "
                        "LEFT JOIN waveform_features wf ON wf.asset_id = df.asset_id "
                        f"WHERE df.asset_id IN ({marks_top})",
                        top_ids,
                    )
                else:
                    inv_rows = _fetch_all_tuples(
                        store.conn,
                        f"SELECT df.asset_id, df.dimensionless_json, {df_rip}, NULL, NULL, NULL, NULL "
                        f"FROM design_facets df WHERE df.asset_id IN ({marks_top})",
                        top_ids,
                    )
                inv_map: dict[str, dict[str, Any]] = {}
                for ir in inv_rows:
                    shape_inv = _compute_shape_invariants(
                        {"dimensionless_json": ir[1], "s21_ripple_db": ir[2]},
                        {"q_loaded": ir[3], "fbw_10db_pct": ir[4], "s21_ripple_db": ir[5], "features_json": ir[6]}
                        if has_wf
                        else {},
                    )
                    if shape_inv is not None:
                        inv_map[str(ir[0])] = shape_inv
                for it in top_items:
                    if it["asset_id"] in inv_map:
                        it["shape_invariants"] = inv_map[it["asset_id"]]
            for it in top_items:
                info = meta_map.get(it["asset_id"], {"title": "", "rel_path": ""})
                it["rel_path"] = info["rel_path"]
                it["title"] = info["title"]
                it["linked_rules"] = _match_rules(rules, it["template"], it["substrate"], it["band"], limit=3)
            # Count rows whose template was backfilled during index materialization.
            bf_row = store.conn.execute(
                "SELECT COUNT(*) FROM em_manifold_index emi "
                "JOIN design_facets df ON df.asset_id = emi.asset_id "
                "WHERE emi.template_norm != '' AND coalesce(trim(df.template), '') = ''"
            ).fetchone()
            n_tpl_bf = int(bf_row[0]) if bf_row else 0
            return {
                "analogs": top_items,
                "n_candidates_scanned": len(i_ids),
                "n_index_total": idx_cnt,
                "n_template_backfilled": n_tpl_bf,
                "target_vector": target_vector,
                "exclude_template": exclude_clean,
                "min_shared_dims": min_dims,
                "allow_fake": bool(allow_fake),
                "require_template": bool(require_template),
                "index_used": True,
                "bucket_probes": bucket_probes,
                "derived": True,
                "not_a_solver_result": True,
            }

    df_cols = cols["design_facets"]
    has_wf = "waveform_features" in tables
    wf_cols = cols["waveform_features"]
    has_assets = "assets" in tables
    asset_cols = cols["assets"]
    has_file_assets = "file_assets" in tables
    has_files = has_file_assets and "files" in tables
    has_run_id = "run_id" in df_cols
    has_df_ripple = "s21_ripple_db" in df_cols
    has_wf_ripple = has_wf and "s21_ripple_db" in wf_cols
    has_wf_features = has_wf and "features_json" in wf_cols
    has_asset_fields = has_assets and "fields_json" in asset_cols
    has_json1 = _has_json1(store.conn) if has_asset_fields else False

    where_sql = "" if allow_fake else "WHERE lower(trim(coalesce(df.fidelity_tier, ''))) != 'fake' "

    # Fixed leading column order (indices 0..17) for fast tuple unpacking.
    select_parts = [
        "df.asset_id",
        "df.template",
        "df.run_id" if has_run_id else "''",
        "df.band",
        "df.substrate",
        "df.er",
        "df.h_mm",
        "df.f_min_ghz",
        "df.f_max_ghz",
        "df.s11_min_db",
        "df.s21_min_db",
        "df.s21_max_db",
        "df.s21_ripple_db" if has_df_ripple else "NULL",
        "df.solver",
        "df.fidelity_tier",
        "df.n_ports",
        "df.params_json",
        "df.dimensionless_json",
    ]
    join_parts: list[str] = []

    # Waveform columns at indices 18..26 (when has_wf is True).
    if has_wf:
        select_parts.extend([
            "wf.f_res_ghz",
            "wf.s11_min_db",
            "wf.fbw_10db_pct",
            "wf.q_loaded",
            "wf.s21_min_db",
            "wf.s21_ripple_db" if has_wf_ripple else "NULL",
            "wf.gd_ripple_ns",
            "wf.n_ports",
            "wf.features_json" if has_wf_features else "'{}'",
        ])
        join_parts.append("LEFT JOIN waveform_features wf ON wf.asset_id = df.asset_id")

    # Asset template / fields_json at last column when has_asset_fields is True.
    asset_tpl_idx = -1
    if has_asset_fields:
        asset_tpl_idx = len(select_parts)
        if has_json1:
            select_parts.append(_sql_template_expr("a", guard_empty_col="df.template"))
        else:
            select_parts.append("a.fields_json")
        join_parts.append("LEFT JOIN assets a ON a.asset_id = df.asset_id")

    sql = (
        f"SELECT {', '.join(select_parts)} "
        "FROM design_facets df "
        f"{' '.join(join_parts)} "
        f"{where_sql}"
        "ORDER BY df.asset_id"
    )

    raw_rows = _fetch_all_tuples(store.conn, sql)

    need_tpl_runs: set[str] = set()
    empty_tpl_rows: list[tuple[str, str]] = []
    for row in raw_rows:
        tpl_raw = row[1]
        if tpl_raw and str(tpl_raw).strip():
            continue
        aid = str(row[0] or "")
        rid = str(row[2] or "").strip() if has_run_id else ""
        if rid:
            need_tpl_runs.add(rid)
        if aid:
            empty_tpl_rows.append((aid, rid))

    tpl_by_run = (
        _load_sibling_templates_by_run(store, sorted(need_tpl_runs), has_run_id=has_run_id)
        if need_tpl_runs
        else {}
    )
    need_tpl_ids = sorted({aid for aid, rid in empty_tpl_rows if not (rid and tpl_by_run.get(rid))})
    tpl_by_file = (
        _load_sibling_templates_by_file(
            store,
            need_tpl_ids,
            has_file_assets=has_file_assets,
            has_asset_fields=has_asset_fields,
            has_json1=has_json1,
        )
        if need_tpl_ids
        else {}
    )

    cand_ids: list[str] = []
    cand_tpls: list[str] = []
    cand_vectors: list[tuple[float, ...]] = []
    cand_raw_rows: list[tuple[Any, ...]] = []
    n_tpl_backfilled = 0

    for row in raw_rows:
        aid = str(row[0] or "")
        if not aid or aid in nda_blocked:
            continue
        tpl_raw = row[1]
        resolved_tpl = str(tpl_raw).strip() if tpl_raw else ""
        if not resolved_tpl:
            rid = str(row[2] or "").strip() if has_run_id else ""
            resolved_tpl = tpl_by_run.get(rid, "") if rid else ""
            if not resolved_tpl:
                resolved_tpl = tpl_by_file.get(aid, "")
            if not resolved_tpl and asset_tpl_idx >= 0:
                raw_at = row[asset_tpl_idx]
                if raw_at:
                    if has_json1:
                        resolved_tpl = str(raw_at).strip()
                    else:
                        resolved_tpl = _extract_template_from_fields(_safe_json_dict(raw_at))
            if resolved_tpl:
                n_tpl_backfilled += 1

        if exclude_norm and resolved_tpl.lower() == exclude_norm:
            continue
        if require_template and not resolved_tpl:
            continue

        if has_wf:
            vec = _project_candidate_tuple(
                row[5], row[6], row[7], row[8], row[3],
                row[9], row[10], row[11], row[15], row[16], row[17],
                row[18], row[19], row[20], row[21], row[22], row[24], row[25],
            )
        else:
            vec = _project_candidate_tuple(
                row[5], row[6], row[7], row[8], row[3],
                row[9], row[10], row[11], row[15], row[16], row[17],
                None, None, None, None, None, None, None,
            )

        cand_ids.append(aid)
        cand_tpls.append(resolved_tpl)
        cand_vectors.append(vec)
        cand_raw_rows.append(row)

    np_mod = _try_numpy()
    if np_mod is not None:
        top_scored = _score_candidates_numpy(
            np_mod, target_vector, cand_vectors, cand_ids, min_dims, limit, ids_sorted=True
        )
    else:
        top_scored = _score_candidates_python(
            target_vector, cand_vectors, cand_ids, min_dims, limit
        )

    t_present = [j for j, dim in enumerate(MANIFOLD_DIMS) if dim in target_vector]
    top_items: list[dict[str, Any]] = []
    for cand_idx, effective_dist, similarity in top_scored:
        row = cand_raw_rows[cand_idx]
        vec_t = cand_vectors[cand_idx]
        shared = [MANIFOLD_DIMS[j] for j in t_present if _ISFINITE(vec_t[j])]
        vec_dict = {MANIFOLD_DIMS[j]: vec_t[j] for j in range(_N_DIMS) if _ISFINITE(vec_t[j])}
        entry: dict[str, Any] = {
            "asset_id": cand_ids[cand_idx],
            "template": cand_tpls[cand_idx],
            "band": str(row[3] or ""),
            "substrate": str(row[4] or ""),
            "solver": str(row[13] or ""),
            "distance": round(effective_dist, 6),
            "similarity": round(similarity, 6),
            "shared_dims": shared,
            "vector": vec_dict,
        }
        facet_top = {
            "dimensionless_json": row[17],
            "s21_ripple_db": row[12],
        }
        wf_top = (
            {
                "q_loaded": row[21],
                "fbw_10db_pct": row[20],
                "s21_ripple_db": row[23],
                "features_json": row[26],
            }
            if has_wf
            else {}
        )
        shape_inv = _compute_shape_invariants(facet_top, wf_top)
        if shape_inv is not None:
            entry["shape_invariants"] = shape_inv
        top_items.append(entry)

    meta_map = _load_asset_meta(
        store,
        [item["asset_id"] for item in top_items],
        has_assets=has_assets,
        has_files=has_files,
    )
    rules = _load_rules(store, has_assets=has_assets, has_files=has_files, nda_blocked=nda_blocked)
    for item in top_items:
        info = meta_map.get(item["asset_id"], {"title": "", "rel_path": ""})
        item["rel_path"] = info["rel_path"]
        item["title"] = info["title"]
        item["linked_rules"] = _match_rules(rules, item["template"], item["substrate"], item["band"], limit=3)

    return {
        "analogs": top_items,
        "n_candidates_scanned": len(cand_ids),
        "n_template_backfilled": n_tpl_backfilled,
        "target_vector": target_vector,
        "exclude_template": exclude_clean,
        "min_shared_dims": min_dims,
        "allow_fake": bool(allow_fake),
        "require_template": bool(require_template),
        "derived": True,
        "not_a_solver_result": True,
    }
