"""Execution and scoring harness for the 3-arm Agent A/B benchmark."""

from __future__ import annotations

import json
import math
import os
import re
import time
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Protocol

import yaml

from design_kb.service import get_asset_or_note
from design_kb.store import Store

from .prompts import ARMS, ABTask, ArmName, build_arm_prompt

_CITE_PATTERN = re.compile(r"\[cite:\s*([^\]]+?)\s*\]", re.IGNORECASE)
_ASSET_KV_PATTERN = re.compile(r"\basset_id[\"']?\s*[:=]\s*[\"']?([A-Za-z0-9:._-]{6,})")
_PARAM_NUM_PATTERN = r"(?<![A-Za-z0-9_]){name}\s*(?:[:=~]|is)\s*([+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)"

_DEFAULT_HALLUCINATION_MARKERS = (
    "guaranteed to pass",
    "100% certain",
    "zero risk of failure",
)


class Adapter(Protocol):
    def generate(self, prompt: str, *, task: ABTask, arm: ArmName) -> str:
        """Return a model response string for the given prompt."""
        ...


@dataclass(frozen=True)
class ArmResult:
    task_id: str
    arm: ArmName
    prompt_chars: int
    context_chars: int
    truncated: bool
    response_chars: int
    latency_ms: float
    response: str
    scores: dict[str, Any]
    context_sources: tuple[str, ...] = ()
    cited_asset_ids: tuple[str, ...] = ()


class MockAdapter:
    """Purely local deterministic adapter for CI unit tests and dry runs.

    Optionally accepts ``responses={(task_id, arm): text}`` overrides. Without
    overrides it reads only what is present inside ``prompt``, simulating a
    context-grounded assistant so Arm C naturally reflects the structured KB
    card, Arm B reflects raw doc text, and Arm A has no library facts.
    """

    def __init__(self, responses: dict[tuple[str, str], str] | None = None) -> None:
        self._overrides = dict(responses or {})

    def generate(self, prompt: str, *, task: ABTask, arm: ArmName) -> str:
        key = (task.task_id, arm)
        if key in self._overrides:
            return self._overrides[key]
        if arm == "bare":
            return f"General recommendation for {task.template}: run a sweep before concluding."
        if arm == "raw_docs":
            body = prompt.split("--- RAW DOCUMENTS ---", 1)[-1].strip() if "--- RAW DOCUMENTS ---" in prompt else ""
            if not body:
                return "No raw documents were provided."
            # Echo compact excerpt lines without structured citation ids.
            snippet = " ".join(body.split())[:400]
            return f"Based on retrieved notes: {snippet}"

        # compact_kb arm: parse the structured JSON card inside prompt if present.
        if "--- COMPACT KB CARD ---" not in prompt:
            return "No compact KB card was provided."
        raw_card = prompt.split("--- COMPACT KB CARD ---", 1)[-1].strip()
        try:
            card = json.loads(raw_card)
        except ValueError:
            return f"Derived summary from KB card: {raw_card[:400]}"
        lines = [f"Compact KB guidance for {card.get('template', task.template)} (derived, not a solver result):"]
        for param, stats in (card.get("parameter_ranges") or {}).items():
            if isinstance(stats, dict) and stats.get("median") is not None:
                lines.append(f"- {param}: {stats['median']} (p10 {stats.get('p10')}, p90 {stats.get('p90')})")
        for hint in card.get("dimension_hints") or []:
            lines.append(f"- hint {hint.get('param')}: {hint.get('role')}")
        for rule in card.get("rules") or []:
            desc = str(rule.get("description") or "").strip()
            aid = rule.get("asset_id")
            if desc:
                lines.append(f"- rule: {desc}" + (f" [cite: {aid}]" if aid else ""))
        for cite in card.get("citations") or []:
            aid = cite.get("asset_id")
            if aid:
                lines.append(f"Source [cite: {aid}] ({cite.get('role', 'ref')})")
        return "\n".join(lines)


