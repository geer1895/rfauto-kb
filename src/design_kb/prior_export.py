"""Optimizer prior specification export (PiBO/PrBO priors, drift guard, and diverse warm-start seeds).

Synthesizes empirical Optuna/Bayesian-optimization search-space specs strictly
from recorded library points, checks for cross-vintage parameter box drift
against a target recipe, and selects diverse warm-start seeds via farthest-point
(k-center) sampling. All outputs are marked ``derived=True`` with citations.
"""

from __future__ import annotations

import json
import math
import statistics
from typing import Any

from .context import substrate_key
from .diagnose import _pick_quote
from .priors import (
    _is_num,
    _linear_quantile,
    _metric_value_for_leakage,
    derive_prior_bounds,
    enrich_pack_metrics,
    outcome_points_pack,
)
from .store import Store


def _parse_target_bounds(raw: dict[str, Any] | None) -> dict[str, tuple[float, float]]:
    if not raw:
        return {}
    out: dict[str, tuple[float, float]] = {}
    for key, span in raw.items():
        if isinstance(span, (list, tuple)) and len(span) == 2 and _is_num(span[0]) and _is_num(span[1]):
            lo, hi = float(span[0]), float(span[1])
        elif isinstance(span, dict) and _is_num(span.get("low")) and _is_num(span.get("high")):
            lo, hi = float(span["low"]), float(span["high"])
        else:
            raise ValueError(f"invalid target_bounds entry for {key!r}: expected (low, high) or {{'low', 'high'}}")
        if lo > hi:
            lo, hi = hi, lo
        out[str(key)] = (lo, hi)
    return out


def parse_bound_flag(text: str) -> tuple[str, tuple[float, float]]:
    """Parse CLI ``PARAM=LOW:HIGH`` target bound string."""
    name, sep, rhs = text.partition("=")
    if not sep or not name.strip():
        raise ValueError(f"expected PARAM=LOW:HIGH, got {text!r}")
    parts = [p.strip() for p in rhs.split(":")]
    if len(parts) != 2:
        raise ValueError(f"expected PARAM=LOW:HIGH, got {text!r}")
    lo, hi = float(parts[0]), float(parts[1])
    if not (math.isfinite(lo) and math.isfinite(hi)):
        raise ValueError(f"bounds must be finite for {name!r}")
    if lo > hi:
        lo, hi = hi, lo
    return name.strip(), (lo, hi)


def pibo_prior_density(point: dict[str, float], pibo_priors: dict[str, dict[str, Any]]) -> float:
    """Evaluate unnormalized truncated-Gaussian PiBO prior density (0.0 outside derived bounds)."""
    weight = 1.0
    used = 0
    for name, spec in pibo_priors.items():
        if name not in point or not _is_num(point[name]):
            continue
        x = float(point[name])
        lo, hi = float(spec["low"]), float(spec["high"])
        if x < lo or x > hi:
            return 0.0
        mu = float(spec["mu"])
        sigma = max(float(spec["sigma"]), 1e-9)
        weight *= math.exp(-0.5 * ((x - mu) / sigma) ** 2)
        used += 1
    return weight if used else 0.0


def _bimodal_hint(sorted_vals: list[float]) -> bool:
    if len(sorted_vals) < 4:
        return False
    span = sorted_vals[-1] - sorted_vals[0]
    if span <= 1e-12:
        return False
    max_gap = max(b - a for a, b in zip(sorted_vals, sorted_vals[1:], strict=False))
    return max_gap > 0.45 * span


def _freq_band_bin(f0_ghz: float | None) -> str:
    if f0_ghz is None or not math.isfinite(f0_ghz) or f0_ghz <= 0.0:
        return "unknown"
    if f0_ghz < 1.0:
        return "sub_1g"
    if f0_ghz < 2.0:
        return "L"
    if f0_ghz < 4.0:
        return "S"
    if f0_ghz < 8.0:
        return "C"
    if f0_ghz < 12.0:
        return "X"
    if f0_ghz < 18.0:
        return "Ku"
    if f0_ghz < 26.5:
        return "K"
    if f0_ghz < 40.0:
        return "Ka"
    return "mmWave"


def _rel_bw_bin(bw_pct: float | None) -> str:
    if bw_pct is None or not math.isfinite(bw_pct) or bw_pct < 0.0:
        return "unknown"
    if bw_pct < 5.0:
        return "narrow"
    if bw_pct < 15.0:
        return "medium"
    if bw_pct < 40.0:
        return "wide"
    return "uwb"


def _load_facet_descriptors(store: Store, asset_ids: list[str]) -> dict[str, dict[str, Any]]:
    if not asset_ids:
        return {}
    row = store.conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='design_facets'"
    ).fetchone()
    if row is None:
        return {}
    out: dict[str, dict[str, Any]] = {}
    for start in range(0, len(asset_ids), 400):
        chunk = asset_ids[start : start + 400]
        marks = ",".join("?" * len(chunk))
        for r in store.conn.execute(
            f"SELECT asset_id, band, f_min_ghz, f_max_ghz, bw_pct, s21_max_db, s21_min_db, cost "
            f"FROM design_facets WHERE asset_id IN ({marks})",
            chunk,
        ):
            out[str(r["asset_id"])] = dict(r)
    return out


