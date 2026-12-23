"""MUVERA Fixed-Dimensional Encoding (FDE) for approximate ColBERT MaxSim retrieval.

Implements the asymmetric SimHash partitioning scheme from:
    Dhulipala et al., "MUVERA: Multi-Vector Retrieval via Fixed Dimensional Encodings",
    NeurIPS 2024.

Given token-level embeddings ``Q = {q_i}`` and ``D = {d_j}`` of dimension ``d``,
``encode_query_fde`` (bucket **sum**) and ``encode_doc_fde`` (bucket **centroid**,
optionally filling empty partitions with the closest token vector) produce fixed-size
vectors of length ``num_repetitions * (2 ** k_sim) * (d_proj or d)``.

Note on provenance (``derived=True``): FDE vectors are derived approximations.
The raw inner product ``dot(fde_q, fde_d)`` approximates the ColBERT sum score
``MaxSim(Q, D) = sum_i max_j (q_i · d_j)``; it does not replace exact reranking
when exact scores are required.

Core implementation uses only the Python standard library; optional ``numpy`` is
imported lazily for vectorized encoding and scoring.
"""

from __future__ import annotations

import math
import random
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

DERIVED = True


def _get_numpy() -> Any:
    try:
        import numpy as np
    except ImportError:
        return None
    return np


def _is_valid_pos_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


@dataclass(frozen=True)
class MUVERAConfig:
    """Configuration for deterministic MUVERA Fixed-Dimensional Encoding.

    Attributes:
        d: Input token vector dimension.
        k_sim: Number of SimHash hyperplanes per repetition (``2**k_sim`` partitions).
        num_repetitions: Number of independent SimHash repetitions concatenated.
        seed: Deterministic seed controlling Gaussian SimHash and optional Rademacher
            projection matrices.
        d_proj: Optional Johnson-Lindenstrauss Rademacher projection dimension applied
            to each partition vector. ``None`` keeps the original dimension ``d``.
        fill_empty_partitions: If ``True``, empty document partitions are filled with
            the document token whose projected values best align with that partition's
            SimHash sign vector (per the MUVERA algorithm).
        l2_normalize: If ``True``, L2-normalize output FDE vectors. Defaults to
            ``False`` so the raw asymmetric dot product directly approximates
            ``sum_i max_j (q_i · d_j)``.
    """

    d: int
    k_sim: int = 3
    num_repetitions: int = 4
    seed: int = 42
    d_proj: int | None = None
    fill_empty_partitions: bool = True
    l2_normalize: bool = False

    def __post_init__(self) -> None:
        if not _is_valid_pos_int(self.d):
            raise ValueError(f"d must be a positive integer, got {self.d!r}")
        if not _is_valid_pos_int(self.k_sim):
            raise ValueError(f"k_sim must be a positive integer, got {self.k_sim!r}")
        if not _is_valid_pos_int(self.num_repetitions):
            raise ValueError(
                f"num_repetitions must be a positive integer, got {self.num_repetitions!r}"
            )
        if not isinstance(self.seed, int) or isinstance(self.seed, bool):
            raise ValueError(f"seed must be an integer, got {self.seed!r}")
        if self.d_proj is not None and not _is_valid_pos_int(self.d_proj):
            raise ValueError(f"d_proj must be a positive integer or None, got {self.d_proj!r}")


def fde_dim(config: MUVERAConfig) -> int:
    """Return the exact output dimensionality of an FDE vector for ``config``."""
    part_dim = config.d_proj if config.d_proj is not None else config.d
    return config.num_repetitions * (1 << config.k_sim) * part_dim


def _build_planes(config: MUVERAConfig) -> tuple[tuple[tuple[float, ...], ...], ...]:
    rng = random.Random(config.seed)
    planes: list[tuple[tuple[float, ...], ...]] = []
    for _ in range(config.num_repetitions):
        rep_planes = tuple(
            tuple(rng.gauss(0.0, 1.0) for _ in range(config.d)) for _ in range(config.k_sim)
        )
        planes.append(rep_planes)
    return tuple(planes)


