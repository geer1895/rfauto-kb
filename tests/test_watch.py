from __future__ import annotations

import os
from pathlib import Path

from design_kb.config import RootConfig
from design_kb.watch import root_snapshot


def test_root_snapshot_detects_rename_and_excludes_library_home(tmp_path: Path) -> None:
    root_dir = tmp_path / "root"
    root_dir.mkdir()
    lib_dir = root_dir / "inside_lib"
    lib_dir.mkdir()
    (lib_dir / "dkb.sqlite3").write_bytes(b"changing")
    a = root_dir / "a.txt"
    a.write_text("hello", encoding="utf-8")
    stat_a = a.stat()

    root = RootConfig(name="r", path=root_dir)
    s1 = root_snapshot(root, set(), skip_inside=(lib_dir,))

    # Changing a file inside skip_inside must NOT change snapshot.
    (lib_dir / "dkb.sqlite3").write_bytes(b"changing-a-lot-more-data")
    s2 = root_snapshot(root, set(), skip_inside=(lib_dir,))
    assert s1 == s2

    # Renaming a file with identical size and mtime MUST change snapshot.
    b = root_dir / "b.txt"
    a.rename(b)
    os.utime(b, ns=(stat_a.st_atime_ns, stat_a.st_mtime_ns))
    s3 = root_snapshot(root, set(), skip_inside=(lib_dir,))
    assert s3 != s1
