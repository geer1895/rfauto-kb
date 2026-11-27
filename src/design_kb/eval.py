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

What is scored is the word search as it is. Nothing here tunes it. One allowance is made for
copies: when ``dkb dedup mark`` found that assets are copies of one another, a hit on one
answers a case whose expected file holds another of them that carries the very same text. A
near copy, whose text differs, answers only where the case pins the passage it asks for and
the hit itself carries that passage.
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
