"""Tests for Wave 32C: SparseInvertedIndex (exact MaxScore/WAND), sparse_rank index, and MUVERA bridge."""

from __future__ import annotations

import math
import random
import subprocess
import sys
from pathlib import Path
from typing import Any

from design_kb.contracts import AssetDraft, FileRecord
from design_kb.multi_head import (
    SparseInvertedIndex,
    embed_sparse,
    muvera_encode_passages,
    sparse_dot,
    sparse_rank,
)
from design_kb.store import Store


def _brute_force_search(
    rows: list[tuple[str, dict[str, float]]],
    q_weights: dict[str, float],
    *,
    top_k: int,
    allowed_ids: set[str] | None = None,
) -> list[tuple[str, float]]:
    if not q_weights or top_k <= 0:
        return []
    if allowed_ids is not None and len(allowed_ids) == 0:
        return []
    scored: list[tuple[str, float]] = []
    for doc_id, doc_w in rows:
        if allowed_ids is not None and doc_id not in allowed_ids:
            continue
        score = sparse_dot(q_weights, doc_w)
        if score > 0.0:
            scored.append((doc_id, score))
    scored.sort(key=lambda item: (-item[1], item[0]))
    return scored[:top_k]


def _assert_rankings_match(
    actual: list[tuple[str, float]],
    expected: list[tuple[str, float]],
    *,
    tol: float = 1e-9,
) -> None:
    assert len(actual) == len(expected), f"len mismatch: {len(actual)} != {len(expected)}"
    for (a_id, a_score), (e_id, e_score) in zip(actual, expected, strict=True):
        assert a_id == e_id, f"doc_id mismatch: actual={actual[:5]} expected={expected[:5]}"
        assert abs(a_score - e_score) <= tol, (
            f"score mismatch for {a_id}: {a_score} vs {e_score} (diff={abs(a_score - e_score)})"
        )


def _make_zipf_corpus(
    n_docs: int = 1000,
    n_vocab: int = 250,
    *,
    seed: int = 20261221,
) -> list[tuple[str, dict[str, float]]]:
    rng = random.Random(seed)
    vocab = [f"tok_{i:03d}" for i in range(n_vocab)]
    # Zipf-like token sampling weights: head tokens appear in many docs.
    tok_probs = [1.0 / ((i + 1) ** 1.15) for i in range(n_vocab)]
    rows: list[tuple[str, dict[str, float]]] = []
    for d in range(n_docs):
        doc_len = rng.randint(6, 22)
        chosen = rng.choices(vocab, weights=tok_probs, k=doc_len)
        weights: dict[str, float] = {}
        for tok in chosen:
            # Skewed positive weights with occasional heavy hitters.
            base = rng.random() ** 3
            val = round(0.02 + base * (10.0 if d < 60 else 2.5), 6)
            weights[tok] = max(weights.get(tok, 0.0), val)
        rows.append((f"doc_{d:04d}", weights))
    return rows


def test_sparse_inverted_index_exact_parity_1000_docs_120_queries() -> None:
    rows = _make_zipf_corpus(n_docs=1000, n_vocab=250, seed=7)
    idx = SparseInvertedIndex.from_vectors(rows)
    assert len(idx) == 1000

    # Verify posting lists are sorted by descending weight, ascending doc_id.
    for tok, plist in idx._postings.items():
        for (d1, w1), (d2, w2) in zip(plist, plist[1:], strict=False):
            assert w1 > w2 or (w1 == w2 and d1 < d2)
        assert idx.max_weight[tok] == plist[0][1]

    rng = random.Random(99)
    all_ids = [doc_id for doc_id, _ in rows]
    vocab = [f"tok_{i:03d}" for i in range(250)]

    for q_idx in range(120):
        q_len = rng.randint(1, 10)
        q_tokens = rng.sample(vocab, k=q_len)
        q_weights = {tok: round(0.05 + rng.random() * 3.0, 6) for tok in q_tokens}
        top_k = rng.choice([1, 3, 5, 10, 20, 50, 2000])
        allowed: set[str] | None = None
        if q_idx % 4 == 0:
            allowed = set(rng.sample(all_ids, k=rng.randint(5, 300)))

        expected = _brute_force_search(rows, q_weights, top_k=top_k, allowed_ids=allowed)
        actual_wand = idx.search(q_weights, top_k=top_k, allowed_ids=allowed, wand_exact=True)
        actual_full = idx.search(q_weights, top_k=top_k, allowed_ids=allowed, wand_exact=False)

        _assert_rankings_match(actual_wand, expected)
        _assert_rankings_match(actual_full, expected)
        assert idx.last_stats["docs_total"] == 1000


