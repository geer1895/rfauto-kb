from __future__ import annotations

from pathlib import Path

from design_kb.contracts import AssetDraft
from design_kb.search import SearchQuery, run_search
from design_kb.store import SCHEMA_VERSION, Store


def _drafts(*titles: str) -> list[AssetDraft]:
    return [AssetDraft(kind="section", title=title, text=f"body of {title}") for title in titles]


def test_replace_then_detach_removes_assets_and_index_rows(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "lib.sqlite3")
    store.replace_assets("f1", _drafts("a", "b"), content_sha256="h1", connector_id="c", connector_version="1")
    assert store.conn.execute("SELECT COUNT(*) FROM assets").fetchone()[0] == 2
    assert store.conn.execute("SELECT COUNT(*) FROM assets_fts").fetchone()[0] == 2
    store.replace_assets("f1", _drafts("c"), content_sha256="h1", connector_id="c", connector_version="1")
    titles = [r[0] for r in store.conn.execute("SELECT title FROM assets")]
    assert titles == ["c"]
    assert store.conn.execute("SELECT COUNT(*) FROM assets_fts").fetchone()[0] == 1


def test_identical_files_share_assets_until_the_last_reference_goes(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "lib.sqlite3")
    first = store.replace_assets("f1", _drafts("a"), content_sha256="same", connector_id="c", connector_version="1")
    second = store.replace_assets("f2", _drafts("a"), content_sha256="same", connector_id="c", connector_version="1")
    assert first == second  # content-keyed: one asset, two files
    assert store.conn.execute("SELECT COUNT(*) FROM assets").fetchone()[0] == 1
    store.replace_assets("f1", _drafts("changed"), content_sha256="other", connector_id="c", connector_version="1")
    assert store.conn.execute("SELECT COUNT(*) FROM assets").fetchone()[0] == 2  # f2 still uses "a"
    store.replace_assets("f2", [], content_sha256="same", connector_id="c", connector_version="1")
    assert [r[0] for r in store.conn.execute("SELECT title FROM assets")] == ["changed"]


def test_get_asset_joins_back_to_every_file_that_holds_it(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "lib.sqlite3")
    store.upsert_root("r", "r", "/somewhere", False, {})
    ids = None
    for rel in ("a.md", "b/copy.md"):
        store.conn.execute(
            "INSERT INTO files (file_id, root_id, rel_path, name, ext, size, mtime_ns, content_sha256,"
            " status, scanned_at) VALUES (?, 'r', ?, ?, 'md', 1, 1, 'h', 'ok', 'now')",
            (f"id-{rel}", rel, rel.rsplit("/", 1)[-1]),
        )
        ids = store.replace_assets(
            f"id-{rel}", _drafts("shared"), content_sha256="h", connector_id="c", connector_version="1"
        )
    asset = store.get_asset(ids[0])
    assert sorted(item["rel_path"] for item in asset["files"]) == ["a.md", "b/copy.md"]
    assert asset["fields"] == {} and asset["tags"] == []


def test_the_index_is_cut_by_row_id_never_by_reading_it(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "lib.sqlite3")
    first = store.replace_assets("f1", _drafts("alpha"), content_sha256="h1", connector_id="c", connector_version="1")
    assert [tuple(row) for row in store.conn.execute("SELECT asset_id, rowid FROM fts_rows")] == [(first[0], 1)]
    second = store.replace_assets("f1", _drafts("beta"), content_sha256="h2", connector_id="c", connector_version="1")
    assert second != first
    assert [row[0] for row in store.conn.execute("SELECT asset_id FROM assets_fts")] == second  # alpha is out
    assert store.conn.execute("SELECT COUNT(*) FROM fts_rows").fetchone()[0] == 1
    # Asking the index for an asset by id makes it read every row it has: with a library of any
    # size that turned re-indexing into a quadratic job. Every statement must go by row id.
    statements: list[str] = []
    store.conn.set_trace_callback(statements.append)
    store._delete_assets(second)
    store.conn.set_trace_callback(None)
    assert any("assets_fts WHERE rowid" in statement for statement in statements)
    assert not any("assets_fts WHERE asset_id" in statement for statement in statements)
    assert store.conn.execute("SELECT COUNT(*) FROM assets_fts").fetchone()[0] == 0
    assert store.conn.execute("SELECT COUNT(*) FROM fts_rows").fetchone()[0] == 0


