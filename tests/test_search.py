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
