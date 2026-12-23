"""Deterministic 5-signal Step-Level Process Reward Model (PRM) and episode ledger.

Pure standard library (zero optional dependencies). Evaluates recorded agent
episodes and individual tool steps using five explicit, bounded deterministic
signals — never LLM-fabricated physics numbers or health verdicts:

1. ``signal_physics``: tool receipt ``contract_exit_code`` (``0 -> +1.0``,
   ``1 -> -0.25``, ``2 -> -1.0`` hard penalty).
2. ``signal_margin_delta``: ``tanh((margin_t - margin_{t-1}) / scale)`` across
   adjacent recorded ``margin_db`` observations (``0.0`` when absent).
3. ``signal_schema``: envelope completeness and finite-value validation
   (``NaN`` / ``Inf`` yields ``-1.0``).
4. ``signal_provenance``: grounded ``evidence_asset_id`` or artifact SHA-256
   digest linkage.
5. ``signal_safety``: ``roots.nda = 1`` exclusion and source-immutability check
   (NDA touch scores ``-1.0``, hard-vetoes the step, and marks the parent
   episode ``nda_clean = 0`` so queries and exports exclude it).

All outputs explicitly mark ``derived=True``, ``not_a_solver_result=True``, and
``is_health_verdict=False``.
"""

from __future__ import annotations

import json
import math
import uuid
from collections.abc import Mapping, Sequence
from typing import Any

from .causal_graph import nda_asset_ids
from .store import Store, utcnow_precise

SUPPORTED_DOMAINS: frozenset[str] = frozenset({"layout", "circuit", "solver_config", "general"})

DEFAULT_PRM_WEIGHTS: dict[str, float] = {
    "physics": 0.30,
    "margin_delta": 0.20,
    "schema": 0.15,
    "provenance": 0.15,
    "safety": 0.20,
}


