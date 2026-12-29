"""Any YAML, JSON or TOML file: one record asset with its keys and string leaves.

This is the floor for structured data. A file nobody else recognises still has
its keys and values searchable, and a caller can read the whole object back
from ``fields["data"]`` as long as it is small. Large objects are summarised by
their top-level keys instead of being stored whole.
"""

from __future__ import annotations

import hashlib
import json
import tomllib
from pathlib import Path
from typing import Any

import yaml

from ..contracts import AssetDraft, ExtractContext, Level
from .catalog import catalog_fields
from .rfauto_common import yaml_depth_error
from .rfauto_knowledge import _text

_MAX_DATA_CHARS = 60_000
_MAX_NODES = 100_000  # a document whose full walk costs more than this is summarised, not stored
_MAX_JSON_DEPTH = 200  # SQLite json_extract fails past 1000 nesting levels; cap well below that


def json_depth_error(text: str, max_depth: int = _MAX_JSON_DEPTH) -> str | None:
    """Return an error message if JSON text nests deeper than ``max_depth``; else None.

    Uses a single linear scan that skips string literals and escaped quotes so
    hostile deeply nested inputs (e.g. ``"[" * 2000``) are rejected before parsing
    or writing into SQLite ``assets.fields_json``.
    """
    depth = 0
    in_string = False
    escaped = False
    for ch in text:
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch in "{[":
            depth += 1
            if depth > max_depth:
                return f"JSON nested more than {max_depth} levels deep: not parsed"
        elif ch in "}]":
            if depth > 0:
                depth -= 1
    return None


def container_depth_error(data: Any, max_depth: int = _MAX_JSON_DEPTH) -> str | None:
    """Iterative container nesting depth guard matching ``max_depth``."""
    stack: list[tuple[Any, int]] = [(data, 0)]
    while stack:
        value, depth = stack.pop()
        if isinstance(value, dict):
            next_depth = depth + 1
            if next_depth > max_depth:
                return f"nested more than {max_depth} levels deep: not stored"
            for item in value.values():
                if isinstance(item, (dict, list, tuple)):
                    stack.append((item, next_depth))
        elif isinstance(value, (list, tuple)):
            next_depth = depth + 1
            if next_depth > max_depth:
                return f"nested more than {max_depth} levels deep: not stored"
            for item in value:
                if isinstance(item, (dict, list, tuple)):
                    stack.append((item, next_depth))
    return None


def _decode_bytes(data: bytes) -> str:
    """Decode structured text bytes with UTF-8 BOM stripping and UTF-32/UTF-16 endianness handling."""
    from ..textutil import decode_text_bytes

    return decode_text_bytes(data, errors="replace")


def load_structured(path: Path) -> tuple[Any, str | None]:
    """Parse by extension. Returns (data, error)."""
    ext = path.suffix.lower()
    try:
        if ext == ".json":
            text = _decode_bytes(path.read_bytes())
            deep = json_depth_error(text)
            if deep:
                return None, deep
            return json.loads(text), None
        if ext in (".yaml", ".yml"):
            text = _decode_bytes(path.read_bytes())
            deep = yaml_depth_error(text)
            if deep:
                return None, deep
            return yaml.safe_load(text), None
        if ext == ".toml":
            text = _decode_bytes(path.read_bytes())
            return tomllib.loads(text), None
    except (OSError, ValueError, RecursionError, yaml.YAMLError, tomllib.TOMLDecodeError) as exc:
        return None, f"{type(exc).__name__}: {exc}"
    return None, f"unsupported extension: {ext}"


def walk_cost(data: Any) -> int:
    """How many nodes a full serialisation would visit. Shared parts count every visit.

    YAML aliases let a small file name the same subtree again and again; a
    document like that costs nothing to parse but explodes when it is walked,
    so the cost is measured before anything walks it.
    """
    visited = 0
    pending = [data]
    while pending:
        value = pending.pop()
        visited += 1
        if visited > _MAX_NODES:
            return visited
        if isinstance(value, dict):
            pending.extend(value.values())
        elif isinstance(value, (list, tuple)):
            pending.extend(value)
    return visited


class StructuredDataConnector:
    id = "structured"
    version = "3"
    extensions = ("yaml", "yml", "json", "toml")

    def extract(self, ctx: ExtractContext) -> list[AssetDraft]:
        # The YAML parser in pure Python needs over a second per megabyte, so a
        # multi-megabyte YAML dump (it happens) is left as a catalog entry that
        # says why. JSON parses fast enough to get a higher limit.
        limit = (8 << 20) if ctx.file.ext == "json" else (2 << 20)
        if ctx.file.size > limit:
            raise ValueError(
                f"{ctx.file.size / 1e6:.1f} MB is above the {limit >> 20} MB limit for "
                f"parsing {ctx.file.ext} files; cataloged by name only"
            )
        data, error = load_structured(ctx.file.path)
        if error:
            raise ValueError(error)
        if data is None or not isinstance(data, (dict, list)):
            return []  # an empty document or a bare scalar: nothing to index
        top = data if isinstance(data, dict) else {str(index): item for index, item in enumerate(data[:50])}
        fields: dict[str, Any] = {
            **catalog_fields(ctx.file),
            "n_keys": len(data) if hasattr(data, "__len__") else 0,
            "top_keys": [str(key) for key in top][:300],
        }
        # Whole only when it is cheap to reach: a document whose walk explodes
        # (aliases/cycles) or nests past _MAX_JSON_DEPTH or whose text runs long
        # is summarised by its top keys.
        encoded: str | None = None
        if walk_cost(data) <= _MAX_NODES and container_depth_error(data) is None:
            try:
                encoded = json.dumps(data, ensure_ascii=False, default=str)
            except (TypeError, ValueError):
                encoded = None  # a value JSON cannot carry: summarised instead
            if encoded is not None and len(encoded) > _MAX_DATA_CHARS:
                encoded = None
        if encoded is not None:
            fields["data"] = json.loads(encoded)
        else:
            fields["data_omitted"] = "too large or too deeply shared to store whole; summarised by top_keys"
        return [
            AssetDraft(
                kind="record",
                title=ctx.file.name,
                locator="root",
                text=_text(ctx.file.name, top if encoded is not None else fields["top_keys"]),
                fields=fields,
                tags=["record", ctx.file.ext],
                level=Level.PARSED,
                evidence={"text_sha256": hashlib.sha256(
                    (encoded or ",".join(fields["top_keys"])).encode("utf-8", "replace")
                ).hexdigest()},
            )
        ]
