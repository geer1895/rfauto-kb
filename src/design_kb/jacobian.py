"""Empirical within-run Jacobian & gradient estimation (pure Python, zero numpy).

Computes traceable parameter-to-metric slopes strictly inside consistent
``(run_id, solver, fidelity_tier)`` evaluation groups so cross-run objective or
solver changes never create spurious gradients:
- Single-parameter finite-difference perturbation pairs (adjacent sorted points
  sharing all other parameters within relative tolerance)
- Local ridge-regularized least-squares gradient (standardized features, solved
  via pure-Python Gaussian elimination) when a run contains multi-parameter
  variations with ``>= d + 2`` distinct points.

All outputs carry ``derived=True`` and ``not_a_solver_result=True``.
"""

from __future__ import annotations

import json
import math
from collections import defaultdict
from collections.abc import Mapping, Sequence
from statistics import median
from typing import Any

from .acceleration import _filter_rows, _numeric_params, _quantile, _solve_linear
from .store import Store

_DIRECT_METRIC_COLS = frozenset(
    {"cost", "s11_max_db", "s11_min_db", "s21_min_db", "s21_max_db", "s21_ripple_db"}
)

_METRIC_ALIASES: dict[str, tuple[str, ...]] = {
    "f_res_ghz": ("f_res_ghz", "f_res", "resonance_ghz", "f0_ghz", "f_center_ghz"),
    "cost": ("cost",),
    "s11_max_db": ("s11_max_db", "s11_db_max_in_band", "s11_worst_db"),
    "s21_min_db": ("s21_min_db", "s21_db_min_in_band", "s21_db_mean_in_band"),
}


def _finite(val: Any) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    fv = float(val)
    return fv if math.isfinite(fv) else None


def _attach_extra_metrics(
    store: Store,
    rows: list[dict[str, Any]],
    target_metrics: Sequence[str],
) -> None:
    """Populate requested metrics not stored directly as ``design_facets`` columns."""
    extra = [m for m in target_metrics if m not in _DIRECT_METRIC_COLS]
    if not extra or not rows:
        return
    aids = [str(r["asset_id"]) for r in rows if r.get("asset_id")]
    fields_map: dict[str, dict[str, Any]] = {}
    for start in range(0, len(aids), 400):
        chunk = aids[start : start + 400]
        marks = ",".join("?" * len(chunk))
        for db_row in store.conn.execute(
            f"SELECT asset_id, fields_json FROM assets WHERE asset_id IN ({marks})",
            chunk,
        ):
            try:
                parsed = json.loads(db_row["fields_json"] or "{}")
            except (ValueError, TypeError):
                continue
            if isinstance(parsed, dict):
                fields_map[str(db_row["asset_id"])] = parsed

    for row in rows:
        fields = fields_map.get(str(row.get("asset_id") or ""))
        if not fields:
            continue
        containers: list[Mapping[str, Any]] = []
        for subkey in ("metrics", "metrics_recorded", "outcome"):
            sub = fields.get(subkey)
            if isinstance(sub, Mapping):
                containers.append(sub)
        containers.append(fields)
        for metric in extra:
            if _finite(row.get(metric)) is not None:
                continue
            aliases = _METRIC_ALIASES.get(metric, (metric,))
            found: float | None = None
            for box in containers:
                for alias in aliases:
                    found = _finite(box.get(alias))
                    if found is not None:
                        break
                if found is not None:
                    break
            if found is not None:
                row[metric] = found


def _dedupe_group(points: list[tuple[dict[str, float], dict[str, Any]]]) -> list[tuple[dict[str, float], dict[str, Any]]]:
    """Keep one representative per unique rounded numeric parameter coordinate."""
    best_by_coord: dict[tuple[tuple[str, float], ...], tuple[dict[str, float], dict[str, Any]]] = {}
    for params, row in points:
        coord = tuple((k, round(v, 9)) for k, v in sorted(params.items()))
        prev = best_by_coord.get(coord)
        if prev is None:
            best_by_coord[coord] = (params, row)
            continue
        c_new = _finite(row.get("cost"))
        c_old = _finite(prev[1].get("cost"))
        if c_new is not None and (c_old is None or c_new < c_old):
            best_by_coord[coord] = (params, row)
    return list(best_by_coord.values())


