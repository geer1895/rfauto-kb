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
import os
import sqlite3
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

BACKEND_SPECS = ("", "flat", "usearch", "sqlite-vec", "int8-mmap", "binary-int8", "filtered-hnsw")
# What spec "" tries above AUTO_EXACT_MAX, best first. usearch needs numpy (its own
# dependency); sqlite-vec works from the standard library alone.
_AUTO_ORDER = ("usearch", "sqlite-vec")
# keyed by the setting's spelling, as in BACKEND_SPECS
_BACKEND_MODULES: dict[str, str | None] = {
    "usearch": "usearch",
    "sqlite-vec": "sqlite_vec",
    "int8-mmap": "numpy",
    "binary-int8": "numpy",
    "filtered-hnsw": None,
}
STAMP_VERSION = 1
INDEX_DIR_NAME = "index"

# Spec "" (auto) keeps the exact scan below AUTO_QUANT_MIN, uses the zero-extra
# int8 mmap scan between AUTO_QUANT_MIN and AUTO_EXACT_MAX (when numpy and a
# library home exist), and above AUTO_EXACT_MAX tries optional ANN extras first
# before falling back to int8-mmap (when numpy is available) and then exact.
# Auto mode stays exact (FP32 in-memory BLAS) below AUTO_EXACT_MAX (200,000):
# measured on 67,372 x 1024 real library vectors, FP32 runs in 6.28 ms/query at
# 100% recall whereas chunked int8-mmap cast took 89.83 ms/query at 0.955 recall.
# Explicit "int8-mmap" / "binary-int8" remain available for RAM-constrained or 200k+ hosts.
AUTO_QUANT_MIN = 200_000
AUTO_EXACT_MAX = 200_000

_POPCOUNT_TABLE_BYTES = bytes(bin(i).count("1") for i in range(256))
_QUERY_CHUNK = 8192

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


def sidecar_path(home: str | os.PathLike[str], encoder_name: str) -> Path:
    return index_dir(home) / f"{safe_encoder_name(encoder_name)}.json"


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
        return json.loads(path.read_text(encoding="utf-8"))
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
        try:
            index = self._new_index()
            if keys:
                index.view(str(self._index_path))  # memory-mapped: queries touch disk lazily
                if len(index) != len(keys):
                    return False
        except Exception:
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
        k = max(int(k), 1)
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
            index.load(str(self._index_path))
            self._index = index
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
        self._index.save(str(tmp))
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


def _release_mmap(arr: Any) -> None:
    """Best-effort close of a numpy memmap handle (avoids Windows file locks)."""
    if arr is None:
        return
    mm = getattr(arr, "_mmap", None)
    if mm is not None:
        try:
            mm.close()
        except Exception:
            pass


def _save_npy_atomic(path: Path, arr: Any) -> None:
    import numpy as np

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as fh:
        np.save(fh, arr, allow_pickle=False)
    _replace_file(tmp, path)


def _merge_top_k(
    acc_ids: list[int],
    acc_scores: list[float],
    cand_ids: Sequence[int],
    cand_scores: Sequence[float],
    k: int,
) -> tuple[list[int], list[float]]:
    if not cand_ids:
        return acc_ids, acc_scores
    pairs = list(zip(acc_ids, acc_scores, strict=True))
    pairs.extend(zip(cand_ids, cand_scores, strict=True))
    pairs.sort(key=lambda item: -item[1])
    pairs = pairs[:k]
    return [p[0] for p in pairs], [p[1] for p in pairs]


