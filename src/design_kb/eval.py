"""Deterministic retrieval evaluation sets and offline report diffing.

    dkb eval --set eval.yaml --k 5 --min-recall 0.9
    dkb eval --diff baseline.json current.json

A case specifies a query and the hit required for it to pass (``expect``).
Optional graded ``relevant`` entries feed nDCG@k, nDCG@10, and MAP.
Out-of-domain queries may set ``unanswerable: true`` to score abstention.
"""

from __future__ import annotations

import math
import time
from importlib import import_module
from pathlib import Path
from typing import Any

import yaml

from .search import SearchQuery, hybrid_search
from .store import Store

_SUMMARY_METRICS = (
    "recall_at_k",
    "mrr",
    "ndcg_at_k",
    "ndcg_at_10",
    "map",
    "unanswerable_abstention_rate",
    "latency_ms_p50",
    "latency_ms_p95",
)


def _finite_num(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _clean_round(value: Any, ndigits: int) -> float | None:
    return round(float(value), ndigits) if _finite_num(value) else None


def _percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil(q * len(ordered)) - 1))
    return ordered[idx]


def _mean(values: Any) -> float | None:
    known = [float(v) for v in values if _finite_num(v)]
    return round(sum(known) / len(known), 4) if known else None


def _importable(name: str) -> bool:
    try:
        import_module(name)
        return True
    except ImportError:
        return False


def load_cases(path: Path) -> list[dict[str, Any]]:
    """Load and validate a YAML list of retrieval evaluation cases."""
    from .config import _coerce_bool
    from .textutil import read_text_auto

    data = yaml.safe_load(read_text_auto(Path(path)))
    if not isinstance(data, list):
        raise ValueError("an evaluation set is a YAML list of cases")
    cases: list[dict[str, Any]] = []
    for number, item in enumerate(data, start=1):
        if not isinstance(item, dict) or not item.get("query"):
            raise ValueError(f"case {number} needs a query and an expect block")
        unanswerable = _coerce_bool(f"case[{number}].unanswerable", item.get("unanswerable", False))
        expect = item.get("expect")
        if unanswerable:
            if expect is not None and not isinstance(expect, dict):
                raise ValueError(f"case {number}: expect must be a mapping when provided")
            expect = expect if isinstance(expect, dict) else {}
        elif not isinstance(expect, dict):
            raise ValueError(f"case {number} needs a query and an expect block")
        relevant = item.get("relevant") or []
        if not isinstance(relevant, list):
            raise ValueError(f"case {number}: relevant must be a list")
        for entry in relevant:
            if not isinstance(entry, dict) or not isinstance(entry.get("expect"), dict):
                raise ValueError(f"case {number}: every relevant entry needs an expect block")
            grade = entry.get("grade", 1)
            if isinstance(grade, bool) or not isinstance(grade, int) or not 1 <= grade <= 3:
                raise ValueError(f"case {number}: a relevant grade is an integer from 1 to 3, not {grade!r}")
        cases.append({**item, "expect": expect, "unanswerable": unanswerable, "number": number})
    return cases


def _did_abstain(hits: list[dict[str, Any]], *, abstention_threshold: float | None = None) -> tuple[bool, str]:
    if not hits:
        return True, "empty_results"
    top = hits[0]
    score = top.get("score")
    if abstention_threshold is not None and _finite_num(score) and float(score) < float(abstention_threshold):
        return True, "below_score_threshold"
    cov = top.get("coverage")
    if _finite_num(cov) and float(cov) <= 0.0:
        return True, "zero_lexical_coverage"
    conf = top.get("confidence")
    if _finite_num(conf) and float(conf) < 0.2:
        return True, "low_confidence"
    return False, "returned_confident_hit"


def _in_files(hit: dict[str, Any], part: Any) -> bool:
    return any(str(part) in item["rel_path"] for item in hit.get("files") or [])


def _text_of(store: Store, asset_id: str, texts: dict[str, str]) -> str:
    if asset_id not in texts:
        row = store.conn.execute("SELECT text FROM assets WHERE asset_id = ?", (asset_id,)).fetchone()
        texts[asset_id] = row["text"] if row else ""
    return texts[asset_id]