def _single_param_fd_pairs(
    points: list[tuple[dict[str, float], dict[str, Any]]],
    dims: Sequence[str],
    spans: Mapping[str, float],
    target_metrics: Sequence[str],
    run_id: str,
) -> list[dict[str, Any]]:
    """Find adjacent single-parameter perturbation pairs in O(n * d log n)."""
    records: list[dict[str, Any]] = []
    if len(points) < 2 or not dims:
        return records

    tols = {k: max(1e-6 * max(spans.get(k, 0.0), 1.0), 1e-9) for k in dims}
    seen_pairs: set[tuple[str, str, str]] = set()

    for active in dims:
        other_keys = [k for k in dims if k != active]
        slices: dict[tuple[int | None, ...], list[tuple[dict[str, float], dict[str, Any]]]] = defaultdict(list)
        for params, row in points:
            if active not in params:
                continue
            key_parts: list[int | None] = []
            for ok in other_keys:
                if ok in params:
                    key_parts.append(int(round(params[ok] / tols[ok])))
                else:
                    key_parts.append(None)
            slices[tuple(key_parts)].append((params, row))

        for items in slices.values():
            if len(items) < 2:
                continue
            items.sort(key=lambda item: (item[0][active], str(item[1].get("asset_id") or "")))
            for idx in range(len(items) - 1):
                pa, ra = items[idx]
                pb, rb = items[idx + 1]
                # Confirm all shared other parameters really stayed unchanged within relative tolerance.
                other_changed = False
                for ok in other_keys:
                    if (ok in pa) != (ok in pb):
                        other_changed = True
                        break
                    if ok in pa:
                        ref = max(spans.get(ok, 0.0), abs(pa[ok]), abs(pb[ok]), 1.0)
                        if abs(pb[ok] - pa[ok]) > 1e-6 * ref:
                            other_changed = True
                            break
                if other_changed:
                    continue
                xa, xb = pa[active], pb[active]
                dx = xb - xa
                if abs(dx) <= max(1e-9, 1e-7 * max(abs(xa), abs(xb), spans.get(active, 0.0), 1.0)):
                    continue
                aid_a = str(ra.get("asset_id") or "")
                aid_b = str(rb.get("asset_id") or "")
                pair_sig = (active, min(aid_a, aid_b), max(aid_a, aid_b))
                if pair_sig in seen_pairs:
                    continue
                seen_pairs.add(pair_sig)
                x_mid = 0.5 * (xa + xb)
                for metric in target_metrics:
                    ya = _finite(ra.get(metric))
                    yb = _finite(rb.get(metric))
                    if ya is None or yb is None:
                        continue
                    slope = (yb - ya) / dx
                    if not math.isfinite(slope):
                        continue
                    elast = (slope * x_mid) if abs(x_mid) > 1e-12 else None
                    records.append({
                        "metric": metric,
                        "param": active,
                        "slope": slope,
                        "elasticity": elast,
                        "step": abs(dx),
                        "run_id": run_id,
                        "method": "single_param_fd",
                        "asset_ids": [a for a in (aid_a, aid_b) if a],
                    })
    return records


