"""Deterministic RF co-occurrence hypergraph and counterfactual impact analysis.

Projects stored ``design_facets`` (``design_run``, ``eval_point``,
``verified_design``, ``s_param``), ``triggered_rule`` graph edges, and
applicable ``design_notes`` into grouped ``hyperedges`` rows keyed by
``(template, substrate, band_bucket, solver, fidelity_tier, verdict,
failure_cluster)``.

Counterfactual comparisons aggregate existing hyperedge cohorts without running
any EM solver. All outputs carry ``derived=True``, ``not_a_solver_result=True``,
``derived_method``, and traceable ``asset_id`` citations.
"""

from __future__ import annotations

import json
import math
import statistics
from collections import Counter
from typing import Any

from .fidelity_bias import TRACKED_METRICS, _finite_float, _load_f_res_map, _normalize_tier
from .ids import short_id
from .memory import _bands_overlap, _enrich_confidence, _normalize_tpl, _parse_band, _scope_matches
from .store import Store, _chunks

SCHEMA = "dkb.hypergraph.v1"
DERIVED_METHOD = "deterministic_rf_hypergraph_v1"

HYPERGRAPH_KINDS: tuple[str, ...] = ("design_run", "eval_point", "verified_design", "s_param")
_MAX_HYPEREDGE_ASSETS = 200
_MAX_CITATIONS = 50

_PASS_VERDICTS = frozenset({"PASS", "FEASIBLE", "OK"})
_FAIL_VERDICTS = frozenset({"FAIL", "INFEASIBLE", "REJECT", "REJECTED"})


def _band_bucket(
    f_min_ghz: float | None,
    f_max_ghz: float | None,
    band_str: str | None = "",
) -> str:
    """Format a concise deterministic frequency band bucket label."""
    lo = _finite_float(f_min_ghz)
    hi = _finite_float(f_max_ghz)
    if lo is not None and hi is not None:
        a, b = (lo, hi) if lo <= hi else (hi, lo)
        if abs(b - a) < 1e-6:
            return f"{a:g}GHz"
        return f"{a:g}-{b:g}GHz"
    if lo is not None:
        return f"{lo:g}GHz"
    if hi is not None:
        return f"{hi:g}GHz"
    cleaned = str(band_str or "").strip()
    if not cleaned:
        return "unknown"
    parsed = _parse_band(cleaned)
    if parsed is not None:
        a, b = parsed
        if abs(b - a) < 1e-6:
            return f"{a:g}GHz"
        return f"{a:g}-{b:g}GHz"
    return cleaned


def _template_matches(candidate: str, wanted_raw: str) -> bool:
    """Family-style match for non-empty templates (empty never matches a non-empty filter)."""
    wanted = _normalize_tpl(wanted_raw)
    if not wanted:
        return True
    norm = _normalize_tpl(candidate)
    if not norm:
        return False
    if norm == wanted:
        return True
    return len(norm) >= 3 and len(wanted) >= 3 and (norm.startswith(wanted) or wanted.startswith(norm))


def _extract_verdict(facet: dict[str, Any], fields: dict[str, Any]) -> str:
    raw = fields.get("verdict")
    if not raw:
        vrec = fields.get("verdict_record")
        if isinstance(vrec, dict):
            raw = vrec.get("verdict") or vrec.get("status")
        elif isinstance(vrec, str):
            raw = vrec
    if not raw and facet.get("kind") == "verified_design":
        entry = fields.get("entry")
        if isinstance(entry, dict):
            raw = entry.get("verdict") or entry.get("status")
    text = str(raw or "").strip()
    if text:
        return text.upper() if text.upper() in (_PASS_VERDICTS | _FAIL_VERDICTS) else text
    feasible = facet.get("feasible")
    if feasible == 1:
        return "PASS"
    if feasible == 0:
        return "FAIL"
    status = str(facet.get("status") or "").strip()
    if status:
        return status.upper() if status.upper() in (_PASS_VERDICTS | _FAIL_VERDICTS) else status
    return "UNKNOWN"


