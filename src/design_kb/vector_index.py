"""Pluggable vector index backends: the exact scan, an HNSW graph, and SQLite.

``asset_vectors`` stays the single source of truth. Everything in this module
is derived data: an index file can be deleted at any time and is rebuilt from
the table without asking. What the module refuses to do is answer from a file
it cannot vouch for:

- Each index file carries a JSON health sidecar whose stamp describes the
  ``asset_vectors`` rows the index was built from: how many ids, an order-free
  XOR over those ids, and the table's total vector byte length and dimension
  bounds. At open time the stamp is recomputed from the table and any
  mismatch - wrong encoder, wrong dimension, one missing or one extra vector,
  a corrupted or truncated file - means a full rebuild, never a quietly wrong
  answer.
- While an index is open, two O(1) change signals (the connection's
  ``total_changes`` and the database's ``PRAGMA data_version``) stand guard:
  any write to the library by this or another connection trips them, and the
  next rank then recomputes the full stamp and rebuilds when it disagrees.
  A single missing or extra vector always shows up either at open or on the
  first rank after the write.
- Nothing is downloaded and nothing is installed at run time. A backend whose
  optional package is missing names the extra and the ``pip install`` form
  instead of guessing. Availability is probed with ``importlib.util.find_spec``.

Backends:

- :class:`NumpyFlatBackend` - today's exact in-memory scan (numpy when it is
  installed, plain Python otherwise). Writes nothing.
- :class:`USearchHnswBackend` - a usearch (Apache-2.0) HNSW graph under
  ``<home>/index/<encoder>.usearch``, opened memory-mapped for queries. The
  key-to-asset mapping lives in the sidecar; graph layout is not reproduced
  bit-for-bit across rebuilds (parallel construction), results are.
- :class:`SqliteVecBackend` - sqlite-vec (MIT/Apache-2.0) ``vec0`` table under
  ``<home>/index/<encoder>.sqlite`` with the rowid-to-asset mapping beside it.
  vec0 measures L2; vectors are unit-length by the store's contract, so
  ``1 - d*d/2`` is the exact cosine similarity.

Scores out of :meth:`...query` are cosine similarities (higher is closer), so
they can be mixed with the exact scan's. ``upsert``/``delete`` keep the
in-process index aligned with changes the caller says it made to the table;
the sidecar is refreshed from the table either way, so drift (a mutation
without the matching table write) is rebuilt away at the next open rather
than served.

The ``""`` setting (auto) keeps the exact scan until the index is large
enough for an approximate one to pay: see :data:`AUTO_EXACT_MAX` for the
numbers behind the threshold.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import math
import mmap
import os
import shutil
import sqlite3
import tempfile
import threading
import time
import weakref
from array import array
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from .store import Store

BACKEND_SPECS = ("", "flat", "usearch", "sqlite-vec")
# What spec "" tries above AUTO_EXACT_MAX, best first. usearch needs numpy (its own
# dependency); sqlite-vec works from the standard library alone.
_AUTO_ORDER = ("usearch", "sqlite-vec")
# keyed by the setting's spelling, as in BACKEND_SPECS
_BACKEND_MODULES: dict[str, str | None] = {
    "usearch": "usearch",
    "sqlite-vec": "sqlite_vec",
}
STAMP_VERSION = 1
INDEX_DIR_NAME = "index"

# Spec "" (auto) stays exact (FP32 in-memory BLAS) below AUTO_EXACT_MAX (200,000),
# and above AUTO_EXACT_MAX tries optional ANN extras (usearch, sqlite-vec) before
# falling back to the exact scan.
AUTO_EXACT_MAX = 200_000

# HNSW shape: recall first, because callers over-search and filter before they
# truncate, so a missed true neighbour costs more than a slower hop.
HNSW_CONNECTIVITY = 16
HNSW_EXPANSION_ADD = 200
HNSW_EXPANSION_SEARCH = 256
_HNSW_BUILD_THREADS = 0  # all cores; graph layout then varies between rebuilds
_REBUILD_CHUNK = 4096
_REPLACE_ATTEMPTS = 3


# --------------------------------------------------------------- plumbing
def _find_spec(name: str) -> Any:
    """The single seam for availability probing; tests stand in for it."""
    return importlib.util.find_spec(name)


def _available(module_name: str) -> bool:
    try:
        return _find_spec(module_name) is not None
    except (ImportError, ValueError):
        return False


def _missing_extra(backend: str) -> ImportError:
    package = _BACKEND_MODULES[backend]
    if package == "numpy":
        return ImportError(
            f'vector_index = "{backend}" needs the optional package "numpy", which is not '
            f'installed. Install it from the source checkout with \'pip install -e ".[vectors]"\' '
            f'(or "pip install numpy"); nothing is ever downloaded or installed at run time.'
        )
    return ImportError(
        f'vector_index = "{backend}" needs the optional package "{package}", which is not '
        f'installed. Install it from the source checkout with \'pip install -e ".[ann]"\' '
        f'(or "pip install {package}"); nothing is ever downloaded or installed at run time.'
    )


def safe_encoder_name(encoder_name: str) -> str:
    """A file-name-safe form that still keeps distinct encoder names distinct."""
    safe = "".join(ch if (ch.isascii() and (ch.isalnum() or ch in "._-")) else "_" for ch in encoder_name)
    digest = hashlib.blake2b(encoder_name.encode("utf-8"), digest_size=4).hexdigest()
    return f"{safe[:60]}-{digest}"


def index_dir(home: str | os.PathLike[str]) -> Path:
    return Path(home) / INDEX_DIR_NAME


def db_home(store: Store) -> Path | None:
    """The library folder: the parent of the store's main database file.

    ``None`` for a transient database (``:memory:``, a temp name), where there
    is no home to keep an index in.
    """
    try:
        for row in store.conn.execute("PRAGMA database_list"):
            if row[1] == "main":
                file = str(row[2] or "")
                return Path(file).parent if file else None
    except sqlite3.Error:
        return None
    return None


def ids_xor(asset_ids: Sequence[str]) -> str:
    """Order-free XOR over 64-bit digests of the ids: one missing or one extra
    id always flips it, and it costs no vector reads."""
    acc = 0
    for asset_id in asset_ids:
        acc ^= int.from_bytes(hashlib.blake2b(asset_id.encode("utf-8"), digest_size=8).digest(), "big")
    return f"{acc:016x}"


def store_gate(store: Store, encoder_name: str) -> tuple[int, int, int, int]:
    """Aggregates over one encoder's rows: ``(count, total vector byte length,
    dim min, dim max)``. Reads no blobs - ``LENGTH`` comes from the record
    headers - and joins ``assets`` to match :func:`store_stamp`."""
    row = store.conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(LENGTH(v.vector)), 0), COALESCE(MIN(v.dim), 0), COALESCE(MAX(v.dim), 0) "
        "FROM asset_vectors v JOIN assets a ON a.asset_id = v.asset_id WHERE v.encoder = ?",
        (encoder_name,),
    ).fetchone()
    return int(row[0]), int(row[1]), int(row[2]), int(row[3])


def store_stamp(store: Store, encoder_name: str) -> dict[str, Any]:
    """What the index stamp should equal if it was built from the table as it is now.

    One pass over the encoder's rows, reading ids, dims and blob lengths - not
    the blobs themselves. Vector rows whose asset is gone (which the store
    removes on deletion) are skipped, matching what queries consider.
    """
    rows = store.conn.execute(
        "SELECT v.asset_id, v.dim, LENGTH(v.vector) AS blen FROM asset_vectors v "
        "JOIN assets a ON a.asset_id = v.asset_id WHERE v.encoder = ?",
        (encoder_name,),
    ).fetchall()
    ids = []
    total_bytes = 0
    dim_min = 0
    dim_max = 0
    for row in rows:
        ids.append(row["asset_id"])
        total_bytes += int(row["blen"] or 0)
        dim = int(row["dim"])
        dim_min = min(dim_min, dim) if dim_min else dim
        dim_max = max(dim_max, dim)
    return {
        "count": len(ids),
        "id_xor": ids_xor(ids),
        "store_bytes": total_bytes,
        "store_dim_min": dim_min,
        "store_dim_max": dim_max,
    }


def _stamp_from_ids(asset_ids: Sequence[str], dim: int, store: Store | None, encoder_name: str) -> dict[str, Any]:
    """A stamp over ids the index actually holds, with the table's aggregates
    beside them when a store is attached (so a mismatch is visible, not hidden)."""
    if store is not None:
        _count, total_bytes, dim_min, dim_max = store_gate(store, encoder_name)
    else:
        _count, total_bytes, dim_min, dim_max = len(asset_ids), len(asset_ids) * dim * 4, dim, dim
    return {
        "count": len(asset_ids),
        "id_xor": ids_xor(asset_ids),
        "store_bytes": total_bytes,
        "store_dim_min": dim_min,
        "store_dim_max": dim_max,
    }


def _store_vectors(store: Store, encoder_name: str) -> tuple[list[str], Any]:
    """(asset ids, vectors) as the store holds them: a matrix when numpy is
    installed, plain lists otherwise.

    The store caches its matrix, and a vector row deleted through raw SQL
    would not clear that cache - so the cached ids are accepted only when
    their count still matches the table, else the rows are read again.
    """
    pair = store.vector_matrix(encoder_name)
    if pair is not None:
        ids, matrix = pair
        count, _bytes, _dim_min, _dim_max = store_gate(store, encoder_name)
        if len(ids) == count:
            return ids, matrix
    stored = store.vectors(encoder_name)
    return [asset_id for asset_id, _vec in stored], [vec for _asset_id, vec in stored]


def _vector_bytes(row: Any) -> bytes:
    """One vector row as little-endian float32 bytes (numpy row or sequence)."""
    if hasattr(row, "dtype"):
        return row.astype("<f4", copy=False).tobytes()
    return array("f", row).tobytes()


def _check_nonzero_finite(row: Any) -> None:
    """Reject zero-norm or non-finite vectors so L2-to-cosine distances stay valid."""
    if hasattr(row, "dtype"):
        import numpy as np

        arr = np.asarray(row, dtype=np.float32)
        if not bool(np.all(np.isfinite(arr))):
            raise ValueError("cannot index non-finite vector in sqlite-vec")
        if float(arr @ arr) <= 0.0:
            raise ValueError("cannot index zero-norm vector in sqlite-vec")
        return
    norm_sq = 0.0
    for val in row:
        fv = float(val)
        if not math.isfinite(fv):
            raise ValueError("cannot index non-finite vector in sqlite-vec")
        norm_sq += fv * fv
    if norm_sq <= 0.0:
        raise ValueError("cannot index zero-norm vector in sqlite-vec")


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    _replace_file(tmp, path)


def _replace_file(src: Path, dst: Path) -> None:
    """os.replace with a short retry: on Windows a memory-mapped reader can hold
    the destination open for a moment."""
    for attempt in range(_REPLACE_ATTEMPTS):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == _REPLACE_ATTEMPTS - 1:
                raise
            time.sleep(0.2 * (attempt + 1))


class VectorIndexBackend(Protocol):
    """What a vector index backend promises. Scores are cosine similarities."""

    name: str

    def upsert(self, ids: Sequence[str], vectors: Sequence[Any]) -> None: ...

    def delete(self, ids: Sequence[str]) -> None: ...

    def query(self, vector: Sequence[float], k: int, allowed_ids: set[str] | None = None) -> list[tuple[str, float]]: ...

    def rebuild(self, ids: Sequence[str], vectors: Sequence[Any]) -> None: ...

    def health_check(self) -> dict[str, Any]: ...

    def close(self) -> None: ...


# ------------------------------------------------------------- flat backend
class NumpyFlatBackend:
    """The exact in-memory scan - the behaviour ``vector_rank`` has always had.

    No files, no extra packages. Vectors come from the store (numpy matrix when
    it is installed, plain Python otherwise); a benchmark may instead hand the
    ids and matrix over directly with ``ids=``/``matrix=``.
    """

    name = "flat"

    def __init__(
        self,
        *,
        encoder_name: str,
        dim: int,
        home: str | os.PathLike[str] | None = None,
        store: Store | None = None,
        ids: Sequence[str] | None = None,
        matrix: Any = None,
    ) -> None:
        self.encoder_name = encoder_name
        self.dim = int(dim)
        self._store = weakref.ref(store) if store is not None else None
        self._ids = list(ids) if ids is not None else None
        self._matrix = matrix
        self.stamp = (
            _stamp_from_ids(self._ids or [], self.dim, None, encoder_name)
            if ids is not None
            else self._store_stamp()
        )

    def _store_ref(self) -> Store | None:
        try:
            return self._store() if self._store else None
        except ReferenceError:
            return None

    def _store_stamp(self) -> dict[str, Any]:
        store = self._store_ref()
        return store_stamp(store, self.encoder_name) if store is not None else {}

    def _matrix_pair(self) -> tuple[list[str], Any] | None:
        if self._matrix is not None:
            return self._ids or [], self._matrix
        store = self._store_ref()
        if store is None:
            return None
        return store.vector_matrix(self.encoder_name)

    def query(self, vector: Sequence[float], k: int, allowed_ids: set[str] | None = None) -> list[tuple[str, float]]:
        k = int(k)
        if k <= 0:
            return []
        pair = self._matrix_pair()
        if pair is not None:
            ids, matrix = pair
            if not ids:
                return []
            import numpy as np

            scores = matrix @ np.asarray(vector, dtype=np.float32)
            if allowed_ids is not None:
                keep = [idx for idx, aid in enumerate(ids) if aid in allowed_ids and float(scores[idx]) > 0.0]
                keep.sort(key=lambda idx: -float(scores[idx]))
                return [(ids[idx], float(scores[idx])) for idx in keep[:k]]
            positive = np.flatnonzero(scores > 0.0)
            if len(positive) == 0:
                return []
            if len(positive) > k:
                top = np.argpartition(scores[positive], -k)[-k:]
                chosen = positive[top]
            else:
                chosen = positive
            order = sorted(chosen.tolist(), key=lambda idx: -float(scores[idx]))
            return [(ids[idx], float(scores[idx])) for idx in order]
        store = self._store_ref()
        if store is None:
            return []
        stored = store.vectors(self.encoder_name)
        if not stored:
            return []
        scored = []
        for asset_id, vec in stored:
            if allowed_ids is not None and asset_id not in allowed_ids:
                continue
            sim = float(sum(a * b for a, b in zip(vector, vec, strict=True)))
            if sim > 0.0:
                scored.append((asset_id, sim))
        scored.sort(key=lambda item: -item[1])
        return scored[:k]

    def upsert(self, ids: Sequence[str], vectors: Sequence[Any]) -> None:
        """Store-backed: nothing to do (the store invalidates its own cache).
        Locally-backed: extend the held matrix so queries see the new rows."""
        store = self._store_ref()
        if store is not None:
            store._vec_cache.pop(self.encoder_name, None)
            self.stamp = self._store_stamp()
            return
        import numpy as np

        held = self._ids or []
        rows = [] if self._matrix is None else [self._matrix[i] for i in range(len(held))]
        for vec in vectors:
            rows.append(np.asarray(vec, dtype=np.float32))
        self._ids = held + list(ids)
        self._matrix = np.vstack(rows) if rows else np.empty((0, self.dim), dtype=np.float32)
        self.stamp = _stamp_from_ids(self._ids, self.dim, None, self.encoder_name)

    def delete(self, ids: Sequence[str]) -> None:
        store = self._store_ref()
        if store is not None:
            store._vec_cache.pop(self.encoder_name, None)
            self.stamp = self._store_stamp()
            return
        import numpy as np

        gone = set(ids)
        held = self._ids or []
        keep = [idx for idx, asset_id in enumerate(held) if asset_id not in gone]
        self._ids = [held[idx] for idx in keep]
        if self._matrix is not None and keep:
            self._matrix = self._matrix[keep]
        else:
            self._matrix = np.empty((0, self.dim), dtype=np.float32)
        self.stamp = _stamp_from_ids(self._ids, self.dim, None, self.encoder_name)

    def rebuild(self, ids: Sequence[str], vectors: Sequence[Any]) -> None:
        import numpy as np

        self._ids = list(ids)
        self._matrix = np.asarray(vectors, dtype=np.float32)
        self.stamp = _stamp_from_ids(self._ids, self.dim, None, self.encoder_name)

    def health_check(self) -> dict[str, Any]:
        store = self._store_ref()
        count = len(self._ids) if self._ids is not None else (
            store.vector_count(self.encoder_name) if store is not None else 0
        )
        return {
            "backend": self.name,
            "encoder": self.encoder_name,
            "dim": self.dim,
            "count": int(count),
            "index_file": None,
            "index_bytes": None,
            "sidecar": False,
            "stamp": dict(self.stamp),
        }

    def close(self) -> None:
        return None


# ----------------------------------------------------------- usearch backend
class USearchHnswBackend:
    """An exact-shaped HNSW graph (usearch, Apache-2.0) saved beside the library.

    The index file is opened memory-mapped for queries when usearch allows it.
    Integer keys are assigned sequentially and the key-to-asset mapping lives
    in the JSON sidecar, so a rebuild assigns the same keys for the same rows.
    """

    name = "usearch"
    _EXT = ".usearch"

    def __init__(
        self,
        *,
        encoder_name: str,
        dim: int,
        home: str | os.PathLike[str] | None = None,
        store: Store | None = None,
        connectivity: int = HNSW_CONNECTIVITY,
        expansion_add: int = HNSW_EXPANSION_ADD,
        expansion_search: int = HNSW_EXPANSION_SEARCH,
    ) -> None:
        try:
            from usearch.index import Index
        except ImportError as exc:
            raise _missing_extra(self.name) from exc
        if home is None:
            raise RuntimeError("usearch index needs the library home (pass home= or a file-backed store)")
        self.encoder_name = encoder_name
        self.dim = int(dim)
        self._index_cls = Index
        self._connectivity = int(connectivity)
        self._expansion_add = int(expansion_add)
        self._expansion_search = int(expansion_search)
        self._store = weakref.ref(store) if store is not None else None
        self._lock = threading.RLock()
        folder = index_dir(home)
        folder.mkdir(parents=True, exist_ok=True)
        self._index_path = folder / f"{safe_encoder_name(encoder_name)}{self._EXT}"
        self._sidecar_path = folder / f"{safe_encoder_name(encoder_name)}.json"
        self._index: Any = None
        self._keys: dict[int, str] = {}
        self._key_of: dict[str, int] = {}
        self._next_key = 0
        self._dirty = False
        self._loaded_from_disk = False
        self._viewed_file: Any = None
        self._viewed_mmap: Any = None
        self._viewed_buffer: bytes | None = None
        if not self._load_existing():
            self._start_empty()
            if store is not None:
                self.rebuild_from_store()

    def _store_ref(self) -> Store | None:
        try:
            return self._store() if self._store else None
        except ReferenceError:
            return None

    def _new_index(self) -> Any:
        return self._index_cls(
            ndim=self.dim,
            metric="cos",
            dtype="f32",
            connectivity=self._connectivity,
            expansion_add=self._expansion_add,
            expansion_search=self._expansion_search,
        )

    def _start_empty(self) -> None:
        self._index = self._new_index()
        self._keys, self._key_of, self._next_key = {}, {}, 0
        store = self._store_ref()
        self.stamp = _stamp_from_ids([], self.dim, store, self.encoder_name)
        self._persist_sidecar()

    def _release_view(self) -> None:
        """Release any Python-owned mmap/buffer backing a viewed usearch index."""
        mm = self._viewed_mmap
        fh = self._viewed_file
        self._viewed_mmap = None
        self._viewed_file = None
        self._viewed_buffer = None
        if mm is not None:
            try:
                mm.close()
            except (OSError, BufferError, ValueError):
                pass
        if fh is not None:
            try:
                fh.close()
            except OSError:
                pass

    def _view_from_path(self, index: Any, path: Path) -> None:
        """Memory-map ``path`` via Python wide-char I/O so non-ASCII Windows paths work."""
        if path.stat().st_size <= 0:
            raise ValueError("empty usearch index file")
        fh: Any = None
        mm: Any = None
        try:
            fh = path.open("rb")
            mm = mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ)
            index.view(mm)
        except Exception:
            if mm is not None:
                try:
                    mm.close()
                except (OSError, BufferError, ValueError):
                    pass
            if fh is not None:
                try:
                    fh.close()
                except OSError:
                    pass
            # Fallback: read via wide-char Path.read_bytes() and keep buffer alive.
            buf = path.read_bytes()
            index.view(buf)
            self._viewed_buffer = buf
            return
        self._viewed_file = fh
        self._viewed_mmap = mm

    def _load_from_path(self, index: Any, path: Path) -> Any:
        """Load a writable copy of ``path`` via Python wide-char buffer I/O.

        Falls back to ASCII temp-file staging if ``usearch`` rejects buffer loads.
        """
        buf = path.read_bytes()
        try:
            index.load(buf)
            return index
        except TypeError:
            pass
        restored = self._index_cls.restore(buf) if hasattr(self._index_cls, "restore") else None
        if restored is not None:
            return restored
        with tempfile.TemporaryDirectory(prefix="dkb_us_") as stage_dir:
            stage = Path(stage_dir) / "index.usearch"
            stage.write_bytes(buf)
            index.load(str(stage))
        return index

    def _load_existing(self) -> bool:
        """Adopt the on-disk index only when file and sidecar check out."""
        if not (self._index_path.is_file() and self._sidecar_path.is_file()):
            return False
        sidecar = _read_json(self._sidecar_path)
        if not isinstance(sidecar, dict) or sidecar.get("version") != STAMP_VERSION:
            return False
        if sidecar.get("backend") != self.name or sidecar.get("encoder") != self.encoder_name:
            return False
        if int(sidecar.get("dim") or 0) != self.dim:
            return False
        store = self._store_ref()
        if store is not None and store_stamp(store, self.encoder_name) != sidecar.get("stamp"):
            return False
        entries = sidecar.get("keys") or []
        keys: dict[int, str] = {}
        try:
            for entry in entries:
                keys[int(entry[0])] = str(entry[1])
        except (TypeError, ValueError, IndexError):
            return False
        stamp = sidecar.get("stamp") or {}
        if not stamp or int(stamp["count"] if "count" in stamp and stamp["count"] is not None else -1) != len(keys):
            return False
        index = self._new_index()
        try:
            if keys:
                self._view_from_path(index, self._index_path)  # memory-mapped via Python handle
                if len(index) != len(keys):
                    index = None
                    self._release_view()
                    return False
        except Exception:
            index = None
            self._release_view()
            return False
        self._index = index
        self._keys = keys
        self._key_of = {asset_id: key for key, asset_id in keys.items()}
        self._next_key = max(keys, default=0) + 1
        self.stamp = dict(stamp)
        self._loaded_from_disk = True
        return True

    def rebuild_from_store(self) -> None:
        store = self._store_ref()
        if store is None:
            return
        ids, vectors = _store_vectors(store, self.encoder_name)
        self.rebuild(ids, vectors)

    def rebuild(self, ids: Sequence[str], vectors: Sequence[Any]) -> None:
        # Build the new graph outside the lock so concurrent readers aren't stalled.
        index = self._new_index()
        ids = list(ids)
        n = len(ids)
        if n:
            matrix = self._as_matrix(vectors, n)
            for start in range(0, n, _REBUILD_CHUNK):
                end = min(start + _REBUILD_CHUNK, n)
                keys = range(start, end)
                index.add(keys, matrix[start:end], threads=_HNSW_BUILD_THREADS)
        store = self._store_ref()
        # A rebuild that read the store stamps from the store itself, so the
        # sidecar describes exactly the table this index was built from.
        stamp = (
            store_stamp(store, self.encoder_name)
            if store is not None
            else _stamp_from_ids(ids, self.dim, None, self.encoder_name)
        )
        with self._lock:
            self._index = index
            self._release_view()
            self._keys = dict(enumerate(ids))
            self._key_of = {asset_id: key for key, asset_id in self._keys.items()}
            self._next_key = n
            self.stamp = stamp
            self._loaded_from_disk = False
            if n == 0:
                self._dirty = False
                try:
                    self._index_path.unlink()
                except OSError:
                    pass
            else:
                self._dirty = True
                self._save_index()
            self._persist_sidecar()

    def _as_matrix(self, vectors: Sequence[Any], n: int) -> Any:
        import numpy as np

        matrix = np.asarray(vectors, dtype=np.float32)
        if matrix.ndim != 2 or matrix.shape != (n, self.dim):
            raise ValueError(
                f"vectors shape {matrix.shape} does not match {n} ids at dimension {self.dim}"
            )
        return matrix

    def query(self, vector: Sequence[float], k: int, allowed_ids: set[str] | None = None) -> list[tuple[str, float]]:
        if self._index is None or not self._keys:
            return []
        k = int(k)
        if k <= 0:
            return []
        total_keys = len(self._keys)
        if allowed_ids is not None:
            allowed_count = sum(1 for aid in allowed_ids if aid in self._key_of)
            if allowed_count == 0:
                return []
            # If the filtered fraction is small, fall back to exact scan on the allowed subset.
            store = self._store_ref()
            if store is not None and allowed_count <= max(64, int(total_keys * 0.05)):
                ids_vec, mat = _store_vectors(store, self.encoder_name)
                if ids_vec:
                    import numpy as np

                    q = np.asarray(vector, dtype=np.float32)
                    scored_exact: list[tuple[str, float]] = []
                    for idx, aid in enumerate(ids_vec):
                        if aid in allowed_ids:
                            row_v = mat[idx]
                            sim = float(np.dot(q, row_v) if hasattr(row_v, "dtype") else sum(float(a) * float(b) for a, b in zip(vector, row_v, strict=True)))
                            scored_exact.append((aid, sim))
                    scored_exact.sort(key=lambda item: -item[1])
                    return scored_exact[:k]
        import numpy as np

        q_arr = np.asarray(vector, dtype=np.float32)
        if allowed_ids is None:
            fetch = min(k, total_keys)
            with self._lock:
                matches = self._index.search(q_arr, count=fetch)
            out: list[tuple[str, float]] = []
            for key, distance in zip(matches.keys, matches.distances, strict=False):
                asset_id = self._keys.get(int(key))
                if asset_id is None:
                    continue
                out.append((asset_id, 1.0 - float(distance)))
            return out

        # Dynamically expand fetch count under allowed_ids filtering until k hits or full graph searched.
        fetch = min(max(k * 4, 64), total_keys)
        out = []
        while True:
            with self._lock:
                matches = self._index.search(q_arr, count=fetch)
            out = []
            for key, distance in zip(matches.keys, matches.distances, strict=False):
                asset_id = self._keys.get(int(key))
                if asset_id is None or asset_id not in allowed_ids:
                    continue
                out.append((asset_id, 1.0 - float(distance)))
            if len(out) >= k or fetch >= total_keys:
                break
            fetch = min(fetch * 2, total_keys)
        return out[:k]

    def upsert(self, ids: Sequence[str], vectors: Sequence[Any]) -> None:
        """Add or replace vectors in the in-process index. The caller is
        expected to mirror the same rows into ``asset_vectors``; the sidecar is
        refreshed either way, so drift is rebuilt at the next open."""
        import numpy as np

        with self._lock:
            self._ensure_writable()
            for asset_id, vec in zip(ids, vectors, strict=True):
                old = self._key_of.pop(asset_id, None)
                if old is not None:
                    self._index.remove(old)
                    self._keys.pop(old, None)
                key = self._next_key
                self._next_key += 1
                vector = vec if hasattr(vec, "dtype") else np.asarray(vec, dtype=np.float32)
                self._index.add(key, vector, threads=1)
                self._keys[key] = asset_id
                self._key_of[asset_id] = key
            self._after_mutation()

    def delete(self, ids: Sequence[str]) -> None:
        with self._lock:
            self._ensure_writable()
            for asset_id in ids:
                key = self._key_of.pop(asset_id, None)
                if key is not None:
                    self._index.remove(key)
                    self._keys.pop(key, None)
            self._after_mutation()

    def _ensure_writable(self) -> None:
        """A memory-mapped index is read-only here; load a private copy before
        the first mutation of an opened one."""
        if self._loaded_from_disk:
            index = self._new_index()
            index = self._load_from_path(index, self._index_path)
            self._index = index
            self._release_view()
            self._loaded_from_disk = False

    def _after_mutation(self) -> None:
        store = self._store_ref()
        self.stamp = _stamp_from_ids(list(self._keys.values()), self.dim, store, self.encoder_name)
        self._dirty = True
        self._persist_sidecar()

    def _save_index(self) -> None:
        if not self._dirty or self._index is None:
            return
        tmp = self._index_path.with_name(self._index_path.name + ".tmp")
        buf: Any = None
        try:
            buf = self._index.save()
        except TypeError:
            buf = None
        if buf is not None:
            with tmp.open("wb") as fh:
                fh.write(buf)
        else:
            with tempfile.TemporaryDirectory(prefix="dkb_us_") as stage_dir:
                stage = Path(stage_dir) / "index.usearch"
                self._index.save(str(stage))
                shutil.copyfile(stage, tmp)
        _replace_file(tmp, self._index_path)
        self._dirty = False

    def _persist_sidecar(self) -> None:
        _write_json_atomic(
            self._sidecar_path,
            {
                "version": STAMP_VERSION,
                "backend": self.name,
                "encoder": self.encoder_name,
                "dim": self.dim,
                "built_at": datetime.now(UTC).isoformat(timespec="seconds"),
                "stamp": dict(self.stamp),
                "keys": sorted([key, asset_id] for key, asset_id in self._keys.items()),
            },
        )

    def save(self) -> None:
        with self._lock:
            self._save_index()

    def health_check(self) -> dict[str, Any]:
        return {
            "backend": self.name,
            "encoder": self.encoder_name,
            "dim": self.dim,
            "count": len(self._keys),
            "index_file": str(self._index_path) if self._index_path.is_file() else None,
            "index_bytes": self._index_path.stat().st_size if self._index_path.is_file() else None,
            "sidecar": self._sidecar_path.is_file(),
            "loaded_from_disk": self._loaded_from_disk,
            "stamp": dict(self.stamp),
        }

    def close(self) -> None:
        with self._lock:
            try:
                self._save_index()
            finally:
                self._index = None
                self._release_view()


# ----------------------------------------------------------- sqlite backend
class SqliteVecBackend:
    """Vectors in a SQLite file (sqlite-vec, MIT/Apache-2.0) as a ``vec0`` table.

    vec0 measures L2 distance; the store's vectors are unit-length, so
    ``1 - d*d/2`` is the exact cosine similarity and results are exact. The
    rowid-to-asset mapping lives in the same file, beside the vectors.
    """

    name = "sqlite-vec"
    _EXT = ".sqlite"

    def __init__(
        self,
        *,
        encoder_name: str,
        dim: int,
        home: str | os.PathLike[str] | None = None,
        store: Store | None = None,
    ) -> None:
        try:
            import sqlite_vec
        except ImportError as exc:
            raise _missing_extra(self.name) from exc
        if home is None:
            raise RuntimeError("sqlite-vec index needs the library home (pass home= or a file-backed store)")
        self.encoder_name = encoder_name
        self.dim = int(dim)
        self._store = weakref.ref(store) if store is not None else None
        self._lock = threading.RLock()
        folder = index_dir(home)
        folder.mkdir(parents=True, exist_ok=True)
        self._db_path = folder / f"{safe_encoder_name(encoder_name)}{self._EXT}"
        self._sidecar_path = folder / f"{safe_encoder_name(encoder_name)}.json"
        self._sqlite_vec = sqlite_vec
        self._conn = None
        self._loaded_from_disk = False
        self._open_connection()
        if not self._load_existing():
            self._start_empty()
            if store is not None:
                self.rebuild_from_store()

    def _store_ref(self) -> Store | None:
        try:
            return self._store() if self._store else None
        except ReferenceError:
            return None

    def _open_connection(self) -> None:
        conn = sqlite3.connect(str(self._db_path), check_same_thread=False)
        try:
            conn.enable_load_extension(True)
            self._sqlite_vec.load(conn)
        except (AttributeError, sqlite3.Error) as exc:
            conn.close()
            raise ImportError(
                "this Python's SQLite cannot load the sqlite-vec extension "
                "(sqlite3.enable_load_extension unavailable or refused): " + str(exc)
            ) from exc
        self._conn = conn

    def _reset_connection(self) -> None:
        """Drop a database file that cannot be trusted and start over."""
        if self._conn is not None:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass
            self._conn = None
        for suffix in ("", "-journal", "-wal", "-shm"):
            victim = Path(str(self._db_path) + suffix)
            try:
                victim.unlink()
            except OSError:
                pass
        self._open_connection()

    def _create_tables(self) -> None:
        self._conn.execute(
            f"CREATE VIRTUAL TABLE IF NOT EXISTS vec_items USING vec0(embedding float[{self.dim}])"
        )
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS vec_ids (rowid INTEGER PRIMARY KEY, asset_id TEXT NOT NULL UNIQUE)"
        )

    def _start_empty(self) -> None:
        with self._lock:
            self._create_tables()
            self._conn.execute("DELETE FROM vec_items")
            self._conn.execute("DELETE FROM vec_ids")
            self._conn.commit()
            store = self._store_ref()
            self.stamp = _stamp_from_ids([], self.dim, store, self.encoder_name)
            self._persist_sidecar()

    def _load_existing(self) -> bool:
        if not self._sidecar_path.is_file():
            return False
        sidecar = _read_json(self._sidecar_path)
        if not isinstance(sidecar, dict) or sidecar.get("version") != STAMP_VERSION:
            return False
        if sidecar.get("backend") != self.name or sidecar.get("encoder") != self.encoder_name:
            return False
        if int(sidecar.get("dim") or 0) != self.dim:
            return False
        stamp = sidecar.get("stamp") or {}
        if not stamp:
            return False
        store = self._store_ref()
        try:
            if store is not None and store_stamp(store, self.encoder_name) != stamp:
                return False
            with self._lock:
                self._create_tables()
                count = int(self._conn.execute("SELECT COUNT(*) FROM vec_ids").fetchone()[0])
                expected_count = int(stamp["count"] if "count" in stamp and stamp["count"] is not None else -1)
                if count != expected_count:
                    return False
                # Touching the vec0 table reads the file: a corrupt one raises here.
                self._conn.execute("SELECT 1 FROM vec_items LIMIT 1").fetchall()
        except sqlite3.Error:
            self._reset_connection()
            return False
        self.stamp = dict(stamp)
        self._loaded_from_disk = count > 0
        return True

    def rebuild_from_store(self) -> None:
        store = self._store_ref()
        if store is None:
            return
        ids, vectors = _store_vectors(store, self.encoder_name)
        self.rebuild(ids, vectors)

    def rebuild(self, ids: Sequence[str], vectors: Sequence[Any]) -> None:
        ids = list(ids)
        rows = [(ordinal + 1, asset_id) for ordinal, asset_id in enumerate(ids)]
        encoded: list[tuple[int, bytes]] = []
        for (rowid, _asset_id), vec in zip(rows, vectors, strict=True):
            _check_nonzero_finite(vec)
            encoded.append((rowid, _vector_bytes(vec)))
        store = self._store_ref()
        stamp = (
            store_stamp(store, self.encoder_name)
            if store is not None
            else _stamp_from_ids(ids, self.dim, None, self.encoder_name)
        )
        with self._lock:
            self._conn.execute("DELETE FROM vec_ids")
            self._conn.execute("DELETE FROM vec_items")
            self._conn.executemany(
                "INSERT INTO vec_ids (rowid, asset_id) VALUES (?, ?)", rows
            )
            self._conn.executemany(
                "INSERT INTO vec_items (rowid, embedding) VALUES (?, ?)", encoded
            )
            self._conn.commit()
            self.stamp = stamp
            self._persist_sidecar()

    def query(self, vector: Sequence[float], k: int, allowed_ids: set[str] | None = None) -> list[tuple[str, float]]:
        if self._conn is None:
            return []
        k = int(k)
        if k <= 0:
            return []
        blob = _vector_bytes(vector)
        with self._lock:
            rows = self._conn.execute(
                "WITH matches AS ("
                "  SELECT rowid, distance FROM vec_items WHERE embedding MATCH ? AND k = ?"
                ") "
                "SELECT i.asset_id, m.distance FROM matches m JOIN vec_ids i ON i.rowid = m.rowid "
                "ORDER BY m.distance",
                (blob, int(k)),
            ).fetchall()
        out: list[tuple[str, float]] = []
        for asset_id, distance in rows:
            if allowed_ids is not None and asset_id not in allowed_ids:
                continue
            # Unit vectors on both sides: L2 distance d means cosine 1 - d^2 / 2.
            out.append((asset_id, 1.0 - float(distance) * float(distance) / 2.0))
        return out

    def upsert(self, ids: Sequence[str], vectors: Sequence[Any]) -> None:
        prepared: list[tuple[str, bytes]] = []
        for asset_id, vec in zip(ids, vectors, strict=True):
            _check_nonzero_finite(vec)
            prepared.append((asset_id, _vector_bytes(vec)))
        with self._lock:
            for asset_id, blob in prepared:
                hit = self._conn.execute(
                    "SELECT rowid FROM vec_ids WHERE asset_id = ?", (asset_id,)
                ).fetchone()
                if hit is not None:
                    self._conn.execute(
                        "UPDATE vec_items SET embedding = ? WHERE rowid = ?", (blob, int(hit[0]))
                    )
                    continue
                next_rowid = int(self._conn.execute("SELECT COALESCE(MAX(rowid), 0) FROM vec_ids").fetchone()[0]) + 1
                self._conn.execute(
                    "INSERT INTO vec_ids (rowid, asset_id) VALUES (?, ?)", (next_rowid, asset_id)
                )
                self._conn.execute(
                    "INSERT INTO vec_items (rowid, embedding) VALUES (?, ?)", (next_rowid, blob)
                )
            self._conn.commit()
            self._after_mutation()

    def delete(self, ids: Sequence[str]) -> None:
        with self._lock:
            for chunk in (list(ids)[start : start + 500] for start in range(0, len(ids), 500)):
                if not chunk:
                    continue
                marks = ",".join("?" * len(chunk))
                rowids = [
                    int(row[0])
                    for row in self._conn.execute(
                        f"SELECT rowid FROM vec_ids WHERE asset_id IN ({marks})", chunk
                    )
                ]
                if not rowids:
                    continue
                row_marks = ",".join("?" * len(rowids))
                self._conn.execute(f"DELETE FROM vec_ids WHERE rowid IN ({row_marks})", rowids)
                self._conn.execute(f"DELETE FROM vec_items WHERE rowid IN ({row_marks})", rowids)
            self._conn.commit()
            self._after_mutation()

    def _after_mutation(self) -> None:
        store = self._store_ref()
        ids = [row[0] for row in self._conn.execute("SELECT asset_id FROM vec_ids ORDER BY rowid")]
        self.stamp = _stamp_from_ids(ids, self.dim, store, self.encoder_name)
        self._persist_sidecar()

    def _persist_sidecar(self) -> None:
        _write_json_atomic(
            self._sidecar_path,
            {
                "version": STAMP_VERSION,
                "backend": self.name,
                "encoder": self.encoder_name,
                "dim": self.dim,
                "built_at": datetime.now(UTC).isoformat(timespec="seconds"),
                "stamp": dict(self.stamp),
            },
        )

    def health_check(self) -> dict[str, Any]:
        count = 0
        if self._conn is not None:
            try:
                count = int(self._conn.execute("SELECT COUNT(*) FROM vec_ids").fetchone()[0])
            except sqlite3.Error:
                count = 0
        return {
            "backend": self.name,
            "encoder": self.encoder_name,
            "dim": self.dim,
            "count": count,
            "index_file": str(self._db_path) if self._db_path.is_file() else None,
            "index_bytes": self._db_path.stat().st_size if self._db_path.is_file() else None,
            "sidecar": self._sidecar_path.is_file(),
            "loaded_from_disk": self._loaded_from_disk,
            "stamp": dict(self.stamp),
        }

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.commit()
                self._conn.close()
                self._conn = None


_BACKEND_CLASSES = {
    "usearch": USearchHnswBackend,
    "sqlite-vec": SqliteVecBackend,
}


def open_backend(
    spec: str,
    *,
    encoder_name: str,
    dim: int,
    home: str | os.PathLike[str] | None = None,
    store: Store | None = None,
) -> VectorIndexBackend:
    """Open the vector index backend named by ``spec``.

    ``""`` (auto) keeps the exact in-memory FP32 scan up to :data:`AUTO_EXACT_MAX`,
    and above :data:`AUTO_EXACT_MAX` tries optional ANN extras (usearch, then
    sqlite-vec) before falling back to the exact scan. ``"flat"`` is the exact
    scan always. Explicit names (``"usearch"``, ``"sqlite-vec"``) are honoured
    at any size.
    """
    cleaned = (spec or "").strip().lower()
    if cleaned not in BACKEND_SPECS:
        raise ValueError(
            f'unknown vector_index {spec!r}; expected one of: '
            f'"" (auto), "flat", "usearch", "sqlite-vec"'
        )
    resolved_home = Path(home).expanduser() if home else (db_home(store) if store is not None else None)
    exact = NumpyFlatBackend(encoder_name=encoder_name, dim=dim, home=resolved_home, store=store)
    if cleaned == "flat":
        return exact
    if cleaned == "":
        if store is None:
            return exact
        count = store.vector_count(encoder_name)
        if count > AUTO_EXACT_MAX:
            order: tuple[str, ...] = _AUTO_ORDER
        else:
            return exact
    else:
        order = (cleaned,)
    for choice in order:
        req_mod = _BACKEND_MODULES.get(choice)
        if req_mod is not None and not _available(req_mod):
            if cleaned != "":
                raise _missing_extra(choice)
            continue
        if resolved_home is None and choice != "flat":
            if cleaned != "":
                raise RuntimeError(
                    f"vector_index = {choice!r} needs the library home; open a file-backed store or pass home="
                )
            continue
        try:
            return _BACKEND_CLASSES[choice](encoder_name=encoder_name, dim=dim, home=resolved_home, store=store)
        except ImportError:
            if cleaned != "":
                raise
            continue
    return exact


def build_vector_index(store: Store, encoder_name: str, backend_spec: str = "") -> dict[str, Any]:
    """Force-build (or rebuild) the vector index for ``encoder_name`` and return its health report."""
    home = db_home(store)
    if home is None:
        raise RuntimeError("build_vector_index requires a file-backed store")
    row = store.conn.execute(
        "SELECT dim FROM asset_vectors WHERE encoder = ? LIMIT 1", (encoder_name,)
    ).fetchone()
    dim = int(row[0]) if row is not None else 0
    invalidate_index(store, encoder_name)
    if dim <= 0:
        return {
            "backend": (backend_spec or "").strip().lower() or "flat",
            "encoder": encoder_name,
            "dim": 0,
            "count": 0,
            "index_file": None,
            "index_bytes": None,
            "sidecar": False,
            "stamp": store_stamp(store, encoder_name),
        }
    backend = open_backend(backend_spec, encoder_name=encoder_name, dim=dim, home=home, store=store)
    try:
        return backend.health_check()
    finally:
        backend.close()


# -------------------------------------------------- cache shared per store
_CACHE: weakref.WeakKeyDictionary[Any, dict[str, Any]] = weakref.WeakKeyDictionary()
_CACHE_LOCK = threading.Lock()


def _change_mark(store: Store) -> tuple[int, int]:
    """O(1) signals that the library has been written to since last asked.

    ``total_changes`` counts this connection's row writes; ``PRAGMA
    data_version`` moves when any other connection commits. Together, no write
    to ``asset_vectors`` can slip past them - a full stamp check is only ever
    paid after one of them moved.
    """
    version = store.conn.execute("PRAGMA data_version").fetchone()[0]
    return int(version), int(store.conn.total_changes)


def cached_backend(store: Store, spec: str, *, encoder_name: str, dim: int) -> VectorIndexBackend:
    """Open the backend once per store and encoder and keep it warm.

    On every reuse two O(1) change signals are consulted; when the library has
    been written to since the last rank, the full stamp is recomputed and a
    disagreeing index is closed and rebuilt. ``None`` when the store has no
    home (a transient database) - the caller then scans exactly.
    """
    home = db_home(store)
    if home is None:
        return None
    cleaned = (spec or "").strip().lower()
    with _CACHE_LOCK:
        per_store = _CACHE.get(store) or {}
        entry = per_store.get(encoder_name)
        if entry is not None and entry["spec"] == cleaned:
            backend = entry["backend"]
            mark = _change_mark(store)
            if mark == entry["mark"]:
                return backend
            if store_stamp(store, encoder_name) == getattr(backend, "stamp", None):
                entry["mark"] = mark
                return backend
            backend.close()
            per_store.pop(encoder_name, None)
        backend = open_backend(cleaned, encoder_name=encoder_name, dim=dim, home=home, store=store)
        _CACHE.setdefault(store, {})[encoder_name] = {
            "spec": cleaned,
            "backend": backend,
            "mark": _change_mark(store),
        }
        return backend


def invalidate_index(store: Store, encoder_name: str) -> None:
    """Drop the warm backend and its sidecar so the next rank rebuilds lazily.

    Called after vectors are written (embed) or removed: the index file itself
    is left in place, but without its health sidecar no later open will trust it.
    """
    with _CACHE_LOCK:
        entry = (_CACHE.get(store) or {}).pop(encoder_name, None)
    if entry is not None:
        entry["backend"].close()
    home = db_home(store)
    if home is not None:
        folder = index_dir(home)
        safe = safe_encoder_name(encoder_name)
        for suffix in (".json", ".int8.npy", ".scales.npy", ".int8.json", ".bin.npy", ".bin.json"):
            try:
                (folder / f"{safe}{suffix}").unlink()
            except OSError:
                pass
