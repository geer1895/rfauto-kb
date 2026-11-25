from __future__ import annotations

from pathlib import Path

from design_kb.contracts import AssetDraft
from design_kb.store import Store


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
    assert store.conn.execute("PRAGMA user_version").fetchone()[0] == 3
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
