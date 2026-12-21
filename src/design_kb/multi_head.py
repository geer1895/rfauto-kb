"""Multi-head retrieval helpers: learned/lexical sparse weights and ColBERT MaxSim.

All functions keep the core dependency-free: optional ``numpy`` is imported
lazily inside the ColBERT fast path with an exact pure-Python fallback.
"""

from __future__ import annotations

import heapq
import math
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from .store import Store, embed_text
from .textutil import tokenize
from .vectors import DEFAULT_EMBED_KINDS, MAX_EMBED_CHARS


def sparse_dot(q_weights: Mapping[str, float], doc_weights: Mapping[str, float]) -> float:
    """Compute the exact inner product between two sparse token-weight maps."""
    if not q_weights or not doc_weights:
        return 0.0
    if len(q_weights) <= len(doc_weights):
        small, large = q_weights, doc_weights
    else:
        small, large = doc_weights, q_weights
    total = 0.0
    for tok, weight in small.items():
        other = large.get(tok)
        if other is not None:
            total += float(weight) * float(other)
    return total


def _fallback_sparse_weights(text: str, *, top_k: int = 128) -> dict[str, float]:
    """Deterministic L2-normalized pure-Python TF token weights."""
    tokens = [tok.lower() for tok in tokenize((text or "")[:MAX_EMBED_CHARS]) if len(tok) >= 2]
    if not tokens:
        return {}
    counts = Counter(tokens)
    norm = math.sqrt(sum(c * c for c in counts.values()))
    if norm <= 0.0:
        return {}
    items = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:top_k]
    return {tok: round(cnt / norm, 6) for tok, cnt in items}


def _supports_native_sparse(encoder: Any) -> bool:
    return bool(
        encoder is not None
        and getattr(encoder, "supports_sparse", False)
        and callable(getattr(encoder, "encode_multi_head", None))
    )


def _supports_native_colbert(encoder: Any) -> bool:
    return bool(
        encoder is not None
        and getattr(encoder, "supports_colbert", False)
        and callable(getattr(encoder, "encode_multi_head", None))
    )


def embed_sparse(
    store: Store,
    encoder: Any,
    kinds: Sequence[str] | None = None,
    *,
    limit: int | None = None,
    batch_size: int = 16,
) -> dict[str, int]:
    """Populate ``asset_sparse_vectors`` using native ONNX sparse weights or TF fallback."""
    target_kinds = tuple(kinds) if kinds is not None else DEFAULT_EMBED_KINDS
    if not target_kinds:
        return {"encoded": 0, "native": 0, "fallback": 0, "skipped": 0}
    marks = ", ".join("?" * len(target_kinds))
    params: list[Any] = [*target_kinds, encoder.name]
    sql = (
        f"SELECT a.asset_id, a.title, a.text FROM assets a "
        f"WHERE a.kind IN ({marks}) AND a.text != '' "
        "AND NOT EXISTS ("
        "  SELECT 1 FROM asset_sparse_vectors s "
        "  WHERE s.asset_id = a.asset_id AND s.encoder = ?"
        ") ORDER BY a.created_at DESC"
    )
    if limit is not None:
        if int(limit) <= 0:
            return {"encoded": 0, "native": 0, "fallback": 0, "skipped": 0}
        sql += " LIMIT ?"
        params.append(int(limit))

    pending = [
        (str(row["asset_id"]), embed_text(row["title"] or "", row["text"] or ""))
        for row in store.conn.execute(sql, params).fetchall()
    ]
    if not pending:
        return {"encoded": 0, "native": 0, "fallback": 0, "skipped": 0}

    use_native = _supports_native_sparse(encoder)
    step = max(1, int(batch_size))
    encoded_count = 0
    native_count = 0
    fallback_count = 0
    skipped_count = 0

    for start in range(0, len(pending), step):
        chunk = pending[start : start + step]
        if use_native:
            out = encoder.encode_multi_head(
                [text for _aid, text in chunk],
                return_sparse=True,
                return_colbert=False,
            )
            weight_rows = out.get("sparse")
            if weight_rows is None or len(weight_rows) != len(chunk):
                weight_rows = [_fallback_sparse_weights(text) for _aid, text in chunk]
                row_native = False
            else:
                row_native = True
        else:
            weight_rows = [_fallback_sparse_weights(text) for _aid, text in chunk]
            row_native = False

        for (aid, _text), weights in zip(chunk, weight_rows, strict=True):
            if not weights:
                skipped_count += 1
                continue
            store.upsert_sparse_vector(aid, encoder.name, dict(weights))
            encoded_count += 1
            if row_native:
                native_count += 1
            else:
                fallback_count += 1
        store.commit()

    return {
        "encoded": encoded_count,
        "native": native_count,
        "fallback": fallback_count,
        "skipped": skipped_count,
    }


