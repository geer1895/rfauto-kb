"""Tests for Wave 21A: multi-head ONNX/sparse/ColBERT, late chunking, and Retrieval X-Ray."""

from __future__ import annotations

import math
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from design_kb.contracts import AssetDraft, FileRecord
from design_kb.search import SearchQuery, explain_search, hybrid_search
from design_kb.store import Store
from design_kb.vectors import OnnxEncoder, embed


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


# ------------------------------------------------------------ multi_head tests


# ------------------------------------------------------------ late_chunking tests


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


