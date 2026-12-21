"""CJK-aware token estimation and progressive compaction for MCP tool payloads.

Pure standard library implementation with zero optional dependencies. When a tool
result exceeds a caller's ``max_tokens`` budget, long prose fields inside list
items are trimmed first, then trailing items are dropped from primary list
fields while preserving required schema keys, provenance fields, and citations
whenever possible.
"""

from __future__ import annotations

import copy
import json
import math
import re
from typing import Any

_CJK_RE = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")

_TRIM_TEXT_FIELDS = ("text", "snippet", "preview", "body")

_PAGEABLE_LIST_FIELDS = (
    "hits",
    "items",
    "points",
    "candidates",
    "analogs",
    "archetypes",
    "entries",
    "neighbors",
)

_AUX_LIST_FIELDS = ("warnings", "resource_links")

_CITATION_LIST_FIELDS = ("evidence", "citations")

_PRIMARY_LIST_FIELDS = _PAGEABLE_LIST_FIELDS + _AUX_LIST_FIELDS + _CITATION_LIST_FIELDS

_DEFAULT_TEXT_MAX_CHARS = 240


def estimate_tokens(obj: Any) -> int:
    """Estimate token count for a string or JSON-serializable object.

    Uses a CJK-aware heuristic: CJK ideographs count at roughly ``1 / 1.5``
    tokens per character and non-CJK characters at roughly ``1 / 4.0`` tokens
    per character. Empty strings and ``None`` return ``0``; any other non-empty
    value returns at least ``1``.
    """
    if obj is None:
        return 0
    if isinstance(obj, str):
        if not obj:
            return 0
        text = obj
    else:
        text = json.dumps(obj, ensure_ascii=False, separators=(",", ":"), default=str)
        if not text:
            return 0
    cjk_chars = len(_CJK_RE.findall(text))
    other_chars = len(text) - cjk_chars
    return max(1, math.ceil((cjk_chars / 1.5) + (other_chars / 4.0)))


def _trim_text(value: str, max_chars: int = _DEFAULT_TEXT_MAX_CHARS) -> tuple[str, bool]:
    if len(value) <= max_chars:
        return value, False
    if max_chars <= 1:
        return "…", True
    return value[: max_chars - 1] + "…", True


def _trim_list_items_text(items: list[Any], max_chars: int = _DEFAULT_TEXT_MAX_CHARS) -> bool:
    changed = False
    for item in items:
        if isinstance(item, dict):
            for field_name in _TRIM_TEXT_FIELDS:
                val = item.get(field_name)
                if isinstance(val, str):
                    trimmed, did_trim = _trim_text(val, max_chars=max_chars)
                    if did_trim:
                        item[field_name] = trimmed
                        changed = True
    return changed


def _shrink_list_to_budget(
    data: dict[str, Any],
    key: str,
    budget: int,
    *,
    min_keep: int,
) -> None:
    """Drop items from the tail of ``data[key]`` until payload fits ``budget``."""
    items = data.get(key)
    if not isinstance(items, list) or len(items) <= min_keep:
        return
    if estimate_tokens(data) <= budget:
        return

    full = list(items)
    lo = min_keep
    hi = len(full)
    best = min_keep

    # Fast check at lower bound so we don't binary-search pointlessly when unreachable.
    data[key] = full[:min_keep]
    if estimate_tokens(data) > budget:
        return

    while lo <= hi:
        mid = (lo + hi) // 2
        data[key] = full[:mid]
        if estimate_tokens(data) <= budget:
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1
    data[key] = full[:best]