class _RevStr:
    """Reverse-ordered string wrapper for deterministic min-heap tie-breaking."""

    __slots__ = ("val",)

    def __init__(self, val: str) -> None:
        self.val = val

    def __lt__(self, other: _RevStr) -> bool:
        return self.val > other.val

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _RevStr) and self.val == other.val


class SparseInvertedIndex:
    """Pure-stdlib inverted index over sparse token-weight maps with exact MaxScore/WAND search.

    Each token's posting list is stored sorted by descending document weight (ties broken
    by ascending ``doc_id``) together with ``max_weight[token]`` upper bounds. Search uses
    exact upper-bound early termination (Turtle & Flood / Broder et al. style MaxScore) so
    returned top-k results match brute-force ``sparse_dot`` with deterministic
    ``(-score, doc_id)`` ordering.
    """

    def __init__(self) -> None:
        self._docs: dict[str, dict[str, float]] = {}
        self._postings: dict[str, list[tuple[str, float]]] = {}
        self._max_weight: dict[str, float] = {}
        self._has_negative_weights = False
        self._dirty = False
        self.last_stats: dict[str, Any] = {
            "docs_total": 0,
            "terms_matched": 0,
            "postings_scanned": 0,
            "docs_scored": 0,
            "early_terminated": False,
        }

    def __len__(self) -> int:
        return len(self._docs)

    @property
    def max_weight(self) -> dict[str, float]:
        """Per-token maximum document weight upper bound (built lazily if dirty)."""
        self._ensure_built()
        return self._max_weight

    @classmethod
    def from_vectors(
        cls, rows: Iterable[tuple[str, Mapping[str, float]]]
    ) -> SparseInvertedIndex:
        """Build an index from an iterable of ``(doc_id, weights)`` pairs."""
        idx = cls()
        for doc_id, weights in rows:
            idx.add(doc_id, weights)
        idx._ensure_built()
        return idx

    def add(self, doc_id: str, weights: Mapping[str, float]) -> None:
        """Insert or replace a document's sparse token weights."""
        cleaned: dict[str, float] = {}
        for tok, w in weights.items():
            fv = float(w)
            if fv != 0.0 and math.isfinite(fv):
                cleaned[str(tok)] = fv
        self._docs[str(doc_id)] = cleaned
        self._dirty = True

    def _ensure_built(self) -> None:
        if not self._dirty:
            return
        postings: dict[str, list[tuple[str, float]]] = {}
        has_neg = False
        for doc_id, weights in self._docs.items():
            for tok, w in weights.items():
                if w < 0.0:
                    has_neg = True
                    continue
                if w > 0.0:
                    postings.setdefault(tok, []).append((doc_id, w))
        max_weight: dict[str, float] = {}
        for tok, plist in postings.items():
            plist.sort(key=lambda item: (-item[1], item[0]))
            max_weight[tok] = plist[0][1]
        self._postings = postings
        self._max_weight = max_weight
        self._has_negative_weights = has_neg
        self._dirty = False

    def _search_brute_force(
        self,
        q_clean: dict[str, float],
        *,
        top_k: int,
        allowed_ids: set[str] | None,
        terms_matched: int,
    ) -> list[tuple[str, float]]:
        docs_scored = 0
        postings_scanned = 0
        scored: list[tuple[str, float]] = []
        for doc_id, doc_weights in self._docs.items():
            if allowed_ids is not None and doc_id not in allowed_ids:
                continue
            docs_scored += 1
            score = sparse_dot(q_clean, doc_weights)
            if len(q_clean) <= len(doc_weights):
                for tok in q_clean:
                    if tok in doc_weights:
                        postings_scanned += 1
            else:
                for tok in doc_weights:
                    if tok in q_clean:
                        postings_scanned += 1
            if score > 0.0:
                scored.append((doc_id, score))
        scored.sort(key=lambda item: (-item[1], item[0]))
        self.last_stats = {
            "docs_total": len(self._docs),
            "terms_matched": terms_matched,
            "postings_scanned": postings_scanned,
            "docs_scored": docs_scored,
            "early_terminated": False,
        }
        return scored[:top_k]

    def search(
        self,
        q_weights: Mapping[str, float],
        *,
        top_k: int = 20,
        allowed_ids: set[str] | None = None,
        wand_exact: bool = True,
    ) -> list[tuple[str, float]]:
        """Return exact top-k ``(doc_id, score)`` hits with ``score > 0.0``."""
        self._ensure_built()
        k = int(top_k)
        docs_total = len(self._docs)
        if not q_weights or k <= 0 or docs_total == 0:
            self.last_stats = {
                "docs_total": docs_total,
                "terms_matched": 0,
                "postings_scanned": 0,
                "docs_scored": 0,
                "early_terminated": False,
            }
            return []
        if allowed_ids is not None and len(allowed_ids) == 0:
            self.last_stats = {
                "docs_total": docs_total,
                "terms_matched": 0,
                "postings_scanned": 0,
                "docs_scored": 0,
                "early_terminated": False,
            }
            return []

        q_clean: dict[str, float] = {}
        for tok, w in q_weights.items():
            fv = float(w)
            if fv != 0.0 and math.isfinite(fv):
                q_clean[str(tok)] = fv
        if not q_clean:
            self.last_stats = {
                "docs_total": docs_total,
                "terms_matched": 0,
                "postings_scanned": 0,
                "docs_scored": 0,
                "early_terminated": False,
            }
            return []

        # Exact fallback when any query or document weight is negative (upper bounds assume >= 0).
        has_neg_query = any(w < 0.0 for w in q_clean.values())
        if has_neg_query or self._has_negative_weights:
            matched = sum(1 for tok in q_clean if tok in self._postings)
            return self._search_brute_force(
                q_clean,
                top_k=k,
                allowed_ids=allowed_ids,
                terms_matched=matched,
            )

        active: list[tuple[float, float, str, list[tuple[str, float]]]] = []
        for tok, qw in q_clean.items():
            plist = self._postings.get(tok)
            if not plist:
                continue
            active.append((qw * self._max_weight[tok], qw, tok, plist))

        terms_matched = len(active)
        if not active:
            self.last_stats = {
                "docs_total": docs_total,
                "terms_matched": 0,
                "postings_scanned": 0,
                "docs_scored": 0,
                "early_terminated": False,
            }
            return []

        if not wand_exact:
            acc_full: dict[str, float] = {}
            postings_scanned = 0
            for _ub, qw, _tok, plist in active:
                for doc_id, dw in plist:
                    postings_scanned += 1
                    if allowed_ids is not None and doc_id not in allowed_ids:
                        continue
                    acc_full[doc_id] = acc_full.get(doc_id, 0.0) + qw * dw
            scored = [(doc_id, s) for doc_id, s in acc_full.items() if s > 0.0]
            scored.sort(key=lambda item: (-item[1], item[0]))
            self.last_stats = {
                "docs_total": docs_total,
                "terms_matched": terms_matched,
                "postings_scanned": postings_scanned,
                "docs_scored": len(acc_full),
                "early_terminated": False,
            }
            return scored[:k]

        # Order active terms by max possible contribution (qw * max_weight) descending.
        active.sort(key=lambda item: (-item[0], item[2]))
        m = len(active)
        suffix_ub = [0.0] * (m + 1)
        for i in range(m - 1, -1, -1):
            suffix_ub[i] = suffix_ub[i + 1] + active[i][0]
        eps = 1e-12 * max(1.0, suffix_ub[0])

        acc: dict[str, float] = {}
        heap: list[tuple[float, _RevStr]] = []
        heap_best: dict[str, float] = {}
        scored_docs: set[str] = set()
        postings_scanned = 0
        early_terminated = False

        def _pop_stale() -> None:
            while heap and heap_best.get(heap[0][1].val) != heap[0][0]:
                heapq.heappop(heap)

        def _threshold() -> float:
            if len(heap_best) < k:
                return 0.0
            _pop_stale()
            return heap[0][0] if heap else 0.0

        def _update_heap(doc_id: str, score: float) -> None:
            if score <= 0.0:
                return
            if doc_id in heap_best:
                if score > heap_best[doc_id]:
                    heap_best[doc_id] = score
                    heapq.heappush(heap, (score, _RevStr(doc_id)))
                return
            key = (score, _RevStr(doc_id))
            if len(heap_best) < k:
                heap_best[doc_id] = score
                heapq.heappush(heap, key)
                return
            _pop_stale()
            if heap and key > heap[0]:
                _old_s, old_d = heapq.heappop(heap)
                del heap_best[old_d.val]
                heap_best[doc_id] = score
                heapq.heappush(heap, key)

        completion_start = m
        for i in range(m):
            theta = _threshold()
            rem_ub_from_i = suffix_ub[i]
            # Once the heap is full and all remaining terms combined cannot beat theta,
            # no unseen document can ever enter the top-k.
            if len(heap_best) == k and rem_ub_from_i < theta - eps:
                completion_start = i
                early_terminated = True
                break

            _ub, qw, tok, plist = active[i]
            rem_after_i = suffix_ub[i + 1]
            can_add_new = True
            stopped_at = len(plist)
            for pos, (doc_id, dw) in enumerate(plist):
                postings_scanned += 1
                if allowed_ids is not None and doc_id not in allowed_ids:
                    continue
                if i == 0:
                    if len(heap_best) == k and qw * dw + rem_after_i < theta - eps:
                        early_terminated = True
                        stopped_at = pos
                        break
                    new_s = qw * dw
                    acc[doc_id] = new_s
                    scored_docs.add(doc_id)
                    _update_heap(doc_id, new_s)
                    theta = _threshold()
                    continue

                if doc_id in acc:
                    new_s = acc[doc_id] + qw * dw
                    acc[doc_id] = new_s
                    scored_docs.add(doc_id)
                    _update_heap(doc_id, new_s)
                    theta = _threshold()
                    continue

                if len(heap_best) == k and qw * dw + rem_after_i < theta - eps:
                    can_add_new = False
                    early_terminated = True
                    stopped_at = pos
                    break
                new_s = qw * dw
                acc[doc_id] = new_s
                scored_docs.add(doc_id)
                _update_heap(doc_id, new_s)
                theta = _threshold()

            # When term i > 0 stops accepting new docs early, finish already-seen candidates.
            if not can_add_new and i > 0:
                visited = {d for d, _w in plist[:stopped_at]}
                for doc_id, partial in acc.items():
                    if doc_id in visited:
                        continue
                    theta = _threshold()
                    if len(heap_best) == k and partial + rem_ub_from_i < theta - eps:
                        continue
                    w = self._docs[doc_id].get(tok)
                    if w is not None and w > 0.0:
                        new_s = partial + qw * w
                        acc[doc_id] = new_s
                        _update_heap(doc_id, new_s)

        # Non-essential completion phase: only score surviving candidates already in acc.
        if completion_start < m:
            rem_terms = active[completion_start:]
            rem_suffix = suffix_ub[completion_start:]
            for doc_id, partial in acc.items():
                theta = _threshold()
                if len(heap_best) == k and partial + rem_suffix[0] < theta - eps:
                    continue
                doc_w = self._docs[doc_id]
                score = partial
                for off, (_ub, qw, tok, _plist) in enumerate(rem_terms):
                    w = doc_w.get(tok)
                    if w is not None and w > 0.0:
                        score += qw * w
                    if len(heap_best) == k and score + rem_suffix[off + 1] < theta - eps:
                        break
                else:
                    if score > 0.0:
                        _update_heap(doc_id, score)

        final = [(doc_id, score) for doc_id, score in heap_best.items() if score > 0.0]
        final.sort(key=lambda item: (-item[1], item[0]))
        self.last_stats = {
            "docs_total": docs_total,
            "terms_matched": terms_matched,
            "postings_scanned": postings_scanned,
            "docs_scored": len(scored_docs),
            "early_terminated": early_terminated,
        }
        return final[:k]