def _map_elites_cell(
    pt: dict[str, Any],
    facet: dict[str, Any] | None,
) -> tuple[str, str, str]:
    """Map one recorded point to a deterministic ``(freq_band, rel_bw_bin, loss_or_area_bin)`` cell."""
    f_lo: float | None = None
    f_hi: float | None = None
    if facet:
        if _is_num(facet.get("f_min_ghz")):
            f_lo = float(facet["f_min_ghz"])
        if _is_num(facet.get("f_max_ghz")):
            f_hi = float(facet["f_max_ghz"])
    pt_band = pt.get("band_ghz")
    if (f_lo is None or f_hi is None) and isinstance(pt_band, (list, tuple)) and len(pt_band) == 2:
        if _is_num(pt_band[0]) and _is_num(pt_band[1]):
            f_lo, f_hi = min(float(pt_band[0]), float(pt_band[1])), max(float(pt_band[0]), float(pt_band[1]))

    f0: float | None = None
    if f_lo is not None and f_hi is not None and f_hi >= f_lo > 0.0:
        f0 = 0.5 * (f_lo + f_hi)
    freq_bin = _freq_band_bin(f0)
    if freq_bin == "unknown" and facet and str(facet.get("band") or "").strip():
        freq_bin = str(facet["band"]).strip().upper()[:16]

    bw_pct: float | None = None
    if facet and _is_num(facet.get("bw_pct")):
        bw_pct = float(facet["bw_pct"])
    elif f0 is not None and f_lo is not None and f_hi is not None and f0 > 0.0:
        bw_pct = (f_hi - f_lo) / f0 * 100.0
    bw_bin = _rel_bw_bin(bw_pct)

    loss_bin = "unknown"
    metrics = pt.get("metrics") or {}
    params = pt.get("params") or {}
    s21_val: float | None = None
    if facet and _is_num(facet.get("s21_max_db")):
        s21_val = float(facet["s21_max_db"])
    elif _is_num(metrics.get("s21_max_db")):
        s21_val = float(metrics["s21_max_db"])
    elif _is_num(metrics.get("il_db")):
        s21_val = -abs(float(metrics["il_db"]))
    if s21_val is not None:
        if s21_val > 0.0:
            loss_bin = "active_gain"
        else:
            loss_db = -s21_val
            loss_bin = "low_loss" if loss_db <= 1.0 else ("mid_loss" if loss_db <= 3.0 else "high_loss")
    elif _is_num(params.get("area_mm2")) or _is_num(params.get("area")):
        area = float(params["area_mm2"] if _is_num(params["area_mm2"]) else params["area"])
        loss_bin = "compact_area" if area <= 25.0 else ("mid_area" if area <= 100.0 else "large_area")
    return (freq_bin, bw_bin, loss_bin)


