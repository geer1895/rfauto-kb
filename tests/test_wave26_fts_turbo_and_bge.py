"""Wave 26B tests: two-stage high-IDF FTS tightening, ONNX EP resolution, and P-114 space guard."""

from __future__ import annotations

import math
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from design_kb import search as search_mod
from design_kb.config import LibraryConfig
from design_kb.contracts import AssetDraft, FileRecord
from design_kb.late_chunking import late_chunk_file, late_chunk_library
from design_kb.search import (
    SearchQuery,
    _high_idf_narrow_terms,
    _run_search,
    explain_search,
)
from design_kb.store import Store
from design_kb.textutil import match_terms
from design_kb.vectors import (
    OnnxEncoder,
    encoder_cached,
    encoder_from,
    reranker_cached,
    reranker_from,
    resolve_onnx_providers,
)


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


# ----------------------------------------- 1. Two-stage high-IDF FTS tightening
def _build_noisy_fts_corpus(tmp_path: Path, *, sparse_target: bool = False) -> tuple[Store, list[str]]:
    store = _make_store(tmp_path)
    drafts: list[AssetDraft] = []
    # 50 noisy assets sharing very broad English + single-CJK filler terms.
    for i in range(50):
        extra = ""
        if sparse_target:
            if i == 0:
                extra = " rarealpha rarebeta raregamma raredelta rareepsilon"
        else:
            if i < 25:
                extra = " rarealpha rarebeta"
            if i == 0:
                extra += " raregamma raredelta rareepsilon"
            elif i == 1:
                extra += " raregamma raredelta"
        drafts.append(
            AssetDraft(
                kind="section",
                title=f"Noisy note {i}",
                locator=f"s{i}",
                text=f"commonword system design parameter value 的 是 在 和 功 {extra}",
            )
        )
    _fid, aids = _add_file_assets(store, "corpus/noisy.md", drafts)
    return store, aids


def test_high_idf_narrow_terms_prefers_low_df_and_skips_zero_df(tmp_path: Path) -> None:
    store, _aids = _build_noisy_fts_corpus(tmp_path, sparse_target=False)
    query_text = "commonword system design parameter rarealpha rarebeta raregamma raredelta absentzzz"
    full_terms = match_terms(query_text)
    assert len(full_terms) > 6

    narrow = _high_idf_narrow_terms(store, full_terms, keep_k=4, min_total_assets=10)
    assert narrow is not None
    assert len(narrow) == 4
    assert narrow == ['"rarealpha"', '"rarebeta"', '"raregamma"', '"raredelta"']
    assert '"absentzzz"*' not in narrow
    assert '"commonword"' not in narrow

    # Broad single-CJK char (>2% DF) is demoted to tier 1 behind specific terms.
    cjk_terms = ['"功"', '"commonword"', '"system"', '"rarealpha"', '"rarebeta"', '"raregamma"', '"raredelta"']
    narrow_cjk = _high_idf_narrow_terms(store, cjk_terms, keep_k=4, min_total_assets=10)
    assert narrow_cjk == ['"rarealpha"', '"rarebeta"', '"raregamma"', '"raredelta"']
    assert '"功"' not in narrow_cjk

    # Does not trigger below min_total_assets or when len(terms) <= keep_k.
    assert _high_idf_narrow_terms(store, full_terms, keep_k=4, min_total_assets=100) is None
    assert _high_idf_narrow_terms(store, full_terms[:4], keep_k=4, min_total_assets=10) is None
    store.close()


def test_run_search_stage1_recomputes_true_full_query_coverage(tmp_path: Path) -> None:
    store, aids = _build_noisy_fts_corpus(tmp_path, sparse_target=False)
    query_text = "commonword system design parameter value rarealpha rarebeta raregamma raredelta rareepsilon"
    full_terms = match_terms(query_text)
    meta: dict[str, Any] = {}
    hits, total = _run_search(
        store,
        SearchQuery(text=query_text, limit=5),
        count_total=True,
        _turbo_min_assets=10,
        _fts_meta=meta,
    )
    assert meta["fts_stage"] == "stage1_high_idf"
    assert meta["fts_narrow_terms"]
    assert total >= 20
    assert hits[0]["asset_id"] == aids[0]
    assert hits[0]["covered"] == {"terms": len(full_terms), "of": len(full_terms)}
    assert hits[0]["coverage"] == 1.0
    assert hits[1]["asset_id"] == aids[1]
    assert hits[1]["covered"]["of"] == len(full_terms)
    assert hits[1]["covered"]["terms"] == len(full_terms) - 1
    assert hits[1]["coverage"] == round((len(full_terms) - 1) / len(full_terms), 2)
    store.close()