# -------------------------------------------------------- int8 mmap backend
class Int8MmapBackend:
    """Row-wise symmetrically quantized int8 matrix mapped directly from disk.

    Stores ``<safe>.int8.npy`` (int8), ``<safe>.scales.npy`` (float32), and
    ``<safe>.int8.json`` sidecar. Queries stream in bounded chunks so peak RAM
    stays small even at hundreds of thousands of vectors.
    """

    name = "int8-mmap"
    _SIDECAR_EXT = ".int8.json"

    def __init__(
        self,
        *,
        encoder_name: str,
        dim: int,
        home: str | os.PathLike[str] | None = None,
        store: Store | None = None,
    ) -> None:
        try:
            import numpy as np  # noqa: F401
        except ImportError as exc:
            raise _missing_extra(self.name) from exc
        if home is None:
            raise RuntimeError(f"{self.name} index needs the library home (pass home= or a file-backed store)")
        self.encoder_name = encoder_name
        self.dim = int(dim)
        self._store = weakref.ref(store) if store is not None else None
        self._lock = threading.RLock()
        folder = index_dir(home)
        folder.mkdir(parents=True, exist_ok=True)
        safe = safe_encoder_name(encoder_name)
        self._folder = folder
        self._safe = safe
        self._q_path = folder / f"{safe}.int8.npy"
        self._scales_path = folder / f"{safe}.scales.npy"
        self._sidecar_path = folder / f"{safe}{self._SIDECAR_EXT}"
        self._q_mat: Any = None
        self._scales: Any = None
        self._ids: list[str] = []
        self._loaded_from_disk = False
        self.stamp: dict[str, Any] = {}
        if not self._load_existing():
            self._start_empty()
            if store is not None:
                self.rebuild_from_store()

    def _store_ref(self) -> Store | None:
        try:
            return self._store() if self._store else None
        except ReferenceError:
            return None

    def _release_mmaps(self) -> None:
        _release_mmap(self._q_mat)
        _release_mmap(self._scales)
        self._q_mat = None
        self._scales = None

    def _start_empty(self) -> None:
        with self._lock:
            self._release_mmaps()
            self._ids = []
            store = self._store_ref()
            self.stamp = _stamp_from_ids([], self.dim, store, self.encoder_name)
            self._loaded_from_disk = False
            self._persist_sidecar()

    def _validate_int8_files(self, sidecar: dict[str, Any]) -> tuple[list[str], Any, Any, dict[str, Any]] | None:
        import numpy as np

        if not isinstance(sidecar, dict) or sidecar.get("version") != STAMP_VERSION:
            return None
        if sidecar.get("backend") != self.name or sidecar.get("encoder") != self.encoder_name:
            return None
        if int(sidecar.get("dim") or 0) != self.dim:
            return None
        ids = sidecar.get("ids")
        count = sidecar.get("count")
        stamp = sidecar.get("stamp")
        if not isinstance(ids, list) or not isinstance(count, int) or count != len(ids):
            return None
        if not isinstance(stamp, dict) or int(stamp.get("count", -1)) != count:
            return None
        str_ids = [str(item) for item in ids]
        if stamp.get("id_xor") != ids_xor(str_ids):
            return None
        store = self._store_ref()
        if store is not None and store_stamp(store, self.encoder_name) != stamp:
            return None
        if count == 0:
            return str_ids, None, None, dict(stamp)
        if not (self._q_path.is_file() and self._scales_path.is_file()):
            return None
        q_mat = None
        scales = None
        try:
            q_mat = np.load(str(self._q_path), mmap_mode="r", allow_pickle=False)
            scales = np.load(str(self._scales_path), mmap_mode="r", allow_pickle=False)
            if q_mat.dtype != np.int8 or q_mat.ndim != 2 or q_mat.shape != (count, self.dim):
                _release_mmap(q_mat)
                _release_mmap(scales)
                return None
            if scales.dtype != np.float32 or scales.ndim != 1 or scales.shape != (count,):
                _release_mmap(q_mat)
                _release_mmap(scales)
                return None
            # Touch head/tail elements so truncated or NaN-corrupted scales fail early.
            if not bool(np.all(np.isfinite(scales[: min(count, 64)]))):
                _release_mmap(q_mat)
                _release_mmap(scales)
                return None
            if count > 64 and not bool(np.isfinite(scales[-1])):
                _release_mmap(q_mat)
                _release_mmap(scales)
                return None
            _ = int(q_mat[-1, -1])
        except Exception:
            _release_mmap(q_mat)
            _release_mmap(scales)
            return None
        return str_ids, q_mat, scales, dict(stamp)

    def _load_existing(self) -> bool:
        if not self._sidecar_path.is_file():
            return False
        sidecar = _read_json(self._sidecar_path)
        if sidecar is None:
            return False
        loaded = self._validate_int8_files(sidecar)
        if loaded is None:
            return False
        str_ids, q_mat, scales, stamp = loaded
        self._ids = str_ids
        self._q_mat = q_mat
        self._scales = scales
        self.stamp = stamp
        self._loaded_from_disk = len(str_ids) > 0
        return True

    def _persist_sidecar(self) -> None:
        _write_json_atomic(
            self._sidecar_path,
            {
                "version": STAMP_VERSION,
                "backend": self.name,
                "encoder": self.encoder_name,
                "dim": self.dim,
                "count": len(self._ids),
                "built_at": datetime.now(UTC).isoformat(timespec="seconds"),
                "stamp": dict(self.stamp),
                "ids": self._ids,
            },
        )

    def _as_matrix(self, vectors: Sequence[Any], n: int) -> Any:
        import numpy as np

        matrix = np.asarray(vectors, dtype=np.float32)
        if matrix.ndim != 2 or matrix.shape != (n, self.dim):
            raise ValueError(
                f"vectors shape {matrix.shape} does not match {n} ids at dimension {self.dim}"
            )
        return matrix

    @staticmethod
    def _quantize(matrix: Any) -> tuple[Any, Any]:
        import numpy as np

        abs_max = np.max(np.abs(matrix), axis=1)
        scales = (np.maximum(abs_max, 1e-12) / 127.0).astype(np.float32)
        q_mat = np.clip(np.rint(matrix / scales[:, None]), -127, 127).astype(np.int8)
        return q_mat, scales

    def rebuild_from_store(self) -> None:
        store = self._store_ref()
        if store is None:
            return
        ids, vectors = _store_vectors(store, self.encoder_name)
        self.rebuild(ids, vectors)

    def rebuild(self, ids: Sequence[str], vectors: Sequence[Any]) -> None:
        import numpy as np

        id_list = [str(item) for item in ids]
        n = len(id_list)
        store = self._store_ref()
        stamp = (
            store_stamp(store, self.encoder_name)
            if store is not None
            else _stamp_from_ids(id_list, self.dim, None, self.encoder_name)
        )
        with self._lock:
            self._release_mmaps()
            if n == 0:
                for p in (self._q_path, self._scales_path):
                    try:
                        p.unlink()
                    except OSError:
                        pass
                self._ids = []
                self.stamp = stamp
                self._loaded_from_disk = False
                self._persist_sidecar()
                return
            matrix = self._as_matrix(vectors, n)
            q_mat, scales = self._quantize(matrix)
            _save_npy_atomic(self._q_path, q_mat)
            _save_npy_atomic(self._scales_path, scales)
            self._q_mat = np.load(str(self._q_path), mmap_mode="r", allow_pickle=False)
            self._scales = np.load(str(self._scales_path), mmap_mode="r", allow_pickle=False)
            self._ids = id_list
            self.stamp = stamp
            self._loaded_from_disk = False
            self._persist_sidecar()

    def _dequant_rows(self) -> Any:
        import numpy as np

        if self._q_mat is None or not self._ids:
            return np.empty((0, self.dim), dtype=np.float32)
        return self._q_mat.astype(np.float32) * self._scales[:, None]

    def upsert(self, ids: Sequence[str], vectors: Sequence[Any]) -> None:
        import numpy as np

        add_ids = [str(item) for item in ids]
        if not add_ids:
            return
        add_mat = self._as_matrix(vectors, len(add_ids))
        with self._lock:
            old_ids = list(self._ids)
            replace = set(add_ids)
            keep_idx = [i for i, aid in enumerate(old_ids) if aid not in replace]
            if keep_idx and self._q_mat is not None:
                old_mat = self._dequant_rows()
                merged_ids = [old_ids[i] for i in keep_idx] + add_ids
                merged_mat = np.vstack([old_mat[keep_idx], add_mat])
            else:
                merged_ids = add_ids
                merged_mat = add_mat
        self.rebuild(merged_ids, merged_mat)

    def delete(self, ids: Sequence[str]) -> None:
        import numpy as np

        gone = {str(item) for item in ids}
        if not gone:
            return
        with self._lock:
            old_ids = list(self._ids)
            keep_idx = [i for i, aid in enumerate(old_ids) if aid not in gone]
            if len(keep_idx) == len(old_ids):
                return
            if not keep_idx:
                merged_ids: list[str] = []
                merged_mat = np.empty((0, self.dim), dtype=np.float32)
            else:
                old_mat = self._dequant_rows()
                merged_ids = [old_ids[i] for i in keep_idx]
                merged_mat = old_mat[keep_idx]
        self.rebuild(merged_ids, merged_mat)

    def query(self, vector: Sequence[float], k: int, allowed_ids: set[str] | None = None) -> list[tuple[str, float]]:
        import numpy as np

        k = int(k)
        if k <= 0 or self._q_mat is None or not self._ids:
            return []
        if allowed_ids is not None and not allowed_ids:
            return []
        probe = np.asarray(vector, dtype=np.float32)
        if probe.shape != (self.dim,):
            raise ValueError(f"query vector has dim {probe.shape}, expected ({self.dim},)")
        with self._lock:
            q_mat = self._q_mat
            scales = self._scales
            ids = self._ids
            n = len(ids)
            if q_mat is None or scales is None or n == 0:
                return []
            best_ids: list[int] = []
            best_scores: list[float] = []
            for start in range(0, n, _QUERY_CHUNK):
                end = min(start + _QUERY_CHUNK, n)
                if allowed_ids is not None:
                    local = [i - start for i in range(start, end) if ids[i] in allowed_ids]
                    if not local:
                        continue
                    idx_arr = np.asarray(local, dtype=np.intp)
                    chunk_q = np.asarray(q_mat[start:end][idx_arr], dtype=np.float32)
                    chunk_s = scales[start:end][idx_arr]
                    row_indices = start + idx_arr
                else:
                    chunk_q = np.asarray(q_mat[start:end], dtype=np.float32)
                    chunk_s = scales[start:end]
                    row_indices = None
                scores = (chunk_q @ probe) * chunk_s
                pos = np.flatnonzero(scores > 0.0)
                if len(pos) == 0:
                    continue
                if len(pos) > k:
                    top_local = np.argpartition(scores[pos], -k)[-k:]
                    chosen = pos[top_local]
                else:
                    chosen = pos
                cand_rows = (
                    row_indices[chosen].tolist()
                    if row_indices is not None
                    else (start + chosen).tolist()
                )
                cand_vals = scores[chosen].tolist()
                best_ids, best_scores = _merge_top_k(best_ids, best_scores, cand_rows, cand_vals, k)
            return [(ids[idx], float(score)) for idx, score in zip(best_ids, best_scores, strict=True)]

    def _index_bytes(self) -> int | None:
        total = 0
        found = False
        for p in (self._q_path, self._scales_path):
            if p.is_file():
                total += p.stat().st_size
                found = True
        return total if found else None

    def health_check(self) -> dict[str, Any]:
        return {
            "backend": self.name,
            "encoder": self.encoder_name,
            "dim": self.dim,
            "count": len(self._ids),
            "index_file": str(self._q_path) if self._q_path.is_file() else None,
            "index_bytes": self._index_bytes(),
            "sidecar": self._sidecar_path.is_file(),
            "loaded_from_disk": self._loaded_from_disk,
            "stamp": dict(self.stamp),
        }

    def close(self) -> None:
        with self._lock:
            self._release_mmaps()
            self._loaded_from_disk = False


