"""What a model says about an asset, held back until a person has looked at it.

Two things are worth asking a model for here: a description of a picture,
and the values of named fields in a passage. Both go the same way:

1. The question and the asset go to the model the user configured
   (:mod:`design_kb.models`). No model is configured: nothing is asked.
2. What comes back is **checked against the asset** before it is stored. An
   extracted value is kept only if the quote that is supposed to support it
   can be found in the document, word for word. A caption cannot be checked
   that way, and the record says so.
3. The result waits in a review queue. Nothing a model said is searchable
   until a person approves it; then it becomes an asset of its own, of level
   4, marked as the model's, with the review it came from as evidence.

So a wrong answer costs a glance, never a search result.
"""

from __future__ import annotations

import hashlib
import math
from pathlib import Path
from typing import Any

from .contracts import AssetDraft, Level
from .models import ModelError, Provider, image_part, parse_json, text_part
from .store import Store

CAPTION_SYSTEM = (
    "You describe images from engineering work: photos of boards, screenshots of plots, diagrams, "
    "scans of pages. Report only what is visible. When a value cannot be read with certainty, do not "
    "state it. Answer with a JSON object only."
)
CAPTION_TASK = (
    "Describe the image. Answer with JSON: "
    '{"caption": "<one or two sentences>", "text": ["<each line of text you can read>"], '
    '"confidence": <a number from 0 to 1>}'
)
EXTRACT_SYSTEM = (
    "You extract facts from documents. For every field you give a value, you also quote the exact words "
    "of the document that support it. If the document does not say, the value is null. You never complete "
    "a value from your own knowledge. Answer with a JSON object only."
)
EXTRACT_TASK_HEAD = (
    "Answer these fields from the document text below. Answer with JSON: "
    '{"fields": {"<field name>": {"value": <value or null>, "evidence": "<verbatim quote from the document>"}}}\n'
)


def extraction_prompt(fields: str, document: str) -> str:
    return f"{EXTRACT_TASK_HEAD}\nFields:\n{fields}\n\nDocument text:\n\"\"\"\n{document}\n\"\"\""
MAX_DOCUMENT_CHARS = 12_000
REVIEW_CONNECTOR = "review"


def request_caption(store: Store, provider: Provider, asset_id: str) -> dict[str, Any]:
    """Ask for a description of one picture. Returns the review record: the answer waits for approval."""
    asset = _asset(store, asset_id)
    image = _picture_of(store, asset)
    prompt = CAPTION_SYSTEM + "\n" + CAPTION_TASK
    try:
        answer = parse_json(provider.complete([
            {"role": "system", "content": CAPTION_SYSTEM},
            {"role": "user", "content": [image_part(image), text_part(CAPTION_TASK)]},
        ]))
    except ModelError as exc:
        rid = store.add_review(
            "caption", asset_id, provider.described, {}, _evidence(prompt), status="failed", reason=str(exc)[:300])
        store.commit()
        return store.get_review(rid)
    caption = " ".join(str(answer.get("caption") or "").split())
    lines = [" ".join(str(line).split()) for line in (answer.get("text") or [])][:50]
    confidence = answer.get("confidence")
    if (
        isinstance(confidence, (int, float))
        and not isinstance(confidence, bool)
        and math.isfinite(float(confidence))
        and 0.0 <= float(confidence) <= 1.0
    ):
        valid_confidence: float | None = float(confidence)
    else:
        valid_confidence = None
    content = {"caption": caption, "text": [line for line in lines if line],
               "confidence": valid_confidence}
    evidence = {**_evidence(prompt), "image": image.name, "checked_by": "nothing checks a caption: a person does"}
    rid = store.add_review(
        "caption", asset_id, provider.described, content, evidence, status="pending" if caption else "rejected",
        reason="" if caption else "the model gave no caption")
    store.commit()
    return store.get_review(rid)


def request_extraction(store: Store, provider: Provider, asset_id: str,
                       questions: dict[str, str]) -> dict[str, Any]:
    """Ask for named fields of one passage. Every answer must quote the passage to be kept.

    Returns the review record, with what was kept and what was rejected, and why.
    """
    asset = _asset(store, asset_id)
    text = asset.get("text") or ""
    if not text.strip():
        raise ValueError(f"the asset has no text to read: {asset_id}")
    document = text[:MAX_DOCUMENT_CHARS]
    asked = "\n".join(f"- {name}: {question}" for name, question in questions.items())
    prompt = EXTRACT_SYSTEM + "\n" + extraction_prompt(asked, document)
    try:
        answer = parse_json(provider.complete([
            {"role": "system", "content": EXTRACT_SYSTEM},
            {"role": "user", "content": extraction_prompt(asked, document)},
        ]))
    except ModelError as exc:
        rid = store.add_review(
            "extraction", asset_id, provider.described, {}, {**_evidence(prompt), "asked": list(questions)},
            status="failed", reason=str(exc)[:300])
        store.commit()
        return store.get_review(rid)
    claimed = answer.get("fields") if isinstance(answer.get("fields"), dict) else {}
    kept: dict[str, Any] = {}
    rejected: dict[str, Any] = {}
    flat = " ".join(document.split()).casefold()
    for name, item in claimed.items():
        value, quote = (item.get("value"), item.get("evidence")) if isinstance(item, dict) else (item, None)
        if value is None:
            rejected[str(name)] = {"reason": "the document does not say (the model gave no value)"}
        elif not _found(quote, flat):
            rejected[str(name)] = {"value": value, "evidence": quote,
                                   "reason": "the quote that was to support it is not in the document"}
        elif not _value_in_evidence(value, quote):
            rejected[str(name)] = {"value": value, "evidence": quote,
                                   "reason": "the extracted value does not appear in the supporting quote"}
        else:
            kept[str(name)] = {"value": value, "evidence": " ".join(str(quote).split())}
    evidence = {**_evidence(prompt), "asked": list(questions), "rejected": rejected,
                "checked_by": "each supporting quote looked up in the document text"}
    rid = store.add_review(
        "extraction", asset_id, provider.described, {"fields": kept}, evidence,
        status="pending" if kept else "rejected",
        reason="" if kept else "nothing the model said could be traced to the document")
    store.commit()
    return store.get_review(rid)