def _build_proj(config: MUVERAConfig) -> tuple[tuple[float, ...], ...] | None:
    if config.d_proj is None:
        return None
    # Derive an independent stream so _proj does not disturb _planes across configs.
    rng = random.Random(config.seed ^ 0x9E3779B9)
    scale = 1.0 / math.sqrt(config.d_proj)
    choices = (-scale, scale)
    return tuple(
        tuple(rng.choice(choices) for _ in range(config.d)) for _ in range(config.d_proj)
    )


def _validate_tokens_py(token_vecs: Sequence[Sequence[float]], expected_d: int) -> list[list[float]]:
    if len(token_vecs) == 0:
        return []
    rows: list[list[float]] = []
    for idx, vec in enumerate(token_vecs):
        if isinstance(vec, (int, float, str, bytes)):
            raise ValueError(f"Expected 2D sequence of token vectors; element {idx} is scalar")
        if len(vec) != expected_d:
            raise ValueError(
                f"Token vector dimension mismatch at index {idx}: "
                f"expected {expected_d}, got {len(vec)}"
            )
        rows.append([float(x) for x in vec])
    return rows


def _l2_normalize_py(vec: list[float]) -> list[float]:
    norm_sq = sum(v * v for v in vec)
    if norm_sq <= 0.0:
        return vec
    inv_norm = 1.0 / math.sqrt(norm_sq)
    return [v * inv_norm for v in vec]


def _l2_normalize_np(vec: Any, np: Any) -> Any:
    norm = float(np.linalg.norm(vec))
    if norm <= 0.0:
        return vec
    return vec / norm


