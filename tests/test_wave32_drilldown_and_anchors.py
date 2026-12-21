"""Wave 32A tests: cross-lingual anchor fusion, bounded sibling_drilldown, and LONG_EN FTS turbo."""

from __future__ import annotations

import math
import time
from pathlib import Path
from typing import Any

import pytest

from design_kb.contracts import AssetDraft, FileRecord
from design_kb.search import (
    SearchQuery,
    _drilldown_siblings,
    _extract_query_anchors,
    _prune_alias_terms,
    _run_search,
    explain_search,
    hybrid_search,
)
from design_kb.store import Store
from design_kb.vectors import TokenHashingEncoder, embed


def _open_store(tmp_path: Path) -> tuple[Store, Path]:
    store = Store.open(tmp_path / "kb.sqlite3")
    docs = tmp_path / "docs"
    docs.mkdir(exist_ok=True)
    store.upsert_root("docs", "docs", str(docs), False, {})
    return store, docs


def _add_doc(
    store: Store,
    docs: Path,
    rel: str,
    drafts: list[AssetDraft],
    *,
    sha_seed: str = "a",
) -> tuple[str, list[str]]:
    p = docs / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    if not p.exists():
        p.write_text("synthetic", encoding="utf-8")
    stat = p.stat()
    sha = (sha_seed.encode("utf-8").hex() * 16)[:64]
    rec = FileRecord(
        path=p,
        rel_path=rel,
        name=p.name,
        ext=p.suffix.lstrip(".").lower() or "md",
        size=stat.st_size,
        mtime_ns=stat.st_mtime_ns,
        content_sha256=sha,
        root_id="docs",
        root_path=docs,
    )
    fid = store.upsert_file(rec)
    aids = store.replace_assets(
        fid,
        drafts,
        content_sha256=sha,
        connector_id="test",
        connector_version="1.0",
    )
    store.commit()
    return fid, aids


def test_extract_query_anchors_picks_rarest_topic_terms_and_falls_back(tmp_path: Path) -> None:
    store, docs = _open_store(tmp_path)
    drafts = [
        AssetDraft(
            kind="section",
            title=f"Common note {i}",
            locator=f"s{i}",
            text="coupler series arm nominal width 2.4 ghz microstrip substrate",
        )
        for i in range(40)
    ]
    drafts.append(
        AssetDraft(
            kind="section",
            title="Special card",
            locator="s40",
            text="branchline quadrature coupler shunt arm 分支线耦合器",
        )
    )
    drafts.append(
        AssetDraft(
            kind="section",
            title="Divider card",
            locator="s41",
            text="wilkinson power divider isolation resistor 功分器",
        )
    )
    _add_doc(store, docs, "corpus.md", drafts, sha_seed="anc")

    anchors_en = _extract_query_anchors(
        store,
        "What are the nominal series and shunt arm widths of the 2.4 GHz branchline coupler",
    )
    assert anchors_en[0] == "branchline"
    assert "shunt" in anchors_en
    assert "2.4" not in anchors_en
    assert "ghz" not in anchors_en
    assert "nominal" not in anchors_en
    assert "widths" not in anchors_en

    anchors_wk = _extract_query_anchors(store, "2.4 GHz wilkinson divider nominal width")
    assert anchors_wk[0] == "wilkinson"

    anchors_zh = _extract_query_anchors(store, "分支线耦合器的名义参数是什么")
    assert anchors_zh
    assert all(len(tok) >= 2 for tok in anchors_zh)

    # Graceful fallback when fts5vocab table is absent.
    store.conn.execute("DROP TABLE assets_fts_vocab")
    store.commit()
    assert _extract_query_anchors(store, "2.4 GHz branchline coupler") == []
    store.close()


