from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from design_kb.cli import app
from design_kb.config import LibraryConfig
from design_kb.contracts import AssetDraft, FileRecord
from design_kb.search import SearchQuery, hybrid_search
from design_kb.store import Store
from design_kb.synonyms import expand_terms, load_library_synonyms, load_synonyms
from design_kb.vectors import TokenHashingEncoder, embed


def _seed_store(tmp_path: Path) -> Store:
    store = Store.open(tmp_path / "dkb.sqlite3")
    docs = tmp_path / "docs"
    docs.mkdir(exist_ok=True)
    store.upsert_root("docs", "docs", str(docs), False, {})
    entries = (
        (
            "permittivity.md",
            "section",
            "NRW permittivity extraction",
            "Use nrw_extract to compute eps_r dielectric permittivity from measured S11 and S21.",
        ),
        (
            "divider.md",
            "section",
            "Wilkinson divider exact match",
            "Substrate permittivity note: unrelated short check with 介电常数 exact word.",
        ),
        (
            "passivity.md",
            "section",
            "Sweep passivity tolerance",
            "Interpolating sweep enforces EnforcePassivity with PassivityErrorTolerance=1e-4.",
        ),
    )
    for rel, kind, title, body in entries:
        rec = FileRecord(
            path=docs / rel,
            rel_path=rel,
            name=rel,
            ext="md",
            size=len(body),
            mtime_ns=1,
            content_sha256=rel.ljust(64, "0")[:64],
            root_id="docs",
            root_path=docs,
        )
        fid = store.upsert_file(rec)
        store.replace_assets(
            fid,
            [AssetDraft(kind=kind, title=title, locator="s1", text=body)],
            content_sha256=rel.ljust(64, "0")[:64],
            connector_id="test",
            connector_version="1",
        )
    store.commit()
    return store


def test_expand_terms_respects_word_boundaries_and_caps() -> None:
    out = expand_terms("dkb search tool")
    # 'dkb' must NOT trigger the short ASCII alias 'dk'
    assert not out.has_expansion

    hit = expand_terms("反推基板介电常数")
    assert hit.has_expansion
    assert "eps_r" in hit.added_terms
    assert "nrw_extract" in hit.added_terms

    capped = expand_terms("介电常数 特征阻抗 反射系数", max_added=3)
    assert len(capped.added_terms) == 3

    # Trigger-span deduplication: "两节分支线耦合器" triggers 2-section group
    # and suppresses the subsumed 1-section "分支线耦合器" group.
    sec2 = expand_terms("两节分支线耦合器的特征阻抗")
    assert "branchline_2sect" in sec2.added_terms
    assert "branchline" not in sec2.added_terms
    assert "z0" in sec2.added_terms


def test_word_and_hybrid_search_use_synonyms_without_breaking_strict_matches(tmp_path: Path) -> None:
    store = _seed_store(tmp_path)
    # Without expansion, searching Chinese "无源性 误差容限" finds neither English HFSS param name
    no_exp, _ = hybrid_search(store, SearchQuery(text="无源性 误差容限", limit=5), mode="word", expand=False)
    assert not any("passivity.md" in f["rel_path"] for h in no_exp for f in h["files"])

    with_exp, _ = hybrid_search(store, SearchQuery(text="无源性 误差容限", limit=5), mode="word", expand=True)
    assert any("passivity.md" in f["rel_path"] for h in with_exp for f in h["files"])

    # min_coverage > 0 disables synonym expansion strictly
    strict, _ = hybrid_search(
        store, SearchQuery(text="无源性 误差容限", limit=5, min_coverage=1.0), mode="word", expand=True
    )
    assert strict == []

    # Exact match must stay ranked first even with expansion active
    exact_hits, _ = hybrid_search(store, SearchQuery(text="介电常数 exact word", limit=5), mode="word", expand=True)
    assert exact_hits[0]["files"][0]["rel_path"] == "divider.md"

    # Hybrid mode with vectors + alias recall (zero lexical overlap rescued cleanly)
    enc = TokenHashingEncoder()
    embed(store, enc, kinds=("section",))
    vec_off, _ = hybrid_search(
        store, SearchQuery(text="无源性 误差容限", limit=5), encoder=enc, mode="hybrid", expand=False
    )
    assert not any("passivity.md" in f["rel_path"] for h in vec_off for f in h["files"])

    vec_on, _ = hybrid_search(
        store, SearchQuery(text="无源性 误差容限", limit=5), encoder=enc, mode="hybrid", expand=True
    )
    assert vec_on[0]["files"][0]["rel_path"] == "passivity.md"

    vec_perm, _ = hybrid_search(
        store, SearchQuery(text="测量反推基板介电常数", limit=5), encoder=enc, mode="hybrid", expand=True
    )
    assert any("permittivity.md" in f["rel_path"] for h in vec_perm for f in h["files"])
    store.close()