class MUVERAEncoder:
    """Reusable MUVERA FDE encoder that caches deterministic projection matrices.

    All encoded vectors are derived approximations of ColBERT multi-vector embeddings
    (``derived = True``).
    """

    derived: bool = DERIVED

    def __init__(self, config: MUVERAConfig) -> None:
        self.config = config
        self._num_buckets = 1 << config.k_sim
        self._scale = 1.0 / math.sqrt(config.num_repetitions)
        self._planes = _build_planes(config)
        self._proj = _build_proj(config)
        self._dim = fde_dim(config)
        self._sign_table = tuple(
            tuple(1.0 if (b >> m) & 1 else -1.0 for m in range(config.k_sim))
            for b in range(self._num_buckets)
        )
        # Lazy NumPy cache; populated only when numpy is importable.
        self._np_cache: tuple[Any, Any, Any, Any, Any] | None = None

    @property
    def dim(self) -> int:
        """Output FDE vector dimension."""
        return self._dim

    def _get_np_arrays(self, np: Any) -> tuple[Any, Any, Any, Any]:
        if self._np_cache is None or self._np_cache[0] is not np:
            np_planes = np.asarray(self._planes, dtype=np.float64)
            np_proj = (
                np.asarray(self._proj, dtype=np.float64) if self._proj is not None else None
            )
            np_bit_weights = np.asarray(
                [1 << m for m in range(self.config.k_sim)], dtype=np.int64
            )
            np_signs = np.asarray(self._sign_table, dtype=np.float64)
            self._np_cache = (np, np_planes, np_proj, np_bit_weights, np_signs)
        return self._np_cache[1], self._np_cache[2], self._np_cache[3], self._np_cache[4]

    def _encode_numpy(
        self, token_vecs: Sequence[Sequence[float]], *, is_query: bool, np: Any
    ) -> list[float]:
        mat = np.asarray(token_vecs, dtype=np.float64)
        if mat.ndim == 1 and mat.size == 0:
            return [0.0] * self._dim
        if mat.ndim != 2:
            raise ValueError(
                f"Expected 2D array/sequence of token vectors, got shape {mat.shape}"
            )
        if mat.shape[0] == 0:
            return [0.0] * self._dim
        if mat.shape[1] != self.config.d:
            raise ValueError(
                f"Token vector dimension mismatch: expected {self.config.d}, got {mat.shape[1]}"
            )

        np_planes, np_proj, np_bit_weights, np_signs = self._get_np_arrays(np)
        num_buckets = self._num_buckets
        part_dim = self.config.d_proj if self.config.d_proj is not None else self.config.d
        out_blocks: list[Any] = []

        for r in range(self.config.num_repetitions):
            proj_k = mat @ np_planes[r].T  # (L, k_sim)
            buckets = (proj_k > 0.0).astype(np.int64) @ np_bit_weights  # (L,)

            rep_mat = np.zeros((num_buckets, self.config.d), dtype=np.float64)
            np.add.at(rep_mat, buckets, mat)

            if not is_query:
                counts = np.bincount(buckets, minlength=num_buckets)
                non_empty = counts > 0
                rep_mat[non_empty] /= counts[non_empty, None]

                if self.config.fill_empty_partitions:
                    empty_idx = np.flatnonzero(~non_empty)
                    if empty_idx.size > 0:
                        align = proj_k @ np_signs[empty_idx].T  # (L, n_empty)
                        best_tok = np.argmax(align, axis=0)
                        rep_mat[empty_idx] = mat[best_tok]

            if np_proj is not None:
                rep_mat = rep_mat @ np_proj.T  # (num_buckets, d_proj)

            out_blocks.append(rep_mat.reshape(num_buckets * part_dim))

        full = np.concatenate(out_blocks) * self._scale
        if self.config.l2_normalize:
            full = _l2_normalize_np(full, np)
        return full.tolist()

    def _encode_python(
        self, token_vecs: Sequence[Sequence[float]], *, is_query: bool
    ) -> list[float]:
        rows = _validate_tokens_py(token_vecs, self.config.d)
        if not rows:
            return [0.0] * self._dim

        d = self.config.d
        k_sim = self.config.k_sim
        num_buckets = self._num_buckets
        scale = self._scale
        proj_mat = self._proj
        out: list[float] = []

        for r in range(self.config.num_repetitions):
            planes_r = self._planes[r]
            proj_k_rows: list[list[float]] = []
            buckets: list[int] = []
            sums = [[0.0] * d for _ in range(num_buckets)]
            counts = [0] * num_buckets

            for vec in rows:
                pk = [sum(p * x for p, x in zip(plane, vec, strict=True)) for plane in planes_r]
                b = 0
                for m, val in enumerate(pk):
                    if val > 0.0:
                        b |= 1 << m
                proj_k_rows.append(pk)
                buckets.append(b)
                counts[b] += 1
                acc = sums[b]
                for idx in range(d):
                    acc[idx] += vec[idx]

            if not is_query:
                for b in range(num_buckets):
                    cnt = counts[b]
                    if cnt > 0:
                        inv_cnt = 1.0 / cnt
                        acc = sums[b]
                        for idx in range(d):
                            acc[idx] *= inv_cnt
                    elif self.config.fill_empty_partitions:
                        signs = self._sign_table[b]
                        best_j = 0
                        best_score = -math.inf
                        for j, pk in enumerate(proj_k_rows):
                            score = 0.0
                            for m in range(k_sim):
                                score += pk[m] * signs[m]
                            if score > best_score:
                                best_score = score
                                best_j = j
                        sums[b] = list(rows[best_j])

            if proj_mat is not None:
                for b in range(num_buckets):
                    acc = sums[b]
                    for p_row in proj_mat:
                        out.append(
                            sum(p * v for p, v in zip(p_row, acc, strict=True)) * scale
                        )
            else:
                for b in range(num_buckets):
                    out.extend(v * scale for v in sums[b])

        if self.config.l2_normalize:
            return _l2_normalize_py(out)
        return out

    def encode_doc(self, token_vecs: Sequence[Sequence[float]]) -> list[float]:
        """Encode document token embeddings into a fixed-dimensional FDE vector."""
        if len(token_vecs) == 0:
            return [0.0] * self._dim
        np = _get_numpy()
        if np is not None:
            return self._encode_numpy(token_vecs, is_query=False, np=np)
        return self._encode_python(token_vecs, is_query=False)

    def encode_query(self, token_vecs: Sequence[Sequence[float]]) -> list[float]:
        """Encode query token embeddings into a fixed-dimensional FDE vector (summed buckets)."""
        if len(token_vecs) == 0:
            return [0.0] * self._dim
        np = _get_numpy()
        if np is not None:
            return self._encode_numpy(token_vecs, is_query=True, np=np)
        return self._encode_python(token_vecs, is_query=True)

    def encode_docs(self, batch: Sequence[Sequence[Sequence[float]]]) -> list[list[float]]:
        """Encode a batch of document token-embedding matrices."""
        return [self.encode_doc(doc_vecs) for doc_vecs in batch]

    def encode_queries(self, batch: Sequence[Sequence[Sequence[float]]]) -> list[list[float]]:
        """Encode a batch of query token-embedding matrices."""
        return [self.encode_query(q_vecs) for q_vecs in batch]


