from __future__ import annotations

import os
import time
import zipfile
from pathlib import Path

import pytest

from conftest import build_tree, file_row, make_ingestor, rows, snapshot
from design_kb import registry as registry_module
from design_kb.config import IngestSettings, RootConfig
from design_kb.connectors import default_registry
from design_kb.connectors.archive import ZipExpander
from design_kb.connectors.catalog import CatalogConnector
from design_kb.connectors.tables import TableConnector
from design_kb.connectors.text import TextConnector
from design_kb.contracts import AssetDraft
from design_kb.pipeline import Ingestor
from design_kb.registry import ConnectorRegistry, build_registry
from design_kb.store import Store

FOLDER = "2G4_wilkinson_v3/"
# Files that reach a connector and succeed: five text files, one archive, five catalog-only.
OK_FIRST_SCAN = 11
# Top-level files seen per scan (skipme.log is excluded), plus four archive members.
TOP_LEVEL, MEMBERS = 9, 4


def _root(data: Path, **kwargs) -> RootConfig:
    return RootConfig(name="demo", path=data, **kwargs)


def _bump_mtime(path: Path) -> None:
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 2_000_000_000))


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_first_scan_understands_each_file_as_far_as_it_can(tmp_path: Path, home: Path, data: Path) -> None:
    build_tree(data)
    before = snapshot(data)
    store, ingestor = make_ingestor(home)
    report = ingestor.scan(_root(data, exclude=["skipme.*"]))

    assert report.ok == OK_FIRST_SCAN and report.seen == TOP_LEVEL + MEMBERS
    assert report.empty == 1 and report.degraded == 1 and report.failed == 0
    assert report.complete and report.missing == 0

    assert file_row(store, "demo", FOLDER + "design.md")["level"] == 3  # headings understood
    assert file_row(store, "demo", FOLDER + "notes.txt")["level"] == 1  # parsed only
    assert file_row(store, "demo", FOLDER + "mesh.vtu")["level"] == 0  # cataloged, not rejected
    assert file_row(store, "demo", FOLDER + "empty.md")["status"] == "empty"
    broken = file_row(store, "demo", FOLDER + "broken.zip")
    assert broken["status"] == "degraded" and broken["level"] == 0 and broken["n_assets"] == 1
    assert "BadZipFile" in broken["error"]
    assert store.get_file("demo", FOLDER + "skipme.log") is None

    member = file_row(store, "demo", FOLDER + "bundle.zip#readme.md")
    assert member["container"] == FOLDER + "bundle.zip" and member["depth"] == 1
    deep = file_row(store, "demo", FOLDER + "bundle.zip#inner.zip#deep.txt")
    assert deep["status"] == "ok" and deep["depth"] == 2
    assert store.get_file("demo", FOLDER + "bundle.zip#../evil.txt") is None
    assert not (home.parent / "evil.txt").exists()

    # A catalog entry carries the folder context and the neighbouring file names.
    fields = store.conn.execute(
        "SELECT a.fields_json FROM assets a JOIN file_assets fa ON fa.asset_id = a.asset_id "
        "JOIN files f ON f.file_id = fa.file_id WHERE f.rel_path = ?",
        (FOLDER + "mesh.vtu",),
    ).fetchone()[0]
    assert '"siblings"' in fields and "2G4_wilkinson_v3" in fields

    assert snapshot(data) == before  # the source tree was only read
    assert not (home / "tmp").exists() or not any((home / "tmp").iterdir())


def test_rescan_of_an_unchanged_tree_writes_nothing_and_loses_nothing(
    tmp_path: Path, home: Path, data: Path
) -> None:
    build_tree(data)
    store, ingestor = make_ingestor(home)
    ingestor.scan(_root(data, exclude=["skipme.*"]))
    assets_before = rows(store, "SELECT asset_id FROM assets ORDER BY asset_id")
    links_before = rows(store, "SELECT file_id, asset_id FROM file_assets ORDER BY 1, 2")

    again = ingestor.scan(_root(data, exclude=["skipme.*"]))

    assert again.ok == 0 and again.empty == 0 and again.degraded == 0
    assert again.skipped == again.seen == TOP_LEVEL + MEMBERS
    assert again.missing == 0  # regression: members of a skipped archive are not "gone"
    assert again.assets_written == 0 and again.bytes_hashed == 0
    assert rows(store, "SELECT asset_id FROM assets ORDER BY asset_id") == assets_before
    assert rows(store, "SELECT file_id, asset_id FROM file_assets ORDER BY 1, 2") == links_before
    # empty.md ("empty") and broken.zip ("degraded") are settled states, not leftovers.
    assert store.conn.execute("SELECT COUNT(*) FROM files WHERE status = 'pending'").fetchone()[0] == 0
    assert store.conn.execute("SELECT COUNT(*) FROM files WHERE status = 'ok'").fetchone()[0] == 11