# ------------------------------------------------------ binary-int8 backend
class BinaryCoarseBackend(Int8MmapBackend):
    """Two-stage quantized index: 1-bit Hamming coarse filter + int8 mmap rescore.

    Uses the same ``.int8.npy`` / ``.scales.npy`` files as
    :class:`Int8MmapBackend`, plus ``<safe>.bin.npy`` (packed uint8 sign bits)
    and ``<safe>.bin.json``.
    """

    name = "binary-int8"

    def __init__(
        self,
        *,
        encoder_name: str,
        dim: int,
        home: str | os.PathLike[str] | None = None,
        store: Store | None = None,
    ) -> None:
        self._bin_mat: Any = None
        self._popcount_lut: Any = None
        folder = index_dir(home) if home is not None else None
        safe = safe_encoder_name(encoder_name)
        self._bin_path = (folder / f"{safe}.bin.npy") if folder is not None else Path()
        self._bin_sidecar_path = (folder / f"{safe}.bin.json") if folder is not None else Path()
        self._packed_dim = (int(dim) + 7) // 8
        super().__init__(encoder_name=encoder_name, dim=dim, home=home, store=store)

    def _lut(self) -> Any:
        if self._popcount_lut is None:
            import numpy as np

            self._popcount_lut = np.frombuffer(_POPCOUNT_TABLE_BYTES, dtype=np.uint8)
        return self._popcount_lut

    def _release_mmaps(self) -> None:
        _release_mmap(self._bin_mat)
        self._bin_mat = None
        super()._release_mmaps()

    def _validate_bin_files(self, count: int, stamp: dict[str, Any]) -> Any | None:
        import numpy as np

        if count == 0:
            return None
        if not (self._bin_path.is_file() and self._bin_sidecar_path.is_file()):
            return False
        bin_sidecar = _read_json(self._bin_sidecar_path)
        if not isinstance(bin_sidecar, dict) or bin_sidecar.get("version") != STAMP_VERSION:
            return False
        if bin_sidecar.get("backend") != self.name or bin_sidecar.get("encoder") != self.encoder_name:
            return False
        if int(bin_sidecar.get("dim") or 0) != self.dim:
            return False
        if int(bin_sidecar.get("packed_dim") or 0) != self._packed_dim:
            return False
        if int(bin_sidecar.get("count", -1)) != count or bin_sidecar.get("stamp") != stamp:
            return False
        bin_mat = None
        try:
            bin_mat = np.load(str(self._bin_path), mmap_mode="r", allow_pickle=False)
            if bin_mat.dtype != np.uint8 or bin_mat.ndim != 2 or bin_mat.shape != (count, self._packed_dim):
                _release_mmap(bin_mat)
                return False
            _ = int(bin_mat[-1, -1])
        except Exception:
            _release_mmap(bin_mat)
            return False
        return bin_mat

    def _load_existing(self) -> bool:
        if not self._sidecar_path.is_file():
            return False
        sidecar = _read_json(self._sidecar_path)
        if sidecar is None:
            return False
        loaded = self._validate_int8_files(sidecar)
        if loaded is None:
            return False
        str_ids, q_mat, scales, stamp = loaded
        bin_mat = self._validate_bin_files(len(str_ids), stamp)
        if bin_mat is False:
            _release_mmap(q_mat)
            _release_mmap(scales)
            return False
        self._ids = str_ids
        self._q_mat = q_mat
        self._scales = scales
        self._bin_mat = bin_mat
        self.stamp = stamp
        self._loaded_from_disk = len(str_ids) > 0
        return True

    def _persist_bin_sidecar(self) -> None:
        _write_json_atomic(
            self._bin_sidecar_path,
            {
                "version": STAMP_VERSION,
                "backend": self.name,
                "encoder": self.encoder_name,
                "dim": self.dim,
                "packed_dim": self._packed_dim,
                "count": len(self._ids),
                "built_at": datetime.now(UTC).isoformat(timespec="seconds"),
                "stamp": dict(self.stamp),
            },
        )

    def _start_empty(self) -> None:
        super()._start_empty()
        with self._lock:
            self._persist_bin_sidecar()

    def rebuild(self, ids: Sequence[str], vectors: Sequence[Any]) -> None:
        import numpy as np

        id_list = [str(item) for item in ids]
        n = len(id_list)
        store = self._store_ref()
        stamp = (
            store_stamp(store, self.encoder_name)
            if store is not None
            else _stamp_from_ids(id_list, self.dim, None, self.encoder_name)
        )
        with self._lock:
            self._release_mmaps()
            if n == 0:
                for p in (self._q_path, self._scales_path, self._bin_path):
                    try:
                        p.unlink()
                    except OSError:
                        pass
                self._ids = []
                self.stamp = stamp
                self._loaded_from_disk = False
                self._persist_sidecar()
                self._persist_bin_sidecar()
                return
            matrix = self._as_matrix(vectors, n)
            q_mat, scales = self._quantize(matrix)
            bin_mat = np.packbits((matrix >= 0).astype(np.uint8), axis=1)
            _save_npy_atomic(self._q_path, q_mat)
            _save_npy_atomic(self._scales_path, scales)
            _save_npy_atomic(self._bin_path, bin_mat)
            self._q_mat = np.load(str(self._q_path), mmap_mode="r", allow_pickle=False)
            self._scales = np.load(str(self._scales_path), mmap_mode="r", allow_pickle=False)
            self._bin_mat = np.load(str(self._bin_path), mmap_mode="r", allow_pickle=False)
            self._ids = id_list
            self.stamp = stamp
            self._loaded_from_disk = False
            self._persist_sidecar()
            self._persist_bin_sidecar()

    def query(self, vector: Sequence[float], k: int, allowed_ids: set[str] | None = None) -> list[tuple[str, float]]:
        import numpy as np

        k = int(k)
        if k <= 0 or self._q_mat is None or self._bin_mat is None or not self._ids:
            return []
        if allowed_ids is not None and not allowed_ids:
            return []
        probe = np.asarray(vector, dtype=np.float32)
        if probe.shape != (self.dim,):
            raise ValueError(f"query vector has dim {probe.shape}, expected ({self.dim},)")
        q_bits = np.packbits((probe >= 0).astype(np.uint8))
        lut = self._lut()
        with self._lock:
            q_mat = self._q_mat
            scales = self._scales
            bin_mat = self._bin_mat
            ids = self._ids
            n = len(ids)
            if q_mat is None or scales is None or bin_mat is None or n == 0:
                return []
            cand_k = min(n, max(k * 16, 512))
            best_rows: list[int] = []
            best_neg_dists: list[float] = []
            for start in range(0, n, _QUERY_CHUNK):
                end = min(start + _QUERY_CHUNK, n)
                if allowed_ids is not None:
                    local = [i - start for i in range(start, end) if ids[i] in allowed_ids]
                    if not local:
                        continue
                    idx_arr = np.asarray(local, dtype=np.intp)
                    b_chunk = bin_mat[start:end][idx_arr]
                    row_indices = start + idx_arr
                else:
                    b_chunk = bin_mat[start:end]
                    row_indices = None
                dists = lut[np.bitwise_xor(b_chunk, q_bits)].sum(axis=1, dtype=np.int32)
                if len(dists) > cand_k:
                    top_local = np.argpartition(dists, cand_k - 1)[:cand_k]
                    chosen = top_local
                else:
                    chosen = np.arange(len(dists))
                cand_rows = (
                    row_indices[chosen].tolist()
                    if row_indices is not None
                    else (start + chosen).tolist()
                )
                # Negate Hamming distance so _merge_top_k keeps the smallest distances.
                cand_neg = (-dists[chosen].astype(np.float32)).tolist()
                best_rows, best_neg_dists = _merge_top_k(best_rows, best_neg_dists, cand_rows, cand_neg, cand_k)
            if not best_rows:
                return []
            sel = np.asarray(best_rows, dtype=np.intp)
            scores = (np.asarray(q_mat[sel], dtype=np.float32) @ probe) * scales[sel]
            order = np.argsort(-scores)
            out: list[tuple[str, float]] = []
            for pos in order.tolist():
                sim = float(scores[pos])
                if sim <= 0.0:
                    break
                out.append((ids[best_rows[pos]], sim))
                if len(out) >= k:
                    break
            return out

    def _index_bytes(self) -> int | None:
        total = super()._index_bytes() or 0
        found = total > 0
        if self._bin_path.is_file():
            total += self._bin_path.stat().st_size
            found = True
        return total if found else None

    def health_check(self) -> dict[str, Any]:
        info = super().health_check()
        info["sidecar"] = self._sidecar_path.is_file() and self._bin_sidecar_path.is_file()
        return info


