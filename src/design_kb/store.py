"""The SQLite library: roots, the file catalog, assets, and the full-text index.

Design rules that come from other people's painful experience:

- The file hash and the hash of the extracted text are different things and
  never stand in for each other.
- Assets are keyed by content, so two identical files share one set of assets
  and a re-scan of an unchanged file writes nothing.
- Deleting a file's assets only removes rows no other file still points to.
- The full-text index is derived data. It can be rebuilt from ``assets`` at any
  time, and nothing else depends on it.
"""

from __future__ import annotations

import json
import sqlite3
from array import array
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .contracts import AssetDraft, FileRecord
from .ids import short_id
from .textutil import token_string

SCHEMA_VERSION = 7

STATUS_OK = "ok"
STATUS_EMPTY = "empty"  # a connector ran and reported nothing: not a success
STATUS_FAILED = "failed"
STATUS_MISSING = "missing"  # seen before, gone from disk now

# The full-text index stems English words: "place", "placed" and "placement" are one term
# there, so a question in other words than the passage still finds it. The text is cut
# into tokens before it reaches the index (see textutil), so the tokenizer only stems.
_FTS = """CREATE VIRTUAL TABLE IF NOT EXISTS assets_fts USING fts5(
    asset_id UNINDEXED, title, body, tags, tokenize='porter unicode61'
);"""

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS roots (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    path TEXT NOT NULL,
    nda INTEGER NOT NULL DEFAULT 0,
    options_json TEXT NOT NULL DEFAULT '{}',
    added_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS files (
    file_id TEXT PRIMARY KEY,
    root_id TEXT NOT NULL,
    rel_path TEXT NOT NULL,
    name TEXT NOT NULL,
    ext TEXT NOT NULL,
    size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    content_sha256 TEXT,
    container TEXT,
    depth INTEGER NOT NULL DEFAULT 0,
    connector_id TEXT,
    connector_version TEXT,
    level INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    n_assets INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    scanned_at TEXT NOT NULL,
    extracted_at TEXT,
    claimed_by TEXT,
    claims_json TEXT,
    UNIQUE (root_id, rel_path)
);
CREATE INDEX IF NOT EXISTS files_root_ext ON files (root_id, ext);
CREATE INDEX IF NOT EXISTS files_hash ON files (content_sha256);
CREATE INDEX IF NOT EXISTS files_claimed_by ON files (claimed_by);
CREATE TABLE IF NOT EXISTS assets (
    asset_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    text TEXT NOT NULL DEFAULT '',
    fields_json TEXT NOT NULL DEFAULT '{}',
    tags_json TEXT NOT NULL DEFAULT '[]',
    locator TEXT NOT NULL DEFAULT '',
    level INTEGER NOT NULL,
    method TEXT NOT NULL,
    evidence_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS assets_kind ON assets (kind);
CREATE TABLE IF NOT EXISTS file_assets (
    file_id TEXT NOT NULL,
    asset_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    parent_asset_id TEXT,
    PRIMARY KEY (file_id, asset_id, ordinal)
);
CREATE INDEX IF NOT EXISTS file_assets_asset ON file_assets (asset_id);
""" + _FTS + """
-- Where each asset's row of the full-text index is. Asked for a row by asset id,
-- that index has to be read whole; asked by row id, it is a lookup. Re-indexing
-- a library file by file was quadratic before this table existed.
CREATE TABLE IF NOT EXISTS fts_rows (
    asset_id TEXT PRIMARY KEY,
    rowid INTEGER NOT NULL
);
-- Designs a person marked as good. The pack and the context pack put them first.
CREATE TABLE IF NOT EXISTS promotions (
    asset_id TEXT PRIMARY KEY,
    note TEXT NOT NULL DEFAULT '',
    at TEXT NOT NULL
);
-- What a model said about an asset, held back until a person has looked at it.
CREATE TABLE IF NOT EXISTS reviews (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    asset_id TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL,
    evidence TEXT NOT NULL,
    status TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
-- One vector per asset and per encoder.
CREATE TABLE IF NOT EXISTS asset_vectors (
    asset_id TEXT NOT NULL,
    encoder TEXT NOT NULL,
    dim INTEGER NOT NULL,
    vector BLOB NOT NULL,
    PRIMARY KEY (asset_id, encoder)
);
-- Relations stated between assets, derived deterministically from what the assets record
-- (see graph.py). Derived data like the full-text index: rebuildable from the assets at any
-- time. An id that starts with "note:" is a design note, not an asset.
CREATE TABLE IF NOT EXISTS asset_edges (
    src_id TEXT NOT NULL,
    dst_id TEXT NOT NULL,
    rel TEXT NOT NULL,
    weight REAL NOT NULL DEFAULT 1.0,
    source_method TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (src_id, dst_id, rel)
);
CREATE INDEX IF NOT EXISTS asset_edges_dst ON asset_edges (dst_id, rel);
-- Copies of one text found across folders (see dedup.py), each behind the asset chosen to stand
-- for them. Derived from the assets like the relations: rebuildable at any time. Only a copy
-- has a row; the asset it stands behind has none.
CREATE TABLE IF NOT EXISTS asset_duplicates (
    asset_id TEXT PRIMARY KEY,
    canonical_id TEXT NOT NULL,
    similarity REAL NOT NULL,
    method TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS asset_duplicates_canonical ON asset_duplicates (canonical_id);
-- What was learned, held to the evidence for it. A note written by a model waits for a person;
-- one written by a person at the command line stands as theirs. A note that a later finding or
-- a person overturns is superseded, not deleted, and takes no part from then on. Whether the
-- evidence is still in the library is checked when a note is read, never stored.
CREATE TABLE IF NOT EXISTS design_notes (
    note_id TEXT PRIMARY KEY,
    scope_template TEXT NOT NULL DEFAULT '',
    scope_band TEXT NOT NULL DEFAULT '',
    claim TEXT NOT NULL,
    status TEXT NOT NULL,
    origin TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT '',
    valid_at TEXT NOT NULL,
    invalid_at TEXT,
    superseded_by TEXT,
    reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS design_note_evidence (
    note_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    asset_id TEXT NOT NULL,
    quote TEXT NOT NULL,
    PRIMARY KEY (note_id, ordinal)
);
CREATE INDEX IF NOT EXISTS design_note_evidence_asset ON design_note_evidence (asset_id);
"""


def utcnow() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def file_id_for(root_id: str, rel_path: str) -> str:
    return short_id("file", root_id, rel_path)


def embed_text(title: str, text: str) -> str:
    """Combine asset title and body for embedding without duplicating a leading title."""
    clean_title = (title or "").strip()
    body = text or ""
    if not clean_title:
        return body
    if body.lstrip().startswith(clean_title):
        return body
    return f"{clean_title}\n{body}" if body else clean_title


def asset_id_for(
    draft: AssetDraft,
    connector_id: str,
    connector_version: str,
    content_sha256: str,
    ordinal: int = 0,
) -> str:
    """Content-keyed id. Two drafts with no locator are told apart by their order."""
    if draft.asset_id:
        return draft.asset_id
    return short_id(
        "asset", draft.kind, connector_id, connector_version, content_sha256,
        draft.locator or f"#{ordinal}", draft.method,
    )


class Store:
    """Thin, explicit data access. All SQL lives here."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        conn.row_factory = sqlite3.Row
        self.conn = conn
        self._vec_cache: dict[str, tuple[list[str], Any]] = {}
        # Counts the changes made to the relations through this connection, so that a walk over
        # them (graph.py) can keep its adjacency lists until the edges change.
        self._edge_generation = 0

    @property
    def edge_generation(self) -> int:
        """Changes each time relations are written or removed through this store."""
        return self._edge_generation

    @classmethod
    def open(cls, db_path: str | Path, *, threaded: bool = False) -> Store:
        path = Path(db_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        # A server answers calls from worker threads, so it shares one connection
        # and serialises access itself. The timeout is long because a scan may
        # hold the write lock for a while; readers wait instead of failing.
        conn = sqlite3.connect(
            str(path), isolation_level="DEFERRED", check_same_thread=not threaded, timeout=30
        )
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA temp_store=MEMORY")
        # A batch of a few hundred indexed files dirties well over the 2 MB default
        # page cache, and every spill mid-transaction is a random write. With a
        # large cache the batch stays in memory until it is committed in one go.
        conn.execute("PRAGMA cache_size=-131072")
        store = cls(conn)
        store._migrate()
        return store

    def _migrate(self) -> None:
        version = self.conn.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise RuntimeError(
                f"library was written by a newer design-kb (schema {version}, "
                f"this build understands {SCHEMA_VERSION})"
            )
        if version == SCHEMA_VERSION:
            # Nothing to do, so nothing is written: opening an up-to-date library
            # while another process is indexing it must not contend for the lock.
            return
        try:
            self.conn.executescript(_SCHEMA)
        except sqlite3.OperationalError as exc:
            raise RuntimeError(
                "this Python's SQLite lacks FTS5, which design-kb needs for search"
            ) from exc
        made = self.conn.execute("SELECT sql FROM sqlite_master WHERE name = 'assets_fts'").fetchone()
        if made and "porter" not in made[0]:
            self._restem()
        # Additive migrations: a library made by an older build keeps working.
        present = {row[1] for row in self.conn.execute("PRAGMA table_info(files)")}
        for column, declaration in (("claimed_by", "TEXT"), ("claims_json", "TEXT")):
            if column not in present:
                self.conn.execute(f"ALTER TABLE files ADD COLUMN {column} {declaration}")
        if version < 3:
            # One pass over the full-text index to learn where its rows are.
            self.conn.execute("DELETE FROM fts_rows")
            self.conn.execute(
                "INSERT OR IGNORE INTO fts_rows (asset_id, rowid) "
                "SELECT asset_id, rowid FROM assets_fts WHERE asset_id IS NOT NULL"
            )
        self.conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        self.conn.commit()

    def _restem(self) -> None:
        """Make the full-text index again with the stemming tokenizer, from the assets table.

        All of it in one transaction: interrupted, nothing has changed and the
        next start makes it again.
        """
        self.conn.execute("BEGIN")
        try:
            self.conn.execute("DROP TABLE assets_fts")
            self.conn.execute(_FTS)
            self.conn.execute("DELETE FROM fts_rows")
            rows = self.conn.execute("SELECT asset_id, title, text, tags_json FROM assets").fetchall()
            for row in rows:
                self.fts_add(
                    row["asset_id"], token_string(row["title"] or ""), token_string(row["text"] or ""),
                    token_string(" ".join(json.loads(row["tags_json"] or "[]"))),
                )
        except BaseException:
            self.conn.rollback()
            raise
        self.conn.commit()

    def commit(self) -> None:
        self.conn.commit()

    def close(self) -> None:
        self.conn.commit()
        self.conn.close()

    # ------------------------------------------------------------------ roots
    def upsert_root(self, root_id: str, name: str, path: str, nda: bool, options: dict) -> None:
        self.conn.execute(
            """
            INSERT INTO roots (id, name, path, nda, options_json, added_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                name = excluded.name, path = excluded.path, nda = excluded.nda,
                options_json = excluded.options_json
            """,
            (root_id, name, path, int(nda), json.dumps(options, ensure_ascii=False), utcnow()),
        )

    def get_root(self, name_or_id: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM roots WHERE name = ? OR id = ?", (name_or_id, name_or_id)
        ).fetchone()

    def list_roots(self) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM roots ORDER BY name").fetchall()

    def delete_root(self, name: str) -> int:
        row = self.get_root(name)
        if row is None:
            return 0
        file_ids = [
            r[0] for r in self.conn.execute(
                "SELECT file_id FROM files WHERE root_id = ?", (row["id"],)
            )
        ]
        for file_id in file_ids:
            self._detach(file_id)
        self.conn.execute("DELETE FROM files WHERE root_id = ?", (row["id"],))
        self.conn.execute("DELETE FROM roots WHERE id = ?", (row["id"],))
        return len(file_ids)

    # ------------------------------------------------------------------ files
    def get_file(self, root_id: str, rel_path: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM files WHERE root_id = ? AND rel_path = ?", (root_id, rel_path)
        ).fetchone()

    def get_file_by_id(self, file_id: str | None) -> sqlite3.Row | None:
        if not file_id:
            return None
        return self.conn.execute("SELECT * FROM files WHERE file_id = ?", (file_id,)).fetchone()

    def claimed_rows(self, owner_file_id: str) -> list[sqlite3.Row]:
        """The files a trigger file claimed, with the size and time they had then."""
        return self.conn.execute(
            "SELECT rel_path, size, mtime_ns FROM files "
            "WHERE claimed_by = ? AND status = 'claimed'",
            (owner_file_id,),
        ).fetchall()

    def missing_files(self, root_id: str) -> list[sqlite3.Row]:
        """Records of files that were indexed once and are gone from disk now."""
        return self.conn.execute(
            "SELECT file_id, rel_path, container FROM files WHERE root_id = ? AND status = ?",
            (root_id, STATUS_MISSING),
        ).fetchall()

    def forget_file(self, file_id: str) -> None:
        self._detach(file_id)
        self.conn.execute("DELETE FROM files WHERE file_id = ?", (file_id,))

    def upsert_file(self, rec: FileRecord) -> str:
        file_id = file_id_for(rec.root_id, rec.rel_path)
        self.conn.execute(
            """
            INSERT INTO files (file_id, root_id, rel_path, name, ext, size, mtime_ns,
                               content_sha256, container, depth, status, scanned_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
            ON CONFLICT(root_id, rel_path) DO UPDATE SET
                size = excluded.size, mtime_ns = excluded.mtime_ns,
                content_sha256 = excluded.content_sha256, container = excluded.container,
                depth = excluded.depth, status = 'pending', error = NULL,
                claimed_by = NULL, claims_json = NULL,
                scanned_at = excluded.scanned_at
            """,
            (file_id, rec.root_id, rec.rel_path, rec.name, rec.ext, rec.size,
             rec.mtime_ns, rec.content_sha256, rec.container, rec.depth, utcnow()),
        )
        return file_id

    def record_claimed(
        self,
        root_id: str,
        rel_path: str,
        name: str,
        ext: str,
        size: int,
        mtime_ns: int,
        container: str | None,
        depth: int,
        owner_file_id: str,
        connector_id: str | None,
        connector_version: str | None,
        level: int,
    ) -> str:
        """A file owned by another file's connector: listed, never read on its own."""
        file_id = file_id_for(root_id, rel_path)
        self.conn.execute(
            """
            INSERT INTO files (file_id, root_id, rel_path, name, ext, size, mtime_ns,
                               container, depth, connector_id, connector_version, level,
                               status, scanned_at, claimed_by)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'claimed', ?, ?)
            ON CONFLICT(root_id, rel_path) DO UPDATE SET
                size = excluded.size, mtime_ns = excluded.mtime_ns,
                container = excluded.container, depth = excluded.depth,
                connector_id = excluded.connector_id,
                connector_version = excluded.connector_version, level = excluded.level,
                status = 'claimed', n_assets = 0, error = NULL, content_sha256 = NULL,
                scanned_at = excluded.scanned_at, claimed_by = excluded.claimed_by
            """,
            (file_id, root_id, rel_path, name, ext, size, mtime_ns, container, depth,
             connector_id, connector_version, int(level), utcnow(), owner_file_id),
        )
        return file_id

    def touch_file(self, file_id: str, size: int, mtime_ns: int) -> None:
        self.conn.execute(
            "UPDATE files SET size = ?, mtime_ns = ?, scanned_at = ? WHERE file_id = ?",
            (size, mtime_ns, utcnow(), file_id),
        )

    def contained_file_ids(self, root_id: str, rel_path: str) -> list[str]:
        """Ids of every file that was unpacked from ``rel_path`` at any depth."""
        return [row["file_id"] for row in self.contained(root_id, rel_path)]

    def contained(self, root_id: str, rel_path: str) -> list[sqlite3.Row]:
        """Every file unpacked from ``rel_path`` at any depth, at any nesting."""
        pattern = (
            rel_path.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "#%"
        )
        return self.conn.execute(
            "SELECT * FROM files WHERE root_id = ? AND rel_path LIKE ? ESCAPE '\\'",
            (root_id, pattern),
        ).fetchall()

    def finish_file(
        self,
        file_id: str,
        *,
        status: str,
        connector_id: str | None,
        connector_version: str | None,
        level: int,
        n_assets: int = 0,
        error: str | None = None,
        claims: dict | None = None,
    ) -> None:
        self.conn.execute(
            """
            UPDATE files SET status = ?, connector_id = ?, connector_version = ?,
                             level = ?, n_assets = ?, error = ?,
                             extracted_at = COALESCE(?, extracted_at), claims_json = ?
            WHERE file_id = ?
            """,
            (status, connector_id, connector_version, int(level), n_assets,
             error[:2000] if error else None,
             utcnow() if status == STATUS_OK else None,
             json.dumps(claims, ensure_ascii=False) if claims else None, file_id),
        )

    def mark_missing(self, root_id: str, seen_file_ids: Iterable[str]) -> int:
        """Flag files that vanished from disk and drop the assets they owned."""
        self.conn.execute("DROP TABLE IF EXISTS temp.seen")
        self.conn.execute("CREATE TEMP TABLE seen (file_id TEXT PRIMARY KEY)")
        self.conn.executemany(
            "INSERT OR IGNORE INTO seen (file_id) VALUES (?)",
            ((file_id,) for file_id in seen_file_ids),
        )
        gone = [
            r[0] for r in self.conn.execute(
                "SELECT file_id FROM files WHERE root_id = ? AND status != ? "
                "AND file_id NOT IN (SELECT file_id FROM seen)",
                (root_id, STATUS_MISSING),
            )
        ]
        for file_id in gone:
            self._detach(file_id)
            self.conn.execute(
                "UPDATE files SET status = ?, n_assets = 0, error = NULL WHERE file_id = ?",
                (STATUS_MISSING, file_id),
            )
        self.conn.execute("DROP TABLE IF EXISTS temp.seen")
        return len(gone)

    # ---------------------------------------------------------------- assets
    def _detach(self, file_id: str) -> list[str]:
        """Remove one file's links and delete assets nobody else references."""
        old = [
            r[0] for r in self.conn.execute(
                "SELECT asset_id FROM file_assets WHERE file_id = ?", (file_id,)
            )
        ]
        self.conn.execute("DELETE FROM file_assets WHERE file_id = ?", (file_id,))
        orphaned: list[str] = []
        for asset_id in old:
            still_used = self.conn.execute(
                "SELECT 1 FROM file_assets WHERE asset_id = ? LIMIT 1", (asset_id,)
            ).fetchone()
            if still_used is None:
                orphaned.append(asset_id)
        self._delete_assets(orphaned)
        return orphaned

    # -------------------------------------------------------------------- index
    def fts_add(self, asset_id: str, title: str, body: str, tags: str) -> None:
        """Index one asset. Its row id in the index is remembered, so that it can be cut out again."""
        cursor = self.conn.execute(
            "INSERT INTO assets_fts (asset_id, title, body, tags) VALUES (?, ?, ?, ?)",
            (asset_id, title, body, tags),
        )
        self.conn.execute(
            "INSERT OR REPLACE INTO fts_rows (asset_id, rowid) VALUES (?, ?)", (asset_id, cursor.lastrowid)
        )

    def fts_remove(self, asset_id: str) -> None:
        """Take one asset out of the full-text index. An asset never indexed is left alone."""
        row = self.conn.execute("SELECT rowid FROM fts_rows WHERE asset_id = ?", (asset_id,)).fetchone()
        if row is None:
            return
        self.conn.execute("DELETE FROM assets_fts WHERE rowid = ?", (row[0],))
        self.conn.execute("DELETE FROM fts_rows WHERE asset_id = ?", (asset_id,))

    def _delete_assets(self, asset_ids: Iterable[str]) -> None:
        deleted = False
        for asset_id in asset_ids:
            deleted = True
            self.fts_remove(asset_id)
            self.conn.execute("DELETE FROM assets WHERE asset_id = ?", (asset_id,))
            # Reviews are kept: they are the record of what was asked and what came back.
            # So are design notes: whether their evidence is still there is checked when they are read.
            for table in ("asset_vectors", "promotions"):
                self.conn.execute(f"DELETE FROM {table} WHERE asset_id = ?", (asset_id,))
            # Relations are derived from the assets, so they go with the asset, both ways. So does
            # what stood behind the asset or pointed to it: the copies are found again, not guessed.
            self.conn.execute(
                "DELETE FROM asset_edges WHERE src_id = ? OR dst_id = ?", (asset_id, asset_id)
            )
            self.conn.execute(
                "DELETE FROM asset_duplicates WHERE asset_id = ? OR canonical_id = ?", (asset_id, asset_id)
            )
        if deleted:
            self._vec_cache.clear()
            self._edge_generation += 1

    def replace_assets(
        self,
        file_id: str,
        drafts: Iterable[AssetDraft],
        *,
        content_sha256: str,
        connector_id: str,
        connector_version: str,
    ) -> list[str]:
        """Swap in a fresh set of assets for a file. Returns the asset ids."""
        now = utcnow()
        written: list[str] = []
        by_locator: dict[str, str] = {}
        drafts = list(drafts)
        ids = [
            asset_id_for(draft, connector_id, connector_version, content_sha256, ordinal)
            for ordinal, draft in enumerate(drafts)
        ]
        # A mark a person put on a design belongs to the design, not to one scan of it: when the
        # same asset comes back with the next scan, its promotion comes back with it.
        marks = [tuple(row) for row in self.conn.execute(
            f"SELECT asset_id, note, at FROM promotions WHERE asset_id IN ({', '.join('?' * len(ids))})", ids
        )] if ids else []
        self._detach(file_id)
        self.conn.executemany(
            "INSERT OR IGNORE INTO promotions (asset_id, note, at) VALUES (?, ?, ?)", marks)
        for draft, asset_id in zip(drafts, ids, strict=True):
            by_locator.setdefault(draft.locator, asset_id)
        for ordinal, (draft, asset_id) in enumerate(zip(drafts, ids, strict=True)):
            parent_id = by_locator.get(draft.parent) if draft.parent else None
            self._write_asset(asset_id, draft, now)
            # Virtual tables are not guaranteed to support UPSERT: take the old row out, then add one.
            self.fts_remove(asset_id)
            self.fts_add(
                asset_id, token_string(draft.title), token_string(draft.text),
                token_string(" ".join(draft.tags)),
            )
            self.conn.execute(
                "INSERT OR IGNORE INTO file_assets (file_id, asset_id, ordinal, parent_asset_id) "
                "VALUES (?, ?, ?, ?)",
                (file_id, asset_id, ordinal, parent_id),
            )
            written.append(asset_id)
        return written

    def _write_asset(self, asset_id: str, draft: AssetDraft, now: str) -> None:
        self.conn.execute(
            """
            INSERT INTO assets (asset_id, kind, title, text, fields_json, tags_json,
                                locator, level, method, evidence_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(asset_id) DO UPDATE SET
                kind = excluded.kind, title = excluded.title, text = excluded.text,
                fields_json = excluded.fields_json, tags_json = excluded.tags_json,
                locator = excluded.locator, level = excluded.level,
                method = excluded.method, evidence_json = excluded.evidence_json
            """,
            (asset_id, draft.kind, draft.title, draft.text,
             json.dumps(draft.fields, ensure_ascii=False, default=str),
             json.dumps(draft.tags, ensure_ascii=False), draft.locator,
             int(draft.level), draft.method,
             json.dumps(draft.evidence, ensure_ascii=False, default=str), now),
        )

    def add_asset(
        self, file_id: str, draft: AssetDraft, *, connector_id: str, connector_version: str,
        content_sha256: str, parent_id: str | None = None,
    ) -> str:
        """Put one more asset on a file and leave the file's other assets as they are.

        For what is added after a scan: an approved description, an extraction.
        """
        asset_id = asset_id_for(draft, connector_id, connector_version, content_sha256)
        self._write_asset(asset_id, draft, utcnow())
        self.fts_remove(asset_id)
        self.fts_add(asset_id, token_string(draft.title), token_string(draft.text),
                     token_string(" ".join(draft.tags)))
        ordinal = self.conn.execute(
            "SELECT COALESCE(MAX(ordinal) + 1, 0) FROM file_assets WHERE file_id = ?", (file_id,)
        ).fetchone()[0]
        self.conn.execute(
            "INSERT OR IGNORE INTO file_assets (file_id, asset_id, ordinal, parent_asset_id) VALUES (?, ?, ?, ?)",
            (file_id, asset_id, ordinal, parent_id),
        )
        self.conn.execute(
            "UPDATE files SET n_assets = (SELECT COUNT(*) FROM file_assets WHERE file_id = ?) WHERE file_id = ?",
            (file_id, file_id),
        )
        return asset_id

    # ------------------------------------------------------------- annotations
    def promote(self, asset_id: str, note: str = "") -> bool:
        """Mark a design as good. A person's judgement, recorded as theirs; the library makes none."""
        if self.conn.execute("SELECT 1 FROM assets WHERE asset_id = ?", (asset_id,)).fetchone() is None:
            return False
        self.conn.execute(
            "INSERT INTO promotions (asset_id, note, at) VALUES (?, ?, ?) "
            "ON CONFLICT(asset_id) DO UPDATE SET note = excluded.note, at = excluded.at",
            (asset_id, note, utcnow()),
        )
        return True

    def unpromote(self, asset_id: str) -> None:
        self.conn.execute("DELETE FROM promotions WHERE asset_id = ?", (asset_id,))

    def promotions(self) -> dict[str, dict[str, str]]:
        return {row["asset_id"]: {"note": row["note"], "at": row["at"]}
                for row in self.conn.execute("SELECT asset_id, note, at FROM promotions")}

    def add_review(
        self, kind: str, asset_id: str, model: str, content: dict[str, Any], evidence: dict[str, Any],
        *, status: str = "pending", reason: str = "",
    ) -> str:
        review_id = short_id("review", kind, asset_id, model, json.dumps(content, sort_keys=True), utcnow())
        self.conn.execute(
            "INSERT INTO reviews (id, kind, asset_id, model, content, evidence, status, reason, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (review_id, kind, asset_id, model, json.dumps(content, ensure_ascii=False),
             json.dumps(evidence, ensure_ascii=False), status, reason, utcnow()),
        )
        return review_id

    def get_review(self, review_id: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM reviews WHERE id = ?", (review_id,)).fetchone()
        return _review(row) if row else None

    def list_reviews(self, status: str | None = None) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM reviews" + (" WHERE status = ?" if status else "") + " ORDER BY created_at, rowid",
            (status,) if status else (),
        ).fetchall()
        return [_review(row) for row in rows]

    def set_review_status(self, review_id: str, status: str, reason: str = "") -> bool:
        cursor = self.conn.execute("UPDATE reviews SET status = ?, reason = ? WHERE id = ?",
                                   (status, reason, review_id))
        return cursor.rowcount > 0

    # -------------------------------------------------------------------- edges
    def set_edges(self, edges: Iterable[Sequence[Any]]) -> int:
        """Write relations: ``(src_id, dst_id, rel, weight, source_method)``. An existing one is updated."""
        rows = [(str(src), str(dst), str(rel), float(weight), str(method), utcnow())
                for src, dst, rel, weight, method in edges]
        if rows:
            self.conn.executemany(
                "INSERT INTO asset_edges (src_id, dst_id, rel, weight, source_method, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(src_id, dst_id, rel) DO UPDATE SET weight = excluded.weight, "
                "source_method = excluded.source_method, updated_at = excluded.updated_at",
                rows,
            )
            self._edge_generation += 1
        return len(rows)

    def clear_edges(self, src_ids: Sequence[str], *, rel: str | None = None) -> int:
        """Forget the relations that start at these ids, optionally only of one kind."""
        removed = 0
        for chunk in _chunks(src_ids):
            marks = ",".join("?" * len(chunk))
            cursor = self.conn.execute(
                f"DELETE FROM asset_edges WHERE src_id IN ({marks})" + (" AND rel = ?" if rel else ""),
                (*chunk, rel) if rel else chunk,
            )
            removed += cursor.rowcount
        if removed:
            self._edge_generation += 1
        return removed

    def delete_edges(self, ids: Sequence[str]) -> int:
        """Forget every relation that touches these ids, in either direction."""
        removed = 0
        for chunk in _chunks(ids):
            marks = ",".join("?" * len(chunk))
            cursor = self.conn.execute(
                f"DELETE FROM asset_edges WHERE src_id IN ({marks}) OR dst_id IN ({marks})",
                (*chunk, *chunk),
            )
            removed += cursor.rowcount
        if removed:
            self._edge_generation += 1
        return removed

    def delete_edges_of(self, rel: str) -> int:
        """Forget every relation of one kind, whatever it connects."""
        removed = self.conn.execute("DELETE FROM asset_edges WHERE rel = ?", (rel,)).rowcount
        if removed:
            self._edge_generation += 1
        return removed

    def edges_from(self, src_ids: Sequence[str], *, rel: str | None = None) -> list[sqlite3.Row]:
        """Relations that start at these ids."""
        return _edges(self.conn, "src_id", src_ids, rel)

    def edges_to(self, dst_ids: Sequence[str], *, rel: str | None = None) -> list[sqlite3.Row]:
        """Relations that end at these ids."""
        return _edges(self.conn, "dst_id", dst_ids, rel)

    def edge_stats(self) -> dict[str, Any]:
        """How many relations there are, by kind, and how many ids they connect."""
        by_rel = {
            row["rel"]: row["n"] for row in self.conn.execute(
                "SELECT rel, COUNT(*) AS n FROM asset_edges GROUP BY rel ORDER BY n DESC, rel"
            )
        }
        nodes = self.conn.execute(
            "SELECT COUNT(*) FROM (SELECT src_id AS id FROM asset_edges "
            "UNION SELECT dst_id FROM asset_edges)"
        ).fetchone()[0]
        return {"edges": sum(by_rel.values()), "by_rel": by_rel, "nodes": nodes}

    # --------------------------------------------------------------- duplicates
    def replace_duplicates(self, rows: Iterable[Sequence[Any]], *, only_kinds: Sequence[str] | None = None
                           ) -> dict[str, int]:
        """Write which assets are copies of which: ``(asset_id, canonical_id, similarity, method)``.

        The mapping is replaced in one transaction, because the clusters are found over the whole
        library at once. With ``only_kinds`` just the copies of those asset kinds are replaced and
        the marks of other kinds stay (a pass limited to some kinds must not unmark the rest).
        Returns how many copies there are and in how many clusters.
        """
        if only_kinds:
            marks_q = ",".join("?" * len(only_kinds))
            self.conn.execute(
                f"DELETE FROM asset_duplicates WHERE asset_id IN (SELECT asset_id FROM assets WHERE kind IN ({marks_q}))",
                list(only_kinds),
            )
        else:
            self.conn.execute("DELETE FROM asset_duplicates")
        marks = [(str(a), str(c), float(s), str(m), utcnow()) for a, c, s, m in rows]
        for start in range(0, len(marks), 400):
            self.conn.executemany(
                "INSERT OR REPLACE INTO asset_duplicates "
                "(asset_id, canonical_id, similarity, method, updated_at) VALUES (?, ?, ?, ?, ?)",
                marks[start : start + 400],
            )
        # Counted from the table, not from what this call wrote: with ``only_kinds`` other kinds' marks remain.
        copies = self.conn.execute("SELECT COUNT(*) FROM asset_duplicates").fetchone()[0]
        clusters = self.conn.execute("SELECT COUNT(DISTINCT canonical_id) FROM asset_duplicates").fetchone()[0]
        return {"copies": int(copies), "clusters": int(clusters)}

    def canonical_map(self, asset_ids: Sequence[str]) -> dict[str, str]:
        """``{copy: the asset it stands behind}`` for those of these ids that are copies."""
        found: dict[str, str] = {}
        for chunk in _chunks(asset_ids):
            marks = ",".join("?" * len(chunk))
            found.update({row[0]: row[1] for row in self.conn.execute(
                f"SELECT asset_id, canonical_id FROM asset_duplicates WHERE asset_id IN ({marks})", chunk
            )})
        return found

    def duplicates_of(self, canonical_ids: Sequence[str]) -> dict[str, list[str]]:
        """``{asset: the copies standing behind it}``; an asset without copies is left out."""
        found: dict[str, list[str]] = {}
        for chunk in _chunks(canonical_ids):
            marks = ",".join("?" * len(chunk))
            for canonical, copy in self.conn.execute(
                f"SELECT canonical_id, asset_id FROM asset_duplicates WHERE canonical_id IN ({marks}) "
                "ORDER BY canonical_id, asset_id", chunk
            ):
                found.setdefault(canonical, []).append(copy)
        return found

    def duplicate_rows(self, *, limit: int | None = None) -> list[sqlite3.Row]:
        """Every copy with what it stands behind, how alike they are and how that was judged."""
        sql = "SELECT asset_id, canonical_id, similarity, method, updated_at FROM asset_duplicates ORDER BY canonical_id, asset_id"
        return self.conn.execute(sql + (f" LIMIT {int(limit)}" if limit else "")).fetchall()

    def duplicate_stats(self) -> dict[str, Any]:
        """How many copies stand behind how many assets, by the way they were judged."""
        return {
            "copies": self.conn.execute("SELECT COUNT(*) FROM asset_duplicates").fetchone()[0],
            "assets_with_copies": self.conn.execute(
                "SELECT COUNT(DISTINCT canonical_id) FROM asset_duplicates"
            ).fetchone()[0],
            "by_method": {
                row["method"]: row["n"] for row in self.conn.execute(
                    "SELECT method, COUNT(*) AS n FROM asset_duplicates GROUP BY method ORDER BY n DESC, method"
                )
            },
            "largest_clusters": [
                {"canonical_id": row[0], "copies": row[1]} for row in self.conn.execute(
                    "SELECT canonical_id, COUNT(*) AS n FROM asset_duplicates "
                    "GROUP BY canonical_id ORDER BY n DESC, canonical_id LIMIT 5"
                )
            ],
        }

    # ------------------------------------------------------------- design notes
    def add_note(
        self, claim: str, evidence: Sequence[Sequence[str]], *, scope_template: str = "",
        scope_band: str = "", origin: str = "person", model: str = "", status: str | None = None,
        valid_at: str | None = None, reason: str = "",
    ) -> str:
        """Record what was learned, with the evidence for it as ``(asset_id, quote)`` pairs.

        A person's note stands as approved. A model's waits for a person (``pending_review``)
        unless a status is given.
        """
        if not str(claim).strip():
            raise ValueError("a note needs a claim")
        if not evidence:
            raise ValueError("a note needs evidence")
        now = utcnow()
        pairs = [(str(asset_id), str(quote)) for asset_id, quote in evidence]
        note_id = short_id("note", claim, json.dumps(pairs, ensure_ascii=False), now)
        state = status or ("approved" if origin == "person" else "pending_review")
        self.conn.execute(
            "INSERT INTO design_notes (note_id, scope_template, scope_band, claim, status, origin, model, "
            "valid_at, reason, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (note_id, scope_template, scope_band, claim.strip(), state, origin, model,
             valid_at or now, reason, now, now),
        )
        self.conn.executemany(
            "INSERT INTO design_note_evidence (note_id, ordinal, asset_id, quote) VALUES (?, ?, ?, ?)",
            [(note_id, ordinal, asset_id, quote) for ordinal, (asset_id, quote) in enumerate(pairs)],
        )
        return note_id

    def get_note(self, note_id: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM design_notes WHERE note_id = ?", (note_id,)).fetchone()
        return self._note(row) if row else None

    def list_notes(
        self, *, status: str | None = None, scope_template: str | None = None, retired: bool = False,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        """Notes, oldest first. Unless ``retired``, only those that still take part: not superseded."""
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if scope_template:
            clauses.append("scope_template = ?")
            params.append(scope_template)
        if not retired:
            clauses.append("invalid_at IS NULL")
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = self.conn.execute(
            f"SELECT * FROM design_notes{where} ORDER BY created_at, rowid LIMIT ?", (*params, int(limit))
        ).fetchall()
        return [self._note(row) for row in rows]

    def set_note_status(self, note_id: str, status: str, reason: str = "") -> bool:
        cursor = self.conn.execute(
            "UPDATE design_notes SET status = ?, reason = ?, updated_at = ? WHERE note_id = ?",
            (status, reason, utcnow(), note_id),
        )
        return cursor.rowcount > 0

    def supersede_note(self, note_id: str, by_note_id: str, reason: str = "") -> bool:
        """Retire a note in favour of a later one. It stays on record and stops taking part."""
        if self.get_note(by_note_id) is None:
            return False
        now = utcnow()
        cursor = self.conn.execute(
            "UPDATE design_notes SET status = 'superseded', superseded_by = ?, invalid_at = ?, reason = ?, "
            "updated_at = ? WHERE note_id = ?",
            (by_note_id, now, reason, now, note_id),
        )
        return cursor.rowcount > 0

    def _note(self, row: sqlite3.Row) -> dict[str, Any]:
        note = dict(row)
        held = self.conn.execute(
            "SELECT asset_id, quote FROM design_note_evidence WHERE note_id = ? ORDER BY ordinal",
            (note["note_id"],),
        ).fetchall()
        present: set[str] = set()
        for chunk in _chunks([item["asset_id"] for item in held]):
            marks = ",".join("?" * len(chunk))
            present.update(r[0] for r in self.conn.execute(
                f"SELECT asset_id FROM assets WHERE asset_id IN ({marks})", chunk
            ))
        note["evidence"] = [
            {"asset_id": item["asset_id"], "quote": item["quote"], "in_library": item["asset_id"] in present}
            for item in held
        ]
        note["evidence_missing"] = [item["asset_id"] for item in held if item["asset_id"] not in present]
        return note

    # ----------------------------------------------------------------- vectors
    def set_vector(self, asset_id: str, encoder: str, vector: list[float]) -> None:
        blob = array("f", vector).tobytes()
        self.conn.execute(
            "INSERT INTO asset_vectors (asset_id, encoder, dim, vector) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(asset_id, encoder) DO UPDATE SET dim = excluded.dim, vector = excluded.vector",
            (asset_id, encoder, len(vector), blob),
        )
        self._vec_cache.pop(encoder, None)

    def vector_count(self, encoder: str) -> int:
        return int(self.conn.execute(
            "SELECT COUNT(*) FROM asset_vectors WHERE encoder = ?", (encoder,),
        ).fetchone()[0])

    @staticmethod
    def _is_json_blob(buf: bytes, dim: int) -> bool:
        if len(buf) == dim * 4:
            if not (buf.startswith(b"[") and buf.endswith(b"]")):
                return False
            try:
                parsed = json.loads(buf)
                return isinstance(parsed, list) and len(parsed) == dim
            except Exception:
                return False
        return buf.startswith(b"[")

    @classmethod
    def _decode_vector(cls, raw: bytes | memoryview, dim: int | None = None) -> list[float]:
        buf = bytes(raw)
        if (dim is None and buf.startswith(b"[") and buf.endswith(b"]")) or (
            dim is not None and cls._is_json_blob(buf, dim)
        ):
            return [float(x) for x in json.loads(buf)]
        arr = array("f")
        arr.frombytes(buf)
        return list(arr)

    def vectors(self, encoder: str) -> list[tuple[str, list[float]]]:
        rows = self.conn.execute(
            "SELECT v.asset_id, v.dim, v.vector FROM asset_vectors v JOIN assets a ON a.asset_id = v.asset_id "
            "WHERE v.encoder = ? ORDER BY v.rowid", (encoder,),
        ).fetchall()
        return [(row["asset_id"], self._decode_vector(row["vector"], int(row["dim"]))) for row in rows]

    def vector_matrix(self, encoder: str) -> tuple[list[str], Any] | None:
        """Return ``(asset_ids, float32 ndarray)`` when numpy is installed; cached per store."""
        cached = self._vec_cache.get(encoder)
        if cached is not None:
            return cached
        try:
            import numpy as np
        except ImportError:
            return None
        rows = self.conn.execute(
            "SELECT v.asset_id, v.dim, v.vector FROM asset_vectors v JOIN assets a ON a.asset_id = v.asset_id "
            "WHERE v.encoder = ? ORDER BY v.rowid", (encoder,),
        ).fetchall()
        if not rows:
            empty = ([], np.empty((0, 0), dtype=np.float32))
            self._vec_cache[encoder] = empty
            return empty
        ids: list[str] = []
        vecs = []
        for row in rows:
            buf = bytes(row["vector"])
            dim = int(row["dim"])
            if self._is_json_blob(buf, dim):
                vec = np.asarray(json.loads(buf), dtype=np.float32)
            else:
                vec = np.frombuffer(buf, dtype=np.float32)
            ids.append(row["asset_id"])
            vecs.append(vec)
        matrix = np.vstack(vecs)
        self._vec_cache[encoder] = (ids, matrix)
        return ids, matrix

    def assets_without_vector(
        self,
        encoder: str,
        kinds: Iterable[str],
        limit: int = 500,
        *,
        roots: Sequence[str] | None = None,
        exclude_exts: Sequence[str] | None = None,
        max_file_assets: int | None = None,
        skip_copies: bool = False,
    ) -> list[tuple[str, str]]:
        """(asset_id, embed_text) of assets of these kinds that have no vector for this encoder yet.

        With ``skip_copies`` the assets marked as copies of another are left out: the asset
        standing for them is the one given a vector, and search reaches the copies through it.
        """
        kinds = list(kinds)
        if not kinds:
            return []
        marks = ", ".join("?" * len(kinds))
        params: list[Any] = [*kinds, encoder]
        root_sql = ""
        if roots:
            root_marks = ", ".join("?" * len(roots))
            root_sql = (
                " AND EXISTS (SELECT 1 FROM file_assets fa JOIN files f ON f.file_id = fa.file_id "
                f"JOIN roots r ON r.id = f.root_id WHERE fa.asset_id = a.asset_id "
                f"AND f.status != 'missing' AND r.name IN ({root_marks}))"
            )
            params.extend(roots)
        ext_sql = ""
        cleaned_exts = [e.lstrip(".").lower() for e in (exclude_exts or []) if e]
        if cleaned_exts:
            ext_marks = ", ".join("?" * len(cleaned_exts))
            ext_sql = (
                " AND NOT EXISTS (SELECT 1 FROM file_assets fa JOIN files f ON f.file_id = fa.file_id "
                f"WHERE fa.asset_id = a.asset_id AND f.status != 'missing' AND f.ext IN ({ext_marks}))"
            )
            params.extend(cleaned_exts)
        size_sql = ""
        if max_file_assets is not None and max_file_assets > 0:
            size_sql = (
                " AND EXISTS (SELECT 1 FROM file_assets fa JOIN files f ON f.file_id = fa.file_id "
                "WHERE fa.asset_id = a.asset_id AND f.status != 'missing' AND f.n_assets <= ?)"
            )
            params.append(int(max_file_assets))
        copy_sql = (
            " AND NOT EXISTS (SELECT 1 FROM asset_duplicates d WHERE d.asset_id = a.asset_id)" if skip_copies else ""
        )
        params.append(limit)
        rows = self.conn.execute(
            f"SELECT a.asset_id, a.title, a.text FROM assets a WHERE a.kind IN ({marks}) AND a.text != '' "
            "AND NOT EXISTS (SELECT 1 FROM asset_vectors v WHERE v.asset_id = a.asset_id AND v.encoder = ?)"
            f"{root_sql}{ext_sql}{size_sql}{copy_sql} ORDER BY a.created_at DESC LIMIT ?",
            params,
        ).fetchall()
        return [(row["asset_id"], embed_text(row["title"] or "", row["text"] or "")) for row in rows]

    def count_copies_without_vector(self, encoder: str, kinds: Iterable[str]) -> int:
        """Marked copies of these kinds, with text, that have no vector for this encoder."""
        kinds = list(kinds)
        if not kinds:
            return 0
        marks = ", ".join("?" * len(kinds))
        return int(self.conn.execute(
            f"SELECT COUNT(*) FROM assets a JOIN asset_duplicates d ON d.asset_id = a.asset_id "
            f"WHERE a.kind IN ({marks}) AND a.text != '' "
            "AND NOT EXISTS (SELECT 1 FROM asset_vectors v WHERE v.asset_id = a.asset_id AND v.encoder = ?)",
            [*kinds, encoder],
        ).fetchone()[0])

    def get_asset(self, asset_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM assets WHERE asset_id = ?", (asset_id,)
        ).fetchone()
        if row is None:
            return None
        asset = dict(row)
        asset["fields"] = json.loads(asset.pop("fields_json") or "{}")
        asset["tags"] = json.loads(asset.pop("tags_json") or "[]")
        asset["evidence"] = json.loads(asset.pop("evidence_json") or "{}")
        asset["files"] = self.asset_files([asset_id]).get(asset_id, [])
        return asset

    def asset_files(self, asset_ids: Iterable[str]) -> dict[str, list[dict[str, Any]]]:
        out: dict[str, list[dict[str, Any]]] = {}
        ids = list(asset_ids)
        for start in range(0, len(ids), 500):
            chunk = ids[start : start + 500]
            marks = ",".join("?" * len(chunk))
            for row in self.conn.execute(
                "SELECT fa.asset_id, f.root_id, r.name AS root_name, f.rel_path, f.name "
                "FROM file_assets fa "
                "JOIN files f ON f.file_id = fa.file_id "
                "JOIN roots r ON r.id = f.root_id "
                f"WHERE fa.asset_id IN ({marks}) AND f.status != ? "
                "ORDER BY f.rel_path",
                (*chunk, STATUS_MISSING),
            ):
                out.setdefault(row["asset_id"], []).append(
                    {
                        "root": row["root_name"],
                        "rel_path": row["rel_path"],
                        "name": row["name"],
                    }
                )
        return out

    # ------------------------------------------------------------ aggregates
    def status(self) -> dict[str, Any]:
        one = lambda sql, *p: self.conn.execute(sql, p).fetchone()[0]  # noqa: E731
        by_status = {
            r["status"]: r["n"] for r in self.conn.execute(
                "SELECT status, COUNT(*) AS n FROM files GROUP BY status"
            )
        }
        by_kind = {
            r["kind"]: r["n"] for r in self.conn.execute(
                "SELECT kind, COUNT(*) AS n FROM assets GROUP BY kind ORDER BY n DESC"
            )
        }
        by_level = {
            r["level"]: r["n"] for r in self.conn.execute(
                "SELECT level, COUNT(*) AS n FROM files WHERE status = ? GROUP BY level",
                (STATUS_OK,),
            )
        }
        notes_by_status = {
            r["status"]: r["n"] for r in self.conn.execute(
                "SELECT status, COUNT(*) AS n FROM design_notes GROUP BY status"
            )
        }
        return {
            "roots": [dict(r) for r in self.list_roots()],
            "files": one("SELECT COUNT(*) FROM files"),
            "files_by_status": by_status,
            "files_by_level": {str(k): v for k, v in sorted(by_level.items())},
            "assets": one("SELECT COUNT(*) FROM assets"),
            "assets_by_kind": by_kind,
            "edges": self.edge_stats(),
            "duplicates": self.duplicate_stats(),
            "design_notes": notes_by_status,
        }

    def coverage(self, root_id: str | None = None) -> dict[str, Any]:
        where, params = ("WHERE root_id = ?", [root_id]) if root_id else ("", [])
        ext_rows = self.conn.execute(
            f"SELECT ext, level, status, COUNT(*) AS n FROM files {where} "
            "GROUP BY ext, level, status",
            params,
        ).fetchall()
        per_ext: dict[str, dict[str, Any]] = {}
        for row in ext_rows:
            entry = per_ext.setdefault(
                row["ext"] or "(none)",
                {"ext": row["ext"] or "(none)", "count": 0, "max_level": 0,
                 "by_status": {}, "by_level": {}},
            )
            entry["count"] += row["n"]
            entry["max_level"] = max(entry["max_level"], row["level"])
            entry["by_status"][row["status"]] = (
                entry["by_status"].get(row["status"], 0) + row["n"]
            )
            entry["by_level"][str(row["level"])] = (
                entry["by_level"].get(str(row["level"]), 0) + row["n"]
            )
        return {"per_ext": per_ext}


def _chunks(ids: Iterable[str], size: int = 500) -> Iterable[list[str]]:
    """Id lists short enough for SQLite's limit on the variables in one statement."""
    chunk: list[str] = []
    for asset_id in ids:
        chunk.append(str(asset_id))
        if len(chunk) >= size:
            yield chunk
            chunk = []
    if chunk:
        yield chunk


def _edges(conn: sqlite3.Connection, column: str, ids: Iterable[str], rel: str | None) -> list[sqlite3.Row]:
    out: list[sqlite3.Row] = []
    for chunk in _chunks(ids):
        marks = ",".join("?" * len(chunk))
        out.extend(conn.execute(
            f"SELECT * FROM asset_edges WHERE {column} IN ({marks})" + (" AND rel = ?" if rel else "")
            + f" ORDER BY rel, {column}",
            (*chunk, rel) if rel else chunk,
        ).fetchall())
    return out


def _review(row: sqlite3.Row) -> dict[str, Any]:
    review = dict(row)
    review["content"] = json.loads(review.pop("content") or "{}")
    review["evidence"] = json.loads(review.pop("evidence") or "{}")
    return review