def _one_matches(
    store: Store,
    asset_id: str,
    kind: str,
    locator: str,
    files: list[dict[str, Any]],
    expect: dict[str, Any],
    texts: dict[str, str],
) -> bool:
    if "file" in expect and not any(str(expect["file"]) in item["rel_path"] for item in files):
        return False
    if "kind" in expect and kind != expect["kind"]:
        return False
    if "locator" in expect and locator != str(expect["locator"]):
        return False
    if "text" in expect and str(expect["text"]) not in _text_of(store, asset_id, texts):
        return False
    return True


def _matches(store: Store, hit: dict[str, Any], expect: dict[str, Any], texts: dict[str, str]) -> bool:
    if _one_matches(store, hit["asset_id"], hit["kind"], hit["locator"], hit.get("files") or [], expect, texts):
        return True
    standing = hit.get("canonical_id")
    if not standing:
        return False
    hit_text = " ".join(_text_of(store, hit["asset_id"], texts).split())
    for member in [standing, *store.duplicates_of([standing]).get(standing, [])]:
        if member == hit["asset_id"]:
            continue
        member_text = " ".join(_text_of(store, member, texts).split())
        if member_text != hit_text and not ("text" in expect and str(expect["text"]) in hit_text):
            continue
        files = store.asset_files([member]).get(member, [])
        row = store.conn.execute("SELECT kind, locator FROM assets WHERE asset_id = ?", (member,)).fetchone()
        if row and _one_matches(store, member, row["kind"], row["locator"], files, expect, texts):
            return True
    return False


def _graded_page(
    store: Store,
    page: list[dict[str, Any]],
    entries: list[tuple[dict[str, Any], int]],
    texts: dict[str, str],
) -> list[int]:
    grades: list[int] = []
    remaining = list(range(len(entries)))
    for hit in page:
        best, taken = 0, None
        for idx in remaining:
            expect, grade = entries[idx]
            if grade > best and _matches(store, hit, expect, texts):
                best, taken = grade, idx
        if taken is not None:
            remaining.remove(taken)
        grades.append(best)
    return grades


def _ndcg(grades: list[int], entries: list[tuple[dict[str, Any], int]], k: int) -> float | None:
    dcg = sum((2 ** g - 1) / math.log2(pos + 1) for pos, g in enumerate(grades, start=1))
    ideal = sorted((g for _e, g in entries), reverse=True)[:k]
    idcg = sum((2 ** g - 1) / math.log2(pos + 1) for pos, g in enumerate(ideal, start=1))
    return dcg / idcg if idcg > 0 else None


def _average_precision(grades: list[int], n_relevant: int, k: int) -> float | None:
    denom = min(int(n_relevant), int(k))
    if denom <= 0:
        return None
    seen, total = 0, 0.0
    for pos, g in enumerate(grades[:k], start=1):
        if g > 0:
            seen += 1
            total += seen / pos
    return total / denom


