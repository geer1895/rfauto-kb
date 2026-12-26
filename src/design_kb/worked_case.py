"""Deterministic, token-budgeted Worked-Case Card builder for RF design kickoffs.

Assembles verified precedents, active tuning sensitivities, optimization
trajectories, anti-patterns, rules and approved design notes directly from the
indexed ``design_facets`` table and ``asset_edges`` graph. Every numeric claim
carries its source ``asset_id``; nothing is fabricated.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

from .store import Store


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
    # Match family aliases like "wilkinson" <-> "wilkinson_power_divider" or "branchline" <-> "branchline_coupler".
    if req.startswith(cand + "_") or cand.startswith(req + "_"):
        return True
    return False


def _top_sensitivities(
    store: Store,
    template: str,
    limit: int = 8,
    *,
    nda_blocked: set[str] | None = None,
) -> list[dict[str, Any]]:
    blocked = nda_blocked or set()
    rows = store.conn.execute(
        "SELECT asset_id, title, fields_json FROM assets WHERE kind = 'sensitivity_ranking' "
        "ORDER BY created_at DESC LIMIT 200"
    ).fetchall()
    out: list[dict[str, Any]] = []
    seen_params: set[str] = set()
    for row in rows:
        if str(row["asset_id"]) in blocked:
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
            if not isinstance(item, MappingLike):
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
            if isinstance(score, bool) or not isinstance(score, (int, float)):
                continue
            seen_params.add(pname)
            out.append({
                "param": pname,
                "score": float(score),
                "abs_score": abs(float(score)),
                "method": method,
                "target": target,
                "asset_id": row["asset_id"],
                "title": row["title"],
            })
        if len(out) >= limit * 2:
            break
    out.sort(key=lambda item: item["abs_score"], reverse=True)
    return out[:limit]


MappingLike = dict


def _matching_rules(
    store: Store,
    template: str,
    limit: int = 8,
    *,
    nda_blocked: set[str] | None = None,
) -> list[dict[str, Any]]:
    blocked = nda_blocked or set()
    rows = store.conn.execute(
        "SELECT asset_id, title, fields_json FROM assets WHERE kind = 'rule' LIMIT 200"
    ).fetchall()
    tpl_low = template.strip().lower()
    out: list[dict[str, Any]] = []
    for row in rows:
        if str(row["asset_id"]) in blocked:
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
            "asset_id": row["asset_id"],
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
) -> list[dict[str, Any]]:
    clauses = ["kind = 'eval_point'", "run_id = ?", "cost IS NOT NULL"]
    if not include_unverified:
        clauses.append("(contract_verified IS NULL OR contract_verified != 0)")
    if real_solver_only:
        clauses.append("real_solver = 1")
    elif not allow_fake:
        clauses.append("(fidelity_tier IS NULL OR lower(fidelity_tier) != 'fake')")
    where_sql = " AND ".join(clauses)
    trajectories: list[dict[str, Any]] = []
    for run_id in run_ids:
        if not run_id:
            continue
        rows = store.conn.execute(
            f"SELECT asset_id, cost, s11_max_db, s21_min_db, params_json "
            f"FROM design_facets WHERE {where_sql} "
            f"ORDER BY rowid ASC LIMIT 200",
            (run_id,),
        ).fetchall()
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
            v0, v1 = p_start[key], p_best[key]
            if isinstance(v0, bool) or isinstance(v1, bool):
                continue
            if isinstance(v0, (int, float)) and isinstance(v1, (int, float)):
                if abs(float(v1) - float(v0)) > 1e-12:
                    deltas[key] = {"from": float(v0), "to": float(v1), "delta": float(v1) - float(v0)}
        trajectories.append({
            "run_id": run_id,
            "n_points_sampled": len(rows),
            "start_asset_id": start["asset_id"],
            "best_asset_id": best["asset_id"],
            "cost_from": float(start["cost"]),
            "cost_to": float(best["cost"]),
            "cost_improvement": float(start["cost"]) - float(best["cost"]),
            "s11_max_db_to": best["s11_max_db"],
            "s21_min_db_to": best["s21_min_db"],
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
    for section in ("empirical_jacobian", "tuning_trajectories", "anti_patterns", "rules", "sensitivities", "notes", "best_examples"):
        while len(json.dumps(card, ensure_ascii=False)) > max_chars and card.get(section):
            card[section].pop()
            trimmed = True
    # Recompute citations to only match retained items.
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
    nda_blocked: set[str] | None = None,
) -> list[dict[str, Any]]:
    blocked = nda_blocked or set()
    out: list[dict[str, Any]] = []
    for row in rows:
        if str(row.get("asset_id") or "") in blocked:
            continue
        if not include_unverified and row.get("contract_verified") == 0:
            continue
        tier = str(row.get("fidelity_tier") or "").strip().lower()
        if real_solver_only:
            if row.get("real_solver") != 1:
                continue
        elif not allow_fake and tier == "fake":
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
    """Build a cited, token-budgeted Worked-Case Card for ``template``."""
    from .causal_graph import nda_asset_ids
    from .diagnose import _pick_quote

    nda_blocked = nda_asset_ids(store)
    tpl = template.strip()
    if not tpl:
        raise ValueError("template must not be empty")

    # Fetch passing / best-cost precedents (promotions prioritized, unverified contract audits excluded).
    good_facets = _filter_card_facets(
        store.query_facets(
            template=tpl,
            band=band or None,
            substrate=substrate or None,
            feasible=True,
            exclude_unverified=not include_unverified,
            real_solver_only=real_solver_only,
            limit=max(20, max_examples * 4),
        ),
        allow_fake=allow_fake,
        real_solver_only=real_solver_only,
        include_unverified=include_unverified,
        nda_blocked=nda_blocked,
    )
    if not good_facets:
        # Broaden to any non-failed recorded evaluations with cost/metrics, keeping contract & fake filters.
        good_facets = _filter_card_facets(
            store.query_facets(
                kinds=("verified_design", "design_run", "eval_point", "design_point"),
                template=tpl,
                band=band or None,
                substrate=substrate or None,
                exclude_unverified=not include_unverified,
                real_solver_only=real_solver_only,
                limit=max(20, max_examples * 4),
            ),
            allow_fake=allow_fake,
            real_solver_only=real_solver_only,
            include_unverified=include_unverified,
            nda_blocked=nda_blocked,
        )
        good_facets = [f for f in good_facets if f.get("feasible") != 0]

    promoted = store.promotions()
    good_facets.sort(
        key=lambda f: (
            0 if f["asset_id"] in promoted else 1,
            0 if f.get("real_solver") == 1 else 1,
            0 if f.get("feasible") == 1 else 1,
            0 if f.get("cost") is not None else 1,
            float(f["cost"]) if f.get("cost") is not None else float("inf"),
            f["asset_id"],
        )
    )
    best_raw = good_facets[:max_examples]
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
            "cost": f["cost"],
            "s11_max_db": f["s11_max_db"],
            "s21_min_db": f["s21_min_db"],
            "params": f["params"],
        }
        for f in best_raw
    ]

    # Fetch anti-patterns (explicitly failed/infeasible runs/points).
    bad_raw = _filter_card_facets(
        store.query_facets(
            template=tpl,
            band=band or None,
            substrate=substrate or None,
            feasible=False,
            exclude_unverified=not include_unverified,
            real_solver_only=real_solver_only,
            limit=max(20, max_anti_patterns * 4),
        ),
        allow_fake=allow_fake,
        real_solver_only=real_solver_only,
        include_unverified=include_unverified,
        nda_blocked=nda_blocked,
    )[:max_anti_patterns]
    anti_patterns = [
        {
            "asset_id": f["asset_id"],
            "kind": f["kind"],
            "run_id": f["run_id"],
            "band": f["band"],
            "substrate": f["substrate"],
            "verdict": f["status"],
            "cost": f["cost"],
            "s11_max_db": f["s11_max_db"],
            "s21_min_db": f["s21_min_db"],
            "params": f["params"],
        }
        for f in bad_raw
    ]

    from .causal_graph import nda_note_ids

    blocked_notes = nda_note_ids(store, nda_blocked)
    rules = _matching_rules(store, tpl, limit=8, nda_blocked=nda_blocked)
    sensitivities = _top_sensitivities(store, tpl, limit=8, nda_blocked=nda_blocked)
    notes_raw = [
        n
        for n in store.list_notes(status="approved", scope_template=tpl, limit=10 + len(blocked_notes))
        if str(n.get("note_id") or "") not in blocked_notes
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

    # Pull tuning trajectories from top run_ids.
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
                limit=max(10, 5),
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
    )
    if len(trajectories) < 3:
        # Also pull runs that actually have >=2 costed eval_points for this template.
        clauses = ["kind = 'eval_point'", "template = ?", "run_id != ''", "cost IS NOT NULL"]
        params: list[Any] = [tpl]
        if not include_unverified:
            clauses.append("(contract_verified IS NULL OR contract_verified != 0)")
        if real_solver_only:
            clauses.append("real_solver = 1")
        elif not allow_fake:
            clauses.append("(fidelity_tier IS NULL OR lower(fidelity_tier) != 'fake')")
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
                )
            )

    # Deduplicated citations carrying real verbatim quotes for verification.
    citations: list[dict[str, str]] = []
    seen_cite: set[str] = set()
    tpl_cf = " ".join(tpl.split()).casefold()

    def _safe_quote(asset: dict[str, Any] | None, preferred: str | None = None) -> str:
        if asset is None:
            return ""
        quote = _pick_quote(asset, preferred)
        if quote and " ".join(quote.split()).casefold() != tpl_cf:
            return quote
        # Try non-echoing lines from asset text first, then structured fields, then title.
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
        if not asset_id or asset_id in seen_cite:
            return
        seen_cite.add(asset_id)
        asset = store.get_asset(asset_id)
        entry: dict[str, str] = {
            "asset_id": asset_id,
            "role": role,
            "kind": kind,
            "label": label,
            "quote": _safe_quote(asset, preferred),
        }
        citations.append(entry)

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

    # Best-effort top empirical Jacobian tuning rules (capped at 6 entries).
    empirical_jacobian: list[dict[str, Any]] = []
    try:
        from .jacobian import build_empirical_jacobian

        jac = build_empirical_jacobian(
            store,
            tpl,
            band=band or None,
            substrate=substrate or None,
            real_solver_only=real_solver_only,
            allow_fake=allow_fake,
            include_unverified=include_unverified,
        )
        jac_entries = list(jac.get("entries") or [])
        jac_entries.sort(
            key=lambda e: (
                -float(e.get("sign_consistency") or 0.0),
                -abs(
                    float(e["median_elasticity"])
                    if e.get("median_elasticity") is not None
                    else float(e.get("median_slope") or 0.0)
                ),
                str(e.get("metric") or ""),
                str(e.get("param") or ""),
            )
        )
        empirical_jacobian = jac_entries[:6]
    except Exception:
        empirical_jacobian = []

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
        "empirical_jacobian": empirical_jacobian,
        "notes": notes,
        "citations": citations,
        "derived": True,
        "not_a_solver_result": True,
    }
    return _trim_to_budget(card, max_chars)