def test_sparse_inverted_index_early_termination_on_skewed_corpus() -> None:
    rows: list[tuple[str, dict[str, float]]] = []
    # Top 8 documents have dominant weight on common token "rf_head".
    for i in range(8):
        rows.append((f"hot_{i:02d}", {"rf_head": 20.0 - i * 0.5, "mid": 1.0, "tail": 0.5}))
    # Remaining 992 documents carry tiny weights on "rf_head", "mid", and "tail".
    for i in range(992):
        rows.append((f"cold_{i:04d}", {"rf_head": 0.05, "mid": 0.02, "tail": 0.01}))

    idx = SparseInvertedIndex.from_vectors(rows)
    q = {"rf_head": 1.5, "mid": 0.4, "tail": 0.2}

    wand_hits = idx.search(q, top_k=5, wand_exact=True)
    wand_stats = dict(idx.last_stats)

    full_hits = idx.search(q, top_k=5, wand_exact=False)
    full_stats = dict(idx.last_stats)

    expected = _brute_force_search(rows, q, top_k=5)
    _assert_rankings_match(wand_hits, expected)
    _assert_rankings_match(full_hits, expected)

    assert wand_stats["early_terminated"] is True
    assert wand_stats["docs_scored"] < wand_stats["docs_total"]
    assert wand_stats["postings_scanned"] < full_stats["postings_scanned"]
    assert full_stats["early_terminated"] is False


def test_sparse_inverted_index_ties_edges_updates_and_negative_fallback() -> None:
    rows = [
        ("doc_d", {"a": 1.0, "b": 1.0}),
        ("doc_b", {"a": 1.0, "b": 1.0}),
        ("doc_a", {"a": 1.0, "b": 1.0}),
        ("doc_c", {"a": 1.0, "b": 1.0}),
        ("doc_e", {"a": 0.5}),
    ]
    idx = SparseInvertedIndex.from_vectors(rows)

    # Exact tie-break at k=2 must select doc_a, doc_b (even when postings span ties).
    tied = idx.search({"a": 1.0, "b": 1.0}, top_k=2)
    assert tied == [("doc_a", 2.0), ("doc_b", 2.0)]

    # top_k > n_matches returns only positive-scoring matches.
    over = idx.search({"a": 1.0}, top_k=50)
    assert len(over) == 5
    assert over == _brute_force_search(rows, {"a": 1.0}, top_k=50)

    # Empty query, zero-weight query, non-positive top_k, empty allowed_ids, unseen token.
    assert idx.search({}, top_k=5) == []
    assert idx.search({"a": 0.0}, top_k=5) == []
    assert idx.search({"a": 1.0}, top_k=0) == []
    assert idx.search({"a": 1.0}, top_k=5, allowed_ids=set()) == []
    assert idx.search({"missing": 1.0}, top_k=5) == []

    # Incremental add and overwrite updates rankings and max_weight.
    idx.add("doc_e", {"a": 5.0})
    assert idx.max_weight["a"] == 5.0
    updated = idx.search({"a": 1.0}, top_k=1)
    assert updated == [("doc_e", 5.0)]

    # Negative query weight falls back to exact brute-force dot product.
    neg_q = {"a": 2.0, "b": -1.5}
    rows_updated = [(d, {"a": 5.0} if d == "doc_e" else w) for d, w in rows]
    expected_neg = _brute_force_search(rows_updated, neg_q, top_k=5)
    actual_neg = idx.search(neg_q, top_k=5)
    _assert_rankings_match(actual_neg, expected_neg)
    assert idx.last_stats["early_terminated"] is False

    # Negative document weight also falls back cleanly to exact dot product.
    idx.add("doc_neg", {"a": 2.0, "b": -10.0})
    rows_with_neg = [*rows_updated, ("doc_neg", {"a": 2.0, "b": -10.0})]
    _assert_rankings_match(
        idx.search({"a": 1.0, "b": 0.1}, top_k=10),
        _brute_force_search(rows_with_neg, {"a": 1.0, "b": 0.1}, top_k=10),
    )


