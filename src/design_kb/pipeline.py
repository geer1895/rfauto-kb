"""The ingestion pipeline: walk a root read-only, route each file, write assets.

Properties this module is responsible for, and tests pin down:

- The source tree is only ever opened for reading; all scratch and by-products
  live inside the library.
- A re-scan of an unchanged tree writes nothing and re-extracts nothing.
- Interrupting a scan and running it again produces no duplicates.
- One broken file never stops the scan; it is recorded as ``failed`` with a reason.
- The relations between assets (the graph) follow the assets: a scan derives them for
  what it wrote, in the same transaction, so they are never ahead of or behind the assets.
- A connector that reports nothing is recorded as ``empty``, not as a success.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import logging
import os
import signal
import sqlite3
import threading
import time
from collections.abc import Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import Any

from . import guard as write_guard
from .config import IngestSettings, RootConfig
from .connectors.catalog import CatalogConnector, catalog_fields
from .contracts import (
    ArchiveMember,
    AssetDraft,
    Connector,
    ContainerExpander,
    ExtractContext,
    FileRecord,
    Level,
)
from .graph import build as build_graph
from .graph import index_assets
from .ids import sha256_file
from .registry import ConnectorRegistry
from .store import STATUS_OK, Store, file_id_for

# Statuses that settle a file until it changes on disk or its connector changes.
_SETTLED = (STATUS_OK, "empty", "degraded", "too_large")
# Kinds other assets name in their records. When one of them is written, assets indexed
# earlier may point at it by name and could not be linked while it was not there yet.
_GRAPH_HUBS = ("template", "rule")


@dataclass
class _Claim:
    """What one trigger file said about the rest of its folder."""

    owner_file_id: str
    connector_id: str | None
    connector_version: str | None
    level: int
    entry_rel: str
    files: set[str] = field(default_factory=set)  # full paths: listed, watched, never read alone
    ignores: tuple[str, ...] = ()  # full folder paths: left out entirely


def is_within(child: Path, parent: Path) -> bool:
    """True when ``child`` is ``parent`` or lies underneath it."""
    child_norm = os.path.normcase(os.path.abspath(str(child)))
    parent_norm = os.path.normcase(os.path.abspath(str(parent)))
    try:
        return os.path.commonpath([child_norm, parent_norm]) == parent_norm
    except ValueError:  # different drives on Windows
        return False


_SOLVER_SCRATCH_SUFFIXES = (".aedtresults", ".hfssresults", ".maxwellresults", ".q3dresults")
_KB_CACHE_DIRS = frozenset({".rf_kb", ".design-kb"})
_TOOL_NOISE_DIRS = frozenset({".zcode", ".cursor", ".vscode", ".idea"})


def dir_excluded(name: str, exclude_dirs: set[str]) -> bool:
    """Whether a folder is skipped wholesale.

    Named folders, plus shapes that never hold anything worth indexing: any
    folder whose name ends in ``venv`` (a Python environment, however it is
    spelled: ``.venv``, ``ci_venv``, ``build_venv``), ``site-packages``, nested
    design-kb cache folders (``.rf_kb``, ``.design-kb``), and editor/agent noise
    folders (``.zcode``, ``.cursor``, ``.vscode``, ``.idea``).
    """
    lowered = name.lower()
    return (
        lowered in exclude_dirs
        or lowered == "site-packages"
        or lowered.endswith("venv")
        or lowered in _KB_CACHE_DIRS
        or lowered in _TOOL_NOISE_DIRS
    )


def _any_parent_matches(posix: PurePosixPath, pattern: str, *, by_name: bool = False) -> bool:
    """Whether a folder on the way down matches ``pattern``: a place counted from the root.

    With ``by_name`` the pattern is a folder *name* (``.optuna``): the walk skips a folder of
    that name wherever it meets it, so a recorded path under one matches at any depth. Measured
    on a real lake, eight records under ``<study>/runs/.optuna/`` stayed "missing" forever
    because only the top-level folder was recognised.
    """
    parent = posix.parent
    while str(parent) not in (".", ""):
        if fnmatch.fnmatchcase(str(parent), pattern) or (by_name and fnmatch.fnmatchcase(parent.name, pattern)):
            return True
        parent = parent.parent
    return False


def _excluded(rel: str, patterns: list[str]) -> bool:
    posix = PurePosixPath(rel)
    if posix.name.startswith("~$"):
        return True
    for pattern in patterns:
        if pattern.startswith("/"):
            anchored = pattern[1:]
            if not anchored:
                continue
            if anchored.endswith("/**"):
                prefix = anchored[:-3]
                if prefix and (
                    fnmatch.fnmatchcase(rel, prefix)
                    or fnmatch.fnmatchcase(rel, anchored)
                    or rel.startswith(prefix + "/")
                    or _any_parent_matches(posix, prefix)
                ):
                    return True
            elif "/" not in anchored:
                if "/" not in rel and fnmatch.fnmatchcase(rel, anchored):
                    return True
            elif fnmatch.fnmatchcase(rel, anchored) or _any_parent_matches(posix, anchored):
                return True
            continue
        if pattern.endswith("/**"):
            prefix = pattern[:-3]
            if prefix and (
                fnmatch.fnmatchcase(rel, prefix)
                or fnmatch.fnmatchcase(posix.name, prefix)
                or _any_parent_matches(posix, prefix, by_name="/" not in prefix)
            ):
                return True
        if fnmatch.fnmatchcase(rel, pattern) or fnmatch.fnmatchcase(posix.name, pattern):
            return True
        if "/" in pattern and _any_parent_matches(posix, pattern):
            return True
    return False


def path_left_out(rel: str, patterns: list[str], exclude_dirs: set[str]) -> bool:
    """Whether a recorded path is now covered by an exclusion rule."""
    if _excluded(rel, patterns):
        return True
    return any(
        dir_excluded(part, exclude_dirs) for part in PurePosixPath(rel).parts[:-1]
    )


def iter_dir(
    root: Path,
    exclude: list[str],
    exclude_dirs: set[str],
    skip_inside: list[Path],
    logger: logging.Logger,
    triggers: frozenset[str] = frozenset(),
) -> Iterator[tuple[Path, str, tuple[str, ...]]]:
    """Yield (path, posix rel path, sibling names) for each file under root.

    Files named in ``triggers`` go first within their folder, so a connector that
    owns a whole folder through one file sees the folder before anything else
    touches it. Subfolders are walked after the folder's own files. Standalone
    EM solver scratch folders (``*.aedtresults``, etc.) outside trigger-owned
    run trees are skipped wholesale.
    """
    stack: list[tuple[Path, str, bool]] = [(root, "", False)]
    while stack:
        directory, rel_dir, in_trigger = stack.pop()
        try:
            with os.scandir(directory) as entries:
                listing = sorted(
                    entries, key=lambda entry: (entry.name.lower() not in triggers, entry.name)
                )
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
                if not dir_excluded(entry.name, exclude_dirs):
                    subdirs.append((path, rel))
            elif entry.is_file(follow_symlinks=False):
                files.append((path, rel))
        names = tuple(path.name for path, _rel in files)
        dir_has_trigger = in_trigger or any(name.lower() in triggers for name in names)
        for path, rel in files:
            yield path, rel, names
        # Reversed so that subdirectories are visited in name order (stack pops last first).
        for sub_path, sub_rel in reversed(subdirs):
            if not dir_has_trigger and sub_path.name.lower().endswith(_SOLVER_SCRATCH_SUFFIXES):
                continue
            stack.append((sub_path, sub_rel, dir_has_trigger))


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
    claimed: int = 0  # files owned by another file's connector, listed but not read
    ignored: int = 0  # files in folders a connector left out on purpose
    too_large: int = 0
    missing: int = 0
    forgotten: int = 0  # records dropped because an exclusion rule now covers them
    would_process: int = 0
    guarded: bool = False  # the process was made unable to write into the root
    interrupted: bool = False  # stopped gracefully on SIGINT/SIGTERM with WAL checkpointed
    assets_written: int = 0
    edges_written: int = 0  # relations derived for the assets written (some more than once)
    bytes_hashed: int = 0
    per_ext: dict[str, ExtStat] = field(default_factory=dict)
    errors: list[dict[str, str]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        from .connectors import install_hint_for_extras, missing_extras_for_ext, probe_extras

        data = {key: value for key, value in self.__dict__.items() if key != "per_ext"}
        data["per_ext"] = {
            ext: {"count": stat.count, "max_level": stat.max_level, "by_status": stat.by_status}
            for ext, stat in sorted(self.per_ext.items())
        }
        extras_status = probe_extras()
        miss_exts: dict[str, int] = {}
        miss_extras: set[str] = set()
        miss_count = 0
        for ext, stat in self.per_ext.items():
            if stat.max_level == 0 and stat.count > 0:
                needed = missing_extras_for_ext(ext, extras_status)
                if needed:
                    miss_count += stat.count
                    miss_exts[ext] = stat.count
                    miss_extras.update(needed)
        data["missing_extra_files"] = {
            "count": miss_count,
            "extras": sorted(miss_extras),
            "extensions": dict(sorted(miss_exts.items())),
            "install_hint": install_hint_for_extras(miss_extras),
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
        guard: bool = False,
    ) -> None:
        self.store = store
        self.registry = registry
        self.home = Path(home)
        self.settings = settings or IngestSettings()
        self.logger = logger or logging.getLogger("design_kb.ingest")
        self.catalog = CatalogConnector()
        self.guard = guard  # make the process unable to write into the roots it scans
        self._since_commit = 0
        self._commits = 0
        self._claims: dict[tuple[str, str], _Claim] = {}
        # Relations wait to be derived until the batch is committed: deriving them reads
        # the hub assets of the whole library, which is worth doing once per batch, not per file.
        self._graph_ids: list[str] = []
        self._graph_linked: set[str] = set()
        self._graph_hubs = False

    # ------------------------------------------------------------------ public
    def scan(
        self,
        root: RootConfig,
        *,
        dry_run: bool = False,
        limit: int | None = None,
        force: bool = False,
        workers: int = 1,
    ) -> ScanReport:
        root_path = Path(root.path).expanduser().resolve()
        if not root_path.is_dir():
            raise FileNotFoundError(f"root folder does not exist: {root_path}")
        home = self.home.resolve()
        if is_within(root_path, home):
            raise ValueError("a root must not be the library folder or live inside it")
        report = ScanReport(root=root.name, path=str(root_path), dry_run=dry_run)
        max_workers = max(1, min(int(workers), 8))
        use_parallel = max_workers > 1 and not dry_run
        if self.guard and not dry_run:
            write_guard.install([str(root_path)], [str(home)])
            report.guarded = True
        if not dry_run:
            # Bulk loading. Left to itself the database folds its log back into the file every
            # few megabytes, a few random page writes each time, which on a slow disk is most of
            # the scan. The log is left to grow and folded back in every so many batches instead.
            self.store.conn.execute("PRAGMA wal_autocheckpoint = 0")
            self.store.upsert_root(root.name, root.name, str(root_path), root.nda,
                                   {"exclude": list(root.exclude)})
        skip_inside = [home] if is_within(home, root_path) else []
        seen: set[str] = set()
        self._since_commit = 0
        self._commits = 0
        self._claims = {}
        self._graph_ids, self._graph_linked, self._graph_hubs = [], set(), False
        stop_event = threading.Event()
        prev_handlers: dict[int, Any] = {}
        sig_count = 0
        if threading.current_thread() is threading.main_thread():
            def _handle_stop(signum: int, _frame: Any) -> None:
                nonlocal sig_count
                sig_count += 1
                stop_event.set()
                if sig_count >= 2:
                    raise KeyboardInterrupt

            for sig in (signal.SIGINT, getattr(signal, "SIGTERM", None)):
                if sig is None:
                    continue
                try:
                    prev_handlers[sig] = signal.getsignal(sig)
                    signal.signal(sig, _handle_stop)
                except (ValueError, OSError):
                    pass
        try:
            walk = iter_dir(
                root_path, list(root.exclude), set(self.settings.exclude_dirs),
                skip_inside, self.logger, self.registry.trigger_names,
            )
            if not use_parallel:
                for path, rel, siblings in walk:
                    if stop_event.is_set():
                        report.complete = False
                        report.interrupted = True
                        break
                    try:
                        self._process(root, root_path, path, rel, None, 0, siblings, report, seen,
                                      dry_run, force)
                    except Exception as exc:  # nothing one file does stops the walk
                        report.failed += 1
                        self._note(report, rel, "failed", 0)
                        self._error(report, rel, f"{type(exc).__name__}: {exc}")
                    if stop_event.is_set():
                        report.complete = False
                        report.interrupted = True
                        break
                    if limit is not None and (
                        report.ok + report.empty + report.failed + report.degraded + report.too_large
                    ) >= limit:
                        report.complete = False
                        break
            else:
                self._scan_parallel(
                    root, root_path, walk, max_workers, limit, force, report, seen,
                    stop_event=stop_event,
                )
        finally:
            for sig, prev in prev_handlers.items():
                try:
                    signal.signal(sig, prev)
                except (ValueError, OSError):
                    pass
            if not dry_run:
                self._index_graph(report)  # the last, partial batch: with its assets, in one transaction
            self.store.commit()
            if not dry_run:
                self._fold_log()
                self.store.conn.execute("PRAGMA wal_autocheckpoint = 1000")
        if report.complete and not dry_run:
            missing_before = {row["file_id"] for row in self.store.missing_files(root.name)}
            self.store.mark_missing(root.name, seen)
            # A record under an exclusion rule is dropped, not left as "missing".
            report.forgotten += self._forget_left_out(root)
            # What went missing in this scan and is kept on record (what a rule took is forgotten, above).
            report.missing = sum(1 for row in self.store.missing_files(root.name)
                                 if row["file_id"] not in missing_before)
            self.store.commit()
            self._rebuild_graph(report)
        report.finished = time.time()
        return report

    def _processed_count(self, report: ScanReport) -> int:
        return report.ok + report.empty + report.failed + report.degraded + report.too_large

    def _pre_extract_worker(
        self,
        record: FileRecord,
        file_id: str,
        connector: Connector,
        existing_sha: str,
        settled: bool,
    ) -> dict[str, Any]:
        """Hash and run connector extraction off the SQLite thread (no DB access)."""
        bytes_hashed = record.size
        try:
            content_hash = sha256_file(record.path)
        except PermissionError as exc:
            return {"kind": "perm_error", "error": str(exc), "bytes_hashed": bytes_hashed}
        if settled and content_hash and existing_sha and content_hash == existing_sha:
            return {"kind": "unchanged", "content_hash": content_hash, "bytes_hashed": bytes_hashed}
        rec = replace(record, content_sha256=content_hash or "")
        ctx = self._context(rec, file_id)
        try:
            drafts = [
                draft for draft in connector.extract(ctx)
                if draft.title or draft.text or draft.fields
            ]
        except Exception as exc:
            ctx.cleanup()
            return {
                "kind": "extract_error",
                "content_hash": content_hash or "",
                "bytes_hashed": bytes_hashed,
                "error": f"{type(exc).__name__}: {exc}",
            }
        ctx.cleanup()
        return {
            "kind": "extracted",
            "content_hash": content_hash or "",
            "bytes_hashed": bytes_hashed,
            "drafts": drafts,
            "claims": sorted(ctx.claims),
            "ignore_dirs": sorted(ctx.ignore_dirs),
        }

    def _commit_pre_extracted(
        self,
        root: RootConfig,
        record: FileRecord,
        existing: Any,
        connector: Connector,
        stamp: str,
        res: dict[str, Any],
        report: ScanReport,
        seen: set[str],
    ) -> None:
        report.seen += 1
        report.bytes_hashed += int(res.get("bytes_hashed", 0))
        kind = res["kind"]
        if kind == "perm_error":
            rec = replace(record, content_sha256=f"unreadable:{record.rel_path}")
            file_id = self.store.upsert_file(rec)
            seen.add(file_id)
            self._degrade(
                rec, file_id, self.catalog.id, self._stamp(self.catalog, record.ext),
                f"cannot read: {res['error']}", report,
            )
            return
        if kind == "unchanged":
            seen.add(existing["file_id"])
            report.skipped += 1
            if record.depth == 0:
                self.store.touch_file(existing["file_id"], record.size, record.mtime_ns)
            return
        prev_content_sha256 = existing["content_sha256"] if existing is not None else None
        rec = replace(record, content_sha256=res["content_hash"])
        file_id = self.store.upsert_file(rec)
        seen.add(file_id)
        if kind == "extract_error":
            self._degrade(rec, file_id, connector.id, stamp, res["error"], report)
            return
        drafts = res["drafts"]
        if not drafts:
            self.store.finish_file(file_id, status="empty", connector_id=connector.id,
                                   connector_version=stamp, level=0)
            report.empty += 1
            self._note(report, rec.rel_path, "empty", 0)
            return
        linked = self._linked_outside(file_id)
        try:
            has_claims = bool(res["claims"] or res["ignore_dirs"])
            asset_sha = rec.content_sha256
            claims: dict[str, Any] | None = None
            if has_claims:
                folder_path = rec.path.parent if rec.path is not None else None
                dir_files: list[str] | None = None
                if folder_path is not None and folder_path.is_dir():
                    dir_files = self._walk_claim_tree(
                        folder_path, rec.root_path, list(root.exclude), tuple(res["ignore_dirs"])
                    )
                claims = {
                    "files": list(res["claims"]),
                    "ignore": list(res["ignore_dirs"]),
                }
                if dir_files is not None:
                    claims["dir_files"] = dir_files
                if res["claims"] and folder_path is not None:
                    folder_rel = PurePosixPath(rec.rel_path).parent.as_posix()
                    h = hashlib.sha256(rec.content_sha256.encode("utf-8"))
                    h.update(f"\0folder\0{folder_rel}\0".encode("utf-8", "replace"))
                    asset_sha = h.hexdigest()
            ids = self.store.replace_assets(
                file_id, drafts, content_sha256=asset_sha,
                connector_id=connector.id, connector_version=stamp,
                prev_content_sha256=prev_content_sha256,
            )
            level = max(int(draft.level) for draft in drafts)
            self.store.finish_file(file_id, status=STATUS_OK, connector_id=connector.id,
                                   connector_version=stamp, level=level,
                                   n_assets=len(ids), claims=claims)
            if has_claims and claims is not None:
                self._register_claims(self.store.get_file_by_id(file_id), claims)
        except ValueError as exc:
            self._degrade(rec, file_id, connector.id, stamp, str(exc), report)
            return
        except Exception as exc:
            self._degrade(rec, file_id, connector.id, stamp,
                          f"could not be recorded: {type(exc).__name__}: {exc}", report)
            return
        report.ok += 1
        report.assets_written += len(ids)
        self._note(report, rec.rel_path, "ok", level)
        self._graph_ids.extend(ids)
        self._graph_linked.update(linked)
        self._graph_hubs = self._graph_hubs or any(draft.kind in _GRAPH_HUBS for draft in drafts)
        self._index_sparam_waveforms(rec, connector, drafts, ids)
        self._maybe_commit(report)

    def _scan_parallel(
        self,
        root: RootConfig,
        root_path: Path,
        walk: Iterator[tuple[Path, str, tuple[str, ...]]],
        max_workers: int,
        limit: int | None,
        force: bool,
        report: ScanReport,
        seen: set[str],
        stop_event: threading.Event | None = None,
    ) -> None:
        """Walk in deterministic order, parallelizing independent read/hash/extract work."""
        max_pending = max(max_workers * 4, int(self.settings.batch_size))
        pending: list[tuple[FileRecord, Any, Connector, str, Future[dict[str, Any]]]] = []
        stop = False

        def _cancel_pending() -> None:
            for _r, _e, _c, _s, rem in pending:
                rem.cancel()
            pending.clear()

        def drain_one() -> bool:
            nonlocal stop
            record, existing, connector, stamp, fut = pending.pop(0)
            try:
                res = fut.result()
                self._commit_pre_extracted(root, record, existing, connector, stamp, res, report, seen)
            except Exception as exc:
                report.failed += 1
                self._note(report, record.rel_path, "failed", 0)
                self._error(report, record.rel_path, f"{type(exc).__name__}: {exc}")
            if stop_event is not None and stop_event.is_set():
                report.complete = False
                report.interrupted = True
                stop = True
                _cancel_pending()
                return True
            if limit is not None and self._processed_count(report) >= limit:
                report.complete = False
                stop = True
                _cancel_pending()
                return True
            return False

        def flush() -> bool:
            while pending:
                if drain_one():
                    return True
            return False

        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            for path, rel, siblings in walk:
                if stop_event is not None and stop_event.is_set():
                    report.complete = False
                    report.interrupted = True
                    stop = True
                    _cancel_pending()
                    break
                if stop:
                    break
                try:
                    stat = path.stat()
                except OSError as exc:
                    if flush():
                        break
                    report.seen += 1
                    report.failed += 1
                    self._note(report, rel, "failed", 0)
                    self._error(report, rel, f"cannot stat: {exc}")
                    if limit is not None and self._processed_count(report) >= limit:
                        report.complete = False
                        break
                    continue

                record = FileRecord(
                    path=path,
                    rel_path=rel,
                    name=path.name,
                    ext=path.suffix.lstrip(".").lower(),
                    size=stat.st_size,
                    mtime_ns=stat.st_mtime_ns,
                    content_sha256="",
                    root_id=root.name,
                    root_path=root_path,
                    container=None,
                    depth=0,
                    siblings=tuple(name for name in siblings if name != path.name)[:50],
                )
                too_large = record.size > (self.settings.max_file_mb << 20)
                trigger = self.registry.trigger_for(record.name, record.path)
                expander = (
                    None if trigger else self.registry.expander_for(record.ext, record.path)
                ) if record.depth < self.settings.archive_depth else None
                existing = self.store.get_file(root.name, rel)
                claim, _ignored = self._claim_for(root.name, rel)
                has_claim = claim is not None or (existing is not None and existing["status"] == "claimed")

                if trigger is not None or expander is not None or has_claim or too_large:
                    if flush():
                        break
                    try:
                        self._ingest(root, record, report, seen, False, force)
                    except Exception as exc:
                        report.failed += 1
                        self._note(report, rel, "failed", 0)
                        self._error(report, rel, f"{type(exc).__name__}: {exc}")
                    if limit is not None and self._processed_count(report) >= limit:
                        report.complete = False
                        break
                    continue

                connector = self.registry.resolve(record.ext, record.path) or self.catalog
                stamp = self._stamp(connector, record.ext)
                settled = (
                    existing is not None
                    and existing["status"] in _SETTLED
                    and existing["connector_version"] == stamp
                    and not force
                )
                same_stamp = (
                    existing is not None
                    and existing["size"] == record.size
                    and existing["mtime_ns"] == record.mtime_ns
                )
                if settled and same_stamp and not existing["claims_json"]:
                    report.seen += 1
                    seen.add(existing["file_id"])
                    report.skipped += 1
                    continue
                if settled and existing["claims_json"]:
                    if flush():
                        break
                    try:
                        self._ingest(root, record, report, seen, False, force)
                    except Exception as exc:
                        report.failed += 1
                        self._note(report, rel, "failed", 0)
                        self._error(report, rel, f"{type(exc).__name__}: {exc}")
                    if limit is not None and self._processed_count(report) >= limit:
                        report.complete = False
                        break
                    continue

                file_id = existing["file_id"] if existing is not None else file_id_for(record.root_id, rel)
                existing_sha = existing["content_sha256"] if existing is not None else ""
                fut = pool.submit(
                    self._pre_extract_worker, record, file_id, connector, existing_sha, settled
                )
                pending.append((record, existing, connector, stamp, fut))
                if len(pending) >= max_pending:
                    if drain_one():
                        break
                elif limit is not None and (self._processed_count(report) + len(pending)) >= limit:
                    if flush():
                        break
            if not stop and pending:
                flush()

    def _index_sparam_waveforms(
        self,
        rec: FileRecord,
        connector: Connector,
        drafts: list[AssetDraft],
        ids: list[str],
    ) -> None:
        if rec.path is not None and rec.container is None:
            from .waveforms import is_touchstone_ext

            root_resolved = rec.root_path.resolve()
            for draft, asset_id in zip(drafts, ids, strict=True):
                if draft.kind != "s_param":
                    continue
                target_path: Path | None = None
                target_ext = rec.ext
                if connector.id == "rfauto_run":
                    loc = draft.locator or ""
                    child_rel = (
                        draft.fields.get("file")
                        or draft.fields.get("source_file")
                        or (loc[len("s_param:"):] if loc.startswith("s_param:") else "")
                    )
                    if isinstance(child_rel, str) and child_rel.strip():
                        cand = (rec.path.parent / child_rel.strip()).resolve()
                        try:
                            common = os.path.commonpath([
                                os.path.normcase(str(cand)),
                                os.path.normcase(str(root_resolved)),
                            ])
                        except ValueError:
                            common = ""
                        if common == os.path.normcase(str(root_resolved)) and cand.is_file():
                            target_path = cand
                            target_ext = cand.suffix.lstrip(".").lower()
                else:
                    target_path = rec.path
                if target_path is None:
                    continue
                try:
                    from .waveforms import (
                        _CITI_MDIF_EXTS,
                        index_waveform_from_citi_or_mdif,
                        index_waveform_from_csv,
                        index_waveform_from_touchstone,
                    )

                    if is_touchstone_ext(target_ext):
                        index_waveform_from_touchstone(self.store, asset_id, target_path)
                    elif target_ext == "csv":
                        index_waveform_from_csv(self.store, asset_id, target_path)
                    elif target_ext in _CITI_MDIF_EXTS:
                        index_waveform_from_citi_or_mdif(self.store, asset_id, target_path)
                except Exception as exc:  # best-effort derived index
                    self.logger.warning(
                        "waveform signature skipped for %s: %s: %s",
                        rec.rel_path, type(exc).__name__, str(exc)[:160],
                    )

    def read_one(
        self,
        root: RootConfig,
        rel_path: str,
        *,
        force: bool = False,
    ) -> dict[str, Any]:
        """Ingest a single file inside ``root`` without walking the directory tree.

        Reuses the normal pipeline routing, write guard, version stamping,
        idempotency, degradation, and relation derivation.
        """
        raw_rel = str(rel_path).replace("\\", "/").strip()
        if not raw_rel or raw_rel.startswith("/") or (len(raw_rel) >= 2 and raw_rel[1] == ":"):
            raise ValueError(f"path must be relative to root: {rel_path!r}")
        pure = PurePosixPath(raw_rel)
        if pure.is_absolute() or ".." in pure.parts or str(pure) in (".", ""):
            raise ValueError(f"path escapes or is invalid for root: {rel_path!r}")
        norm_rel = pure.as_posix()
        exclude_dirs = {d.lower() for d in self.settings.exclude_dirs}
        if path_left_out(norm_rel, list(root.exclude), exclude_dirs):
            raise ValueError(f"path is excluded by root rules: {norm_rel}")

        root_path = Path(root.path).expanduser().resolve()
        if not root_path.is_dir():
            raise FileNotFoundError(f"root folder does not exist: {root_path}")
        home = self.home.resolve()
        if is_within(root_path, home):
            raise ValueError("a root must not be the library folder or live inside it")

        target = (root_path / norm_rel).resolve()
        if not is_within(target, root_path) or target == root_path:
            raise ValueError(f"path escapes root folder: {norm_rel}")
        if is_within(target, home):
            raise ValueError(f"path is inside the library folder: {norm_rel}")
        if not target.is_file():
            raise FileNotFoundError(f"file does not exist in root {root.name!r}: {norm_rel}")

        if self.guard:
            write_guard.install([str(root_path)], [str(home)])
        self.store.upsert_root(root.name, root.name, str(root_path), root.nda,
                               {"exclude": list(root.exclude)})
        try:
            siblings = tuple(
                sorted(entry.name for entry in os.scandir(target.parent) if entry.is_file(follow_symlinks=False))
            )
        except OSError:
            siblings = ()

        report = ScanReport(root=root.name, path=str(root_path), guarded=self.guard)
        seen: set[str] = set()
        self._since_commit = 0
        self._commits = 0
        self._claims = {}
        self._graph_ids, self._graph_linked, self._graph_hubs = [], set(), False
        try:
            self._process(root, root_path, target, norm_rel, None, 0, siblings, report, seen, False, force)
            self._index_graph(report)
            self.store.commit()
            self._rebuild_graph(report)
        finally:
            self.store.commit()
        report.finished = time.time()

        file_info = self.store.get_file(root.name, norm_rel)
        assets: list[dict[str, Any]] = []
        if file_info is not None:
            for row in self.store.conn.execute(
                "SELECT a.asset_id, a.kind, a.title FROM file_assets fa "
                "JOIN assets a ON a.asset_id = fa.asset_id WHERE fa.file_id = ? ORDER BY fa.ordinal",
                (file_info["file_id"],),
            ):
                assets.append({"asset_id": row["asset_id"], "kind": row["kind"], "title": row["title"]})
        cached = (
            report.skipped > 0
            and report.ok == 0
            and report.empty == 0
            and report.degraded == 0
            and report.failed == 0
            and report.too_large == 0
        )
        return {
            "root": root.name,
            "rel_path": norm_rel,
            "status": file_info["status"] if file_info is not None else "unknown",
            "level": int(file_info["level"]) if file_info is not None else 0,
            "error": file_info["error"] if file_info is not None else None,
            "cached": cached,
            "assets": assets,
            "report": report.to_dict(),
        }

    def _forget_left_out(self, root: RootConfig) -> int:
        """Drop records that fell under an exclusion rule since they were indexed.

        A file that is merely gone stays on record as missing. A file that is
        skipped because of a rule (a virtual environment, a scratch folder) was
        never meant to be in the library, so its record is removed outright.
        The same for a file inside a folder its owner now leaves out on purpose
        (a solver's cache folder inside a run). An archive member follows its
        outermost archive, whatever its depth.
        """
        forgotten = 0
        exclude = list(root.exclude)
        exclude_dirs = set(self.settings.exclude_dirs)
        for row in self.store.missing_files(root.name):
            if row["container"]:
                left_out = path_left_out(row["container"].split("#", 1)[0], exclude, exclude_dirs)
            else:
                _claim, ignored = self._claim_for(root.name, row["rel_path"])
                left_out = ignored or path_left_out(row["rel_path"], exclude, exclude_dirs)
            if left_out:
                self.store.forget_file(row["file_id"])
                forgotten += 1
        return forgotten

    def _index_graph(self, report: ScanReport) -> None:
        """Derive the relations of the assets written since the last time, before their batch is committed.

        Writing a file's assets deletes the old ones, and with them every relation that
        touched them. So relations are made again for what was written and for the assets
        elsewhere that were linked to what was deleted: a curve in another folder that
        names a run keeps its link when the run is read again. Relations are derived data:
        when they cannot be derived the scan still stands, and says so in its log.
        """
        if not self._graph_ids and not self._graph_linked:
            return
        ids = [*self._graph_ids, *sorted(self._graph_linked)]
        self._graph_ids, self._graph_linked = [], set()
        try:
            report.edges_written += index_assets(self.store, ids)["edges"]
        except Exception as exc:  # never worth a scan for
            self.logger.warning("relations of %d asset(s) could not be derived: %s: %s",
                               len(ids), type(exc).__name__, str(exc)[:200])

    def _rebuild_graph(self, report: ScanReport) -> None:
        """Make every relation again when a template or a rule was written in this scan.

        Assets name templates and rules by name. An asset indexed before the template it
        names was written could not be linked to it; one rebuild from the assets makes the
        whole graph consistent. It takes a few seconds on a library of a hundred thousand
        assets, and only runs when one of these was written.
        """
        if not self._graph_hubs:
            return
        self._graph_hubs = False
        try:
            build_graph(self.store)
        except Exception as exc:
            self.logger.warning("relations could not be rebuilt: %s: %s", type(exc).__name__, str(exc)[:200])

    def _linked_outside(self, file_id: str) -> set[str]:
        """Assets of other files that a relation ties to this file's present assets.

        Asked before the file's assets are replaced, while the old ones and their relations
        are still there. Design notes are left out: they are re-linked through their evidence.
        """
        ids = [row[0] for row in self.store.conn.execute(
            "SELECT asset_id FROM file_assets WHERE file_id = ?", (file_id,))]
        if not ids:
            return set()
        linked = {row["src_id"] for row in self.store.edges_to(ids)}
        linked.update(row["dst_id"] for row in self.store.edges_from(ids))
        return {asset_id for asset_id in linked if asset_id not in ids and not asset_id.startswith("note:")}

    # ----------------------------------------------------------------- private
    def _claim_for(self, root_id: str, rel: str) -> tuple[_Claim | None, bool]:
        """(claim covering ``rel``, whether ``rel`` is in a folder left out entirely)."""
        folders = [""] + [
            parent.as_posix() for parent in PurePosixPath(rel).parents if str(parent) != "."
        ]
        for folder in reversed(folders):
            claim = self._claims.get((root_id, folder))
            if claim is None or rel == claim.entry_rel:
                continue
            if rel in claim.files:
                return claim, False
            for prefix in claim.ignores:
                if rel == prefix or rel.startswith(prefix + "/"):
                    return claim, True
        return None, False

    def _register_claims(self, row: Any, payload: dict[str, Any]) -> None:
        folder = str(PurePosixPath(row["rel_path"]).parent)
        folder = "" if folder == "." else folder

        def full(rel: str) -> str:
            rel = rel.strip("/")
            if ".." in PurePosixPath(rel).parts:  # a claim may never leave its folder
                raise ValueError(f"claim escapes its folder: {rel}")
            return f"{folder}/{rel}" if folder else rel

        files = {full(rel) for rel in payload.get("files", [])}
        ignores = tuple(full(rel).rstrip("/") for rel in payload.get("ignore", []))
        key = (row["root_id"], folder)
        known = self._claims.get(key)
        if known is not None:  # two trigger files in one folder: union, first owner wins
            known.files.update(files)
            known.ignores = tuple(sorted({*known.ignores, *ignores}))
            return
        self._claims[key] = _Claim(
            owner_file_id=row["file_id"], connector_id=row["connector_id"],
            connector_version=row["connector_version"], level=row["level"],
            entry_rel=row["rel_path"], files=files, ignores=ignores,
        )

    def _walk_claim_tree(
        self,
        folder: Path,
        root_path: Path,
        exclude: list[str],
        ignore_dirs: tuple[str, ...] = (),
    ) -> list[str]:
        """Recursively list non-excluded relative POSIX file paths under a trigger folder."""
        exclude_dirs = {d.lower() for d in self.settings.exclude_dirs}
        root_abs = root_path.resolve()
        folder_abs = folder.resolve()
        ignored = {item.replace("\\", "/").strip("/") for item in ignore_dirs if item}
        found: list[str] = []
        stack: list[tuple[Path, str]] = [(folder_abs, "")]
        while stack:
            current, rel_sub = stack.pop()
            try:
                with os.scandir(current) as entries:
                    listing = sorted(entries, key=lambda e: e.name)
            except OSError:
                continue
            subdirs: list[tuple[Path, str]] = []
            for entry in listing:
                sub_rel = f"{rel_sub}/{entry.name}" if rel_sub else entry.name
                entry_path = Path(entry.path)
                try:
                    root_rel = entry_path.resolve().relative_to(root_abs).as_posix()
                except ValueError:
                    root_rel = sub_rel
                if entry.is_dir(follow_symlinks=False):
                    if dir_excluded(entry.name, exclude_dirs):
                        continue
                    if sub_rel in ignored or any(sub_rel.startswith(p + "/") for p in ignored):
                        continue
                    if _excluded(root_rel, exclude):
                        continue
                    subdirs.append((entry_path, sub_rel))
                elif entry.is_file(follow_symlinks=False):
                    if _excluded(root_rel, exclude):
                        continue
                    found.append(sub_rel)
            stack.extend(reversed(subdirs))
        found.sort()
        return found

    def _claims_changed(
        self, root_path: Path, row: Any, exclude: list[str] | None = None
    ) -> bool:
        """True when a claimed file changed, or a new file appeared under the trigger folder."""
        for claimed in self.store.claimed_rows(row["file_id"]):
            try:
                stat = (root_path / claimed["rel_path"]).stat()
            except OSError:
                return True
            if stat.st_size != claimed["size"] or stat.st_mtime_ns != claimed["mtime_ns"]:
                return True
        if row["claims_json"]:
            try:
                payload = json.loads(row["claims_json"])
            except (ValueError, TypeError):
                return False
            recorded_dir_files = payload.get("dir_files")
            if isinstance(recorded_dir_files, list):
                folder_rel = PurePosixPath(row["rel_path"]).parent
                folder = root_path if str(folder_rel) in (".", "") else root_path / folder_rel
                if not folder.is_dir():
                    return True
                ignore_dirs = tuple(str(x) for x in (payload.get("ignore") or ()))
                current_files = self._walk_claim_tree(
                    folder, root_path, list(exclude or ()), ignore_dirs
                )
                if current_files != recorded_dir_files:
                    return True
        return False

    def _load_claims(self, owner_file_id: str | None) -> None:
        row = self.store.get_file_by_id(owner_file_id) if owner_file_id else None
        if row is None or not row["claims_json"]:
            return
        try:
            self._register_claims(row, json.loads(row["claims_json"]))
        except (ValueError, TypeError):  # a stale or malformed record: ignore it
            return

    def _members_stale(self, root_id: str, rel: str) -> bool:
        """True when a member of this archive would be recorded differently today than it was then.

        The connector that read a member is named on its row. Several connectors can share an
        extension and the member's file is gone after the scan, so only that name tells which
        one took it: the member is stale when that connector is no longer registered, or when it
        records another version stamp today (its own version, the optional libraries present, the
        settings it follows). A member the catalog took is stale when the catalog's stamp changed.
        """
        for row in self.store.contained(root_id, rel):
            if row["status"] in ("claimed", "missing"):
                continue
            recorded = row["connector_id"]
            if recorded == self.catalog.id:
                if row["connector_version"] != self._stamp(self.catalog, row["ext"]):
                    return True
                continue
            plugin = self.registry.get(recorded) if recorded else None
            if plugin is None:  # read again by whatever takes its place
                return True
            if row["connector_version"] != self._stamp(plugin, row["ext"]):
                return True
        return False

    def _stamp(self, plugin: Any, ext: str) -> str:
        """The version recorded for a file: the plugin's, the optional parts it has, the settings it reads."""
        version = self.registry.stamp(plugin, ext, fallback=plugin is self.catalog)
        keys = getattr(plugin, "settings", ())
        if keys:
            version += "|" + ",".join(f"{key}={getattr(self.settings, key)}" for key in keys)
        return version

    def _note(self, report: ScanReport, rel: str, status: str, level: int) -> None:
        ext = PurePosixPath(rel).suffix.lstrip(".").lower()
        stat = report.per_ext.setdefault(ext, ExtStat())
        stat.count += 1
        stat.by_status[status] = stat.by_status.get(status, 0) + 1
        stat.max_level = max(stat.max_level, level)

    def _error(self, report: ScanReport, rel: str, message: str) -> None:
        if len(report.errors) < 100:
            report.errors.append({"path": rel, "error": message[:300]})
        self.logger.warning("%s: %s", rel, message[:300])

    def _maybe_commit(self, report: ScanReport) -> None:
        self._since_commit += 1
        if self._since_commit >= self.settings.batch_size:
            self._index_graph(report)  # with the batch's assets, in one transaction
            self.store.commit()
            self._since_commit = 0
            self._commits += 1
            if self._commits % 200 == 0:
                self._fold_log()  # keeps the log from growing without bound on a long scan

    def _fold_log(self) -> None:
        """Write the database's log back into its file. A reader in the way just makes it wait for the next time."""
        try:
            self.store.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.OperationalError:
            pass

    def _context(self, rec: FileRecord, file_id: str | None = None) -> ExtractContext:
        """A context whose scratch folder is created only if a connector asks for it."""
        file_id = file_id or file_id_for(rec.root_id, rec.rel_path)
        return ExtractContext(
            rec,
            work_dir=self.home / "tmp" / file_id,
            derived_dir=self.home / "derived" / rec.root_id / file_id,
            settings=asdict(self.settings),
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
        record = FileRecord(
            path=path,
            rel_path=rel,
            name=path.name,
            ext=path.suffix.lstrip(".").lower(),
            size=stat.st_size,
            mtime_ns=stat.st_mtime_ns,
            content_sha256="",
            root_id=root.name,
            root_path=root_path,
            container=container,
            depth=depth,
            siblings=tuple(name for name in siblings if name != path.name)[:50],
        )
        self._ingest(root, record, report, seen, dry_run, force)

    def _ingest(
        self,
        root: RootConfig,
        record: FileRecord,
        report: ScanReport,
        seen: set[str],
        dry_run: bool,
        force: bool,
    ) -> None:
        """Route one file: claim check, change check, then extraction or expansion.

        ``record.path`` is None for an archive member that was never written to
        disk; such a member already carries its content hash and can only be
        cataloged.
        """
        rel = record.rel_path
        virtual = record.path is None
        root_path = record.root_path
        report.seen += 1
        too_large = record.size > (self.settings.max_file_mb << 20)
        if too_large and dry_run:
            report.too_large += 1
            self._note(report, rel, "too_large", 0)
            return

        # A file owned by a folder-level connector is listed, never read on its own.
        existing = self.store.get_file(root.name, rel)
        claim, ignored = self._claim_for(root.name, rel)
        if claim is None and existing is not None and existing["status"] == "claimed":
            self._load_claims(existing["claimed_by"])  # owner skipped as unchanged
            claim, ignored = self._claim_for(root.name, rel)
        if claim is not None:
            if ignored:
                # Solver output with thousands of files: not worth a row each.
                if existing is not None and not dry_run:
                    self.store.forget_file(existing["file_id"])
                    report.forgotten += 1  # a record the folder's owner now leaves out on purpose
                report.ignored += 1
                return
            if dry_run:
                unchanged = (
                    existing is not None
                    and existing["claimed_by"] == claim.owner_file_id
                    and existing["size"] == record.size
                    and existing["mtime_ns"] == record.mtime_ns
                )
                if unchanged:
                    report.skipped += 1
                else:
                    report.would_process += 1
                return
            self._record_claimed(root.name, record, claim, report, seen, existing)
            return

        # A member that was never written to disk carries its hash from the archive;
        # an empty one there means hashing was skipped, not that the file is unread.
        content: str | None = record.content_sha256 or (None if not virtual else "")

        def digest() -> str:
            # Oversized files are cataloged by name only; hashing them is not worth it.
            nonlocal content
            if too_large:
                return ""
            if content is None:
                report.bytes_hashed += record.size
                content = sha256_file(record.path)
            return content

        # A trigger file may hand its whole folder to one connector; else go by extension.
        trigger = None if virtual else self.registry.trigger_for(record.name, record.path)
        expander = (
            None if trigger or virtual else self.registry.expander_for(record.ext, record.path)
        ) if record.depth < self.settings.archive_depth else None
        connector = trigger or (None if expander else self.registry.resolve(record.ext, record.path))
        plugin: Connector | ContainerExpander = expander or connector or self.catalog

        stamp = self._stamp(plugin, record.ext)
        settled = (
            existing is not None
            and existing["status"] in _SETTLED
            and existing["connector_version"] == stamp
            and not force
        )
        if settled:
            same_stamp = (
                existing["size"] == record.size and existing["mtime_ns"] == record.mtime_ns
            )
            unchanged = record.depth == 0 and same_stamp
            if not unchanged:
                if dry_run and not virtual:
                    if record.depth == 0:
                        report.would_process += 1
                    return
                try:
                    cur_digest = digest()
                    if cur_digest and existing["content_sha256"]:
                        unchanged = existing["content_sha256"] == cur_digest
                    else:
                        unchanged = same_stamp
                except PermissionError as exc:  # unreadable is degraded; a vanished file is a failure
                    seen.add(existing["file_id"])
                    self._degrade(
                        record, existing["file_id"], self.catalog.id,
                        self._stamp(self.catalog, record.ext),
                        f"cannot read: {exc}", report,
                    )
                    return
            if unchanged:
                # A skipped archive takes its whole subtree with it, at any depth: vouch for
                # every member. Unless one of them now has a newer connector, in which case
                # the archive has to be unpacked again.
                dirty = expander is not None and self._members_stale(root.name, rel)
                if not dirty and existing["claims_json"]:
                    # The trigger file itself did not change; did anything it claimed?
                    dirty = self._claims_changed(root_path, existing, list(root.exclude))
                if not dirty:
                    members = (
                        self.store.contained_file_ids(root.name, rel) if expander is not None else []
                    )
                    seen.update(members)
                    seen.add(existing["file_id"])
                    report.skipped += 1 + len(members)
                    report.seen += len(members)
                    if record.depth == 0 and not same_stamp:
                        self.store.touch_file(existing["file_id"], record.size, record.mtime_ns)
                    if existing["claims_json"]:
                        self._register_claims(existing, json.loads(existing["claims_json"]))
                    return
        if dry_run:
            report.would_process += 1
            return

        try:
            content_hash = digest()
        except PermissionError as exc:  # unreadable stays on record; a vanished file is a failure
            rec = replace(record, content_sha256=f"unreadable:{rel}")
            file_id = self.store.upsert_file(rec)
            seen.add(file_id)
            self._degrade(
                rec, file_id, self.catalog.id, self._stamp(self.catalog, record.ext),
                f"cannot read: {exc}", report,
            )
            return
        prev_content_sha256 = existing["content_sha256"] if existing is not None else None
        rec = replace(record, content_sha256=content_hash or "")
        file_id = self.store.upsert_file(rec)
        seen.add(file_id)
        if too_large:
            self._catalog_only(
                rec, file_id, report, status="too_large", error="over the size limit",
                prev_content_sha256=prev_content_sha256,
            )
        elif expander is not None:
            self._expand(
                root, root_path, rec, file_id, expander, report, seen, force,
                prev_content_sha256=prev_content_sha256,
            )
        else:
            assert connector is not None or plugin is self.catalog
            self._extract(
                rec, file_id, plugin, report, stamp,
                root_exclude=list(root.exclude),
                prev_content_sha256=prev_content_sha256,
            )  # type: ignore[arg-type]

    def _record_claimed(
        self, root_name: str, record: FileRecord, claim: _Claim, report: ScanReport,
        seen: set[str], existing: Any,
    ) -> None:
        same = (
            existing is not None
            and existing["status"] == "claimed"
            and existing["claimed_by"] == claim.owner_file_id
            and existing["size"] == record.size
            and existing["mtime_ns"] == record.mtime_ns
            and existing["level"] == claim.level
        )
        if same:
            file_id = existing["file_id"]
        else:
            file_id = self.store.record_claimed(
                root_name, record.rel_path, record.name, record.ext, record.size,
                record.mtime_ns, record.container, record.depth, claim.owner_file_id,
                claim.connector_id, claim.connector_version, claim.level,
            )
        seen.add(file_id)
        report.skipped += 1
        report.claimed += 1
        self._note(report, record.rel_path, "claimed", claim.level)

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
        prev_content_sha256: str | None = None,
    ) -> None:
        """Record a file at level 0 so it stays findable and shows in coverage."""
        ids: list = []
        try:
            ids = list(self.catalog.extract_for(rec))
            ids = self.store.replace_assets(
                file_id, ids,
                content_sha256=rec.content_sha256 or f"unhashed:{rec.rel_path}",
                connector_id=self.catalog.id, connector_version=self.catalog.version,
                prev_content_sha256=prev_content_sha256,
            )
            self.store.finish_file(file_id, status=status, connector_id=connector_id,
                                   connector_version=connector_version, level=0, n_assets=len(ids),
                                   error=error)
        except Exception as exc:  # a record that cannot be written must not stop the scan
            self._error(report, rec.rel_path, f"could not be recorded: {type(exc).__name__}: {exc}")
            try:
                self.store.finish_file(
                    file_id, status="failed", connector_id=connector_id,
                    connector_version=connector_version, level=0, error="could not be recorded",
                )
            except Exception:
                pass
        counter = "too_large" if status == "too_large" else "degraded"
        setattr(report, counter, getattr(report, counter) + 1)
        self._note(report, rec.rel_path, status, 0)

    def _extract(
        self,
        rec: FileRecord,
        file_id: str,
        connector: Connector,
        report: ScanReport,
        stamp: str,
        *,
        root_exclude: list[str] | None = None,
        prev_content_sha256: str | None = None,
    ) -> None:
        linked = self._linked_outside(file_id)  # asked while the old assets and relations are still there
        ctx = self._context(rec, file_id)
        try:
            drafts = [
                draft for draft in connector.extract(ctx)
                if draft.title or draft.text or draft.fields
            ]
        except Exception as exc:  # a broken file must not stop the scan
            ctx.cleanup()
            self._degrade(rec, file_id, connector.id, stamp,
                          f"{type(exc).__name__}: {exc}", report)
            return
        ctx.cleanup()
        if not drafts:
            self.store.finish_file(file_id, status="empty", connector_id=connector.id,
                                   connector_version=stamp, level=0)
            report.empty += 1
            self._note(report, rec.rel_path, "empty", 0)
            return
        try:
            has_claims = bool(ctx.claims or ctx.ignore_dirs)
            asset_sha = rec.content_sha256
            claims: dict[str, Any] | None = None
            if has_claims:
                folder_path = rec.path.parent if rec.path is not None else None
                dir_files: list[str] | None = None
                if folder_path is not None and folder_path.is_dir():
                    dir_files = self._walk_claim_tree(
                        folder_path, rec.root_path, list(root_exclude or ()), tuple(sorted(ctx.ignore_dirs))
                    )
                claims = {
                    "files": sorted(ctx.claims),
                    "ignore": sorted(ctx.ignore_dirs),
                }
                if dir_files is not None:
                    claims["dir_files"] = dir_files
                if ctx.claims and folder_path is not None:
                    # Fold folder relative path into synthetic asset hash so identical trigger
                    # files in different folders never collide, while sibling updates inside the
                    # same run folder keep the run's asset_id (and vectors/links/notes) stable.
                    folder_rel = PurePosixPath(rec.rel_path).parent.as_posix()
                    h = hashlib.sha256(rec.content_sha256.encode("utf-8"))
                    h.update(f"\0folder\0{folder_rel}\0".encode("utf-8", "replace"))
                    asset_sha = h.hexdigest()
            ids = self.store.replace_assets(
                file_id, drafts, content_sha256=asset_sha,
                connector_id=connector.id, connector_version=stamp,
                prev_content_sha256=prev_content_sha256,
            )
            level = max(int(draft.level) for draft in drafts)
            self.store.finish_file(file_id, status=STATUS_OK, connector_id=connector.id,
                                   connector_version=stamp, level=level,
                                   n_assets=len(ids), claims=claims)
            if has_claims and claims is not None:
                self._register_claims(self.store.get_file_by_id(file_id), claims)
        except ValueError as exc:  # the connector claimed a path outside its folder
            self._degrade(rec, file_id, connector.id, stamp, str(exc), report)
            return
        except Exception as exc:  # content the library cannot store must not stop the scan
            self._degrade(rec, file_id, connector.id, stamp,
                          f"could not be recorded: {type(exc).__name__}: {exc}", report)
            return
        report.ok += 1
        report.assets_written += len(ids)
        self._note(report, rec.rel_path, "ok", level)
        self._graph_ids.extend(ids)
        self._graph_linked.update(linked)
        self._graph_hubs = self._graph_hubs or any(draft.kind in _GRAPH_HUBS for draft in drafts)
        self._index_sparam_waveforms(rec, connector, drafts, ids)
        self._maybe_commit(report)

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
        *,
        prev_content_sha256: str | None = None,
    ) -> None:
        ctx = self._context(rec, file_id)
        ctx.settings["interesting"] = self._interesting_extensions()
        ctx.settings["triggers"] = set(self.registry.trigger_names)
        stamp = self._stamp(expander, rec.ext)
        try:
            members = list(expander.expand(ctx))
        except Exception as exc:
            ctx.cleanup()
            self._degrade(rec, file_id, expander.id, stamp,
                          f"{type(exc).__name__}: {exc}", report)
            return
        listed = []
        for member in members:
            if isinstance(member, ArchiveMember):
                listed.append({"name": member.name, "size": member.size})
            else:
                try:
                    listed.append({"name": member[1], "size": member[0].stat().st_size})
                except OSError:
                    continue
        draft = AssetDraft(
            kind="archive",
            title=rec.name,
            locator="root",
            text="\n".join(item["name"] for item in listed),
            fields={**catalog_fields(rec), "n_members": len(listed), "members": listed[:300]},
            tags=["archive", rec.ext],
            level=Level.PARSED,
        )
        ids = self.store.replace_assets(
            file_id, [draft], content_sha256=rec.content_sha256,
            connector_id=expander.id, connector_version=stamp,
            prev_content_sha256=prev_content_sha256,
        )
        self.store.finish_file(file_id, status=STATUS_OK, connector_id=expander.id,
                               connector_version=stamp, level=Level.PARSED,
                               n_assets=len(ids))
        report.ok += 1
        report.assets_written += len(ids)
        self._note(report, rec.rel_path, "ok", Level.PARSED)
        self._maybe_commit(report)
        names = tuple(item["name"] for item in listed)
        try:
            for member in members:
                try:
                    if isinstance(member, ArchiveMember):
                        # Nothing would read this member but a catalog entry, so it was never
                        # written to disk: record it straight from the archive.
                        pure = PurePosixPath(member.name.replace("\\", "/"))
                        record = FileRecord(
                            path=None,
                            rel_path=f"{rec.rel_path}#{member.name}",
                            name=pure.name,
                            ext=pure.suffix.lstrip(".").lower(),
                            size=member.size,
                            mtime_ns=0,
                            content_sha256=member.sha256,
                            root_id=rec.root_id,
                            root_path=root_path,
                            container=rec.rel_path,
                            depth=rec.depth + 1,
                            siblings=tuple(name for name in names if name != member.name)[:50],
                        )
                        self._ingest(root, record, report, seen, False, force)
                    else:
                        self._process(root, root_path, member[0], f"{rec.rel_path}#{member[1]}",
                                      rec.rel_path, rec.depth + 1, names, report, seen, False, force)
                except Exception as exc:  # one hostile member leaves the rest of the archive standing
                    report.failed += 1
                    self._error(report, rec.rel_path, f"{type(exc).__name__}: {exc}")
        finally:
            ctx.cleanup()
            self.store.commit()

    def _interesting_extensions(self) -> frozenset[str]:
        """Extensions for which something more than a catalog entry would be done."""
        wanted = set()
        for plugin in self.registry.all():
            wanted.update(ext.lstrip(".").lower() for ext in plugin.extensions)
        return frozenset(wanted)


