"""Answer-level citation verification against recorded assets and their fields."""

from __future__ import annotations

import json
import re
from typing import Any

from .store import Store, embed_text
from .textutil import meaningful, tokenize

_PURE_NUMERIC = re.compile(r"^[+-]?\d+(?:\.\d+)?$")
_MIN_NON_NUMERIC_CHARS = 3


def _normalize(text: Any) -> str:
    """Normalize whitespace, case, and surrounding quotes/punctuation for verbatim lookup."""
    return " ".join(str(text or "").split()).casefold().strip("\"'“”‘’.,;: ")


def _core_chars(needle: str) -> str:
    """Strip whitespace and punctuation so single-char bypass quotes are caught."""
    return re.sub(r"[\s\W_]+", "", needle, flags=re.UNICODE)


def _match_needle(needle: str, haystack: str, *, is_pure_numeric: bool) -> bool:
    if is_pure_numeric:
        pattern = rf"(?<![\d.+-]){re.escape(needle)}(?![\d.])"
        return re.search(pattern, haystack) is not None
    return needle in haystack


def _suggest_quotes(asset: dict[str, Any], quote: str, limit: int = 2) -> list[str]:
    """Return 1-2 closest real verbatim lines/field strings from ``asset`` to help self-correction."""
    candidates: list[str] = []
    seen_norm: set[str] = set()
    for raw_line in (asset.get("text") or "").splitlines():
        line = " ".join(raw_line.split()).strip()
        norm = _normalize(line)
        if len(_core_chars(norm)) >= _MIN_NON_NUMERIC_CHARS and norm not in seen_norm:
            seen_norm.add(norm)
            candidates.append(line[:180])
    fields = asset.get("fields") or {}
    for entry in _flatten_fields(fields):
        if ":" not in entry and "=" not in entry:
            continue
        clean = " ".join(entry.split()).strip()
        norm = _normalize(clean)
        if len(_core_chars(norm)) >= _MIN_NON_NUMERIC_CHARS and norm not in seen_norm:
            seen_norm.add(norm)
            candidates.append(clean[:180])
    if not candidates:
        return []
    q_toks = set(meaningful(tokenize(quote)) or tokenize(quote))
    if not q_toks:
        return candidates[:limit]
    scored = []
    for cand in candidates:
        c_toks = set(meaningful(tokenize(cand)) or tokenize(cand))
        overlap = len(q_toks & c_toks)
        scored.append((overlap, -len(cand), cand))
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [item[2] for item in scored[:limit]]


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


def verify_citations(
    store: Store,
    claims: list[dict[str, Any]],
    *,
    include_nda: bool = False,
) -> dict[str, Any]:
    """Verify answer claims and verbatim quotes against recorded assets in ``store``.

    Each item in ``claims`` supports:
      - ``asset_id`` (required): recorded asset identifier
      - ``quote`` (required): verbatim excerpt or field value expected in the asset
      - ``claim`` (optional): human-readable statement supported by the quote
      - ``expected_path`` (optional): expected substring of a linked source file path

    When ``include_nda`` is false (the default), NDA-scoped assets and notes are
    treated identically to missing assets so no existence or verbatim-quote oracle
    is exposed.
    """
    nda_blocked: set[str] = set()
    blocked_notes: set[str] = set()
    if not include_nda:
        from .nda import nda_asset_ids, nda_note_ids

        nda_blocked = nda_asset_ids(store)
        blocked_notes = nda_note_ids(store, nda_blocked)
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

        is_nda = not include_nda and (
            asset_id[len("note:"):] in blocked_notes
            if asset_id.startswith("note:")
            else asset_id in nda_blocked
        )
        asset = None if is_nda else store.get_asset(asset_id)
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
                "suggestions": _suggest_quotes(asset, quote),
            })
            continue

        core = _core_chars(needle)
        is_pure_numeric = bool(_PURE_NUMERIC.fullmatch(needle))
        if not core:
            items.append({
                "index": index,
                "claim": claim,
                "asset_id": asset_id,
                "quote": quote,
                "ok": False,
                "reason": "empty quote",
                "matched_in": None,
                "provenance": provenance,
                "suggestions": _suggest_quotes(asset, quote),
            })
            continue
        if is_pure_numeric:
            digits_only = re.sub(r"\D", "", needle)
            if len(digits_only) < 2:
                items.append({
                    "index": index,
                    "claim": claim,
                    "asset_id": asset_id,
                    "quote": quote,
                    "ok": False,
                    "reason": "single-digit numeric quote requires key context (e.g. 'n_ports: 3')",
                    "matched_in": None,
                    "provenance": provenance,
                    "suggestions": _suggest_quotes(asset, quote),
                })
                continue
        elif len(core) < _MIN_NON_NUMERIC_CHARS:
            items.append({
                "index": index,
                "claim": claim,
                "asset_id": asset_id,
                "quote": quote,
                "ok": False,
                "reason": f"quote too short (minimum {_MIN_NON_NUMERIC_CHARS} alphanumeric/CJK characters)",
                "matched_in": None,
                "provenance": provenance,
                "suggestions": _suggest_quotes(asset, quote),
            })
            continue

        text_haystack = _normalize(embed_text(asset.get("title") or "", asset.get("text") or ""))
        fields = asset.get("fields") or {}
        fields_parts = [json.dumps(fields, ensure_ascii=False), *_flatten_fields(fields)]
        fields_haystack = _normalize(" | ".join(fields_parts))

        matched_in: str | None = None
        if _match_needle(needle, text_haystack, is_pure_numeric=is_pure_numeric):
            matched_in = "text"
        elif _match_needle(needle, fields_haystack, is_pure_numeric=is_pure_numeric):
            matched_in = "fields"

        ok = matched_in is not None
        if ok:
            verified += 1
        result_item: dict[str, Any] = {
            "index": index,
            "claim": claim,
            "asset_id": asset_id,
            "quote": quote,
            "ok": ok,
            "reason": "ok" if ok else "quote not found verbatim in asset text or fields",
            "matched_in": matched_in,
            "provenance": provenance,
        }
        if not ok:
            result_item["suggestions"] = _suggest_quotes(asset, quote)
        items.append(result_item)

    total = len(items)
    return {
        "total": total,
        "verified": verified,
        "failed": total - verified,
        "ratio": round(verified / total, 4) if total else 1.0,
        "items": items,
    }
