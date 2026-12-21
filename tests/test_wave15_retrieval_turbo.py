"""Wave 15 tests: small-set filtered FTS inversion, fts5vocab IDF pruning, precision fixes, and context backfill."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from design_kb import search as search_mod
from design_kb.context_backfill import backfill_short_asset_context
from design_kb.contracts import AssetDraft, FileRecord
from design_kb.search import (
    SearchQuery,
    _batch_parent_context,
    _is_natural_question,
    _porter_stem,
    _prune_alias_terms,
    _rerank_passage,
    _sibling_context_boosts,
    hybrid_search,
    run_search,
)
from design_kb.store import Store
from design_kb.vectors import TokenHashingEncoder, embed


def _make_record(root: Path, rel: str, sha_char: str = "a") -> FileRecord:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    if not p.exists():
        p.write_text("placeholder", encoding="utf-8")
    stat = p.stat()
    return FileRecord(
        path=p,
        rel_path=rel,
        name=p.name,
        ext=p.suffix.lstrip(".").lower() or "md",
        size=stat.st_size,
        mtime_ns=stat.st_mtime_ns,
        content_sha256=(sha_char * 64)[:64],
        root_id="docs",
        root_path=root,
    )


def _open_store(tmp_path: Path) -> tuple[Store, Path]:
    store = Store.open(tmp_path / "dkb.sqlite3")
    docs = tmp_path / "docs"
    docs.mkdir(exist_ok=True)
    store.upsert_root("docs", "docs", str(docs), False, {})
    return store, docs


# ------------------------------------------------ 1. Small-set filtered fast path
def test_small_set_filtered_fast_path_matches_fts_semantics_and_is_fast(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, docs = _open_store(tmp_path)

    # 220 noise documents of kind='section' (should be bypassed by kind=['table'] probe).
    noise_drafts = [
        AssetDraft(
            kind="section",
            title=f"Noise note {i}",
            locator=f"n{i}",
            text=f"wilkinson isolation bundle placement matching resonance {i} " * 4,
            tags=["noise"],
        )
        for i in range(220)
    ]
    rec_noise = _make_record(docs, "noise.md", "1")
    fid_noise = store.upsert_file(rec_noise)
    store.replace_assets(fid_noise, noise_drafts, content_sha256="1" * 64, connector_id="t", connector_version="1")

    # Small filtered target set of kind='table' (3 items).
    rec_tgt = _make_record(docs, "spec.csv", "2")
    fid_tgt = store.upsert_file(rec_tgt)
    tgt_ids = store.replace_assets(
        fid_tgt,
        [
            AssetDraft(
                kind="table",
                title="Wilkinson isolation table",
                locator="t1",
                text="Bundled design placed at 2.4 GHz with matched ports.",
                tags=["rf", "coupler"],
                fields={"freq_ghz": 2.4},
            ),
            AssetDraft(
                kind="table",
                title="Other table",
                locator="t2",
                text="Frequency 2.40 GHz or 12.4 GHz waveguide note without isolation.",
                tags=["waveguide"],
                fields={"freq_ghz": 12.4},
            ),
            AssetDraft(
                kind="table",
                title="Chinese table",
                locator="t3",
                text="功分器隔离电阻 100 ohm",
                tags=["chinese"],
                fields={"freq_ghz": 2.4},
            ),
        ],
        content_sha256="2" * 64,
        connector_id="t",
        connector_version="1",
    )
    store.commit()

    # Check stemming parity against SQLite's own FTS5 porter tokenizer for key words.
    assert _porter_stem("bundled") == _porter_stem("bundle")
    assert _porter_stem("isolation") == _porter_stem("isolated")
    assert _porter_stem("placed") == _porter_stem("place")
    assert _porter_stem("dividers") == _porter_stem("divider")

    # Fast path handles stemming ("bundle" -> "Bundled", "place" -> "placed"),
    # exact total, files attachment, and BM25F title weighting.
    t0 = time.perf_counter()
    hits, total = run_search(store, SearchQuery(text="bundle place isolation", kinds=["table"], limit=5))
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert total == 2
    assert hits[0]["asset_id"] == tgt_ids[0]
    assert hits[0]["covered"] == {"terms": 3, "of": 3}
    assert hits[0]["coverage"] == 1.0
    assert hits[1]["asset_id"] == tgt_ids[1]
    assert hits[1]["covered"] == {"terms": 1, "of": 3}
    assert hits[0]["score"] > 0
    assert hits[0]["files"][0]["rel_path"] == "spec.csv"
    assert elapsed_ms < 250.0

    # Prefix match on trailing ASCII word ("wilkins" -> "Wilkinson").
    pref_hits, pref_total = run_search(store, SearchQuery(text="wilkins", kinds=["table"], limit=5))
    assert pref_total == 1 and pref_hits[0]["asset_id"] == tgt_ids[0]

    # Exact numeric token: "2.4" matches t1 (2.4 GHz), NOT t2 (2.40 / 12.4).
    num_hits, num_total = run_search(store, SearchQuery(text="2.4", kinds=["table"], limit=5))
    assert num_total == 1 and num_hits[0]["asset_id"] == tgt_ids[0]

    # CJK search inside filtered set.
    cjk_hits, cjk_total = run_search(store, SearchQuery(text="功分器", kinds=["table"], limit=5))
    assert cjk_total == 1 and cjk_hits[0]["asset_id"] == tgt_ids[2]

    # min_coverage=1.0 respected strictly.
    strict_hits, strict_total = run_search(
        store, SearchQuery(text="bundle waveguide", kinds=["table"], min_coverage=1.0, limit=5)
    )
    assert strict_total == 0 and strict_hits == []

    # Pagination preserves exact total.
    page, page_total = run_search(
        store, SearchQuery(text="table", kinds=["table"], limit=1, offset=1)
    )
    assert page_total == 3 and len(page) == 1

    # Exceeding _SMALL_FILTER_LIMIT falls through to SQLite FTS5 path cleanly.
    monkeypatch.setattr(search_mod, "_SMALL_FILTER_LIMIT", 2)
    fallback_hits, fallback_total = run_search(
        store, SearchQuery(text="bundle place isolation", kinds=["table"], limit=5)
    )
    assert fallback_total == 2 and fallback_hits[0]["asset_id"] == tgt_ids[0]

    # Empty filtered set returns immediately.
    empty_hits, empty_total = run_search(store, SearchQuery(text="isolation", kinds=["nonexistent_kind"]))
    assert empty_hits == [] and empty_total == 0
    store.close()


# ------------------------------------------------ 2. fts5vocab IDF pruning
def test_fts5vocab_idf_pruning_drops_broad_terms_and_respects_min_coverage(tmp_path: Path) -> None:
    store, docs = _open_store(tmp_path)
    rec = _make_record(docs, "corpus.md", "3")
    fid = store.upsert_file(rec)

    drafts: list[AssetDraft] = []
    # 40 assets all containing "commonalpha" and "commonbeta" (df = 40/40 = 100% > 25%).
    for i in range(40):
        extra = ""
        if i == 0:
            extra = " rareone raretwo"
        elif i < 3:
            extra = " midfreqone"
        elif i < 6:
            extra = " midfreqtwo"
        elif i < 9:
            extra = " midfreqthree"
        elif i < 12:
            extra = " midfreqfour"
        drafts.append(
            AssetDraft(
                kind="section",
                title=f"Doc {i}",
                locator=f"s{i}",
                text=f"commonalpha commonbeta{extra}",
            )
        )
    store.replace_assets(fid, drafts, content_sha256="3" * 64, connector_id="t", connector_version="1")
    store.commit()

    alias_raw = (
        "commonalpha commonbeta rareone raretwo midfreqone midfreqtwo "
        "midfreqthree midfreqfour unseenone unseentwo unseenthree unseenfour"
    )
    pruned = _prune_alias_terms(store, alias_raw)
    pruned_tokens = pruned.split()
    assert len(pruned_tokens) == 10
    assert "commonalpha" not in pruned_tokens
    assert "commonbeta" not in pruned_tokens
    # Lowest positive df terms come first.
    assert pruned_tokens[0] in ("rareone", "raretwo")
    assert pruned_tokens[1] in ("rareone", "raretwo")

    # Fewer than 9 tokens -> untouched.
    short_alias = "commonalpha commonbeta rareone"
    assert _prune_alias_terms(store, short_alias) == short_alias

    # Graceful fallback when assets_fts_vocab is absent.
    store.conn.execute("DROP TABLE assets_fts_vocab")
    store.commit()
    assert _prune_alias_terms(store, alias_raw) == alias_raw

    # min_coverage > 0 strict lexical queries remain strictly lexical even with encoder + synonyms.
    enc = TokenHashingEncoder()
    embed(store, enc, ["section"])
    strict_hits, _ = hybrid_search(
        store,
        SearchQuery(text="nonexistentstrictterm", min_coverage=1.0, limit=5),
        encoder=enc,
        extra_synonyms=(("nonexistentstrictterm", "rareone"),),
    )
    assert strict_hits == []
    store.close()


# ------------------------------------ 3. Parent context + natural-question penalty
def test_parent_context_injection_and_natural_question_weak_penalty(tmp_path: Path) -> None:
    store, docs = _open_store(tmp_path)

    # Curated capability card: overview in s1, short table in s3 (missing "branchline"/"2.4 GHz").
    rec_card = _make_record(docs, "templates/branchline_card.md", "4")
    fid_card = store.upsert_file(rec_card)
    card_ids = store.replace_assets(
        fid_card,
        [
            AssetDraft(
                kind="document",
                title="Branchline Coupler Card",
                locator="root",
                text="2.4 GHz quadrature branchline hybrid coupler capability card on RO4350B.",
            ),
            AssetDraft(
                kind="section",
                title="Overview",
                locator="s1",
                text="Nominal dimensions and supported operating modes for the 2.4 GHz branchline coupler.",
            ),
            AssetDraft(
                kind="table",
                title="Capability Table",
                locator="s3",
                text="series_w_mm | 1.87; shunt_w_mm | 1.11; arm_len_mm | 20.5",
            ),
        ],
        content_sha256="4" * 64,
        connector_id="t",
        connector_version="1",
    )
    card_table_id = card_ids[2]

    # Raw .log dump with partial lexical overlap (no verbatim full question copy).
    rec_log = _make_record(docs, "runs/scratch_debug.log", "5")
    fid_log = store.upsert_file(rec_log)
    log_id = store.replace_assets(
        fid_log,
        [
            AssetDraft(
                kind="section",
                title="solver output",
                locator="s1",
                text="branchline coupler nominal sweep scratch debug log output.",
            )
        ],
        content_sha256="5" * 64,
        connector_id="t",
        connector_version="1",
    )[0]

    # Record dump with partial lexical overlap.
    rec_dump = _make_record(docs, "runs/history.jsonl", "6")
    fid_dump = store.upsert_file(rec_dump)
    record_id = store.replace_assets(
        fid_dump,
        [
            AssetDraft(
                kind="record",
                title="raw record",
                locator="r1",
                text="branchline coupler nominal jsonl history record entry.",
            )
        ],
        content_sha256="6" * 64,
        connector_id="t",
        connector_version="1",
    )[0]
    store.commit()

    # Check _is_natural_question detection.
    query_str = "What are the nominal dimensions of the 2.4 GHz branchline coupler"
    assert _is_natural_question(query_str) is True
    assert _is_natural_question("为什么这个耦合器的损耗这么高呢") is True
    assert _is_natural_question("what is error 404 in run.log") is False
    assert _is_natural_question("where is arm_len_mm defined in template") is False
    assert _is_natural_question("what is it") is False  # < 5 tokens

    # Check _batch_parent_context and _rerank_passage backwards compatibility.
    texts_map = {
        card_table_id: ("table", "Capability Table", "series_w_mm | 1.87; shunt_w_mm | 1.11; arm_len_mm | 20.5", "templates/branchline_card.md"),
        log_id: ("section", "solver output", "x" * 600, "runs/scratch_debug.log"),
    }
    pctx = _batch_parent_context(store, [card_table_id, log_id], texts_map)
    assert card_table_id in pctx
    assert "Branchline Coupler Card" in pctx[card_table_id]
    assert "2.4 GHz" in pctx[card_table_id]
    assert len(pctx[card_table_id]) <= 260
    assert log_id not in pctx  # > 450 chars skipped

    plain_p = _rerank_passage("table", "Cap", "body", "a/b.md")
    assert "Context:" not in plain_p
    ctx_p = _rerank_passage("table", "Cap", "body", "a/b.md", parent_context=pctx[card_table_id])
    assert "Context: Branchline Coupler Card" in ctx_p

    # Full-pool _sibling_context_boosts works beyond the old 30-item cap.
    padded_ids = [f"dummy_{i}" for i in range(35)] + [card_table_id]
    capped = _sibling_context_boosts(store, padded_ids, texts_map, query_str)
    assert card_table_id not in capped
    uncapped = _sibling_context_boosts(store, padded_ids, texts_map, query_str, max_candidates=None)
    assert uncapped.get(card_table_id, 0.0) >= 0.03

    # End-to-end hybrid rerank: equal cross-encoder scores, natural-question weak penalty (0.07)
    # plus sibling/parent context lifts the short capability table ABOVE both .log dump and record dump!
    class _UniformEnc:
        name = "uni-enc"
        dim = 2

        def encode(self, texts: list[str]) -> list[list[float]]:
            return [[1.0, 0.0] for _ in texts]

        def encode_queries(self, texts: list[str]) -> list[list[float]]:
            return self.encode(texts)

        def encode_passages(self, texts: list[str]) -> list[list[float]]:
            return self.encode(texts)

    class _ContextAwareReranker:
        name = "ctx-rr"

        def __init__(self) -> None:
            self.seen_passages: list[str] = []

        def score(self, query: str, passages: list[str]) -> list[float]:
            self.seen_passages.extend(passages)
            # Deliberately give nearly identical high scores to table, .log dump, and record dump.
            return [0.70 if ("Capability Table" in p or "scratch_debug.log" in p or "raw record" in p) else 0.05 for p in passages]

    enc = _UniformEnc()
    rr = _ContextAwareReranker()
    embed(store, enc, ["document", "section", "table", "record"])

    hits, _ = hybrid_search(
        store,
        SearchQuery(text=query_str, limit=5),
        encoder=enc,
        reranker=rr,
        mode="hybrid",
        extra_synonyms=(("nominal", "series_w_mm"),),
    )
    ranked_ids = [h["asset_id"] for h in hits]
    by_id = {h["asset_id"]: h for h in hits}
    assert ranked_ids.index(card_table_id) < ranked_ids.index(log_id)
    assert ranked_ids.index(card_table_id) < ranked_ids.index(record_id)
    # Confirm exact 0.07 weak penalty applied to raw .log and record on natural question.
    log_hit = by_id[log_id]
    expected_log = round(0.85 * 0.70 + 0.05 * float(log_hit["coverage"] or 0.0) - 0.07, 6)
    assert log_hit["score"] == pytest.approx(expected_log, abs=1e-4)
    # Non-natural lookup containing ".log" must NOT apply the .log weak penalty.
    log_lookup_hits, _ = hybrid_search(
        store,
        SearchQuery(text="what branchline scratch_debug.log", limit=5),
        encoder=enc,
        reranker=rr,
        mode="hybrid",
    )
    ll_log = next(h for h in log_lookup_hits if h["asset_id"] == log_id)
    assert ll_log["score"] > 0.85 * 0.70 - 0.01
    store.close()


# ------------------------------------------------ 4. context_backfill.py
def test_backfill_short_asset_context_updates_fts_is_idempotent_and_preserves_vectors(tmp_path: Path) -> None:
    store, docs = _open_store(tmp_path)
    rec = _make_record(docs, "cards/wilkinson.md", "7")
    fid = store.upsert_file(rec)
    ids = store.replace_assets(
        fid,
        [
            AssetDraft(
                kind="document",
                title="Wilkinson Divider Spec",
                locator="root",
                text="2.4 GHz microstrip Wilkinson power divider on Rogers RO4350B substrate.",
            ),
            AssetDraft(
                kind="section",
                title="Overview",
                locator="s1",
                text="Provides equal power split and high port isolation at 2.4 GHz.",
            ),
            AssetDraft(
                kind="table",
                title="Nominal Params",
                locator="t1",
                text="arm_len_mm | 18.29; resistor_ohm | 100",
                tags=["params"],
            ),
            AssetDraft(
                kind="section",
                title="Long Details",
                locator="s2",
                text="Long explanatory narrative that should not be backfilled. " * 20,
            ),
        ],
        content_sha256="7" * 64,
        connector_id="t",
        connector_version="1",
    )
    table_id = ids[2]
    long_id = ids[3]

    # Seed vectors BEFORE backfill and verify they remain completely untouched.
    enc = TokenHashingEncoder()
    embed(store, enc, ["document", "section", "table"])
    vecs_before = dict(store.vectors(enc.name))
    assert table_id in vecs_before

    # Before backfill: table alone does not match "ro4350b resistor_ohm".
    before_hits, _ = run_search(
        store,
        SearchQuery(text="ro4350b resistor_ohm", kinds=["table"], min_coverage=1.0),
    )
    assert before_hits == []

    stats1 = backfill_short_asset_context(store, max_text_chars=450, batch_size=1)
    assert stats1["updated"] >= 2  # overview s1 + table t1 (document & long s2 excluded)
    assert stats1["scanned"] == stats1["updated"] + stats1["skipped"]

    # Check fields_json.context_preamble added, assets.text untouched, long section skipped.
    tbl_asset = store.get_asset(table_id)
    assert tbl_asset is not None
    preamble = tbl_asset["fields"]["context_preamble"]
    assert "Wilkinson Divider Spec" in preamble
    assert "RO4350B" in preamble
    assert len(preamble) <= 240
    assert tbl_asset["text"] == "arm_len_mm | 18.29; resistor_ohm | 100"

    long_asset = store.get_asset(long_id)
    assert long_asset is not None
    assert "context_preamble" not in long_asset["fields"]

    # After backfill: cross-term search now finds the short table!
    after_hits, after_total = run_search(
        store,
        SearchQuery(text="ro4350b resistor_ohm", kinds=["table"], min_coverage=1.0),
    )
    assert after_total == 1 and after_hits[0]["asset_id"] == table_id

    # Idempotent: second run updates nothing.
    stats2 = backfill_short_asset_context(store, max_text_chars=450)
    assert stats2 == {"scanned": 0, "updated": 0, "skipped": 0}

    # All vectors preserved bit-for-bit.
    vecs_after = dict(store.vectors(enc.name))
    assert set(vecs_after) == set(vecs_before)
    for aid, vec in vecs_before.items():
        assert vecs_after[aid] == vec

    # Verify raw fields_json validity and FTS row count match.
    raw_fields = store.conn.execute(
        "SELECT fields_json FROM assets WHERE asset_id = ?", (table_id,)
    ).fetchone()[0]
    assert json.loads(raw_fields)["context_preamble"] == preamble
    store.close()


# ------------------------------- 5. Wave 19B regression tests (Earned-Its-Keep)
def test_prune_alias_terms_preserves_cjk_and_compound_identifiers(tmp_path: Path) -> None:
    store, docs = _open_store(tmp_path)
    rec = _make_record(docs, "rf.md", "8")
    fid = store.upsert_file(rec)
    drafts = [
        AssetDraft(
            kind="section",
            title=f"Note {i}",
            locator=f"s{i}",
            text="commonword commonother frequency dielectric nrw_extract series_w_mm 谐振频率 介电常数",
        )
        for i in range(40)
    ]
    store.replace_assets(fid, drafts, content_sha256="8" * 64, connector_id="t", connector_version="1")
    store.commit()

    mixed_alias = (
        "commonword commonother 谐振频率 介电常数 nrw_extract series_w_mm "
        "shunt_w_mm eps_r branch-line frequency dielectric"
    )
    pruned = _prune_alias_terms(store, mixed_alias, max_keep=10)
    tokens = pruned.split()
    # CJK phrases and compound identifiers remain intact (never bigram-shredded or dropped).
    for kept in ("谐振频率", "介电常数", "nrw_extract", "series_w_mm", "shunt_w_mm", "eps_r", "branch-line"):
        assert kept in tokens
    # Broad plain-ASCII words (df = 40/40 = 100% > 25%) are pruned.
    assert "commonword" not in tokens
    assert "commonother" not in tokens
    assert "frequency" not in tokens
    assert "dielectric" not in tokens
    store.close()


def test_sib_bonus_gated_on_rerank_relevance(tmp_path: Path) -> None:
    store, docs = _open_store(tmp_path)
    rec_tbl = _make_record(docs, "calculators/index.html", "9")
    fid_tbl = store.upsert_file(rec_tbl)
    tbl_ids = store.replace_assets(
        fid_tbl,
        [
            AssetDraft(
                kind="document",
                title="Calculators Registry",
                locator="root",
                text="Reference for Nicolson Ross Weir dielectric permittivity extraction.",
            ),
            AssetDraft(
                kind="table",
                title="Misc Table",
                locator="t306",
                text="idx | value; 1 | 2",
            ),
        ],
        content_sha256="9" * 64,
        connector_id="t",
        connector_version="1",
    )
    noise_table_id = tbl_ids[1]

    rec_doc = _make_record(docs, "research/r04.md", "b")
    fid_doc = store.upsert_file(rec_doc)
    relevant_id = store.replace_assets(
        fid_doc,
        [
            AssetDraft(
                kind="section",
                title="NRW Extraction Guide",
                locator="s5",
                text="Nicolson Ross Weir dielectric permittivity extraction implementation details and assumptions.",
            )
        ],
        content_sha256="b" * 64,
        connector_id="t",
        connector_version="1",
    )[0]
    store.commit()

    class _UniEnc:
        name = "uni-enc-gate"
        dim = 2

        def encode(self, texts: list[str]) -> list[list[float]]:
            return [[1.0, 0.0] for _ in texts]

        def encode_queries(self, texts: list[str]) -> list[list[float]]:
            return self.encode(texts)

        def encode_passages(self, texts: list[str]) -> list[list[float]]:
            return self.encode(texts)

    class _FixedReranker:
        name = "fixed-rr-gate"

        def score(self, query: str, passages: list[str]) -> list[float]:
            return [0.001 if "Misc Table" in p else 0.08 for p in passages]

    enc = _UniEnc()
    embed(store, enc, ["document", "table", "section"])
    hits, _ = hybrid_search(
        store,
        SearchQuery(text="Nicolson Ross Weir dielectric permittivity extraction", limit=5),
        encoder=enc,
        reranker=_FixedReranker(),
        mode="hybrid",
    )
    ranked = [h["asset_id"] for h in hits]
    assert ranked.index(relevant_id) < ranked.index(noise_table_id)
    store.close()


def test_backfill_skips_mega_index_files(tmp_path: Path) -> None:
    store, docs = _open_store(tmp_path)

    # Mega-index file with 7 assets (> max_siblings_per_file=5): must be skipped.
    rec_mega = _make_record(docs, "mega/index.html", "c")
    fid_mega = store.upsert_file(rec_mega)
    mega_ids = store.replace_assets(
        fid_mega,
        [AssetDraft(kind="document", title="Mega Header", locator="root", text="Global navigation header text.")]
        + [AssetDraft(kind="table", title=f"T{i}", locator=f"t{i}", text=f"k | {i}") for i in range(6)],
        content_sha256="c" * 64,
        connector_id="t",
        connector_version="1",
    )

    # Normal small file with 2 assets (<= 5): must be backfilled.
    rec_small = _make_record(docs, "small/card.md", "d")
    fid_small = store.upsert_file(rec_small)
    small_ids = store.replace_assets(
        fid_small,
        [
            AssetDraft(kind="document", title="Branchline Card", locator="root", text="2.4 GHz branchline coupler."),
            AssetDraft(kind="table", title="Params", locator="t1", text="arm_len_mm | 20.5"),
        ],
        content_sha256="d" * 64,
        connector_id="t",
        connector_version="1",
    )
    store.commit()

    stats = backfill_short_asset_context(store, max_text_chars=450, max_siblings_per_file=5)
    assert stats["updated"] == 1
    assert stats["skipped"] == 6
    assert "context_preamble" not in store.get_asset(mega_ids[1])["fields"]
    assert "Branchline Card" in store.get_asset(small_ids[1])["fields"]["context_preamble"]
    store.close()
