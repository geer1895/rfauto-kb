"""Incremental live directory watcher for ``design-kb`` libraries.

Watches all registered ``config.roots`` strictly READ-ONLY using pure-stdlib
``mtime_ns`` + ``size`` snapshots, with optional lazy-imported ``watchdog``
event triggering to wake the worker thread faster than polling.

Only added, modified, or deleted files are processed on each cycle by reusing
:class:`design_kb.pipeline.Ingestor`.
"""

from __future__ import annotations

import logging
import os
import threading
from collections import deque
from pathlib import Path
from typing import Any

from .config import DEFAULT_EXCLUDE_DIRS, LibraryConfig, RootConfig
from .connectors import default_registry
from .pipeline import Ingestor, _excluded, dir_excluded, is_within
from .store import STATUS_MISSING, Store, file_id_for, utcnow
from .waveforms import is_touchstone_ext

_LOGGER = logging.getLogger("design_kb.watcher")

_TOUCHSTONE_EXTS = frozenset({"s1p", "s2p", "s3p", "s4p", "s5p", "s6p", "s7p", "s8p", "snp", "ts"})

Snapshot = dict[tuple[str, str], tuple[int, int]]


def _probe_watchdog() -> bool:
    """Return True if optional ``watchdog`` package can be imported."""
    try:
        from watchdog.events import FileSystemEventHandler  # noqa: F401
        from watchdog.observers import Observer  # noqa: F401
    except ImportError:
        return False
    return True


def _build_snapshot(
    roots: list[RootConfig],
    exclude_dirs: set[str],
    home_resolved: Path,
) -> tuple[Snapshot, dict[str, set[str]]]:
    """Walk all configured roots read-only and capture ``(size, mtime_ns)`` per file.

    Returns ``(snapshot, per_root_rel_paths)`` where snapshot keys are
    ``(root.name, rel_posix)``.
    """
    snap: Snapshot = {}
    per_root: dict[str, set[str]] = {}
    for root in roots:
        rels: set[str] = set()
        per_root[root.name] = rels
        base = Path(root.path).expanduser().resolve()
        if not base.is_dir():
            continue
        skip_inside = (home_resolved,) if is_within(home_resolved, base) else ()
        exclude_globs = list(root.exclude)

        for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
            rel_dir = os.path.relpath(dirpath, base).replace("\\", "/")
            if rel_dir == ".":
                rel_dir = ""
            kept_dirs: list[str] = []
            for dname in dirnames:
                child = Path(dirpath) / dname
                if any(is_within(child, sp) for sp in skip_inside):
                    continue
                if dir_excluded(dname, exclude_dirs):
                    continue
                cand = f"{rel_dir}/{dname}" if rel_dir else dname
                if exclude_globs and _excluded(cand, exclude_globs):
                    continue
                kept_dirs.append(dname)
            kept_dirs.sort()
            dirnames[:] = kept_dirs

            for fname in sorted(filenames):
                full = Path(dirpath) / fname
                if any(is_within(full, sp) for sp in skip_inside):
                    continue
                rel = f"{rel_dir}/{fname}" if rel_dir else fname
                if exclude_globs and _excluded(rel, exclude_globs):
                    continue
                try:
                    if full.is_symlink():
                        continue
                    st = full.stat()
                except OSError:
                    continue
                snap[(root.name, rel)] = (int(st.st_size), int(st.st_mtime_ns))
                rels.add(rel)
    return snap, per_root