def _local_ridge_gradients(
    points: list[tuple[dict[str, float], dict[str, Any]]],
    dims: Sequence[str],
    target_metrics: Sequence[str],
    run_id: str,
    *,
    max_dims: int = 16,
    local_cap: int = 40,
    ridge_scale: float = 1e-6,
) -> list[dict[str, Any]]:
    """Estimate local multi-parameter gradients via standardized ridge regression."""
    records: list[dict[str, Any]] = []
    if len(points) < 3 or not dims:
        return records

    use_dims = list(dims[:max_dims])
    # Select complete points across use_dims.
    complete = [(p, r) for p, r in points if all(k in p for k in use_dims)]
    # Retain only dimensions that actually vary across the complete subset.
    varying = [
        k for k in use_dims
        if complete and (max(p[k] for p, _ in complete) - min(p[k] for p, _ in complete)) > 1e-12
    ]
    d = len(varying)
    if d < 1 or len(complete) < d + 2:
        return records

    for metric in target_metrics:
        usable = [(p, r) for p, r in complete if _finite(r.get(metric)) is not None]
        if len(usable) < d + 2:
            continue

        # When many points exist, localize around the lowest-metric (or lowest-cost) anchor.
        if len(usable) > max(local_cap, 4 * d):
            col_min = {k: min(p[k] for p, _ in usable) for k in varying}
            col_span = {k: max(max(p[k] for p, _ in usable) - col_min[k], 1e-12) for k in varying}
            if metric in ("cost", "s11_max_db"):
                anchor_p = min(usable, key=lambda item: float(item[1][metric]))[0]
            else:
                anchor_p = min(
                    usable,
                    key=lambda item: float(item[1]["cost"]) if _finite(item[1].get("cost")) is not None else float("inf"),
                )[0]
            k_keep = max(local_cap, 4 * d)
            usable = sorted(
                usable,
                key=lambda item: sum(((item[0][k] - anchor_p[k]) / col_span[k]) ** 2 for k in varying),
            )[:k_keep]

        n = len(usable)
        xs = [[p[k] for k in varying] for p, _ in usable]
        ys = [float(r[metric]) for _, r in usable]
        if max(ys) - min(ys) <= 1e-15:
            continue

        x_means = [sum(row[j] for row in xs) / n for j in range(d)]
        x_stds = [
            math.sqrt(sum((row[j] - x_means[j]) ** 2 for row in xs) / max(n - 1, 1))
            for j in range(d)
        ]
        active_idx = [j for j in range(d) if x_stds[j] > 1e-12]
        if not active_idx:
            continue
        m_dim = len(active_idx)
        if n < m_dim + 2:
            continue

        y_mean = sum(ys) / n
        y_c = [y - y_mean for y in ys]
        z = [[(xs[i][j] - x_means[j]) / x_stds[j] for j in active_idx] for i in range(n)]

        # Normal equations: (Z^T Z + lambda I) beta = Z^T y_c
        lam = max(ridge_scale * n, 1e-9)
        ata = [[0.0] * m_dim for _ in range(m_dim)]
        aty = [0.0] * m_dim
        for i in range(n):
            zi = z[i]
            yi = y_c[i]
            for a in range(m_dim):
                zia = zi[a]
                aty[a] += zia * yi
                row_a = ata[a]
                for b in range(a, m_dim):
                    row_a[b] += zia * zi[b]
        for a in range(m_dim):
            ata[a][a] += lam
            for b in range(a + 1, m_dim):
                ata[b][a] = ata[a][b]

        try:
            beta_z = _solve_linear(ata, aty)
        except ValueError:
            continue

        sample_aids = [str(r.get("asset_id") or "") for _, r in usable[:10] if r.get("asset_id")]
        for local_pos, orig_j in enumerate(active_idx):
            pname = varying[orig_j]
            slope = beta_z[local_pos] / x_stds[orig_j]
            if not math.isfinite(slope):
                continue
            x_ref = x_means[orig_j]
            elast = (slope * x_ref) if abs(x_ref) > 1e-12 else None
            records.append({
                "metric": metric,
                "param": pname,
                "slope": slope,
                "elasticity": elast,
                "step": 0.1 * x_stds[orig_j],
                "run_id": run_id,
                "method": "local_ridge",
                "asset_ids": sample_aids,
            })
    return records