def approve(store: Store, review_id: str) -> str | None:
    """Let a reviewed answer into the library as an asset of its own. Returns the new asset's id."""
    review = store.get_review(review_id)
    if review is None or review["status"] != "pending":
        return None
    asset = store.get_asset(review["asset_id"])
    if asset is None:
        store.set_review_status(review_id, "rejected", "the asset it was about is gone")
        store.commit()
        return None
    files = asset.get("files") or []
    if not files:
        store.set_review_status(review_id, "rejected", "the asset has no linked source file")
        store.commit()
        return None
    root_id = _root_id(store, asset)
    file_row = store.conn.execute(
        "SELECT file_id FROM files WHERE root_id = ? AND rel_path = ?",
        (root_id, files[0]["rel_path"]),
    ).fetchone()
    if file_row is None:
        store.set_review_status(review_id, "rejected", "the source file record is gone")
        store.commit()
        return None
    file_id = file_row[0]
    content = review["content"]
    if review["kind"] == "caption":
        draft = AssetDraft(
            kind="description", title=f"A description of {asset['title']}"[:300], locator="description",
            text="\n".join([content.get("caption", ""), *content.get("text", [])]),
            fields={**content, "describes": asset["asset_id"], "model": review["model"]},
            tags=["description", "llm", "approved"], level=Level.SEMANTIC, method="llm",
            evidence={"review_id": review_id, "model": review["model"], "describes": asset["asset_id"],
                      "approved_at": _now()},
            parent=asset["locator"],
        )
    else:
        fields = content.get("fields") or {}
        draft = AssetDraft(
            kind="extraction", title=f"Fields read from {asset['title']}"[:300], locator="extraction",
            text="\n".join(f"{name}: {item['value']} -- {item['evidence']}" for name, item in fields.items()),
            fields={"fields": fields, "read_from": asset["asset_id"], "model": review["model"]},
            tags=["extraction", "llm", "approved"], level=Level.SEMANTIC, method="llm",
            evidence={"review_id": review_id, "model": review["model"], "read_from": asset["asset_id"],
                      "approved_at": _now()},
            parent=asset["locator"],
        )
    new_id = store.add_asset(file_id, draft, connector_id=REVIEW_CONNECTOR, connector_version="1",
                             content_sha256=review_id, parent_id=asset["asset_id"])
    store.set_review_status(review_id, "approved", f"asset {new_id}")
    store.commit()
    return new_id


def _asset(store: Store, asset_id: str) -> dict[str, Any]:
    asset = store.get_asset(asset_id)
    if asset is None:
        raise ValueError(f"no such asset: {asset_id}")
    return asset


def _picture_of(store: Store, asset: dict[str, Any]) -> Path:
    """Where the picture itself is: the root's folder joined to the file's path inside it."""
    files = asset.get("files") or []
    if asset["kind"] not in ("image", "vector") or not files:
        raise ValueError(f"not a picture in a file on disk: {asset['asset_id']}")
    root = store.get_root(files[0]["root"])
    if root is None:
        raise ValueError(f"the folder the picture was in is no longer a root: {files[0]['root']}")
    return Path(root["path"]) / files[0]["rel_path"]


def _root_id(store: Store, asset: dict[str, Any]) -> str:
    root = store.get_root(asset["files"][0]["root"])
    return root["id"] if root else asset["files"][0]["root"]


def _found(quote: Any, document: str) -> bool:
    """Whether a quote is in the document, ignoring whitespace, case and the quotes and stops around it."""
    flattened = " ".join(str(quote or "").split()).casefold().strip("\"'“”‘’.,;: ")
    return bool(flattened) and flattened in document


def _value_in_evidence(value: Any, quote: Any) -> bool:
    """Ensure a scalar extracted value actually appears in its supporting quote."""
    if isinstance(value, (bool, dict, list)):
        return True
    ev_flat = " ".join(str(quote or "").split()).casefold()
    val_flat = " ".join(str(value).split()).casefold().strip("\"'“”‘’.,;: ")
    if not val_flat:
        return False
    return val_flat in ev_flat


def _evidence(prompt: str) -> dict[str, Any]:
    return {"prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest()}


def _now() -> str:
    from .store import utcnow

    return utcnow()