# ---------------------------------------------------------------------------
# Wave W8: Clean-room RoaringBitmap + in-graph FilteredHnswBackend (pure stdlib)
# ---------------------------------------------------------------------------

_ROARING_ARRAY_LIMIT = 4096
_ROARING_BITMAP_BYTES = 8192  # 65536 bits


class _RoaringArrayContainer:
    __slots__ = ("values",)

    def __init__(self, values: array | None = None) -> None:
        self.values: array = values if values is not None else array("H")

    def __len__(self) -> int:
        return len(self.values)

    def contains(self, low: int) -> bool:
        import bisect

        idx = bisect.bisect_left(self.values, low)
        return idx < len(self.values) and self.values[idx] == low

    def add(self, low: int) -> bool:
        import bisect

        idx = bisect.bisect_left(self.values, low)
        if idx < len(self.values) and self.values[idx] == low:
            return False
        self.values.insert(idx, low)
        return True

    def discard(self, low: int) -> bool:
        import bisect

        idx = bisect.bisect_left(self.values, low)
        if idx < len(self.values) and self.values[idx] == low:
            del self.values[idx]
            return True
        return False

    def to_bitmap(self) -> _RoaringBitsetContainer:
        bm = _RoaringBitsetContainer()
        for v in self.values:
            bm.add(v)
        return bm

    def iter_values(self):
        return iter(self.values)