def apply_token_budget(
    payload: dict[str, Any],
    *,
    max_tokens: int | None = None,
    cursor: int = 0,
) -> dict[str, Any]:
    """Compact ``payload`` to stay within ``max_tokens`` when exceeded.

    When ``max_tokens`` is ``None``, ``<= 0``, or already satisfied, ``payload``
    is returned untouched without adding a ``_budget`` block. Otherwise a deep
    copy is compacted by trimming long text fields in list items to 240 chars
    and slicing primary list fields from ``cursor`` while preserving required
    top-level schema keys (``ok``, ``total``, ``derived``,
    ``not_a_solver_result``, ``error``), ``asset_id``, ``files``, ``title``,
    and numeric summaries.
    """
    if max_tokens is None:
        return payload
    budget = int(max_tokens)
    if budget <= 0:
        return payload
    if not isinstance(payload, dict):
        return payload
    if estimate_tokens(payload) <= budget:
        return payload

    data = copy.deepcopy(payload)
    start = max(0, int(cursor))

    original_lengths: dict[str, int] = {
        key: len(data[key])
        for key in _PRIMARY_LIST_FIELDS
        if isinstance(data.get(key), list)
    }

    # Identify the primary pageable list for cursor pagination.
    primary_key: str | None = None
    for candidate in _PAGEABLE_LIST_FIELDS:
        if original_lengths.get(candidate, 0) > 0:
            primary_key = candidate
            break
    if primary_key is None:
        for candidate in _PRIMARY_LIST_FIELDS:
            if original_lengths.get(candidate, 0) > 0:
                primary_key = candidate
                break

    # Attach placeholder metadata so budget checks include its footprint.
    budget_meta: dict[str, Any] = {
        "max_tokens": budget,
        "estimated_tokens": budget,
        "truncated": True,
        "cursor": start,
        "next_cursor": None,
        "omitted_items": 0,
    }
    data["_budget"] = budget_meta

    # Stage 1: Trim long prose fields inside list items to <= 240 chars.
    for key in _PRIMARY_LIST_FIELDS:
        val = data.get(key)
        if isinstance(val, list):
            _trim_list_items_text(val, max_chars=_DEFAULT_TEXT_MAX_CHARS)

    # Apply starting cursor to the primary pageable list before tail trimming.
    if primary_key is not None and start > 0:
        src = data[primary_key]
        data[primary_key] = src[start:]

    # Stage 2: Drop tail items from secondary/primary/citation lists if still over budget.
    if estimate_tokens(data) > budget:
        # Auxiliary lists (warnings) may shrink to 0 before touching hits/citations.
        for key in _AUX_LIST_FIELDS:
            if key in original_lengths and key != primary_key:
                _shrink_list_to_budget(data, key, budget, min_keep=0)

    if estimate_tokens(data) > budget:
        # Primary pageable lists keep at least 1 item when possible.
        for key in _PAGEABLE_LIST_FIELDS:
            if key in original_lengths:
                min_keep = 1 if len(data[key]) > 0 else 0
                _shrink_list_to_budget(data, key, budget, min_keep=min_keep)

    if estimate_tokens(data) > budget:
        # Citation/evidence lists are compacted last and keep at least 1 item when possible.
        for key in _CITATION_LIST_FIELDS:
            if key in original_lengths:
                min_keep = 1 if len(data[key]) > 0 else 0
                _shrink_list_to_budget(data, key, budget, min_keep=min_keep)

    if estimate_tokens(data) > budget:
        # Last resort: trim long top-level prose fields (never touching schema/provenance keys).
        for field_name in _TRIM_TEXT_FIELDS:
            val = data.get(field_name)
            if isinstance(val, str):
                trimmed, did_trim = _trim_text(val, max_chars=_DEFAULT_TEXT_MAX_CHARS)
                if did_trim:
                    data[field_name] = trimmed

    omitted_items = 0
    for key, orig_len in original_lengths.items():
        current_len = len(data.get(key, []))
        omitted_items += max(0, orig_len - current_len)

    next_cursor: int | None = None
    if primary_key is not None:
        orig_len = original_lengths[primary_key]
        kept_len = len(data.get(primary_key, []))
        if start + kept_len < orig_len:
            next_cursor = start + kept_len

    budget_meta["next_cursor"] = next_cursor
    budget_meta["omitted_items"] = omitted_items
    budget_meta["estimated_tokens"] = estimate_tokens(data)
    budget_meta["estimated_tokens"] = estimate_tokens(data)
    return data
