"""Phase 6 on-demand single-file ingestion with explicit AEDT policy and single-instance lock."""

from __future__ import annotations

import json
import os
import sys
import time
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Any

from .config import LibraryConfig
from .connectors import default_registry
from .pipeline import Ingestor
from .store import Store

AEDT_EXTS = frozenset({"aedt", "aedtz"})
LOCK_REL = Path("tmp") / "ansys-read.lock"


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if sys.platform == "win32":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            synchronize = 0x00100000
            process_query_limited = 0x1000
            wait_object_0 = 0x00000000
            wait_timeout = 0x00000102
            handle = kernel32.OpenProcess(synchronize | process_query_limited, False, int(pid))
            if not handle:
                # ACCESS_DENIED (5) means the process exists but is not openable by us.
                return ctypes.GetLastError() == 5
            try:
                wait_rc = kernel32.WaitForSingleObject(handle, 0)
                if wait_rc == wait_object_0:
                    return False
                if wait_rc == wait_timeout:
                    return True
                exit_code = ctypes.c_ulong(0)
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return exit_code.value == 259  # STILL_ACTIVE
                return True
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _stale_after_seconds(config: LibraryConfig) -> float:
    return float(max(int(config.ingest.ansys_timeout_s) + 120, 600))


def acquire_ansys_lock(home: Path, *, stale_after_s: float) -> tuple[Path, str]:
    """Acquire ``tmp/ansys-read.lock`` atomically; clears stale locks once."""
    lock_path = home / LOCK_REL
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    token = uuid.uuid4().hex
    payload = json.dumps({"pid": os.getpid(), "started": time.time(), "token": token})

    for attempt in range(2):
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            stale = False
            holder_pid = 0
            try:
                data = json.loads(lock_path.read_text(encoding="utf-8"))
                holder_pid = int(data.get("pid") or 0)
                started = float(data.get("started") or 0.0)
                age = time.time() - started if started > 0 else stale_after_s + 1
                stale = (not _pid_alive(holder_pid)) or age > stale_after_s
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                try:
                    age = time.time() - lock_path.stat().st_mtime
                    stale = age > stale_after_s
                except OSError:
                    stale = True
            if stale and attempt == 0:
                # Rename aside atomically before deleting so two contenders cannot unlink a fresh lock.
                tombstone = lock_path.with_name(f"{lock_path.name}.stale.{os.getpid()}.{uuid.uuid4().hex}")
                try:
                    os.replace(lock_path, tombstone)
                except OSError:
                    continue
                try:
                    tombstone.unlink(missing_ok=True)
                except OSError:
                    pass
                continue
            raise RuntimeError(
                f"another AEDT read is already running (lock: {lock_path.name}, pid={holder_pid or 'unknown'})"
            ) from None
        else:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
            return lock_path, token
    raise RuntimeError(f"could not acquire AEDT read lock: {lock_path.name}")


def release_ansys_lock(lock_path: Path, token: str) -> None:
    """Release the lock only if it still carries our ownership token."""
    try:
        data = json.loads(lock_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError):
        return
    if data.get("token") == token:
        try:
            lock_path.unlink()
        except OSError:
            pass


def check_aedt_policy(config: LibraryConfig, *, allow_aedt: bool = False) -> tuple[bool, str]:
    """Return ``(l2_allowed, reason)`` for on-demand PyAEDT reads."""
    if not config.ingest.ansys_read:
        return (
            False,
            "PyAEDT L2 reads are disabled; set [ingest] ansys_read = true and install the ansys extra",
        )
    if not config.ingest.ansys_agent_read and not allow_aedt:
        return (
            False,
            "on-demand AEDT launch requires [ingest] ansys_agent_read = true or explicit --allow-aedt / allow_aedt=true",
        )
    return (True, "allowed")


def read_file(
    store: Store,
    config: LibraryConfig,
    root_name: str,
    rel_path: str,
    *,
    force: bool = False,
    allow_aedt: bool = False,
    guard: bool = True,
) -> dict[str, Any]:
    """Read and ingest a single file inside ``root_name``.

    For ``.aedt`` / ``.aedtz`` files:
    - If ``allow_aedt=True`` while ``ansys_read=False``, raises ``PermissionError``.
    - If L2 PyAEDT is permitted (``ansys_read=True`` and either ``ansys_agent_read=True``
      or ``allow_aedt=True``), acquires ``tmp/ansys-read.lock`` and runs with L2 enabled.
    - Otherwise falls back to zero-AEDT static L1 parsing (``ansys_read=False`` override
      for this call) so no vendor process is started unexpectedly.
    """
    root = config.root(root_name)
    if root is None:
        known = [r.name for r in config.roots]
        hint = (
            f" (registered roots: {', '.join(known)})"
            if known
            else " (no roots registered yet; run: dkb root add <name> <path>)"
        )
        raise ValueError(f"unknown root: {root_name}{hint}")

    ext = Path(str(rel_path).replace("\\", "/")).suffix.lstrip(".").lower()
    registry = default_registry(config.connectors_disabled)
    if ext not in AEDT_EXTS:
        ingestor = Ingestor(store, registry, config.home, config.ingest, guard=guard)
        return ingestor.read_one(root, rel_path, force=force)

    l2_allowed, reason = check_aedt_policy(config, allow_aedt=allow_aedt)
    if allow_aedt and not config.ingest.ansys_read:
        raise PermissionError(reason)

    if l2_allowed:
        lock_path, token = acquire_ansys_lock(config.home, stale_after_s=_stale_after_seconds(config))
        try:
            ingestor = Ingestor(store, registry, config.home, config.ingest, guard=guard)
            result = ingestor.read_one(root, rel_path, force=force)
            result["aedt_mode"] = "pyaedt_l2"
            result["l2_allowed"] = True
            return result
        finally:
            release_ansys_lock(lock_path, token)

    static_settings = replace(config.ingest, ansys_read=False)
    ingestor = Ingestor(store, registry, config.home, static_settings, guard=guard)
    result = ingestor.read_one(root, rel_path, force=force)
    result["aedt_mode"] = "static_l1"
    result["l2_allowed"] = False
    result["l2_hint"] = reason
    return result