class _RoaringBitsetContainer:
    __slots__ = ("bits", "card")

    def __init__(self, bits: bytearray | None = None, card: int = 0) -> None:
        self.bits: bytearray = bits if bits is not None else bytearray(_ROARING_BITMAP_BYTES)
        self.card: int = card

    def __len__(self) -> int:
        return self.card

    def contains(self, low: int) -> bool:
        return bool(self.bits[low >> 3] & (1 << (low & 7)))

    def add(self, low: int) -> bool:
        byte_idx = low >> 3
        mask = 1 << (low & 7)
        if self.bits[byte_idx] & mask:
            return False
        self.bits[byte_idx] |= mask
        self.card += 1
        return True

    def discard(self, low: int) -> bool:
        byte_idx = low >> 3
        mask = 1 << (low & 7)
        if not (self.bits[byte_idx] & mask):
            return False
        self.bits[byte_idx] &= ~mask
        self.card -= 1
        return True

    def to_array(self) -> _RoaringArrayContainer:
        arr = array("H")
        for b_idx, b in enumerate(self.bits):
            if b:
                base = b_idx << 3
                for bit in range(8):
                    if b & (1 << bit):
                        arr.append(base | bit)
        return _RoaringArrayContainer(arr)

    def iter_values(self):
        for b_idx, b in enumerate(self.bits):
            if b:
                base = b_idx << 3
                for bit in range(8):
                    if b & (1 << bit):
                        yield base | bit