def encode_doc_fde(
    token_vecs: Sequence[Sequence[float]], config: MUVERAConfig
) -> list[float]:
    """Encode a single document's token embeddings using MUVERA FDE."""
    return MUVERAEncoder(config).encode_doc(token_vecs)


def encode_query_fde(
    token_vecs: Sequence[Sequence[float]], config: MUVERAConfig
) -> list[float]:
    """Encode a single query's token embeddings using MUVERA FDE."""
    return MUVERAEncoder(config).encode_query(token_vecs)


def encode_doc_fdes(
    batch: Sequence[Sequence[Sequence[float]]], config: MUVERAConfig
) -> list[list[float]]:
    """Encode a batch of document token embeddings using a shared ``MUVERAEncoder``."""
    return MUVERAEncoder(config).encode_docs(batch)


def encode_query_fdes(
    batch: Sequence[Sequence[Sequence[float]]], config: MUVERAConfig
) -> list[list[float]]:
    """Encode a batch of query token embeddings using a shared ``MUVERAEncoder``."""
    return MUVERAEncoder(config).encode_queries(batch)


def fde_score(
    q_fde: Sequence[float],
    d_fde: Sequence[float],
    normalize: bool = False,
) -> float:
    """Compute the inner product (or cosine similarity when ``normalize=True``) of two FDEs."""
    if len(q_fde) != len(d_fde):
        raise ValueError(
            f"FDE dimension mismatch: query dim {len(q_fde)} != doc dim {len(d_fde)}"
        )
    if len(q_fde) == 0:
        return 0.0

    np = _get_numpy()
    if np is not None:
        q = np.asarray(q_fde, dtype=np.float64)
        d = np.asarray(d_fde, dtype=np.float64)
        if q.ndim != 1 or d.ndim != 1:
            raise ValueError("FDE vectors must be 1D sequences")
        dot = float(np.dot(q, d))
        if not normalize:
            return dot
        qn = float(np.linalg.norm(q))
        dn = float(np.linalg.norm(d))
        if qn <= 0.0 or dn <= 0.0:
            return 0.0
        return dot / (qn * dn)

    dot = sum(float(a) * float(b) for a, b in zip(q_fde, d_fde, strict=True))
    if not normalize:
        return dot
    qn = math.sqrt(sum(float(a) * float(a) for a in q_fde))
    dn = math.sqrt(sum(float(b) * float(b) for b in d_fde))
    if qn <= 0.0 or dn <= 0.0:
        return 0.0
    return dot / (qn * dn)


def fde_rank(
    query_tokens: Sequence[Sequence[float]],
    doc_fdes: Sequence[Sequence[float]],
    config: MUVERAConfig,
    top_k: int = 10,
    *,
    normalize: bool = False,
) -> list[tuple[int, float]]:
    """Rank pre-encoded document FDEs against query token embeddings.

    Returns up to ``top_k`` ``(doc_index, score)`` tuples sorted by descending score
    (ties broken by ascending ``doc_index``).
    """
    if top_k <= 0 or not doc_fdes:
        return []
    q_fde = encode_query_fde(query_tokens, config)
    expected_dim = len(q_fde)

    np = _get_numpy()
    if np is not None:
        d_mat = np.asarray(doc_fdes, dtype=np.float64)
        if d_mat.ndim != 2 or d_mat.shape[1] != expected_dim:
            got = d_mat.shape[1] if d_mat.ndim == 2 else d_mat.shape
            raise ValueError(
                f"Document FDE dimension mismatch: expected {expected_dim}, got {got}"
            )
        q_arr = np.asarray(q_fde, dtype=np.float64)
        dots = d_mat @ q_arr
        if normalize:
            qn = float(np.linalg.norm(q_arr))
            dns = np.linalg.norm(d_mat, axis=1)
            denom = qn * dns
            scores_arr = np.divide(
                dots, denom, out=np.zeros_like(dots, dtype=np.float64), where=denom > 0.0
            )
        else:
            scores_arr = dots
        scored = [(idx, float(scores_arr[idx])) for idx in range(len(doc_fdes))]
    else:
        scored = [
            (idx, fde_score(q_fde, d_fde, normalize=normalize))
            for idx, d_fde in enumerate(doc_fdes)
        ]

    scored.sort(key=lambda item: (-item[1], item[0]))
    return scored[:top_k]