def sparse_rank(
    store: Store,
    encoder: Any,
    query_text: str,
    *,
    k: int = 50,
    allowed_ids: set[str] | None = None,
    index: SparseInvertedIndex | None = None,
) -> list[tuple[str, float]]:
    """Rank stored sparse vectors against ``query_text`` using exact sparse dot product."""
    if not (query_text or "").strip() or int(k) <= 0:
        return []
    if allowed_ids is not None and len(allowed_ids) == 0:
        return []

    if _supports_native_sparse(encoder):
        out = encoder.encode_multi_head(
            [query_text],
            return_sparse=True,
            return_colbert=False,
        )
        sparse_list = out.get("sparse") or []
        q_weights = sparse_list[0] if sparse_list else _fallback_sparse_weights(query_text)
    else:
        q_weights = _fallback_sparse_weights(query_text)
    if not q_weights:
        return []

    if index is not None:
        results = index.search(q_weights, top_k=int(k), allowed_ids=allowed_ids)
        return [(asset_id, round(score, 6)) for asset_id, score in results]

    id_filter = list(allowed_ids) if allowed_ids is not None else None
    rows = store.sparse_vectors(encoder.name, asset_ids=id_filter)
    if not rows:
        return []

    if len(rows) >= 200:
        idx = SparseInvertedIndex.from_vectors(rows)
        results = idx.search(q_weights, top_k=int(k), allowed_ids=allowed_ids)
        return [(asset_id, round(score, 6)) for asset_id, score in results]

    scored: list[tuple[str, float]] = []
    for asset_id, doc_weights in rows:
        score = sparse_dot(q_weights, doc_weights)
        if score > 0.0:
            scored.append((asset_id, score))
    scored.sort(key=lambda item: (-item[1], item[0]))
    return [(asset_id, round(score, 6)) for asset_id, score in scored[: int(k)]]