def _extract_failure_cluster(facet: dict[str, Any], fields: dict[str, Any], verdict: str) -> str:
    """Read the recorded failure cluster label without inventing a health verdict."""
    for key in ("failure_cluster", "failure_mode"):
        val = fields.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    for sub_key in ("diagnosis", "verdict_record", "entry"):
        sub = fields.get(sub_key)
        if isinstance(sub, dict):
            for key in ("failure_cluster", "failure_mode", "cluster"):
                val = sub.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
    status = str(facet.get("status") or "").strip()
    if status and status.upper() not in (_PASS_VERDICTS | _FAIL_VERDICTS):
        return status
    v_up = verdict.upper()
    if v_up in _PASS_VERDICTS or facet.get("feasible") == 1:
        return "none"
    if v_up in _FAIL_VERDICTS or facet.get("feasible") == 0:
        return "infeasible"
    return "none"


def _load_fields_map(store: Store, asset_ids: list[str]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for chunk in _chunks(asset_ids, 400):
        marks = ",".join("?" * len(chunk))
        for aid, raw in store.conn.execute(
            f"SELECT asset_id, fields_json FROM assets WHERE asset_id IN ({marks})",
            chunk,
        ):
            try:
                parsed = json.loads(raw or "{}")
            except (TypeError, ValueError):
                parsed = {}
            out[str(aid)] = parsed if isinstance(parsed, dict) else {}
    return out


def _load_triggered_rules(store: Store, asset_ids: list[str]) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for chunk in _chunks(asset_ids, 400):
        marks = ",".join("?" * len(chunk))
        for src_id, dst_id in store.conn.execute(
            f"SELECT src_id, dst_id FROM asset_edges "
            f"WHERE rel = 'triggered_rule' AND src_id IN ({marks})",
            chunk,
        ):
            out.setdefault(str(src_id), set()).add(str(dst_id))
    return out


def _load_notes(store: Store) -> list[dict[str, Any]]:
    notes: list[dict[str, Any]] = []
    for raw in store.list_notes(retired=True, limit=100_000):
        note = _enrich_confidence(raw)
        notes.append({
            "note_id": str(note["note_id"]),
            "scope_template": str(note.get("scope_template") or ""),
            "scope_band": str(note.get("scope_band") or ""),
            "scope_band_range": _parse_band(str(note.get("scope_band") or "")),
            "confidence_state": str(note.get("confidence_state") or "active"),
            "status": str(note.get("status") or ""),
            "claim": str(note.get("claim") or ""),
        })
    return notes


def _matching_notes(
    notes: list[dict[str, Any]],
    template: str,
    band_range: tuple[float, float] | None,
) -> list[dict[str, Any]]:
    wanted = _normalize_tpl(template)
    matched: list[dict[str, Any]] = []
    for note in notes:
        if note["confidence_state"] == "superseded":
            continue
        scope_tpl = note["scope_template"]
        if scope_tpl:
            if not wanted or not _scope_matches(scope_tpl, wanted):
                continue
        note_band = note["scope_band_range"]
        if note_band is not None and band_range is not None and not _bands_overlap(note_band, band_range):
            continue
        matched.append({
            "note_id": note["note_id"],
            "confidence_state": note["confidence_state"],
            "status": note["status"],
            "scope_template": scope_tpl,
            "scope_band": note["scope_band"],
            "claim": note["claim"],
        })
    return matched


def _facet_band_range(facet: dict[str, Any], band_bucket: str) -> tuple[float, float] | None:
    lo = _finite_float(facet.get("f_min_ghz"))
    hi = _finite_float(facet.get("f_max_ghz"))
    if lo is not None and hi is not None:
        return (lo, hi) if lo <= hi else (hi, lo)
    if lo is not None:
        return (lo, lo)
    if hi is not None:
        return (hi, hi)
    return _parse_band(band_bucket)


def rebuild_hypergraph(store: Store) -> dict[str, int]:
    """Clear and deterministically rebuild ``hyperedges`` from stored facets and edges."""
    store.clear_hyperedges()
    marks = ",".join("?" * len(HYPERGRAPH_KINDS))
    rows = store.conn.execute(
        f"SELECT * FROM design_facets WHERE kind IN ({marks}) ORDER BY asset_id",
        HYPERGRAPH_KINDS,
    ).fetchall()
    facets = [dict(row) for row in rows]
    if not facets:
        store.commit()
        return {"facets_scanned": 0, "hyperedges": 0}

    asset_ids = [str(f["asset_id"]) for f in facets]
    fields_map = _load_fields_map(store, asset_ids)
    f_res_map = _load_f_res_map(store, asset_ids)
    rules_map = _load_triggered_rules(store, asset_ids)
    notes_list = _load_notes(store)

    groups: dict[tuple[str, str, str, str, str, str, str], dict[str, Any]] = {}
    for facet in facets:
        aid = str(facet["asset_id"])
        fields = fields_map.get(aid, {})
        template = str(facet.get("template") or "").strip()
        substrate = str(facet.get("substrate") or "").strip()
        band_bucket = _band_bucket(
            facet.get("f_min_ghz"),
            facet.get("f_max_ghz"),
            facet.get("band"),
        )
        solver = str(facet.get("solver") or "").strip()
        fidelity_tier = _normalize_tier(
            facet.get("fidelity_tier"),
            solver,
            facet.get("real_solver"),
        )
        verdict = _extract_verdict(facet, fields)
        failure_cluster = _extract_failure_cluster(facet, fields, verdict)
        key = (template, substrate, band_bucket, solver, fidelity_tier, verdict, failure_cluster)

        group = groups.get(key)
        if group is None:
            band_range = _facet_band_range(facet, band_bucket)
            group = {
                "key": key,
                "asset_ids": [],
                "rules": set(),
                "notes": _matching_notes(notes_list, template, band_range),
                "metrics": {m: [] for m in TRACKED_METRICS},
                "count": 0,
            }
            groups[key] = group

        group["count"] += 1
        group["asset_ids"].append(aid)
        if aid in rules_map:
            group["rules"].update(rules_map[aid])

        for m_name, val in (
            ("cost", _finite_float(facet.get("cost"))),
            ("s11_max_db", _finite_float(facet.get("s11_max_db"))),
            ("s21_min_db", _finite_float(facet.get("s21_min_db"))),
            ("f_res_ghz", f_res_map.get(aid)),
        ):
            if val is not None:
                group["metrics"][m_name].append(val)

    for key in sorted(groups):
        group = groups[key]
        template, substrate, band_bucket, solver, fidelity_tier, verdict, failure_cluster = key
        edge_id = short_id(
            "hedge", template, substrate, band_bucket, solver, fidelity_tier, verdict, failure_cluster
        )
        metric_summary: dict[str, Any] = {
            "count": int(group["count"]),
            "derived": True,
            "not_a_solver_result": True,
            "derived_method": DERIVED_METHOD,
        }
        for m_name in TRACKED_METRICS:
            vals = group["metrics"][m_name]
            if vals:
                metric_summary[m_name] = round(float(statistics.median(vals)), 6)

        sorted_assets = sorted(set(group["asset_ids"]))[:_MAX_HYPEREDGE_ASSETS]
        store.upsert_hyperedge({
            "edge_id": edge_id,
            "template": template,
            "substrate": substrate,
            "band_bucket": band_bucket,
            "solver": solver,
            "fidelity_tier": fidelity_tier,
            "verdict": verdict,
            "failure_cluster": failure_cluster,
            "rules": sorted(group["rules"]),
            "notes": group["notes"],
            "asset_ids": sorted_assets,
            "metrics": metric_summary,
        })

    store.commit()
    return {"facets_scanned": len(facets), "hyperedges": len(groups)}


def query_hypergraph(
    store: Store,
    *,
    template: str | None = None,
    substrate: str | None = None,
    band_bucket: str | None = None,
    solver: str | None = None,
    fidelity_tier: str | None = None,
    verdict: str | None = None,
    allow_fake: bool = False,
    limit: int = 100,
) -> dict[str, Any]:
    """Query stored ``hyperedges`` with family-level template matching."""
    norm_tier = _normalize_tier(fidelity_tier, "", None) if fidelity_tier else None
    norm_band = _band_bucket(None, None, band_bucket) if band_bucket else None
    sql_limit = 100_000 if template else max(1, int(limit))
    rows = store.query_hyperedges(
        template=None,
        substrate=substrate,
        band_bucket=norm_band,
        solver=solver,
        fidelity_tier=norm_tier,
        verdict=verdict,
        exclude_fake=not allow_fake,
        limit=sql_limit,
    )
    if template:
        rows = [row for row in rows if _template_matches(str(row.get("template") or ""), template)]
    total = len(rows)
    capped = rows[: max(1, int(limit))]
    return {
        "schema": SCHEMA,
        "derived": True,
        "not_a_solver_result": True,
        "derived_method": DERIVED_METHOD,
        "hyperedges": capped,
        "total": total,
    }


def _weighted_median(pairs: list[tuple[float, int]]) -> float | None:
    if not pairs:
        return None
    ordered = sorted(pairs, key=lambda item: item[0])
    total = sum(max(1, w) for _v, w in ordered)
    target = total / 2.0
    acc = 0.0
    prev_val = ordered[0][0]
    for idx, (val, weight) in enumerate(ordered):
        w = max(1, weight)
        acc += w
        if acc > target:
            return float(val)
        if math.isclose(acc, target) and idx + 1 < len(ordered):
            return 0.5 * (float(val) + float(ordered[idx + 1][0]))
        prev_val = val
    return float(prev_val)


def _matches_cohort(
    edge: dict[str, Any],
    *,
    substrate: str | None = None,
    band: str | None = None,
    solver: str | None = None,
) -> bool:
    if substrate:
        if str(edge.get("substrate") or "").strip().lower() != substrate.strip().lower():
            return False
    if band:
        want_band = _band_bucket(None, None, band).lower()
        got_band = _band_bucket(None, None, str(edge.get("band_bucket") or "")).lower()
        if got_band != want_band:
            return False
    if solver:
        want_solver = solver.strip().lower()
        got_solver = str(edge.get("solver") or "").strip().lower()
        if got_solver != want_solver:
            return False
    return True


def _summarize_cohort(edges: list[dict[str, Any]]) -> tuple[dict[str, Any], set[str], Counter[str], dict[str, dict[str, Any]]]:
    metric_pairs: dict[str, list[tuple[float, int]]] = {m: [] for m in TRACKED_METRICS}
    cluster_counts: Counter[str] = Counter()
    rules: set[str] = set()
    asset_ids: set[str] = set()
    notes_by_id: dict[str, dict[str, Any]] = {}
    total_count = 0

    for edge in edges:
        metrics = edge.get("metrics") if isinstance(edge.get("metrics"), dict) else {}
        count = int(metrics.get("count") or len(edge.get("asset_ids") or []) or 1)
        total_count += count

        for m_name in TRACKED_METRICS:
            val = _finite_float(metrics.get(m_name))
            if val is not None:
                metric_pairs[m_name].append((val, count))

        cluster = str(edge.get("failure_cluster") or "").strip()
        if cluster and cluster.lower() != "none":
            cluster_counts[cluster] += count

        for rule_id in edge.get("rules") or []:
            if rule_id:
                rules.add(str(rule_id))

        for aid in edge.get("asset_ids") or []:
            if aid:
                asset_ids.add(str(aid))

        for note in edge.get("notes") or []:
            if isinstance(note, dict) and note.get("note_id"):
                notes_by_id[str(note["note_id"])] = note

    medians: dict[str, float] = {}
    for m_name in TRACKED_METRICS:
        wmed = _weighted_median(metric_pairs[m_name])
        if wmed is not None:
            medians[m_name] = round(wmed, 6)

    sample_assets = sorted(asset_ids)[:_MAX_CITATIONS]
    summary = {
        "hyperedges": len(edges),
        "count": total_count,
        "metrics": medians,
        "failure_clusters": dict(sorted(cluster_counts.items())),
        "rules": sorted(rules),
        "asset_ids": sample_assets,
    }
    return summary, rules, cluster_counts, notes_by_id


def counterfactual_impact(
    store: Store,
    template: str,
    *,
    from_substrate: str | None = None,
    to_substrate: str | None = None,
    from_band: str | None = None,
    to_band: str | None = None,
    from_solver: str | None = None,
    to_solver: str | None = None,
    allow_fake: bool = False,
) -> dict[str, Any]:
    """Compare cohort ``A`` (``from_*``) against cohort ``B`` (``to_*``) hyperedges."""
    all_rows = query_hypergraph(
        store,
        template=template,
        allow_fake=allow_fake,
        limit=100_000,
    )["hyperedges"]

    edges_a = [
        edge for edge in all_rows
        if _matches_cohort(edge, substrate=from_substrate, band=from_band, solver=from_solver)
    ]
    edges_b = [
        edge for edge in all_rows
        if _matches_cohort(edge, substrate=to_substrate, band=to_band, solver=to_solver)
    ]

    cohort_a, rules_a, clusters_a, notes_a = _summarize_cohort(edges_a)
    cohort_b, rules_b, clusters_b, notes_b = _summarize_cohort(edges_b)

    metric_deltas: dict[str, dict[str, Any]] = {}
    for m_name in TRACKED_METRICS:
        if m_name in cohort_a["metrics"] and m_name in cohort_b["metrics"]:
            va = float(cohort_a["metrics"][m_name])
            vb = float(cohort_b["metrics"][m_name])
            metric_deltas[m_name] = {
                "from": va,
                "to": vb,
                "delta": round(vb - va, 6),
                "derived": True,
                "not_a_solver_result": True,
                "derived_method": DERIVED_METHOD,
            }

    all_clusters = sorted(set(clusters_a) | set(clusters_b))
    failure_cluster_deltas: list[dict[str, Any]] = []
    for cluster in all_clusters:
        ca = int(clusters_a.get(cluster, 0))
        cb = int(clusters_b.get(cluster, 0))
        diff = cb - ca
        direction = "increasing" if diff > 0 else ("decreasing" if diff < 0 else "unchanged")
        failure_cluster_deltas.append({
            "cluster": cluster,
            "count_a": ca,
            "count_b": cb,
            "delta": diff,
            "direction": direction,
            "derived": True,
            "not_a_solver_result": True,
            "derived_method": DERIVED_METHOD,
        })
    failure_cluster_deltas.sort(key=lambda item: (-abs(int(item["delta"])), item["cluster"]))

    contested_notes: list[dict[str, Any]] = []
    validated_notes: list[dict[str, Any]] = []
    all_note_ids = sorted(set(notes_a) | set(notes_b))
    for nid in all_note_ids:
        note = notes_b.get(nid) or notes_a[nid]
        cohorts: list[str] = []
        if nid in notes_a:
            cohorts.append("cohort_a")
        if nid in notes_b:
            cohorts.append("cohort_b")
        entry = {
            "note_id": nid,
            "claim": note.get("claim", ""),
            "confidence_state": note.get("confidence_state", ""),
            "scope_template": note.get("scope_template", ""),
            "scope_band": note.get("scope_band", ""),
            "cohorts": cohorts,
        }
        state = entry["confidence_state"]
        if state == "contested":
            contested_notes.append(entry)
        elif state == "validated":
            validated_notes.append(entry)

    citations_a = list(cohort_a["asset_ids"])
    citations_b = list(cohort_b["asset_ids"])

    return {
        "schema": SCHEMA,
        "derived": True,
        "not_a_solver_result": True,
        "derived_method": DERIVED_METHOD,
        "solver_check_required": True,
        "template": template,
        "allow_fake": bool(allow_fake),
        "filters": {
            "from": {
                "substrate": from_substrate,
                "band": from_band,
                "solver": from_solver,
            },
            "to": {
                "substrate": to_substrate,
                "band": to_band,
                "solver": to_solver,
            },
        },
        "cohort_a": cohort_a,
        "cohort_b": cohort_b,
        "metric_deltas": metric_deltas,
        "failure_cluster_deltas": failure_cluster_deltas,
        "newly_triggered_rules": sorted(rules_b - rules_a),
        "resolved_rules": sorted(rules_a - rules_b),
        "contested_notes": contested_notes,
        "validated_notes": validated_notes,
        "citations": {
            "cohort_a": citations_a,
            "cohort_b": citations_b,
            "all": sorted(set(citations_a) | set(citations_b))[:_MAX_CITATIONS],
        },
    }