class RoaringBitmap:
    """Clean-room 16-bit chunked roaring bitmap (pure stdlib, zero external deps)."""

    def __init__(self, values: Sequence[int] | set[int] | None = None) -> None:
        self._containers: dict[int, _RoaringArrayContainer | _RoaringBitsetContainer] = {}
        if values is not None:
            for v in values:
                self.add(int(v))

    def add(self, value: int) -> None:
        if value < 0 or value > 0xFFFFFFFF:
            raise ValueError(f"RoaringBitmap value out of uint32 range: {value}")
        high = value >> 16
        low = value & 0xFFFF
        cont = self._containers.get(high)
        if cont is None:
            cont = _RoaringArrayContainer()
            cont.add(low)
            self._containers[high] = cont
            return
        cont.add(low)
        if isinstance(cont, _RoaringArrayContainer) and len(cont) >= _ROARING_ARRAY_LIMIT:
            self._containers[high] = cont.to_bitmap()

    def discard(self, value: int) -> None:
        if value < 0 or value > 0xFFFFFFFF:
            return
        high = value >> 16
        low = value & 0xFFFF
        cont = self._containers.get(high)
        if cont is None:
            return
        cont.discard(low)
        if len(cont) == 0:
            del self._containers[high]
        elif isinstance(cont, _RoaringBitsetContainer) and len(cont) < _ROARING_ARRAY_LIMIT:
            self._containers[high] = cont.to_array()

    def contains(self, value: int) -> bool:
        if value < 0 or value > 0xFFFFFFFF:
            return False
        cont = self._containers.get(value >> 16)
        return False if cont is None else cont.contains(value & 0xFFFF)

    def __contains__(self, value: object) -> bool:
        return isinstance(value, int) and self.contains(value)

    def __len__(self) -> int:
        return sum(len(c) for c in self._containers.values())

    def __bool__(self) -> bool:
        return bool(self._containers)

    def __iter__(self):
        for high in sorted(self._containers):
            base = high << 16
            for low in self._containers[high].iter_values():
                yield base | low

    def intersection(self, other: RoaringBitmap) -> RoaringBitmap:
        out = RoaringBitmap()
        for high in set(self._containers) & set(other._containers):
            a = self._containers[high]
            b = other._containers[high]
            if isinstance(a, _RoaringBitsetContainer) and isinstance(b, _RoaringBitsetContainer):
                raw = bytearray(x & y for x, y in zip(a.bits, b.bits, strict=True))
                card = sum(_POPCOUNT_TABLE_BYTES[byte] for byte in raw)
                if card > 0:
                    bm = _RoaringBitsetContainer(raw, card)
                    out._containers[high] = bm.to_array() if card < _ROARING_ARRAY_LIMIT else bm
            else:
                small, big = (a, b) if len(a) <= len(b) else (b, a)
                for low in small.iter_values():
                    if big.contains(low):
                        out.add((high << 16) | low)
        return out

    def union(self, other: RoaringBitmap) -> RoaringBitmap:
        out = RoaringBitmap()
        for high in set(self._containers) | set(other._containers):
            a = self._containers.get(high)
            b = other._containers.get(high)
            if a is not None and b is not None and isinstance(a, _RoaringBitsetContainer) and isinstance(b, _RoaringBitsetContainer):
                raw = bytearray(x | y for x, y in zip(a.bits, b.bits, strict=True))
                card = sum(_POPCOUNT_TABLE_BYTES[byte] for byte in raw)
                out._containers[high] = _RoaringBitsetContainer(raw, card)
            else:
                if a is not None:
                    for low in a.iter_values():
                        out.add((high << 16) | low)
                if b is not None:
                    for low in b.iter_values():
                        out.add((high << 16) | low)
        return out

    def difference(self, other: RoaringBitmap) -> RoaringBitmap:
        out = RoaringBitmap()
        for high, a in self._containers.items():
            b = other._containers.get(high)
            if b is None:
                for low in a.iter_values():
                    out.add((high << 16) | low)
            elif isinstance(a, _RoaringBitsetContainer) and isinstance(b, _RoaringBitsetContainer):
                raw = bytearray(x & (~y & 0xFF) for x, y in zip(a.bits, b.bits, strict=True))
                card = sum(_POPCOUNT_TABLE_BYTES[byte] for byte in raw)
                if card > 0:
                    bm = _RoaringBitsetContainer(raw, card)
                    out._containers[high] = bm.to_array() if card < _ROARING_ARRAY_LIMIT else bm
            else:
                for low in a.iter_values():
                    if not b.contains(low):
                        out.add((high << 16) | low)
        return out

    def __and__(self, other: RoaringBitmap) -> RoaringBitmap:
        return self.intersection(other)

    def __or__(self, other: RoaringBitmap) -> RoaringBitmap:
        return self.union(other)

    def __sub__(self, other: RoaringBitmap) -> RoaringBitmap:
        return self.difference(other)

    def to_bytes(self) -> bytes:
        import struct

        keys = sorted(self._containers)
        chunks = [struct.pack("<I", len(keys))]
        for k in keys:
            cont = self._containers[k]
            if isinstance(cont, _RoaringArrayContainer):
                payload = cont.values.tobytes()
                chunks.append(struct.pack("<HBI", k, 0, len(cont)))
                chunks.append(payload)
            else:
                chunks.append(struct.pack("<HBI", k, 1, len(cont)))
                chunks.append(bytes(cont.bits))
        return b"".join(chunks)

    @classmethod
    def from_bytes(cls, data: bytes) -> RoaringBitmap:
        import struct

        out = cls()
        pos = 0
        (n_keys,) = struct.unpack_from("<I", data, pos)
        pos += 4
        for _ in range(n_keys):
            key, ctype, card = struct.unpack_from("<HBI", data, pos)
            pos += 7
            if ctype == 0:
                nbytes = card * 2
                arr = array("H")
                arr.frombytes(data[pos : pos + nbytes])
                pos += nbytes
                out._containers[key] = _RoaringArrayContainer(arr)
            elif ctype == 1:
                raw = bytearray(data[pos : pos + _ROARING_BITMAP_BYTES])
                pos += _ROARING_BITMAP_BYTES
                out._containers[key] = _RoaringBitsetContainer(raw, card)
            else:
                raise ValueError(f"unknown roaring container type: {ctype}")
        return out