def test_identical_files_share_one_set_of_assets(tmp_path: Path, home: Path, data: Path) -> None:
    build_tree(data)
    store, ingestor = make_ingestor(home)
    ingestor.scan(_root(data, exclude=["skipme.*"]))
    first = file_row(store, "demo", FOLDER + "notes.txt")
    copy = file_row(store, "demo", FOLDER + "copy_of_notes.txt")
    assert first["content_sha256"] == copy["content_sha256"]
    linked = store.conn.execute(
        "SELECT COUNT(DISTINCT asset_id) FROM file_assets WHERE file_id IN (?, ?)",
        (first["file_id"], copy["file_id"]),
    ).fetchone()[0]
    assert linked == first["n_assets"] == copy["n_assets"]


def test_changed_file_is_reextracted_and_old_assets_removed(
    tmp_path: Path, home: Path, data: Path
) -> None:
    build_tree(data)
    store, ingestor = make_ingestor(home)
    ingestor.scan(_root(data, exclude=["skipme.*"]))
    notes = data / FOLDER / "notes.txt"
    notes.write_text("Completely different content about a rat-race coupler.\n", encoding="utf-8")
    _bump_mtime(notes)

    report = ingestor.scan(_root(data, exclude=["skipme.*"]))

    assert report.ok == 1 and report.skipped == TOP_LEVEL + MEMBERS - 1
    # One section asset plus the document asset, both showing only the new paragraph.
    texts = [
        r[0] for r in store.conn.execute(
            "SELECT a.text FROM assets a JOIN file_assets fa ON fa.asset_id = a.asset_id "
            "JOIN files f ON f.file_id = fa.file_id WHERE f.rel_path = ?",
            (FOLDER + "notes.txt",),
        )
    ]
    assert texts == ["Completely different content about a rat-race coupler."] * 2


def test_same_content_with_new_timestamp_is_not_reextracted(
    tmp_path: Path, home: Path, data: Path
) -> None:
    build_tree(data)
    store, ingestor = make_ingestor(home)
    ingestor.scan(_root(data, exclude=["skipme.*"]))
    _bump_mtime(data / FOLDER / "notes.txt")

    report = ingestor.scan(_root(data, exclude=["skipme.*"]))

    assert report.ok == 0 and report.skipped == TOP_LEVEL + MEMBERS


def test_deleted_file_is_flagged_and_its_assets_dropped(
    tmp_path: Path, home: Path, data: Path
) -> None:
    build_tree(data)
    store, ingestor = make_ingestor(home)
    ingestor.scan(_root(data, exclude=["skipme.*"]))
    (data / FOLDER / "result.json").unlink()

    report = ingestor.scan(_root(data, exclude=["skipme.*"]))

    assert report.missing == 1
    gone = file_row(store, "demo", FOLDER + "result.json")
    assert gone["status"] == "missing" and gone["n_assets"] == 0
    assert store.conn.execute(
        "SELECT COUNT(*) FROM file_assets WHERE file_id = ?", (gone["file_id"],)
    ).fetchone()[0] == 0


def test_partial_scan_never_declares_files_missing(tmp_path: Path, home: Path, data: Path) -> None:
    build_tree(data)
    store, ingestor = make_ingestor(home)
    first = ingestor.scan(_root(data, exclude=["skipme.*"]), limit=1)
    assert not first.complete and first.ok == 1
    (data / FOLDER / "result.json").unlink()  # gone from disk, but never indexed so far

    second = ingestor.scan(_root(data, exclude=["skipme.*"]), limit=2)
    assert not second.complete and second.missing == 0
    assert store.conn.execute("SELECT COUNT(*) FROM files WHERE status = 'missing'").fetchone()[0] == 0

    full = ingestor.scan(_root(data, exclude=["skipme.*"]))
    assert full.complete and full.missing == 0  # result.json was never in the library