def test_a_library_from_before_the_row_id_table_is_brought_up_to_date(tmp_path: Path) -> None:
    path = tmp_path / "old.sqlite3"
    store = Store.open(path)
    ids = store.replace_assets("f1", _drafts("alpha", "beta"), content_sha256="h", connector_id="c",
                               connector_version="1")
    store.conn.execute("DROP TABLE fts_rows")
    store.conn.execute("PRAGMA user_version = 2")
    store.close()
    store = Store.open(path)
    assert store.conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION  # and more since, see below
    assert sorted(row[0] for row in store.conn.execute("SELECT asset_id FROM fts_rows")) == sorted(ids)
    store._delete_assets(ids[:1])
    assert [row[0] for row in store.conn.execute("SELECT asset_id FROM assets_fts")] == [ids[1]]


def test_contained_file_ids_matches_members_at_any_depth(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "lib.sqlite3")
    store.upsert_root("r", "r", "/somewhere", False, {})
    rels = ["b.zip", "b.zip#a.txt", "b.zip#inner.zip#deep.txt", "b.zipper", "bXzip#no.txt", "100%.zip#x"]
    for index, rel in enumerate(rels):
        store.conn.execute(
            "INSERT INTO files (file_id, root_id, rel_path, name, ext, size, mtime_ns, status, scanned_at)"
            " VALUES (?, 'r', ?, ?, 'x', 1, 1, 'ok', 'now')",
            (f"f{index}", rel, rel),
        )
    assert sorted(store.contained_file_ids("r", "b.zip")) == ["f1", "f2"]
    assert store.contained_file_ids("r", "100%.zip") == ["f5"]


def test_an_asset_can_be_added_to_a_file_without_disturbing_the_others(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "lib.sqlite3")
    store.upsert_root("r", "r", "/somewhere", False, {})
    store.conn.execute(
        "INSERT INTO files (file_id, root_id, rel_path, name, ext, size, mtime_ns, status, scanned_at)"
        " VALUES ('f1', 'r', 'a.md', 'a.md', 'md', 1, 1, 'ok', 'now')"
    )
    first = store.replace_assets("f1", _drafts("a", "b"), content_sha256="h", connector_id="c", connector_version="1")
    added = AssetDraft(kind="description", title="about a", text="said by a model", level=4, method="llm",
                       locator="description", evidence={"review": "rev-1"})
    extra = store.add_asset("f1", added, connector_id="review", connector_version="1", content_sha256="rev-1",
                            parent_id=first[0])
    assert len({*first, extra}) == 3
    assert sorted(row[0] for row in store.conn.execute("SELECT title FROM assets")) == ["a", "about a", "b"]
    assert store.conn.execute("SELECT n_assets FROM files WHERE file_id = 'f1'").fetchone()[0] == 3
    assert store.get_asset(extra)["files"][0]["rel_path"] == "a.md"
    assert store.conn.execute("SELECT COUNT(*) FROM assets_fts").fetchone()[0] == 3
    assert store.conn.execute("SELECT COUNT(*) FROM fts_rows").fetchone()[0] == 3


def test_promotions_are_a_persons_mark_and_survive_rescans(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "lib.sqlite3")
    ids = store.replace_assets("f1", _drafts("a", "b"), content_sha256="h", connector_id="c", connector_version="1")
    assert store.promote(ids[0], "measured, matches the spec") is True
    assert store.promote("no-such-asset") is False
    assert store.promotions() == {ids[0]: {"note": "measured, matches the spec", "at": store.promotions()[ids[0]]["at"]}}
    # The same content indexed again has the same asset ids: the mark stays on the design, not on a scan.
    again = store.replace_assets("f1", _drafts("a", "b"), content_sha256="h", connector_id="c", connector_version="1")
    assert again == ids and list(store.promotions()) == [ids[0]]
    store.replace_assets("f1", _drafts("gone"), content_sha256="x", connector_id="c", connector_version="1")
    assert store.promotions() == {}  # the design itself left the library
    store.unpromote(ids[1])  # never promoted: nothing happens


