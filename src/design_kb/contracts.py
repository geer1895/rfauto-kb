"""Stable contracts between the core and connectors.

Nothing in this module knows about any particular file format. A connector
receives one :class:`ExtractContext` per file and yields :class:`AssetDraft`
objects; it never touches the database, never writes next to the source file,
and must not compute physics. It only reports what the file records.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import IntEnum
from pathlib import Path
from typing import Any, Protocol, runtime_checkable


class Level(IntEnum):
    """How far a file was understood. Each level presupposes the one before."""

    CATALOG = 0  # registered only: findable, contents unread
    PARSED = 1  # structure parsed deterministically
    TOOL = 2  # metadata read through a vendor tool, on a copy
    DOCUMENT = 3  # headings, paragraphs, tables, figures with page references
    SEMANTIC = 4  # model-assisted description or extraction, evidence attached


@dataclass(frozen=True)
class FileRecord:
    """One file to process: a real path on disk plus where it came from."""

    path: Path
    rel_path: str  # posix-style, relative to the root; "a.zip#b/c.pdf" for members
    name: str
    ext: str  # lowercase, no dot
    size: int
    mtime_ns: int
    content_sha256: str
    root_id: str
    root_path: Path
    container: str | None = None  # archive rel_path when this is a member
    depth: int = 0
    siblings: tuple[str, ...] = ()


@dataclass
class AssetDraft:
    """What a connector reports about one part of a file."""

    kind: str
    title: str
    locator: str = ""  # where this sits inside the file (page, heading path, key)
    text: str = ""  # searchable text
    fields: dict[str, Any] = field(default_factory=dict)  # structured data, JSON-safe
    tags: list[str] = field(default_factory=list)
    level: Level = Level.PARSED
    method: str = "deterministic"  # deterministic | tool | ocr | llm
    evidence: dict[str, Any] = field(default_factory=dict)
    parent: str | None = None  # locator of the parent asset in the same file
    asset_id: str | None = None  # optional stable id chosen by the connector


class ExtractContext:
    """Everything a connector may touch while processing one file.

    The source file is opened read-only. Persistent by-products (rendered
    pages, extracted figures, OCR text) go under ``derived_dir`` inside the
    library; ``work_dir`` is scratch and is deleted afterwards.
    """

    def __init__(
        self,
        file: FileRecord,
        work_dir: Path,
        derived_dir: Path,
        settings: dict[str, Any],
        logger: logging.Logger | None = None,
    ) -> None:
        self.file = file
        self.work_dir = Path(work_dir)
        self.derived_dir = Path(derived_dir)
        self.settings = settings
        self.logger = logger or logging.getLogger("design_kb.connector")

    def read_bytes(self, limit: int | None = None) -> bytes:
        with open(self.file.path, "rb") as handle:
            return handle.read() if limit is None else handle.read(limit)

    def read_text(
        self, encoding: str = "utf-8", errors: str = "replace", limit: int | None = None
    ) -> str:
        data = self.read_bytes(limit)
        if data.startswith(b"\xef\xbb\xbf"):
            data = data[3:]
        return data.decode(encoding, errors=errors)

    def save_derived(self, name: str, data: bytes | str) -> str:
        """Persist a by-product under the library; returns its relative path."""
        target = (self.derived_dir / name).resolve()
        root = self.derived_dir.resolve()
        if root != target and root not in target.parents:
            raise ValueError(f"derived path escapes the library: {name}")
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(data, str):
            target.write_text(data, encoding="utf-8")
        else:
            target.write_bytes(data)
        return target.relative_to(root).as_posix()


@runtime_checkable
class Connector(Protocol):
    """Turns one file into asset drafts."""

    id: str
    version: str
    extensions: tuple[str, ...]

    def extract(self, ctx: ExtractContext) -> Iterable[AssetDraft]: ...


@runtime_checkable
class ContainerExpander(Protocol):
    """Unpacks an archive into a scratch directory for recursive processing."""

    id: str
    version: str
    extensions: tuple[str, ...]

    def expand(self, ctx: ExtractContext) -> Iterable[tuple[Path, str]]: ...