def colbert_maxsim(
    query_vecs: Sequence[Sequence[float]],
    doc_vecs: Sequence[Sequence[float]],
) -> float:
    """Compute exact ColBERT late-interaction ``mean_i max_j (q_i · d_j)``."""
    if not query_vecs or not doc_vecs:
        return 0.0
    try:
        import numpy as np
    except ImportError:
        np = None  # type: ignore[assignment]
    if np is not None:
        q_mat = np.asarray(query_vecs, dtype=np.float32)
        d_mat = np.asarray(doc_vecs, dtype=np.float32)
        if q_mat.ndim != 2 or d_mat.ndim != 2 or q_mat.shape[0] == 0 or d_mat.shape[0] == 0:
            return 0.0
        if q_mat.shape[1] != d_mat.shape[1]:
            raise ValueError(
                f"ColBERT vector dimension mismatch: query dim {q_mat.shape[1]} != doc dim {d_mat.shape[1]}"
            )
        sim = q_mat @ d_mat.T
        return float(np.mean(np.max(sim, axis=1)))

    total = 0.0
    for qv in query_vecs:
        best = max(
            sum(float(a) * float(b) for a, b in zip(qv, dv, strict=True))
            for dv in doc_vecs
        )
        total += best
    return total / len(query_vecs)