def test_run_search_relaxes_to_stage2_when_stage1_sparse_with_specific_dropped(tmp_path: Path) -> None:
    store, _aids = _build_noisy_fts_corpus(tmp_path, sparse_target=True)
    # Use purely alphabetic tokens (match_terms splits digits out).
    # Spec A holds alphaone..alphaseven (df=1 each) and Spec B holds betaone (df=1 <= 5% of 52).
    # Stage-1 picks 6 of the df=1 terms, matches only 1 row (< need_rows=20), sees betaone dropped
    # with 0 < df <= 0.05 * total_assets, and relaxes cleanly to Stage-2.
    _add_file_assets(
        store,
        "corpus/spec.md",
        [
            AssetDraft(
                kind="section",
                title="Spec A",
                locator="sa",
                text="commonword alphaone alphatwo alphathree alphafour alphafive alphasix alphaseven",
            ),
            AssetDraft(kind="section", title="Spec B", locator="sb", text="commonword betaone betatwo"),
        ],
        sha="sha:spec",
    )
    query_text = "commonword alphaone alphatwo alphathree alphafour alphafive alphasix alphaseven betaone"
    meta: dict[str, Any] = {}
    hits, total = _run_search(
        store,
        SearchQuery(text=query_text, limit=5),
        count_total=True,
        _turbo_min_assets=10,
        _fts_meta=meta,
    )
    assert meta["fts_stage"] == "stage2_full"
    assert total >= 50
    assert hits
    store.close()


