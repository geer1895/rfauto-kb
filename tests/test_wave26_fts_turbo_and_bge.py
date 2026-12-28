"""Wave 26B tests: two-stage high-IDF FTS tightening, ONNX EP resolution, and P-114 space guard."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from design_kb import search as search_mod
from design_kb.config import LibraryConfig
from design_kb.contracts import AssetDraft, FileRecord
from design_kb.search import (
    SearchQuery,
    _high_idf_plan,
    _run_search,
    explain_search,
)
from design_kb.store import Store
from design_kb.textutil import match_terms
from design_kb.vectors import (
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

    plan = _high_idf_plan(store, full_terms, keep_k=4, min_total_assets=10)
    assert plan is not None
    narrow = plan[0]
    assert len(narrow) == 4
    assert narrow == ['"rarealpha"', '"rarebeta"', '"raregamma"', '"raredelta"']
    assert '"absentzzz"*' not in narrow
    assert '"commonword"' not in narrow

    # Broad single-CJK char (>2% DF) is demoted to tier 1 behind specific terms.
    cjk_terms = ['"功"', '"commonword"', '"system"', '"rarealpha"', '"rarebeta"', '"raregamma"', '"raredelta"']
    plan_cjk = _high_idf_plan(store, cjk_terms, keep_k=4, min_total_assets=10)
    assert plan_cjk is not None
    assert plan_cjk[0] == ['"rarealpha"', '"rarebeta"', '"raregamma"', '"raredelta"']
    assert '"功"' not in plan_cjk[0]

    # Does not trigger below min_total_assets or when len(terms) <= keep_k.
    assert _high_idf_plan(store, full_terms, keep_k=4, min_total_assets=100) is None
    assert _high_idf_plan(store, full_terms[:4], keep_k=4, min_total_assets=10) is None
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