def colbert_rerank(
    encoder: Any,
    query_text: str,
    passages: Sequence[str],
    *,
    max_length: int = 512,
) -> list[float]:
    """Score passages by ColBERT MaxSim normalized to ``[0, 1]`` with dense cosine fallback."""
    if not passages:
        return []
    if not (query_text or "").strip():
        return [0.0] * len(passages)

    if _supports_native_colbert(encoder):
        q_out = encoder.encode_multi_head(
            [query_text],
            return_sparse=False,
            return_colbert=True,
            max_length=max_length,
        )
        d_out = encoder.encode_multi_head(
            list(passages),
            return_sparse=False,
            return_colbert=True,
            max_length=max_length,
        )
        q_colbert = q_out.get("colbert") or []
        d_colbert = d_out.get("colbert") or []
        if q_colbert and len(d_colbert) == len(passages):
            q_vecs = q_colbert[0]
            scores: list[float] = []
            for d_vecs in d_colbert:
                raw = colbert_maxsim(q_vecs, d_vecs)
                scores.append(max(0.0, min(1.0, (raw + 1.0) / 2.0)))
            return scores

    # Clean fallback when encoder lacks a colbert_vecs head.
    encode_q = getattr(encoder, "encode_queries", None) or getattr(encoder, "encode", None)
    encode_p = getattr(encoder, "encode_passages", None) or getattr(encoder, "encode", None)
    if callable(encode_q) and callable(encode_p):
        q_vec = encode_q([query_text])[0]
        p_vecs = encode_p(list(passages))
        scores = []
        for pv in p_vecs:
            dot = sum(float(a) * float(b) for a, b in zip(q_vec, pv, strict=True))
            scores.append(max(0.0, min(1.0, (dot + 1.0) / 2.0)))
        return scores
    return [0.0] * len(passages)


