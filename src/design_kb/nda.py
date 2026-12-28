"""Fail-closed NDA isolation helpers (pure stdlib, zero optional dependencies).

All queries fail closed: database or schema errors propagate rather than
silently returning an empty set and weakening NDA isolation.
"""

from __future__ import annotations

import os
import re
import socket
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .store import Store

_UNC_ADMIN_SHARE_RE = re.compile(
    r"^[\\/]{2}([^\\/]+)[\\/]+([A-Za-z])\$(?:[\\/]+(.*))?$",
    re.IGNORECASE,
)
_GLOBALROOT_RE = re.compile(r"^[\\/]{2}[?.][\\/]+globalroot(?:[\\/]|$)", re.IGNORECASE)
_FILE_URI_RE = re.compile(r"^file:", re.IGNORECASE)


def _local_hostnames() -> frozenset[str]:
    names = {"localhost", "127.0.0.1", "::1", "[::1]"}
    comp = os.environ.get("COMPUTERNAME", "").strip().lower()
    if comp:
        names.add(comp)
    try:
        host = socket.gethostname().strip().lower()
        if host:
            names.add(host)
            names.add(host.split(".", 1)[0])
        fqdn = socket.getfqdn().strip().lower()
        if fqdn:
            names.add(fqdn)
    except OSError:
        pass
    return frozenset(names)


def reject_file_uri(raw: str | Path) -> None:
    """Reject ``file:`` URIs so callers cannot bypass filesystem path checks."""
    text = str(raw).strip()
    if _FILE_URI_RE.match(text):
        raise ValueError("file:// URIs are not allowed")


def _strip_win_extended_prefix(text: str) -> str:
    """Normalize Windows device/extended-length/local-admin-share UNC paths and reject GLOBALROOT."""
    cur = text
    local_hosts = _local_hostnames()
    for _ in range(4):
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
            host = unc_m.group(1).strip().lower()
            if host in local_hosts:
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
    """Return True iff ``candidate`` resolves inside ``root`` (cross-drive safe)."""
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
    """Return all root names marked ``nda = 1`` (fail-closed)."""
    rows = store.conn.execute("SELECT name FROM roots WHERE nda = 1").fetchall()
    return {str(row[0]) for row in rows if row and row[0]}


__all__ = [
    "is_path_under",
    "nda_asset_ids",
    "nda_file_ids",
    "nda_note_ids",
    "nda_root_names",
    "normalize_fs_path",
    "reject_file_uri",
    "resolve_clean_path",
]
