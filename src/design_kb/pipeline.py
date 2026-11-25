"""The ingestion pipeline: walk a root read-only, route each file, write assets.

Properties this module is responsible for, and tests pin down:

- The source tree is only ever opened for reading; all scratch and by-products
  live inside the library.
- A re-scan of an unchanged tree writes nothing and re-extracts nothing.
- Interrupting a scan and running it again produces no duplicates.
- One broken file never stops the scan; it is recorded as ``failed`` with a reason.
- A connector that reports nothing is recorded as ``empty``, not as a success.
"""

from __future__ import annotations

import fnmatch
import logging
import os
import shutil
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from .config import IngestSettings, RootConfig
from .connectors.catalog import CatalogConnector, catalog_fields
from .contracts import AssetDraft, Connector, ContainerExpander, ExtractContext, FileRecord, Level
from .ids import sha256_file, short_id
from .registry import ConnectorRegistry
from .store import STATUS_OK, Store

# Statuses that settle a file until it changes on disk or its connector changes.
_SETTLED = (STATUS_OK, "empty", "degraded", "too_large")


def is_within(child: Path, parent: Path) -> bool:
    """True when ``child`` is ``parent`` or lies underneath it."""
    child_norm = os.path.normcase(os.path.abspath(str(child)))
    parent_norm = os.path.normcase(os.path.abspath(str(parent)))
    try:
        return os.path.commonpath([child_norm, parent_norm]) == parent_norm
    except ValueError:  # different drives on Windows
        return False


def _excluded(rel: str, patterns: list[str]) -> bool:
    posix = PurePosixPath(rel)
    for pattern in patterns:
        if fnmatch.fnmatchcase(rel, pattern) or fnmatch.fnmatchcase(posix.name, pattern):
            return True
        if "/" in pattern:
            parent = posix.parent
            while str(parent) not in (".", ""):
                if fnmatch.fnmatchcase(str(parent), pattern):
                    return True
                parent = parent.parent
    return False


def iter_dir(
    root: Path,
    exclude: list[str],
    exclude_dirs: set[str],
    skip_inside: list[Path],
    logger: logging.Logger,
) -> Iterator[tuple[Path, str, tuple[str, ...]]]:
    """Yield (path, posix rel path, sibling names) for each file under root."""
    stack: list[tuple[Path, str]] = [(root, "")]
    while stack:
        directory, rel_dir = stack.pop()
        try:
            with os.scandir(directory) as entries:
                listing = sorted(entries, key=lambda entry: entry.name)
        except OSError as exc:
            logger.warning("cannot list %s: %s", directory, exc)
            continue
        files: list[tuple[Path, str]] = []
        subdirs: list[tuple[Path, str]] = []
        for entry in listing:
            path = Path(entry.path)
            if any(is_within(path, skip) for skip in skip_inside):
                continue
            rel = f"{rel_dir}/{entry.name}" if rel_dir else entry.name
            if _excluded(rel, exclude):
                continue
            if entry.is_dir(follow_symlinks=False):
                if entry.name not in exclude_dirs:
                    subdirs.append((path, rel))
            elif entry.is_file(follow_symlinks=False):
                files.append((path, rel))
        names = tuple(path.name for path, _rel in files)
        for path, rel in files:
            yield path, rel, names
        # Reversed so that subdirectories are visited in name order (stack pops last first).
        stack.extend(reversed(subdirs))


@dataclass
class ExtStat:
    count: int = 0
    max_level: int = 0
    by_status: dict[str, int] = field(default_factory=dict)