def muvera_encode_passages(
    encoder: Any,
    passages: Sequence[str],
    *,
    config: Any = None,
    max_length: int = 512,
) -> dict[str, Any]:
    """Encode passages to fixed-dimensional MUVERA FDEs from native ColBERT token matrices.

    Imports ``design_kb.muvera`` lazily to keep the core dependency graph decoupled.
    Returns a structured ``{"available": False, ...}`` dict when the encoder lacks a
    native ColBERT head.
    """
    if not _supports_native_colbert(encoder):
        return {
            "available": False,
            "reason": "encoder_missing_colbert_head",
            "fdes": [],
            "derived": True,
            "not_a_solver_result": True,
        }
    if not passages:
        from . import muvera

        dim = muvera.fde_dim(config) if config is not None else 0
        return {
            "available": True,
            "reason": None,
            "fdes": [],
            "dim": dim,
            "derived": True,
            "not_a_solver_result": True,
        }

    out = encoder.encode_multi_head(
        list(passages),
        return_sparse=False,
        return_colbert=True,
        max_length=max_length,
    )
    colbert_rows = out.get("colbert") or []
    if len(colbert_rows) != len(passages):
        return {
            "available": False,
            "reason": "colbert_output_mismatch",
            "fdes": [],
            "derived": True,
            "not_a_solver_result": True,
        }

    from . import muvera

    if config is None:
        inferred_dim = 0
        for mat in colbert_rows:
            if len(mat) > 0 and len(mat[0]) > 0:
                inferred_dim = len(mat[0])
                break
        if inferred_dim <= 0:
            return {
                "available": False,
                "reason": "empty_colbert_embeddings",
                "fdes": [],
                "derived": True,
                "not_a_solver_result": True,
            }
        cfg = muvera.MUVERAConfig(d=inferred_dim)
    else:
        cfg = config

    fde_encoder = muvera.MUVERAEncoder(cfg)
    fdes = fde_encoder.encode_docs(colbert_rows)
    return {
        "available": True,
        "reason": None,
        "fdes": fdes,
        "dim": fde_encoder.dim,
        "derived": True,
        "not_a_solver_result": True,
    }
