"""Tests for MUVERA Fixed-Dimensional Encoding (design_kb.muvera)."""

from __future__ import annotations

import math
import random
import sys
from collections.abc import Sequence

import pytest

from design_kb.muvera import (
    DERIVED,
    MUVERAConfig,
    MUVERAEncoder,
    encode_doc_fde,
    encode_doc_fdes,
    encode_query_fde,
    encode_query_fdes,
    fde_dim,
    fde_rank,
    fde_score,
)


def _normalize(vec: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vec))
    return [x / norm for x in vec] if norm > 0.0 else vec


def _rand_vec(rng: random.Random, d: int) -> list[float]:
    return _normalize([rng.gauss(0.0, 1.0) for _ in range(d)])


def _add_noise(rng: random.Random, center: list[float], scale: float) -> list[float]:
    return _normalize([c + rng.gauss(0.0, scale) for c in center])


def _exact_maxsim_sum(
    query_vecs: Sequence[Sequence[float]],
    doc_vecs: Sequence[Sequence[float]],
) -> float:
    if not query_vecs or not doc_vecs:
        return 0.0
    total = 0.0
    for q in query_vecs:
        total += max(sum(a * b for a, b in zip(q, d, strict=True)) for d in doc_vecs)
    return total


def _average_ranks(values: Sequence[float]) -> list[float]:
    order = sorted(range(len(values)), key=lambda i: values[i])
    ranks = [0.0] * len(values)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        avg = (i + j) / 2.0 + 1.0
        for k in range(i, j + 1):
            ranks[order[k]] = avg
        i = j + 1
    return ranks


def _spearman_corr(xs: Sequence[float], ys: Sequence[float]) -> float:
    assert len(xs) == len(ys) and len(xs) >= 2
    rx = _average_ranks(xs)
    ry = _average_ranks(ys)
    mx = sum(rx) / len(rx)
    my = sum(ry) / len(ry)
    cov = sum((a - mx) * (b - my) for a, b in zip(rx, ry, strict=True))
    vx = math.sqrt(sum((a - mx) ** 2 for a in rx))
    vy = math.sqrt(sum((b - my) ** 2 for b in ry))
    if vx == 0.0 or vy == 0.0:
        return 0.0
    return cov / (vx * vy)


