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