def test_custom_synonyms_file_and_cli_flags(tmp_path: Path) -> None:
    cfg = LibraryConfig(home=tmp_path)
    syn_file = tmp_path / "custom_syn.yaml"
    syn_file.write_text("- [波导法兰, UG387 waveguide flange]\n", encoding="utf-8")
    cfg.search.query_expansion = False
    cfg.search.synonyms_file = "custom_syn.yaml"
    cfg.save()

    loaded = LibraryConfig.load(tmp_path)
    assert loaded.search.query_expansion is False
    assert loaded.search.synonyms_file == "custom_syn.yaml"
    groups = load_library_synonyms(loaded)
    assert ("波导法兰", "UG387 waveguide flange") in groups

    with pytest.raises(ValueError):
        load_synonyms(tmp_path / "missing.yaml")

    store = _seed_store(tmp_path)
    rec = FileRecord(
        path=tmp_path / "docs" / "flange.md",
        rel_path="flange.md",
        name="flange.md",
        ext="md",
        size=30,
        mtime_ns=1,
        content_sha256="f" * 64,
        root_id="docs",
        root_path=tmp_path / "docs",
    )
    fid = store.upsert_file(rec)
    store.replace_assets(
        fid,
        [AssetDraft(kind="section", title="Flange", locator="s1", text="Standard UG387 waveguide flange dimensions.")],
        content_sha256="f" * 64,
        connector_id="test",
        connector_version="1",
    )
    store.commit()
    store.close()

    runner = CliRunner()
    off_res = runner.invoke(app, ["--home", str(tmp_path), "search", "波导法兰", "--mode", "word", "--json"])
    assert off_res.exit_code == 0
    assert json.loads(off_res.stdout)["hits"] == []

    on_res = runner.invoke(
        app, ["--home", str(tmp_path), "search", "波导法兰", "--mode", "word", "--expand", "--json"]
    )
    assert on_res.exit_code == 0
    hits = json.loads(on_res.stdout)["hits"]
    assert len(hits) == 1 and hits[0]["files"][0]["rel_path"] == "flange.md"


def test_contextual_reranker_receives_kind_and_path_headers(tmp_path: Path) -> None:
    class _FakeReranker:
        name = "fake-reranker"

        def __init__(self) -> None:
            self.passages: list[str] = []

        def score(self, query: str, passages: list[str]) -> list[float]:
            self.passages = list(passages)
            return [0.9 if "capability_cards/branchline.md" in p else 0.5 for p in passages]

    store = _seed_store(tmp_path)
    docs = tmp_path / "docs"
    rel = "docs/capability_cards/branchline.md"
    rec = FileRecord(
        path=docs / "branchline.md",
        rel_path=rel,
        name="branchline.md",
        ext="md",
        size=40,
        mtime_ns=1,
        content_sha256="b" * 64,
        root_id="docs",
        root_path=docs,
    )
    fid = store.upsert_file(rec)
    store.replace_assets(
        fid,
        [AssetDraft(kind="section", title="Nominal Params", locator="s3", text="arm_len_mm=20.5 series_w_mm=1.87")],
        content_sha256="b" * 64,
        connector_id="test",
        connector_version="1",
    )
    store.commit()
    enc = TokenHashingEncoder()
    embed(store, enc, kinds=("section",))
    rr = _FakeReranker()
    hits, _ = hybrid_search(
        store,
        SearchQuery(text="nominal series arm width branchline", limit=5),
        encoder=enc,
        reranker=rr,
        mode="hybrid",
    )
    assert any("[section] capability_cards/branchline.md |" in p for p in rr.passages)
    assert hits[0]["files"][0]["rel_path"] == rel
    store.close()