def _select_diverse_seeds(
    candidates: list[dict[str, Any]],
    param_names: list[str],
    bounds: dict[str, dict[str, float]],
    n_seeds: int,
    *,
    facet_by_id: dict[str, dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Select ``n_seeds`` diverse points via deterministic MAP-Elites + k-center sampling."""
    empty_meta = {
        "selection_mode": "map_elites",
        "occupied_cells": 0,
        "seed_cells_covered": 0,
        "coverage_ratio": 0.0,
    }
    if n_seeds <= 0 or not candidates or not param_names:
        return [], empty_meta
    unique: list[dict[str, Any]] = []
    seen_coords: set[tuple[float, ...]] = set()
    for pt in candidates:
        params = pt.get("params") or {}
        if not all(_is_num(params.get(k)) for k in param_names):
            continue
        coord = tuple(round(float(params[k]), 6) for k in param_names)
        if coord in seen_coords:
            continue
        seen_coords.add(coord)
        unique.append(pt)
    if not unique:
        return [], empty_meta

    facets = facet_by_id or {}

    def _rank_key(pt: dict[str, Any]) -> tuple[float, str]:
        return (float(pt["cost"]) if _is_num(pt.get("cost")) else float("inf"), str(pt.get("asset_id") or ""))

    cell_by_idx: list[tuple[str, str, str]] = []
    elites: dict[tuple[str, str, str], int] = {}
    for idx, pt in enumerate(unique):
        cell = _map_elites_cell(pt, facets.get(str(pt.get("asset_id") or "")))
        cell_by_idx.append(cell)
        prev_idx = elites.get(cell)
        if prev_idx is None or _rank_key(pt) < _rank_key(unique[prev_idx]):
            elites[cell] = idx

    spans = {
        k: max(float((bounds.get(k) or {}).get("high", 1.0)) - float((bounds.get(k) or {}).get("low", 0.0)), 1e-9)
        for k in param_names
    }

    def _dist(a: dict[str, Any], b: dict[str, Any]) -> float:
        pa, pb = a["params"], b["params"]
        return math.sqrt(sum(((float(pa[k]) - float(pb[k])) / spans[k]) ** 2 for k in param_names))

    # Stage 1: seed with best overall candidate (unique[0]), then pick farthest elites from uncovered cells.
    chosen_idx = [0]
    covered_cells: set[tuple[str, str, str]] = {cell_by_idx[0]}
    elite_pool = [i for c, i in sorted(elites.items()) if i != 0 and c not in covered_cells]
    while elite_pool and len(chosen_idx) < n_seeds:
        best_pos = max(
            range(len(elite_pool)),
            key=lambda p: (
                min(_dist(unique[elite_pool[p]], unique[sel]) for sel in chosen_idx),
                -_rank_key(unique[elite_pool[p]])[0],
            ),
        )
        picked = elite_pool.pop(best_pos)
        chosen_idx.append(picked)
        covered_cells.add(cell_by_idx[picked])

    # Stage 2: fill any remaining slots via normalized k-center farthest-point sampling.
    remaining = [i for i in range(len(unique)) if i not in chosen_idx]
    while remaining and len(chosen_idx) < n_seeds:
        best_pos = max(
            range(len(remaining)),
            key=lambda p: min(_dist(unique[remaining[p]], unique[sel]) for sel in chosen_idx),
        )
        chosen_idx.append(remaining.pop(best_pos))

    chosen_out = [{**unique[i], "_map_elites_cell": list(cell_by_idx[i])} for i in chosen_idx]
    occ = len(elites)
    cov = len(covered_cells)
    meta = {
        "selection_mode": "map_elites",
        "occupied_cells": occ,
        "seed_cells_covered": cov,
        "coverage_ratio": round(cov / occ, 4) if occ else 0.0,
    }
    return chosen_out, meta


_FAIL_VERDICTS = frozenset({"fail", "failed", "infeasible", "rejected", "hard_violation", "error"})


def collect_negative_priors(
    store: Store,
    *,
    template_family: str | None = None,
    f0_ghz: float | None = None,
    band_ghz: list[float] | None = None,
    substrate: str | None = None,
    allow_fake: bool = False,
    limit: int = 10,
) -> tuple[list[dict[str, Any]], int]:
    """Collect failed ``design_run`` post-mortems strictly excluding NDA roots BEFORE aggregation.

    Returns ``(negative_priors, n_nda_excluded)``.
    """
    from .nda import nda_asset_ids

    nda_blocked = nda_asset_ids(store)
    n_nda_excluded = 0
    tpl_norm = str(template_family or "").strip().lower()
    want_sub = substrate_key(substrate) if substrate else ""
    want_band: tuple[float, float] | None = None
    if band_ghz and len(band_ghz) == 2 and _is_num(band_ghz[0]) and _is_num(band_ghz[1]):
        want_band = (
            min(float(band_ghz[0]), float(band_ghz[1])),
            max(float(band_ghz[0]), float(band_ghz[1])),
        )
    elif f0_ghz is not None and _is_num(f0_ghz):
        want_band = (float(f0_ghz), float(f0_ghz))

    rows = store.conn.execute(
        "SELECT asset_id, title, fields_json FROM assets WHERE kind = 'design_run' ORDER BY asset_id ASC"
    ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        aid = str(row["asset_id"])
        if aid in nda_blocked:
            n_nda_excluded += 1
            continue
        try:
            fields = json.loads(row["fields_json"] or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(fields, dict):
            continue
        verdict = str(fields.get("verdict") or "").strip().lower()
        status = str(fields.get("status") or "").strip().lower()
        if verdict not in _FAIL_VERDICTS and status not in _FAIL_VERDICTS:
            continue
        tier = str(fields.get("fidelity_tier") or fields.get("channel") or "").strip().lower()
        if not allow_fake and tier == "fake":
            continue
        rec_tpl = str(fields.get("template_family") or fields.get("template") or "").strip()
        if tpl_norm and rec_tpl.lower() != tpl_norm:
            continue
        if want_sub:
            rec_sub = fields.get("substrate")
            if not rec_sub or want_sub not in substrate_key(rec_sub):
                continue
        band_val = fields.get("band_ghz") or fields.get("freq_range_ghz")
        if want_band is not None:
            if (
                isinstance(band_val, (list, tuple))
                and len(band_val) == 2
                and _is_num(band_val[0])
                and _is_num(band_val[1])
            ):
                p_lo = min(float(band_val[0]), float(band_val[1]))
                p_hi = max(float(band_val[0]), float(band_val[1]))
                if p_hi < want_band[0] - 1e-6 or p_lo > want_band[1] + 1e-6:
                    continue

        root_causes: list[str] = []
        for lk in ("root_causes", "root_cause_rule_ids", "failed_checks"):
            raw = fields.get(lk)
            if isinstance(raw, list):
                for item in raw:
                    tok = str(item or "").strip()
                    if tok and tok not in root_causes:
                        root_causes.append(tok)
        audit = fields.get("contract_audit")
        if isinstance(audit, dict):
            for lk in ("root_causes", "failed_checks"):
                raw = audit.get(lk)
                if isinstance(raw, list):
                    for item in raw:
                        tok = str(item or "").strip()
                        if tok and tok not in root_causes:
                            root_causes.append(tok)
        for rk in ("failure_reason", "verdict_reason", "error", "reason"):
            rv = str(fields.get(rk) or "").strip()
            if rv and rv not in root_causes:
                root_causes.append(rv[:200])

        f_row = store.conn.execute(
            "SELECT f.rel_path FROM file_assets fa JOIN files f ON f.file_id = fa.file_id "
            "WHERE fa.asset_id = ? ORDER BY fa.ordinal LIMIT 1",
            (aid,),
        ).fetchone()
        entry: dict[str, Any] = {
            "asset_id": aid,
            "run_id": fields.get("run_id"),
            "title": str(row["title"] or aid),
            "template_family": rec_tpl or None,
            "verdict": verdict or status,
            "fidelity_tier": tier or None,
            "substrate": fields.get("substrate"),
            "band_ghz": band_val if isinstance(band_val, list) else None,
            "cost": float(fields["cost"]) if _is_num(fields.get("cost")) else None,
            "params": fields.get("params") if isinstance(fields.get("params"), dict) else {},
            "root_causes": root_causes,
            "derived": True,
            "is_health_verdict": False,
        }
        if f_row and f_row["rel_path"]:
            entry["expected_path"] = str(f_row["rel_path"])
        out.append(entry)
    return out[: max(0, int(limit))], n_nda_excluded


def build_survey_and_schematic_seed(
    store: Store,
    template_family: str,
    *,
    band_ghz: list[float] | None = None,
    f0_ghz: float | None = None,
    substrate: str | None = None,
    er: float | None = None,
    h_mm: float | None = None,
    top_k: int = 10,
    allow_fake: bool = False,
) -> dict[str, Any]:
    """Assemble a provenance-cited paper-survey & schematic seed bundle (no solver calls).

    Combines recorded parameter priors, indexed PCB/IPC-2581 controlled-impedance
    constraints, substrate/stackup metadata (including optional ``foil_type``,
    ``glass_style``, ``solder_mask_er``, ``solder_mask_tan_delta``), component BOM
    hints, and NDA-safe ``negative_priors`` cautions. Always marked
    ``derived=True, not_a_solver_result=True, is_health_verdict=False``.
    """
    from .nda import nda_asset_ids

    nda_blocked = nda_asset_ids(store)
    spec = build_prior_spec(
        store,
        template_family,
        band_ghz=band_ghz,
        f0_ghz=f0_ghz,
        substrate=substrate,
        er=er,
        h_mm=h_mm,
        top_k=top_k,
        allow_fake=allow_fake,
        include_schematic_seed=False,
    )
    target_f0 = f0_ghz
    if target_f0 is None and band_ghz and len(band_ghz) == 2 and _is_num(band_ghz[0]) and _is_num(band_ghz[1]):
        target_f0 = 0.5 * (float(band_ghz[0]) + float(band_ghz[1]))

    sub_rows: list[dict[str, Any]] = []
    if store.conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'substrates_dispersion'"
    ).fetchone() is not None:
        if substrate and substrate.strip():
            raw_subs = store.conn.execute(
                "SELECT * FROM substrates_dispersion WHERE LOWER(name) LIKE ? "
                "ORDER BY er_nominal ASC, name ASC LIMIT 5",
                (f"%{substrate.strip().lower()}%",),
            ).fetchall()
        else:
            raw_subs = store.conn.execute(
                "SELECT * FROM substrates_dispersion ORDER BY er_nominal ASC, name ASC LIMIT 5"
            ).fetchall()
        sub_rows = [dict(r) | {"is_synthetic": bool(r["is_synthetic"])} for r in raw_subs]

    stk_rows: list[dict[str, Any]] = []
    if store.conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'stackups'"
    ).fetchone() is not None:
        if target_f0 is not None:
            raw_stks = store.conn.execute(
                "SELECT * FROM stackups WHERE freq_min_ghz <= ? AND freq_max_ghz >= ? "
                "ORDER BY layer_count ASC, name ASC LIMIT 5",
                (float(target_f0), float(target_f0)),
            ).fetchall()
        else:
            raw_stks = store.conn.execute(
                "SELECT * FROM stackups ORDER BY layer_count ASC, name ASC LIMIT 5"
            ).fetchall()
        for r in raw_stks:
            item = dict(r)
            try:
                item["layers"] = json.loads(item.pop("layers_json", "[]") or "[]")
            except (ValueError, TypeError):
                item["layers"] = []
            item["is_synthetic"] = bool(item.get("is_synthetic"))
            stk_rows.append(item)

    # Collect PCB/IPC-2581 impedance constraints & component hints (strictly NDA-filtered).
    impedance_rules: list[dict[str, Any]] = []
    bom_hints: list[dict[str, Any]] = []
    pcb_citations: list[dict[str, Any]] = []
    seen_bom: set[tuple[str, str]] = set()
    rows = store.conn.execute(
        "SELECT asset_id, kind, title, fields_json FROM assets "
        "WHERE kind IN ('pcb', 'pcb_stackup') ORDER BY created_at DESC LIMIT 25"
    ).fetchall()
    for row in rows:
        aid = str(row["asset_id"])
        if aid in nda_blocked:
            continue
        try:
            fields = json.loads(row["fields_json"] or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(fields, dict):
            continue
        used = False
        for imp in fields.get("impedance_constraints") or ():
            if isinstance(imp, dict) and len(impedance_rules) < 20:
                impedance_rules.append({**imp, "asset_id": aid})
                used = True
        for comp in fields.get("components") or fields.get("footprints") or ():
            if not isinstance(comp, dict) or len(bom_hints) >= 25:
                continue
            ref = str(comp.get("ref") or comp.get("reference") or "").strip()
            val = str(comp.get("part") or comp.get("value") or "").strip()
            pkg = str(comp.get("package") or comp.get("footprint") or "").strip()
            key = (val, pkg)
            if ref and key not in seen_bom:
                seen_bom.add(key)
                bom_hints.append({"ref": ref, "value": val, "package": pkg, "asset_id": aid})
                used = True
        if used:
            pcb_citations.append({"asset_id": aid, "claim": f"PCB/stackup seed from {row['title']}"})

    citations = list(spec.get("citations") or []) + pcb_citations
    return {
        "schema": "dkb.schematic_seed.v1",
        "template_family": template_family,
        "band_ghz": band_ghz,
        "f0_ghz": target_f0,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
        "cross_band_projected": bool(spec.get("cross_band_projected", False)),
        "param_starting_space": spec.get("optuna_search_space") or {},
        "diverse_seeds": spec.get("diverse_seeds") or [],
        "substrate_candidates": sub_rows,
        "stackup_candidates": stk_rows,
        "impedance_constraints": impedance_rules,
        "component_bom_hints": bom_hints,
        "cautions_negative_priors": spec.get("negative_priors") or [],
        "citations": citations,
        "notes": [
            "Derived survey-to-schematic seed from recorded precedents, public substrates, and PCB assets; "
            "verify dimensions, impedance targets, and parasitics in an EM/circuit solver."
        ],
    }


def build_prior_spec(
    store: Store,
    template_family: str,
    *,
    target_bounds: dict[str, Any] | None = None,
    band_ghz: list[float] | None = None,
    f0_ghz: float | None = None,
    substrate: str | None = None,
    er: float | None = None,
    h_mm: float | None = None,
    enable_pi_cold_start: bool = True,
    include_schematic_seed: bool = False,
    fidelity: str | None = None,
    allow_fake: bool = False,
    include_unverified: bool = False,
    include_outcomes: bool = True,
    method: str = "iqr",
    margin_ratio: float = 0.15,
    top_k: int = 15,
    n_diverse_seeds: int = 3,
    metric_key: str = "s11_db_max_in_band",
    exclude_target_le: float | None = None,
) -> dict[str, Any]:
    """Build an optimizer-ready prior spec with PiBO distributions, drift guard, and diverse seeds."""
    from .contract_bridge import is_contract_verified
    from .nda import nda_asset_ids
    from .service import prior_pack

    nda_blocked = nda_asset_ids(store)
    n_nda_excluded = 0
    parsed_targets = _parse_target_bounds(target_bounds)
    pack = prior_pack(
        store,
        template_family,
        band_ghz=band_ghz,
        f0_ghz=f0_ghz,
        substrate=substrate,
        top_k=max(top_k, 50),
        fidelity=fidelity,
        allow_fake=allow_fake,
    )
    n_nda_excluded += int((pack.get("excluded") or {}).get("nda", 0))
    enriched = enrich_pack_metrics(store, pack)
    if nda_blocked and enriched.get("points"):
        kept_non_nda = []
        for pt in enriched["points"]:
            if str(pt.get("asset_id") or "") in nda_blocked:
                n_nda_excluded += 1
            else:
                kept_non_nda.append(pt)
        enriched["points"] = kept_non_nda
    if not include_unverified and enriched.get("points"):
        p_aids = [str(pt["asset_id"]) for pt in enriched["points"] if pt.get("asset_id")]
        unverified_ids: set[str] = set()
        for start in range(0, len(p_aids), 400):
            chunk = p_aids[start : start + 400]
            marks = ",".join("?" * len(chunk))
            for r in store.conn.execute(
                f"SELECT asset_id, fields_json FROM assets WHERE asset_id IN ({marks})", chunk
            ):
                if is_contract_verified(json.loads(r["fields_json"] or "{}")) is False:
                    unverified_ids.add(str(r["asset_id"]))
        if unverified_ids:
            enriched["points"] = [
                pt for pt in enriched["points"] if str(pt.get("asset_id") or "") not in unverified_ids
            ]

    if include_outcomes:
        out_pack = outcome_points_pack(
            store,
            template_family,
            metric_key=metric_key,
            fidelity=fidelity,
            allow_fake=allow_fake,
            include_unverified=include_unverified,
        )
        n_nda_excluded += int(out_pack.get("n_nda_excluded", 0))
        seen = {pt.get("asset_id") for pt in enriched.get("points") or []}
        want_sub = substrate_key(substrate) if substrate else ""
        want_band: tuple[float, float] | None = None
        if band_ghz and len(band_ghz) == 2 and _is_num(band_ghz[0]) and _is_num(band_ghz[1]):
            want_band = (min(float(band_ghz[0]), float(band_ghz[1])), max(float(band_ghz[0]), float(band_ghz[1])))
        elif f0_ghz is not None and _is_num(f0_ghz):
            want_band = (float(f0_ghz), float(f0_ghz))
        for pt in out_pack["points"]:
            if str(pt.get("asset_id") or "") in nda_blocked:
                n_nda_excluded += 1
                continue
            if pt.get("asset_id") in seen:
                continue
            if want_sub:
                rec_sub = pt.get("substrate")
                if not rec_sub or want_sub not in substrate_key(rec_sub):
                    continue
            if want_band is not None:
                pt_band_raw = pt.get("band_ghz")
                if not (
                    isinstance(pt_band_raw, (list, tuple))
                    and len(pt_band_raw) == 2
                    and _is_num(pt_band_raw[0])
                    and _is_num(pt_band_raw[1])
                ):
                    continue
                p_lo, p_hi = min(float(pt_band_raw[0]), float(pt_band_raw[1])), max(float(pt_band_raw[0]), float(pt_band_raw[1]))
                if p_hi < want_band[0] - 1e-6 or p_lo > want_band[1] + 1e-6:
                    continue
            enriched.setdefault("points", []).append(pt)
            seen.add(pt.get("asset_id"))
        for k, span in (out_pack.get("recorded_bounds") or {}).items():
            enriched.setdefault("recorded_bounds", {}).setdefault(k, span)

    effective_top_k = max(int(top_k), 1)
    points = enriched.get("points") or []
    if parsed_targets:
        param_names = list(parsed_targets.keys())
    else:
        recorded_keys = list((enriched.get("recorded_bounds") or {}).keys())
        varying = sorted({
            str(k)
            for pt in points
            if isinstance(pt.get("params"), dict)
            for k, v in pt["params"].items()
            if _is_num(v) and str(k) not in ("f0_ghz", "z0_ohm")
        })
        param_names = recorded_keys or varying

    # Derive unclipped historical bounds first so drift_guard measures true overlap before clipping.
    unclipped = derive_prior_bounds(
        enriched,
        param_names=param_names or None,
        cold_bounds=None,
        method=method,
        margin_ratio=margin_ratio,
        top_k=effective_top_k,
        exclude_target_le=exclude_target_le,
        metric_key=metric_key,
    )
    unclipped_bounds = unclipped["bounds"]

    drift_warnings: list[str] = []
    per_param_overlap: dict[str, float] = {}
    safe_to_tighten = not unclipped["fallback"] and bool(unclipped_bounds)
    overlap_prod = 1.0
    if parsed_targets and unclipped_bounds:
        for name, (t_lo, t_hi) in parsed_targets.items():
            if name not in unclipped_bounds:
                continue
            p_lo, p_hi = float(unclipped_bounds[name]["low"]), float(unclipped_bounds[name]["high"])
            inter = max(0.0, min(p_hi, t_hi) - max(p_lo, t_lo))
            ratio_p = inter / max(p_hi - p_lo, 1e-9)
            per_param_overlap[name] = round(ratio_p, 4)
            overlap_prod *= ratio_p
            if ratio_p < 0.25:
                safe_to_tighten = False
                drift_warnings.append(
                    f"parameter {name} prior [{p_lo:g}, {p_hi:g}] has low overlap ({ratio_p:.1%}) "
                    f"with target [{t_lo:g}, {t_hi:g}]; possible vintage or synthesis drift"
                )

    derived = (
        derive_prior_bounds(
            enriched,
            param_names=param_names or None,
            cold_bounds=parsed_targets,
            method=method,
            margin_ratio=margin_ratio,
            top_k=effective_top_k,
            exclude_target_le=exclude_target_le,
            metric_key=metric_key,
        )
        if parsed_targets
        else unclipped
    )
    bounds = derived["bounds"]
    if derived["fallback"]:
        safe_to_tighten = False
        if not drift_warnings:
            drift_warnings.append("no qualifying historical points matched; fell back to outer bounds")

    # Reconstruct surviving ordered candidates matching derived["bounds"] parameters
    kept_points: list[dict[str, Any]] = []
    for pt in points:
        metrics = pt.get("metrics") or {}
        mv = _metric_value_for_leakage(metrics, metric_key)
        if exclude_target_le is not None and mv is not None and mv <= float(exclude_target_le):
            continue
        params = pt.get("params") or {}
        if bounds and not all(_is_num(params.get(name)) for name in bounds):
            continue
        kept_points.append(pt)
    def _kept_sort_key(pt: dict[str, Any]) -> tuple[float, float, str]:
        cost_val = float(pt["cost"]) if _is_num(pt.get("cost")) else float("inf")
        mv = _metric_value_for_leakage(pt.get("metrics") or {}, metric_key)
        sort_metric = mv if mv is not None else cost_val
        return (cost_val, sort_metric, str(pt.get("asset_id") or ""))

    kept_points.sort(key=_kept_sort_key)
    chosen = kept_points[:effective_top_k]

    pibo_priors: dict[str, dict[str, Any]] = {}
    optuna_search_space: dict[str, dict[str, Any]] = {}
    for name, span in bounds.items():
        lo, hi = float(span["low"]), float(span["high"])
        optuna_search_space[name] = {"type": "float", "low": lo, "high": hi}
        vals = sorted(float(pt["params"][name]) for pt in chosen if _is_num((pt.get("params") or {}).get(name)))
        if vals:
            mu = round(statistics.mean(vals), 6)
            std_raw = statistics.stdev(vals) if len(vals) >= 2 else 0.0
            sigma = round(max(std_raw, 0.1 * max(hi - lo, 1e-6), 1e-6), 6)
            q25 = round(_linear_quantile(vals, 0.25), 6)
            med = round(_linear_quantile(vals, 0.5), 6)
            q75 = round(_linear_quantile(vals, 0.75), 6)
        else:
            mu = round(0.5 * (lo + hi), 6)
            sigma = round(max(0.25 * (hi - lo), 1e-6), 6)
            q25 = round(lo + 0.25 * (hi - lo), 6)
            med = mu
            q75 = round(lo + 0.75 * (hi - lo), 6)
        conf = round(min(1.0, len(vals) / 15.0) * (0.5 if derived["fallback"] else 1.0), 3)
        pibo_priors[name] = {
            "distribution": "truncnorm",
            "low": lo,
            "high": hi,
            "mu": mu,
            "sigma": sigma,
            "q25": q25,
            "median": med,
            "q75": q75,
            "n_points": len(vals),
            "confidence": conf,
            "bimodal_hint": _bimodal_hint(vals),
        }

    facet_by_id = _load_facet_descriptors(
        store, [str(pt["asset_id"]) for pt in kept_points if pt.get("asset_id")]
    )
    seeds_raw, map_elites_meta = _select_diverse_seeds(
        kept_points, list(bounds.keys()), bounds, n_diverse_seeds, facet_by_id=facet_by_id
    )
    map_elites_meta["n_nda_excluded"] = n_nda_excluded
    diverse_seeds: list[dict[str, Any]] = []
    citations: list[dict[str, Any]] = []
    seen_cites: set[str] = set()
    for pt in seeds_raw:
        aid = pt.get("asset_id")
        asset = store.get_asset(aid) if aid else None
        files = [{"root": f["root"], "path": f["rel_path"]} for f in (asset or {}).get("files", [])[:1]]
        diverse_seeds.append({
            "asset_id": aid,
            "run_id": pt.get("run_id"),
            "fidelity_tier": pt.get("fidelity_tier"),
            "cost": pt.get("cost"),
            "params": {k: pt["params"][k] for k in bounds if k in (pt.get("params") or {})},
            "metrics": pt.get("metrics"),
            "map_elites_cell": pt.get("_map_elites_cell"),
        })
        if aid and aid not in seen_cites and asset is not None:
            seen_cites.add(aid)
            pref = f"cost: {pt['cost']}" if pt.get("cost") is not None else None
            entry: dict[str, Any] = {
                "claim": f"Seed point {aid} ({pt.get('fidelity_tier') or 'recorded'})",
                "asset_id": aid,
                "quote": _pick_quote(asset, pref),
            }
            if files:
                entry["expected_path"] = files[0]["path"]
            citations.append(entry)

    # Geometry-aware correlated basin models, mixture prior, and LORO confidence (additive, pure Python).
    from .acceleration import (
        _build_correlated_basin,
        _build_mixture_prior,
        _cluster_basins,
        _leave_one_run_out_confidence,
        _param_stats,
    )

    accel_rows = [
        {
            "asset_id": str(pt.get("asset_id") or ""),
            "run_id": str(pt.get("run_id") or ""),
            "cost": pt.get("cost"),
            "params": {k: pt["params"][k] for k in bounds if k in (pt.get("params") or {})},
        }
        for pt in kept_points
        if isinstance(pt.get("params"), dict)
    ]
    correlated_basins: list[dict[str, Any]] = []
    if accel_rows and bounds:
        a_stats = _param_stats(accel_rows)
        a_basins, a_members = _cluster_basins(accel_rows, a_stats)
        for basin_meta, members in zip(a_basins, a_members, strict=True):
            cb = _build_correlated_basin(basin_meta["basin_id"], members)
            if cb is not None:
                correlated_basins.append(cb)
    mixture_prior = _build_mixture_prior(correlated_basins)
    confidence = _leave_one_run_out_confidence(accel_rows) if accel_rows else None

    negative_priors, n_neg_nda = collect_negative_priors(
        store,
        template_family=template_family,
        f0_ghz=f0_ghz,
        band_ghz=band_ghz,
        substrate=substrate,
        allow_fake=allow_fake,
        limit=10,
    )
    map_elites_meta["n_nda_excluded"] = n_nda_excluded + n_neg_nda

    cross_band_projected = False
    pi_projection: dict[str, Any] | None = None
    fallback_flag = bool(derived["fallback"])
    notes_out = list(enriched.get("notes") or [])

    # Unified cold-start fallback: when exact band/substrate yields no recorded search bounds,
    # project isomorphic analogs via dispersive Buckingham-Pi (Hammerstad-Jensen + Kirschning-Jansen).
    if enable_pi_cold_start and not optuna_search_space and (f0_ghz is not None or band_ghz is not None):
        from .dimensionless import resolve_substrate_constants, search_buckingham_pi_analogs

        target_f0 = float(f0_ghz) if _is_num(f0_ghz) else None
        if target_f0 is None and band_ghz and len(band_ghz) == 2 and _is_num(band_ghz[0]) and _is_num(band_ghz[1]):
            target_f0 = 0.5 * (float(band_ghz[0]) + float(band_ghz[1]))
        raw_er = float(er) if _is_num(er) else None
        raw_h = float(h_mm) if _is_num(h_mm) else None
        target_er, target_h, _sub_src = resolve_substrate_constants(
            substrate, er=raw_er, h_mm=raw_h
        )
        if target_f0 is not None and target_er is not None:
            pi_res = search_buckingham_pi_analogs(
                store,
                template=template_family,
                target_f0_ghz=float(target_f0),
                target_er=float(target_er),
                target_h_mm=target_h,
                top_k=max(1, int(top_k)),
                allow_fake=bool(allow_fake),
            )
            if pi_res["projected_starting_ranges"]:
                cross_band_projected = True
                fallback_flag = True
                pi_projection = {
                    "derived_method": pi_res["derived_method"],
                    "query": pi_res["query"],
                    "returned_count": pi_res["returned_count"],
                }
                for pname, span in pi_res["projected_starting_ranges"].items():
                    lo = float(span["min_mm"])
                    hi = float(span["max_mm"])
                    if lo >= hi:
                        mid = float(span["median_mm"])
                        lo, hi = mid * 0.85, mid * 1.15
                    if lo < hi:
                        optuna_search_space[pname] = {
                            "type": "float",
                            "low": round(lo, 6),
                            "high": round(hi, 6),
                            "cross_band_projected": True,
                        }
                for analog in pi_res["analogs"][: max(1, int(n_diverse_seeds))]:
                    proj_seed = {
                        pk: float(pinfo["value_mm"])
                        for pk, pinfo in (analog.get("projected_params") or {}).items()
                        if _is_num(pinfo.get("value_mm"))
                    }
                    if proj_seed:
                        diverse_seeds.append({
                            "asset_id": analog.get("asset_id"),
                            "run_id": analog.get("run_id"),
                            "fidelity_tier": analog.get("fidelity_tier"),
                            "cost": None,
                            "params": proj_seed,
                            "metrics": None,
                            "cross_band_projected": True,
                        })
                pi_cites = [
                    {"claim": f"Projected Buckingham-Pi analog {aid}", "asset_id": aid}
                    for aid in (pi_res.get("citations") or [])
                ]
                if not citations:
                    citations = pi_cites
                notes_out.append(
                    "cold-start fallback projected bounds via dispersive Buckingham-Pi "
                    "(Hammerstad-Jensen + Kirschning-Jansen); verify in EM solver"
                )

    result: dict[str, Any] = {
        "template_family": template_family,
        "derived": True,
        "not_a_solver_result": True,
        "derived_method": "empirical_prior_from_recorded_runs",
        "bounds_method": derived["method"],
        "fallback": fallback_flag,
        "cross_band_projected": cross_band_projected,
        "stats": derived["stats"],
        "optuna_search_space": optuna_search_space,
        "pibo_priors": pibo_priors,
        "drift_guard": {
            "target_bounds_provided": bool(parsed_targets),
            "safe_to_tighten": safe_to_tighten,
            "overlap_ratio": round(overlap_prod, 4) if per_param_overlap else None,
            "per_param_overlap": per_param_overlap,
            "warnings": drift_warnings,
        },
        "correlated_basins": correlated_basins,
        "mixture_prior": mixture_prior,
        "confidence": confidence,
        "map_elites": map_elites_meta,
        "diverse_seeds": diverse_seeds,
        "negative_priors": negative_priors,
        "sources": derived["sources"],
        "citations": citations,
        "notes": notes_out,
    }
    if pi_projection is not None:
        result["pi_projection"] = pi_projection
    if include_schematic_seed:
        result["schematic_seed"] = build_survey_and_schematic_seed(
            store,
            template_family,
            band_ghz=band_ghz,
            f0_ghz=f0_ghz,
            substrate=substrate,
            er=er,
            h_mm=h_mm,
            top_k=top_k,
            allow_fake=allow_fake,
        )
    return result