class FilteredHnswBackend:
    """Clean-room in-graph RoaringBitmap-filtered HNSW backend (pure stdlib, optional NumPy)."""

    name = "filtered-hnsw"

    def __init__(
        self,
        *,
        encoder_name: str,
        dim: int,
        home: str | os.PathLike[str] | None = None,
        store: Store | None = None,
        m_links: int = 16,
        ef_construction: int = 64,
        ef_search: int = 64,
        seed: int = 42,
    ) -> None:
        self.encoder_name = encoder_name
        self.dim = int(dim)
        self.home = Path(home) if home else None
        self.store = store
        self.m_links = max(4, int(m_links))
        self.ef_construction = max(self.m_links, int(ef_construction))
        self.ef_search = max(8, int(ef_search))
        self.seed = int(seed)
        self.stamp: dict[str, Any] | None = None
        self._ids: list[str] = []
        self._id_to_idx: dict[str, int] = {}
        self._vectors: list[list[float]] = []
        self._alive = RoaringBitmap()
        self._layers: list[dict[int, list[int]]] = []
        self._entry: int | None = None
        self._max_level = -1
        self._sidecar_path = (
            index_dir(self.home) / f"{safe_encoder_name(encoder_name)}.fhnsw.json"
            if self.home is not None
            else None
        )
        if store is not None:
            stored = store.vectors(encoder_name)
            if stored is not None:
                ids, mat = stored
                if len(ids) > 0:
                    self.rebuild(ids, mat)

    @staticmethod
    def _unit_vec(vec: Sequence[float]) -> list[float]:
        raw = [float(x) for x in vec]
        norm = math.sqrt(sum(x * x for x in raw))
        if norm <= 1e-12:
            return [0.0] * len(raw)
        inv = 1.0 / norm
        return [x * inv for x in raw]

    def _cos(self, a: Sequence[float], idx: int) -> float:
        b = self._vectors[idx]
        return sum(x * y for x, y in zip(a, b, strict=True))

    def _search_layer(
        self,
        query: list[float],
        entry: int,
        level: int,
        ef: int,
        allowed: RoaringBitmap | None = None,
    ) -> list[tuple[float, int]]:
        import heapq

        visited = {entry}
        e_sim = self._cos(query, entry)
        cand_heap: list[tuple[float, int]] = [(-e_sim, entry)]
        result_heap: list[tuple[float, int]] = []
        if self._alive.contains(entry) and (allowed is None or allowed.contains(entry)):
            result_heap.append((e_sim, entry))
        adj = self._layers[level] if level < len(self._layers) else {}

        while cand_heap:
            neg_sim, cur = heapq.heappop(cand_heap)
            cur_sim = -neg_sim
            if len(result_heap) >= ef and cur_sim < result_heap[0][0]:
                break
            for nb in adj.get(cur, ()):
                if nb in visited:
                    continue
                visited.add(nb)
                sim = self._cos(query, nb)
                if len(result_heap) < ef or sim > result_heap[0][0]:
                    heapq.heappush(cand_heap, (-sim, nb))
                    if self._alive.contains(nb) and (allowed is None or allowed.contains(nb)):
                        if len(result_heap) < ef:
                            heapq.heappush(result_heap, (sim, nb))
                        elif sim > result_heap[0][0]:
                            heapq.heapreplace(result_heap, (sim, nb))
                elif allowed is not None and len(result_heap) < ef:
                    # Keep exploring graph bridge nodes even when filtered out so recall never collapses.
                    heapq.heappush(cand_heap, (-sim, nb))
        result_heap.sort(key=lambda pair: (-pair[0], self._ids[pair[1]]))
        return result_heap

    def _insert_one(self, idx: int, rng: Any) -> None:
        u = rng.random()
        lvl = int(-math.log(max(u, 1e-9)) * (1.0 / math.log(self.m_links)))
        lvl = min(lvl, 6)
        while len(self._layers) <= lvl:
            self._layers.append({})
        for lev in range(lvl + 1):
            self._layers[lev][idx] = []
        if self._entry is None:
            self._entry = idx
            self._max_level = lvl
            return
        q = self._vectors[idx]
        cur = self._entry
        for lev in range(self._max_level, lvl, -1):
            best = self._search_layer(q, cur, lev, 1)
            if best:
                cur = best[0][1]
        for lev in range(min(lvl, self._max_level), -1, -1):
            cands = self._search_layer(q, cur, lev, self.ef_construction)
            max_m = self.m_links * 2 if lev == 0 else self.m_links
            chosen = [nb for _s, nb in cands if nb != idx][:max_m]
            self._layers[lev][idx] = chosen
            for nb in chosen:
                nlist = self._layers[lev].setdefault(nb, [])
                if idx not in nlist:
                    nlist.append(idx)
                    if len(nlist) > max_m:
                        n_vec = self._vectors[nb]
                        nlist.sort(key=lambda other: -self._cos(n_vec, other))
                        del nlist[max_m:]
            if cands:
                cur = cands[0][1]
        if lvl > self._max_level:
            self._entry = idx
            self._max_level = lvl

    def upsert(self, ids: Sequence[str], vectors: Sequence[Any]) -> None:
        import random

        if len(ids) != len(vectors):
            raise ValueError("ids and vectors must have equal length")
        rng = random.Random(self.seed + len(self._ids))
        for raw_id, raw_vec in zip(ids, vectors, strict=True):
            aid = str(raw_id)
            uvec = self._unit_vec(raw_vec)
            if len(uvec) != self.dim:
                raise ValueError(f"vector dim {len(uvec)} does not match {self.dim}")
            existing = self._id_to_idx.get(aid)
            if existing is not None:
                self._vectors[existing] = uvec
                self._alive.add(existing)
                continue
            idx = len(self._ids)
            self._ids.append(aid)
            self._id_to_idx[aid] = idx
            self._vectors.append(uvec)
            self._alive.add(idx)
            self._insert_one(idx, rng)
        self._write_sidecar()

    def delete(self, ids: Sequence[str]) -> None:
        for raw_id in ids:
            idx = self._id_to_idx.get(str(raw_id))
            if idx is not None:
                self._alive.discard(idx)
        self._write_sidecar()

    def rebuild(self, ids: Sequence[str], vectors: Sequence[Any]) -> None:
        self._ids = []
        self._id_to_idx = {}
        self._vectors = []
        self._alive = RoaringBitmap()
        self._layers = []
        self._entry = None
        self._max_level = -1
        if ids:
            self.upsert(ids, vectors)
        self._write_sidecar()

    def query(
        self,
        vector: Sequence[float],
        k: int,
        allowed_ids: set[str] | None = None,
        *,
        allowed_bitmap: RoaringBitmap | None = None,
        ef_search: int | None = None,
    ) -> list[tuple[str, float]]:
        k_eff = max(0, int(k))
        if k_eff == 0 or self._entry is None or not self._alive:
            return []
        q = self._unit_vec(vector)
        if len(q) != self.dim:
            raise ValueError(f"query dim {len(q)} does not match {self.dim}")

        bmp: RoaringBitmap | None = None
        if allowed_bitmap is not None:
            bmp = allowed_bitmap & self._alive
        elif allowed_ids is not None:
            bmp = RoaringBitmap()
            for aid in allowed_ids:
                idx = self._id_to_idx.get(str(aid))
                if idx is not None and self._alive.contains(idx):
                    bmp.add(idx)
        if bmp is not None and not bmp:
            return []

        ef = max(k_eff, int(ef_search or self.ef_search))
        cur = self._entry
        for lev in range(self._max_level, 0, -1):
            step = self._search_layer(q, cur, lev, 1)
            if step:
                cur = step[0][1]
        hits = self._search_layer(q, cur, 0, ef, allowed=bmp)
        out_map: dict[int, float] = {idx: sim for sim, idx in hits}

        # Anti-collapse guarantee under extreme selectivity: fill from remaining allowed bitmap nodes.
        if bmp is not None and len(out_map) < min(k_eff, len(bmp)):
            for idx in bmp:
                if idx not in out_map:
                    out_map[idx] = self._cos(q, idx)
        ordered = sorted(out_map.items(), key=lambda pair: (-pair[1], self._ids[pair[0]]))
        return [(self._ids[idx], round(float(sim), 6)) for idx, sim in ordered[:k_eff]]

    def _write_sidecar(self) -> None:
        if self.store is not None:
            self.stamp = store_stamp(self.store, self.encoder_name)
        if self._sidecar_path is None:
            return
        try:
            self._sidecar_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "backend": self.name,
                "encoder": self.encoder_name,
                "dim": self.dim,
                "count": len(self._alive),
                "stamp": self.stamp,
            }
            self._sidecar_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        except OSError:
            pass

    def health_check(self) -> dict[str, Any]:
        return {
            "backend": self.name,
            "encoder": self.encoder_name,
            "dim": self.dim,
            "count": len(self._alive),
            "index_file": str(self._sidecar_path) if self._sidecar_path else None,
            "index_bytes": self._sidecar_path.stat().st_size if (self._sidecar_path and self._sidecar_path.is_file()) else None,
            "sidecar": bool(self._sidecar_path and self._sidecar_path.is_file()),
            "stamp": self.stamp,
            "max_level": self._max_level,
        }

    def close(self) -> None:
        return None


