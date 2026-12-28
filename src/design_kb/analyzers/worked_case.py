"""Structured kickoff cards and deterministic offline run-log distillation.

Assembles token-budgeted Worked-Case Cards (verified precedents, active
sensitivities, tuning trajectories, anti-patterns, rules, approved notes) and
provides a deterministic offline run-log distiller (``distill_run_logs``) that
turns recorded optimization logs into cited candidate lessons for human review.

Enforces fail-closed NDA isolation via :func:`design_kb.nda.nda_asset_ids` and
:func:`design_kb.nda.nda_note_ids`. Read-only; never writes to SQLite and never
fabricates solver metrics.
"""

from __future__ import annotations

import json
import math
import statistics
from collections.abc import Sequence
from typing import Any

from ..diagnose import _pick_quote
from ..nda import nda_asset_ids, nda_note_ids
from ..store import Store


def _finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    num = float(value)
    return num if math.isfinite(num) else None


def _parse_json(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return default


def _template_matches(candidate: str, requested: str) -> bool:
    cand = candidate.strip().lower()
    req = requested.strip().lower()
    if not req:
        return True
    if not cand:
        return False
    if cand == req:
        return True
    return req.startswith(cand + "_") or cand.startswith(req + "_")


_NDA_NOT_EXISTS = (
    "NOT EXISTS ("
    "SELECT 1 FROM file_assets fa_n "
    "JOIN files f_n ON f_n.file_id = fa_n.file_id "
    "JOIN roots r_n ON r_n.id = f_n.root_id "
    "WHERE fa_n.asset_id = {col} AND r_n.nda = 1)"
)


def _top_sensitivities(
    store: Store,
    template: str,
    limit: int = 8,
    *,
    nda_blocked: set[str],
) -> list[dict[str, Any]]:
    nda_sql = _NDA_NOT_EXISTS.format(col="assets.asset_id")
    rows = store.conn.execute(
        f"SELECT asset_id, title, fields_json FROM assets "
        f"WHERE kind = 'sensitivity_ranking' AND {nda_sql} "
        f"ORDER BY created_at DESC LIMIT 200"
    ).fetchall()
    out: list[dict[str, Any]] = []
    seen_params: set[str] = set()
    for row in rows:
        aid = str(row["asset_id"])
        if aid in nda_blocked:
            continue
        fields = _parse_json(row["fields_json"], {})
        ftpl = str(fields.get("template") or fields.get("template_family") or "").strip().lower()
        if not _template_matches(ftpl, template):
            continue
        ranking = fields.get("ranking")
        if not isinstance(ranking, list):
            continue
        method = str(fields.get("method") or "")
        target = str(fields.get("target_quantity") or "")
        for item in ranking:
            if not isinstance(item, dict):
                continue
            pname = str(item.get("param") or item.get("name") or "").strip()
            if not pname or pname in seen_params:
                continue
            score = item.get("elasticity")
            if score is None:
                score = item.get("sensitivity")
            if score is None:
                score = item.get("score")
            if score is None:
                score = item.get("value")
            score_num = _finite_float(score)
            if score_num is None:
                continue
            seen_params.add(pname)
            out.append({
                "param": pname,
                "score": score_num,
                "abs_score": abs(score_num),
                "method": method,
                "target": target,
                "asset_id": aid,
                "title": row["title"],
            })
        if len(out) >= limit * 2:
            break
    out.sort(key=lambda item: item["abs_score"], reverse=True)
    return out[:limit]


def _matching_rules(
    store: Store,
    template: str,
    limit: int = 8,
    *,
    nda_blocked: set[str],
) -> list[dict[str, Any]]:
    nda_sql = _NDA_NOT_EXISTS.format(col="assets.asset_id")
    rows = store.conn.execute(
        f"SELECT asset_id, title, fields_json FROM assets "
        f"WHERE kind = 'rule' AND {nda_sql} LIMIT 200"
    ).fetchall()
    tpl_low = template.strip().lower()
    out: list[dict[str, Any]] = []
    for row in rows:
        aid = str(row["asset_id"])
        if aid in nda_blocked:
            continue
        fields = _parse_json(row["fields_json"], {})
        applicable = fields.get("applicable_models") or []
        app_low = [str(m).strip().lower() for m in applicable if m] if isinstance(applicable, list) else []
        title_low = str(row["title"] or "").lower()
        desc_low = str(fields.get("description") or "").lower()
        match = False
        if not tpl_low:
            match = True
        elif any(tpl_low in m or m in tpl_low for m in app_low):
            match = True
        elif tpl_low.replace("_", " ") in title_low or tpl_low.replace("_", " ") in desc_low:
            match = True
        elif not app_low and any(tok for tok in tpl_low.split("_") if len(tok) >= 4 and tok in title_low):
            match = True
        if not match:
            continue
        out.append({
            "asset_id": aid,
            "rule_id": str(fields.get("id") or ""),
            "category": str(fields.get("category") or ""),
            "title": row["title"],
            "formula": str(fields.get("formula") or ""),
            "description": str(fields.get("description") or ""),
        })
        if len(out) >= limit:
            break
    return out


def _tuning_trajectories(
    store: Store,
    run_ids: Sequence[str],
    *,
    max_runs: int = 3,
    allow_fake: bool = False,
    real_solver_only: bool = False,
    include_unverified: bool = False,
    nda_blocked: set[str],
) -> list[dict[str, Any]]:
    clauses = [
        "kind = 'eval_point'",
        "run_id = ?",
        "cost IS NOT NULL",
        _NDA_NOT_EXISTS.format(col="design_facets.asset_id"),
    ]
    if not include_unverified:
        clauses.append("(contract_verified IS NULL OR contract_verified != 0)")
    if real_solver_only:
        clauses.append("real_solver = 1")
    elif not allow_fake:
        clauses.append("(fidelity_tier IS NULL OR lower(trim(fidelity_tier)) != 'fake')")
        clauses.append("(solver IS NULL OR lower(trim(solver)) != 'fake')")
    where_sql = " AND ".join(clauses)
    trajectories: list[dict[str, Any]] = []
    for run_id in run_ids:
        if not run_id:
            continue
        raw_rows = store.conn.execute(
            f"SELECT asset_id, cost, s11_max_db, s21_min_db, params_json "
            f"FROM design_facets WHERE {where_sql} "
            f"ORDER BY rowid ASC LIMIT 200",
            (run_id,),
        ).fetchall()
        rows = [
            r
            for r in raw_rows
            if str(r["asset_id"]) not in nda_blocked and _finite_float(r["cost"]) is not None
        ]
        if len(rows) < 2:
            continue
        start = rows[0]
        best = min(rows, key=lambda r: float(r["cost"]))
        if start["asset_id"] == best["asset_id"]:
            continue
        p_start = _parse_json(start["params_json"], {})
        p_best = _parse_json(best["params_json"], {})
        deltas: dict[str, dict[str, float]] = {}
        for key in sorted(set(p_start) & set(p_best)):
            v0 = _finite_float(p_start[key])
            v1 = _finite_float(p_best[key])
            if v0 is not None and v1 is not None and abs(v1 - v0) > 1e-12:
                deltas[key] = {"from": v0, "to": v1, "delta": v1 - v0}
        cost_from = float(start["cost"])
        cost_to = float(best["cost"])
        trajectories.append({
            "run_id": run_id,
            "n_points_sampled": len(rows),
            "start_asset_id": str(start["asset_id"]),
            "best_asset_id": str(best["asset_id"]),
            "cost_from": cost_from,
            "cost_to": cost_to,
            "cost_improvement": cost_from - cost_to,
            "s11_max_db_to": _finite_float(best["s11_max_db"]),
            "s21_min_db_to": _finite_float(best["s21_min_db"]),
            "param_deltas": deltas,
            "derived": True,
            "derived_method": "first_to_best_eval_point_delta",
        })
        if len(trajectories) >= max_runs:
            break
    return trajectories


def _trim_to_budget(card: dict[str, Any], max_chars: int) -> dict[str, Any]:
    if max_chars <= 0:
        return card
    encoded = json.dumps(card, ensure_ascii=False)
    if len(encoded) <= max_chars:
        card["budget"] = {"max_chars": max_chars, "used_chars": len(encoded), "trimmed": False}
        return card
    trimmed = False
    for section in ("tuning_trajectories", "anti_patterns", "rules", "sensitivities", "notes", "best_examples"):
        while len(json.dumps(card, ensure_ascii=False)) > max_chars and card.get(section):
            card[section].pop()
            trimmed = True
    kept_ids: set[str] = set()
    for section in ("best_examples", "anti_patterns", "rules", "sensitivities"):
        for item in card.get(section, ()):
            if item.get("asset_id"):
                kept_ids.add(str(item["asset_id"]))
    for traj in card.get("tuning_trajectories", ()):
        for k in ("start_asset_id", "best_asset_id"):
            if traj.get(k):
                kept_ids.add(str(traj[k]))
    card["citations"] = [c for c in card.get("citations", ()) if c.get("asset_id") in kept_ids]
    used = len(json.dumps(card, ensure_ascii=False))
    card["budget"] = {"max_chars": max_chars, "used_chars": used, "trimmed": trimmed}
    return card


def _filter_card_facets(
    rows: list[dict[str, Any]],
    *,
    allow_fake: bool,
    real_solver_only: bool,
    include_unverified: bool,
    nda_blocked: set[str],
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in rows:
        if str(row.get("asset_id") or "") in nda_blocked:
            continue
        if not include_unverified and row.get("contract_verified") == 0:
            continue
        tier = str(row.get("fidelity_tier") or "").strip().lower()
        solver = str(row.get("solver") or "").strip().lower()
        if real_solver_only:
            if row.get("real_solver") != 1:
                continue
        elif not allow_fake and (tier == "fake" or solver == "fake"):
            continue
        out.append(row)
    return out


def build_worked_case(
    store: Store,
    template: str,
    *,
    band: str | None = None,
    substrate: str | None = None,
    real_solver_only: bool = False,
    allow_fake: bool = False,
    include_unverified: bool = False,
    max_examples: int = 5,
    max_anti_patterns: int = 4,
    max_chars: int = 12_000,
) -> dict[str, Any]:
    """Build a cited, token-budgeted, NDA-safe Worked-Case Card for ``template``."""
    nda_blocked = nda_asset_ids(store)
    blocked_notes = nda_note_ids(store, nda_blocked)
    tpl = template.strip()
    if not tpl:
        raise ValueError("template must not be empty")

    max_ex = max(0, int(max_examples))
    max_ap = max(0, int(max_anti_patterns))

    good_facets = _filter_card_facets(
        store.query_facets(
            template=tpl,
            band=band or None,
            substrate=substrate or None,
            feasible=True,
            exclude_unverified=not include_unverified,
            real_solver_only=real_solver_only,
            exclude_nda=True,
            limit=max(20, max_ex * 4),
        ),
        allow_fake=allow_fake,
        real_solver_only=real_solver_only,
        include_unverified=include_unverified,
        nda_blocked=nda_blocked,
    )
    if not good_facets:
        good_facets = _filter_card_facets(
            store.query_facets(
                kinds=("verified_design", "design_run", "eval_point", "design_point"),
                template=tpl,
                band=band or None,
                substrate=substrate or None,
                exclude_unverified=not include_unverified,
                real_solver_only=real_solver_only,
                exclude_nda=True,
                limit=max(20, max_ex * 4),
            ),
            allow_fake=allow_fake,
            real_solver_only=real_solver_only,
            include_unverified=include_unverified,
            nda_blocked=nda_blocked,
        )
        good_facets = [f for f in good_facets if f.get("feasible") != 0]

    promoted = {
        aid: meta for aid, meta in store.promotions().items() if str(aid) not in nda_blocked
    }
    good_facets.sort(
        key=lambda f: (
            0 if f["asset_id"] in promoted else 1,
            0 if f.get("real_solver") == 1 else 1,
            0 if f.get("feasible") == 1 else 1,
            0 if _finite_float(f.get("cost")) is not None else 1,
            _finite_float(f.get("cost")) if _finite_float(f.get("cost")) is not None else float("inf"),
            f["asset_id"],
        )
    )
    best_raw = good_facets[:max_ex]
    best_examples = [
        {
            "asset_id": f["asset_id"],
            "kind": f["kind"],
            "run_id": f["run_id"],
            "band": f["band"],
            "substrate": f["substrate"],
            "fidelity_tier": f["fidelity_tier"],
            "real_solver": bool(f["real_solver"]) if f["real_solver"] is not None else None,
            "verdict": f["status"],
            "promoted": f["asset_id"] in promoted,
            "cost": _finite_float(f.get("cost")),
            "s11_max_db": _finite_float(f.get("s11_max_db")),
            "s21_min_db": _finite_float(f.get("s21_min_db")),
            "params": f["params"],
        }
        for f in best_raw
    ]

    bad_raw = _filter_card_facets(
        store.query_facets(
            template=tpl,
            band=band or None,
            substrate=substrate or None,
            feasible=False,
            exclude_unverified=not include_unverified,
            real_solver_only=real_solver_only,
            exclude_nda=True,
            limit=max(20, max_ap * 4),
        ),
        allow_fake=allow_fake,
        real_solver_only=real_solver_only,
        include_unverified=include_unverified,
        nda_blocked=nda_blocked,
    )[:max_ap]
    anti_patterns = [
        {
            "asset_id": f["asset_id"],
            "kind": f["kind"],
            "run_id": f["run_id"],
            "band": f["band"],
            "substrate": f["substrate"],
            "verdict": f["status"],
            "cost": _finite_float(f.get("cost")),
            "s11_max_db": _finite_float(f.get("s11_max_db")),
            "s21_min_db": _finite_float(f.get("s21_min_db")),
            "params": f["params"],
        }
        for f in bad_raw
    ]

    rules = _matching_rules(store, tpl, limit=8, nda_blocked=nda_blocked)
    sensitivities = _top_sensitivities(store, tpl, limit=8, nda_blocked=nda_blocked)
    notes_raw = [
        n
        for n in store.list_notes(status="approved", scope_template=tpl, limit=10 + len(blocked_notes))
        if str(n.get("note_id") or "") not in blocked_notes
        and not any(str(ev.get("asset_id") or "") in nda_blocked for ev in (n.get("evidence") or ()))
    ][:10]
    notes = [
        {
            "note_id": n["note_id"],
            "scope_band": n["scope_band"],
            "claim": n["claim"],
            "evidence_count": len(n.get("evidence", ())),
            "evidence_missing": n.get("evidence_missing", []),
        }
        for n in notes_raw
    ]

    run_ids: list[str] = []
    for f in best_raw:
        rid = str(f.get("run_id") or "")
        if rid and rid not in run_ids:
            run_ids.append(rid)
    if len(run_ids) < 3:
        extra_runs = _filter_card_facets(
            store.query_facets(
                kinds=("design_run",),
                template=tpl,
                band=band or None,
                substrate=substrate or None,
                exclude_unverified=not include_unverified,
                real_solver_only=real_solver_only,
                exclude_nda=True,
                limit=10,
            ),
            allow_fake=allow_fake,
            real_solver_only=real_solver_only,
            include_unverified=include_unverified,
            nda_blocked=nda_blocked,
        )
        for f in extra_runs:
            rid = str(f.get("run_id") or "")
            if rid and rid not in run_ids:
                run_ids.append(rid)
    trajectories = _tuning_trajectories(
        store,
        run_ids,
        max_runs=3,
        allow_fake=allow_fake,
        real_solver_only=real_solver_only,
        include_unverified=include_unverified,
        nda_blocked=nda_blocked,
    )
    if len(trajectories) < 3:
        clauses = ["kind = 'eval_point'", "template = ?", "run_id != ''", "cost IS NOT NULL"]
        params: list[Any] = [tpl]
        if not include_unverified:
            clauses.append("(contract_verified IS NULL OR contract_verified != 0)")
        if real_solver_only:
            clauses.append("real_solver = 1")
        elif not allow_fake:
            clauses.append("(fidelity_tier IS NULL OR lower(trim(fidelity_tier)) != 'fake')")
            clauses.append("(solver IS NULL OR lower(trim(solver)) != 'fake')")
        if band:
            clauses.append("band = ?")
            params.append(band)
        if substrate:
            clauses.append("substrate = ?")
            params.append(substrate)
        where_sql = " AND ".join(clauses)
        extra_pt_runs: list[str] = []
        for r in store.conn.execute(
            f"SELECT asset_id, run_id, cost FROM design_facets WHERE {where_sql}",
            params,
        ).fetchall():
            if str(r["asset_id"] or "") in nda_blocked:
                continue
            rid = str(r["run_id"] or "")
            if rid and rid not in run_ids and rid not in extra_pt_runs:
                extra_pt_runs.append(rid)
            if len(extra_pt_runs) >= 6:
                break
        if extra_pt_runs:
            trajectories.extend(
                _tuning_trajectories(
                    store,
                    extra_pt_runs,
                    max_runs=3 - len(trajectories),
                    allow_fake=allow_fake,
                    real_solver_only=real_solver_only,
                    include_unverified=include_unverified,
                    nda_blocked=nda_blocked,
                )
            )

    citations: list[dict[str, str]] = []
    seen_cite: set[str] = set()
    tpl_cf = " ".join(tpl.split()).casefold()

    def _safe_quote(asset: dict[str, Any] | None, preferred: str | None = None) -> str:
        if asset is None:
            return ""
        quote = _pick_quote(asset, preferred)
        if quote and " ".join(quote.split()).casefold() != tpl_cf:
            return quote
        for line in (asset.get("text") or "").splitlines():
            stripped = line.strip()[:160].rstrip()
            if len(stripped) >= 4 and " ".join(stripped.split()).casefold() != tpl_cf:
                return stripped
        fields = asset.get("fields") or {}
        for key in ("description", "formula", "target_quantity", "cost", "run_id", "id", "method"):
            val = fields.get(key)
            if val is not None and val != "":
                cand = f"{key}: {val}"
                if " ".join(cand.split()).casefold() != tpl_cf:
                    return cand
        return quote

    def cite(asset_id: str, role: str, kind: str = "", label: str = "", preferred: str | None = None) -> None:
        if not asset_id or asset_id in seen_cite or asset_id in nda_blocked:
            return
        seen_cite.add(asset_id)
        asset = store.get_asset(asset_id)
        citations.append({
            "asset_id": asset_id,
            "role": role,
            "kind": kind,
            "label": label,
            "quote": _safe_quote(asset, preferred),
        })

    for item in best_examples:
        pref = f"cost: {item['cost']}" if item.get("cost") is not None else None
        cite(item["asset_id"], "best_example", item["kind"], item["run_id"] or item["asset_id"], pref)
    for item in anti_patterns:
        pref = f"cost: {item['cost']}" if item.get("cost") is not None else None
        cite(item["asset_id"], "anti_pattern", item["kind"], item["run_id"] or item["asset_id"], pref)
    for item in rules:
        cite(item["asset_id"], "rule", "rule", item["rule_id"] or item["title"], item.get("description"))
    for item in sensitivities:
        pref = item.get("target") or item.get("param")
        cite(item["asset_id"], "sensitivity", "sensitivity_ranking", item["param"], pref)
    for traj in trajectories:
        cite(traj["start_asset_id"], "trajectory_start", "eval_point", traj["run_id"], f"cost: {traj['cost_from']}")
        cite(traj["best_asset_id"], "trajectory_best", "eval_point", traj["run_id"], f"cost: {traj['cost_to']}")

    observed_s11 = [f["s11_max_db"] for f in best_examples if f["s11_max_db"] is not None]
    observed_s21 = [f["s21_min_db"] for f in best_examples if f["s21_min_db"] is not None]
    card: dict[str, Any] = {
        "schema": "dkb.worked_case.v1",
        "spec": {
            "template": tpl,
            "band": band or "",
            "substrate": substrate or "",
            "real_solver_only": real_solver_only,
            "allow_fake": allow_fake,
            "include_unverified": include_unverified,
            "best_observed_s11_max_db": min(observed_s11) if observed_s11 else None,
            "best_observed_s21_min_db": max(observed_s21) if observed_s21 else None,
            "n_best_examples": len(best_examples),
            "n_anti_patterns": len(anti_patterns),
        },
        "best_examples": best_examples,
        "anti_patterns": anti_patterns,
        "rules": rules,
        "sensitivities": sensitivities,
        "tuning_trajectories": trajectories,
        "notes": notes,
        "citations": citations,
        "derived": True,
        "not_a_solver_result": True,
    }
    return _trim_to_budget(card, max_chars)


def distill_run_logs(
    store: Store,
    *,
    template: str | None = None,
    limit: int = 50,
    allow_fake: bool = False,
    include_unverified: bool = False,
) -> dict[str, Any]:
    """Deterministically distill non-NDA recorded run logs into cited lesson candidates.

    Strictly read-only: does NOT mutate SQLite or auto-approve design notes.
    Every distilled candidate carries exact source ``asset_id`` citations and
    ``requires_human_review=True``.
    """
    nda_blocked = nda_asset_ids(store)
    tpl_filter = (template or "").strip()
    max_runs = max(1, int(limit))

    clauses = ["run_id != ''"]
    params: list[Any] = []
    if tpl_filter:
        clauses.append("lower(template) = lower(?)")
        params.append(tpl_filter)
    if not include_unverified:
        clauses.append("(contract_verified IS NULL OR contract_verified != 0)")
    if not allow_fake:
        clauses.append("(fidelity_tier IS NULL OR lower(trim(fidelity_tier)) != 'fake')")
        clauses.append("(solver IS NULL OR lower(trim(solver)) != 'fake')")
    where_sql = " AND ".join(clauses)

    raw_rows = store.conn.execute(
        f"SELECT asset_id, kind, template, run_id, band, substrate, solver, "
        f"fidelity_tier, feasible, cost, s11_max_db, s21_min_db, params_json "
        f"FROM design_facets WHERE {where_sql} "
        f"ORDER BY run_id ASC, rowid ASC",
        params,
    ).fetchall()

    by_run: dict[str, list[dict[str, Any]]] = {}
    for row in raw_rows:
        aid = str(row["asset_id"] or "")
        if aid in nda_blocked:
            continue
        rid = str(row["run_id"] or "").strip()
        if not rid:
            continue
        by_run.setdefault(rid, []).append(dict(row))

    lessons: list[dict[str, Any]] = []
    runs_scanned = 0
    for rid in sorted(by_run):
        if runs_scanned >= max_runs:
            break
        rows = by_run[rid]
        runs_scanned += 1
        tpl = next((str(r.get("template") or "").strip() for r in rows if r.get("template")), "")
        costed = [r for r in rows if _finite_float(r.get("cost")) is not None]
        feasible_rows = [r for r in rows if r.get("feasible") == 1]
        failed_rows = [r for r in rows if r.get("feasible") == 0]

        best_row = min(costed, key=lambda r: float(r["cost"])) if costed else (feasible_rows[0] if feasible_rows else rows[0])
        cited_ids = sorted({str(r["asset_id"]) for r in rows[:20]})
        cost_vals = [float(r["cost"]) for r in costed]
        summary_parts = [f"run={rid}", f"points={len(rows)}"]
        if tpl:
            summary_parts.append(f"template={tpl}")
        if feasible_rows:
            summary_parts.append(f"feasible={len(feasible_rows)}")
        if failed_rows:
            summary_parts.append(f"failed={len(failed_rows)}")
        if cost_vals:
            summary_parts.append(
                f"cost_min={round(min(cost_vals), 6)} cost_median={round(float(statistics.median(cost_vals)), 6)}"
            )

        param_deltas: dict[str, dict[str, float]] = {}
        if len(costed) >= 2:
            p0 = _parse_json(costed[0].get("params_json"), {})
            pb = _parse_json(best_row.get("params_json"), {})
            for pk in sorted(set(p0) & set(pb)):
                v0 = _finite_float(p0[pk])
                v1 = _finite_float(pb[pk])
                if v0 is not None and v1 is not None and abs(v1 - v0) > 1e-12:
                    param_deltas[pk] = {
                        "from": round(v0, 6),
                        "to": round(v1, 6),
                        "delta": round(v1 - v0, 6),
                    }

        best_cost_val = _finite_float(best_row.get("cost"))
        lessons.append({
            "run_id": rid,
            "template": tpl,
            "n_points": len(rows),
            "n_feasible": len(feasible_rows),
            "n_failed": len(failed_rows),
            "best_asset_id": str(best_row["asset_id"]),
            "best_cost": best_cost_val,
            "cost_median": round(float(statistics.median(cost_vals)), 6) if cost_vals else None,
            "param_deltas": param_deltas,
            "candidate_claim": "; ".join(summary_parts),
            "evidence_asset_ids": cited_ids,
            "status": "candidate",
            "requires_human_review": True,
            "derived": True,
            "not_a_solver_result": True,
        })

    return {
        "schema": "dkb.run_log_distillation.v1",
        "template": tpl_filter,
        "runs_scanned": runs_scanned,
        "n_lessons": len(lessons),
        "lessons": lessons,
        "allow_fake": bool(allow_fake),
        "include_unverified": bool(include_unverified),
        "derived": True,
        "not_a_solver_result": True,
        "requires_human_review": True,
    }


class WorkedCaseAnalyzer:
    """AnalyzerPlugin wrapper for kickoff cards and offline run-log distillation."""

    id = "worked_case"
    version = "1"
    optional: tuple[str, ...] = ()
    summary = "Structured kickoff card builder and deterministic offline run-log distillation."

    def run(self, store: Store, **kwargs: Any) -> dict[str, Any]:
        def _req_int(key: str, default: int) -> int:
            raw = kwargs.get(key, default)
            if isinstance(raw, bool):
                raise ValueError(f"{key} must be an integer, not bool")
            return int(raw)

        mode = str(kwargs.get("mode") or "card").strip().lower()
        if mode == "distill":
            return distill_run_logs(
                store,
                template=kwargs.get("template"),
                limit=_req_int("limit", 50),
                allow_fake=bool(kwargs.get("allow_fake", False)),
                include_unverified=bool(kwargs.get("include_unverified", False)),
            )
        if mode != "card":
            raise ValueError(f"unsupported worked_case mode {mode!r}; expected 'card' or 'distill'")
        template = str(kwargs.get("template") or "").strip()
        if not template:
            raise ValueError("worked_case mode='card' requires 'template'")
        return build_worked_case(
            store,
            template,
            band=kwargs.get("band"),
            substrate=kwargs.get("substrate"),
            real_solver_only=bool(kwargs.get("real_solver_only", False)),
            allow_fake=bool(kwargs.get("allow_fake", False)),
            include_unverified=bool(kwargs.get("include_unverified", False)),
            max_examples=_req_int("max_examples", 5),
            max_anti_patterns=_req_int("max_anti_patterns", 4),
            max_chars=_req_int("max_chars", 12_000),
        )


worked_case_analyzer = WorkedCaseAnalyzer()

__all__ = [
    "WorkedCaseAnalyzer",
    "build_worked_case",
    "distill_run_logs",
    "worked_case_analyzer",
]
