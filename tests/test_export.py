from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest

from design_kb.contracts import AssetDraft, FileRecord, Level
from design_kb.export import ExportRefused, export, select
from design_kb.search import SearchQuery, run_search
from design_kb.security import clean, learn_users, patterns_run, scan, scrub
from design_kb.store import Store

SECRET_TEXT = (
    "The run was made by alice on her laptop: C:\\Users\\alice\\work\\divider.aedt. "
    "Mail alice.smith@example-university.edu or bob@lab.internal. The licence server is 10.23.4.17 "
    "(also fe80::1ff:fe23:4567:890a), files live on \\\\labserver\\projects\\rf. "
    "api_key = sk-live-0123456789abcdef. The run took 00:00:12 and started 2026-11-25T22:08:04+08:00."
)


def store_with(tmp_path: Path, *, nda: bool = False) -> tuple[Store, dict[str, str]]:
    store = Store.open(tmp_path / "lib.sqlite3")
    store.upsert_root("open", "open", str(tmp_path / "open"), False, {})
    store.upsert_root("secret", "secret", str(tmp_path / "secret"), nda, {})
    ids = {}
    for root, name, drafts in (
        ("open", "notes.md", [
            AssetDraft(kind="document", title="notes", locator="root", text="divider notes"),
            AssetDraft(kind="section", title="how it was made", locator="p2", parent="root", text=SECRET_TEXT,
                       fields={"page": 2, "made_by": "C:\\Users\\alice", "limit": "00:00:12"}),
        ]),
        ("open", "board.vtu", [AssetDraft(kind="file", title="board.vtu", locator="root", text="board.vtu",
                                          level=Level.CATALOG)]),
        ("secret", "internal.md", [AssetDraft(kind="document", title="internal", locator="root", text="nda notes")]),
    ):
        record = FileRecord(path=tmp_path / root / name, rel_path=name, name=name, ext=name.rsplit(".", 1)[-1],
                            size=1, mtime_ns=1, content_sha256="0" * 64, root_id=root, root_path=tmp_path / root)
        made = store.replace_assets(store.upsert_file(record), drafts, content_sha256=name, connector_id="test",
                                    connector_version="1")
        ids[name] = made[-1]
    store.commit()
    return store, ids


def test_scrub_replaces_what_identifies_a_machine_or_a_person() -> None:
    cleaned = scrub(SECRET_TEXT, learn_users(SECRET_TEXT))
    for gone in ("alice", "smith", "example-university", "bob", "10.23.4.17", "fe80", "labserver", "sk-live",
                 "Users"):
        assert gone not in cleaned, gone
    assert "<user>" in cleaned and "<email>" in cleaned and "<address>" in cleaned and "<share>" in cleaned
    assert "<secret>" in cleaned and "00:00:12" in cleaned and "2026-11-25T22:08:04+08:00" in cleaned
    assert scan(cleaned) == []  # and nothing the patterns know is left
    assert {"email", "ipv4", "ipv6", "user_folder", "user_name", "secret", "windows_share", "drive_path"} <= set(
        patterns_run())
    # JSON-like values are cleaned whole, keys included; the user is learned from the whole structure,
    # so the name standing on its own in the text goes too.
    cleaned_all = clean({"made_by": "C:\\Users\\alice", "text": "made by Alice for Bob"})
    assert cleaned_all == {"made_by": "<user>", "text": "made by <user> for Bob"}
    # A clock time is not an address, and a setting's name is not a secret.
    assert scrub("api_key_env = KEY_NAME; took 12:30:45") == "api_key_env = KEY_NAME; took 12:30:45"
    assert scrub("chat_api_key_env = \"DKB_KEY\"") == "chat_api_key_env = \"DKB_KEY\""


def test_scan_lists_what_it_recognises_without_repeating_it() -> None:
    found = scan({"text": SECRET_TEXT, "time": "12:30:45", "safe": "nothing here"})
    names = {item["pattern"] for item in found}
    assert {"email", "ipv4", "ipv6", "user_folder", "user_name", "windows_share", "secret"} <= names
    assert not any(item["where"] == "time" for item in found)  # a clock time is not an address
    assert not any(item["where"] == "safe" for item in found)
    assert all("alice" not in item["sample"] and "sk-live" not in item["sample"] for item in found)
    assert scan([1, 2.5, None, True]) == []