def test_sparse_inverted_index_non_essential_completion_pruning() -> None:
    # Force term 0 to populate heap while tail terms have cumulative ub < theta.
    rows: list[tuple[str, dict[str, float]]] = [
        ("top_1", {"t0": 10.0, "t1": 0.4, "t2": 0.3}),
        ("top_2", {"t0": 9.5, "t1": 0.1, "t2": 0.8}),
        ("top_3", {"t0": 9.0, "t1": 0.5, "t2": 0.2}),
    ]
    for i in range(400):
        rows.append((f"noise_{i:03d}", {"t1": 0.9, "t2": 0.9, "t3": 0.5}))
    idx = SparseInvertedIndex.from_vectors(rows)
    q = {"t0": 1.0, "t1": 1.0, "t2": 1.0, "t3": 1.0}
    hits = idx.search(q, top_k=2, wand_exact=True)
    stats = dict(idx.last_stats)
    expected = _brute_force_search(rows, q, top_k=2)
    _assert_rankings_match(hits, expected)
    assert stats["early_terminated"] is True
    assert stats["docs_scored"] == 3


class _FakeSparseAndColbertEncoder:
    name = "fake-w32-enc"

    def __init__(self, *, colbert: bool = True, dim: int = 4) -> None:
        self.supports_sparse = True
        self.supports_colbert = colbert
        self._dim = dim

    def _vec(self, token: str) -> list[float]:
        seed = sum(ord(ch) for ch in token)
        raw = [math.sin(seed + i * 1.3) for i in range(self._dim)]
        norm = math.sqrt(sum(x * x for x in raw)) or 1.0
        return [x / norm for x in raw]

    def encode_multi_head(
        self,
        texts: list[str],
        *,
        return_sparse: bool = True,
        return_colbert: bool = False,
        max_length: int | None = None,
    ) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if return_sparse:
            rows: list[dict[str, float]] = []
            for text in texts:
                w: dict[str, float] = {}
                for tok in text.lower().split():
                    w[tok] = w.get(tok, 0.0) + 1.0
                rows.append(w)
            out["sparse"] = rows
        if return_colbert and self.supports_colbert:
            out["colbert"] = [
                [self._vec(tok) for tok in (text.lower().split() or ["empty"])]
                for text in texts
            ]
        return out