_BACKEND_CLASSES = {
    "usearch": USearchHnswBackend,
    "sqlite-vec": SqliteVecBackend,
    "int8-mmap": Int8MmapBackend,
    "binary-int8": BinaryCoarseBackend,
    "filtered-hnsw": FilteredHnswBackend,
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

    ``""`` (auto) keeps the exact in-memory FP32 scan up to :data:`AUTO_EXACT_MAX`
    (measured 14x faster and higher recall than chunked int8 cast on 67k x 1024),
    and above :data:`AUTO_EXACT_MAX` tries optional ANN extras (usearch, then
    sqlite-vec) before falling back to :class:`Int8MmapBackend` (when numpy is
    available) and then the exact scan. ``"flat"`` is the exact scan always.
    Explicit names (``"usearch"``, ``"sqlite-vec"``, ``"int8-mmap"``,
    ``"binary-int8"``) are honoured at any size.
    """
    cleaned = (spec or "").strip().lower()
    if cleaned not in BACKEND_SPECS:
        raise ValueError(
            f'unknown vector_index {spec!r}; expected one of: '
            f'"" (auto), "flat", "usearch", "sqlite-vec", "int8-mmap", "binary-int8"'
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
            order: tuple[str, ...] = (*_AUTO_ORDER, "int8-mmap")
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
        if resolved_home is None and choice not in ("flat", "filtered-hnsw"):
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
