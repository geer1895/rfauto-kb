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
from .rfauto_knowledge import _text

_MAX_DATA_CHARS = 60_000


def load_structured(path: Path) -> tuple[Any, str | None]:
    """Parse by extension. Returns (data, error)."""
    ext = path.suffix.lower()
    try:
        if ext == ".json":
            return json.loads(path.read_text(encoding="utf-8")), None
        if ext in (".yaml", ".yml"):
            return yaml.safe_load(path.read_text(encoding="utf-8")), None
        if ext == ".toml":
            with open(path, "rb") as handle:
                return tomllib.load(handle), None
    except (OSError, ValueError) as exc:  # PyYAML and tomllib errors derive from ValueError
        return None, f"{type(exc).__name__}: {exc}"
    return None, f"unsupported extension: {ext}"


class StructuredDataConnector:
    id = "structured"
    version = "1"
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
        encoded = json.dumps(data, ensure_ascii=False, default=str)
        fields: dict[str, Any] = {
            **catalog_fields(ctx.file),
            "n_keys": len(data) if hasattr(data, "__len__") else 0,
            "top_keys": [str(key) for key in top][:300],
        }
        small = len(encoded) <= _MAX_DATA_CHARS
        if small:
            fields["data"] = json.loads(encoded)
        else:
            fields["data_omitted"] = f"{len(encoded):,} characters; summarised by top_keys"
        return [
            AssetDraft(
                kind="record",
                title=ctx.file.name,
                locator="root",
                text=_text(ctx.file.name, top if small else fields["top_keys"]),
                fields=fields,
                tags=["record", ctx.file.ext],
                level=Level.PARSED,
                evidence={"text_sha256": hashlib.sha256(encoded.encode("utf-8")).hexdigest()},
            )
        ]