def test_dry_run_reports_without_writing(tmp_path: Path, home: Path, data: Path) -> None:
    build_tree(data)
    store, ingestor = make_ingestor(home)
    report = ingestor.scan(_root(data, exclude=["skipme.*"]), dry_run=True)
    assert report.dry_run and report.would_process == TOP_LEVEL
    assert store.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 0
    assert store.list_roots() == []


def test_newer_connector_reextracts_its_files_including_inside_unchanged_archives(
    tmp_path: Path, home: Path, data: Path
) -> None:
    build_tree(data)
    store, ingestor = make_ingestor(home)
    ingestor.scan(_root(data, exclude=["skipme.*"]))
    store.close()

    class NewTextConnector(TextConnector):
        version = "4"

    reopened = Store.open(home / "dkb.sqlite3")
    registry = build_registry((NewTextConnector(), ZipExpander(), TableConnector(), CatalogConnector()))
    report = Ingestor(reopened, registry, home).scan(_root(data, exclude=["skipme.*"]))

    # Redone: three top-level text files, the JSON record, the outer archive, the bundled
    # readme, the nested archive, the text file inside it, and the CSV table (also triggered
    # by the archive re-expansion).
    assert (report.ok, report.empty, report.degraded, report.skipped) == (9, 1, 0, 3)
    assert report.seen == TOP_LEVEL + MEMBERS and report.missing == 0
    assert file_row(reopened, "demo", FOLDER + "notes.txt")["connector_version"] == "4"
    assert file_row(reopened, "demo", FOLDER + "bundle.zip#readme.md")["connector_version"] == "4"
    assert file_row(reopened, "demo", FOLDER + "bundle.zip#inner.zip#deep.txt")["connector_version"] == "4"
    assert file_row(reopened, "demo", FOLDER + "mesh.vtu")["connector_version"] == "1"
    assert reopened.conn.execute(
        "SELECT COUNT(*) FROM files WHERE status NOT IN ('ok', 'empty', 'degraded')"
    ).fetchone()[0] == 0


def test_library_inside_the_root_is_skipped_and_root_inside_library_is_refused(
    tmp_path: Path, data: Path
) -> None:
    build_tree(data)
    home = data / "lib"
    store, ingestor = make_ingestor(home)
    report = ingestor.scan(_root(data, exclude=["skipme.*"]))
    assert store.get_file("demo", "lib/dkb.sqlite3") is None
    assert report.seen == TOP_LEVEL + MEMBERS

    with pytest.raises(ValueError, match="library folder"):
        ingestor.scan(RootConfig(name="bad", path=home))  # the library itself
    with pytest.raises(ValueError, match="library folder"):
        (home / "nested").mkdir()
        ingestor.scan(RootConfig(name="bad", path=home / "nested"))


def test_oversized_file_is_cataloged_by_name_only(tmp_path: Path, home: Path, data: Path) -> None:
    build_tree(data)
    store, ingestor = make_ingestor(home, settings=IngestSettings(max_file_mb=0))
    report = ingestor.scan(_root(data, exclude=["skipme.*"]))
    assert report.too_large == TOP_LEVEL - 1  # everything except the empty file
    assert report.seen == TOP_LEVEL  # archives are not unpacked
    big = file_row(store, "demo", FOLDER + "design.md")
    assert big["status"] == "too_large" and big["level"] == 0 and big["n_assets"] == 1
    assert big["content_sha256"] == "" and report.bytes_hashed == 0


