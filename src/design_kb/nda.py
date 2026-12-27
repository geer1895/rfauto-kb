"""Fail-closed NDA isolation helpers (pure stdlib, zero optional dependencies).

All queries fail closed: database or schema errors propagate rather than
silently returning an empty set and weakening NDA isolation.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .store import Store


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
    "nda_asset_ids",
    "nda_file_ids",
    "nda_note_ids",
    "nda_root_names",
]