def build_empirical_jacobian(
    store: Store,
    template: str,
    *,
    band: str | None = None,
    substrate: str | None = None,
    real_solver_only: bool = False,
    allow_fake: bool = False,
    include_unverified: bool = False,
    max_points: int = 5000,
    target_metrics: tuple[str, ...] = ("cost", "s11_max_db", "s21_min_db", "f_res_ghz"),
) -> dict[str, Any]:
    """Build a traceable empirical Jacobian from within-run ``eval_point`` records."""
    tpl = template.strip()
    if not tpl:
        raise ValueError("template must not be empty")

    raw_rows = store.query_facets(
        kinds=("eval_point",),
        template=tpl,
        template_match="family",
        band=band or None,
        substrate=substrate or None,
        exclude_unverified=not include_unverified,
        real_solver_only=real_solver_only,
        limit=max_points,
    )
    rows = _filter_rows(
        raw_rows,
        allow_fake=allow_fake,
        real_solver_only=real_solver_only,
        include_unverified=include_unverified,
    )
    _attach_extra_metrics(store, rows, target_metrics)

    # Group strictly by (run_id, solver, fidelity_tier) to prevent cross-run spurious slopes.
    groups: dict[tuple[str, str, str], list[tuple[dict[str, float], dict[str, Any]]]] = defaultdict(list)
    for row in rows:
        run_id = str(row.get("run_id") or "").strip()
        if not run_id:
            continue
        params = _numeric_params(row)
        if not params:
            continue
        key = (
            run_id,
            str(row.get("solver") or "").strip(),
            str(row.get("fidelity_tier") or "").strip(),
        )
        groups[key].append((params, row))

    raw_estimates: list[dict[str, Any]] = []
    for (run_id, _solver, _tier), raw_group in sorted(groups.items()):
        group_pts = _dedupe_group(raw_group)
        if len(group_pts) < 2:
            continue
        all_keys = sorted({k for p, _ in group_pts for k in p})
        spans: dict[str, float] = {}
        varying_dims: list[str] = []
        for k in all_keys:
            vals = [p[k] for p, _ in group_pts if k in p]
            if len(vals) >= 2:
                sp = max(vals) - min(vals)
                spans[k] = sp
                if sp > 1e-12:
                    varying_dims.append(k)
        if not varying_dims:
            continue

        fd_recs = _single_param_fd_pairs(group_pts, varying_dims, spans, target_metrics, run_id)
        raw_estimates.extend(fd_recs)

        if len(group_pts) >= len(varying_dims) + 2 and (len(varying_dims) >= 2 or not fd_recs):
            raw_estimates.extend(_local_ridge_gradients(group_pts, varying_dims, target_metrics, run_id))

    # Aggregate estimates per (metric, param).
    buckets: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for rec in raw_estimates:
        buckets[(rec["metric"], rec["param"])].append(rec)

    entries: list[dict[str, Any]] = []
    by_metric: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for (metric, param), items in sorted(buckets.items()):
        slopes = sorted(float(i["slope"]) for i in items)
        elasts = sorted(float(i["elasticity"]) for i in items if i.get("elasticity") is not None)
        steps = sorted(float(i["step"]) for i in items if i.get("step") is not None and i["step"] > 0.0)
        methods = {i["method"] for i in items}
        if methods == {"single_param_fd"}:
            method = "single_param_fd"
        elif methods == {"local_ridge"}:
            method = "local_ridge"
        else:
            method = "mixed"
        pos = sum(1 for s in slopes if s > 1e-12)
        neg = sum(1 for s in slopes if s < -1e-12)
        n_est = len(slopes)
        if pos == 0 and neg == 0:
            sign_cons = 1.0 if n_est > 0 else 0.0
        else:
            sign_cons = max(pos, neg) / n_est
        asset_ids: list[str] = []
        seen_aids: set[str] = set()
        for item in items:
            for aid in item.get("asset_ids") or []:
                if aid and aid not in seen_aids:
                    seen_aids.add(aid)
                    asset_ids.append(aid)
                    if len(asset_ids) >= 10:
                        break
            if len(asset_ids) >= 10:
                break
        runs = sorted({i["run_id"] for i in items if i.get("run_id")})
        entry = {
            "metric": metric,
            "param": param,
            "median_slope": round(float(median(slopes)), 6),
            "iqr_slope": [round(_quantile(slopes, 0.25), 6), round(_quantile(slopes, 0.75), 6)],
            "median_elasticity": round(float(median(elasts)), 6) if elasts else None,
            "sign_consistency": round(sign_cons, 4),
            "n_pairs": n_est,
            "n_fd_pairs": sum(1 for i in items if i["method"] == "single_param_fd"),
            "n_ridge_runs": sum(1 for i in items if i["method"] == "local_ridge"),
            "n_runs": len(runs),
            "method": method,
            "typical_step_hint": round(float(median(steps)), 6) if steps else None,
            "asset_ids": asset_ids,
        }
        entries.append(entry)
        by_metric[metric].append(entry)

    def _entry_rank(e: dict[str, Any]) -> tuple[float, float, str]:
        mag = abs(e["median_elasticity"]) if e.get("median_elasticity") is not None else abs(e["median_slope"])
        return (-e["sign_consistency"], -mag, e["param"])

    for metric in by_metric:
        by_metric[metric].sort(key=_entry_rank)
    entries.sort(key=lambda e: (e["metric"], *_entry_rank(e)))

    return {
        "schema": "dkb.jacobian.v1",
        "template": tpl,
        "band": band or "",
        "substrate": substrate or "",
        "real_solver_only": real_solver_only,
        "allow_fake": allow_fake,
        "include_unverified": include_unverified,
        "target_metrics": list(target_metrics),
        "n_eval_points": len(rows),
        "n_groups": len(groups),
        "entries": entries,
        "by_metric": dict(sorted(by_metric.items())),
        "derived": True,
        "not_a_solver_result": True,
        "derived_method": "within_run_single_param_fd+standardized_local_ridge",
    }