# ---------------------------------------------------------------------------
# Wave W10: MUVERA two-stage FDE + exact ColBERT MaxSim retrieval
# ---------------------------------------------------------------------------


def maxsim_score(
    q_tokens: Sequence[Sequence[float]],
    d_tokens: Sequence[Sequence[float]],
) -> float:
    """Compute exact ColBERT MaxSim score: ``sum_i max_j (q_i . d_j)``."""
    if not q_tokens or not d_tokens:
        return 0.0
    np = _get_numpy()
    if np is not None:
        q = np.asarray(q_tokens, dtype=np.float64)
        d = np.asarray(d_tokens, dtype=np.float64)
        if q.ndim != 2 or d.ndim != 2 or q.shape[1] != d.shape[1]:
            raise ValueError("token matrices must be 2D with matching embedding dimension")
        sim = q @ d.T
        return float(np.sum(np.max(sim, axis=1)))
    total = 0.0
    for qv in q_tokens:
        best = -math.inf
        for dv in d_tokens:
            if len(qv) != len(dv):
                raise ValueError("token embedding dimension mismatch")
            s = sum(float(a) * float(b) for a, b in zip(qv, dv, strict=True))
            if s > best:
                best = s
        if math.isfinite(best):
            total += best
    return total


def slice_waveform_multivectors(
    curve: Sequence[float],
    *,
    window: int = 8,
    stride: int = 4,
) -> list[list[float]]:
    """Slice a 1-D waveform curve into L2-normalized multi-vector patch tokens."""
    vals = [float(v) if math.isfinite(float(v)) else 0.0 for v in curve]
    n = len(vals)
    w = max(1, int(window))
    st = max(1, int(stride))
    if n == 0:
        return []
    tokens: list[list[float]] = []
    pos = 0
    while pos < n:
        chunk = vals[pos : pos + w]
        if len(chunk) < w:
            chunk = chunk + [chunk[-1]] * (w - len(chunk))
        norm = math.sqrt(sum(x * x for x in chunk))
        if norm > 1e-12:
            inv = 1.0 / norm
            tokens.append([x * inv for x in chunk])
        else:
            tokens.append([0.0] * w)
        if pos + w >= n:
            break
        pos += st
    return tokens


