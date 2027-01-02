"""Fail-closed NDA isolation helpers (pure stdlib, zero optional dependencies).

All queries fail closed: database or schema errors propagate rather than
silently returning an empty set and weakening NDA isolation.
"""

from __future__ import annotations

import ipaddress
import os
import posixpath
import re
import socket
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .store import Store

_UNC_ADMIN_SHARE_RE = re.compile(
    r"^[\\/]{2}([^\\/]+)[\\/]+([A-Za-z])\$(?:[\\/]+(.*))?$",
    re.IGNORECASE,
)
_GLOBALROOT_RE = re.compile(r"^[\\/]{2}[?.][\\/]+globalroot(?:[\\/]|$)", re.IGNORECASE)
_FILE_URI_RE = re.compile(r"^file:", re.IGNORECASE)
_WIN_DRIVE_RE = re.compile(r"^([A-Za-z]):(?:[\\/]|$)")


def _norm_win_drive_path(text: str) -> str | None:
    """Normalize a Windows drive path lexically without consulting host cwd."""
    m = _WIN_DRIVE_RE.match(text)
    if not m:
        return None
    drive = m.group(1).lower()
    rest = text[2:].replace("\\", "/")
    norm = posixpath.normpath("/" + rest).lower()
    return f"{drive}:{norm}"


_HOSTNAMES_CACHE: tuple[tuple[str, Any, Any], frozenset[str]] | None = None


def clear_local_hostnames_cache() -> None:
    """Clear the cached local hostname set (e.g. after env or socket overrides)."""
    global _HOSTNAMES_CACHE
    _HOSTNAMES_CACHE = None


def _local_hostnames() -> frozenset[str]:
    global _HOSTNAMES_CACHE
    comp_raw = os.environ.get("COMPUTERNAME", "")
    key = (comp_raw, socket.gethostname, socket.getfqdn)
    cached = _HOSTNAMES_CACHE
    if cached is not None and cached[0] == key:
        return cached[1]
    names = {"localhost", "127.0.0.1", "::1", "[::1]"}
    comp = comp_raw.strip().lower()
    if comp:
        names.add(comp)
    try:
        host = str(socket.gethostname() or "").strip().lower()
        if host:
            names.add(host)
            names.add(host.split(".", 1)[0])
        fqdn = str(socket.getfqdn() or "").strip().lower()
        if fqdn:
            names.add(fqdn)
    except OSError:
        pass
    result = frozenset(names)
    _HOSTNAMES_CACHE = (key, result)
    return result


_local_hostnames.cache_clear = clear_local_hostnames_cache  # type: ignore[attr-defined]


def reject_file_uri(raw: str | Path) -> None:
    """Reject ``file:`` URIs so callers cannot bypass filesystem path checks."""
    text = str(raw).strip()
    if _FILE_URI_RE.match(text):
        raise ValueError("file:// URIs are not allowed")


def _strip_win_extended_prefix(text: str) -> str:
    """Normalize Windows device/extended-length/local-admin-share UNC paths and reject GLOBALROOT."""
    if not text.startswith(("\\\\", "//")):
        return text
    cur = text
    local_hosts: frozenset[str] | None = None
    for _ in range(4):
        if not cur.startswith(("\\\\", "//")):
            break
        if _GLOBALROOT_RE.match(cur):
            raise ValueError("GLOBALROOT device paths are not allowed")
        low = cur.lower()
        if low.startswith(("\\\\?\\unc\\", "//?/unc/", "\\\\.\\unc\\", "//./unc/")):
            cur = "\\\\" + cur[8:].replace("/", "\\")
            continue
        if cur.startswith(("\\\\?\\", "//?/", "\\\\.\\", "//./")):
            cur = cur[4:]
            continue
        unc_m = _UNC_ADMIN_SHARE_RE.match(cur)
        if unc_m:
            if local_hosts is None:
                local_hosts = _local_hostnames()
            host = unc_m.group(1).strip().lower().rstrip(".")
            is_local = host in local_hosts
            if not is_local:
                try:
                    is_local = ipaddress.ip_address(host.strip("[]")).is_loopback
                except ValueError:
                    is_local = False
            if is_local:
                drive = unc_m.group(2).upper() + ":"
                tail = (unc_m.group(3) or "").replace("/", "\\")
                cur = f"{drive}\\{tail}" if tail else f"{drive}\\"
                continue
        break
    if _GLOBALROOT_RE.match(cur):
        raise ValueError("GLOBALROOT device paths are not allowed")
    return cur


def resolve_clean_path(candidate: str | Path) -> Path:
    """Reject ``file:`` URIs/empty paths, strip Windows device prefixes, and resolve."""
    raw = str(candidate).strip()
    if not raw:
        raise ValueError("path must not be empty")
    reject_file_uri(raw)
    stripped = _strip_win_extended_prefix(raw)
    resolved = str(Path(stripped).resolve(strict=False))
    resolved = _strip_win_extended_prefix(resolved)
    return Path(resolved)


def normalize_fs_path(candidate: str | Path) -> str:
    """Return case/separator-normalized canonical path string for containment checks."""
    resolved = resolve_clean_path(candidate)
    return os.path.normcase(os.path.normpath(str(resolved)))