def _parse_adjoint_payload(
    payload: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    *,
    default_metric: str = "cost",
) -> dict[tuple[str, str], float]:
    """Normalize ``rfauto-helm`` ``gradients.json`` shapes into ``{(metric, param): val}``."""
    out: dict[tuple[str, str], float] = {}
    if isinstance(payload, Sequence) and not isinstance(payload, (str, bytes)):
        for item in payload:
            if not isinstance(item, Mapping):
                continue
            metric = str(item.get("metric") or default_metric).strip()
            param = str(item.get("param") or "").strip()
            val = _finite(item.get("value", item.get("gradient", item.get("slope"))))
            if metric and param and val is not None:
                out[(metric, param)] = val
        return out

    # Format 1: {"gradients": [{"metric": ..., "param": ..., "value": ...}]} or nested dict
    grads = payload.get("gradients")
    if isinstance(grads, Sequence) and not isinstance(grads, (str, bytes)):
        for item in grads:
            if not isinstance(item, Mapping):
                continue
            metric = str(item.get("metric") or default_metric).strip()
            param = str(item.get("param") or "").strip()
            val = _finite(item.get("value", item.get("gradient", item.get("slope"))))
            if metric and param and val is not None:
                out[(metric, param)] = val
    elif isinstance(grads, Mapping):
        for k, v in grads.items():
            if isinstance(v, Mapping):
                for pk, pv in v.items():
                    fv = _finite(pv)
                    if fv is not None:
                        out[(str(k).strip(), str(pk).strip())] = fv
            else:
                fv = _finite(v)
                if fv is not None:
                    out[(default_metric, str(k).strip())] = fv

    # Format 2: {"sensitivities": {metric: {param: float}}}
    sens = payload.get("sensitivities")
    if isinstance(sens, Mapping):
        for mk, inner in sens.items():
            if not isinstance(inner, Mapping):
                continue
            for pk, pv in inner.items():
                fv = _finite(pv)
                if fv is not None:
                    out.setdefault((str(mk).strip(), str(pk).strip()), fv)

    # Format 3: {"d_objective_d_params": {param: float}}
    d_obj = payload.get("d_objective_d_params")
    if isinstance(d_obj, Mapping):
        obj_metric = str(payload.get("objective") or default_metric).strip()
        for pk, pv in d_obj.items():
            fv = _finite(pv)
            if fv is not None:
                out.setdefault((obj_metric, str(pk).strip()), fv)

    # Format 4: {"entries": [{"metric": ..., "param": ..., "gradient"|"value"|"slope": ...}]}
    entries = payload.get("entries")
    if isinstance(entries, Sequence) and not isinstance(entries, (str, bytes)):
        for item in entries:
            if not isinstance(item, Mapping):
                continue
            metric = str(item.get("metric") or default_metric).strip()
            param = str(item.get("param") or "").strip()
            val = _finite(item.get("adjoint_slope", item.get("gradient", item.get("value"))))
            if metric and param and val is not None:
                out.setdefault((metric, param), val)

    # Format 5: canonical rfauto-helm gradients.json {"params": {name: {"max_abs_dS": ..., "mean_abs_dS11": ..., "mean_abs_dS21": ...}}}
    params_map = payload.get("params")
    if isinstance(params_map, Mapping):
        for pk, pv in params_map.items():
            param_name = str(pk).strip()
            if not param_name or not isinstance(pv, Mapping):
                continue
            explicit_signed = _finite(pv.get("value", pv.get("slope", pv.get("dS_db"))))
            if explicit_signed is not None:
                out.setdefault((default_metric, param_name), explicit_signed)
            for field_name, target_metric in (
                ("mean_abs_dS11", "s11_max_db"),
                ("mean_abs_dS21", "s21_min_db"),
                ("max_abs_dS", default_metric),
            ):
                fv = _finite(pv.get(field_name))
                if fv is not None:
                    out.setdefault((target_metric, param_name), fv)
    return out