def test_prune_alias_terms_fair_round_robin_across_phrases(tmp_path: Path) -> None:
    store, docs = _open_store(tmp_path)
    drafts = [
        AssetDraft(
            kind="section",
            title=f"Doc {i}",
            locator=f"s{i}",
            text=("alpha beta gamma delta epsilon zeta " if i < 8 else "commonbroad ")
            + ("rareg1 " if i == 0 else "")
            + ("rareg2 " if i < 2 else "")
            + ("rareg3 " if i < 3 else "")
            + ("rareg4 " if i < 4 else ""),
        )
        for i in range(40)
    ]
    _add_doc(store, docs, "fair.md", drafts, sha_seed="fair")

    phrases = [
        "alpha beta gamma delta",  # noisy 4-word phrase
        "rareg2",
        "rareg3",
        "rareg4",
        "epsilon zeta",
        "rareg1",
    ]
    alias_text = " ".join(phrases)
    pruned = _prune_alias_terms(store, alias_text, max_trigger=4, max_keep=6, phrases=phrases)
    toks = pruned.split()
    assert len(toks) == 6
    # Every later single-term group gets represented despite the noisy first multi-word phrase.
    assert "rareg1" in toks
    assert "rareg2" in toks
    assert "rareg3" in toks
    assert "rareg4" in toks
    store.close()