class MuveraTwoStageIndex:
    """Two-stage MUVERA retrieval: FDE coarse recall -> exact ColBERT MaxSim rerank.

    Hard-excludes ``nda=True`` documents before Stage 1 scoring and marks every
    returned result ``derived=True``, ``not_a_solver_result=True``, and
    ``is_health_verdict=False``.
    """

    def __init__(self, config: MUVERAConfig) -> None:
        self.config = config
        self._encoder = MUVERAEncoder(config)
        self._doc_ids: list[str] = []
        self._doc_tokens: list[list[list[float]]] = []
        self._doc_fdes: list[list[float]] = []
        self._doc_nda: list[bool] = []
        self._doc_meta: list[dict[str, Any]] = []

    def add(
        self,
        doc_id: str,
        token_vecs: Sequence[Sequence[float]],
        *,
        nda: bool = False,
        meta: dict[str, Any] | None = None,
    ) -> None:
        rows = _validate_tokens_py(token_vecs, self.config.d)
        fde = self._encoder.encode_doc(rows)
        self._doc_ids.append(str(doc_id))
        self._doc_tokens.append(rows)
        self._doc_fdes.append(fde)
        self._doc_nda.append(bool(nda))
        self._doc_meta.append(dict(meta) if isinstance(meta, dict) else {})

    def build(
        self,
        docs: Sequence[tuple[str, Sequence[Sequence[float]]]],
        *,
        nda_ids: set[str] | None = None,
    ) -> MuveraTwoStageIndex:
        self._doc_ids.clear()
        self._doc_tokens.clear()
        self._doc_fdes.clear()
        self._doc_nda.clear()
        self._doc_meta.clear()
        blocked = nda_ids or set()
        for doc_id, toks in docs:
            self.add(str(doc_id), toks, nda=(str(doc_id) in blocked))
        return self

    def search(
        self,
        query_tokens: Sequence[Sequence[float]],
        *,
        top_k: int = 10,
        stage1_k: int = 64,
        normalize_fde: bool = False,
    ) -> dict[str, Any]:
        q_rows = _validate_tokens_py(query_tokens, self.config.d)
        n_total = len(self._doc_ids)
        n_nda = sum(1 for flag in self._doc_nda if flag)
        k_out = max(0, int(top_k))
        if k_out == 0 or not q_rows or n_total == 0:
            return {
                "results": [],
                "n_total": n_total,
                "n_nda_excluded": n_nda,
                "n_stage1_candidates": 0,
                "n_exact_reranked": 0,
                "derived": True,
                "not_a_solver_result": True,
                "is_health_verdict": False,
            }

        allowed_indices = [i for i, is_nda in enumerate(self._doc_nda) if not is_nda]
        if not allowed_indices:
            return {
                "results": [],
                "n_total": n_total,
                "n_nda_excluded": n_nda,
                "n_stage1_candidates": 0,
                "n_exact_reranked": 0,
                "derived": True,
                "not_a_solver_result": True,
                "is_health_verdict": False,
            }

        q_fde = self._encoder.encode_query(q_rows)
        s1_limit = max(k_out, min(len(allowed_indices), int(stage1_k)))

        # Stage 1: fast FDE dot-product recall strictly over non-NDA docs.
        np = _get_numpy()
        if np is not None:
            d_mat = np.asarray([self._doc_fdes[i] for i in allowed_indices], dtype=np.float64)
            q_arr = np.asarray(q_fde, dtype=np.float64)
            dots = d_mat @ q_arr
            if normalize_fde:
                qn = float(np.linalg.norm(q_arr))
                dns = np.linalg.norm(d_mat, axis=1)
                denom = qn * dns
                scores_arr = np.divide(dots, denom, out=np.zeros_like(dots), where=denom > 0.0)
            else:
                scores_arr = dots
            s1_pairs = [
                (float(scores_arr[pos]), allowed_indices[pos])
                for pos in range(len(allowed_indices))
            ]
        else:
            s1_pairs = [
                (fde_score(q_fde, self._doc_fdes[i], normalize=normalize_fde), i)
                for i in allowed_indices
            ]

        s1_pairs.sort(key=lambda pair: (-pair[0], self._doc_ids[pair[1]]))
        shortlist = s1_pairs[:s1_limit]

        # Stage 2: exact ColBERT MaxSim reranking only on Stage-1 shortlist.
        reranked: list[tuple[float, float, int]] = []
        for fde_s, doc_idx in shortlist:
            ms = maxsim_score(q_rows, self._doc_tokens[doc_idx])
            reranked.append((ms, fde_s, doc_idx))
        reranked.sort(key=lambda item: (-item[0], -item[1], self._doc_ids[item[2]]))

        results = [
            {
                "doc_id": self._doc_ids[doc_idx],
                "maxsim_score": round(ms, 6),
                "fde_score": round(fde_s, 6),
                "meta": self._doc_meta[doc_idx],
                "derived": True,
                "not_a_solver_result": True,
                "is_health_verdict": False,
            }
            for ms, fde_s, doc_idx in reranked[:k_out]
        ]
        return {
            "results": results,
            "n_total": n_total,
            "n_nda_excluded": n_nda,
            "n_stage1_candidates": len(allowed_indices),
            "n_exact_reranked": len(shortlist),
            "derived": True,
            "not_a_solver_result": True,
            "is_health_verdict": False,
        }