class LibraryWatcher:
    """Thread-safe incremental watcher over all roots in a ``design-kb`` library."""

    def __init__(
        self,
        home_or_config: str | Path | LibraryConfig,
        *,
        poll_interval_s: float = 2.0,
        debounce_s: float = 1.0,
        refresh_waveforms: bool = True,
        use_watchdog: bool = True,
        max_events: int = 200,
        guard: bool = False,
        root_name: str | None = None,
        embed: bool = False,
    ) -> None:
        if isinstance(home_or_config, LibraryConfig):
            self.config = home_or_config
        else:
            self.config = LibraryConfig.load(Path(home_or_config))

        if root_name is not None and self.config.root(root_name) is None:
            known = ", ".join(r.name for r in self.config.roots) or "(none)"
            raise ValueError(f"unknown root: {root_name!r} (registered: {known})")

        self.db_path = self.config.home / "dkb.sqlite3"
        self.poll_interval_s = max(0.05, float(poll_interval_s))
        self.debounce_s = max(0.0, float(debounce_s))
        self.refresh_waveforms = bool(refresh_waveforms)
        self.guard = bool(guard)
        self.root_name = root_name
        self.embed = bool(embed)
        self._max_events = max(1, int(max_events))

        self._backend = "watchdog" if (use_watchdog and _probe_watchdog()) else "polling"
        self._lock = threading.Lock()
        self._scan_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._dirty_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._observer: Any = None
        self._running = False
        self._last_snapshot: Snapshot | None = None
        self._events: deque[dict[str, Any]] = deque(maxlen=self._max_events)
        self._last_scan_at = ""

    def _active_roots(self) -> list[RootConfig]:
        if self.root_name is None:
            return list(self.config.roots)
        matched = self.config.root(self.root_name)
        return [matched] if matched is not None else []

    @property
    def backend(self) -> str:
        return self._backend

    def _exclude_dirs(self) -> set[str]:
        combined = {d.lower() for d in DEFAULT_EXCLUDE_DIRS}
        combined.update(d.lower() for d in self.config.ingest.exclude_dirs)
        return combined

    def _record_event(self, event: dict[str, Any]) -> None:
        with self._lock:
            self._events.append(event)

    def recent_events(self, limit: int | None = None) -> list[dict[str, Any]]:
        """Return buffered watch events in chronological order."""
        with self._lock:
            items = [dict(ev) for ev in self._events]
        if limit is not None:
            if limit <= 0:
                return []
            return items[-int(limit):]
        return items

    def status(self) -> dict[str, Any]:
        """Return lightweight watcher state without touching disk or DB."""
        with self._lock:
            return {
                "running": self._running,
                "backend": self._backend,
                "roots_count": len(self._active_roots()),
                "root_filter": self.root_name,
                "embed": self.embed,
                "guard": self.guard,
                "n_events": len(self._events),
                "last_scan_at": self._last_scan_at,
            }

    def _diff_initial(
        self,
        store: Store,
        current: Snapshot,
        per_root: dict[str, set[str]],
        roots: list[RootConfig] | None = None,
    ) -> tuple[list[tuple[str, str]], list[tuple[str, str]], list[tuple[str, str]]]:
        """Compare the first disk snapshot against existing non-missing DB rows."""
        added: list[tuple[str, str]] = []
        modified: list[tuple[str, str]] = []
        deleted: list[tuple[str, str]] = []

        for root in (roots if roots is not None else self._active_roots()):
            rows = store.conn.execute(
                "SELECT rel_path, size, mtime_ns FROM files "
                "WHERE root_id = ? AND status != ? AND container IS NULL",
                (root.name, STATUS_MISSING),
            ).fetchall()
            db_map = {
                str(r["rel_path"]): (int(r["size"]), int(r["mtime_ns"])) for r in rows
            }
            disk_rels = per_root.get(root.name, set())
            for rel in sorted(disk_rels):
                key = (root.name, rel)
                if rel not in db_map:
                    added.append(key)
                elif db_map[rel] != current[key]:
                    modified.append(key)
            for rel in sorted(db_map):
                if rel not in disk_rels:
                    deleted.append((root.name, rel))
        return added, modified, deleted

    def _refresh_waveforms_for_assets(
        self,
        store: Store,
        root_path: Path,
        rel_path: str,
        assets: list[dict[str, Any]],
    ) -> int:
        refreshed = 0
        if not self.refresh_waveforms:
            return 0
        target = (root_path / rel_path).resolve()
        if not target.is_file():
            return 0
        ext = target.suffix.lstrip(".").lower()
        for asset in assets:
            if asset.get("kind") != "s_param":
                continue
            asset_id = str(asset["asset_id"])
            exists = store.conn.execute(
                "SELECT 1 FROM waveform_signatures WHERE asset_id = ?", (asset_id,)
            ).fetchone()
            if exists is not None:
                continue
            try:
                from .waveforms import (
                    index_waveform_from_csv,
                    index_waveform_from_touchstone,
                )

                if is_touchstone_ext(ext):
                    index_waveform_from_touchstone(store, asset_id, target)
                    refreshed += 1
                elif ext == "csv":
                    index_waveform_from_csv(store, asset_id, target)
                    refreshed += 1
            except Exception as exc:
                _LOGGER.warning(
                    "watcher waveform refresh failed for %s: %s: %s",
                    rel_path, type(exc).__name__, str(exc)[:160],
                )
        return refreshed

    def run_once(self) -> list[dict[str, Any]]:
        """Diff roots against the last snapshot and incrementally ingest changes."""
        with self._scan_lock:
            roots = self._active_roots()
            roots_by_name = {r.name: r for r in roots}
            home_resolved = self.config.home.resolve()
            exclude_dirs = self._exclude_dirs()

            current, per_root = _build_snapshot(roots, exclude_dirs, home_resolved)
            with self._lock:
                prev = self._last_snapshot

            now = utcnow()
            events: list[dict[str, Any]] = []

            if prev is not None and current == prev:
                with self._lock:
                    self._last_scan_at = now
                return events

            store = Store.open(self.db_path, threaded=False)
            try:
                if prev is None:
                    added, modified, deleted = self._diff_initial(store, current, per_root, roots)
                else:
                    added = sorted(k for k in current if k not in prev)
                    modified = sorted(k for k in current if k in prev and prev[k] != current[k])
                    deleted = sorted(k for k in prev if k not in current)

                registry = default_registry(self.config.connectors_disabled)
                ingestor = Ingestor(
                    store,
                    registry,
                    self.config.home,
                    self.config.ingest,
                    guard=self.guard,
                )

                failed_keys: set[tuple[str, str]] = set()
                for action, keys in (("added", added), ("modified", modified)):
                    for root_name, rel_path in keys:
                        root = roots_by_name.get(root_name)
                        if root is None:
                            continue
                        try:
                            res = ingestor.read_one(root, rel_path, force=False)
                            wf_count = 0
                            if not res.get("cached"):
                                root_path = Path(root.path).expanduser().resolve()
                                wf_count = self._refresh_waveforms_for_assets(
                                    store, root_path, rel_path, res.get("assets", [])
                                )
                            ev: dict[str, Any] = {
                                "event": action,
                                "root": root_name,
                                "rel_path": rel_path,
                                "status": res.get("status", "unknown"),
                                "assets": len(res.get("assets", [])),
                                "cached": bool(res.get("cached", False)),
                                "waveforms_refreshed": wf_count,
                                "at": utcnow(),
                            }
                        except Exception as exc:
                            failed_keys.add((root_name, rel_path))
                            ev = {
                                "event": action,
                                "root": root_name,
                                "rel_path": rel_path,
                                "status": "error",
                                "error": f"{type(exc).__name__}: {exc}",
                                "at": utcnow(),
                            }
                        events.append(ev)
                        self._record_event(ev)

                if deleted:
                    deleted_by_root: dict[str, list[str]] = {}
                    for root_name, rel_path in deleted:
                        deleted_by_root.setdefault(root_name, []).append(rel_path)

                    for root_name, rel_paths in sorted(deleted_by_root.items()):
                        disk_rels = per_root.get(root_name, set())
                        seen_ids: set[str] = {
                            file_id_for(root_name, r) for r in disk_rels
                        }
                        # Keep container members of surviving archives intact.
                        for rel in disk_rels:
                            for member in store.contained_file_ids(root_name, rel):
                                seen_ids.add(member)
                        marked = store.mark_missing(root_name, seen_ids)
                        store.commit()
                        for rel_path in rel_paths:
                            ev = {
                                "event": "deleted",
                                "root": root_name,
                                "rel_path": rel_path,
                                "status": STATUS_MISSING,
                                "marked_missing": marked,
                                "at": utcnow(),
                            }
                            events.append(ev)
                            self._record_event(ev)

                if self.embed and (added or modified):
                    try:
                        from .cli.common import EMBED_KINDS
                        from .vectors import embed as embed_assets
                        from .vectors import encoder_cached

                        spec = self.config.models.vector_encoder or "hashing"
                        prov = self.config.models.onnx_provider
                        encoder = (
                            encoder_cached(spec, provider=prov) if prov else encoder_cached(spec)
                        )
                        roots_filter = [self.root_name] if self.root_name is not None else None
                        n_emb = embed_assets(store, encoder, EMBED_KINDS, roots=roots_filter)
                        if n_emb > 0:
                            emb_ev = {
                                "event": "embedded",
                                "root": self.root_name or "*",
                                "count": int(n_emb),
                                "encoder": encoder.name,
                                "at": utcnow(),
                            }
                            events.append(emb_ev)
                            self._record_event(emb_ev)
                    except Exception as exc:
                        _LOGGER.warning(
                            "watcher incremental embed failed: %s: %s",
                            type(exc).__name__,
                            str(exc)[:160],
                        )

                store.commit()
            finally:
                store.close()

            next_snapshot = dict(current)
            for failed_key in failed_keys:
                if prev is not None and failed_key in prev:
                    # Keep prior clean fingerprint so the modified file stays dirty for retry.
                    next_snapshot[failed_key] = prev[failed_key]
                else:
                    # Drop from seen snapshot so transient errors are retried even with unchanged mtime/size.
                    next_snapshot.pop(failed_key, None)

            with self._lock:
                self._last_snapshot = next_snapshot
                self._last_scan_at = now
            return events

    def _start_watchdog_observer(self) -> bool:
        try:
            from watchdog.events import FileSystemEventHandler
            from watchdog.observers import Observer
        except ImportError:
            return False

        dirty = self._dirty_event

        class _Handler(FileSystemEventHandler):
            def on_any_event(self, event: Any) -> None:
                if getattr(event, "is_directory", False):
                    return
                dirty.set()

        observer = Observer()
        handler = _Handler()
        scheduled = 0
        for root in self._active_roots():
            root_path = Path(root.path).expanduser().resolve()
            if root_path.is_dir():
                observer.schedule(handler, str(root_path), recursive=True)
                scheduled += 1
        if scheduled == 0:
            return False
        observer.start()
        self._observer = observer
        return True

    def _run_loop(self) -> None:
        try:
            self.run_once()
        except Exception as exc:
            _LOGGER.warning("watcher initial scan failed: %s: %s", type(exc).__name__, exc)

        while not self._stop_event.is_set():
            if self._observer is not None:
                triggered = self._dirty_event.wait(timeout=self.poll_interval_s)
                if self._stop_event.is_set():
                    break
                if triggered:
                    self._dirty_event.clear()
                    if self.debounce_s > 0 and self._stop_event.wait(timeout=self.debounce_s):
                        break
            else:
                if self._stop_event.wait(timeout=self.poll_interval_s):
                    break
            try:
                self.run_once()
            except Exception as exc:
                _LOGGER.warning("watcher cycle failed: %s: %s", type(exc).__name__, exc)

    def start(self) -> None:
        """Start the background watcher thread (idempotent if already running)."""
        with self._lock:
            if self._running:
                return
            self._stop_event.clear()
            self._dirty_event.clear()
            if self._backend == "watchdog":
                if not self._start_watchdog_observer():
                    self._backend = "polling"
            self._running = True
            thread = threading.Thread(target=self._run_loop, name="dkb-watcher", daemon=True)
            self._thread = thread
            thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        """Stop the background watcher thread and optional watchdog observer."""
        with self._lock:
            if not self._running and self._thread is None and self._observer is None:
                return
            self._stop_event.set()
            self._dirty_event.set()
            observer = self._observer
            thread = self._thread
            self._observer = None
            self._thread = None

        if observer is not None:
            try:
                observer.stop()
                observer.join(timeout=timeout)
            except Exception:
                pass
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout)

        with self._lock:
            self._running = False