def test_connector_crash_degrades_to_catalog_and_is_not_retried_unchanged(
    tmp_path: Path, home: Path, data: Path
) -> None:
    data.mkdir()
    (data / "a.md").write_text("hello", encoding="utf-8")

    class Angry(TextConnector):
        def extract(self, ctx):  # type: ignore[override]
            raise RuntimeError("parser exploded")
            yield  # pragma: no cover

    registry = build_registry((Angry(), ZipExpander(), CatalogConnector()))
    store, ingestor = make_ingestor(home, registry=registry)
    first = ingestor.scan(_root(data))
    assert (first.degraded, first.ok) == (1, 0)
    row = file_row(store, "demo", "a.md")
    assert row["status"] == "degraded" and "parser exploded" in row["error"]
    assert row["n_assets"] == 1  # still findable

    second = ingestor.scan(_root(data))
    assert (second.skipped, second.degraded) == (1, 0)


def test_empty_extraction_is_recorded_and_not_retried(tmp_path: Path, home: Path, data: Path) -> None:
    data.mkdir()
    (data / "a.md").write_text("", encoding="utf-8")
    store, ingestor = make_ingestor(home)
    first = ingestor.scan(_root(data))
    second = ingestor.scan(_root(data))
    assert (first.empty, first.ok) == (1, 0)
    assert (second.skipped, second.empty) == (1, 0)
    assert store.conn.execute("SELECT COUNT(*) FROM assets").fetchone()[0] == 0


def test_force_reextracts_unchanged_files(tmp_path: Path, home: Path, data: Path) -> None:
    build_tree(data)
    store, ingestor = make_ingestor(home)
    ingestor.scan(_root(data, exclude=["skipme.*"]))
    forced = ingestor.scan(_root(data, exclude=["skipme.*"]), force=True)
    assert forced.skipped == 0 and forced.ok == OK_FIRST_SCAN and forced.missing == 0
    assert store.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == TOP_LEVEL + MEMBERS


def test_member_removed_from_a_changed_archive_is_flagged(
    tmp_path: Path, home: Path, data: Path
) -> None:
    data.mkdir()
    with zipfile.ZipFile(data / "b.zip", "w") as archive:
        archive.writestr("one.txt", "one")
        archive.writestr("two.txt", "two")
    store, ingestor = make_ingestor(home)
    ingestor.scan(_root(data))
    time.sleep(0.01)
    with zipfile.ZipFile(data / "b.zip", "w") as archive:
        archive.writestr("one.txt", "one changed")

    report = ingestor.scan(_root(data))

    assert report.missing == 1
    assert file_row(store, "demo", "b.zip#two.txt")["status"] == "missing"
    assert file_row(store, "demo", "b.zip#one.txt")["status"] == "ok"


def test_python_environments_inside_a_root_are_left_out(tmp_path: Path, home: Path, data: Path) -> None:
    build_tree(data)
    for rel in ("pub_sync/ci_venv/Lib/site-packages/lib/__init__.py",
                "tools/_cleanenv+_fe1_smoke venv/Scripts/python.exe",
                "notes/environment/setup.md"):
        target = data / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x", encoding="utf-8")
    store, ingestor = make_ingestor(home)
    ingestor.scan(_root(data))
    assert store.get_file("demo", "pub_sync/ci_venv/Lib/site-packages/lib/__init__.py") is None
    assert store.get_file("demo", "tools/_cleanenv+_fe1_smoke venv/Scripts/python.exe") is None
    assert store.get_file("demo", "notes/environment/setup.md")["status"] == "ok"  # not a venv


def test_records_under_a_new_exclusion_rule_are_forgotten_not_left_missing(
    tmp_path: Path, home: Path, data: Path
) -> None:
    build_tree(data)
    scratch = data / FOLDER / "scratch/junk.txt"
    scratch.parent.mkdir()
    scratch.write_text("temporary\n", encoding="utf-8")
    store, ingestor = make_ingestor(home)
    ingestor.scan(_root(data, exclude=["skipme.*"]))
    assert store.get_file("demo", FOLDER + "scratch/junk.txt")["status"] == "ok"
    (data / FOLDER / "design.md").unlink()  # merely gone: stays on record

    report = ingestor.scan(_root(data, exclude=["skipme.*", "*/scratch/*"]))

    assert (report.missing, report.forgotten) == (1, 1)
    assert store.get_file("demo", FOLDER + "design.md")["status"] == "missing"
    assert store.get_file("demo", FOLDER + "scratch/junk.txt") is None
    assert store.conn.execute(
        "SELECT COUNT(*) FROM assets WHERE text = 'temporary'"
    ).fetchone()[0] == 0