@dataclass
class ScanReport:
    root: str
    path: str
    started: float = field(default_factory=time.time)
    finished: float | None = None
    complete: bool = True
    dry_run: bool = False
    seen: int = 0
    skipped: int = 0
    ok: int = 0
    empty: int = 0
    degraded: int = 0  # connector failed; cataloged at level 0 with the reason
    failed: int = 0
    too_large: int = 0
    missing: int = 0
    would_process: int = 0
    assets_written: int = 0
    bytes_hashed: int = 0
    per_ext: dict[str, ExtStat] = field(default_factory=dict)
    errors: list[dict[str, str]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        data = {key: value for key, value in self.__dict__.items() if key != "per_ext"}
        data["per_ext"] = {
            ext: {"count": stat.count, "max_level": stat.max_level, "by_status": stat.by_status}
            for ext, stat in sorted(self.per_ext.items())
        }
        data["seconds"] = round((self.finished or time.time()) - self.started, 2)
        return data


class Ingestor:
    def __init__(
        self,
        store: Store,
        registry: ConnectorRegistry,
        home: Path,
        settings: IngestSettings | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.store = store
        self.registry = registry
        self.home = Path(home)
        self.settings = settings or IngestSettings()
        self.logger = logger or logging.getLogger("design_kb.ingest")
        self.catalog = CatalogConnector()
        self._since_commit = 0

    # ------------------------------------------------------------------ public
    def scan(
        self,
        root: RootConfig,
        *,
        dry_run: bool = False,
        limit: int | None = None,
        force: bool = False,
    ) -> ScanReport:
        root_path = Path(root.path).expanduser().resolve()
        if not root_path.is_dir():
            raise FileNotFoundError(f"root folder does not exist: {root_path}")
        home = self.home.resolve()
        if is_within(root_path, home):
            raise ValueError("a root must not be the library folder or live inside it")
        report = ScanReport(root=root.name, path=str(root_path), dry_run=dry_run)
        if not dry_run:
            self.store.upsert_root(root.name, root.name, str(root_path), root.nda,
                                   {"exclude": list(root.exclude)})
        skip_inside = [home] if is_within(home, root_path) else []
        seen: set[str] = set()
        self._since_commit = 0
        try:
            for path, rel, siblings in iter_dir(
                root_path, list(root.exclude), set(self.settings.exclude_dirs),
                skip_inside, self.logger,
            ):
                self._process(root, root_path, path, rel, None, 0, siblings, report, seen,
                              dry_run, force)
                if limit is not None and report.ok + report.empty + report.failed >= limit:
                    report.complete = False
                    break
        finally:
            self.store.commit()
        if report.complete and not dry_run:
            report.missing = self.store.mark_missing(root.name, seen)
            self.store.commit()
        report.finished = time.time()
        return report

    # ----------------------------------------------------------------- private
    def _members_stale(self, root_id: str, rel: str) -> bool:
        """True when a member of this archive would now be handled by a newer connector."""
        for row in self.store.contained(root_id, rel):
            if row["status"] != STATUS_OK:
                continue
            ext = row["ext"]
            expander = self.registry.expander_for(ext)
            plugin = expander or self.registry.resolve(ext) or self.catalog
            if row["connector_version"] != plugin.version:
                return True
        return False

    def _note(self, report: ScanReport, rel: str, status: str, level: int) -> None:
        stat = report.per_ext.setdefault(PurePosixPath(rel).suffix.lstrip("."), ExtStat())
        stat.by_status[status] = stat.by_status.get(status, 0) + 1
        stat.max_level = max(stat.max_level, level)

    def _error(self, report: ScanReport, rel: str, message: str) -> None:
        if len(report.errors) < 100:
            report.errors.append({"path": rel, "error": message[:300]})
        self.logger.warning("%s: %s", rel, message[:300])

    def _maybe_commit(self) -> None:
        self._since_commit += 1
        if self._since_commit >= self.settings.batch_size:
            self.store.commit()
            self._since_commit = 0

    def _context(self, rec: FileRecord) -> ExtractContext:
        file_id = self.store.get_file(rec.root_id, rec.rel_path)["file_id"]
        work_dir = self.home / "tmp" / file_id
        work_dir.mkdir(parents=True, exist_ok=True)
        derived_dir = self.home / "derived" / rec.root_id / file_id
        return ExtractContext(
            rec,
            work_dir=work_dir,
            derived_dir=derived_dir,
            settings={
                "archive_max_members": self.settings.archive_max_members,
                "archive_max_total_mb": self.settings.archive_max_total_mb,
            },
            logger=self.logger,
        )

    def _process(
        self,
        root: RootConfig,
        root_path: Path,
        path: Path,
        rel: str,
        container: str | None,
        depth: int,
        siblings: tuple[str, ...],
        report: ScanReport,
        seen: set[str],
        dry_run: bool,
        force: bool,
    ) -> None:
        try:
            stat = path.stat()
        except OSError as exc:
            report.failed += 1
            self._note(report, rel, "failed", 0)
            self._error(report, rel, f"cannot stat: {exc}")
            return
        report.seen += 1
        ext = path.suffix.lstrip(".").lower()
        too_large = stat.st_size > (self.settings.max_file_mb << 20)
        if too_large and dry_run:
            report.too_large += 1
            self._note(report, rel, "too_large", 0)
            return

        def digest() -> str:
            # Oversized files are cataloged by name only; hashing them is not worth it.
            if too_large:
                return ""
            report.bytes_hashed += stat.st_size
            return sha256_file(path)
        expander = self.registry.expander_for(ext) if depth < self.settings.archive_depth else None
        connector = None if expander else self.registry.resolve(ext)
        plugin: Connector | ContainerExpander = expander or connector or self.catalog

        existing = self.store.get_file(root.name, rel)
        settled = (
            existing is not None
            and existing["status"] in _SETTLED
            and existing["connector_version"] == plugin.version
            and not force
        )
        content: str | None = None
        if settled:
            same_stamp = (
                existing["size"] == stat.st_size and existing["mtime_ns"] == stat.st_mtime_ns
            )
            unchanged = depth == 0 and same_stamp
            if not unchanged:
                if dry_run:
                    if depth == 0:
                        report.would_process += 1
                    return
                content = digest()
                unchanged = existing["content_sha256"] == content
            if unchanged:
                # A skipped archive takes its whole subtree with it, at any depth: vouch for
                # every member. Unless one of them now has a newer connector, in which case
                # the archive has to be unpacked again.
                stale = expander is not None and self._members_stale(root.name, rel)
                if not stale:
                    members = (
                        self.store.contained_file_ids(root.name, rel) if expander is not None else []
                    )
                    seen.update(members)
                    seen.add(existing["file_id"])
                    report.skipped += 1 + len(members)
                    report.seen += len(members)
                    if depth == 0 and not same_stamp:
                        self.store.touch_file(existing["file_id"], stat.st_size, stat.st_mtime_ns)
                    return
        if dry_run:
            report.would_process += 1
            return

        if content is None:
            content = digest()
        rec = FileRecord(
            path=path,
            rel_path=rel,
            name=path.name,
            ext=ext,
            size=stat.st_size,
            mtime_ns=stat.st_mtime_ns,
            content_sha256=content,
            root_id=root.name,
            root_path=root_path,
            container=container,
            depth=depth,
            siblings=tuple(name for name in siblings if name != path.name)[:50],
        )
        file_id = self.store.upsert_file(rec)
        seen.add(file_id)
        if too_large:
            self._catalog_only(rec, file_id, report, status="too_large", error="over the size limit")
        elif expander is not None:
            self._expand(root, root_path, rec, file_id, expander, report, seen, force)
        else:
            assert connector is not None or plugin is self.catalog
            self._extract(rec, file_id, plugin, report)  # type: ignore[arg-type]

    def _degrade(self, rec, file_id, connector_id, connector_version, message, report) -> None:
        """A connector could not read the file: keep it at level 0 and say why."""
        self._error(report, rec.rel_path, message)
        self._catalog_only(rec, file_id, report, status="degraded", error=message,
                           connector_id=connector_id, connector_version=connector_version)

    def _catalog_only(
        self,
        rec: FileRecord,
        file_id: str,
        report: ScanReport,
        *,
        status: str,
        error: str | None,
        connector_id: str | None = None,
        connector_version: str | None = None,
    ) -> None:
        """Record a file at level 0 so it stays findable and shows in coverage."""
        scratch = self.home / "tmp" / file_id
        ctx = ExtractContext(
            rec, work_dir=scratch, derived_dir=self.home / "derived" / rec.root_id / file_id,
            settings={}, logger=self.logger,
        )
        connector = self.catalog
        ids = self.store.replace_assets(
            file_id, list(connector.extract(ctx)), content_sha256=f"size:{rec.rel_path}",
            connector_id=connector.id, connector_version=connector.version,
        )
        self.store.finish_file(file_id, status=status, connector_id=connector_id,
                               connector_version=connector_version, level=0, n_assets=len(ids),
                               error=error)
        counter = "too_large" if status == "too_large" else "degraded"
        setattr(report, counter, getattr(report, counter) + 1)
        self._note(report, rec.rel_path, status, 0)

    def _extract(
        self,
        rec: FileRecord,
        file_id: str,
        connector: Connector,
        report: ScanReport,
    ) -> None:
        ctx = self._context(rec)
        try:
            drafts = [
                draft for draft in connector.extract(ctx)
                if draft.title or draft.text or draft.fields
            ]
        except Exception as exc:  # a broken file must not stop the scan
            shutil.rmtree(ctx.work_dir, ignore_errors=True)
            self._degrade(rec, file_id, connector.id, connector.version,
                          f"{type(exc).__name__}: {exc}", report)
            return
        shutil.rmtree(ctx.work_dir, ignore_errors=True)
        if not drafts:
            self.store.finish_file(file_id, status="empty", connector_id=connector.id,
                                   connector_version=connector.version, level=0)
            report.empty += 1
            self._note(report, rec.rel_path, "empty", 0)
            return
        ids = self.store.replace_assets(
            file_id, drafts, content_sha256=rec.content_sha256,
            connector_id=connector.id, connector_version=connector.version,
        )
        level = max(int(draft.level) for draft in drafts)
        self.store.finish_file(file_id, status=STATUS_OK, connector_id=connector.id,
                               connector_version=connector.version, level=level,
                               n_assets=len(ids))
        report.ok += 1
        report.assets_written += len(ids)
        self._note(report, rec.rel_path, "ok", level)
        self._maybe_commit()

    def _expand(
        self,
        root: RootConfig,
        root_path: Path,
        rec: FileRecord,
        file_id: str,
        expander: ContainerExpander,
        report: ScanReport,
        seen: set[str],
        force: bool,
    ) -> None:
        ctx = self._context(rec)
        try:
            members = list(expander.expand(ctx))
        except Exception as exc:
            shutil.rmtree(ctx.work_dir, ignore_errors=True)
            self._degrade(rec, file_id, expander.id, expander.version,
                          f"{type(exc).__name__}: {exc}", report)
            return
        listed = []
        for member_path, arcname in members:
            try:
                listed.append({"name": arcname, "size": member_path.stat().st_size})
            except OSError:
                continue
        draft = AssetDraft(
            kind="archive",
            title=rec.name,
            locator="root",
            text="\n".join(name for _path, name in members),
            fields={**catalog_fields(rec), "n_members": len(listed), "members": listed[:300]},
            tags=["archive", rec.ext],
            level=Level.PARSED,
        )
        ids = self.store.replace_assets(
            file_id, [draft], content_sha256=rec.content_sha256,
            connector_id=expander.id, connector_version=expander.version,
        )
        self.store.finish_file(file_id, status=STATUS_OK, connector_id=expander.id,
                               connector_version=expander.version, level=Level.PARSED,
                               n_assets=len(ids))
        report.ok += 1
        report.assets_written += len(ids)
        self._note(report, rec.rel_path, "ok", Level.PARSED)
        self._maybe_commit()
        names = tuple(name for _path, name in members)
        try:
            for member_path, arcname in members:
                self._process(root, root_path, member_path, f"{rec.rel_path}#{arcname}",
                              rec.rel_path, rec.depth + 1, names, report, seen, False, force)
        finally:
            shutil.rmtree(ctx.work_dir, ignore_errors=True)
            self.store.commit()


def relative_id(root_id: str, rel_path: str) -> str:
    """Stable short id for a path inside a root (used for scratch directory names)."""
    return short_id("rel", root_id, rel_path)