def is_path_under(candidate: str | Path, root: str | Path) -> bool:
    """Return True iff ``candidate`` resolves inside ``root`` (cross-drive & POSIX safe)."""
    cand_raw = str(candidate).strip()
    root_raw = str(root).strip()
    if not cand_raw or not root_raw:
        raise ValueError("path must not be empty")
    reject_file_uri(cand_raw)
    reject_file_uri(root_raw)
    if os.name != "nt":
        cand_win = _norm_win_drive_path(_strip_win_extended_prefix(cand_raw))
        root_win = _norm_win_drive_path(_strip_win_extended_prefix(root_raw))
        if cand_win is not None and root_win is not None:
            return cand_win == root_win or cand_win.startswith(root_win.rstrip("/") + "/")
    cand_norm = normalize_fs_path(candidate)
    root_norm = normalize_fs_path(root)
    try:
        return os.path.commonpath([root_norm, cand_norm]) == root_norm
    except ValueError:
        return False


def _table_exists(store: Store, name: str) -> bool:
    row = store.conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (name,),
    ).fetchone()
    return row is not None


def nda_asset_ids(store: Store) -> set[str]:
    """Return all ``asset_id`` values reachable from any ``roots.nda = 1`` root.

    Fails closed: database/schema errors propagate instead of silently returning
    an empty set and disabling NDA isolation.
    """
    rows = store.conn.execute(
        """
        SELECT DISTINCT fa.asset_id
        FROM file_assets fa
        JOIN files f ON f.file_id = fa.file_id
        JOIN roots r ON r.id = f.root_id
        WHERE r.nda = 1
        """
    ).fetchall()
    return {str(row[0]) for row in rows if row and row[0]}


def nda_file_ids(store: Store) -> set[str]:
    """Return all ``file_id`` values belonging to any ``roots.nda = 1`` root (fail-closed)."""
    rows = store.conn.execute(
        """
        SELECT DISTINCT f.file_id
        FROM files f
        JOIN roots r ON r.id = f.root_id
        WHERE r.nda = 1
        """
    ).fetchall()
    return {str(row[0]) for row in rows if row and row[0]}


def nda_note_ids(store: Store, nda_blocked: set[str] | None = None) -> set[str]:
    """Return all ``note_id`` values whose evidence references any NDA asset (fail-closed)."""
    blocked = nda_asset_ids(store) if nda_blocked is None else nda_blocked
    if not blocked:
        return set()
    if not _table_exists(store, "design_note_evidence"):
        return set()
    out: set[str] = set()
    ids = sorted(blocked)
    for start in range(0, len(ids), 400):
        chunk = ids[start : start + 400]
        marks = ",".join("?" * len(chunk))
        rows = store.conn.execute(
            f"SELECT DISTINCT note_id FROM design_note_evidence WHERE asset_id IN ({marks})",
            chunk,
        ).fetchall()
        for row in rows:
            if row and row[0]:
                out.add(str(row[0]))
    return out


def nda_root_names(store: Store) -> set[str]:
    """Return all root names marked ``nda = 1`` in SQLite (fail-closed)."""
    rows = store.conn.execute("SELECT name FROM roots WHERE nda = 1").fetchall()
    return {str(row[0]) for row in rows if row and row[0]}


def _load_config_for_nda(store: Store, config: Any | None) -> Any | None:
    """Return ``config`` or load ``dkb.toml`` next to ``store.db_path`` (fail-closed)."""
    if config is not None:
        return config
    raw_db = getattr(store, "db_path", None) or getattr(store, "path", None)
    if not raw_db or str(raw_db) == ":memory:":
        return None
    db_path = Path(raw_db)
    cfg_path = db_path.parent / "dkb.toml"
    if not cfg_path.is_file():
        return None
    from .config import LibraryConfig

    return LibraryConfig.load(db_path.parent)


def all_nda_root_names(store: Store, config: Any | None = None) -> set[str]:
    """Union SQLite ``roots.nda = 1`` names with ``dkb.toml`` ``nda = true`` names."""
    names = nda_root_names(store)
    cfg = _load_config_for_nda(store, config)
    if cfg is not None:
        for r in getattr(cfg, "roots", ()):
            if getattr(r, "nda", False) and getattr(r, "name", None):
                names.add(str(r.name))
    return names


def all_nda_root_paths(store: Store, config: Any | None = None) -> set[str]:
    """Union normalized canonical paths of NDA roots from SQLite and ``dkb.toml``."""
    names = all_nda_root_names(store, config=config)
    paths: set[str] = set()
    rows = store.conn.execute("SELECT name, path, nda FROM roots").fetchall()
    for row in rows:
        r_name = str(row[0] or "")
        r_path = str(row[1] or "").strip()
        if (bool(row[2]) or r_name in names) and r_path and not r_path.startswith("virtual://"):
            paths.add(normalize_fs_path(r_path))
    cfg = _load_config_for_nda(store, config)
    if cfg is not None:
        for r in getattr(cfg, "roots", ()):
            r_name = str(getattr(r, "name", "") or "")
            r_path = str(getattr(r, "path", "") or "").strip()
            if (getattr(r, "nda", False) or r_name in names) and r_path:
                paths.add(normalize_fs_path(r_path))
    return paths


__all__ = [
    "all_nda_root_names",
    "all_nda_root_paths",
    "clear_local_hostnames_cache",
    "is_path_under",
    "nda_asset_ids",
    "nda_file_ids",
    "nda_note_ids",
    "nda_root_names",
    "normalize_fs_path",
    "reject_file_uri",
    "resolve_clean_path",
]
