"""Multi-head retrieval helpers: learned/lexical sparse weights and ColBERT MaxSim.

All functions keep the core dependency-free: optional ``numpy`` is imported
lazily inside the ColBERT fast path with an exact pure-Python fallback.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Mapping, Sequence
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


def sparse_rank(
    store: Store,
    encoder: Any,
    query_text: str,
    *,
    k: int = 50,
    allowed_ids: set[str] | None = None,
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

    id_filter = list(allowed_ids) if allowed_ids is not None else None
    rows = store.sparse_vectors(encoder.name, asset_ids=id_filter)
    if not rows:
        return []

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