# ---------------------------------------------------------------------------
# Deterministic context backfill (merged from context_backfill.py)
# ---------------------------------------------------------------------------

_PREAMBLE_MAX_CHARS = 240
_SIBLING_LOCATORS = ("root", "s1", "s2", "p1")


def _clean_preamble_line(text: str) -> str:
    """Return the first non-empty line with collapsed whitespace."""
    for line in (text or "").splitlines():
        cleaned = " ".join(line.split())
        if cleaned:
            return cleaned
    return ""


def _build_preamble(siblings: list[tuple[int, str, str]]) -> str:
    """Build a deterministic overview preamble (<=240 chars) from ranked sibling rows."""
    if not siblings:
        return ""
    siblings_sorted = sorted(siblings, key=lambda item: item[0])
    doc_title = ""
    overview_line = ""
    for _prio, sib_title, sib_text in siblings_sorted:
        title_clean = " ".join((sib_title or "").split())
        if not doc_title and title_clean:
            doc_title = title_clean
        line = _clean_preamble_line(sib_text)
        if not overview_line and line:
            if not doc_title or line.lower() != doc_title.lower():
                overview_line = line
        if doc_title and overview_line:
            break
    if not overview_line:
        for _prio, _sib_title, sib_text in siblings_sorted:
            line = _clean_preamble_line(sib_text)
            if line:
                overview_line = line
                break
    if doc_title and overview_line:
        if overview_line.lower().startswith(doc_title.lower()) or doc_title.lower() in overview_line.lower():
            preamble = overview_line
        else:
            preamble = f"{doc_title} · {overview_line}"
    else:
        preamble = doc_title or overview_line
    preamble = preamble.strip()
    if len(preamble) > _PREAMBLE_MAX_CHARS:
        preamble = preamble[:_PREAMBLE_MAX_CHARS].rstrip()
    return preamble