def test_anchor_fusion_and_drilldown_lifts_short_capability_card_to_rank1(tmp_path: Path) -> None:
    """Mirrors a short capability-card table missing query freq/topology keywords."""
    store, docs = _open_store(tmp_path)

    # 90 unrelated distractors so anchor DF ratio (4 / 96 = 4.2% <= 5%) is realistic.
    distractors = [
        AssetDraft(
            kind="section",
            title=f"General RF note {i}",
            locator=f"n{i}",
            text="microstrip nominal series arm width 2.4 GHz coupler design notes",
        )
        for i in range(90)
    ]
    _add_doc(store, docs, "misc/notes.md", distractors, sha_seed="dist")

    # Competing recipe with partial lexical overlap (like a real synthesis recipe).
    _fid_rec, rec_ids = _add_doc(
        store,
        docs,
        "recipes/branchline_recipe.md",
        [
            AssetDraft(
                kind="recipe",
                title="2.4 GHz branchline coupler recipe",
                locator="r1",
                text="Synthesis recipe for the 2.4 GHz branchline coupler geometry optimization.",
            )
        ],
        sha_seed="rec1",
    )
    recipe_id = rec_ids[0]

    # Target capability card: overview in s1/s2; short nominal table in s3 lacks "2.4 GHz" and "coupler".
    _fid_card, card_ids = _add_doc(
        store,
        docs,
        "docs/capability_cards/branchline.md",
        [
            AssetDraft(
                kind="section",
                title="能力卡：branchline > 概览",
                locator="s1",
                text="2.4 GHz branchline coupler capability card overview.",
            ),
            AssetDraft(
                kind="section",
                title="能力卡：branchline > 拓扑",
                locator="s2",
                text="Quadrature 2.4 GHz branchline hybrid coupler with series and shunt arms.",
            ),
            AssetDraft(
                kind="table",
                title="能力卡：branchline > 名义参数",
                locator="s3",
                text="arm_len_mm | 20.5\nseries_w_mm | 1.87\nshunt_w_mm | 1.11",
            ),
        ],
        sha_seed="card",
    )
    target_s3_id = card_ids[2]

    # Also test a second card whose s3 has NO "branchline" even in its title (pure sibling_drilldown).
    _fid_pure, pure_ids = _add_doc(
        store,
        docs,
        "docs/capability_cards/ratrace_card.md",
        [
            AssetDraft(
                kind="section",
                title="Ratrace Overview",
                locator="s1",
                text="5.8 GHz ratrace hybrid ring coupler overview and impedance spec.",
            ),
            AssetDraft(
                kind="table",
                title="Dimensions Table",
                locator="s3",
                text="ring_radius_mm | 4.82\nport_width_mm | 1.12",
            ),
        ],
        sha_seed="pure",
    )
    pure_s3_id = pure_ids[1]

    class _TopicEnc:
        name = "topic-enc"
        dim = 3

        def _vec(self, text: str) -> list[float]:
            low = text.lower()
            v = [
                1.0 if ("branchline" in low or "分支线" in low) else 0.05,
                1.0 if ("ratrace" in low or "ring" in low) else 0.05,
                1.0 if ("2.4" in low or "5.8" in low) else 0.05,
            ]
            norm = math.sqrt(sum(x * x for x in v))
            return [x / norm for x in v]

        def encode(self, texts: list[str]) -> list[list[float]]:
            return [self._vec(t) for t in texts]

        def encode_queries(self, texts: list[str]) -> list[list[float]]:
            return self.encode(texts)

        def encode_passages(self, texts: list[str]) -> list[list[float]]:
            return self.encode(texts)

    class _ContextSensitiveReranker:
        name = "ctx-sens-rr"

        def __init__(self) -> None:
            self.seen: list[str] = []

        def score(self, query: str, passages: list[str]) -> list[float]:
            self.seen.extend(passages)
            out: list[float] = []
            for p in passages:
                if "series_w_mm" in p and "arm_len_mm" in p:
                    out.append(0.9961 if "Context:" in p else 0.8328)
                elif "ring_radius_mm" in p:
                    out.append(0.95 if "Context:" in p else 0.40)
                elif "branchline coupler recipe" in p.lower():
                    out.append(0.9638)
                else:
                    out.append(0.10)
            return out

    enc = _TopicEnc()
    embed(store, enc, ("section", "table", "recipe"))
    rr = _ContextSensitiveReranker()

    q = SearchQuery(
        text="What are the nominal series and shunt arm widths of the 2.4 GHz branchline coupler",
        limit=5,
    )
    ex = explain_search(store, q, encoder=enc, reranker=rr, mode="hybrid")
    assert set(ex["xray"]["pruned_aliases"][:2]) == {"branchline", "shunt"}
    assert ex["hits"][0]["asset_id"] == target_s3_id
    assert ex["hits"][0]["rerank_score"] == pytest.approx(0.9961, abs=1e-4)
    assert any("series_w_mm" in p and "Context:" in p for p in rr.seen)
    assert "drilled_siblings" in ex["xray"]
    assert ex["xray"]["candidates"][0]["asset_id"] == target_s3_id
    assert ex["xray"]["candidates"][0]["sib_bonus"] > 0.0
    assert recipe_id in [h["asset_id"] for h in ex["hits"]]

    # Verify pure sibling_drilldown pulls in ratrace Dimensions Table (missing "ratrace"/"5.8" in title/body
    # and not in initial top recall when distractors also contain "dimensions").
    _add_doc(
        store,
        docs,
        "misc/dims.md",
        [
            AssetDraft(
                kind="section",
                title=f"Generic dimensions {i}",
                locator=f"d{i}",
                text=f"dimensions reference note 5.8 GHz ratrace hybrid {i}",
            )
            for i in range(15)
        ],
        sha_seed="dims",
    )
    rr2 = _ContextSensitiveReranker()
    q_pure = SearchQuery(text="5.8 GHz ratrace hybrid dimensions", limit=5)
    ex_on = explain_search(
        store, q_pure, encoder=enc, reranker=rr2, mode="hybrid", expand=False, sibling_drilldown=True
    )
    assert ex_on["xray"]["drilled_siblings"] >= 1
    assert ex_on["hits"][0]["asset_id"] == pure_s3_id

    # With sibling_drilldown=False, no siblings are drilled and Context: is not injected.
    rr3 = _ContextSensitiveReranker()
    ex_off = explain_search(
        store, q_pure, encoder=enc, reranker=rr3, mode="hybrid", expand=False, sibling_drilldown=False
    )
    assert ex_off["xray"]["drilled_siblings"] == 0
    assert all("Context:" not in p for p in rr3.seen)
    store.close()


