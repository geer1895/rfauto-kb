"""Prompt builders for the 3-arm Agent A/B benchmark.

Arms:
- ``bare``: task description only (no knowledge base context).
- ``raw_docs``: raw document/asset snippets truncated to a character budget.
- ``compact_kb``: compact ``worked_case`` + ``acceleration_plan`` cards with
  explicit ``asset_id`` citations.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Literal

from design_kb.context import context_pack
from design_kb.priors import build_prior_spec
from design_kb.search import SearchQuery, hybrid_search
from design_kb.store import Store

ArmName = Literal["bare", "raw_docs", "compact_kb"]
ARMS: tuple[ArmName, ...] = ("bare", "raw_docs", "compact_kb")

DEFAULT_RAW_BUDGET = 2400
DEFAULT_COMPACT_BUDGET = 2400


@dataclass(frozen=True)
class ABTask:
    """One RF design-assist task evaluated across all three arms."""

    task_id: str
    template: str
    question: str
    band: str = ""
    substrate: str = ""
    required_keywords: tuple[str, ...] = ()
    numeric_ranges: dict[str, tuple[float, float]] = field(default_factory=dict)
    expected_citations: tuple[str, ...] = ()
    forbidden_hallucinations: tuple[str, ...] = ()
    raw_doc_snippets: tuple[str, ...] = ()
    raw_char_budget: int = DEFAULT_RAW_BUDGET
    compact_char_budget: int = DEFAULT_COMPACT_BUDGET


def _truncate(text: str, budget: int) -> tuple[str, bool]:
    limit = max(0, int(budget))
    if len(text) <= limit:
        return text, False
    if limit <= 16:
        return text[:limit], True
    marker = "\n... [truncated]"
    return text[: limit - len(marker)] + marker, True


def _format_task_header(task: ABTask) -> str:
    lines = [
        f"Task ID: {task.task_id}",
        f"Template: {task.template}",
    ]
    if task.band:
        lines.append(f"Band: {task.band}")
    if task.substrate:
        lines.append(f"Substrate: {task.substrate}")
    lines.extend([
        "",
        f"Question: {task.question}",
        "",
        "Instructions: Provide concrete parameter values as `name: value`, include",
        "`[cite: <asset_id>]` for every factual claim drawn from provided context,",
        "and never claim a result is solver-verified unless explicitly cited.",
    ])
    return "\n".join(lines)


def _build_raw_context(task: ABTask, store: Store | None, budget: int) -> tuple[str, dict[str, Any]]:
    chunks: list[str] = []
    sources: list[str] = []
    if task.raw_doc_snippets:
        for idx, snippet in enumerate(task.raw_doc_snippets, start=1):
            chunks.append(f"[doc {idx}]\n{snippet.strip()}")
            sources.append(f"inline:{idx}")
    elif store is not None:
        query_parts = [task.template.replace("_", " "), task.question]
        if task.band:
            query_parts.append(task.band)
        if task.substrate:
            query_parts.append(task.substrate)
        hits, _total = hybrid_search(store, SearchQuery(text=" ".join(query_parts), limit=6), mode="word")
        for hit in hits:
            aid = str(hit.get("asset_id") or "")
            title = str(hit.get("title") or "")
            snippet = str(hit.get("snippet") or "")
            head = f"[{hit.get('kind', 'doc')}] {title} (asset_id: {aid})" if aid else f"[{hit.get('kind', 'doc')}] {title}"
            body = f"{head}\n{snippet}".strip()
            if aid:
                sources.append(aid)
            chunks.append(body)
    joined = "\n\n".join(chunks)
    clipped, truncated = _truncate(joined, budget)
    return clipped, {
        "context_sources": sources,
        "cited_asset_ids": [s for s in sources if not s.startswith("inline:")],
        "truncated": truncated,
        "context_chars": len(clipped),
    }


def _compact_case_payload(pack: dict[str, Any], spec: dict[str, Any], template: str) -> dict[str, Any]:
    """Keep the highest-signal compact fields with explicit source asset ids."""
    examples: list[dict[str, Any]] = []
    citations: list[dict[str, Any]] = []
    seen_cites: set[str] = set()

    def _add_cite(asset_id: Any, role: str) -> None:
        aid = str(asset_id or "").strip()
        if aid and aid not in seen_cites:
            seen_cites.add(aid)
            citations.append({"asset_id": aid, "role": role})

    for item in (pack.get("points") or pack.get("runs") or [])[:3]:
        aid = item.get("asset_id")
        fields = item.get("fields") if isinstance(item.get("fields"), dict) else item
        examples.append({
            "asset_id": aid,
            "cost": fields.get("cost"),
            "s11_max_db": fields.get("s11_max_db"),
            "s21_min_db": fields.get("s21_min_db"),
            "params": fields.get("params"),
            "fidelity": fields.get("fidelity_tier"),
        })
        _add_cite(aid, "example")
    rules: list[dict[str, Any]] = []
    for r in (pack.get("rules") or [])[:3]:
        aid = r.get("asset_id")
        fields = r.get("fields") if isinstance(r.get("fields"), dict) else r
        rules.append({
            "asset_id": aid,
            "rule_id": fields.get("rule_id"),
            "description": fields.get("description") or r.get("title"),
            "formula": fields.get("formula"),
        })
        _add_cite(aid, "rule")
    sensitivities: list[dict[str, Any]] = []
    for s in (pack.get("sensitivities") or [])[:5]:
        aid = s.get("asset_id")
        fields = s.get("fields") if isinstance(s.get("fields"), dict) else s
        sensitivities.append({
            "asset_id": aid,
            "param": fields.get("param") or s.get("title"),
            "score": fields.get("score"),
        })
        _add_cite(aid, "sensitivity")
    for c in (spec.get("citations") or pack.get("citations") or [])[:12]:
        if isinstance(c, dict):
            _add_cite(c.get("asset_id"), str(c.get("role") or "prior_spec"))
    ranges: dict[str, dict[str, float]] = {}
    for name, info in (spec.get("pibo_priors") or spec.get("recommended_bounds") or {}).items():
        if not isinstance(info, dict):
            continue
        low = info.get("low")
        high = info.get("high")
        mean = info.get("mean") if info.get("mean") is not None else info.get("median")
        if low is not None and high is not None:
            ranges[str(name)] = {
                "p10": round(float(low), 4),
                "median": round(float(mean if mean is not None else 0.5 * (float(low) + float(high))), 4),
                "p90": round(float(high), 4),
            }
    return {
        "template": spec.get("template_family") or template,
        "derived": True,
        "not_a_solver_result": True,
        "best_examples": examples,
        "parameter_ranges": ranges,
        "dimension_hints": [],
        "rules": rules,
        "sensitivities": sensitivities,
        "caution_zones": list((spec.get("warnings") or [])[:2]),
        "citations": citations[:12],
    }


def _build_compact_context(task: ABTask, store: Store | None, budget: int) -> tuple[str, dict[str, Any]]:
    if store is None:
        return "", {
            "context_sources": [],
            "cited_asset_ids": [],
            "truncated": False,
            "context_chars": 0,
        }
    query_parts = [task.template.replace("_", " ")]
    if task.band:
        query_parts.append(task.band)
    if task.substrate:
        query_parts.append(task.substrate)
    if task.question:
        query_parts.append(task.question)
    pack = context_pack(store, " ".join(query_parts))
    spec = build_prior_spec(
        store,
        task.template,
        substrate=task.substrate or None,
    )
    compact = _compact_case_payload(pack, spec, task.template)
    text = json.dumps(compact, ensure_ascii=False, indent=1)
    # Trim body fields progressively before ever truncating citations.
    trimmed_body = False
    if len(text) > budget:
        for key in ("caution_zones", "sensitivities", "best_examples", "rules", "dimension_hints"):
            while compact.get(key) and len(text) > budget:
                compact[key].pop()
                trimmed_body = True
                text = json.dumps(compact, ensure_ascii=False, indent=1)
        if len(text) > budget and isinstance(compact.get("parameter_ranges"), dict):
            for pname in list(compact["parameter_ranges"].keys())[::-1]:
                if len(text) <= budget:
                    break
                compact["parameter_ranges"].pop(pname, None)
                trimmed_body = True
                text = json.dumps(compact, ensure_ascii=False, indent=1)
    clipped, hard_truncated = _truncate(text, budget)
    truncated = trimmed_body or hard_truncated
    cited_ids = sorted({
        str(c["asset_id"])
        for c in compact["citations"]
        if c.get("asset_id") and str(c["asset_id"]) in clipped
    })
    return clipped, {
        "context_sources": [f"context_pack:{task.template}", f"prior_spec:{task.template}"],
        "cited_asset_ids": cited_ids,
        "truncated": truncated,
        "context_chars": len(clipped),
    }


def build_arm_prompt(
    task: ABTask,
    arm: ArmName,
    *,
    store: Store | None = None,
    raw_char_budget: int | None = None,
    compact_char_budget: int | None = None,
) -> tuple[str, dict[str, Any]]:
    """Build ``(prompt_text, metadata)`` for one ``(task, arm)`` pair."""
    if arm not in ARMS:
        raise ValueError(f"unknown arm {arm!r}; expected one of {ARMS}")
    header = _format_task_header(task)
    if arm == "bare":
        return header, {
            "arm": arm,
            "prompt_chars": len(header),
            "context_chars": 0,
            "context_sources": [],
            "cited_asset_ids": [],
            "truncated": False,
        }
    if arm == "raw_docs":
        budget = task.raw_char_budget if raw_char_budget is None else raw_char_budget
        ctx, meta = _build_raw_context(task, store, budget)
        prompt = f"{header}\n\n--- RAW DOCUMENTS ---\n{ctx}" if ctx else header
        return prompt, {"arm": arm, "prompt_chars": len(prompt), **meta}

    budget = task.compact_char_budget if compact_char_budget is None else compact_char_budget
    ctx, meta = _build_compact_context(task, store, budget)
    prompt = f"{header}\n\n--- COMPACT KB CARD ---\n{ctx}" if ctx else header
    return prompt, {"arm": arm, "prompt_chars": len(prompt), **meta}