def test_config_validation_and_derived_flag() -> None:
    assert DERIVED is True
    assert MUVERAEncoder.derived is True

    with pytest.raises(ValueError):
        MUVERAConfig(d=0)
    with pytest.raises(ValueError):
        MUVERAConfig(d=-4)
    with pytest.raises(ValueError):
        MUVERAConfig(d=8, k_sim=0)
    with pytest.raises(ValueError):
        MUVERAConfig(d=8, num_repetitions=0)
    with pytest.raises(ValueError):
        MUVERAConfig(d=8, d_proj=0)
    with pytest.raises(ValueError):
        MUVERAConfig(d=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        MUVERAConfig(d=8, seed=True)  # type: ignore[arg-type]


def test_output_dimensions() -> None:
    rng = random.Random(1)
    tokens = [_rand_vec(rng, 24) for _ in range(5)]

    cfg_full = MUVERAConfig(d=24, k_sim=3, num_repetitions=4, d_proj=None)
    assert fde_dim(cfg_full) == 4 * 8 * 24
    assert len(encode_doc_fde(tokens, cfg_full)) == fde_dim(cfg_full)
    assert len(encode_query_fde(tokens, cfg_full)) == fde_dim(cfg_full)

    cfg_proj = MUVERAConfig(d=24, k_sim=3, num_repetitions=4, d_proj=16)
    assert fde_dim(cfg_proj) == 4 * 8 * 16
    assert len(encode_doc_fde(tokens, cfg_proj)) == fde_dim(cfg_proj)
    assert len(encode_query_fde(tokens, cfg_proj)) == fde_dim(cfg_proj)


def test_deterministic_reproducibility() -> None:
    rng = random.Random(7)
    tokens = [_rand_vec(rng, 16) for _ in range(6)]
    cfg = MUVERAConfig(d=16, k_sim=3, num_repetitions=5, seed=123, d_proj=12)

    enc_a = MUVERAEncoder(cfg)
    enc_b = MUVERAEncoder(cfg)
    assert enc_a.dim == fde_dim(cfg)
    assert enc_a.encode_doc(tokens) == enc_b.encode_doc(tokens)
    assert enc_a.encode_query(tokens) == enc_b.encode_query(tokens)

    cfg_other = MUVERAConfig(d=16, k_sim=3, num_repetitions=5, seed=999, d_proj=12)
    assert encode_doc_fde(tokens, cfg_other) != enc_a.encode_doc(tokens)


def test_empty_input_and_dimension_mismatch() -> None:
    cfg = MUVERAConfig(d=10, k_sim=2, num_repetitions=3, l2_normalize=True)
    expected_len = fde_dim(cfg)

    doc_empty = encode_doc_fde([], cfg)
    q_empty = encode_query_fde([], cfg)
    assert doc_empty == [0.0] * expected_len
    assert q_empty == [0.0] * expected_len
    assert fde_score(q_empty, doc_empty) == 0.0
    assert fde_score(q_empty, doc_empty, normalize=True) == 0.0

    with pytest.raises(ValueError):
        encode_doc_fde([[1.0, 2.0]], cfg)
    with pytest.raises(ValueError):
        encode_query_fde([[1.0] * 10, [1.0] * 9], cfg)
    with pytest.raises(ValueError):
        encode_doc_fde([1.0] * 10, cfg)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        fde_score([1.0, 2.0], [1.0, 2.0, 3.0])
    with pytest.raises(ValueError):
        fde_rank([[1.0] * 10], [[1.0] * 5], cfg)


def test_asymmetric_sum_vs_mean_encoding() -> None:
    vec = [1.0, -0.5, 0.25, 0.75, -1.0, 0.1, 0.3, -0.2]
    # Three identical tokens are guaranteed to collide in the exact same bucket.
    tokens = [vec, vec, vec]
    cfg = MUVERAConfig(
        d=8,
        k_sim=3,
        num_repetitions=4,
        seed=42,
        fill_empty_partitions=False,
        l2_normalize=False,
    )
    q_fde = encode_query_fde(tokens, cfg)
    d_fde = encode_doc_fde(tokens, cfg)

    assert q_fde != d_fde
    # Summed bucket must be exactly 3x the averaged bucket.
    for q_val, d_val in zip(q_fde, d_fde, strict=True):
        assert q_val == pytest.approx(3.0 * d_val, abs=1e-12)


def test_numpy_and_pure_stdlib_parity(monkeypatch: pytest.MonkeyPatch) -> None:
    rng = random.Random(2026)
    q_tokens = [_rand_vec(rng, 20) for _ in range(5)]
    d_tokens = [_rand_vec(rng, 20) for _ in range(7)]
    d_tokens_2 = [_rand_vec(rng, 20) for _ in range(4)]

    configs = [
        MUVERAConfig(d=20, k_sim=3, num_repetitions=4, seed=11, d_proj=None, fill_empty_partitions=True),
        MUVERAConfig(d=20, k_sim=3, num_repetitions=4, seed=17, d_proj=16, fill_empty_partitions=True),
        MUVERAConfig(d=20, k_sim=2, num_repetitions=3, seed=23, d_proj=16, fill_empty_partitions=False, l2_normalize=True),
    ]

    np_results = []
    for cfg in configs:
        enc = MUVERAEncoder(cfg)
        q_fde = enc.encode_query(q_tokens)
        d_fdes = enc.encode_docs([d_tokens, d_tokens_2])
        raw_s = fde_score(q_fde, d_fdes[0], normalize=False)
        cos_s = fde_score(q_fde, d_fdes[0], normalize=True)
        ranked = fde_rank(q_tokens, d_fdes, cfg, top_k=2, normalize=False)
        np_results.append((q_fde, d_fdes, raw_s, cos_s, ranked))

    # Disable numpy dynamically to force pure-stdlib execution path.
    monkeypatch.setitem(sys.modules, "numpy", None)

    for cfg, (q_np, d_np, raw_np, cos_np, rank_np) in zip(configs, np_results, strict=True):
        enc = MUVERAEncoder(cfg)
        q_py = enc.encode_query(q_tokens)
        d_py = enc.encode_docs([d_tokens, d_tokens_2])
        raw_py = fde_score(q_py, d_py[0], normalize=False)
        cos_py = fde_score(q_py, d_py[0], normalize=True)
        rank_py = fde_rank(q_tokens, d_py, cfg, top_k=2, normalize=False)

        assert len(q_py) == len(q_np)
        for a, b in zip(q_py, q_np, strict=True):
            assert abs(a - b) < 1e-5
        for row_py, row_np in zip(d_py, d_np, strict=True):
            for a, b in zip(row_py, row_np, strict=True):
                assert abs(a - b) < 1e-5
        assert abs(raw_py - raw_np) < 1e-5
        assert abs(cos_py - cos_np) < 1e-5
        assert [idx for idx, _ in rank_py] == [idx for idx, _ in rank_np]
        for (_, sp), (_, sn) in zip(rank_py, rank_np, strict=True):
            assert abs(sp - sn) < 1e-5


def test_l2_normalize_and_batch_helpers() -> None:
    rng = random.Random(5)
    docs = [[_rand_vec(rng, 12) for _ in range(4)] for _ in range(3)]
    queries = [[_rand_vec(rng, 12) for _ in range(3)] for _ in range(2)]
    cfg = MUVERAConfig(d=12, k_sim=2, num_repetitions=3, seed=77, l2_normalize=True)

    d_batch = encode_doc_fdes(docs, cfg)
    q_batch = encode_query_fdes(queries, cfg)
    for i, doc in enumerate(docs):
        single = encode_doc_fde(doc, cfg)
        assert d_batch[i] == single
        norm = math.sqrt(sum(v * v for v in single))
        assert norm == pytest.approx(1.0, abs=1e-6)
    for i, q in enumerate(queries):
        single = encode_query_fde(q, cfg)
        assert q_batch[i] == single
        norm = math.sqrt(sum(v * v for v in single))
        assert norm == pytest.approx(1.0, abs=1e-6)

    assert fde_rank(queries[0], d_batch, cfg, top_k=0) == []
    assert fde_rank(queries[0], [], cfg, top_k=5) == []


def test_maxsim_approximation_correlation_and_recall() -> None:
    rng = random.Random(20241128)
    d = 32
    num_queries = 12
    matches_per_query = 5
    num_distractors = 20
    top_k = 5

    # Planted topic cluster centers, one primary cluster per query.
    clusters = [_rand_vec(rng, d) for _ in range(num_queries)]

    queries: list[list[list[float]]] = []
    docs: list[list[list[float]]] = []
    for q_idx in range(num_queries):
        c_main = clusters[q_idx]
        q_vecs = [_add_noise(rng, c_main, 0.08) for _ in range(4)]
        q_vecs.extend(_rand_vec(rng, d) for _ in range(2))
        queries.append(q_vecs)

        for m in range(matches_per_query):
            d_vecs = [_add_noise(rng, c_main, 0.08 + 0.04 * m) for _ in range(3)]
            d_vecs.extend(_rand_vec(rng, d) for _ in range(5))
            docs.append(d_vecs)

    for _ in range(num_distractors):
        docs.append([_rand_vec(rng, d) for _ in range(8)])

    cfg = MUVERAConfig(
        d=d,
        k_sim=3,
        num_repetitions=8,
        seed=42,
        fill_empty_partitions=True,
        l2_normalize=False,
    )
    enc = MUVERAEncoder(cfg)
    q_fdes = enc.encode_queries(queries)
    d_fdes = enc.encode_docs(docs)

    all_exact: list[float] = []
    all_approx: list[float] = []
    recall_vs_exact = 0.0
    recall_vs_planted = 0.0

    for q_idx, q_vecs in enumerate(queries):
        exact_scores = [_exact_maxsim_sum(q_vecs, d_vecs) for d_vecs in docs]
        approx_scores = [fde_score(q_fdes[q_idx], df) for df in d_fdes]
        all_exact.extend(exact_scores)
        all_approx.extend(approx_scores)

        exact_top = {
            i for i, _ in sorted(enumerate(exact_scores), key=lambda kv: -kv[1])[:top_k]
        }
        approx_top = {
            i for i, _ in sorted(enumerate(approx_scores), key=lambda kv: -kv[1])[:top_k]
        }
        planted = set(range(q_idx * matches_per_query, (q_idx + 1) * matches_per_query))
        recall_vs_exact += len(exact_top & approx_top) / top_k
        recall_vs_planted += len(planted & approx_top) / top_k

    spearman = _spearman_corr(all_exact, all_approx)
    mean_recall_exact = recall_vs_exact / num_queries
    mean_recall_planted = recall_vs_planted / num_queries
    assert spearman >= 0.70, f"Expected Spearman >= 0.70, got {spearman:.4f}"
    assert mean_recall_exact >= 0.80, (
        f"Expected Recall@5 vs exact >= 0.80, got {mean_recall_exact:.4f}"
    )
    assert mean_recall_planted >= 0.80, (
        f"Expected Recall@5 vs planted >= 0.80, got {mean_recall_planted:.4f}"
    )
