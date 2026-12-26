"""Stable contracts between the core and connectors.

Nothing in this module knows about any particular file format. A connector
receives one :class:`ExtractContext` per file and yields :class:`AssetDraft`
objects; it never touches the database, never writes next to the source file,
and must not compute physics. It only reports what the file records.
"""

from __future__ import annotations

import logging
import shutil
from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import IntEnum
from pathlib import Path, PurePath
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
    """One file to process: a real path on disk plus where it came from.

    ``path`` is None for an archive member that is only cataloged: it was never
    written to disk, and its content hash came straight out of the archive.
    """

    path: Path | None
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
        self._work_dir = Path(work_dir)
        self.derived_dir = Path(derived_dir)
        self.settings = settings
        self.logger = logger or logging.getLogger("design_kb.connector")
        # Files next to this one (same folder or below) that this file "owns". The
        # pipeline records them as claimed: they are listed and watched for change,
        # but never processed on their own.
        self.claims: set[str] = set()
        # Subfolders to leave out entirely, for solver output with thousands of files.
        # They are neither recorded nor watched.
        self.ignore_dirs: set[str] = set()

    @property
    def work_dir(self) -> Path:
        """Scratch folder inside the library. Created on first use, removed afterwards."""
        self._work_dir.mkdir(parents=True, exist_ok=True)
        return self._work_dir

    def cleanup(self) -> None:
        """Remove the scratch folder if the connector ever created it."""
        shutil.rmtree(self._work_dir, ignore_errors=True)

    def claim(self, *rels: str) -> None:
        """Mark sibling files as part of this one. Paths are relative to its folder."""
        self.claims.update(rel.as_posix() if isinstance(rel, PurePath) else rel for rel in rels)

    def ignore_dir(self, *rels: str) -> None:
        """Skip a sibling folder and everything below it. Paths are relative to this folder."""
        self.ignore_dirs.update(rels)

    def read_bytes(self, limit: int | None = None) -> bytes:
        with open(self.file.path, "rb") as handle:
            return handle.read() if limit is None else handle.read(limit)

    def read_text(
        self, encoding: str = "utf-8", errors: str = "replace", limit: int | None = None
    ) -> str:
        from .textutil import decode_text_bytes

        data = self.read_bytes(limit)
        if encoding.lower().replace("_", "-") in ("utf-8", "utf8", "utf-8-sig"):
            return decode_text_bytes(data, errors=errors)
        return data.removeprefix(b"\xef\xbb\xbf").decode(encoding, errors=errors)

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
    """Turns one file into asset drafts.

    Optional attributes:

    ``triggers``
        Lowercased file names. When a folder holds one, that file is processed
        before the rest of the folder, and it may claim the folder's other files
        through ``ctx.claim`` (listed, watched for change) or leave subfolders
        out through ``ctx.ignore_dir``. Use this for folder-shaped records such
        as a run directory that happens to contain a ``meta.json``.
    ``accepts(path)``
        For a trigger file: whether this connector really handles that folder.
        When it says no, the file is processed like any other. A connector
        whose library is an optional extra says no while the extra is missing.
    ``optional``
        Names of the libraries the connector reads through. The pipeline appends
        the ones it finds to the version it records for each file, so that
        installing one later has the files read again by an ordinary scan. A
        program the connector may call instead of a library is named through
        an ingest setting, so that setting it has the same effect.
    ``settings``
        Names of the ingest settings the output depends on. Changing one of
        them has the files read again.
    """

    id: str
    version: str
    extensions: tuple[str, ...]

    def extract(self, ctx: ExtractContext) -> Iterable[AssetDraft]: ...


def accepts(connector: Connector, path: Path) -> bool:
    """A connector's folder test, defaulting to yes."""
    test = getattr(connector, "accepts", None)
    return True if test is None else bool(test(path))


def triggers_of(connector: Connector | ContainerExpander) -> tuple[str, ...]:
    return tuple(name.lower() for name in getattr(connector, "triggers", ()))


@dataclass(frozen=True)
class ArchiveMember:
    """An archive member that is only cataloged: hashed in memory, never written to disk."""

    name: str
    size: int
    sha256: str  # empty when hashing was skipped to bound the work


@runtime_checkable
class ContainerExpander(Protocol):
    """Unpacks an archive into a scratch directory for recursive processing.

    ``expand`` yields ``(path, name)`` for members written to the scratch folder
    and :class:`ArchiveMember` for the rest. ``ctx.settings["interesting"]`` and
    ``ctx.settings["triggers"]`` say which members deserve more than a catalog
    entry; everything else can stay virtual.
    """

    id: str
    version: str
    extensions: tuple[str, ...]

    def expand(self, ctx: ExtractContext) -> Iterable[tuple[Path, str] | ArchiveMember]: ...