def test_explain_search_reports_fts_stage_and_narrow_terms(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _aids = _build_noisy_fts_corpus(tmp_path, sparse_target=False)
    real_run = search_mod._run_search

    def _patched_run(
        s: Store,
        q: SearchQuery,
        *,
        count_total: bool = True,
        _turbo_min_assets: int = 2000,
        _fts_meta: dict[str, Any] | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        return real_run(s, q, count_total=count_total, _turbo_min_assets=10, _fts_meta=_fts_meta)

    monkeypatch.setattr(search_mod, "_run_search", _patched_run)
    query_text = "commonword system design parameter value rarealpha rarebeta raregamma raredelta rareepsilon"
    explained = explain_search(store, SearchQuery(text=query_text, limit=5), mode="word")
    xray = explained["xray"]
    assert xray["fts_stage"] == "stage1_high_idf"
    assert isinstance(xray.get("fts_narrow_terms"), list) and xray["fts_narrow_terms"]
    store.close()


# ------------------------------------ 2. ONNX Execution Provider resolution
@pytest.mark.parametrize(
    ("preference", "available", "expected"),
    [
        ("", ["CUDAExecutionProvider", "CPUExecutionProvider"], ["CPUExecutionProvider"]),
        ("cpu", ["CUDAExecutionProvider", "CPUExecutionProvider"], ["CPUExecutionProvider"]),
        ("dml", ["DmlExecutionProvider", "CPUExecutionProvider"], ["DmlExecutionProvider", "CPUExecutionProvider"]),
        ("cuda", ["CUDAExecutionProvider", "CPUExecutionProvider"], ["CUDAExecutionProvider", "CPUExecutionProvider"]),
        ("coreml", ["CoreMLExecutionProvider", "CPUExecutionProvider"], ["CoreMLExecutionProvider", "CPUExecutionProvider"]),
        ("openvino", ["OpenVINOExecutionProvider", "CPUExecutionProvider"], ["OpenVINOExecutionProvider", "CPUExecutionProvider"]),
        ("cuda", ["CPUExecutionProvider"], ["CPUExecutionProvider"]),
        ("dml", ["OpenVINOExecutionProvider"], ["CPUExecutionProvider"]),
        (
            "auto",
            ["OpenVINOExecutionProvider", "DmlExecutionProvider", "CUDAExecutionProvider", "CPUExecutionProvider"],
            ["CUDAExecutionProvider", "DmlExecutionProvider", "OpenVINOExecutionProvider", "CPUExecutionProvider"],
        ),
        (
            "auto",
            ["OpenVINOExecutionProvider", "CoreMLExecutionProvider", "CPUExecutionProvider"],
            ["CoreMLExecutionProvider", "OpenVINOExecutionProvider", "CPUExecutionProvider"],
        ),
    ],
)
def test_resolve_onnx_providers(preference: str, available: list[str], expected: list[str]) -> None:
    fake_ort = SimpleNamespace(get_available_providers=lambda: list(available))
    assert resolve_onnx_providers(fake_ort, preference) == expected


def test_resolve_onnx_providers_reads_env_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_ort = SimpleNamespace(get_available_providers=lambda: ["DmlExecutionProvider", "CPUExecutionProvider"])
    monkeypatch.setenv("DKB_ONNX_PROVIDER", "dml")
    assert resolve_onnx_providers(fake_ort, "") == ["DmlExecutionProvider", "CPUExecutionProvider"]
    # Explicit preference overrides env var.
    assert resolve_onnx_providers(fake_ort, "cpu") == ["CPUExecutionProvider"]


def test_config_onnx_provider_roundtrip(tmp_path: Path) -> None:
    cfg = LibraryConfig.load(tmp_path)
    assert cfg.models.onnx_provider == ""
    cfg.models.onnx_provider = "dml"
    cfg.save()
    reloaded = LibraryConfig.load(tmp_path)
    assert reloaded.models.onnx_provider == "dml"
    # Verify optional provider kwargs remain accepted by factory helpers.
    assert encoder_from("hashing", provider="cpu").name.startswith("token-hashing-")
    assert encoder_cached("hashing", provider="cpu").name.startswith("token-hashing-")
    assert reranker_from("", provider="cpu") is None
    assert reranker_cached("", provider="cpu") is None


# ----------------------------- 3. P-114 strict dense vs ColBERT separation
class _FakeColbertSpaceEncoder:
    name = "fake-colbert-m3"
    dim = 4
    supports_colbert = True
    token_embedding_space = "colbert"

    def __init__(self) -> None:
        self.token_calls: list[str] = []
        self.passage_calls: int = 0

    def encode_passages(self, texts: list[str]) -> list[list[float]]:
        self.passage_calls += len(texts)
        return [[0.5, 0.5, 0.5, 0.5] for _ in texts]

    def encode(self, texts: list[str]) -> list[list[float]]:
        return self.encode_passages(texts)

    def encode_token_embeddings(
        self, text: str, *, max_length: int = 4096, prefer_space: str = "auto"
    ) -> tuple[list[tuple[int, int]], list[list[float]]]:
        self.token_calls.append(prefer_space)
        offsets: list[tuple[int, int]] = []
        vecs: list[list[float]] = []
        cursor = 0
        for tok in text.split():
            pos = text.find(tok, cursor)
            end = pos + len(tok)
            cursor = end
            offsets.append((pos, end))
            # Deliberately unnormalized ColBERT-space vector with unmistakable signature.
            vecs.append([9.0, 0.0, 0.0, 0.0])
        return offsets, vecs


class _ColbertStoreProxy:
    """Thin wrapper exposing ``set_colbert_vectors`` to verify late_chunk_file(space='colbert')."""

    def __init__(self, inner: Store) -> None:
        self._inner = inner
        self.saved: list[tuple[str, str, list[list[float]]]] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def set_colbert_vectors(self, asset_id: str, encoder_key: str, vectors: list[list[float]]) -> None:
        self.saved.append((asset_id, encoder_key, vectors))


def test_p114_late_chunk_blocks_colbert_into_dense_and_writes_colbert_separately(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    fid, aids = _add_file_assets(
        store,
        "notes/divider.md",
        [
            AssetDraft(kind="document", title="Wilkinson", text="Power divider on RO4350B", locator="root", level=1, method="t"),
            AssetDraft(kind="section", title="Isolation", text="Measured isolation 22 dB", locator="s1", level=1, method="t"),
        ],
    )
    enc = _FakeColbertSpaceEncoder()

    # space='dense' MUST NOT pool ColBERT vectors into asset_vectors!
    res_dense = late_chunk_file(store, fid, enc, namespace="late", space="dense")
    assert res_dense["space"] == "dense"
    assert res_dense["mode"] == "contextual_window"
    assert res_dense["space_guard"] == "avoided_colbert_to_dense_mix"
    assert enc.token_calls == []
    assert enc.passage_calls == 1
    dense_vecs = dict(store.vectors(f"{enc.name}:late"))
    assert aids[1] in dense_vecs
    # Vector came from dense encode_passages ([0.5, 0.5, 0.5, 0.5]), NOT ColBERT ([1, 0, 0, 0]).
    assert dense_vecs[aids[1]][0] == pytest.approx(0.5, abs=1e-5)
    assert dense_vecs[aids[1]][1] == pytest.approx(0.5, abs=1e-5)

    # space='colbert' on a plain Store without set_colbert_vectors raises cleanly instead of mixing spaces.
    with pytest.raises(NotImplementedError, match="set_colbert_vectors"):
        late_chunk_file(store, fid, enc, namespace="colbert", space="colbert")

    # With set_colbert_vectors available, stores L2-normalized token matrices without touching asset_vectors.
    proxy = _ColbertStoreProxy(store)
    res_cb = late_chunk_file(proxy, fid, enc, namespace="colbert", space="colbert")  # type: ignore[arg-type]
    assert res_cb["space"] == "colbert"
    assert res_cb["mode"] == "late_chunking_colbert"
    assert res_cb["assets_pooled"] == 1
    assert enc.token_calls[-1] == "colbert"
    assert store.vector_count(f"{enc.name}:colbert") == 0
    assert len(proxy.saved) == 1
    saved_aid, saved_key, saved_mat = proxy.saved[0]
    assert saved_aid == aids[1]
    assert saved_key == f"{enc.name}:colbert"
    assert len(saved_mat) >= 3
    for tok_vec in saved_mat:
        assert math.isclose(math.sqrt(sum(v * v for v in tok_vec)), 1.0, rel_tol=1e-5)
        assert tok_vec[0] == pytest.approx(1.0, abs=1e-5)

    # late_chunk_library forwards space cleanly.
    lib_res = late_chunk_library(store, enc, namespace="late-lib", space="dense")
    assert lib_res["space"] == "dense"
    assert lib_res["assets_pooled"] == 1
    store.close()


def test_onnx_encoder_token_embedding_space_and_prefer_space_strictness() -> None:
    import numpy as np

    class _Tok:
        def token_to_id(self, tok: str) -> int | None:
            return {"<s>": 0, "<pad>": 1, "</s>": 2, "<unk>": 3}.get(tok)

        def enable_truncation(self, *, max_length: int) -> None:
            pass

        def encode_batch(self, texts: list[str]) -> list[Any]:
            return [
                SimpleNamespace(ids=[0, 4, 2], attention_mask=[1, 1, 1], type_ids=[0, 0, 0], offsets=[(0, 0), (0, 4), (0, 0)])
                for _ in texts
            ]

    class _Sess:
        def __init__(self) -> None:
            self.calls: list[list[str]] = []

        def run(self, requested: list[str], feeds: dict[str, Any]) -> list[Any]:
            self.calls.append(list(requested))
            if requested == ["dense_vecs"]:
                return [np.ones((1, 4), dtype=np.float32)]
            return [np.ones((1, 3, 4), dtype=np.float32)]

    enc = OnnxEncoder.__new__(OnnxEncoder)
    enc._np = np
    enc.name = "fake-bge"
    enc.dim = 4
    enc.max_length = 256
    enc.pooling = "mean"
    enc.query_prefix = ""
    enc.passage_prefix = ""
    enc.tokenizer = _Tok()
    enc.session = _Sess()
    enc._pad_id = 1
    enc._special_ids = frozenset({0, 1, 2, 3})
    enc._output_names = ["dense_vecs", "colbert_vecs"]
    enc._out_name = "dense_vecs"
    enc._input_names = {"input_ids", "attention_mask"}

    assert enc.token_embedding_space == "colbert"
    with pytest.raises(RuntimeError, match="3D tensor"):
        enc.encode_token_embeddings("test", max_length=64, prefer_space="dense")
    assert enc.session.calls[-1] == ["dense_vecs"]

    offsets, vecs = enc.encode_token_embeddings("test", max_length=64, prefer_space="colbert")
    assert offsets == [(0, 4)] and len(vecs) == 1
    assert enc.session.calls[-1] == ["colbert_vecs"]

    enc._output_names = ["dense_vecs"]
    assert enc.token_embedding_space == "dense"
    with pytest.raises(RuntimeError, match="colbert_vecs"):
        enc.encode_token_embeddings("test", max_length=64, prefer_space="colbert")
