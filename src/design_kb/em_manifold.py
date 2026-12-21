"""Dimensionless 9-D electromagnetic manifold projection and analogy search.

Maps RF design facets and waveform features into a dimensionless feature space
for cross-topology nearest-neighbor lookup. Pure stdlib; never fabricates
solver metrics or physical verdicts.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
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


def _unit_to_ghz(value: float, unit: str | None) -> float:
    if not unit:
        return value
    u = unit.lower()
    if u == "mhz":
        return value / 1e3
    if u == "hz":
        return value / 1e9
    return value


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
        lambda_g_mm = _C_MM_GHZ / (f_center * math.sqrt(er))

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


def _load_asset_meta(store: Store, asset_ids: list[str]) -> dict[str, dict[str, str]]:
    if not asset_ids or not _table_exists(store, "assets"):
        return {}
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
                "   ORDER BY f.rel_path LIMIT 1) AS rel_path "
                f"FROM assets a WHERE a.asset_id IN ({placeholders})"
            )
        else:
            sql = (
                "SELECT a.asset_id, a.title, '' AS rel_path "
                f"FROM assets a WHERE a.asset_id IN ({placeholders})"
            )
        for row in store.conn.execute(sql, chunk):
            meta[str(row[0])] = {
                "title": str(row[1] or ""),
                "rel_path": str(row[2] or ""),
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
        try:
            tags = json.loads(row[3] or "[]") if isinstance(row[3], str) else []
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


def search_em_manifold(
    store: Store,
    *,
    target_features: Mapping[str, float],
    exclude_template: str | None = None,
    top_k: int = 10,
    min_shared_dims: int = 2,
    allow_fake: bool = False,
) -> dict[str, Any]:
    """Find cross-topology analogs nearest to ``target_features`` in the 9-D EM manifold."""
    exclude_clean = (exclude_template or "").strip()
    min_dims = max(1, int(min_shared_dims))
    limit = max(1, int(top_k))

    target_vector = project_em_point(target_features, target_features)
    for dim in MANIFOLD_DIMS:
        raw_val = _finite_float(target_features.get(dim))
        if raw_val is not None:
            target_vector[dim] = round(raw_val, 6)

    if not target_vector or not _table_exists(store, "design_facets"):
        return {
            "analogs": [],
            "n_candidates_scanned": 0,
            "target_vector": target_vector,
            "exclude_template": exclude_clean,
            "min_shared_dims": min_dims,
            "allow_fake": bool(allow_fake),
            "derived": True,
            "not_a_solver_result": True,
        }

    has_wf = _table_exists(store, "waveform_features")
    where_clauses: list[str] = []
    params: list[Any] = []
    if not allow_fake:
        where_clauses.append("lower(coalesce(df.fidelity_tier, '')) != 'fake'")
    if exclude_clean:
        where_clauses.append("lower(trim(coalesce(df.template, ''))) != lower(trim(?))")
        params.append(exclude_clean)

    where_sql = f"WHERE {' AND '.join(where_clauses)} " if where_clauses else ""
    if has_wf:
        sql = (
            "SELECT df.asset_id, df.template, df.band, df.substrate, df.er, df.h_mm, "
            "       df.f_min_ghz, df.f_max_ghz, df.s11_min_db, df.s21_min_db, df.s21_max_db, "
            "       df.solver, df.fidelity_tier, df.n_ports, df.params_json, df.dimensionless_json, "
            "       wf.f_res_ghz AS wf_f_res_ghz, wf.s11_min_db AS wf_s11_min_db, "
            "       wf.fbw_10db_pct AS wf_fbw_10db_pct, wf.q_loaded AS wf_q_loaded, "
            "       wf.s21_min_db AS wf_s21_min_db, wf.gd_ripple_ns AS wf_gd_ripple_ns, "
            "       wf.n_ports AS wf_n_ports "
            "FROM design_facets df "
            "LEFT JOIN waveform_features wf ON wf.asset_id = df.asset_id "
            f"{where_sql}"
            "ORDER BY df.asset_id"
        )
    else:
        sql = (
            "SELECT df.asset_id, df.template, df.band, df.substrate, df.er, df.h_mm, "
            "       df.f_min_ghz, df.f_max_ghz, df.s11_min_db, df.s21_min_db, df.s21_max_db, "
            "       df.solver, df.fidelity_tier, df.n_ports, df.params_json, df.dimensionless_json "
            "FROM design_facets df "
            f"{where_sql}"
            "ORDER BY df.asset_id"
        )

    candidates: list[dict[str, Any]] = []
    for raw_row in store.conn.execute(sql, params):
        row = dict(raw_row)
        wf_map = {
            "f_res_ghz": row.get("wf_f_res_ghz"),
            "s11_min_db": row.get("wf_s11_min_db"),
            "fbw_10db_pct": row.get("wf_fbw_10db_pct"),
            "q_loaded": row.get("wf_q_loaded"),
            "s21_min_db": row.get("wf_s21_min_db"),
            "gd_ripple_ns": row.get("wf_gd_ripple_ns"),
            "n_ports": row.get("wf_n_ports"),
        }
        cand_vec = project_em_point(row, wf_map)
        candidates.append({
            "asset_id": str(row.get("asset_id") or ""),
            "template": str(row.get("template") or ""),
            "band": str(row.get("band") or ""),
            "substrate": str(row.get("substrate") or ""),
            "solver": str(row.get("solver") or ""),
            "vector": cand_vec,
        })

    scales = _compute_scales(target_vector, candidates)

    scored: list[tuple[float, int, str, dict[str, Any]]] = []
    for cand in candidates:
        shared = [d for d in MANIFOLD_DIMS if d in target_vector and d in cand["vector"]]
        if len(shared) < min_dims:
            continue
        w_sum = sum(_DIM_WEIGHTS[d] for d in shared)
        sq_sum = 0.0
        for dim in shared:
            diff = (target_vector[dim] - cand["vector"][dim]) / scales[dim]
            sq_sum += _DIM_WEIGHTS[dim] * (diff * diff)
        raw_dist = math.sqrt(sq_sum / w_sum)
        coverage = len(shared) / len(MANIFOLD_DIMS)
        effective_dist = raw_dist / (0.5 + 0.5 * coverage)
        similarity = 1.0 / (1.0 + effective_dist)
        scored.append((
            effective_dist,
            -len(shared),
            cand["asset_id"],
            {
                "asset_id": cand["asset_id"],
                "template": cand["template"],
                "band": cand["band"],
                "substrate": cand["substrate"],
                "solver": cand["solver"],
                "distance": round(effective_dist, 6),
                "similarity": round(similarity, 6),
                "shared_dims": shared,
                "vector": cand["vector"],
            },
        ))

    scored.sort(key=lambda item: (item[0], item[1], item[2]))
    top_items = [item[3] for item in scored[:limit]]

    meta_map = _load_asset_meta(store, [item["asset_id"] for item in top_items])
    rules = _load_rules(store)
    for item in top_items:
        info = meta_map.get(item["asset_id"], {"title": "", "rel_path": ""})
        item["rel_path"] = info["rel_path"]
        item["title"] = info["title"]
        item["linked_rules"] = _match_rules(rules, item["template"], item["substrate"], item["band"], limit=3)

    return {
        "analogs": top_items,
        "n_candidates_scanned": len(candidates),
        "target_vector": target_vector,
        "exclude_template": exclude_clean,
        "min_shared_dims": min_dims,
        "allow_fake": bool(allow_fake),
        "derived": True,
        "not_a_solver_result": True,
    }
