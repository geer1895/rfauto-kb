"""Poll configured roots and incrementally ingest new or changed files."""

from __future__ import annotations

import hashlib
import os
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from .config import LibraryConfig, RootConfig
from .connectors import default_registry
from .pipeline import Ingestor, _excluded, dir_excluded, is_within
from .store import Store
from .vectors import DEFAULT_EMBED_KINDS, embed, encoder_cached


def root_snapshot(
    root: RootConfig,
    exclude_dirs: set[str],
    skip_inside: Sequence[Path] = (),
) -> tuple[int, int, int, str]:
    """Lightweight fingerprint ``(n_files, total_bytes, max_mtime_ns, digest)`` of non-excluded files."""
    count = 0
    total_bytes = 0
    max_mtime_ns = 0
    base = Path(root.path).expanduser().resolve()
    if not base.is_dir():
        return (0, 0, 0, "")
    skip_paths = [Path(p).resolve() for p in skip_inside]
    entries: list[str] = []
    for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
        rel_dir = os.path.relpath(dirpath, base).replace("\\", "/")
        if rel_dir == ".":
            rel_dir = ""
        kept_dirs = []
        for name in dirnames:
            child_path = Path(dirpath) / name
            if any(is_within(child_path, sp) for sp in skip_paths):
                continue
            if dir_excluded(name, exclude_dirs):
                continue
            cand = f"{rel_dir}/{name}" if rel_dir else name
            if root.exclude and _excluded(cand, root.exclude):
                continue
            kept_dirs.append(name)
        dirnames[:] = kept_dirs
        for fname in filenames:
            full = Path(dirpath) / fname
            if any(is_within(full, sp) for sp in skip_paths):
                continue
            rel = f"{rel_dir}/{fname}" if rel_dir else fname
            if root.exclude and _excluded(rel, root.exclude):
                continue
            try:
                st = full.stat()
            except OSError:
                continue
            count += 1
            total_bytes += int(st.st_size)
            mtime = int(st.st_mtime_ns)
            if mtime > max_mtime_ns:
                max_mtime_ns = mtime
            entries.append(f"{rel}\0{st.st_size}\0{mtime}")
    entries.sort()
    hasher = hashlib.blake2b(digest_size=16)
    for item in entries:
        hasher.update(item.encode("utf-8", errors="surrogateescape"))
        hasher.update(b"\n")
    return (count, total_bytes, max_mtime_ns, hasher.hexdigest())


def watch_roots(
    config: LibraryConfig,
    store: Store,
    *,
    root_name: str | None = None,
    interval_s: float = 5.0,
    embed_new: bool = False,
    guard: bool = True,
    max_cycles: int | None = None,
    on_cycle: Callable[[dict[str, Any]], None] | None = None,
) -> list[dict[str, Any]]:
    """Watch one root (or all roots) and ingest whenever its snapshot changes.

    Intended both as a standing watcher and via ``max_cycles=1`` (``dkb watch --once``)
    as a post-run hook after simulation jobs finish.
    """
    if root_name is not None:
        target = config.root(root_name)
        if target is None:
            known = [r.name for r in config.roots]
            hint = (
                f" (registered roots: {', '.join(known)})"
                if known
                else " (no roots registered yet; run: dkb root add <name> <path>)"
            )
            raise ValueError(f"unknown root: {root_name}{hint}")
        targets = [target]
    else:
        targets = list(config.roots)
    if not targets:
        raise ValueError("no roots configured; run `dkb root add` first")

    exclude_dirs = {d.lower() for d in config.ingest.exclude_dirs}
    home_resolved = config.home.resolve()
    registry = default_registry(config.connectors_disabled)
    ingestor = Ingestor(store, registry, config.home, config.ingest, guard=guard)
    prev_snaps: dict[str, tuple[int, int, int, str]] = {}
    history: list[dict[str, Any]] = []
    cycle = 0

    try:
        while max_cycles is None or cycle < max_cycles:
            cycle += 1
            scanned: list[dict[str, Any]] = []
            need_embed = False
            for target in targets:
                target_path = Path(target.path).expanduser().resolve()
                skip_inside = (home_resolved,) if is_within(home_resolved, target_path) else ()
                snap = root_snapshot(target, exclude_dirs, skip_inside=skip_inside)
                if prev_snaps.get(target.name) != snap:
                    report = ingestor.scan(target)
                    prev_snaps[target.name] = snap
                    scanned.append({"root": target.name, **report.to_dict()})
                    if report.ok > 0 or report.forgotten > 0:
                        need_embed = True
            embedded = 0
            if embed_new and need_embed and config.models.vector_encoder:
                enc = encoder_cached(config.models.vector_encoder)
                embedded = embed(store, enc, DEFAULT_EMBED_KINDS)
                store.commit()
            summary = {"cycle": cycle, "scanned": scanned, "embedded": embedded}
            history.append(summary)
            if on_cycle is not None:
                on_cycle(summary)
            if max_cycles is not None and cycle >= max_cycles:
                break
            time.sleep(max(float(interval_s), 0.1))
    except KeyboardInterrupt:
        pass
    return history
