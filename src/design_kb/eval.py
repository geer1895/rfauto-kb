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
is given. A set earns its score only if it is hard: ``dkb demo`` writes, next
to its sample files, a set with a document on the same subject in the same
words, and cases that fail when that document ranks above the right one.

What is scored is the word search as it is. Nothing here tunes it.
"""

from __future__ import annotations

from importlib import import_module
from pathlib import Path
from typing import Any

import yaml

from .search import SearchQuery, hybrid_search
from .store import Store


def load_cases(path: Path) -> list[dict[str, Any]]:
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError("an evaluation set is a YAML list of cases")
    cases = []
    for number, item in enumerate(data, start=1):
        if not isinstance(item, dict) or not item.get("query") or not isinstance(item.get("expect"), dict):
            raise ValueError(f"case {number} needs a query and an expect block")
        cases.append({**item, "number": number})
    return cases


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
) -> dict[str, Any]:
    """Answer every case with word, vector, or hybrid search and see whether what was expected came back in the first k."""
    texts: dict[str, str] = {}
    results = []
    for case in cases:
        missing = [name for name in case.get("extras", []) if not _importable(name)]
        if missing:
            results.append({"number": case["number"], "query": case["query"], "status": "skipped",
                            "reason": f"needs: {', '.join(missing)}"})
            continue
        hits, total = hybrid_search(
            store,
            SearchQuery(text=case["query"], limit=k),
            encoder=encoder,
            reranker=reranker,
            mode=mode,
            expand=expand,
            extra_synonyms=extra_synonyms,
        )
        rank = None
        for position, hit in enumerate(hits, start=1):
            if _matches(store, hit, case["expect"], texts):
                rank = position
                break
            if "not_file" in case["expect"] and _in_files(hit, case["expect"]["not_file"]):
                break  # the look-alike came first: for this case as good as nothing
        results.append({
            "number": case["number"], "query": case["query"], "status": "passed" if rank else "failed",
            "rank": rank, "total_hits": total,
            "top": [{"kind": hit["kind"], "title": hit["title"],
                     "file": hit["files"][0]["rel_path"] if hit.get("files") else None,
                     "via": hit.get("retrieval_mode")}
                    for hit in hits[:k]],
        })
    scored = [item for item in results if item["status"] != "skipped"]
    found = [item for item in scored if item["rank"]]
    return {
        "cases": len(results), "scored": len(scored), "skipped": len(results) - len(scored),
        "k": k, "mode": mode, "encoder": getattr(encoder, "name", None),
        "reranker": getattr(reranker, "name", None),
        "recall_at_k": round(len(found) / len(scored), 4) if scored else None,
        "mrr": round(sum(1 / item["rank"] for item in found) / len(scored), 4) if scored else None,
        "results": results,
    }


def _in_files(hit: dict[str, Any], part: Any) -> bool:
    return any(str(part) in item["rel_path"] for item in hit.get("files") or [])


def _matches(store: Store, hit: dict[str, Any], expect: dict[str, Any], texts: dict[str, str]) -> bool:
    if "file" in expect and not _in_files(hit, expect["file"]):
        return False
    if "kind" in expect and hit["kind"] != expect["kind"]:
        return False
    if "locator" in expect and hit["locator"] != str(expect["locator"]):
        return False
    if "text" in expect:
        if hit["asset_id"] not in texts:
            row = store.conn.execute("SELECT text FROM assets WHERE asset_id = ?", (hit["asset_id"],)).fetchone()
            texts[hit["asset_id"]] = row["text"] if row else ""
        if str(expect["text"]) not in texts[hit["asset_id"]]:
            return False
    return True


def _importable(name: str) -> bool:
    try:
        import_module(name)
        return True
    except ImportError:
        return False
