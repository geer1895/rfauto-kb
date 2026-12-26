"""PageIndex-style hierarchical document trees and opt-in RAPTOR summaries.

Builds deterministic section trees directly from ingested ``files`` and ``assets``
rows so agents can browse a compact table of contents (``browse_tree``) before
drilling down to verbatim source passages with citations (``drill_down``).

All tree structures, extracted metric mentions, and summaries are derived views
over already-stored records; nothing here invents physics or solver verdicts.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .ids import short_id
from .store import Store

_PREVIEW_MAX_CHARS = 140
_MAX_METRICS_PER_BUCKET = 12
_SUMMARY_SENTENCE_MAX_CHARS = 240

_RE_FREQ = re.compile(
    r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*(GHz|MHz)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_RE_DB = re.compile(
    r"(?<![A-Za-z0-9.])([+-]?\d+(?:\.\d+)?)\s*(dB[imrc]?)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_RE_IMPEDANCE = re.compile(
    r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*(Ω|ohms?(?![A-Za-z0-9]))",
    re.IGNORECASE,
)
_RE_DIM_MM = re.compile(
    r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*(mm)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_RE_SENTENCE_SPLIT = re.compile(r"(?<=[.!?。！？])\s+")


def _decode_fields(raw: Any) -> dict[str, Any]:
    if not raw:
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _compact_whitespace(text: str) -> str:
    return " ".join(text.split())


def _make_preview(text: str, limit: int = _PREVIEW_MAX_CHARS) -> str:
    compact = _compact_whitespace(text)
    if len(compact) <= limit:
        return compact
    if limit <= 1:
        return compact[:limit]
    return compact[: limit - 1].rstrip() + "…"


def _first_sentence(text: str, limit: int = _SUMMARY_SENTENCE_MAX_CHARS) -> str:
    compact = _compact_whitespace(text)
    if not compact:
        return ""
    parts = _RE_SENTENCE_SPLIT.split(compact, maxsplit=1)
    first = parts[0].strip() if parts else compact
    if len(first) <= limit:
        return first
    return first[: limit - 1].rstrip() + "…"


def _collect_field_strings(obj: Any, out: list[str], depth: int = 0) -> None:
    if depth > 4 or obj is None:
        return
    if isinstance(obj, str):
        stripped = obj.strip()
        if stripped:
            out.append(stripped)
    elif isinstance(obj, dict):
        for val in obj.values():
            _collect_field_strings(val, out, depth + 1)
    elif isinstance(obj, (list, tuple)):
        for item in obj[:50]:
            _collect_field_strings(item, out, depth + 1)


def _dedupe_cap(items: list[str], limit: int = _MAX_METRICS_PER_BUCKET) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        norm = item.lower()
        if norm in seen:
            continue
        seen.add(norm)
        out.append(item)
        if len(out) >= limit:
            break
    return out


def extract_key_metrics(text: str, fields: dict[str, Any] | None = None) -> dict[str, list[str]]:
    """Extract recorded RF metric mentions strictly from stored text/fields."""
    chunks: list[str] = []
    if text:
        chunks.append(text)
    if fields:
        _collect_field_strings(fields, chunks)
    blob = "\n".join(chunks)
    if not blob:
        return {}

    freqs = [f"{m.group(1)} {m.group(2)}" for m in _RE_FREQ.finditer(blob)]
    dbs = [f"{m.group(1)} {m.group(2)}" for m in _RE_DB.finditer(blob)]
    imps = [f"{m.group(1)} {m.group(2)}" for m in _RE_IMPEDANCE.finditer(blob)]
    dims = [f"{m.group(1)} mm" for m in _RE_DIM_MM.finditer(blob)]

    out: dict[str, list[str]] = {}
    if freqs:
        out["frequencies"] = _dedupe_cap(freqs)
    if dbs:
        out["db_values"] = _dedupe_cap(dbs)
    if imps:
        out["impedances"] = _dedupe_cap(imps)
    if dims:
        out["dimensions"] = _dedupe_cap(dims)
    return out


def _merge_metrics(dicts: list[dict[str, list[str]]]) -> dict[str, list[str]]:
    merged: dict[str, list[str]] = {}
    for bucket in ("frequencies", "db_values", "impedances", "dimensions"):
        vals: list[str] = []
        for entry in dicts:
            vals.extend(entry.get(bucket, ()))
        if vals:
            merged[bucket] = _dedupe_cap(vals)
    return merged


def _format_metrics_inline(metrics: dict[str, list[str]]) -> str:
    parts: list[str] = []
    for key in ("frequencies", "db_values", "impedances", "dimensions"):
        vals = metrics.get(key)
        if vals:
            parts.append(", ".join(vals[:3]))
    return "; ".join(parts)


def _heading_path_for(
    title: str,
    fields: dict[str, Any],
    locator: str,
    kind: str,
) -> list[str]:
    raw_hp = fields.get("heading_path")
    if isinstance(raw_hp, (list, tuple)):
        cleaned = [str(item).strip() for item in raw_hp if str(item).strip()]
        if cleaned:
            return cleaned
    if title:
        split = [part.strip() for part in title.split(" > ") if part.strip()]
        if split:
            return split
    fallback = (locator or kind or "untitled").strip()
    return [fallback]


def _has_tree_summaries_table(store: Store) -> bool:
    row = store.conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'tree_summaries'"
    ).fetchone()
    return row is not None


def _load_file_header(store: Store, file_id: str) -> dict[str, Any] | None:
    row = store.conn.execute(
        "SELECT f.file_id, f.rel_path, f.root_id, r.name AS root_name "
        "FROM files f LEFT JOIN roots r ON r.id = f.root_id "
        "WHERE f.file_id = ?",
        (file_id,),
    ).fetchone()
    if row is None:
        return None
    return {
        "file_id": row["file_id"],
        "rel_path": row["rel_path"],
        "root_name": row["root_name"] or row["root_id"] or "",
    }


def _load_file_assets(store: Store, file_id: str) -> list[dict[str, Any]]:
    rows = store.conn.execute(
        "SELECT fa.ordinal, a.asset_id, a.kind, a.title, a.text, a.fields_json, a.locator "
        "FROM file_assets fa "
        "JOIN assets a ON a.asset_id = fa.asset_id "
        "WHERE fa.file_id = ? "
        "ORDER BY fa.ordinal ASC, a.asset_id ASC",
        (file_id,),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        fields = _decode_fields(row["fields_json"])
        ord_raw = fields.get("ordinal")
        asset_ordinal = int(ord_raw) if isinstance(ord_raw, int) and not isinstance(ord_raw, bool) else int(row["ordinal"])
        out.append({
            "ordinal": int(row["ordinal"]),
            "asset_ordinal": asset_ordinal,
            "asset_id": str(row["asset_id"]),
            "kind": str(row["kind"] or ""),
            "title": str(row["title"] or ""),
            "text": str(row["text"] or ""),
            "fields": fields,
            "locator": str(row["locator"] or ""),
        })
    return out


@dataclass
class _DraftNode:
    path: tuple[str, ...]
    title: str
    section_order: list[tuple[str, ...]] = field(default_factory=list)
    children_map: dict[str, _DraftNode] = field(default_factory=dict)
    assets: list[dict[str, Any]] = field(default_factory=list)


def _node_id_for_path(file_id: str, path: tuple[str, ...]) -> str:
    return short_id("tree", file_id, *path)


def _node_id_for_leaf(
    file_id: str,
    path: tuple[str, ...],
    asset_id: str,
    locator: str,
    ordinal: int,
) -> str:
    return short_id("tree", file_id, *path, asset_id, locator, ordinal)


def _leaf_title(parent_title: str, asset: dict[str, Any], index: int) -> str:
    raw_title = asset["title"].strip()
    if raw_title and " > " in raw_title:
        tail = raw_title.split(" > ")[-1].strip()
        if tail and tail != parent_title:
            return tail
    elif raw_title and raw_title != parent_title:
        return raw_title
    if asset["locator"]:
        return asset["locator"]
    if asset["kind"]:
        return f"{asset['kind']} #{index + 1}"
    return f"item #{index + 1}"


def _materialize_node(
    file_id: str,
    draft: _DraftNode,
    parent_node_id: str,
    level: int,
    summaries_by_node: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    has_subsections = bool(draft.children_map)
    n_assets = len(draft.assets)

    # Single asset with no subsections merges cleanly onto the heading node.
    if not has_subsections and n_assets == 1:
        asset = draft.assets[0]
        node_id = _node_id_for_path(file_id, draft.path)
        metrics = extract_key_metrics(asset["text"], asset["fields"])
        saved = summaries_by_node.get(node_id)
        return {
            "node_id": node_id,
            "parent_node_id": parent_node_id,
            "level": level,
            "title": draft.title,
            "path": list(draft.path),
            "kind": asset["kind"],
            "locator": asset["locator"],
            "ordinal": asset["ordinal"],
            "asset_id": asset["asset_id"],
            "char_count": len(asset["text"]),
            "preview": _make_preview(asset["text"]),
            "key_metrics": metrics,
            "summary": str(saved["summary"]) if saved else "",
            "summary_model": str(saved["model"]) if saved else "",
            "child_count": 0,
            "children": [],
        }

    node_id = _node_id_for_path(file_id, draft.path)
    children: list[dict[str, Any]] = []

    for idx, asset in enumerate(draft.assets):
        leaf_id = _node_id_for_leaf(
            file_id, draft.path, asset["asset_id"], asset["locator"], asset["ordinal"]
        )
        metrics = extract_key_metrics(asset["text"], asset["fields"])
        saved = summaries_by_node.get(leaf_id)
        title = _leaf_title(draft.title, asset, idx)
        children.append({
            "node_id": leaf_id,
            "parent_node_id": node_id,
            "level": level + 1,
            "title": title,
            "path": [*draft.path, title],
            "kind": asset["kind"],
            "locator": asset["locator"],
            "ordinal": asset["ordinal"],
            "asset_id": asset["asset_id"],
            "char_count": len(asset["text"]),
            "preview": _make_preview(asset["text"]),
            "key_metrics": metrics,
            "summary": str(saved["summary"]) if saved else "",
            "summary_model": str(saved["model"]) if saved else "",
            "child_count": 0,
            "children": [],
        })

    for sub_draft in draft.children_map.values():
        children.append(
            _materialize_node(file_id, sub_draft, node_id, level + 1, summaries_by_node)
        )

    total_chars = sum(int(child["char_count"]) for child in children)
    merged_metrics = _merge_metrics([child["key_metrics"] for child in children])
    first_preview = next((c["preview"] for c in children if c.get("preview")), "")
    first_locator = next((c["locator"] for c in children if c.get("locator")), "")
    first_ordinal = next((c["ordinal"] for c in children if c.get("ordinal") is not None), None)
    saved = summaries_by_node.get(node_id)

    return {
        "node_id": node_id,
        "parent_node_id": parent_node_id,
        "level": level,
        "title": draft.title,
        "path": list(draft.path),
        "kind": "section",
        "locator": first_locator,
        "ordinal": first_ordinal,
        "asset_id": "",
        "char_count": total_chars,
        "preview": _make_preview(first_preview) if first_preview else "",
        "key_metrics": merged_metrics,
        "summary": str(saved["summary"]) if saved else "",
        "summary_model": str(saved["model"]) if saved else "",
        "child_count": len(children),
        "children": children,
    }


def build_document_tree(store: Store, file_id: str) -> dict[str, Any]:
    """Build a deterministic hierarchical document tree for one ingested file."""
    header = _load_file_header(store, file_id)
    if header is None:
        return {
            "file_id": file_id,
            "rel_path": "",
            "root_name": "",
            "n_assets": 0,
            "tree": [],
            "found": False,
            "derived": True,
            "not_a_solver_result": True,
        }

    assets = _load_file_assets(store, file_id)
    summaries_by_node: dict[str, dict[str, Any]] = {}
    if _has_tree_summaries_table(store):
        for row in store.tree_summaries_for_file(file_id):
            summaries_by_node[str(row["node_id"])] = row

    root_nodes: dict[str, _DraftNode] = {}
    for asset in assets:
        hp = _heading_path_for(asset["title"], asset["fields"], asset["locator"], asset["kind"])
        head = hp[0]
        if head not in root_nodes:
            root_nodes[head] = _DraftNode(path=(head,), title=head)
        cur = root_nodes[head]
        for segment in hp[1:]:
            if segment not in cur.children_map:
                cur.children_map[segment] = _DraftNode(
                    path=(*cur.path, segment),
                    title=segment,
                )
            cur = cur.children_map[segment]
        cur.assets.append(asset)

    tree = [
        _materialize_node(file_id, draft, "", 0, summaries_by_node)
        for draft in root_nodes.values()
    ]
    return {
        "file_id": header["file_id"],
        "rel_path": header["rel_path"],
        "root_name": header["root_name"],
        "n_assets": len(assets),
        "tree": tree,
        "derived": True,
        "not_a_solver_result": True,
    }


def _prune_skeleton(node: dict[str, Any], max_depth: int) -> dict[str, Any]:
    level = int(node["level"])
    can_descend = (level + 1) < max_depth
    raw_children = node.get("children") or []
    pruned_children = [_prune_skeleton(c, max_depth) for c in raw_children] if can_descend else []
    return {
        "node_id": node["node_id"],
        "title": node["title"],
        "level": level,
        "kind": node["kind"],
        "locator": node["locator"],
        "asset_id": node["asset_id"],
        "char_count": node["char_count"],
        "child_count": node["child_count"],
        "truncated_children": bool(raw_children) and not can_descend,
        "key_metrics": node["key_metrics"],
        "summary": node["summary"],
        "summary_model": node["summary_model"],
        "children": pruned_children,
    }


def browse_tree(
    store: Store,
    *,
    file_id: str | None = None,
    path_query: str | None = None,
    max_depth: int = 3,
    limit_files: int = 10,
    include_nda: bool = False,
) -> dict[str, Any]:
    """Inspect compact TOC skeletons without loading full chunk bodies."""
    from .causal_graph import nda_file_ids

    depth_limit = max(1, int(max_depth))
    cap = max(1, int(limit_files))
    blocked_files = set() if include_nda else nda_file_ids(store)

    if file_id:
        file_ids = [] if str(file_id) in blocked_files else [file_id]
    elif path_query is not None and path_query.strip():
        pattern = f"%{path_query.strip()}%"
        rows = store.conn.execute(
            "SELECT f.file_id FROM files f "
            "WHERE f.rel_path LIKE ? AND f.n_assets > 0 "
            "ORDER BY f.rel_path ASC",
            (pattern,),
        ).fetchall()
        file_ids = [str(r["file_id"]) for r in rows if str(r["file_id"]) not in blocked_files][:cap]
    else:
        rows = store.conn.execute(
            "SELECT f.file_id FROM files f "
            "WHERE f.n_assets > 0 "
            "ORDER BY f.rel_path ASC",
        ).fetchall()
        file_ids = [str(r["file_id"]) for r in rows if str(r["file_id"]) not in blocked_files][:cap]

    results: list[dict[str, Any]] = []
    for fid in file_ids:
        doc = build_document_tree(store, fid)
        if doc.get("found") is False:
            continue
        results.append({
            "file_id": doc["file_id"],
            "rel_path": doc["rel_path"],
            "root_name": doc["root_name"],
            "n_assets": doc["n_assets"],
            "tree": [_prune_skeleton(node, depth_limit) for node in doc["tree"]],
            "derived": True,
            "not_a_solver_result": True,
        })

    return {
        "files": results,
        "count": len(results),
        "max_depth": depth_limit,
        "derived": True,
        "not_a_solver_result": True,
    }


def _find_node(
    nodes: list[dict[str, Any]],
    *,
    node_id: str | None = None,
    locator: str | None = None,
) -> dict[str, Any] | None:
    for node in nodes:
        if node_id and node["node_id"] == node_id:
            return node
        if not node_id and locator and node["locator"] == locator:
            return node
        found = _find_node(node.get("children") or [], node_id=node_id, locator=locator)
        if found is not None:
            return found
    return None


def _collect_asset_ids(node: dict[str, Any], include_children: bool) -> list[str]:
    ids: list[str] = []
    seen: set[str] = set()

    def _visit(cur: dict[str, Any]) -> None:
        aid = cur.get("asset_id") or ""
        if aid and aid not in seen:
            seen.add(aid)
            ids.append(aid)
        if include_children:
            for child in cur.get("children") or []:
                _visit(child)

    _visit(node)
    return ids


def drill_down(
    store: Store,
    *,
    file_id: str,
    node_id: str | None = None,
    locator: str | None = None,
    include_children: bool = True,
    max_chars: int = 4000,
    include_nda: bool = False,
) -> dict[str, Any]:
    """Return verbatim stored text and citations for a selected tree node."""
    budget = max(0, int(max_chars))
    if not include_nda:
        from .causal_graph import nda_file_ids

        if str(file_id) in nda_file_ids(store):
            return {
                "file_id": file_id,
                "rel_path": "",
                "root_name": "",
                "found": False,
                "error": f"file not found: {file_id}",
                "text": "",
                "chunks": [],
                "citations": [],
                "total_chars": 0,
                "returned_chars": 0,
                "max_chars": budget,
                "truncated": False,
                "derived": True,
                "not_a_solver_result": True,
            }
    if not node_id and not locator:
        return {
            "file_id": file_id,
            "found": False,
            "error": "node_id or locator is required",
            "text": "",
            "chunks": [],
            "citations": [],
            "total_chars": 0,
            "returned_chars": 0,
            "max_chars": budget,
            "truncated": False,
            "derived": True,
            "not_a_solver_result": True,
        }

    doc = build_document_tree(store, file_id)
    if doc.get("found") is False:
        return {
            "file_id": file_id,
            "rel_path": "",
            "root_name": "",
            "found": False,
            "error": f"file not found: {file_id}",
            "text": "",
            "chunks": [],
            "citations": [],
            "total_chars": 0,
            "returned_chars": 0,
            "max_chars": budget,
            "truncated": False,
            "derived": True,
            "not_a_solver_result": True,
        }

    target = _find_node(doc["tree"], node_id=node_id, locator=locator)
    if target is None:
        return {
            "file_id": doc["file_id"],
            "rel_path": doc["rel_path"],
            "root_name": doc["root_name"],
            "found": False,
            "error": f"node not found (node_id={node_id!r}, locator={locator!r})",
            "text": "",
            "chunks": [],
            "citations": [],
            "total_chars": 0,
            "returned_chars": 0,
            "max_chars": budget,
            "truncated": False,
            "derived": True,
            "not_a_solver_result": True,
        }

    asset_ids = _collect_asset_ids(target, include_children=include_children)
    if not asset_ids:
        return {
            "file_id": doc["file_id"],
            "rel_path": doc["rel_path"],
            "root_name": doc["root_name"],
            "node_id": target["node_id"],
            "title": target["title"],
            "locator": target["locator"],
            "include_children": include_children,
            "found": True,
            "text": "",
            "chunks": [],
            "citations": [],
            "total_chars": 0,
            "returned_chars": 0,
            "max_chars": budget,
            "truncated": False,
            "derived": True,
            "not_a_solver_result": True,
        }

    marks = ",".join("?" * len(asset_ids))
    rows = store.conn.execute(
        f"SELECT asset_id, kind, title, text, locator FROM assets WHERE asset_id IN ({marks})",
        tuple(asset_ids),
    ).fetchall()
    by_id = {str(r["asset_id"]): r for r in rows}

    ordered_rows = [by_id[aid] for aid in asset_ids if aid in by_id]
    full_texts = [str(r["text"] or "") for r in ordered_rows]
    separator = "\n\n"
    total_chars = sum(len(t) for t in full_texts) + separator_len(len(full_texts), separator)

    chunks: list[dict[str, Any]] = []
    citations: list[dict[str, Any]] = []
    parts: list[str] = []
    used = 0
    truncated = False

    for idx, row in enumerate(ordered_rows):
        body = str(row["text"] or "")
        sep_cost = len(separator) if idx > 0 else 0
        remaining = budget - used - sep_cost
        if remaining <= 0:
            truncated = True
            break
        if len(body) > remaining:
            piece = body[:remaining]
            truncated = True
        else:
            piece = body
        if idx > 0:
            parts.append(separator)
            used += sep_cost
        parts.append(piece)
        used += len(piece)
        chunk = {
            "asset_id": str(row["asset_id"]),
            "rel_path": doc["rel_path"],
            "root_name": doc["root_name"],
            "locator": str(row["locator"] or ""),
            "title": str(row["title"] or ""),
            "kind": str(row["kind"] or ""),
            "text": piece,
            "truncated": len(piece) < len(body),
        }
        chunks.append(chunk)
        citations.append({
            "asset_id": chunk["asset_id"],
            "rel_path": doc["rel_path"],
            "root_name": doc["root_name"],
            "locator": chunk["locator"],
            "title": chunk["title"],
        })
        if truncated:
            break

    combined_text = "".join(parts)
    if total_chars > len(combined_text):
        truncated = True

    return {
        "file_id": doc["file_id"],
        "rel_path": doc["rel_path"],
        "root_name": doc["root_name"],
        "node_id": target["node_id"],
        "title": target["title"],
        "locator": target["locator"],
        "include_children": include_children,
        "found": True,
        "text": combined_text,
        "chunks": chunks,
        "citations": citations,
        "total_chars": total_chars,
        "returned_chars": len(combined_text),
        "max_chars": budget,
        "truncated": truncated,
        "derived": True,
        "not_a_solver_result": True,
    }


def separator_len(count: int, separator: str) -> int:
    return (count - 1) * len(separator) if count > 1 else 0


def _extractive_leaf_summary(title: str, text: str, metrics: dict[str, list[str]]) -> str:
    lead = _first_sentence(text) or title
    metric_note = _format_metrics_inline(metrics)
    if metric_note:
        return f"{lead} [metrics: {metric_note}]"
    return lead


def _extractive_section_summary(
    title: str,
    child_titles: list[str],
    child_summaries: list[str],
    metrics: dict[str, list[str]],
) -> str:
    parts: list[str] = []
    if child_titles:
        shown = ", ".join(child_titles[:6])
        if len(child_titles) > 6:
            shown += f", +{len(child_titles) - 6} more"
        parts.append(f"{title}: {shown}.")
    else:
        parts.append(f"{title}.")
    first_child = next((s for s in child_summaries if s), "")
    if first_child:
        lead = _first_sentence(first_child, limit=140)
        if lead:
            parts.append(lead)
    metric_note = _format_metrics_inline(metrics)
    if metric_note:
        parts.append(f"[metrics: {metric_note}]")
    return " ".join(parts)


def build_raptor_summaries(
    store: Store,
    file_id: str,
    *,
    chat_fn: Callable[[str], str] | None = None,
    model_name: str = "",
    extractive_fallback: bool = True,
) -> dict[str, Any]:
    """Generate and persist bottom-up hierarchical summaries for a file's tree.

    Calls ``chat_fn(prompt)`` only when explicitly provided. When omitted and
    ``extractive_fallback=True``, builds deterministic extractive summaries
    tagged ``model="extractive-v1"``. Never performs network or LLM calls itself.
    """
    doc = build_document_tree(store, file_id)
    if doc.get("found") is False:
        return {
            "file_id": file_id,
            "rel_path": "",
            "found": False,
            "nodes_summarized": 0,
            "model": "",
            "summaries": [],
            "derived": True,
            "not_a_solver_result": True,
        }

    if chat_fn is None and not extractive_fallback:
        return {
            "file_id": doc["file_id"],
            "rel_path": doc["rel_path"],
            "nodes_summarized": 0,
            "model": "",
            "summaries": [],
            "derived": True,
            "not_a_solver_result": True,
        }

    used_model = (model_name or "custom-chat") if chat_fn is not None else "extractive-v1"

    asset_texts: dict[str, str] = {}
    for row in _load_file_assets(store, file_id):
        asset_texts[row["asset_id"]] = row["text"]

    saved: list[dict[str, Any]] = []

    def _summarize_node(node: dict[str, Any]) -> tuple[str, list[str]]:
        children = node.get("children") or []
        child_titles: list[str] = []
        child_summaries: list[str] = []
        descendant_assets: list[str] = []
        seen_assets: set[str] = set()

        own_asset = node.get("asset_id") or ""
        if own_asset:
            seen_assets.add(own_asset)
            descendant_assets.append(own_asset)

        for child in children:
            c_summary, c_assets = _summarize_node(child)
            child_titles.append(str(child["title"]))
            if c_summary:
                child_summaries.append(c_summary)
            for aid in c_assets:
                if aid not in seen_assets:
                    seen_assets.add(aid)
                    descendant_assets.append(aid)

        title = str(node["title"])
        metrics = node.get("key_metrics") or {}
        if not children:
            text = asset_texts.get(own_asset, "")
            if chat_fn is not None:
                prompt = (
                    f"Summarize section '{title}' faithfully in 1-2 sentences using only "
                    f"recorded facts. Do not invent numbers or verdicts.\n\n{text[:3000]}"
                )
                summary = str(chat_fn(prompt)).strip()
            else:
                summary = _extractive_leaf_summary(title, text, metrics)
        else:
            if chat_fn is not None:
                bullets = "\n".join(
                    f"- {ct}: {cs}" for ct, cs in zip(child_titles, child_summaries, strict=False)
                )
                prompt = (
                    f"Synthesize a concise 1-2 sentence summary for section '{title}' "
                    f"from its subsections only. Do not invent numbers.\n\n{bullets[:3500]}"
                )
                summary = str(chat_fn(prompt)).strip()
            else:
                summary = _extractive_section_summary(title, child_titles, child_summaries, metrics)

        if summary:
            store.upsert_tree_summary(
                node["node_id"],
                doc["file_id"],
                parent_node_id=node.get("parent_node_id", ""),
                level=int(node["level"]),
                title=title,
                summary=summary,
                child_asset_ids=descendant_assets,
                metrics=metrics,
                model=used_model,
            )
            saved.append({
                "node_id": node["node_id"],
                "parent_node_id": node.get("parent_node_id", ""),
                "level": int(node["level"]),
                "title": title,
                "summary": summary,
                "child_asset_ids": descendant_assets,
                "metrics": metrics,
                "model": used_model,
            })

        return summary, descendant_assets

    for root_node in doc["tree"]:
        _summarize_node(root_node)

    store.commit()
    return {
        "file_id": doc["file_id"],
        "rel_path": doc["rel_path"],
        "nodes_summarized": len(saved),
        "model": used_model,
        "summaries": saved,
        "derived": True,
        "not_a_solver_result": True,
    }