def test_drilldown_p112_mega_index_guard_bounds_and_filters(tmp_path: Path) -> None:
    store, docs = _open_store(tmp_path)

    # Mega-index file: 30 sections (> 25) -> MUST NOT be drilled into!
    mega_drafts = [
        AssetDraft(
            kind="section",
            title=f"Mega item {i}",
            locator=f"m{i}",
            text="omegacard special overview" if i == 0 else f"omegacard table parameters width {i}",
        )
        for i in range(30)
    ]
    _fid_mega, mega_ids = _add_doc(store, docs, "index/mega.md", mega_drafts, sha_seed="mega")

    # Small structured file: 5 siblings -> capped at max_per_file=2!
    small_drafts = [
        AssetDraft(
            kind="section",
            title="Alpha overview",
            locator="s0",
            text="alphacard overview spec",
        ),
        *[
            AssetDraft(
                kind="table",
                title=f"Alpha parameters {i}",
                locator=f"s{i}",
                text=f"alphacard nominal width series_{i}_mm",
            )
            for i in range(1, 5)
        ],
    ]
    _fid_small, small_ids = _add_doc(store, docs, "cards/alpha.md", small_drafts, sha_seed="smal")

    # Second small file to verify max_total=4 across files (2 + 2 = 4).
    small2_drafts = [
        AssetDraft(
            kind="section",
            title="Beta overview",
            locator="s0",
            text="betacard overview spec",
        ),
        *[
            AssetDraft(
                kind="table",
                title=f"Beta parameters {i}",
                locator=f"s{i}",
                text=f"betacard nominal width shunt_{i}_mm",
            )
            for i in range(1, 4)
        ],
    ]
    _fid_small2, small2_ids = _add_doc(store, docs, "cards/beta.md", small2_drafts, sha_seed="sml2")

    # Third small file to verify total cap of 4.
    small3_drafts = [
        AssetDraft(
            kind="section",
            title="Gamma overview",
            locator="s0",
            text="gammacard overview spec",
        ),
        AssetDraft(
            kind="table",
            title="Gamma parameters",
            locator="s1",
            text="gammacard nominal width extra_mm",
        ),
    ]
    _fid_small3, small3_ids = _add_doc(store, docs, "cards/gamma.md", small3_drafts, sha_seed="sml3")

    texts_map: dict[str, tuple[str, str, str, str]] = {}
    drilled = _drilldown_siblings(
        store,
        [mega_ids[0], small_ids[0], small2_ids[0], small3_ids[0]],
        query_text="nominal width parameters",
        expanded_terms=["series_1_mm", "shunt_1_mm"],
        already_seen={mega_ids[0], small_ids[0], small2_ids[0], small3_ids[0]},
        allowed_ids=None,
        texts_map=texts_map,
        clusters={},
    )
    assert len(drilled) <= 4
    mega_set = set(mega_ids)
    assert not any(aid in mega_set for aid in drilled), "P-112 violation: drilled into mega-index file!"
    assert sum(1 for aid in drilled if aid in small_ids) <= 2
    assert sum(1 for aid in drilled if aid in small2_ids) <= 2

    # Structured filter (allowed_ids) must be strictly respected.
    only_docs = _drilldown_siblings(
        store,
        [small_ids[0]],
        query_text="nominal width parameters",
        expanded_terms=[],
        already_seen={small_ids[0]},
        allowed_ids=set(),  # nothing allowed
        texts_map={},
        clusters={},
    )
    assert only_docs == []
    store.close()


def test_long_en_fts_turbo_fast_and_exact_total_with_count_total(tmp_path: Path) -> None:
    store, docs = _open_store(tmp_path)
    drafts = []
    for i in range(2500):
        extra = ""
        if i % 3 == 0:
            extra += " series shunt"
        if i % 2 == 0:
            extra += " nominal width arm"
        if i % 5 == 0:
            extra += " coupler ghz"
        if i % 100 == 0:
            extra += " branchline"
        if i == 42:
            extra += " branchline series shunt arm width nominal 2.4 ghz coupler"
        drafts.append(
            AssetDraft(
                kind="section",
                title=f"RF note {i}",
                locator=f"s{i}",
                text=f"design substrate loss impedance frequency note {i}{extra}",
            )
        )
    _fid, aids = _add_doc(store, docs, "corpus/bulk.md", drafts, sha_seed="bulk")

    q = SearchQuery(
        text="What are the nominal series and shunt arm widths of the 2.4 GHz branchline coupler",
        limit=20,
    )
    meta: dict[str, Any] = {}
    t0 = time.perf_counter()
    hits, total = _run_search(store, q, count_total=True, _fts_meta=meta)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert meta["fts_stage"] == "stage1_high_idf"
    assert elapsed_ms < 100.0, f"LONG_EN FTS took {elapsed_ms:.1f} ms (expected < 100 ms)"
    assert hits and hits[0]["asset_id"] == aids[42]
    assert hits[0]["coverage"] == 1.0

    expr = " OR ".join(meta["fts_narrow_terms"])
    expected_total = int(
        store.conn.execute("SELECT COUNT(*) FROM assets_fts WHERE assets_fts MATCH ?", (expr,)).fetchone()[0]
    )
    assert total == expected_total
    store.close()


def test_hybrid_search_no_reranker_stays_compatible_and_records_xray(tmp_path: Path) -> None:
    store, docs = _open_store(tmp_path)
    _add_doc(
        store,
        docs,
        "docs/wilkinson.md",
        [
            AssetDraft(
                kind="section",
                title="Wilkinson divider",
                locator="s1",
                text="2.4 GHz Wilkinson power divider with 100 ohm isolation resistor.",
            )
        ],
        sha_seed="wk01",
    )
    enc = TokenHashingEncoder()
    embed(store, enc, ("section",))
    ex = explain_search(store, SearchQuery(text="wilkinson isolation", limit=5), encoder=enc, mode="hybrid")
    assert ex["xray"]["drilled_siblings"] == 0
    assert ex["hits"]
    # Legacy hybrid_search call without sibling_drilldown kwarg works identically.
    plain_hits, plain_total = hybrid_search(store, SearchQuery(text="wilkinson isolation", limit=5), encoder=enc)
    assert plain_total == ex["total"]
    assert [h["asset_id"] for h in plain_hits] == [h["asset_id"] for h in ex["hits"]]
    store.close()


def test_wave32_patch_anchors_concise_aliases_stage1_and_drilldown_floor(tmp_path: Path) -> None:
    from design_kb.search import (
        _ANCHOR_MAX_TERMS,
        _DRILLDOWN_MIN_RERANK,
        _STAGE1_FAST_MIN_SUM_DF,
        _high_idf_plan,
        _run_alias_bm25_search,
    )
    from design_kb.textutil import match_terms

    assert _ANCHOR_MAX_TERMS == 3
    assert _DRILLDOWN_MIN_RERANK == 0.15
    assert _STAGE1_FAST_MIN_SUM_DF == 3000

    store, docs = _open_store(tmp_path)
    drafts = []
    for i in range(2100):
        extra = ""
        if i % 5 == 0:
            extra += " broadtok"
        if i % 6 == 0:
            extra += " midtok"
        if i % 10 == 0:
            extra += " alpha beta gamma delta"
        if i % 20 == 0:
            extra += " epsilon"
        if i % 50 == 0:
            extra += " wilkinson"
        if i % 60 == 0:
            extra += " hairpin"
        if i == 7:
            extra = " branchline wilkinson hairpin series_w_mm 名义参数 shunt_w_mm alpha beta gamma delta epsilon broadtok"
        drafts.append(
            AssetDraft(
                kind="section",
                title=f"Item {i}",
                locator=f"s{i}",
                text=f"rf circuit note {i}{extra}",
            )
        )
    _fid, aids = _add_doc(store, docs, "corpus/patch.md", drafts, sha_seed="patch")

    # 1. _high_idf_plan triggers stage1_high_idf on >6-term query and drops broadtok.
    terms = match_terms("alpha beta gamma delta epsilon broadtok midtok")
    plan = _high_idf_plan(store, terms)
    assert plan is not None
    assert '"broadtok"' not in plan[0]

    # 2. Concise CJK and '_' identifiers rank ahead of long CJK phrases in _prune_alias_terms,
    #    and case-insensitive duplicate tokens are collapsed.
    pruned = _prune_alias_terms(
        store,
        "分支线耦合器超长短语 名义参数 series_w_mm 并联支臂线宽示例",
        max_trigger=2,
        max_keep=2,
        phrases=["分支线耦合器超长短语", "名义参数", "series_w_mm", "并联支臂线宽示例"],
    )
    assert pruned.split() == ["名义参数", "series_w_mm"]
    deduped = _prune_alias_terms(store, "rogers 4350b 70.7ohm 4350B", max_trigger=1, max_keep=5)
    assert [t.lower() for t in deduped.split()].count("4350b") == 1

    # 3. _run_alias_bm25_search returns None for short (<= 6 terms) queries and finds target for 7..36 terms.
    assert _run_alias_bm25_search(store, "rogers 4350b", limit=10) is None
    alias_hits = _run_alias_bm25_search(store, "branchline 名义参数 series_w_mm shunt_w_mm", limit=10)
    assert alias_hits is not None and alias_hits[0]["asset_id"] == aids[7]

    # 4. _extract_query_anchors returns up to 3 rarest positive-DF topic anchors.
    anchors = _extract_query_anchors(store, "branchline wilkinson hairpin alpha beta gamma broadtok")
    assert len(anchors) == 3
    assert anchors[0] == "branchline"

    # 5. Low-DF Stage-1 query with count_total=True keeps exact coverage CTE ordering.
    meta: dict[str, Any] = {}
    hits, total = _run_search(store, SearchQuery(text="alpha beta gamma delta epsilon broadtok midtok", limit=5), count_total=True, _fts_meta=meta)
    assert meta["fts_stage"] == "stage1_high_idf"
    assert total >= len(hits) > 0
    assert hits[0]["coverage"] >= hits[-1]["coverage"]

    # 6. Drilled sibling below rerank floor (0.15) is dropped from final results.
    s_store, s_docs = _open_store(tmp_path / "drill")
    _fid2, s_aids = _add_doc(
        s_store,
        s_docs,
        "cards/test.md",
        [
            AssetDraft(kind="section", title="Overview", locator="s1", text="specialchip coupler 2.4 GHz overview."),
            AssetDraft(kind="section", title="Nominal params", locator="s2", text="specialchip nominal table."),
        ],
        sha_seed="drillfloor",
    )
    enc = TokenHashingEncoder()
    embed(s_store, enc, ("section",))

    class LowDrillReranker:
        name = "low-drill-rr"

        def score(self, _query: str, passages: list[str]) -> list[float]:
            return [0.05 if "Nominal params" in p else 0.80 for p in passages]

    res = explain_search(
        s_store,
        SearchQuery(text="specialchip coupler", limit=5),
        encoder=enc,
        reranker=LowDrillReranker(),
        mode="hybrid",
        sibling_drilldown=True,
    )
    assert s_aids[0] in [h["asset_id"] for h in res["hits"]]
    # Because s2 got rerank score 0.05 < 0.15, if drilled it must be excluded from reranked hits.
    if res["xray"]["drilled_siblings"] > 0:
        assert all(
            c["asset_id"] != s_aids[1] or c["rerank_raw"] is None
            for c in res["xray"]["candidates"]
        )
    s_store.close()
    store.close()