def calibrate_jacobian_with_adjoint(
    empirical_jacobian: Mapping[str, Any],
    adjoint_gradients: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    *,
    metric_map: Mapping[str, str] | None = None,
    default_metric: str = "cost",
) -> dict[str, Any]:
    """Calibrate an empirical Jacobian using exact ``rfauto-helm`` adjoint sensitivities.

    Preserves every raw empirical slope verbatim, computes scale calibration
    factor ``gamma = adjoint_slope / empirical_slope``, flags explicit
    ``sign_conflict`` entries, and reports overall sign agreement and residuals.
    """
    adj_raw = _parse_adjoint_payload(adjoint_gradients, default_metric=default_metric)
    adj_map: dict[tuple[str, str], float] = {}
    for (metric, param), val in adj_raw.items():
        mapped_metric = str(metric_map.get(metric, metric)) if metric_map else metric
        adj_map[(mapped_metric, param)] = val

    emp_entries = empirical_jacobian.get("entries") or []
    calibrated_entries: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()
    n_matched = 0
    n_sign_agree = 0
    n_sign_conflict = 0
    abs_gammas: list[float] = []
    rel_residuals: list[float] = []

    for raw in emp_entries:
        if not isinstance(raw, Mapping):
            continue
        metric = str(raw.get("metric") or "").strip()
        param = str(raw.get("param") or "").strip()
        key = (metric, param)
        seen_keys.add(key)
        emp_slope = _finite(raw.get("median_slope"))
        adj_slope = adj_map.get(key)
        entry = dict(raw)
        entry["empirical_slope"] = emp_slope
        entry["adjoint_slope"] = round(adj_slope, 8) if adj_slope is not None else None
        if emp_slope is not None and adj_slope is not None:
            n_matched += 1
            emp_nz = abs(emp_slope) > 1e-12
            adj_nz = abs(adj_slope) > 1e-12
            if emp_nz and adj_nz:
                agree = (emp_slope > 0.0) == (adj_slope > 0.0)
                sign_conflict = not agree
                if agree:
                    n_sign_agree += 1
                else:
                    n_sign_conflict += 1
                gamma = adj_slope / emp_slope
                abs_gammas.append(abs(gamma))
                rel_res = abs(adj_slope - emp_slope) / max(abs(adj_slope), 1e-12)
                rel_residuals.append(rel_res)
                entry["sign_match"] = agree
                entry["sign_conflict"] = sign_conflict
                entry["gamma"] = round(gamma, 6)
                entry["relative_residual"] = round(rel_res, 6)
            else:
                entry["sign_match"] = None
                entry["sign_conflict"] = False
                entry["gamma"] = None
                entry["relative_residual"] = None
            entry["calibrated_slope"] = round(adj_slope, 8)
            entry["calibration_source"] = "adjoint_calibrated"
        else:
            entry["sign_match"] = None
            entry["sign_conflict"] = False
            entry["gamma"] = None
            entry["relative_residual"] = None
            entry["calibrated_slope"] = emp_slope
            entry["calibration_source"] = "empirical_only"
        calibrated_entries.append(entry)

    # Append adjoint-only sensitivities not yet present in empirical Jacobian.
    for (metric, param), adj_slope in sorted(adj_map.items()):
        if (metric, param) in seen_keys:
            continue
        calibrated_entries.append({
            "metric": metric,
            "param": param,
            "median_slope": None,
            "empirical_slope": None,
            "adjoint_slope": round(adj_slope, 8),
            "calibrated_slope": round(adj_slope, 8),
            "gamma": None,
            "relative_residual": None,
            "sign_match": None,
            "sign_conflict": False,
            "calibration_source": "adjoint_only",
        })

    n_compared = n_sign_agree + n_sign_conflict
    return {
        "schema": "dkb.jacobian_calibrated.v1",
        "template": str(empirical_jacobian.get("template") or ""),
        "n_empirical_entries": len(emp_entries),
        "n_adjoint_entries": len(adj_map),
        "n_matched": n_matched,
        "n_sign_agree": n_sign_agree,
        "n_sign_conflict": n_sign_conflict,
        "sign_agreement_rate": round(n_sign_agree / n_compared, 6) if n_compared > 0 else None,
        "median_abs_gamma": round(float(median(abs_gammas)), 6) if abs_gammas else None,
        "median_relative_residual": round(float(median(rel_residuals)), 6) if rel_residuals else None,
        "entries": calibrated_entries,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }
