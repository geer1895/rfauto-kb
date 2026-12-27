from __future__ import annotations

from pathlib import Path

import pytest

from conftest import build_tree, make_ingestor
from design_kb.config import RootConfig
from design_kb.search import SearchQuery, parse_where, rebuild_fts, run_search


@pytest.fixture
def store(tmp_path: Path, home: Path, data: Path):
    build_tree(data)
    store, ingestor = make_ingestor(home)
    ingestor.scan(RootConfig(name="demo", path=data, exclude=["skipme.*"]))
    return store


def _paths(hits: list[dict]) -> list[str]:
    return [item["rel_path"] for hit in hits for item in hit["files"]]


def test_free_text_finds_chinese_english_and_numbers(store) -> None:
    hits, total = run_search(store, SearchQuery(text="功分器"))
    assert total >= 1 and "2G4_wilkinson_v3/design.md" in _paths(hits)

    hits, total = run_search(store, SearchQuery(text="isolation"))
    assert total >= 1 and "2G4_wilkinson_v3/notes.txt" in _paths(hits)

    # "2.4" is a whole token: it must not match "2.40" or "12.4" documents by accident.
    hits, total = run_search(store, SearchQuery(text="2.4"))
    assert total >= 1 and all("design.md" in path or "data.csv" in path for path in _paths(hits))


def test_trailing_word_matches_by_prefix_and_unknown_terms_match_nothing(store) -> None:
    _hits, total = run_search(store, SearchQuery(text="wilkins"))
    assert total >= 1
    _hits, total = run_search(store, SearchQuery(text="wilkinson "))
    assert total >= 1
    hits, total = run_search(store, SearchQuery(text="zzz_no_such_token_zzz"))
    assert total == 0 and hits == []


def test_a_missing_word_lowers_a_hit_it_does_not_remove_it(store) -> None:
    _hits, one = run_search(store, SearchQuery(text="arm_len_mm isolation"))
    hits, every = run_search(store, SearchQuery(text="arm_len_mm isolation", min_coverage=1.0))
    assert one > 0 and every == 0 and hits == []  # no asset holds both words, but the ones holding one stay
    hits, _total = run_search(store, SearchQuery(text="arm_len_mm isolation"))
    assert all(hit["covered"]["of"] == 4 and hit["covered"]["terms"] <= 3 for hit in hits)  # arm, len, mm, isolation
    assert [hit["coverage"] for hit in hits] == sorted((hit["coverage"] for hit in hits), reverse=True)


def test_what_holds_more_of_the_question_comes_first_and_words_are_stemmed(store) -> None:
    hits, total = run_search(store, SearchQuery(text="matching isolation"))
    assert total == 2 and all(hit["covered"] == {"terms": 2, "of": 2} for hit in hits)  # notes and its one section
    assert all(path.endswith("notes.txt") for path in _paths(hits[:1]))  # one asset, two identical files

    # A passage holding one of the words comes after anything holding two, and says so.
    hits, _total = run_search(store, SearchQuery(text="isolation matching below"))
    assert [hit["covered"]["terms"] for hit in hits] == [2, 2, 1] and hits[0]["covered"]["of"] == 3
    assert all(path.endswith("notes.txt") for path in _paths(hits[:1]))
    assert any(path.endswith("design.md") for path in _paths(hits[1:]))

    # Stop words are not looked for, so they neither add to the count nor rank anything.
    hits, _total = run_search(store, SearchQuery(text="the isolation of the matching"))
    assert hits[0]["covered"] == {"terms": 2, "of": 2} and all(path.endswith("notes.txt") for path in _paths(hits[:1]))

    # Other words than the passage's: the index stems, "bundle" finds "Bundled" (and the file's own name).
    hits, total = run_search(store, SearchQuery(text="bundle"))
    assert total >= 2 and any(path.endswith("bundle.zip#readme.md") for path in _paths(hits[:1]))


def test_structured_filters_on_fields(store) -> None:
    # Plain text is cut into blocks of up to 6000 characters on paragraph boundaries,
    # so the two short paragraphs of notes.txt form a single section.
    _hits, sections = run_search(store, SearchQuery(kinds=["section"]))
    assert sections == 6
    _hits, later = run_search(
        store, SearchQuery(kinds=["section"], where=[("ordinal", "ge", "2")])
    )
    assert later == 2
    _hits, deep = run_search(store, SearchQuery(where=[("heading_path", "contains", "臂长")]))
    assert deep == 1
    _hits, md = run_search(store, SearchQuery(kinds=["document"], where=[("ext", "eq", "md")]))
    assert md == 2  # design.md and the bundled readme.md
    hits, _total = run_search(store, SearchQuery(where=[("n_chars", "le", "50")]))
    assert all(hit["fields"]["n_chars"] <= 50 for hit in hits)


def test_filters_combine_text_with_fields_and_files(store) -> None:
    hits, total = run_search(
        store,
        SearchQuery(text="description", kinds=["section"], roots=["demo"], exts=["md"]),
    )
    assert total == 1 and _paths(hits) == ["2G4_wilkinson_v3/bundle.zip#readme.md"]
    _hits, total = run_search(store, SearchQuery(text="description", exts=["txt"]))
    assert total == 0


def test_hits_point_back_to_the_source_and_carry_evidence(store) -> None:
    hits, _total = run_search(store, SearchQuery(text="below", kinds=["section"]))
    assert len(hits) == 1
    hit = hits[0]
    assert hit["files"][0]["root"] == "demo"
    assert hit["locator"].startswith("s") and hit["level"] == 3
    assert "below" in hit["snippet"]
    assert len(hit["evidence"]["text_sha256"]) == 64  # text hash, separate from the file hash
    full = store.get_asset(hit["asset_id"])
    assert full["text"].startswith("S11 below")


def test_identical_files_share_hits_that_list_both_files(store) -> None:
    hits, total = run_search(store, SearchQuery(text="isolation"))
    # Two assets (the section and its document), each held by both identical files.
    assert total == 2
    assert all(len(hit["files"]) == 2 for hit in hits)
    assert sorted(item["rel_path"] for item in hits[0]["files"]) == [
        "2G4_wilkinson_v3/copy_of_notes.txt",
        "2G4_wilkinson_v3/notes.txt",
    ]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("f0_ghz=2.4", ("f0_ghz", "eq", "2.4")),
        ("f0_ghz>=2", ("f0_ghz", "ge", "2")),
        ("params.arm_len_mm<=18", ("params.arm_len_mm", "le", "18")),
        ("template!=wilkinson", ("template", "ne", "wilkinson")),
        ("tags:section", ("tags", "contains", "section")),
    ],
)
def test_parse_where(text: str, expected: tuple[str, str, str]) -> None:
    assert parse_where(text) == expected


def test_parse_where_rejects_garbage_and_range_on_text() -> None:
    with pytest.raises(ValueError):
        parse_where("justakey")
    with pytest.raises(ValueError):
        parse_where("name>=abc")


def test_reindex_rebuilds_search_from_assets(store) -> None:
    store.conn.execute("DELETE FROM assets_fts")
    _hits, total = run_search(store, SearchQuery(text="isolation"))
    assert total == 0
    assert rebuild_fts(store) == store.conn.execute("SELECT COUNT(*) FROM assets").fetchone()[0]
    _hits, total = run_search(store, SearchQuery(text="isolation"))
    assert total == 2




def test_a_weak_pool_is_deepened_until_the_reranker_finds_something(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The shape a real library showed: the answer reached only through an alias, far down the fused order,
    and the first pool holding nothing the reranker liked (best 0.08 against 0.26 for the answer)."""
    from design_kb import search as module
    from design_kb.contracts import AssetDraft, FileRecord
    from design_kb.search import SearchQuery, hybrid_search
    from design_kb.store import Store
    from design_kb.vectors import TokenHashingEncoder, embed

    class _Needle:
        name = "needle"

        def score(self, query: str, passages: list[str]) -> list[float]:
            return [0.9 if "needle" in passage else 0.01 for passage in passages]

    library = Store.open(tmp_path / "lib.sqlite3")
    root = tmp_path / "lake"
    (root / "docs").mkdir(parents=True)
    library.upsert_root("lake", "lake", str(root), False, {})
    texts = [("answer.md", "The isolationresistor needle sits within 0.5 mm of the ports.")]
    # Twenty passages that match the alias more often than the answer does, and say nothing useful:
    # the answer is still among the alias hits, just below all of them in the fused order.
    texts += [(f"filler{i}.md", "isolationresistor " * (20 - i % 18) + f"notes on bench {i}") for i in range(20)]
    # And twenty that match the question's own words without answering it.
    texts += [(f"words{i}.md", "隔离 电阻 放置 说明 " * (3 - i % 3) + str(i)) for i in range(20)]
    drafts = []
    for name, text in texts:
        drafts.append(AssetDraft(kind="section", title=name, locator=name, text=text))
    record = FileRecord(path=root / "docs" / texts[0][0], rel_path="docs/" + texts[0][0], name=texts[0][0], ext="md",
                        size=10, mtime_ns=1, content_sha256="d" * 64, root_id="lake", root_path=root)
    answer = library.replace_assets(library.upsert_file(record), drafts, content_sha256="d" * 64,
                                    connector_id="test", connector_version="1")[0]
    library.commit()
    encoder = TokenHashingEncoder()
    embed(library, encoder, ["section"])
    query = SearchQuery(text="隔离电阻放在哪里", limit=5)
    aliases = (("隔离电阻", "isolationresistor"),)

    monkeypatch.setattr(module, "_DEEPEN_ROUNDS", 0)
    shallow, _total = hybrid_search(library, query, encoder=encoder, reranker=_Needle(), extra_synonyms=aliases)
    assert answer not in {hit["asset_id"] for hit in shallow}  # the fixed pool never reached it

    monkeypatch.setattr(module, "_DEEPEN_ROUNDS", 2)
    deep, _total = hybrid_search(library, query, encoder=encoder, reranker=_Needle(), extra_synonyms=aliases)
    assert deep[0]["asset_id"] == answer and deep[0]["rerank_score"] == 0.9
    library.close()


def test_wave8b_search_pagination_escape_and_ne_symmetry(tmp_path: Path) -> None:
    from design_kb.contracts import AssetDraft
    from design_kb.search import SearchQuery, hybrid_search, run_search
    from design_kb.store import Store

    store = Store.open(tmp_path / "s8b.sqlite3")
    store.replace_assets(
        "f1",
        [
            AssetDraft(kind="section", title="a", locator="s1", text="filter loss item 1", fields={"tag": "100%_match", "num": "5"}),
            AssetDraft(kind="section", title="b", locator="s2", text="filter loss item 2", fields={"tag": "100xmatch", "num": 5}),
            AssetDraft(kind="section", title="c", locator="s3", text="filter loss item 3", fields={"tag": "other", "num": 7}),
            AssetDraft(kind="section", title="d", locator="s4", text="filter loss item 4", fields={"tag": "plain"}),
        ],
        content_sha256="h",
        connector_id="t",
        connector_version="1",
    )
    store.commit()

    # _word_page() must NOT double-apply offset.
    page0, tot0 = hybrid_search(store, SearchQuery(text="filter loss", limit=2, offset=0), mode="word")
    page1, tot1 = hybrid_search(store, SearchQuery(text="filter loss", limit=2, offset=2), mode="word")
    assert tot0 == tot1 == 4
    assert len(page0) == 2 and len(page1) == 2
    assert {h["title"] for h in page0} | {h["title"] for h in page1} == {"a", "b", "c", "d"}

    # Out-of-range offset still returns exact total.
    empty_page, tot_oob = run_search(store, SearchQuery(text="filter loss", limit=2, offset=10))
    assert empty_page == [] and tot_oob == 4

    # contains escapes % and _ literally.
    esc_hits, esc_tot = run_search(store, SearchQuery(where=[("tag", "contains", "100%_")]))
    assert esc_tot == 1 and esc_hits[0]["title"] == "a"

    # ne is strictly symmetric with eq on numeric-as-text fields.
    eq_hits, _ = run_search(store, SearchQuery(where=[("num", "eq", "5")]))
    ne_hits, _ = run_search(store, SearchQuery(where=[("num", "ne", "5")]))
    assert {h["title"] for h in eq_hits} == {"a", "b"}
    assert {h["title"] for h in ne_hits} == {"c", "d"}
    store.close()
