"""Knowledge-gap & coverage-matrix analysis over indexed RF design facets.

Pure stdlib implementation (zero numpy or optional dependencies). Computes exact
SQL counts over ``design_facets`` (excluding ``fidelity_tier == 'fake'`` by
default) to highlight:

1. ``sparse_cell`` — ``(template, band, substrate)`` cells with fewer than
   ``sparse_threshold`` real facets.
2. ``cross_fidelity_gap`` — cells with OpenEMS/FDTD evaluations but no
   high-fidelity EM (HFSS/CST/ADS/Sonnet/FEM) or measured/VNA anchor.
3. ``parameter_void`` — numeric parameter ranges (``count >= 3``) whose
   largest relative interior gap between sorted unique values is ``>= 0.35``.

All outputs carry ``derived=True`` and ``not_a_solver_result=True`` and cite
real ``asset_id`` values stored in the library.
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter, defaultdict
from typing import Any

from .store import Store

_HIGH_FIDELITY_SOLVERS = ("hfss", "cst", "ads", "sonnet", "fem")
_OPENEMS_SOLVERS = ("openems", "fdtd")
_MEASURED_TIERS = ("measured", "vna")

_OPENEMS_EXPR = (
    "(LOWER(TRIM(COALESCE(solver, ''))) IN ('openems', 'fdtd') "
    "OR LOWER(TRIM(COALESCE(fidelity_tier, ''))) IN ('openems', 'fdtd'))"
)
_MEASURED_EXPR = (
    "(LOWER(TRIM(COALESCE(fidelity_tier, ''))) IN ('measured', 'vna') "
    "OR LOWER(TRIM(COALESCE(solver, ''))) IN ('measured', 'vna'))"
)
_HIGH_FID_EXPR = (
    f"({_MEASURED_EXPR} "
    "OR LOWER(TRIM(COALESCE(solver, ''))) IN ('hfss', 'cst', 'ads', 'sonnet', 'fem') "
    "OR LOWER(TRIM(COALESCE(fidelity_tier, ''))) IN ('hfss', 'cst', 'ads', 'sonnet', 'fem'))"
)
_FAKE_EXPR = "LOWER(TRIM(COALESCE(fidelity_tier, ''))) = 'fake'"


def _norm_template_family(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", name.lower())


def _template_matches(candidate: str, requested: str) -> bool:
    req = _norm_template_family(requested)
    if not req:
        return True
    cand = _norm_template_family(candidate)
    if not cand:
        return False
    return cand == req or cand.startswith(req) or req.startswith(cand)


def _table_exists(store: Store, name: str) -> bool:
    row = store.conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (name,),
    ).fetchone()
    return row is not None


def _matching_raw_templates(
    store: Store,
    requested: str,
    *,
    nda_blocked: set[str] | None = None,
) -> list[str]:
    if not _table_exists(store, "design_facets"):
        return []
    if requested.strip() and not _norm_template_family(requested):
        return []
    blocked = nda_blocked or set()
    rows = store.conn.execute("SELECT asset_id, template FROM design_facets").fetchall()
    return sorted({
        str(r[1])
        for r in rows
        if str(r[0]) not in blocked and _template_matches(str(r[1] or ""), requested)
    })


def _in_clause(column: str, values: list[str]) -> tuple[str, list[Any]]:
    marks = ",".join("?" * len(values))
    return f"{column} IN ({marks})", list(values)


def _sample_cell_asset_ids(
    store: Store,
    *,
    template_val: str,
    band_val: str,
    substrate_val: str,
    allow_fake: bool,
    nda_blocked: set[str] | None = None,
    limit: int = 5,
) -> list[str]:
    blocked = nda_blocked or set()
    clauses = [
        "COALESCE(NULLIF(TRIM(template), ''), '(unspecified)') = ?",
        "COALESCE(NULLIF(TRIM(band), ''), '(unspecified)') = ?",
        "COALESCE(NULLIF(TRIM(substrate), ''), '(unspecified)') = ?",
    ]
    params: list[Any] = [template_val, band_val, substrate_val]
    if not allow_fake:
        clauses.append(f"NOT ({_FAKE_EXPR})")
    sql = (
        f"SELECT asset_id FROM design_facets WHERE {' AND '.join(clauses)} "
        "ORDER BY updated_at DESC, asset_id ASC"
    )
    out: list[str] = []
    for r in store.conn.execute(sql, params):
        aid = str(r[0])
        if aid in blocked:
            continue
        out.append(aid)
        if len(out) >= int(limit):
            break
    return out


def _find_parameter_voids(
    store: Store,
    *,
    base_clauses: list[str],
    base_params: list[Any],
    nda_blocked: set[str] | None = None,
    gap_ratio_threshold: float = 0.35,
) -> list[dict[str, Any]]:
    blocked = nda_blocked or set()
    where_sql = f"WHERE {' AND '.join(base_clauses)}" if base_clauses else ""
    rows = [
        row
        for row in store.conn.execute(
            f"SELECT asset_id, template, band, substrate, params_json FROM design_facets {where_sql}",
            base_params,
        ).fetchall()
        if str(row["asset_id"]) not in blocked
    ]

    # Map (template, param_name) -> observation metadata
    obs_values: dict[tuple[str, str], dict[float, list[str]]] = defaultdict(lambda: defaultdict(list))
    obs_counts: dict[tuple[str, str], int] = defaultdict(int)
    obs_bands: dict[tuple[str, str], Counter[str]] = defaultdict(Counter)
    obs_subs: dict[tuple[str, str], Counter[str]] = defaultdict(Counter)

    for row in rows:
        raw_params = row["params_json"]
        if not raw_params:
            continue
        try:
            parsed = json.loads(raw_params)
        except (TypeError, ValueError):
            continue
        if not isinstance(parsed, dict):
            continue
        tpl_label = str(row["template"] or "").strip() or "(unspecified)"
        bnd_label = str(row["band"] or "").strip() or "(unspecified)"
        sub_label = str(row["substrate"] or "").strip() or "(unspecified)"
        aid = str(row["asset_id"])
        for key, val in parsed.items():
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                continue
            fv = float(val)
            if not math.isfinite(fv):
                continue
            bucket_key = (tpl_label, str(key))
            obs_counts[bucket_key] += 1
            rounded = round(fv, 9)
            if len(obs_values[bucket_key][rounded]) < 3:
                obs_values[bucket_key][rounded].append(aid)
            obs_bands[bucket_key][bnd_label] += 1
            obs_subs[bucket_key][sub_label] += 1

    voids: list[dict[str, Any]] = []
    for (tpl_label, pname), val_map in sorted(obs_values.items()):
        total_count = obs_counts[(tpl_label, pname)]
        unique_vals = sorted(val_map.keys())
        if total_count < 3 or len(unique_vals) < 3:
            continue
        lo = unique_vals[0]
        hi = unique_vals[-1]
        half_lo = 0.5 * lo
        half_hi = 0.5 * hi
        half_span = half_hi - half_lo
        if not math.isfinite(half_span) or half_span <= 0.0:
            continue
        best_half_gap = -1.0
        best_pair = (lo, lo)
        for idx in range(len(unique_vals) - 1):
            a = unique_vals[idx]
            b = unique_vals[idx + 1]
            half_diff = 0.5 * b - 0.5 * a
            if math.isfinite(half_diff) and half_diff > best_half_gap:
                best_half_gap = half_diff
                best_pair = (a, b)
        if not math.isfinite(best_half_gap) or best_half_gap < 0.0:
            continue
        gap_ratio = best_half_gap / half_span
        if not math.isfinite(gap_ratio) or gap_ratio < gap_ratio_threshold:
            continue
        void_lo, void_hi = best_pair
        cite_ids: list[str] = []
        for endpoint in (void_lo, void_hi):
            for aid in val_map.get(endpoint, ()):
                if aid not in cite_ids:
                    cite_ids.append(aid)
        top_band = obs_bands[(tpl_label, pname)].most_common(1)[0][0]
        top_sub = obs_subs[(tpl_label, pname)].most_common(1)[0][0]
        score = round(40.0 + 45.0 * min(gap_ratio, 1.0) + min(15.0, 4.0 * math.log1p(total_count)), 2)
        if not math.isfinite(score):
            continue
        void_center_raw = 0.5 * void_lo + 0.5 * void_hi
        void_center = round(void_center_raw, 6) if math.isfinite(void_center_raw) else None
        voids.append({
            "gap_type": "parameter_void",
            "template": tpl_label,
            "band": top_band,
            "substrate": top_sub,
            "param": pname,
            "min": lo,
            "max": hi,
            "count": total_count,
            "n_unique": len(unique_vals),
            "void_low": void_lo,
            "void_high": void_hi,
            "void_center": void_center,
            "gap_ratio": round(gap_ratio, 4),
            "info_value_score": score,
            "supporting_counts": {
                "count": total_count,
                "n_unique": len(unique_vals),
                "min": lo,
                "max": hi,
                "void_low": void_lo,
                "void_high": void_hi,
                "gap_ratio": round(gap_ratio, 4),
            },
            "asset_ids": cite_ids[:6],
            "rationale": (
                f"Parameter '{pname}' in '{tpl_label}' spans [{lo:g}, {hi:g}] across "
                f"{total_count} observations ({len(unique_vals)} unique), leaving a "
                f"{gap_ratio * 100:.1f}% void between {void_lo:g} and {void_hi:g}."
            ),
        })
    return voids


def analyze_knowledge_gaps(
    store: Store,
    *,
    template: str | None = None,
    allow_fake: bool = False,
    top_recommendations: int = 8,
    sparse_threshold: int = 5,
) -> dict[str, Any]:
    """Analyze facet coverage, cross-fidelity gaps, and parameter voids.

    Uses exact SQL counts over ``design_facets``. Fake facets
    (``fidelity_tier == 'fake'``) are excluded unless ``allow_fake=True``.
    """
    tpl_filter = (template or "").strip()
    threshold = max(1, int(sparse_threshold))
    if not _table_exists(store, "design_facets"):
        empty_missing: dict[str, Any] = {
            "coverage_matrix": [],
            "bands": [],
            "substrates": [],
            "gaps": [],
            "recommended_anchors": [],
            "n_real_facets": 0,
            "n_excluded_fake": 0,
            "sparse_threshold": threshold,
            "derived": True,
            "not_a_solver_result": True,
        }
        return empty_missing

    from .causal_graph import nda_asset_ids

    nda_blocked = nda_asset_ids(store)
    scope_clauses: list[str] = []
    scope_params: list[Any] = []
    if tpl_filter:
        matched_tpls = _matching_raw_templates(store, tpl_filter, nda_blocked=nda_blocked)
        if not matched_tpls:
            empty_result: dict[str, Any] = {
                "coverage_matrix": [],
                "bands": [],
                "substrates": [],
                "gaps": [],
                "recommended_anchors": [],
                "n_real_facets": 0,
                "n_excluded_fake": 0,
                "sparse_threshold": threshold,
                "derived": True,
                "not_a_solver_result": True,
            }
            return empty_result
        clause, vals = _in_clause("template", matched_tpls)
        scope_clauses.append(clause)
        scope_params.extend(vals)

    active_clauses = list(scope_clauses)
    active_params = list(scope_params)
    if not allow_fake:
        active_clauses.append(f"NOT ({_FAKE_EXPR})")

    # Exact fake count within the requested scope (NDA-filtered).
    if allow_fake:
        n_excluded_fake = 0
    else:
        fake_clauses = [*scope_clauses, _FAKE_EXPR]
        fake_sql = f"SELECT asset_id FROM design_facets WHERE {' AND '.join(fake_clauses)}"
        n_excluded_fake = sum(
            1 for r in store.conn.execute(fake_sql, scope_params) if str(r[0]) not in nda_blocked
        )

    where_sql = f"WHERE {' AND '.join(active_clauses)}" if active_clauses else ""
    facet_sql = f"""
        SELECT
            asset_id,
            COALESCE(NULLIF(TRIM(template), ''), '(unspecified)') AS tpl,
            COALESCE(NULLIF(TRIM(band), ''), '(unspecified)') AS bnd,
            COALESCE(NULLIF(TRIM(substrate), ''), '(unspecified)') AS sub,
            CASE WHEN {_OPENEMS_EXPR} THEN 1 ELSE 0 END AS is_openems,
            CASE WHEN {_HIGH_FID_EXPR} THEN 1 ELSE 0 END AS is_high_fid,
            CASE WHEN {_MEASURED_EXPR} THEN 1 ELSE 0 END AS is_measured,
            CASE WHEN feasible = 1 THEN 1 ELSE 0 END AS is_feasible
        FROM design_facets
        {where_sql}
    """
    n_real_facets = 0
    grouped_cells: dict[tuple[str, str, str], list[int]] = {}
    for raw_r in store.conn.execute(facet_sql, active_params):
        if str(raw_r["asset_id"]) in nda_blocked:
            continue
        n_real_facets += 1
        key = (str(raw_r["tpl"]), str(raw_r["bnd"]), str(raw_r["sub"]))
        acc = grouped_cells.get(key)
        if acc is None:
            acc = [0, 0, 0, 0, 0]
            grouped_cells[key] = acc
        acc[0] += 1
        acc[1] += int(raw_r["is_openems"] or 0)
        acc[2] += int(raw_r["is_high_fid"] or 0)
        acc[3] += int(raw_r["is_measured"] or 0)
        acc[4] += int(raw_r["is_feasible"] or 0)
    cell_rows = [
        {
            "tpl": k[0],
            "bnd": k[1],
            "sub": k[2],
            "total_real": v[0],
            "openems_count": v[1],
            "high_fidelity_count": v[2],
            "measured_count": v[3],
            "feasible_count": v[4],
        }
        for k, v in sorted(grouped_cells.items(), key=lambda kv: (-kv[1][0], kv[0][0], kv[0][1], kv[0][2]))
    ]

    coverage_matrix: list[dict[str, Any]] = []
    bands_set: set[str] = set()
    subs_set: set[str] = set()
    gaps: list[dict[str, Any]] = []

    for row in cell_rows:
        tpl_val = str(row["tpl"])
        bnd_val = str(row["bnd"])
        sub_val = str(row["sub"])
        total_real = int(row["total_real"] or 0)
        openems_count = int(row["openems_count"] or 0)
        high_fid_count = int(row["high_fidelity_count"] or 0)
        measured_count = int(row["measured_count"] or 0)
        feasible_count = int(row["feasible_count"] or 0)

        bands_set.add(bnd_val)
        subs_set.add(sub_val)

        if openems_count > 0 and high_fid_count == 0:
            status = "uncalibrated_low_fidelity"
        elif total_real < threshold:
            status = "sparse"
        elif measured_count == 0:
            status = "no_measured"
        else:
            status = "covered"

        cell = {
            "template": tpl_val,
            "band": bnd_val,
            "substrate": sub_val,
            "total_real": total_real,
            "openems_count": openems_count,
            "high_fidelity_count": high_fid_count,
            "measured_count": measured_count,
            "feasible_count": feasible_count,
            "coverage_status": status,
        }
        coverage_matrix.append(cell)

        counts_snapshot = {
            "total_real": total_real,
            "openems_count": openems_count,
            "high_fidelity_count": high_fid_count,
            "measured_count": measured_count,
            "feasible_count": feasible_count,
        }
        cell_aids: list[str] | None = None

        if openems_count > 0 and high_fid_count == 0:
            cell_aids = _sample_cell_asset_ids(
                store,
                template_val=tpl_val,
                band_val=bnd_val,
                substrate_val=sub_val,
                allow_fake=allow_fake,
                nda_blocked=nda_blocked,
            )
            score = round(
                70.0
                + min(25.0, 12.0 * math.log1p(openems_count))
                + (5.0 if total_real >= threshold else 0.0),
                2,
            )
            gaps.append({
                "gap_type": "cross_fidelity_gap",
                "template": tpl_val,
                "band": bnd_val,
                "substrate": sub_val,
                "param": "",
                "info_value_score": score,
                "supporting_counts": counts_snapshot,
                "asset_ids": cell_aids,
                "rationale": (
                    f"{tpl_val} ({bnd_val}, {sub_val}) has {openems_count} openEMS/FDTD "
                    f"facet(s) and 0 high-fidelity ({'/'.join(_HIGH_FIDELITY_SOLVERS)}/"
                    f"{'/'.join(_MEASURED_TIERS)}) anchors."
                ),
            })

        if total_real < threshold:
            if cell_aids is None:
                cell_aids = _sample_cell_asset_ids(
                    store,
                    template_val=tpl_val,
                    band_val=bnd_val,
                    substrate_val=sub_val,
                    allow_fake=allow_fake,
                )
            deficit = threshold - total_real
            score = round(
                25.0
                + 35.0 * (deficit / threshold)
                + (10.0 if feasible_count == 0 else 0.0)
                + (5.0 if high_fid_count == 0 else 0.0),
                2,
            )
            gaps.append({
                "gap_type": "sparse_cell",
                "template": tpl_val,
                "band": bnd_val,
                "substrate": sub_val,
                "param": "",
                "info_value_score": score,
                "supporting_counts": counts_snapshot,
                "asset_ids": cell_aids,
                "rationale": (
                    f"{tpl_val} ({bnd_val}, {sub_val}) has only {total_real} real "
                    f"facet(s) (below sparse_threshold={threshold}, {feasible_count} feasible)."
                ),
            })

    # Parameter voids per template across recorded numeric params_json.
    gaps.extend(
        _find_parameter_voids(
            store,
            base_clauses=active_clauses,
            base_params=active_params,
            nda_blocked=nda_blocked,
            gap_ratio_threshold=0.35,
        )
    )

    gaps.sort(
        key=lambda g: (
            -float(g["info_value_score"]),
            str(g["gap_type"]),
            str(g["template"]),
            str(g["band"]),
            str(g["substrate"]),
            str(g.get("param") or ""),
        )
    )

    cap = max(0, int(top_recommendations))
    recommended_anchors: list[dict[str, Any]] = []
    for rank, gap in enumerate(gaps[:cap], start=1):
        recommended_anchors.append({
            "rank": rank,
            "gap_type": gap["gap_type"],
            "template": gap["template"],
            "target_band": gap["band"],
            "target_substrate": gap["substrate"],
            "target_param": gap.get("param") or "",
            "target_value": gap.get("void_center"),
            "info_value_score": gap["info_value_score"],
            "rationale": gap["rationale"],
            "supporting_counts": gap["supporting_counts"],
            "asset_ids": gap["asset_ids"],
        })

    result: dict[str, Any] = {
        "coverage_matrix": coverage_matrix,
        "bands": sorted(bands_set),
        "substrates": sorted(subs_set),
        "gaps": gaps,
        "recommended_anchors": recommended_anchors,
        "n_real_facets": n_real_facets,
        "n_excluded_fake": n_excluded_fake,
        "sparse_threshold": threshold,
        "derived": True,
        "not_a_solver_result": True,
    }
    return result


__all__ = ["analyze_knowledge_gaps"]