def test_an_export_is_scrubbed_checked_and_searchable_where_it_lands(tmp_path: Path) -> None:
    store, _ids = store_with(tmp_path, nda=True)
    pack = tmp_path / "out" / "pack.zip"
    manifest = export(store, pack, title="a shareable pack")

    assert manifest["n_assets"] == 2  # the two open passages; the NDA root and the bare catalog entry stay
    assert manifest["skipped"] == {"nda_root": 1, "catalog_only": 1, "missing": 0}
    assert manifest["check"]["findings"] == 0 and manifest["check"]["forced"] is False
    with zipfile.ZipFile(pack) as box:
        names = box.namelist()
        assert names == ["manifest.json", "assets.json", "assets.md", "library.sqlite3"]
        assets = json.loads(box.read("assets.json"))
        everything = box.read("assets.json").decode("utf-8") + box.read("assets.md").decode("utf-8")
    assert "internal" not in everything and "nda notes" not in everything
    for gone in ("alice", "smith", "10.23.4.17", "labserver", "sk-live", "fe80"):
        assert gone not in everything, gone
    assert "<email>" in everything and "00:00:12" in everything
    assert {asset["kind"] for asset in assets} == {"document", "section"}

    # The small library in the pack opens elsewhere and finds the passage by words.
    target = tmp_path / "carried"
    target.mkdir()
    with zipfile.ZipFile(pack) as box:
        (target / "dkb.sqlite3").write_bytes(box.read("library.sqlite3"))
    carried = Store.open(target / "dkb.sqlite3")
    hits, total = run_search(carried, SearchQuery(text="divider licence server"))
    assert total >= 1 and any("licence" in hit["snippet"] or "licence" in hit["title"] for hit in hits)
    assert carried.list_roots()[0]["path"] == ""  # where it came from is not in the pack


def test_an_nda_root_never_leaves_even_when_named(tmp_path: Path) -> None:
    store, ids = store_with(tmp_path, nda=True)
    chosen, skipped = select(store, root="secret")
    assert chosen == [] and skipped["nda_root"] == 1
    chosen, skipped = select(store, asset_ids=[ids["internal.md"], ids["notes.md"]])
    assert [asset["title"] for asset in chosen] == ["how it was made"] and skipped["nda_root"] == 1
    chosen, skipped = select(store, asset_ids=["missing"])
    assert chosen == [] and skipped["missing"] == 1
    assert store.list_roots()[1]["nda"] == 1


def test_the_pack_is_refused_while_the_check_recognises_something(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store, _ids = store_with(tmp_path)
    pack = tmp_path / "pack.zip"
    import design_kb.export as exporter

    # Imagine a scrubber that misses mail addresses: the check must stop the pack.
    monkeypatch.setattr(exporter, "clean_and_scan", lambda value: (value, scan(value)))
    with pytest.raises(ExportRefused, match="still in the export") as caught:
        export(store, pack)
    assert "email" in str(caught.value) and "where" not in str(caught.value)  # where it is, never what it was
    assert not pack.exists() and not pack.with_suffix(".zip.part").exists()

    forced = export(store, pack, force=True)
    assert forced["check"]["forced"] is True and forced["check"]["findings"] > 0
    assert all("alice" not in json.dumps(item) for item in forced["check"]["findings_listed"])
    assert pack.is_file()


def test_selecting_by_query_takes_what_the_search_returns(tmp_path: Path) -> None:
    store, _ids = store_with(tmp_path)
    chosen, _skipped = select(store, query="divider")
    assert {asset["title"] for asset in chosen} == {"notes", "how it was made"}
    assert select(store, query="zzzzzz")[0] == []


def test_title_is_scrubbed_and_checked_with_learned_users(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store, _ids = store_with(tmp_path)
    pack = tmp_path / "title_pack.zip"
    manifest = export(store, pack, title="pack for alice at C:\\Users\\alice\\out")
    assert "alice" not in manifest["title"].lower()
    assert "<user>" in manifest["title"]

    import design_kb.export as exporter

    monkeypatch.setattr(exporter, "clean_and_scan", lambda value: (value, scan(value)))
    with pytest.raises(ExportRefused, match="title"):
        export(store, tmp_path / "refused_title.zip", title="mail owner@example.org")


def test_portable_sqlite_preserves_provenance_and_has_no_scratch_path_leaks(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "lib.sqlite3")
    store.upsert_root("alpha", "alpha", str(tmp_path / "alpha"), False, {})
    store.upsert_root("beta", "beta", str(tmp_path / "beta"), False, {})
    for root, rel, text in (
        ("alpha", "docs/a.md", "alpha wilkinson coupler"),
        ("beta", "runs/b.md", "beta matching network"),
    ):
        record = FileRecord(
            path=tmp_path / root / rel, rel_path=rel, name=Path(rel).name, ext="md",
            size=1, mtime_ns=1, content_sha256="1" * 64, root_id=root, root_path=tmp_path / root,
        )
        store.replace_assets(
            store.upsert_file(record),
            [AssetDraft(kind="document", title=Path(rel).stem, locator="root", text=text)],
            content_sha256=f"{root}:{rel}", connector_id="test", connector_version="1",
        )
    store.commit()

    pack = tmp_path / "prov.zip"
    export(store, pack, title="provenance check")
    target = tmp_path / "opened"
    target.mkdir()
    with zipfile.ZipFile(pack) as box:
        db_bytes = box.read("library.sqlite3")
        (target / "dkb.sqlite3").write_bytes(db_bytes)

    assert b"pack.json" not in db_bytes
    assert str(tmp_path).encode("utf-8") not in db_bytes
    carried = Store.open(target / "dkb.sqlite3")
    roots = {row["name"]: row["path"] for row in carried.list_roots()}
    assert roots == {"alpha": "", "beta": ""}
    files = {
        (row["root_id"], row["rel_path"])
        for row in carried.conn.execute("SELECT root_id, rel_path FROM files")
    }
    assert files == {("alpha", "docs/a.md"), ("beta", "runs/b.md")}
    carried.close()
    store.close()