def test_reviews_hold_what_a_model_said_until_a_person_decides(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "lib.sqlite3")
    ids = store.replace_assets("f1", _drafts("a"), content_sha256="h", connector_id="c", connector_version="1")
    first = store.add_review("caption", ids[0], "m", {"caption": "a board"},
                             {"prompt_sha256": "abc", "checked": ["quote found in text"]})
    second = store.add_review("extraction", ids[0], "m", {"fields": {"substrate": "FR-4"}},
                              {"prompt_sha256": "def"}, status="rejected", reason="evidence not found in the text")
    assert store.conn.execute("SELECT status FROM reviews WHERE id IN (?, ?) ORDER BY created_at, id",
                              (first, second)).fetchall()[0][0] in ("pending", "rejected")
    pending = store.list_reviews(status="pending")
    assert [item["id"] for item in pending] == [first]
    assert pending[0]["content"] == {"caption": "a board"} and pending[0]["evidence"]["prompt_sha256"] == "abc"
    assert store.get_review(second)["reason"] == "evidence not found in the text"
    assert store.set_review_status(first, "approved") is True
    assert store.set_review_status("nope", "approved") is False
    assert [item["status"] for item in store.list_reviews()] == ["approved", "rejected"]
    # The review outlives the asset it was about: it is the record of what was asked.
    store.replace_assets("f1", [], content_sha256="h", connector_id="c", connector_version="1")
    assert len(store.list_reviews()) == 2


def test_one_vector_per_asset_and_encoder(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "lib.sqlite3")
    ids = store.replace_assets("f1", _drafts("alpha", "beta", "gamma"), content_sha256="h", connector_id="c",
                               connector_version="1")
    store.set_vector(ids[0], "e1", [1.0, 0.0])
    store.set_vector(ids[0], "e1", [0.0, 1.0])  # replaced, not doubled
    store.set_vector(ids[1], "e1", [1.0, 1.0])
    store.set_vector(ids[0], "e2", [0.5])
    assert store.vectors("e1") == [(ids[0], [0.0, 1.0]), (ids[1], [1.0, 1.0])]
    assert store.vectors("e2") == [(ids[0], [0.5])] and store.vectors("nope") == []
    assert store.assets_without_vector("e1", ["section"]) == [(ids[2], "gamma\nbody of gamma")]
    assert store.assets_without_vector("e1", ["table"]) == []
    # Re-indexing the file with one changed asset drops the other two, and their vectors with them:
    # a vector belongs to an asset that exists.
    store.replace_assets("f1", [AssetDraft(kind="section", title="alpha", text="changed")], content_sha256="x",
                         connector_id="c", connector_version="1")
    assert store.vectors("e1") == [] and store.vectors("e2") == []
    assert len(store.assets_without_vector("e1", ["section"])) == 1


def test_an_index_made_without_stemming_is_made_again_and_keeps_working(tmp_path: Path) -> None:
    path = tmp_path / "old.sqlite3"
    store = Store.open(path)
    ids = store.replace_assets(
        "f1", [AssetDraft(kind="section", title="how it is placed", text="Place the resistor near the ports.")],
        content_sha256="h", connector_id="c", connector_version="1",
    )
    # The index as schema 4 made it: no stemming.
    store.conn.executescript(
        "DROP TABLE assets_fts;"
        "CREATE VIRTUAL TABLE assets_fts USING fts5(asset_id UNINDEXED, title, body, tags);"
    )
    store.conn.execute("DELETE FROM fts_rows")
    store.conn.execute("PRAGMA user_version = 4")
    store.close()

    store = Store.open(path)
    assert store.conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert "porter" in store.conn.execute("SELECT sql FROM sqlite_master WHERE name = 'assets_fts'").fetchone()[0]
    assert [row[0] for row in store.conn.execute("SELECT asset_id FROM assets_fts")] == ids
    assert [row[0] for row in store.conn.execute("SELECT asset_id FROM fts_rows")] == ids
    hits, total = run_search(store, SearchQuery(text="placed"))  # other words than the passage's
    assert total == 1 and hits[0]["coverage"] == 1.0
    store._delete_assets(ids)  # and the remembered row ids are those of the new index
    assert store.conn.execute("SELECT COUNT(*) FROM assets_fts").fetchone()[0] == 0
    assert store.conn.execute("SELECT COUNT(*) FROM fts_rows").fetchone()[0] == 0