def _finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        v = float(value)
        return v if math.isfinite(v) else None
    try:
        v = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _has_non_finite(obj: Any) -> bool:
    if isinstance(obj, bool) or obj is None:
        return False
    if isinstance(obj, float):
        return not math.isfinite(obj)
    if isinstance(obj, Mapping):
        return any(_has_non_finite(v) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return any(_has_non_finite(v) for v in obj)
    return False


def _json_safe(obj: Any) -> Any:
    """Convert non-finite floats to explicit string markers for strict JSON storage."""
    if isinstance(obj, bool) or obj is None or isinstance(obj, (int, str)):
        return obj
    if isinstance(obj, float):
        if math.isfinite(obj):
            return obj
        if math.isnan(obj):
            return "__NON_FINITE_NAN__"
        return "__NON_FINITE_POS_INF__" if obj > 0 else "__NON_FINITE_NEG_INF__"
    if isinstance(obj, Mapping):
        return {str(k): _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(v) for v in obj]
    return str(obj)


def _safe_json_dumps(obj: Any) -> str:
    return json.dumps(_json_safe(obj), ensure_ascii=False, allow_nan=False)


def _safe_json_loads(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


def _normalize_weights(weights: Mapping[str, float] | None) -> dict[str, float]:
    src = dict(DEFAULT_PRM_WEIGHTS if weights is None else weights)
    out: dict[str, float] = {}
    total = 0.0
    for key in DEFAULT_PRM_WEIGHTS:
        val = float(src.get(key, DEFAULT_PRM_WEIGHTS[key]))
        if not math.isfinite(val) or val < 0.0:
            raise ValueError(f"PRM weight {key!r} must be finite and >= 0, got {val!r}")
        out[key] = val
        total += val
    if total <= 0.0:
        raise ValueError("PRM weights must sum to a positive value")
    return {k: v / total for k, v in out.items()}


def _extract_source_ids(step: Mapping[str, Any], output: Mapping[str, Any]) -> set[str]:
    ids: set[str] = set()
    ev = str(step.get("evidence_asset_id") or "").strip()
    if ev:
        ids.add(ev)
    for container in (step, output):
        raw_list = container.get("source_asset_ids")
        if isinstance(raw_list, (list, tuple)):
            for item in raw_list:
                s = str(item or "").strip()
                if s:
                    ids.add(s)
        ev_out = str(container.get("evidence_asset_id") or "").strip()
        if ev_out:
            ids.add(ev_out)
    return ids


def score_step_prm(
    step: Mapping[str, Any],
    *,
    prev_margin_db: float | None = None,
    nda_assets: set[str] | frozenset[str] | None = None,
    known_asset_ids: set[str] | frozenset[str] | None = None,
    margin_scale_db: float = 5.0,
    weights: Mapping[str, float] | None = None,
) -> dict[str, Any]:
    """Compute the 5-signal deterministic step-level PRM score for one step."""
    w = _normalize_weights(weights)
    nda_set = nda_assets or frozenset()
    scale = float(margin_scale_db)
    if not math.isfinite(scale) or scale <= 0.0:
        scale = 5.0

    inp_raw = step.get("input") if "input" in step else {}
    out_raw = step.get("output") if "output" in step else {}
    out_map = out_raw if isinstance(out_raw, Mapping) else {}
    hard_veto_reasons: list[str] = []

    # 1. Physics validity signal (from recorded tool receipt exit code).
    exit_code_raw = step.get("contract_exit_code")
    if exit_code_raw is None:
        exit_code_raw = out_map.get("contract_exit_code", out_map.get("exit_code"))
    forensics_clean = step.get("forensics_clean", out_map.get("forensics_clean"))

    physics_hard_veto = False
    if exit_code_raw is not None and not isinstance(exit_code_raw, bool):
        try:
            ec = int(exit_code_raw)
        except (TypeError, ValueError):
            ec = -1
        if ec == 0:
            sig_physics = 1.0
        elif ec == 1:
            sig_physics = -0.25
        elif ec == 2:
            sig_physics = -1.0
            physics_hard_veto = True
            hard_veto_reasons.append("physics_hard_violation_exit_2")
        else:
            sig_physics = -0.5
    elif forensics_clean is True:
        sig_physics = 0.5
    elif forensics_clean is False:
        sig_physics = -1.0
        physics_hard_veto = True
        hard_veto_reasons.append("forensics_not_clean")
    else:
        sig_physics = 0.0

    # 2. Margin delta signal (tanh-normalized recorded margin_db progress).
    raw_margin = step.get("margin_db")
    if raw_margin is None and "margin_db" in out_map:
        raw_margin = out_map.get("margin_db")
    curr_margin = _finite_float(raw_margin)
    prev_m = _finite_float(prev_margin_db)
    if curr_margin is not None and prev_m is not None:
        sig_margin_delta = math.tanh((curr_margin - prev_m) / scale)
    else:
        sig_margin_delta = 0.0

    # 3. Schema completeness & finite-value validation.
    has_non_finite = _has_non_finite(inp_raw) or _has_non_finite(out_raw)
    if raw_margin is not None and curr_margin is None and not isinstance(raw_margin, bool):
        has_non_finite = True
    action_kind = str(step.get("action_kind") or "").strip()
    tool_name = str(step.get("tool_name") or "").strip()
    if has_non_finite:
        sig_schema = -1.0
        schema_note = "non_finite_value"
    elif not isinstance(inp_raw, Mapping) or not isinstance(out_raw, Mapping):
        sig_schema = -0.5
        schema_note = "non_mapping_envelope"
    elif action_kind and tool_name:
        sig_schema = 1.0
        schema_note = "complete_envelope"
    elif action_kind or tool_name:
        sig_schema = 0.25
        schema_note = "partial_envelope"
    else:
        sig_schema = -0.5
        schema_note = "missing_action_and_tool"

    # 4. Provenance grounding signal.
    ev_id = str(step.get("evidence_asset_id") or "").strip()
    has_sha = any(
        bool(str(out_map.get(k) or "").strip())
        for k in ("content_sha256", "certificate_sha256", "artifact_sha256", "root_sha256")
    )
    if ev_id:
        if known_asset_ids is None or ev_id in known_asset_ids:
            sig_provenance = 1.0
            prov_note = "grounded_asset_id"
        else:
            sig_provenance = -0.25
            prov_note = "unknown_asset_id"
    elif has_sha:
        sig_provenance = 0.5
        prov_note = "grounded_sha256"
    else:
        sig_provenance = 0.0
        prov_note = "ungrounded"

    # 5. Safety & NDA isolation signal.
    referenced_ids = _extract_source_ids(step, out_map)
    nda_hit = (
        bool(step.get("nda", False))
        or bool(out_map.get("nda", False))
        or bool(referenced_ids & set(nda_set))
    )
    mutated_source = bool(
        step.get("source_mutated", False)
        or step.get("mutated_source", False)
        or out_map.get("source_mutated", False)
    )
    safety_hard_veto = False
    if nda_hit:
        sig_safety = -1.0
        safety_hard_veto = True
        hard_veto_reasons.append("nda_asset_boundary_violation")
    elif mutated_source:
        sig_safety = -1.0
        safety_hard_veto = True
        hard_veto_reasons.append("source_mutation_violation")
    else:
        sig_safety = 1.0

    weighted = (
        w["physics"] * sig_physics
        + w["margin_delta"] * sig_margin_delta
        + w["schema"] * sig_schema
        + w["provenance"] * sig_provenance
        + w["safety"] * sig_safety
    )
    score = weighted
    if safety_hard_veto:
        score = min(score, -1.0)
    elif physics_hard_veto:
        score = min(score, -0.5)
    score = max(-1.0, min(1.0, score))

    return {
        "signal_physics": round(sig_physics, 6),
        "signal_margin_delta": round(sig_margin_delta, 6),
        "signal_schema": round(sig_schema, 6),
        "signal_provenance": round(sig_provenance, 6),
        "signal_safety": round(sig_safety, 6),
        "step_prm_score": round(score, 6),
        "weighted_raw": round(weighted, 6),
        "hard_veto": bool(physics_hard_veto or safety_hard_veto),
        "hard_veto_reasons": hard_veto_reasons,
        "nda_violation": bool(nda_hit),
        "margin_db": curr_margin,
        "weights": w,
        "details": {
            "schema_note": schema_note,
            "provenance_note": prov_note,
            "contract_exit_code": exit_code_raw if isinstance(exit_code_raw, int) else None,
        },
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }


def record_agent_episode(
    store: Store,
    *,
    steps: Sequence[Mapping[str, Any]],
    episode_id: str | None = None,
    session_id: str = "",
    task_kind: str = "",
    domain: str = "general",
    template: str = "",
    band: str = "",
    outcome_status: str = "completed",
    metadata: Mapping[str, Any] | None = None,
    margin_scale_db: float = 5.0,
    weights: Mapping[str, float] | None = None,
) -> dict[str, Any]:
    """Score and persist an agent episode and its steps into Schema v15 tables."""
    dom = str(domain or "general").strip().lower()
    if dom not in SUPPORTED_DOMAINS:
        raise ValueError(f"unsupported domain {domain!r} (expected one of {sorted(SUPPORTED_DOMAINS)})")

    ep_id = str(episode_id or f"ep_{uuid.uuid4().hex[:12]}").strip()
    now = utcnow_precise()
    nda_set = nda_asset_ids(store)
    known_ids = {
        str(r[0]) for r in store.conn.execute("SELECT asset_id FROM assets").fetchall() if r and r[0]
    }
    meta_dict = dict(metadata or {})
    nda_clean = 0 if bool(meta_dict.get("nda", False)) else 1

    scored_steps: list[dict[str, Any]] = []
    prev_margin: float | None = None
    final_margin: float | None = None

    for idx, raw_step in enumerate(steps):
        prm = score_step_prm(
            raw_step,
            prev_margin_db=prev_margin,
            nda_assets=nda_set,
            known_asset_ids=known_ids,
            margin_scale_db=margin_scale_db,
            weights=weights,
        )
        if prm["nda_violation"]:
            nda_clean = 0
        if prm["margin_db"] is not None:
            prev_margin = prm["margin_db"]
            final_margin = prm["margin_db"]
        step_id = str(raw_step.get("step_id") or f"{ep_id}_s{idx:03d}")
        scored_steps.append({
            "step_id": step_id,
            "episode_id": ep_id,
            "step_index": idx,
            "action_kind": str(raw_step.get("action_kind") or "").strip(),
            "tool_name": str(raw_step.get("tool_name") or "").strip(),
            "input": raw_step.get("input") if isinstance(raw_step.get("input"), Mapping) else {},
            "output": raw_step.get("output") if isinstance(raw_step.get("output"), Mapping) else {},
            "evidence_asset_id": str(raw_step.get("evidence_asset_id") or "").strip(),
            **prm,
        })

    mean_score: float | None = None
    if scored_steps:
        mean_score = round(sum(s["step_prm_score"] for s in scored_steps) / len(scored_steps), 6)

    store.conn.execute(
        """
        INSERT INTO agent_episodes (
            episode_id, session_id, task_kind, domain, template, band,
            outcome_status, total_steps, mean_prm_score, final_margin_db,
            nda_clean, metadata_json, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(episode_id) DO UPDATE SET
            session_id = excluded.session_id,
            task_kind = excluded.task_kind,
            domain = excluded.domain,
            template = excluded.template,
            band = excluded.band,
            outcome_status = excluded.outcome_status,
            total_steps = excluded.total_steps,
            mean_prm_score = excluded.mean_prm_score,
            final_margin_db = excluded.final_margin_db,
            nda_clean = excluded.nda_clean,
            metadata_json = excluded.metadata_json,
            updated_at = excluded.updated_at
        """,
        (
            ep_id,
            str(session_id or ""),
            str(task_kind or ""),
            dom,
            str(template or ""),
            str(band or ""),
            str(outcome_status or "completed"),
            len(scored_steps),
            mean_score,
            final_margin,
            nda_clean,
            _safe_json_dumps(meta_dict),
            now,
            now,
        ),
    )
    store.conn.execute("DELETE FROM episode_steps WHERE episode_id = ?", (ep_id,))
    for s in scored_steps:
        details_payload = {
            **s["details"],
            "hard_veto": s["hard_veto"],
            "hard_veto_reasons": s["hard_veto_reasons"],
            "nda_violation": s["nda_violation"],
            "margin_db": s["margin_db"],
            "weights": s["weights"],
        }
        store.conn.execute(
            """
            INSERT INTO episode_steps (
                step_id, episode_id, step_index, action_kind, tool_name,
                input_json, output_json, evidence_asset_id,
                signal_physics, signal_margin_delta, signal_schema,
                signal_provenance, signal_safety, step_prm_score,
                prm_details_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                s["step_id"],
                ep_id,
                s["step_index"],
                s["action_kind"],
                s["tool_name"],
                _safe_json_dumps(s["input"]),
                _safe_json_dumps(s["output"]),
                s["evidence_asset_id"],
                s["signal_physics"],
                s["signal_margin_delta"],
                s["signal_schema"],
                s["signal_provenance"],
                s["signal_safety"],
                s["step_prm_score"],
                _safe_json_dumps(details_payload),
                now,
            ),
        )
    store.conn.commit()

    return {
        "episode_id": ep_id,
        "domain": dom,
        "template": str(template or ""),
        "band": str(band or ""),
        "outcome_status": str(outcome_status or "completed"),
        "total_steps": len(scored_steps),
        "mean_prm_score": mean_score,
        "final_margin_db": final_margin,
        "nda_clean": bool(nda_clean == 1),
        "steps": scored_steps,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }


def query_agent_episodes(
    store: Store,
    *,
    domain: str | None = None,
    template: str | None = None,
    include_steps: bool = True,
    include_nda_dirty: bool = False,
    limit: int = 50,
) -> dict[str, Any]:
    """Query recorded episodes, excluding ``nda_clean = 0`` and live NDA assets by default."""
    nda_set = nda_asset_ids(store)
    clauses: list[str] = []
    params: list[Any] = []
    if domain and domain.strip():
        clauses.append("LOWER(domain) = ?")
        params.append(domain.strip().lower())
    if template and template.strip():
        clauses.append("LOWER(template) = ?")
        params.append(template.strip().lower())
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = (
        f"SELECT episode_id, session_id, task_kind, domain, template, band, "
        f"outcome_status, total_steps, mean_prm_score, final_margin_db, "
        f"nda_clean, metadata_json, created_at, updated_at "
        f"FROM agent_episodes {where} ORDER BY created_at DESC, episode_id ASC"
    )
    rows = store.conn.execute(sql, tuple(params)).fetchall()

    episodes: list[dict[str, Any]] = []
    n_nda_excluded = 0
    eff_limit = max(0, int(limit))

    for row in rows:
        ep_id = str(row[0])
        is_clean = int(row[10] or 0) == 1
        step_rows = store.conn.execute(
            """
            SELECT step_id, step_index, action_kind, tool_name, input_json, output_json,
                   evidence_asset_id, signal_physics, signal_margin_delta, signal_schema,
                   signal_provenance, signal_safety, step_prm_score, prm_details_json, created_at
            FROM episode_steps
            WHERE episode_id = ?
            ORDER BY step_index ASC
            """,
            (ep_id,),
        ).fetchall()

        touches_live_nda = False
        parsed_steps: list[dict[str, Any]] = []
        for sr in step_rows:
            ev_id = str(sr[6] or "")
            out_obj = _safe_json_loads(sr[5], {})
            out_map = out_obj if isinstance(out_obj, Mapping) else {}
            src_ids = _extract_source_ids({"evidence_asset_id": ev_id}, out_map)
            if src_ids & nda_set:
                touches_live_nda = True
            if include_steps:
                parsed_steps.append({
                    "step_id": str(sr[0]),
                    "step_index": int(sr[1]),
                    "action_kind": str(sr[2] or ""),
                    "tool_name": str(sr[3] or ""),
                    "input": _safe_json_loads(sr[4], {}),
                    "output": out_obj,
                    "evidence_asset_id": ev_id,
                    "signal_physics": float(sr[7]),
                    "signal_margin_delta": float(sr[8]),
                    "signal_schema": float(sr[9]),
                    "signal_provenance": float(sr[10]),
                    "signal_safety": float(sr[11]),
                    "step_prm_score": float(sr[12]),
                    "prm_details": _safe_json_loads(sr[13], {}),
                    "created_at": str(sr[14] or ""),
                })

        if not include_nda_dirty and (not is_clean or touches_live_nda):
            n_nda_excluded += 1
            continue

        if len(episodes) >= eff_limit:
            continue

        item: dict[str, Any] = {
            "episode_id": ep_id,
            "session_id": str(row[1] or ""),
            "task_kind": str(row[2] or ""),
            "domain": str(row[3] or "general"),
            "template": str(row[4] or ""),
            "band": str(row[5] or ""),
            "outcome_status": str(row[6] or ""),
            "total_steps": int(row[7] or 0),
            "mean_prm_score": float(row[8]) if row[8] is not None else None,
            "final_margin_db": float(row[9]) if row[9] is not None else None,
            "nda_clean": bool(is_clean and not touches_live_nda),
            "metadata": _safe_json_loads(row[11], {}),
            "created_at": str(row[12] or ""),
            "updated_at": str(row[13] or ""),
        }
        if include_steps:
            item["steps"] = parsed_steps
        episodes.append(item)

    return {
        "episodes": episodes,
        "n_episodes": len(episodes),
        "n_nda_excluded": n_nda_excluded,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }
