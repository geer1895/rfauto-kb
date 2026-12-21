"""Tests for Wave 21A: multi-head ONNX/sparse/ColBERT, late chunking, and Retrieval X-Ray."""

from __future__ import annotations

import math
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from design_kb.contracts import AssetDraft, FileRecord
from design_kb.late_chunking import late_chunk_file, late_chunk_library
from design_kb.multi_head import (
    colbert_maxsim,
    colbert_rerank,
    embed_sparse,
    sparse_dot,
    sparse_rank,
)
from design_kb.search import SearchQuery, explain_search, hybrid_search
from design_kb.store import Store
from design_kb.vectors import OnnxEncoder, TokenHashingEncoder, embed


def _make_store(tmp_path: Path) -> Store:
    return Store.open(tmp_path / "kb.sqlite")


def _add_file_assets(
    store: Store,
    rel_path: str,
    drafts: list[AssetDraft],
    *,
    root_name: str = "docs",
    sha: str | None = None,
) -> tuple[str, list[str]]:
    root_path = Path("/synthetic") / root_name
    store.upsert_root("r1", root_name, str(root_path), False, {})
    rec = FileRecord(
        root_id="r1",
        root_path=root_path,
        path=root_path / rel_path,
        rel_path=rel_path,
        name=Path(rel_path).name,
        ext=Path(rel_path).suffix.lstrip("."),
        size=1024,
        mtime_ns=1,
        content_sha256=sha or f"sha:{rel_path}",
    )
    fid = store.upsert_file(rec)
    aids = store.replace_assets(
        fid,
        drafts,
        content_sha256=rec.content_sha256 or f"sha:{rel_path}",
        connector_id="test",
        connector_version="1.0",
    )
    store.commit()
    return fid, aids


class _FakeMultiHeadEncoder:
    """Deterministic fake BGE-M3-style encoder supporting dense, sparse, ColBERT, and token vecs."""

    name = "fake-bge-m3"
    dim = 4

    def __init__(
        self,
        *,
        sparse: bool = True,
        colbert: bool = True,
        token_embs: bool = True,
    ) -> None:
        self.supports_sparse = sparse
        self.supports_colbert = colbert
        self._token_embs = token_embs
        self.multi_head_calls: list[dict[str, Any]] = []
        self.token_emb_calls: list[tuple[str, int]] = []

    def _vec(self, text: str) -> list[float]:
        low = text.lower()
        v = [
            1.0 if ("wilkinson" in low or "divider" in low or "功分器" in low) else 0.05,
            1.0 if ("ro4350b" in low or "substrate" in low or "rogers" in low) else 0.05,
            1.0 if ("filter" in low or "bandpass" in low or "hairpin" in low) else 0.05,
            1.0 if ("isolation" in low or "s21" in low or "s32" in low) else 0.05,
        ]
        norm = math.sqrt(sum(x * x for x in v))
        return [x / norm for x in v]

    def encode(self, texts: list[str]) -> list[list[float]]:
        return [self._vec(t) for t in texts]

    def encode_queries(self, texts: list[str]) -> list[list[float]]:
        return self.encode(texts)

    def encode_passages(self, texts: list[str]) -> list[list[float]]:
        return self.encode(texts)

    def encode_multi_head(
        self,
        texts: list[str],
        *,
        return_sparse: bool = True,
        return_colbert: bool = False,
        max_length: int | None = None,
        top_sparse: int = 128,
    ) -> dict[str, Any]:
        self.multi_head_calls.append({
            "n": len(texts),
            "return_sparse": return_sparse,
            "return_colbert": return_colbert,
            "max_length": max_length,
        })
        out: dict[str, Any] = {"dense": [self._vec(t) for t in texts]}
        if return_sparse and self.supports_sparse:
            sparse_rows: list[dict[str, float]] = []
            for t in texts:
                w: dict[str, float] = {}
                for tok in t.lower().replace(",", " ").replace(".", " ").split():
                    if len(tok) >= 2:
                        w[tok] = max(w.get(tok, 0.0), 1.0 + (0.5 if tok in ("wilkinson", "ro4350b", "isolation") else 0.0))
                top = sorted(w.items(), key=lambda kv: (-kv[1], kv[0]))[:top_sparse]
                sparse_rows.append(dict(top))
            out["sparse"] = sparse_rows
        if return_colbert and self.supports_colbert:
            colbert_rows: list[list[list[float]]] = []
            for t in texts:
                toks = [tok for tok in t.lower().split() if tok]
                if not toks:
                    colbert_rows.append([self._vec("")])
                else:
                    colbert_rows.append([self._vec(tok) for tok in toks])
            out["colbert"] = colbert_rows
        return out

    def encode_token_embeddings(
        self, text: str, *, max_length: int = 4096
    ) -> tuple[list[tuple[int, int]], list[list[float]]]:
        if not self._token_embs:
            raise RuntimeError("2D output only")
        self.token_emb_calls.append((text, max_length))
        # Produce context-aware token vectors: every token gets a small bleed from the global doc vector.
        global_vec = self._vec(text)
        offsets: list[tuple[int, int]] = []
        vecs: list[list[float]] = []
        idx = 0
        for raw_tok in text.split():
            start = text.find(raw_tok, idx)
            end = start + len(raw_tok)
            idx = end
            local_vec = self._vec(raw_tok)
            mixed = [0.6 * lv + 0.4 * gv for lv, gv in zip(local_vec, global_vec, strict=True)]
            offsets.append((start, end))
            vecs.append(mixed)
        return offsets, vecs


class _FakeTokenizer:
    def __init__(self, vocab: dict[str, int]) -> None:
        self._vocab = vocab
        self._id_to_tok = {v: k for k, v in vocab.items()}
        self.truncation_history: list[int] = []

    def token_to_id(self, tok: str) -> int | None:
        return self._vocab.get(tok)

    def id_to_token(self, tid: int) -> str | None:
        return self._id_to_tok.get(tid)

    def enable_truncation(self, *, max_length: int) -> None:
        self.truncation_history.append(max_length)

    def encode_batch(self, texts: list[str]) -> list[Any]:
        rows = []
        for text in texts:
            ids = [self._vocab["<s>"]]
            offsets = [(0, 0)]
            cursor = 0
            for raw in text.split():
                pos = text.find(raw, cursor)
                end = pos + len(raw)
                cursor = end
                key = "\u2581" + raw
                tid = self._vocab.get(key, self._vocab["<unk>"])
                ids.append(tid)
                offsets.append((pos, end))
            ids.append(self._vocab["</s>"])
            offsets.append((0, 0))
            rows.append(SimpleNamespace(ids=ids, attention_mask=[1] * len(ids), type_ids=[0] * len(ids), offsets=offsets))
        return rows


class _FakeSession:
    def __init__(self, output_names: list[str], *, dim: int = 4, ndim_2d_only: bool = False) -> None:
        self._output_names = output_names
        self._dim = dim
        self._ndim_2d_only = ndim_2d_only
        self.calls: list[list[str]] = []

    def get_outputs(self) -> list[Any]:
        return [SimpleNamespace(name=n, shape=[1, self._dim]) for n in self._output_names]

    def get_inputs(self) -> list[Any]:
        return [SimpleNamespace(name="input_ids"), SimpleNamespace(name="attention_mask")]

    def run(self, requested: list[str], feeds: dict[str, Any]) -> list[Any]:
        import numpy as np

        self.calls.append(list(requested))
        ids = feeds["input_ids"]
        bsz, seqlen = ids.shape
        out = []
        for name in requested:
            if name == "dense_vecs":
                arr = np.ones((bsz, self._dim), dtype=np.float32)
                if self._ndim_2d_only:
                    out.append(arr)
                else:
                    out.append(arr)
            elif name == "sparse_vecs":
                w = np.full((bsz, seqlen, 1), 0.75, dtype=np.float32)
                # Make position 1 negative so ReLU skips it; boost position 2.
                if seqlen > 1:
                    w[:, 1, 0] = -0.2
                if seqlen > 2:
                    w[:, 2, 0] = 2.5
                out.append(w)
            elif name == "colbert_vecs":
                col = np.arange(1, bsz * seqlen * self._dim + 1, dtype=np.float32).reshape(bsz, seqlen, self._dim)
                out.append(col)
        return out


def _make_fake_onnx_encoder(output_names: list[str], *, ndim_2d_only: bool = False) -> OnnxEncoder:
    import numpy as np

    enc = OnnxEncoder.__new__(OnnxEncoder)
    enc._np = np
    enc.name = "fake-onnx-m3"
    enc.dim = 4
    enc.max_length = 256
    enc.pooling = "mean"
    enc.query_prefix = ""
    enc.passage_prefix = ""
    vocab = {
        "<s>": 0,
        "<pad>": 1,
        "</s>": 2,
        "<unk>": 3,
        "\u2581Wilkinson": 4,
        "\u2581Divider": 5,
        "\u2581RO4350B": 6,
    }
    enc.tokenizer = _FakeTokenizer(vocab)
    enc.session = _FakeSession(output_names, dim=4, ndim_2d_only=ndim_2d_only)
    enc._pad_id = 1
    enc._special_ids = frozenset({0, 1, 2, 3})
    enc._output_names = list(output_names)
    enc._out_name = output_names[0]
    enc._input_names = {"input_ids", "attention_mask"}
    return enc


# ------------------------------------------------------------ OnnxEncoder tests
def test_onnx_encoder_multi_head_single_run_and_truncation_restore() -> None:
    enc = _make_fake_onnx_encoder(["dense_vecs", "sparse_vecs", "colbert_vecs"])
    assert enc.supports_sparse is True
    assert enc.supports_colbert is True
    assert enc.supports_multi_head is True

    out = enc.encode_multi_head(
        ["Wilkinson Divider RO4350B"],
        return_sparse=True,
        return_colbert=True,
        max_length=128,
        top_sparse=2,
    )
    # Single ONNX session.run call for all three heads!
    assert len(enc.session.calls) == 1
    assert enc.session.calls[0] == ["dense_vecs", "sparse_vecs", "colbert_vecs"]
    # Truncation temporarily set and restored in finally:
    assert enc.tokenizer.truncation_history == [128, 256]

    assert len(out["dense"]) == 1
    assert math.isclose(math.sqrt(sum(v * v for v in out["dense"][0])), 1.0, rel_tol=1e-5)

    # Position 1 ("Wilkinson") had negative sparse weight -> skipped by ReLU;
    # Position 2 ("Divider") boosted to 2.5, position 3 ("RO4350B") 0.75, normalized & lowercased.
    sp = out["sparse"][0]
    assert "wilkinson" not in sp
    assert sp["divider"] == pytest.approx(2.5)
    assert sp["ro4350b"] == pytest.approx(0.75)
    assert "<s>" not in sp and "</s>" not in sp and "<pad>" not in sp

    # ColBERT excludes special tokens (<s>, </s>) and returns L2-normalized token vectors.
    cb = out["colbert"][0]
    assert len(cb) == 3
    for vec in cb:
        assert math.isclose(math.sqrt(sum(v * v for v in vec)), 1.0, rel_tol=1e-5)


def test_onnx_encoder_token_embeddings_and_2d_error() -> None:
    enc = _make_fake_onnx_encoder(["dense_vecs", "sparse_vecs", "colbert_vecs"])
    offsets, vecs = enc.encode_token_embeddings("Wilkinson Divider RO4350B", max_length=512)
    assert len(offsets) == 3
    assert len(vecs) == 3
    assert offsets[0] == (0, 9)
    assert enc.tokenizer.truncation_history == [512, 256]

    enc_2d = _make_fake_onnx_encoder(["dense_vecs"], ndim_2d_only=True)
    assert enc_2d.supports_multi_head is False
    with pytest.raises(RuntimeError, match="3D tensor"):
        enc_2d.encode_token_embeddings("Wilkinson Divider", max_length=512)
    # Truncation still restored even on error!
    assert enc_2d.tokenizer.truncation_history == [512, 256]


# ------------------------------------------------------------ multi_head tests
def test_sparse_dot_embed_and_rank_native_and_fallback(tmp_path: Path) -> None:
    assert sparse_dot({"a": 2.0, "b": 3.0}, {"b": 4.0, "c": 5.0}) == pytest.approx(12.0)
    assert sparse_dot({}, {"a": 1.0}) == 0.0

    store = _make_store(tmp_path)
    _fid, aids = _add_file_assets(
        store,
        "notes/rf.md",
        [
            AssetDraft(kind="section", title="Divider", text="Wilkinson power divider on RO4350B", locator="s1", level=1, method="t"),
            AssetDraft(kind="section", title="Filter", text="Hairpin bandpass filter tuning", locator="s2", level=1, method="t"),
        ],
    )

    # Native multi-head path
    native_enc = _FakeMultiHeadEncoder(sparse=True, colbert=True)
    stats = embed_sparse(store, native_enc, kinds=("section",))
    assert stats["encoded"] == 2
    assert stats["native"] == 2
    assert stats["fallback"] == 0
    # Second call is idempotent
    stats2 = embed_sparse(store, native_enc, kinds=("section",))
    assert stats2["encoded"] == 0

    ranked = sparse_rank(store, native_enc, "wilkinson ro4350b", k=5)
    assert ranked and ranked[0][0] == aids[0]
    filtered = sparse_rank(store, native_enc, "wilkinson ro4350b", k=5, allowed_ids={aids[1]})
    assert all(aid == aids[1] for aid, _ in filtered)

    # Pure-Python fallback encoder (TokenHashingEncoder has no supports_sparse)
    fb_enc = TokenHashingEncoder()
    fb_stats = embed_sparse(store, fb_enc, kinds=("section",))
    assert fb_stats["encoded"] == 2
    assert fb_stats["fallback"] == 2
    fb_ranked = sparse_rank(store, fb_enc, "hairpin bandpass", k=5)
    assert fb_ranked and fb_ranked[0][0] == aids[1]
    store.close()


def test_colbert_maxsim_numpy_and_python_parity(monkeypatch: pytest.MonkeyPatch) -> None:
    q = [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0]]
    d = [[0.8, 0.6, 0.0], [0.0, 0.9, 0.1]]
    np_score = colbert_maxsim(q, d)

    # Force pure-Python fallback by blocking numpy import temporarily.
    real_import = __import__

    def fake_import(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "numpy":
            raise ImportError("blocked for parity test")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr("builtins.__import__", fake_import)
    py_score = colbert_maxsim(q, d)
    assert py_score == pytest.approx(np_score, rel=1e-6)
    assert colbert_maxsim([], d) == 0.0
    assert colbert_maxsim(q, []) == 0.0


def test_colbert_rerank_native_and_fallback() -> None:
    enc = _FakeMultiHeadEncoder(colbert=True)
    scores = colbert_rerank(
        enc,
        "wilkinson divider",
        ["hairpin bandpass filter", "wilkinson divider isolation"],
    )
    assert len(scores) == 2
    assert all(0.0 <= s <= 1.0 for s in scores)
    assert scores[1] > scores[0]

    fb_enc = _FakeMultiHeadEncoder(colbert=False)
    fb_scores = colbert_rerank(
        fb_enc,
        "wilkinson divider",
        ["hairpin bandpass filter", "wilkinson divider isolation"],
    )
    assert len(fb_scores) == 2
    assert fb_scores[1] > fb_scores[0]


# ------------------------------------------------------------ late_chunking tests
def test_late_chunk_file_preserves_context_and_isolates_namespace(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    fid, aids = _add_file_assets(
        store,
        "guides/wilkinson.md",
        [
            AssetDraft(kind="document", title="Wilkinson Design", text="Wilkinson power divider on RO4350B substrate", locator="root", level=1, method="t"),
            AssetDraft(kind="section", title="Result", text="Measured isolation 22 dB", locator="s1", level=1, method="t"),
        ],
    )
    enc = _FakeMultiHeadEncoder(token_embs=True)
    # Seed live dense vectors first
    embed(store, enc, ("document", "section"))
    live_before = dict(store.vectors(enc.name))
    fts_before = store.conn.execute("SELECT asset_id, title, body FROM assets_fts ORDER BY asset_id").fetchall()
    text_before = store.conn.execute("SELECT asset_id, text FROM assets ORDER BY asset_id").fetchall()

    # Dry run writes nothing
    dry_res = late_chunk_file(store, fid, enc, namespace="late", dry_run=True)
    assert dry_res["mode"] == "late_chunking"
    assert dry_res["assets_pooled"] == 1
    assert store.vector_count(f"{enc.name}:late") == 0

    # Real run writes only into :late namespace
    res = late_chunk_file(store, fid, enc, namespace="late")
    assert res["mode"] == "late_chunking"
    assert res["assets_pooled"] == 1
    late_vecs = dict(store.vectors(f"{enc.name}:late"))
    assert aids[1] in late_vecs
    assert math.isclose(math.sqrt(sum(v * v for v in late_vecs[aids[1]])), 1.0, rel_tol=1e-5)
    # Context bleed: short section ("Measured isolation 22 dB") now has positive Wilkinson component (index 0)
    # much stronger than standalone dense encoding!
    assert late_vecs[aids[1]][0] > live_before[aids[1]][0]

    # Live vectors, assets.text, and assets_fts remain untouched
    assert dict(store.vectors(enc.name)) == live_before
    assert store.conn.execute("SELECT asset_id, title, body FROM assets_fts ORDER BY asset_id").fetchall() == fts_before
    assert store.conn.execute("SELECT asset_id, text FROM assets ORDER BY asset_id").fetchall() == text_before
    store.close()


def test_late_chunk_library_skips_mega_index_files_and_supports_fallback(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    _add_file_assets(
        store,
        "small/doc.md",
        [
            AssetDraft(kind="document", title="Small Doc", text="RO4350B filter overview", locator="root", level=1, method="t"),
            AssetDraft(kind="section", title="S1", text="Insertion loss 0.8 dB", locator="s1", level=1, method="t"),
        ],
    )
    mega_drafts = [
        AssetDraft(kind="section", title=f"Row {i}", text=f"Entry {i}", locator=f"s{i}", level=1, method="t")
        for i in range(6)
    ]
    _add_file_assets(store, "mega/index.csv", mega_drafts)

    fb_enc = _FakeMultiHeadEncoder(token_embs=False)
    stats = late_chunk_library(store, fb_enc, max_siblings_per_file=4, namespace="late")
    assert stats["files_processed"] == 1
    assert stats["files_skipped_mega"] == 1
    assert stats["assets_pooled"] == 1
    assert store.vector_count(f"{fb_enc.name}:late") == 1
    store.close()


# ------------------------------------------------------------ search + xray tests
class _StaticReranker:
    name = "static-rr"

    def __init__(self, scores_by_needle: dict[str, float]) -> None:
        self._scores = scores_by_needle

    def score(self, query: str, passages: list[str]) -> list[float]:
        out = []
        for p in passages:
            low = p.lower()
            val = 0.01
            for needle, s in self._scores.items():
                if needle in low:
                    val = s
                    break
            out.append(val)
        return out


def test_explain_search_matches_hybrid_and_reports_sib_gated(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    _add_file_assets(
        store,
        "alpha/wilkinson.md",
        [
            AssetDraft(kind="document", title="Wilkinson Overview", text="Wilkinson power divider on RO4350B substrate", locator="root", level=1, method="t"),
            AssetDraft(kind="section", title="Isolation Note", text="Measured isolation 21 dB", locator="s1", level=1, method="t"),
        ],
    )
    _add_file_assets(
        store,
        "beta/other.md",
        [
            AssetDraft(kind="section", title="Hairpin Filter", text="Hairpin bandpass filter tuning at 5 GHz", locator="s1", level=1, method="t"),
        ],
    )
    enc = _FakeMultiHeadEncoder()
    embed(store, enc, ("document", "section"))
    embed_sparse(store, enc, kinds=("document", "section"))

    rr = _StaticReranker({
        "wilkinson overview": 0.85,
        "isolation note": 0.02,  # below 0.05 -> sibling boost MUST be gated!
        "hairpin filter": 0.30,
    })
    q = SearchQuery(text="wilkinson RO4350B isolation", limit=5)

    hits_plain, total_plain = hybrid_search(store, q, encoder=enc, reranker=rr, mode="hybrid")
    explained = explain_search(store, q, encoder=enc, reranker=rr, mode="hybrid")

    assert explained["total"] == total_plain
    assert [h["asset_id"] for h in explained["hits"]] == [h["asset_id"] for h in hits_plain]

    xray = explained["xray"]
    assert xray["query"] == q.text
    assert {"word", "vec", "alias_word", "alias_vec", "sparse"} <= set(xray["weights"])
    assert "word_ms" in xray["stages_ms"] and "total_ms" in xray["stages_ms"]
    assert "expanded_aliases" in xray and "pruned_aliases" in xray

    required_keys = {
        "asset_id", "title", "kind", "rank", "word_rank", "word_cov",
        "vec_rank", "vec_sim", "alias_word_rank", "alias_vec_rank",
        "sparse_score", "colbert_score", "rrf_score", "rerank_raw",
        "word_bonus", "alias_bonus", "sib_bonus", "sib_gated",
        "weak_penalty", "final_score",
    }
    by_title = {c["title"]: c for c in xray["candidates"]}
    assert required_keys <= set(by_title["Isolation Note"])
    # Isolation Note has same-file doc supplying wilkinson & RO4350B, yet rr=0.02 < 0.05 -> gated!
    assert by_title["Isolation Note"]["sib_gated"] is True
    assert by_title["Isolation Note"]["sib_bonus"] == 0.0
    store.close()


def test_hybrid_search_opt_in_sparse_and_colbert(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    _fid, aids = _add_file_assets(
        store,
        "rf/doc.md",
        [
            AssetDraft(kind="section", title="Divider", text="Wilkinson power divider RO4350B isolation", locator="s1", level=1, method="t"),
            AssetDraft(kind="section", title="Filter", text="Hairpin bandpass filter tuning", locator="s2", level=1, method="t"),
        ],
    )
    enc = _FakeMultiHeadEncoder(sparse=True, colbert=True)
    embed(store, enc, ("section",))
    embed_sparse(store, enc, kinds=("section",))

    q = SearchQuery(text="wilkinson isolation", limit=5)
    hits, _total = hybrid_search(store, q, encoder=enc, mode="hybrid", use_sparse=True, use_colbert=True)
    assert hits and hits[0]["asset_id"] == aids[0]
    assert "rerank_score" in hits[0]

    ex = explain_search(store, q, encoder=enc, mode="hybrid", use_sparse=True, use_colbert=True)
    top_cand = ex["xray"]["candidates"][0]
    assert top_cand["sparse_score"] is not None and top_cand["sparse_score"] > 0.0
    assert top_cand["colbert_score"] is not None
    assert ex["xray"]["weights"]["sparse"] == pytest.approx(0.6)
    assert "sparse_ms" in ex["xray"]["stages_ms"]
    store.close()


def test_pure_core_imports_without_optional_libs() -> None:
    script = (
        "import sys\n"
        "for mod in ('numpy', 'onnxruntime', 'tokenizers'):\n"
        "    sys.modules[mod] = None\n"
        "import design_kb.multi_head\n"
        "import design_kb.late_chunking\n"
        "assert design_kb.multi_head.sparse_dot({'a': 1.0}, {'a': 2.0}) == 2.0\n"
        "assert abs(design_kb.multi_head.colbert_maxsim([[1.0, 0.0]], [[1.0, 0.0]]) - 1.0) < 1e-6\n"
    )
    proc = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"stderr: {proc.stderr}\nstdout: {proc.stdout}"