def evaluate(
    store: Store,
    cases: list[dict[str, Any]],
    *,
    k: int = 5,
    encoder: Any = None,
    reranker: Any = None,
    mode: str = "auto",
    expand: bool = True,
    extra_synonyms: tuple[tuple[str, ...], ...] = (),
    abstention_threshold: float | None = None,
) -> dict[str, Any]:
    """Score retrieval cases against ``store`` without tuning the search pipeline."""
    texts: dict[str, str] = {}
    results: list[dict[str, Any]] = []
    latencies: list[float] = []
    warmed_up = False
    fetch_limit = max(int(k), 10)

    def _run(case: dict[str, Any]) -> tuple[list[dict[str, Any]], int]:
        return hybrid_search(
            store,
            SearchQuery(text=case["query"], limit=fetch_limit),
            encoder=encoder,
            reranker=reranker,
            mode=mode,
            expand=expand,
            extra_synonyms=extra_synonyms,
        )

    for case in cases:
        missing = [name for name in case.get("extras", []) if not _importable(name)]
        if missing:
            results.append({
                "number": case["number"],
                "query": case["query"],
                "status": "skipped",
                "reason": f"needs: {', '.join(missing)}",
            })
            continue
        if not warmed_up:
            _run(case)
            warmed_up = True
        started = time.perf_counter()
        hits, total = _run(case)
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        latencies.append(elapsed_ms)
        q_class = str(case.get("query_class") or case.get("class") or "default").strip() or "default"
        top_summary = [
            {
                "kind": h["kind"],
                "title": h["title"],
                "file": h["files"][0]["rel_path"] if h.get("files") else None,
                "via": h.get("retrieval_mode"),
            }
            for h in hits[:k]
        ]
        if case.get("unanswerable"):
            thr_raw = case.get("abstention_threshold", abstention_threshold)
            thr = float(thr_raw) if _finite_num(thr_raw) else None
            abstained, reason = _did_abstain(hits, abstention_threshold=thr)
            results.append({
                "number": case["number"],
                **({"id": str(case["id"])} if case.get("id") is not None else {}),
                "query": case["query"],
                "query_class": q_class,
                "unanswerable": True,
                "abstained": abstained,
                "abstention_reason": reason,
                "status": "passed" if abstained else "failed",
                "rank": None,
                "total_hits": total,
                "ndcg": None,
                "ndcg_10": None,
                "ap": None,
                "ms": _clean_round(elapsed_ms, 2),
                "top": top_summary,
            })
            continue
        entries = [(case["expect"], 3)] + [
            (e["expect"], int(e.get("grade", 1))) for e in (case.get("relevant") or [])
        ]
        page, page_10 = hits[:k], hits[:10]
        rank = None
        cutoff, cutoff_10 = len(page), len(page_10)
        for pos, hit in enumerate(page, start=1):
            if _matches(store, hit, case["expect"], texts):
                rank = pos
                break
            if case["expect"].get("not_file") and _in_files(hit, case["expect"]["not_file"]):
                cutoff = pos - 1
                break
        for pos, hit in enumerate(page_10, start=1):
            if _matches(store, hit, case["expect"], texts):
                break
            if case["expect"].get("not_file") and _in_files(hit, case["expect"]["not_file"]):
                cutoff_10 = pos - 1
                break
        grades = _graded_page(store, page[:cutoff], entries, texts)
        grades_10 = _graded_page(store, page_10[:cutoff_10], entries, texts)
        results.append({
            "number": case["number"],
            **({"id": str(case["id"])} if case.get("id") is not None else {}),
            "query": case["query"],
            "query_class": q_class,
            "status": "passed" if rank else "failed",
            "rank": rank,
            "total_hits": total,
            "ndcg": _clean_round(_ndcg(grades, entries, k), 4),
            "ndcg_10": _clean_round(_ndcg(grades_10, entries, 10), 4),
            "ap": _clean_round(_average_precision(grades, len(entries), k), 4),
            "ms": _clean_round(elapsed_ms, 2),
            "top": top_summary,
        })

    scored_all = [r for r in results if r["status"] != "skipped"]
    unans = [r for r in scored_all if r.get("unanswerable")]
    scored = [r for r in scored_all if not r.get("unanswerable")]
    found = [r for r in scored if r["rank"]]
    abstained_count = sum(1 for r in unans if r.get("abstained"))
    by_class: dict[str, dict[str, Any]] = {}
    for cname in sorted({str(r.get("query_class") or "default") for r in scored_all}):
        c_all = [r for r in scored_all if str(r.get("query_class") or "default") == cname]
        c_unans = [r for r in c_all if r.get("unanswerable")]
        c_scored = [r for r in c_all if not r.get("unanswerable")]
        c_found = [r for r in c_scored if r["rank"]]
        c_abs = sum(1 for r in c_unans if r.get("abstained"))
        by_class[cname] = {
            "count": len(c_all),
            "scored": len(c_scored),
            "recall_at_k": _clean_round(len(c_found) / len(c_scored), 4) if c_scored else None,
            "mrr": _clean_round(sum(1 / r["rank"] for r in c_found) / len(c_scored), 4) if c_scored else None,
            "ndcg_at_k": _mean(r["ndcg"] for r in c_scored),
            "ndcg_at_10": _mean(r["ndcg_10"] for r in c_scored),
            "map": _mean(r["ap"] for r in c_scored),
            "unanswerable_cases": len(c_unans),
            "unanswerable_abstention_rate": _clean_round(c_abs / len(c_unans), 4) if c_unans else None,
        }
    return {
        "cases": len(results),
        "scored": len(scored),
        "skipped": len(results) - len(scored_all),
        "k": k,
        "mode": mode,
        "encoder": getattr(encoder, "name", None),
        "reranker": getattr(reranker, "name", None),
        "recall_at_k": _clean_round(len(found) / len(scored), 4) if scored else None,
        "mrr": _clean_round(sum(1 / r["rank"] for r in found) / len(scored), 4) if scored else None,
        "ndcg_at_k": _mean(r["ndcg"] for r in scored),
        "ndcg_at_10": _mean(r["ndcg_10"] for r in scored),
        "map": _mean(r["ap"] for r in scored),
        "unanswerable_cases": len(unans),
        "unanswerable_abstained": abstained_count,
        "unanswerable_abstention_rate": _clean_round(abstained_count / len(unans), 4) if unans else None,
        "by_query_class": by_class,
        "latency_ms_p50": _clean_round(_percentile(latencies, 0.50), 2),
        "latency_ms_p95": _clean_round(_percentile(latencies, 0.95), 2),
        "results": results,
    }