def backfill_short_asset_context(
    store: Store,
    *,
    max_text_chars: int = 450,
    max_siblings_per_file: int = 40,
    limit: int | None = None,
    batch_size: int = 250,
) -> dict[str, int]:
    """Backfill ``fields_json.context_preamble`` and refresh ``assets_fts`` for short sections/tables.

    Skips mega-index files whose total asset count exceeds ``max_siblings_per_file`` so
    shared navigation headers are never copied onto hundreds of unrelated micro-tables.
    Returns ``{"scanned": ..., "updated": ..., "skipped": ...}``.
    """
    from .textutil import token_string

    if limit is not None and limit <= 0:
        return {"scanned": 0, "updated": 0, "skipped": 0}
    step = max(int(batch_size), 1)
    query_sql = (
        "SELECT a.asset_id, a.kind, a.title, a.text, a.fields_json, a.tags_json "
        "FROM assets a "
        "WHERE a.kind IN ('section', 'table') "
        "  AND length(a.text) <= ? "
        "  AND json_extract(a.fields_json, '$.context_preamble') IS NULL "
        "ORDER BY a.asset_id"
    )
    params: list[Any] = [int(max_text_chars)]
    if limit is not None:
        query_sql += " LIMIT ?"
        params.append(int(limit))

    rows = store.conn.execute(query_sql, params).fetchall()
    scanned = len(rows)
    if scanned == 0:
        return {"scanned": 0, "updated": 0, "skipped": 0}

    updated = 0
    skipped = 0
    pending_since_commit = 0
    loc_marks = ",".join("?" * len(_SIBLING_LOCATORS))

    for start in range(0, scanned, 400):
        chunk_rows = rows[start : start + 400]
        chunk_ids = [str(r["asset_id"]) for r in chunk_rows]
        id_marks = ",".join("?" * len(chunk_ids))

        mega_skip_ids: set[str] = set()
        if max_siblings_per_file > 0:
            fa_rows = store.conn.execute(
                f"SELECT asset_id, file_id FROM file_assets WHERE asset_id IN ({id_marks})",
                chunk_ids,
            ).fetchall()
            file_ids = list({str(r["file_id"]) for r in fa_rows})
            if file_ids:
                f_marks = ",".join("?" * len(file_ids))
                counts = {
                    str(r["file_id"]): int(r["cnt"])
                    for r in store.conn.execute(
                        f"SELECT file_id, COUNT(*) AS cnt FROM file_assets "
                        f"WHERE file_id IN ({f_marks}) GROUP BY file_id",
                        file_ids,
                    ).fetchall()
                }
                for r in fa_rows:
                    if counts.get(str(r["file_id"]), 0) > max_siblings_per_file:
                        mega_skip_ids.add(str(r["asset_id"]))

        sib_rows = store.conn.execute(
            f"SELECT fa_c.asset_id AS cand_id, a_s.kind AS sib_kind, a_s.locator AS sib_loc, "
            f"a_s.title AS sib_title, a_s.text AS sib_text, fa_s.ordinal AS sib_ord "
            f"FROM file_assets fa_c "
            f"JOIN file_assets fa_s ON fa_s.file_id = fa_c.file_id AND fa_s.asset_id != fa_c.asset_id "
            f"JOIN assets a_s ON a_s.asset_id = fa_s.asset_id "
            f"WHERE fa_c.asset_id IN ({id_marks}) "
            f"  AND (a_s.kind = 'document' OR a_s.locator IN ({loc_marks}))",
            (*chunk_ids, *_SIBLING_LOCATORS),
        ).fetchall()

        siblings_by_id: dict[str, list[tuple[int, str, str]]] = {}
        for srow in sib_rows:
            cid = str(srow["cand_id"])
            skind = srow["sib_kind"] or ""
            sloc = (srow["sib_loc"] or "").lower()
            sord = int(srow["sib_ord"]) if srow["sib_ord"] is not None else 999
            if skind == "document":
                prio = 0
            elif sloc in ("root", "s1", "p1"):
                prio = 1 + min(sord, 10)
            else:
                prio = 20 + min(sord, 10)
            siblings_by_id.setdefault(cid, []).append(
                (prio, srow["sib_title"] or "", srow["sib_text"] or "")
            )

        for row in chunk_rows:
            aid = str(row["asset_id"])
            if aid in mega_skip_ids:
                skipped += 1
                continue
            title = row["title"] or ""
            text = row["text"] or ""
            preamble = _build_preamble(siblings_by_id.get(aid, []))
            if not preamble:
                skipped += 1
                continue
            own_low = f"{title}\n{text}".lower()
            if preamble.lower() in own_low:
                skipped += 1
                continue
            try:
                fields = json.loads(row["fields_json"] or "{}")
            except (TypeError, ValueError):
                skipped += 1
                continue
            if not isinstance(fields, dict):
                skipped += 1
                continue
            try:
                tags = json.loads(row["tags_json"] or "[]")
            except (TypeError, ValueError):
                tags = []
            if not isinstance(tags, list):
                tags = []

            fields["context_preamble"] = preamble
            new_fields_json = json.dumps(fields, ensure_ascii=False, default=str)
            store.conn.execute(
                "UPDATE assets SET fields_json = ? WHERE asset_id = ?",
                (new_fields_json, aid),
            )
            store.fts_remove(aid)
            store.fts_add(
                aid,
                token_string(title),
                token_string(f"{preamble}\n{text}"),
                token_string(" ".join(str(t) for t in tags)),
            )
            updated += 1
            pending_since_commit += 1
            if pending_since_commit >= step:
                store.commit()
                pending_since_commit = 0

    if pending_since_commit > 0:
        store.commit()

    return {"scanned": scanned, "updated": updated, "skipped": skipped}