# ------------------------------------------------- optional libraries and settings
class ReadsBetterWithALibrary(TextConnector):
    """A text connector that names a library it can do without, and a setting its output follows."""

    id = "text_with_library"
    optional = ("some_optional_library",)
    settings = ("ocr",)


def _scan(home: Path, registry: ConnectorRegistry, root: RootConfig, settings: IngestSettings | None = None):
    store = Store.open(home / "dkb.sqlite3")
    try:
        return Ingestor(store, registry, home, settings).scan(root)
    finally:
        store.close()


def _row(home: Path, rel: str, column: str = "*"):
    store = Store.open(home / "dkb.sqlite3")
    try:
        return file_row(store, "demo", rel) if column == "*" else file_row(store, "demo", rel)[column]
    finally:
        store.close()


def _text(home: Path, rel: str) -> str:
    store = Store.open(home / "dkb.sqlite3")
    try:
        return store.conn.execute(
            "SELECT a.text FROM assets a JOIN file_assets fa ON fa.asset_id = a.asset_id "
            "JOIN files f ON f.file_id = fa.file_id WHERE f.rel_path = ?", (rel,)
        ).fetchone()[0]
    finally:
        store.close()


def test_a_library_installed_later_has_unchanged_files_read_again(
    tmp_path: Path, home: Path, data: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    build_tree(data)
    installed: set[str] = set()
    monkeypatch.setattr(registry_module, "has_library", lambda name: name in installed)
    make = lambda: build_registry((ReadsBetterWithALibrary(), ZipExpander(), CatalogConnector()))  # noqa: E731
    root = _root(data, exclude=["skipme.*"])

    # Without the library the files are read, and what there was to read them with is recorded with them.
    first = _scan(home, make(), root)
    assert (first.ok, first.empty, first.degraded) == (11, 1, 1)  # as with the built-in registry
    assert _row(home, FOLDER + "notes.txt")["connector_version"] == "3+|ocr=True"

    installed.add("some_optional_library")
    second = _scan(home, make(), root)
    # The four text files again, and the archive once more for the text file inside it. Nothing else.
    assert (second.ok, second.empty, second.skipped) == (7, 1, 5)
    assert _row(home, FOLDER + "notes.txt")["connector_version"] == "3+some_optional_library|ocr=True"

    # Nothing has changed since: everything is left alone.
    third = _scan(home, make(), root)
    assert third.ok == 0 and third.skipped == TOP_LEVEL + MEMBERS

    # A setting the connector reads was changed: its files are read once more.
    fourth = _scan(home, make(), root, IngestSettings(ocr=False))
    assert (fourth.ok, fourth.empty, fourth.skipped) == (7, 1, 5)
    assert _row(home, FOLDER + "notes.txt")["connector_version"] == "3+some_optional_library|ocr=False"


def test_a_file_that_waited_at_the_catalog_is_read_once_its_library_is_installed(
    tmp_path: Path, home: Path, data: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    build_tree(data)

    class NeedsLibrary(TextConnector):
        id = "needs_library"
        optional = ("some_optional_library",)

        def accepts(self, path: Path) -> bool:
            return registry_module.has_library("some_optional_library")

        def extract(self, ctx) -> list[AssetDraft]:
            return [AssetDraft(kind="document", title=ctx.file.name, locator="root", text="read with the library")]

    installed: set[str] = set()
    monkeypatch.setattr(registry_module, "has_library", lambda name: name in installed)
    make = lambda: build_registry((NeedsLibrary(), ZipExpander(), CatalogConnector()))  # noqa: E731
    root = _root(data, exclude=["skipme.*"])

    _scan(home, make(), root)
    for rel in ("notes.txt", "bundle.zip#readme.md"):  # top level and inside the archive
        assert _row(home, FOLDER + rel)["connector_id"] == "catalog"
        assert _row(home, FOLDER + rel)["connector_version"] == "1+"
    # A file no optional library has a say on keeps the plain version.
    assert _row(home, FOLDER + "result.json")["connector_version"] == "1"

    # An unchanged scan leaves the waiting files and the archive alone.
    again = _scan(home, make(), root)
    assert again.ok == 0 and again.skipped == TOP_LEVEL + MEMBERS

    installed.add("some_optional_library")
    after = _scan(home, make(), root)
    assert after.degraded == 0 and after.failed == 0
    for rel in ("notes.txt", "bundle.zip#readme.md"):
        assert _row(home, FOLDER + rel)["connector_id"] == "needs_library"
        assert _text(home, FOLDER + rel) == "read with the library"
    assert _row(home, FOLDER + "result.json")["connector_version"] == "1"  # still nothing to read it with


def test_the_stamp_follows_a_program_named_in_the_settings(tmp_path: Path) -> None:
    from design_kb.connectors.office import LegacyOfficeConnector

    legacy = LegacyOfficeConnector()
    for settings, expected in (
        (IngestSettings(), "2+docx.openpyxl.pptx|office_converter="),
        (IngestSettings(office_converter="/opt/office/soffice"), "2+docx.openpyxl.pptx|office_converter=/opt/office/soffice"),
    ):
        # Naming the program has the old Office formats read again, whichever way they went before.
        store, ingestor = make_ingestor(tmp_path / "lib", build_registry((legacy, CatalogConnector())), settings)
        store.close()
        assert ingestor._stamp(legacy, "doc") == expected
        assert ingestor._stamp(ingestor.catalog, "doc") == "1+docx.openpyxl.pptx"


def test_root_anchored_exclusions_and_directory_pruning(
    tmp_path: Path, home: Path, data: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from design_kb import pipeline as pipeline_module

    data.mkdir()
    (data / "top.json").write_text('{"a": 1}\n', encoding="utf-8")
    (data / "_top_scratch.txt").write_text("scratch\n", encoding="utf-8")
    (data / "keep.log").write_text("keep root log when not matched\n", encoding="utf-8")
    run_dir = data / "run_01"
    run_dir.mkdir()
    (run_dir / "meta.json").write_text('{"run_id": "r1"}\n', encoding="utf-8")
    (run_dir / "_rfauto_runner.py").write_text("# runner\n", encoding="utf-8")
    noise_dir = data / "noise_dir" / "deep"
    noise_dir.mkdir(parents=True)
    (noise_dir / "junk.txt").write_text("noise\n", encoding="utf-8")
    nested_noise = run_dir / "noise_dir"
    nested_noise.mkdir()
    (nested_noise / "ok.txt").write_text("not top-level noise\n", encoding="utf-8")
    blob_dir = data / ".blob_store" / "sub"
    blob_dir.mkdir(parents=True)
    (blob_dir / "blob.bin").write_text("blob\n", encoding="utf-8")

    # First scan without /noise_dir/** so noise_dir/deep/junk.txt enters the library.
    store, ingestor = make_ingestor(home)
    ingestor.scan(_root(data, exclude=["/*.json", "/_*", ".blob_store/**"]))
    assert store.get_file("demo", "top.json") is None
    assert store.get_file("demo", "_top_scratch.txt") is None
    assert store.get_file("demo", ".blob_store/sub/blob.bin") is None
    assert store.get_file("demo", "run_01/meta.json")["status"] == "ok"
    assert store.get_file("demo", "run_01/_rfauto_runner.py")["status"] == "ok"
    assert store.get_file("demo", "noise_dir/deep/junk.txt")["status"] == "ok"
    assert store.get_file("demo", "run_01/noise_dir/ok.txt")["status"] == "ok"

    # Second scan adds /noise_dir/**: iter_dir must prune noise_dir without descending into it,
    # and _forget_left_out must drop the previously indexed record rather than mark it missing.
    scandir_calls: list[Path] = []
    real_scandir = os.scandir

    def spy_scandir(path):
        scandir_calls.append(Path(path))
        return real_scandir(path)

    monkeypatch.setattr(pipeline_module.os, "scandir", spy_scandir)
    report = ingestor.scan(_root(data, exclude=["/*.json", "/_*", ".blob_store/**", "/noise_dir/**"]))

    assert not any(p.name == "noise_dir" for p in scandir_calls if p.parent == data)
    assert not any(p.name == ".blob_store" for p in scandir_calls if p.parent == data)
    assert report.forgotten == 1
    assert report.missing == 0
    assert store.get_file("demo", "noise_dir/deep/junk.txt") is None
    assert store.get_file("demo", "run_01/noise_dir/ok.txt")["status"] == "ok"
    assert store.get_file("demo", "run_01/meta.json")["status"] == "ok"
    assert store.get_file("demo", "run_01/_rfauto_runner.py")["status"] == "ok"


def test_a_rule_that_names_a_folder_covers_it_at_any_depth(tmp_path: Path, home: Path, data: Path) -> None:
    data.mkdir()
    cache = data / "study" / "campaign" / "runs" / ".optuna"
    cache.mkdir(parents=True)
    (cache / "optuna.db").write_bytes(b"SQLite format 3\x00" + bytes(64))
    (cache / "trial.json").write_text('{"number": 7}\n', encoding="utf-8")
    _write(data / "study" / "summary.json", '{"ok": true}\n')
    store, ingestor = make_ingestor(home)
    ingestor.scan(_root(data))
    inside = ("study/campaign/runs/.optuna/optuna.db", "study/campaign/runs/.optuna/trial.json")
    assert all(store.get_file("demo", rel) is not None for rel in inside)

    # ``.optuna/**`` names a folder, not a place. The walk skips that folder wherever it is;
    # what was recorded under it before the rule goes with it, instead of staying "missing".
    report = ingestor.scan(_root(data, exclude=[".optuna/**"]))
    assert (report.forgotten, report.missing) == (len(inside), 0)
    assert all(store.get_file("demo", rel) is None for rel in inside)
    assert store.get_file("demo", "study/summary.json")["status"] == "ok"
    assert store.conn.execute("SELECT COUNT(*) FROM files WHERE status = 'missing'").fetchone()[0] == 0


def test_excluded_archive_also_forgets_its_members_at_every_depth(tmp_path: Path, home: Path, data: Path) -> None:
    data.mkdir()
    nested = data / "_nested.zip"
    with zipfile.ZipFile(nested, "w") as inner:
        inner.writestr("deep.txt", "two archives down")
    with zipfile.ZipFile(data / "bundle.zip", "w") as archive:
        archive.writestr("inside.txt", "hello from archive")
        archive.write(nested, "inner.zip")
    nested.unlink()
    store, ingestor = make_ingestor(home)
    ingestor.scan(_root(data))
    members = ("bundle.zip#inside.txt", "bundle.zip#inner.zip", "bundle.zip#inner.zip#deep.txt")
    assert [store.get_file("demo", member)["status"] for member in members] == ["ok"] * 3

    # The rule names the outermost archive only; everything that was unpacked from it goes with it.
    report = ingestor.scan(_root(data, exclude=["/*.zip"]))
    assert report.forgotten == 1 + len(members)
    assert report.missing == 0  # a member is never left behind as "missing"
    assert store.get_file("demo", "bundle.zip") is None
    assert all(store.get_file("demo", member) is None for member in members)
    assert store.conn.execute("SELECT COUNT(*) FROM files WHERE status = 'missing'").fetchone()[0] == 0


def test_a_member_is_stale_only_when_the_connector_that_read_it_changed(tmp_path: Path, home: Path, data: Path) -> None:
    build_tree(data)
    store, ingestor = make_ingestor(home)
    ingestor.scan(_root(data, exclude=["skipme.*"]))
    # Two connectors list csv: the one for S-parameter curve folders and the plain table reader.
    # The member went to the second. What is recorded for it is that connector's stamp.
    member = file_row(store, "demo", FOLDER + "bundle.zip#sub/data.csv")
    assert member["connector_id"] == "table" and member["connector_version"].startswith("2|table_max_mb=")
    store.close()

    # Nothing changed: the archive is not expanded again for it.
    reopened = Store.open(home / "dkb.sqlite3")
    again = Ingestor(reopened, default_registry(), home).scan(_root(data, exclude=["skipme.*"]))
    assert (again.ok, again.skipped) == (0, TOP_LEVEL + MEMBERS)

    # Disable the reader that took it: the member is read again, by the catalog this time.
    later = Ingestor(reopened, default_registry(disabled=["table"]), home).scan(_root(data, exclude=["skipme.*"]))
    # the archive, expanded for the member's sake, and the member itself
    assert (later.ok, later.skipped) == (2, TOP_LEVEL + MEMBERS - 2)
    member = file_row(reopened, "demo", FOLDER + "bundle.zip#sub/data.csv")
    assert member["connector_id"] == "catalog" and member["level"] == 0
    assert file_row(reopened, "demo", FOLDER + "bundle.zip#readme.md")["connector_id"] == "text"
    reopened.close()


def test_watch_roots_detects_new_file_and_ingests_incrementally(tmp_path: Path, home: Path, data: Path) -> None:
    from design_kb.config import LibraryConfig
    from design_kb.watch import watch_roots

    data.mkdir()
    (data / "first.md").write_text("# First\ninitial line\n", encoding="utf-8")
    store, _ing = make_ingestor(home)
    cfg = LibraryConfig(home=home, roots=[_root(data)])
    cfg.save()

    h1 = watch_roots(cfg, store, guard=False, max_cycles=1)
    assert len(h1) == 1 and h1[0]["scanned"][0]["ok"] == 1
    assert store.get_file("demo", "first.md")["status"] == "ok"

    # Drop a second file and run two more cycles via max_cycles=2: cycle 1 picks it up, cycle 2 skips.
    (data / "second.md").write_text("# Second\nnew simulation run note\n", encoding="utf-8")
    seen_cycles: list[dict] = []
    watch_roots(cfg, store, interval_s=0.01, guard=False, max_cycles=2, on_cycle=seen_cycles.append)
    # First cycle inside watch_roots scans both files incrementally (second.md ok=1, first.md skipped=1);
    # second cycle finds identical snapshot so scanned == [].
    assert len(seen_cycles) == 2
    assert seen_cycles[0]["scanned"][0]["ok"] == 1
    assert seen_cycles[1]["scanned"] == []
    assert store.get_file("demo", "second.md")["status"] == "ok"


def test_what_a_scan_reports_as_missing_counts_only_what_went_missing_and_stayed(tmp_path: Path, home: Path, data: Path) -> None:
    _write(data / "noise/x.txt", "scratch\n")
    _write(data / "keep/y.txt", "kept\n")
    store, ingestor = make_ingestor(home)
    ingestor.scan(_root(data))
    (data / "keep/y.txt").unlink()  # one file is really gone

    # The other falls under a new rule in the same scan: it is forgotten, and must not cancel the missing one out.
    report = ingestor.scan(_root(data, exclude=["noise/**"]))
    assert (report.forgotten, report.missing) == (1, 1)
    assert file_row(store, "demo", "keep/y.txt")["status"] == "missing"
    assert store.get_file("demo", "noise/x.txt") is None
    again = ingestor.scan(_root(data, exclude=["noise/**"]))
    assert (again.forgotten, again.missing) == (0, 0)  # nothing new: nothing reported
    store.close()


def test_a_file_inside_a_folder_its_owner_now_leaves_out_is_forgotten_not_left_missing(tmp_path: Path, home: Path, data: Path) -> None:
    class Owner(TextConnector):
        """A trigger connector that owns its folder and leaves one subfolder out on purpose."""
        id = "folder_owner"
        version = "1"
        extensions = ()
        triggers = ("owner.txt",)

        def extract(self, ctx):
            folder = ctx.file.path.parent
            ctx.claim(*(entry.name for entry in folder.iterdir() if entry.is_file() and entry.name != ctx.file.name))
            ctx.ignore_dir("cache")
            yield AssetDraft(kind="record", title="folder record", locator="root", text=ctx.read_text())

    _write(data / "cache/optuna.db", "x" * 16)
    _write(data / "a.txt", "kept file\n")
    store, ingestor = make_ingestor(home, build_registry((Owner(), TextConnector(), CatalogConnector())))
    assert ingestor.scan(_root(data)).ok == 2  # read on their own: nobody owned the folder yet

    _write(data / "owner.txt", "the owner moves in\n")
    report = ingestor.scan(_root(data))
    assert (report.ok, report.claimed, report.forgotten, report.missing) == (1, 1, 1, 0)
    assert file_row(store, "demo", "a.txt")["status"] == "claimed"
    assert store.get_file("demo", "cache/optuna.db") is None  # its folder is left out on purpose now
    store.close()