def _index_cases(items: list[Any]) -> dict[tuple[Any, ...], dict[str, Any]]:
    indexed: dict[tuple[Any, ...], dict[str, Any]] = {}
    counts: dict[tuple[Any, ...], int] = {}
    for pos, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            continue
        raw_id, raw_query = item.get("id"), item.get("query")
        if raw_id is not None and not isinstance(raw_id, bool) and str(raw_id).strip():
            base: tuple[Any, ...] = ("id", str(raw_id).strip())
        elif isinstance(raw_query, str) and raw_query.strip():
            base = ("query", " ".join(raw_query.split()).casefold())
        else:
            base = ("number", item.get("number", pos))
        occ = counts.get(base, 0)
        counts[base] = occ + 1
        indexed[(*base, occ) if occ else base] = item
    return indexed


def diff_reports(baseline: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    """Compare two saved ``evaluate()`` JSON reports per case and per summary metric."""
    before = _index_cases(baseline.get("results", []))
    after = _index_cases(current.get("results", []))
    keys = sorted(
        dict.fromkeys([*before.keys(), *after.keys()]),
        key=lambda key: (
            (after.get(key) or before.get(key) or {}).get("number")
            if _finite_num((after.get(key) or before.get(key) or {}).get("number"))
            else float("inf"),
            str(key),
        ),
    )
    rows: list[dict[str, Any]] = []
    moved = {"up": 0, "down": 0, "same": 0, "new": 0, "gone": 0}
    for key in keys:
        was, now = before.get(key), after.get(key)
        r_old = was.get("rank") if was else None
        r_new = now.get("rank") if now else None
        old_rank = int(r_old) if _finite_num(r_old) and int(r_old) > 0 else None
        new_rank = int(r_new) if _finite_num(r_new) and int(r_new) > 0 else None
        if was is None:
            change = "new"
        elif now is None:
            change = "gone"
        elif old_rank and new_rank:
            change = "up" if new_rank < old_rank else "down" if new_rank > old_rank else "same"
        elif new_rank and not old_rank:
            change = "up"
        elif old_rank and not new_rank:
            change = "down"
        else:
            change = "same"
        moved[change] += 1
        chosen = now or was or {}
        row: dict[str, Any] = {
            "number": chosen.get("number"),
            "query": chosen.get("query", ""),
            "rank_before": old_rank,
            "rank_after": new_rank,
            "status_before": (was or {}).get("status"),
            "status_after": (now or {}).get("status"),
            "change": change,
        }
        if chosen.get("id") is not None and not isinstance(chosen.get("id"), bool):
            row["id"] = str(chosen["id"])
        rows.append(row)
    metrics: list[dict[str, Any]] = []
    for name in _SUMMARY_METRICS:
        if name not in baseline and name not in current:
            continue
        old_v = float(baseline[name]) if _finite_num(baseline.get(name)) else None
        new_v = float(current[name]) if _finite_num(current.get(name)) else None
        delta = round(new_v - old_v, 4) if (old_v is not None and new_v is not None) else None
        metrics.append({"metric": name, "before": old_v, "after": new_v, "delta": delta})
    rb = float(baseline["recall_at_k"]) if _finite_num(baseline.get("recall_at_k")) else None
    ra = float(current["recall_at_k"]) if _finite_num(current.get("recall_at_k")) else None
    return {
        "rows": rows,
        "metrics": metrics,
        "moved": moved,
        "recall_before": rb,
        "recall_after": ra,
        "recall_down": bool(rb is not None and ra is not None and ra < rb),
    }


__all__ = ["diff_reports", "evaluate", "load_cases"]
