from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from design_kb import guard


def _fresh(tmp_path: Path, name: str) -> Path:
    """A folder no earlier test protected: guards cannot be uninstalled."""
    folder = tmp_path / name
    folder.mkdir()
    (folder / "keep.txt").write_text("keep", encoding="utf-8")
    (folder / "sub").mkdir()
    (folder / "sub/inner.txt").write_text("inner", encoding="utf-8")
    return folder


def test_reading_still_works_and_every_kind_of_change_is_refused(tmp_path: Path) -> None:
    source = _fresh(tmp_path, "src_a")
    library = tmp_path / "lib_a"
    library.mkdir()
    (library / "x").write_text("x", encoding="utf-8")
    live = guard.install([str(source)], [str(library)])

    assert Path(source / "keep.txt").read_text(encoding="utf-8") == "keep"  # reading is fine
    assert not live.protects(str(library / "anything.sqlite3"))
    assert live.protects(str(source / "sub/inner.txt"))

    with pytest.raises(PermissionError, match="write guard"):
        (source / "new.txt").write_text("x", encoding="utf-8")
    with pytest.raises(PermissionError, match="write guard"):
        open(source / "keep.txt", "a", encoding="utf-8")
    with pytest.raises(PermissionError, match="write guard"):
        open(source / "keep.txt", "r+b")
    with pytest.raises(PermissionError, match="write guard"):
        os.open(source / "keep.txt", os.O_WRONLY)
    with pytest.raises(PermissionError, match="write guard"):
        os.remove(source / "keep.txt")
    with pytest.raises(PermissionError, match="write guard"):
        os.rename(source / "keep.txt", source / "moved.txt")
    with pytest.raises(PermissionError, match="write guard"):
        os.rename(library / "x", source / "into.txt")
    with pytest.raises(PermissionError, match="write guard"):
        os.mkdir(source / "another")
    with pytest.raises(PermissionError, match="write guard"):
        os.rmdir(source / "sub")
    with pytest.raises(PermissionError, match="write guard"):
        os.utime(source / "keep.txt", None)
    with pytest.raises(PermissionError, match="write guard"):
        shutil.rmtree(source / "sub")
    with pytest.raises(PermissionError, match="write guard"):
        shutil.copyfile(library / "x", source / "copied.txt")
    with pytest.raises(PermissionError, match="write guard"):
        os.truncate(source / "keep.txt", 0)
    with pytest.raises(PermissionError, match="write guard"):
        os.chmod(source / "keep.txt", 0o600)
    with pytest.raises(PermissionError, match="write guard"):
        os.symlink(library / "x", source / "link.txt")

    # Nothing changed: every attempt was stopped before reaching the file system.
    assert sorted(path.relative_to(source).as_posix() for path in source.rglob("*")) == [
        "keep.txt", "sub", "sub/inner.txt",
    ]
    assert "keep" in (source / "keep.txt").read_text(encoding="utf-8")
    assert len(live.blocked) == 15

    (library / "fine.txt").write_text("the library itself is writable", encoding="utf-8")


def test_a_sibling_with_the_same_prefix_is_not_protected(tmp_path: Path) -> None:
    source = _fresh(tmp_path, "src_b")
    lookalike = tmp_path / "src_b_extra"
    lookalike.mkdir()
    live = guard.install([str(source)])
    assert not live.protects(str(lookalike / "x.txt"))
    (lookalike / "x.txt").write_text("fine", encoding="utf-8")


def test_scan_with_the_guard_copies_nothing_into_the_source(tmp_path: Path) -> None:
    from conftest import build_tree, make_ingestor
    from design_kb.config import RootConfig

    data = tmp_path / "data_c"
    home = tmp_path / "lib_c"
    build_tree(data)
    guard.install([str(data)], [str(home)])
    store, ingestor = make_ingestor(home)
    report = ingestor.scan(RootConfig(name="demo", path=data))
    # Twelve files read, one empty, one unreadable archive cataloged with its reason.
    assert (report.ok, report.empty, report.failed) == (12, 1, 0)
    broken = store.get_file("demo", "2G4_wilkinson_v3/broken.zip")
    assert broken["status"] == "degraded" and "BadZipFile" in broken["error"]
    assert not any("write guard" in (row["error"] or "") for row in store.conn.execute(
        "SELECT error FROM files"
    ))  # nothing tried to write into the source, so nothing was stopped
    assert store.conn.execute("SELECT COUNT(*) FROM assets").fetchone()[0] > 10
    assert not (data / "lib").exists() and not (data / ".dkb").exists()
    assert not list(data.rglob("*.sqlite3*")) and not list(data.rglob("*.tmp"))


@pytest.mark.skipif(os.name != "posix", reason="dir_fd is POSIX-only")
def test_a_relative_name_behind_a_directory_descriptor_is_still_protected(tmp_path: Path) -> None:
    """shutil.rmtree walks with a dir_fd; the names it passes are then relative.

    Without resolving the descriptor, a guard would miss them and the walk would
    delete files it promised to protect (P-097).
    """
    source = _fresh(tmp_path, "src_fd")
    live = guard.install([str(source)], [])
    fd = os.open(source, os.O_RDONLY)
    try:
        with pytest.raises(PermissionError, match="write guard"):
            os.rmdir("sub", dir_fd=fd)
        with pytest.raises(PermissionError, match="write guard"):
            os.unlink("keep.txt", dir_fd=fd)
    finally:
        os.close(fd)
    assert live.protects(str(source / "sub"))
    assert (source / "keep.txt").is_file() and (source / "sub/inner.txt").is_file()
