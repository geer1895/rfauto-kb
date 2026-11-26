"""Answer-level citation verification against recorded assets and their fields."""

from __future__ import annotations

import json
from typing import Any

from .store import Store, embed_text


def _normalize(text: Any) -> str:
    """Normalize whitespace, case, and surrounding quotes/punctuation for verbatim lookup."""
    return " ".join(str(text or "").split()).casefold().strip("\"'“”‘’.,;: ")


def _flatten_fields(value: Any, prefix: str = "") -> list[str]:
    """Render nested structured fields as flat searchable ``key: value`` and ``key=value`` strings."""
    parts: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            full_key = f"{prefix}.{key}" if prefix else str(key)
            parts.extend(_flatten_fields(item, full_key))
    elif isinstance(value, list):
        parts.append(f"{prefix}: {json.dumps(value, ensure_ascii=False)}" if prefix else json.dumps(value, ensure_ascii=False))
        for item in value:
            parts.extend(_flatten_fields(item, prefix))
    elif value is not None:
        short_key = prefix.rsplit(".", 1)[-1] if "." in prefix else prefix
        if prefix:
            parts.append(f"{prefix}: {value}")
            parts.append(f"{prefix}={value}")
        if short_key and short_key != prefix:
            parts.append(f"{short_key}: {value}")
            parts.append(f"{short_key}={value}")
        parts.append(str(value))
    return parts


def verify_citations(store: Store, claims: list[dict[str, Any]]) -> dict[str, Any]:
    """Verify answer claims and verbatim quotes against recorded assets in ``store``.

    Each item in ``claims`` supports:
      - ``asset_id`` (required): recorded asset identifier
      - ``quote`` (required): verbatim excerpt or field value expected in the asset
      - ``claim`` (optional): human-readable statement supported by the quote
      - ``expected_path`` (optional): expected substring of a linked source file path
    """
    items: list[dict[str, Any]] = []
    verified = 0
    for index, entry in enumerate(claims, start=1):
        if not isinstance(entry, dict):
            items.append({
                "index": index,
                "claim": "",
                "asset_id": "",
                "quote": "",
                "ok": False,
                "reason": "citation entry must be an object",
                "matched_in": None,
                "provenance": None,
            })
            continue
        asset_id = str(entry.get("asset_id") or "").strip()
        quote = str(entry.get("quote") or "")
        claim = str(entry.get("claim") or "")
        expected_path = str(entry.get("expected_path") or "").strip()

        if not asset_id:
            items.append({
                "index": index,
                "claim": claim,
                "asset_id": "",
                "quote": quote,
                "ok": False,
                "reason": "missing asset_id",
                "matched_in": None,
                "provenance": None,
            })
            continue

        asset = store.get_asset(asset_id)
        if asset is None:
            items.append({
                "index": index,
                "claim": claim,
                "asset_id": asset_id,
                "quote": quote,
                "ok": False,
                "reason": f"asset not found: {asset_id}",
                "matched_in": None,
                "provenance": None,
            })
            continue

        files_summary = [
            {"root": item["root"], "path": item["rel_path"]}
            for item in (asset.get("files") or [])
        ]
        provenance = {
            "kind": asset["kind"],
            "title": asset["title"],
            "locator": asset["locator"],
            "files": files_summary,
        }

        if expected_path:
            norm_expected = expected_path.replace("\\", "/").casefold()
            matched_path = any(
                norm_expected in f["path"].replace("\\", "/").casefold()
                or norm_expected in f"{f['root']}:{f['path']}".replace("\\", "/").casefold()
                for f in files_summary
            )
            if not matched_path:
                items.append({
                    "index": index,
                    "claim": claim,
                    "asset_id": asset_id,
                    "quote": quote,
                    "ok": False,
                    "reason": f"path mismatch: expected {expected_path!r}",
                    "matched_in": None,
                    "provenance": provenance,
                })
                continue

        needle = _normalize(quote)
        if not needle:
            items.append({
                "index": index,
                "claim": claim,
                "asset_id": asset_id,
                "quote": quote,
                "ok": False,
                "reason": "empty quote",
                "matched_in": None,
                "provenance": provenance,
            })
            continue

        text_haystack = _normalize(embed_text(asset.get("title") or "", asset.get("text") or ""))
        fields = asset.get("fields") or {}
        fields_parts = [json.dumps(fields, ensure_ascii=False), *_flatten_fields(fields)]
        fields_haystack = _normalize(" | ".join(fields_parts))

        matched_in: str | None = None
        if needle in text_haystack:
            matched_in = "text"
        elif needle in fields_haystack:
            matched_in = "fields"

        ok = matched_in is not None
        if ok:
            verified += 1
        items.append({
            "index": index,
            "claim": claim,
            "asset_id": asset_id,
            "quote": quote,
            "ok": ok,
            "reason": "ok" if ok else "quote not found verbatim in asset text or fields",
            "matched_in": matched_in,
            "provenance": provenance,
        })

    total = len(items)
    return {
        "total": total,
        "verified": verified,
        "failed": total - verified,
        "ratio": round(verified / total, 4) if total else 1.0,
        "items": items,
    }