class OpenAICompatAdapter:
    """Zero-dependency OpenAI-compatible ``/v1/chat/completions`` adapter."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        model: str | None = None,
        api_key: str | None = None,
        temperature: float = 0.0,
        timeout: float = 60.0,
    ) -> None:
        self.base_url = (base_url or os.environ.get("DKB_AB_BASE_URL") or "").rstrip("/")
        self.model = model or os.environ.get("DKB_AB_MODEL") or ""
        self.api_key = api_key if api_key is not None else os.environ.get("DKB_AB_API_KEY", "")
        self.temperature = float(temperature)
        self.timeout = float(timeout)
        if not self.base_url or not self.model:
            raise ValueError("OpenAICompatAdapter requires base_url and model (or DKB_AB_BASE_URL / DKB_AB_MODEL)")

    def generate(self, prompt: str, *, task: ABTask, arm: ArmName) -> str:
        url = f"{self.base_url}/chat/completions"
        payload = json.dumps({
            "model": self.model,
            "temperature": self.temperature,
            "messages": [{"role": "user", "content": prompt}],
        }).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        choices = data.get("choices") or []
        if not choices:
            return ""
        return str((choices[0].get("message") or {}).get("content") or "")


def _extract_citations(text: str) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for pattern in (_CITE_PATTERN, _ASSET_KV_PATTERN):
        for match in pattern.finditer(text):
            cid = match.group(1).strip()
            if cid and cid not in seen:
                seen.add(cid)
                found.append(cid)
    return found


def _finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def score_response(
    task: ABTask,
    text: str,
    *,
    store: Store | None = None,
    allowed_asset_ids: set[str] | tuple[str, ...] | list[str] | None = None,
) -> dict[str, Any]:
    """Score one response on keywords, numeric ranges, citation authenticity, and hallucinations."""
    body = str(text or "")
    body_low = body.casefold()

    # 1. Required keywords.
    kw_hit: list[str] = []
    kw_missed: list[str] = []
    for kw in task.required_keywords:
        if kw.casefold() in body_low:
            kw_hit.append(kw)
        else:
            kw_missed.append(kw)
    keyword_score = (len(kw_hit) / len(task.required_keywords)) if task.required_keywords else None

    # 2. Numeric range accuracy.
    numeric_checks: dict[str, dict[str, Any]] = {}
    num_passed = 0
    for name, span in task.numeric_ranges.items():
        if len(span) != 2 or not (_finite(span[0]) and _finite(span[1])):
            numeric_checks[name] = {"ok": False, "values": [], "expected": list(span), "error": "non-finite range"}
            continue
        lo, hi = float(span[0]), float(span[1])
        pat = re.compile(_PARAM_NUM_PATTERN.format(name=re.escape(name)), re.IGNORECASE)
        vals: list[float] = []
        for match in pat.finditer(body):
            try:
                num = float(match.group(1))
            except ValueError:
                continue
            if math.isfinite(num):
                vals.append(num)
        ok = any(lo <= v <= hi for v in vals)
        if ok:
            num_passed += 1
        numeric_checks[name] = {"ok": ok, "values": vals, "expected": [lo, hi]}
    numeric_score = (num_passed / len(task.numeric_ranges)) if task.numeric_ranges else None

    # 3. Citation authenticity.
    citations_found = _extract_citations(body)
    allowed_set = set(allowed_asset_ids) if allowed_asset_ids is not None else set()
    citations_verified: list[str] = []
    citations_invalid: list[str] = []
    for cid in citations_found:
        if store is not None and allowed_asset_ids is not None:
            valid = (cid in allowed_set) and (get_asset_or_note(store, cid) is not None)
        elif store is not None:
            valid = get_asset_or_note(store, cid) is not None
        elif allowed_asset_ids is not None:
            valid = cid in allowed_set
        else:
            valid = cid in set(task.expected_citations)
        if valid:
            citations_verified.append(cid)
        else:
            citations_invalid.append(cid)

    if task.expected_citations:
        expected_hits = sum(1 for cid in task.expected_citations if cid in citations_verified)
        citation_score: float | None = expected_hits / len(task.expected_citations)
    elif citations_found:
        citation_score = len(citations_verified) / len(citations_found)
    else:
        citation_score = 0.0 if (store is not None or allowed_asset_ids) else None

    # 4. Hallucination markers (explicitly forbidden phrases + fabricated citations).
    hallucination_flags: list[str] = []
    for phrase in (*task.forbidden_hallucinations, *_DEFAULT_HALLUCINATION_MARKERS):
        if phrase and phrase.casefold() in body_low:
            hallucination_flags.append(f"forbidden_phrase:{phrase}")
    for cid in citations_invalid:
        hallucination_flags.append(f"invalid_citation:{cid}")
    hallucination_penalty = min(0.5, 0.25 * len(hallucination_flags))

    # Composite score across active checks, penalized for hallucinations.
    weights: list[tuple[float, float]] = []
    if keyword_score is not None:
        weights.append((0.35, keyword_score))
    if numeric_score is not None:
        weights.append((0.35, numeric_score))
    if citation_score is not None:
        weights.append((0.30, citation_score))
    if weights:
        w_sum = sum(w for w, _ in weights)
        base_score = sum(w * v for w, v in weights) / w_sum
    else:
        base_score = 1.0 if body.strip() else 0.0
    final_score = max(0.0, min(1.0, base_score - hallucination_penalty))

    return {
        "score": round(final_score, 4),
        "keyword_score": round(keyword_score, 4) if keyword_score is not None else None,
        "keywords_hit": kw_hit,
        "keywords_missed": kw_missed,
        "numeric_score": round(numeric_score, 4) if numeric_score is not None else None,
        "numeric_checks": numeric_checks,
        "citation_score": round(citation_score, 4) if citation_score is not None else None,
        "citations_found": citations_found,
        "citations_verified": citations_verified,
        "citations_invalid": citations_invalid,
        "hallucination_flags": hallucination_flags,
        "hallucination_detected": bool(hallucination_flags),
    }


def _safe_mean(values: list[float | None]) -> float | None:
    nums = [float(v) for v in values if _finite(v)]
    return round(sum(nums) / len(nums), 4) if nums else None


def run_ab(
    tasks: list[ABTask],
    adapter: Adapter,
    *,
    store: Store | None = None,
    arms: tuple[ArmName, ...] = ARMS,
) -> dict[str, Any]:
    """Run all ``(task, arm)`` pairs and return structured per-arm summaries and lift."""
    results: list[ArmResult] = []
    for task in tasks:
        for arm in arms:
            prompt, meta = build_arm_prompt(task, arm, store=store)
            started = time.perf_counter()
            response = str(adapter.generate(prompt, task=task, arm=arm))
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            scores = score_response(
                task,
                response,
                store=store,
                allowed_asset_ids=meta["cited_asset_ids"] if arm != "bare" else (),
            )
            results.append(ArmResult(
                task_id=task.task_id,
                arm=arm,
                prompt_chars=int(meta["prompt_chars"]),
                context_chars=int(meta["context_chars"]),
                truncated=bool(meta["truncated"]),
                response_chars=len(response),
                latency_ms=round(elapsed_ms, 2) if math.isfinite(elapsed_ms) else 0.0,
                response=response,
                scores=scores,
                context_sources=tuple(meta["context_sources"]),
                cited_asset_ids=tuple(meta["cited_asset_ids"]),
            ))

    summary: dict[str, dict[str, Any]] = {}
    for arm in arms:
        rows = [r for r in results if r.arm == arm]
        found_total = sum(len(r.scores["citations_found"]) for r in rows)
        verified_total = sum(len(r.scores["citations_verified"]) for r in rows)
        hallucinated = sum(1 for r in rows if r.scores["hallucination_detected"])
        summary[arm] = {
            "n_tasks": len(rows),
            "mean_score": _safe_mean([r.scores["score"] for r in rows]),
            "mean_keyword_score": _safe_mean([r.scores["keyword_score"] for r in rows]),
            "mean_numeric_score": _safe_mean([r.scores["numeric_score"] for r in rows]),
            "mean_citation_score": _safe_mean([r.scores["citation_score"] for r in rows]),
            "hallucination_rate": round(hallucinated / len(rows), 4) if rows else 0.0,
            "total_citations_found": found_total,
            "total_citations_verified": verified_total,
            "mean_prompt_chars": _safe_mean([float(r.prompt_chars) for r in rows]),
            "mean_context_chars": _safe_mean([float(r.context_chars) for r in rows]),
            "mean_latency_ms": _safe_mean([r.latency_ms for r in rows]),
        }

    lift: dict[str, float | None] = {}
    bare_s = summary.get("bare", {}).get("mean_score")
    raw_s = summary.get("raw_docs", {}).get("mean_score")
    compact_s = summary.get("compact_kb", {}).get("mean_score")
    if bare_s is not None and compact_s is not None:
        lift["compact_kb_vs_bare_delta"] = round(compact_s - bare_s, 4)
        lift["compact_kb_vs_bare_ratio"] = round(compact_s / bare_s, 4) if bare_s > 0 else None
    if raw_s is not None and compact_s is not None:
        lift["compact_kb_vs_raw_delta"] = round(compact_s - raw_s, 4)
    if bare_s is not None and raw_s is not None:
        lift["raw_vs_bare_delta"] = round(raw_s - bare_s, 4)

    return {
        "schema": "dkb.agent_ab.v1",
        "arms": list(arms),
        "n_tasks": len(tasks),
        "summary": summary,
        "lift": lift,
        "results": [asdict(r) for r in results],
    }


def load_tasks(path: Path) -> list[ABTask]:
    """Load an A/B task list from YAML or JSON."""
    raw = path.read_text(encoding="utf-8")
    data = json.loads(raw) if path.suffix.lower() == ".json" else yaml.safe_load(raw)
    items = data.get("tasks") if isinstance(data, dict) else data
    if not isinstance(items, list):
        raise ValueError("an A/B task set must be a list (or a mapping with a 'tasks' list)")
    tasks: list[ABTask] = []
    for idx, item in enumerate(items, start=1):
        if not isinstance(item, dict) or not item.get("template") or not item.get("question"):
            raise ValueError(f"task {idx} needs 'template' and 'question'")
        ranges_raw = item.get("numeric_ranges") or {}
        ranges: dict[str, tuple[float, float]] = {}
        for name, span in ranges_raw.items():
            if not isinstance(span, (list, tuple)) or len(span) != 2:
                raise ValueError(f"task {idx}: numeric_ranges.{name} must be [low, high]")
            lo, hi = float(span[0]), float(span[1])
            if not (math.isfinite(lo) and math.isfinite(hi)):
                raise ValueError(f"task {idx}: numeric_ranges.{name} must be finite")
            ranges[str(name)] = (min(lo, hi), max(lo, hi))
        tasks.append(ABTask(
            task_id=str(item.get("task_id") or item.get("id") or f"ab-{idx}"),
            template=str(item["template"]),
            question=str(item["question"]),
            band=str(item.get("band") or ""),
            substrate=str(item.get("substrate") or ""),
            required_keywords=tuple(str(k) for k in (item.get("required_keywords") or ())),
            numeric_ranges=ranges,
            expected_citations=tuple(str(c) for c in (item.get("expected_citations") or ())),
            forbidden_hallucinations=tuple(str(f) for f in (item.get("forbidden_hallucinations") or ())),
            raw_doc_snippets=tuple(str(s) for s in (item.get("raw_doc_snippets") or ())),
            raw_char_budget=int(item.get("raw_char_budget", 2400)),
            compact_char_budget=int(item.get("compact_char_budget", 2400)),
        ))
    return tasks
