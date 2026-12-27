"""A retrieval evaluation set, and the run that scores a library against it.

    dkb eval --set eval.yaml --k 5 --min-recall 0.9

A case is a question and what must come back for it to count as answered:

    - query: "isolation resistor placement"
      expect:
        file: datasheets/WD-2242_datasheet.docx   # part of a file's path in the library
        kind: section                              # any of these is optional
        locator: p3
        text: "0.5 mm"                             # looked for in the asset's own text
        not_file: handbook/couplers.md             # a passage that must not rank above it

The case is answered when one of the first ``k`` hits matches every line that
is given. A case may also name further passages that would partly answer it,
each with a grade from 1 to 3 (the required ``expect`` counts as grade 3):

    - query: "isolation resistor placement"
      expect: {file: datasheets/WD-2242_datasheet.docx, text: "0.5 mm"}
      relevant:
        - {expect: {file: handbook/dividers.md, text: "within 0.5 mm"}, grade: 2}
        - {expect: {file: handbook/dividers.md, text: "resistor"}, grade: 1}

The grades feed nDCG@k and MAP. With one target — every case that lists no
``relevant`` passages — nDCG@k is exactly ``1/log2(rank+1)`` and MAP is
exactly MRR; nothing else is pretended. Two honest caveats: a case is only
*passed* by its required ``expect`` (the grades never turn a miss into a
hit), and each listed passage is treated as one relevant document, so
entries that all match the same single hit depress MAP and nDCG below what
the best ranking of that page could reach.

Latency is the wall time of each search call, taken after one warm-up call
with the first scored case's query, and reported as ``ms`` per case and
``latency_ms_p50`` / ``latency_ms_p95`` over the scored cases.

What is scored is the search as it is. Nothing here tunes it. One allowance is made for
copies: when ``dkb dedup mark`` found that assets are copies of one another, a hit on one
answers a case whose expected file holds another of them that carries the very same text. A
near copy, whose text differs, answers only where the case pins the passage it asks for and
the hit itself carries that passage.

Two saved ``--json`` reports can be compared without a library at all:

    dkb eval --diff baseline.json current.json

This prints, per case, the rank before and after (``up`` / ``down`` / ``same``
/ ``new`` / ``gone``) and the change of every summary metric, and exits 1 when
recall@k went down.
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


def load_cases(path: Path) -> list[dict[str, Any]]:
    from .textutil import read_text_auto

    data = yaml.safe_load(read_text_auto(Path(path)))
    if not isinstance(data, list):
        raise ValueError("an evaluation set is a YAML list of cases")
    cases = []
    for number, item in enumerate(data, start=1):
        if not isinstance(item, dict) or not item.get("query"):
            raise ValueError(f"case {number} needs a query and an expect block")
        from .config import _coerce_bool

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


def _did_abstain(
    hits: list[dict[str, Any]],
    *,
    abstention_threshold: float | None = None,
) -> tuple[bool, str]:
    """Return ``(abstained, reason)`` for an out-of-domain / unanswerable query."""
    if not hits:
        return True, "empty_results"
    top = hits[0]
    cov = top.get("coverage")
    score = top.get("score")
    if abstention_threshold is not None and _finite_num(score):
        if float(score) < float(abstention_threshold):
            return True, "below_score_threshold"
    if _finite_num(cov) and float(cov) <= 0.0:
        return True, "zero_lexical_coverage"
    conf = top.get("confidence")
    if _finite_num(conf) and float(conf) < 0.2:
        return True, "low_confidence"
    return False, "returned_confident_hit"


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
    """Answer every case with word, vector, or hybrid search and see whether what was expected came back in the first k.

    Beside recall@k and MRR this reports nDCG@k, BEIR-aligned nDCG@10 (always
    evaluated at cutoff 10), MAP over the grades of the first k hits (the
    required ``expect`` is grade 3, the ``relevant`` entries carry their own
    grade), ``unanswerable_abstention_rate`` for ``unanswerable: true``
    out-of-domain queries, and the wall time of each search call after one
    warm-up call.
    """
    texts: dict[str, str] = {}
    results: list[dict[str, Any]] = []
    latencies: list[float] = []
    warmed_up = False
    fetch_limit = max(int(k), 10)

    def run(case: dict[str, Any]) -> tuple[list[dict[str, Any]], int]:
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
            results.append({"number": case["number"], "query": case["query"], "status": "skipped",
                            "reason": f"needs: {', '.join(missing)}"})
            continue
        if not warmed_up:
            run(case)  # one untimed call so the first case pays no cold-start cost
            warmed_up = True
        started = time.perf_counter()
        hits, total = run(case)
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        latencies.append(elapsed_ms)

        q_class = str(case.get("query_class") or case.get("class") or "default").strip() or "default"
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
                "top": [{"kind": hit["kind"], "title": hit["title"],
                         "file": hit["files"][0]["rel_path"] if hit.get("files") else None,
                         "via": hit.get("retrieval_mode")}
                        for hit in hits[:k]],
            })
            continue

        entries = _graded_entries(case)
        page = hits[:k]
        page_10 = hits[:10]
        rank = None
        cutoff = len(page)  # how much of the page still counts for the graded metrics
        cutoff_10 = len(page_10)
        for position, hit in enumerate(page, start=1):
            if _matches(store, hit, case["expect"], texts):
                rank = position
                break
            if case["expect"].get("not_file") and _in_files(hit, case["expect"]["not_file"]):
                cutoff = position - 1  # the look-alike came first: it and the rest count as nothing
                break
        for position, hit in enumerate(page_10, start=1):
            if _matches(store, hit, case["expect"], texts):
                break
            if case["expect"].get("not_file") and _in_files(hit, case["expect"]["not_file"]):
                cutoff_10 = position - 1
                break
        grades = _graded_page(store, page[:cutoff], entries, texts)
        grades_10 = _graded_page(store, page_10[:cutoff_10], entries, texts)
        ndcg = _ndcg_at_k(grades, entries, k)
        ndcg_10 = _ndcg_at_k(grades_10, entries, 10)
        ap = _average_precision(grades, len(entries), k)
        results.append({
            "number": case["number"],
            **({"id": str(case["id"])} if case.get("id") is not None else {}),
            "query": case["query"], "query_class": q_class, "status": "passed" if rank else "failed",
            "rank": rank, "total_hits": total,
            "ndcg": _clean_round(ndcg, 4),
            "ndcg_10": _clean_round(ndcg_10, 4),
            "ap": _clean_round(ap, 4),
            "ms": _clean_round(elapsed_ms, 2),
            "top": [{"kind": hit["kind"], "title": hit["title"],
                     "file": hit["files"][0]["rel_path"] if hit.get("files") else None,
                     "via": hit.get("retrieval_mode")}
                    for hit in hits[:k]],
        })
    scored_all = [item for item in results if item["status"] != "skipped"]
    unanswerable_items = [item for item in scored_all if item.get("unanswerable")]
    scored = [item for item in scored_all if not item.get("unanswerable")]
    found = [item for item in scored if item["rank"]]
    abstained_count = sum(1 for item in unanswerable_items if item.get("abstained"))
    by_query_class: dict[str, dict[str, Any]] = {}
    class_names = sorted({str(item.get("query_class") or "default") for item in scored_all})
    for cname in class_names:
        c_all = [item for item in scored_all if str(item.get("query_class") or "default") == cname]
        c_unans = [item for item in c_all if item.get("unanswerable")]
        c_scored = [item for item in c_all if not item.get("unanswerable")]
        c_found = [item for item in c_scored if item["rank"]]
        c_abs = sum(1 for item in c_unans if item.get("abstained"))
        by_query_class[cname] = {
            "count": len(c_all),
            "scored": len(c_scored),
            "recall_at_k": _clean_round(len(c_found) / len(c_scored), 4) if c_scored else None,
            "mrr": _clean_round(sum(1 / item["rank"] for item in c_found) / len(c_scored), 4) if c_scored else None,
            "ndcg_at_k": _mean(item["ndcg"] for item in c_scored),
            "ndcg_at_10": _mean(item["ndcg_10"] for item in c_scored),
            "map": _mean(item["ap"] for item in c_scored),
            "unanswerable_cases": len(c_unans),
            "unanswerable_abstention_rate": (
                _clean_round(c_abs / len(c_unans), 4) if c_unans else None
            ),
        }
    return {
        "cases": len(results), "scored": len(scored), "skipped": len(results) - len(scored_all),
        "k": k, "mode": mode, "encoder": getattr(encoder, "name", None),
        "reranker": getattr(reranker, "name", None),
        "recall_at_k": _clean_round(len(found) / len(scored), 4) if scored else None,
        "mrr": _clean_round(sum(1 / item["rank"] for item in found) / len(scored), 4) if scored else None,
        "ndcg_at_k": _mean(item["ndcg"] for item in scored),
        "ndcg_at_10": _mean(item["ndcg_10"] for item in scored),
        "map": _mean(item["ap"] for item in scored),
        "unanswerable_cases": len(unanswerable_items),
        "unanswerable_abstained": abstained_count,
        "unanswerable_abstention_rate": (
            _clean_round(abstained_count / len(unanswerable_items), 4) if unanswerable_items else None
        ),
        "by_query_class": by_query_class,
        "latency_ms_p50": _round(_percentile(latencies, 0.50)),
        "latency_ms_p95": _round(_percentile(latencies, 0.95)),
        "results": results,
    }


def _finite_num(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _clean_round(value: Any, ndigits: int) -> float | None:
    if not _finite_num(value):
        return None
    return round(float(value), ndigits)


def _index_cases(items: list[Any]) -> dict[tuple[Any, ...], dict[str, Any]]:
    """Index report cases by stable ``id`` or normalized ``query`` (falling back to ``number``)."""
    indexed: dict[tuple[Any, ...], dict[str, Any]] = {}
    seen_counts: dict[tuple[Any, ...], int] = {}
    for pos, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            continue
        raw_id = item.get("id")
        raw_query = item.get("query")
        if raw_id is not None and not isinstance(raw_id, bool) and str(raw_id).strip():
            base: tuple[Any, ...] = ("id", str(raw_id).strip())
        elif isinstance(raw_query, str) and raw_query.strip():
            norm = " ".join(raw_query.split()).casefold()
            base = ("query", norm)
        else:
            num = item.get("number", pos)
            base = ("number", num)
        occ = seen_counts.get(base, 0)
        seen_counts[base] = occ + 1
        key = (*base, occ) if occ else base
        indexed[key] = item
    return indexed


def diff_reports(baseline: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    """Compare two saved ``--json`` reports, per case and per summary metric.

    A pure function over the two reports: no store, no library. Cases are
    aligned by stable ``id`` when present, otherwise by normalized ``query``
    (disambiguating duplicates in order), falling back to ``number`` only when
    neither is available — so insertions, deletions, and reordering never
    misalign unrelated queries. Every case comes back with its rank before and
    after and a mark (``up`` / ``down`` / ``same`` / ``new`` / ``gone``), and
    every summary metric both reports carry comes back with its delta.
    """
    before = _index_cases(baseline.get("results", []))
    after = _index_cases(current.get("results", []))
    ordered_keys = list(dict.fromkeys([*before.keys(), *after.keys()]))
    ordered_keys.sort(key=lambda key: (
        (after.get(key) or before.get(key) or {}).get("number")
        if _finite_num((after.get(key) or before.get(key) or {}).get("number"))
        else float("inf"),
        str(key),
    ))
    rows = []
    counts = {"up": 0, "down": 0, "same": 0, "new": 0, "gone": 0}
    for key in ordered_keys:
        was, now = before.get(key), after.get(key)
        raw_old_rank = was.get("rank") if was else None
        raw_new_rank = now.get("rank") if now else None
        old_rank = int(raw_old_rank) if _finite_num(raw_old_rank) and int(raw_old_rank) > 0 else None
        new_rank = int(raw_new_rank) if _finite_num(raw_new_rank) and int(raw_new_rank) > 0 else None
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
        counts[change] += 1
        chosen = now or was or {}
        row: dict[str, Any] = {
            "number": chosen.get("number"),
            "query": chosen.get("query", ""),
            "rank_before": old_rank, "rank_after": new_rank,
            "status_before": (was or {}).get("status"), "status_after": (now or {}).get("status"),
            "change": change,
        }
        if chosen.get("id") is not None and not isinstance(chosen.get("id"), bool):
            row["id"] = str(chosen["id"])
        rows.append(row)
    metrics = []
    for name in _SUMMARY_METRICS:
        if name not in baseline and name not in current:
            continue
        old_raw, new_raw = baseline.get(name), current.get(name)
        old_value = float(old_raw) if _finite_num(old_raw) else None
        new_value = float(new_raw) if _finite_num(new_raw) else None
        delta = round(new_value - old_value, 4) if (old_value is not None and new_value is not None) else None
        metrics.append({"metric": name, "before": old_value, "after": new_value, "delta": delta})
    raw_rb, raw_ra = baseline.get("recall_at_k"), current.get("recall_at_k")
    recall_before = float(raw_rb) if _finite_num(raw_rb) else None
    recall_after = float(raw_ra) if _finite_num(raw_ra) else None
    return {
        "rows": rows, "metrics": metrics, "moved": counts,
        "recall_before": recall_before, "recall_after": recall_after,
        "recall_down": bool(
            recall_before is not None and recall_after is not None and recall_after < recall_before
        ),
    }


def _graded_entries(case: dict[str, Any]) -> list[tuple[dict[str, Any], int]]:
    """The passages a case would accept, each with its grade: the ``expect`` at 3, the ``relevant`` at theirs."""
    entries = [(case["expect"], 3)]
    for entry in case.get("relevant") or []:
        entries.append((entry["expect"], int(entry.get("grade", 1))))
    return entries


def _graded_page(store: Store, page: list[dict[str, Any]], entries: list[tuple[dict[str, Any], int]],
                 texts: dict[str, str]) -> list[int]:
    """The grade of every hit of the page, under the same matching rule the pass mark uses.

    Each listed passage is one relevant document and is spent once: the first
    hit that matches it takes its grade (a hit prefers its highest-grade
    match), so a second hit on the same passage — a copy folded or not — adds
    nothing. That keeps nDCG at ``1/log2(rank+1)`` and MAP at ``1/rank`` for
    the one-target case however many copies the page holds.
    """
    grades: list[int] = []
    remaining = list(range(len(entries)))
    for hit in page:
        best, taken = 0, None
        for index in remaining:
            expect, grade = entries[index]
            if grade > best and _matches(store, hit, expect, texts):
                best, taken = grade, index
        if taken is not None:
            remaining.remove(taken)
        grades.append(best)
    return grades


def _ndcg_at_k(grades: list[int], entries: list[tuple[dict[str, Any], int]], k: int) -> float | None:
    """nDCG@k with gain ``2**grade - 1``. One target only: exactly ``1/log2(rank+1)``."""
    dcg = sum((2 ** grade - 1) / math.log2(position + 1) for position, grade in enumerate(grades, start=1))
    ideal = sorted([grade for _expect, grade in entries], reverse=True)[:k]
    idcg = sum((2 ** grade - 1) / math.log2(position + 1) for position, grade in enumerate(ideal, start=1))
    return dcg / idcg if idcg > 0 else None


def _average_precision(grades: list[int], n_relevant: int, k: int) -> float | None:
    """AP@k over the graded page, binary at grade >= 1, normalized by ``min(n_relevant, k)``.

    One relevant passage only: the average precision is 1/rank — the same
    number the mean of those, MAP, shares with MRR.
    """
    denom = min(int(n_relevant), int(k))
    if denom <= 0:
        return None
    seen = 0
    total = 0.0
    for position, grade in enumerate(grades[:k], start=1):
        if grade > 0:
            seen += 1
            total += seen / position
    return total / denom


def _percentile(values: list[float], q: float) -> float | None:
    """The nearest-rank percentile of the values."""
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, math.ceil(q * len(ordered)) - 1))
    return ordered[index]


def _round(value: float | None) -> float | None:
    return _clean_round(value, 2)


def _mean(values: Any) -> float | None:
    known = [float(value) for value in values if _finite_num(value)]
    return round(sum(known) / len(known), 4) if known else None


def _in_files(hit: dict[str, Any], part: Any) -> bool:
    return any(str(part) in item["rel_path"] for item in hit.get("files") or [])


def _text_of(store: Store, asset_id: str, texts: dict[str, str]) -> str:
    if asset_id not in texts:
        row = store.conn.execute("SELECT text FROM assets WHERE asset_id = ?", (asset_id,)).fetchone()
        texts[asset_id] = row["text"] if row else ""
    return texts[asset_id]


def _same_text(first: str, second: str) -> bool:
    """The same words in the same order: whitespace aside, nothing differs."""
    return " ".join(first.split()) == " ".join(second.split())


def _answers_as_copy(store: Store, member: str, hit_text: str, expect: dict[str, Any],
                     texts: dict[str, str]) -> bool:
    """Whether a copy of the hit carries what the case asks for, wherever it lies.

    An exact copy — the same words in the same order — is the same information and answers
    as it stands. A near copy is similar, and the difference may be exactly the passage the
    case asks for; so it answers only where the case pins that passage and the hit itself
    (what the reader is shown) carries the pin.
    """
    if not _same_text(_text_of(store, member, texts), hit_text) and not (
        "text" in expect and str(expect["text"]) in hit_text
    ):
        return False
    files = store.asset_files([member]).get(member, [])
    row = store.conn.execute("SELECT kind, locator FROM assets WHERE asset_id = ?", (member,)).fetchone()
    return bool(row) and _one_matches(store, member, row["kind"], row["locator"], files, expect, texts)


def _matches(store: Store, hit: dict[str, Any], expect: dict[str, Any], texts: dict[str, str]) -> bool:
    if _one_matches(store, hit["asset_id"], hit["kind"], hit["locator"], hit.get("files") or [], expect, texts):
        return True
    # Copies the near-duplicate pass folded behind this hit may answer for the expected file.
    standing = hit.get("canonical_id")
    if not standing:
        return False
    hit_text = _text_of(store, hit["asset_id"], texts)
    return any(member != hit["asset_id"]
               and _answers_as_copy(store, member, hit_text, expect, texts)
               for member in [standing, *store.duplicates_of([standing]).get(standing, [])])


def _one_matches(store: Store, asset_id: str, kind: str, locator: str, files: list[dict[str, Any]],
                 expect: dict[str, Any], texts: dict[str, str]) -> bool:
    if "file" in expect and not any(str(expect["file"]) in item["rel_path"] for item in files):
        return False
    if "kind" in expect and kind != expect["kind"]:
        return False
    if "locator" in expect and locator != str(expect["locator"]):
        return False
    if "text" in expect and str(expect["text"]) not in _text_of(store, asset_id, texts):
        return False
    return True


def _importable(name: str) -> bool:
    try:
        import_module(name)
        return True
    except ImportError:
        return False