def test_sparse_rank_with_index_matches_brute_force(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "kb.sqlite")
    root_path = Path("/synthetic/docs")
    store.upsert_root("r1", "docs", str(root_path), False, {})
    rec = FileRecord(
        root_id="r1",
        root_path=root_path,
        path=root_path / "bulk.md",
        rel_path="bulk.md",
        name="bulk.md",
        ext="md",
        size=1024,
        mtime_ns=1,
        content_sha256="sha:bulk",
    )
    fid = store.upsert_file(rec)
    # 220 docs triggers the automatic SparseInvertedIndex path (>= 200) inside sparse_rank too.
    drafts = [
        AssetDraft(
            kind="section",
            title=f"Item {i}",
            text=(
                f"wilkinson divider ro4350b isolation_{i % 5}"
                if i % 3 == 0
                else f"hairpin filter bandpass coupling_{i % 7}"
            ),
            locator=f"s{i}",
            level=1,
            method="t",
        )
        for i in range(220)
    ]
    aids = store.replace_assets(
        fid, drafts, content_sha256="sha:bulk", connector_id="test", connector_version="1.0"
    )
    store.commit()

    enc = _FakeSparseAndColbertEncoder()
    stats = embed_sparse(store, enc, kinds=("section",))
    assert stats["encoded"] == 220

    rows = store.sparse_vectors(enc.name)
    idx = SparseInvertedIndex.from_vectors(rows)
    q_text = "wilkinson ro4350b filter"
    q_w = enc.encode_multi_head([q_text], return_sparse=True, return_colbert=False)["sparse"][0]

    brute = [
        (aid, round(s, 6))
        for aid, s in _brute_force_search(rows, q_w, top_k=15)
    ]
    via_index = sparse_rank(store, enc, q_text, k=15, index=idx)
    via_auto = sparse_rank(store, enc, q_text, k=15)
    assert via_index == brute
    assert via_auto == brute

    allowed = set(aids[::4])
    brute_f = [
        (aid, round(s, 6))
        for aid, s in _brute_force_search(rows, q_w, top_k=10, allowed_ids=allowed)
    ]
    assert sparse_rank(store, enc, q_text, k=10, allowed_ids=allowed, index=idx) == brute_f
    assert sparse_rank(store, enc, q_text, k=10, allowed_ids=allowed) == brute_f
    store.close()


def test_muvera_encode_passages_bridge_available_and_unavailable() -> None:
    from design_kb.muvera import MUVERAConfig, fde_dim

    colbert_enc = _FakeSparseAndColbertEncoder(colbert=True, dim=4)
    res_auto = muvera_encode_passages(
        colbert_enc,
        ["wilkinson divider ro4350b", "hairpin bandpass filter"],
        max_length=128,
    )
    assert res_auto["available"] is True
    assert res_auto["reason"] is None
    assert res_auto["derived"] is True
    assert len(res_auto["fdes"]) == 2
    assert res_auto["dim"] == fde_dim(MUVERAConfig(d=4))
    assert all(len(v) == res_auto["dim"] for v in res_auto["fdes"])

    cfg = MUVERAConfig(d=4, k_sim=2, num_repetitions=2, seed=11)
    res_cfg = muvera_encode_passages(
        colbert_enc,
        ["wilkinson divider"],
        config=cfg,
    )
    assert res_cfg["available"] is True
    assert res_cfg["dim"] == fde_dim(cfg)
    assert len(res_cfg["fdes"]) == 1
    assert len(res_cfg["fdes"][0]) == fde_dim(cfg)

    res_empty = muvera_encode_passages(colbert_enc, [], config=cfg)
    assert res_empty["available"] is True
    assert res_empty["fdes"] == []
    assert res_empty["dim"] == fde_dim(cfg)

    no_colbert_enc = _FakeSparseAndColbertEncoder(colbert=False, dim=4)
    res_unavail = muvera_encode_passages(no_colbert_enc, ["wilkinson divider"])
    assert res_unavail == {
        "available": False,
        "reason": "encoder_missing_colbert_head",
        "fdes": [],
        "derived": True,
        "not_a_solver_result": True,
    }


def test_sparse_index_pure_stdlib_without_muvera_or_numpy() -> None:
    script = (
        "import sys\n"
        "for mod in ('numpy', 'onnxruntime', 'tokenizers'):\n"
        "    sys.modules[mod] = None\n"
        "from design_kb.multi_head import SparseInvertedIndex\n"
        "assert 'design_kb.muvera' not in sys.modules\n"
        "idx = SparseInvertedIndex.from_vectors([('d1', {'a': 2.0}), ('d2', {'a': 1.0})])\n"
        "assert idx.search({'a': 1.0}, top_k=1) == [('d1', 2.0)]\n"
    )
    proc = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"stderr: {proc.stderr}\nstdout: {proc.stdout}"
