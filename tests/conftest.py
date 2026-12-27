from __future__ import annotations

import logging
import zipfile
from pathlib import Path

import pytest

from design_kb.config import IngestSettings
from design_kb.connectors import default_registry
from design_kb.pipeline import Ingestor
from design_kb.store import Store


@pytest.fixture(autouse=True)
def _isolate_dkb_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Ensure tests never create or pollute a default home/root dkb.sqlite3."""
    monkeypatch.setenv("DKB_HOME", str(tmp_path / "_isolated_dkb_home"))


@pytest.fixture(autouse=True)
def _clean_logging():
    """Library loggers must not keep handlers bound to a previous test's streams."""
    logger = logging.getLogger("design_kb")
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()
    yield
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()


@pytest.fixture
def home(tmp_path: Path) -> Path:
    return tmp_path / "lib"


@pytest.fixture
def data(tmp_path: Path) -> Path:
    return tmp_path / "data"


def make_ingestor(home: Path, registry=None, settings=None) -> tuple[Store, Ingestor]:
    home.mkdir(parents=True, exist_ok=True)
    store = Store.open(home / "dkb.sqlite3")
    ingestor = Ingestor(store, registry or default_registry(), home, settings or IngestSettings())
    return store, ingestor


def build_tree(data: Path) -> None:
    """A small tree that exercises every path of the pipeline."""
    folder = data / "2G4_wilkinson_v3"
    folder.mkdir(parents=True)
    (folder / "design.md").write_text(
        "# Wilkinson 功分器\n\n2.4GHz power divider on FR-4.\n\n"
        "## 臂长\n\narm_len_mm = 18.1.\n\n## 结果\n\nS11 below -15 dB.\n",
        encoding="utf-8",
    )
    (folder / "notes.txt").write_text(
        "First paragraph about matching.\n\nSecond paragraph about isolation.\n", encoding="utf-8"
    )
    (folder / "result.json").write_text('{"s11_db": -18.5}', encoding="utf-8")
    (folder / "board.kicad_pcb").write_text("(kicad_pcb)", encoding="utf-8")
    (folder / "mesh.vtu").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\0" * 32)
    (folder / "empty.md").write_text("", encoding="utf-8")
    (folder / "broken.zip").write_bytes(b"PK\x03\x04not really a zip")
    (folder / "skipme.log").write_text("ignored by an exclude pattern\n", encoding="utf-8")
    (folder / "copy_of_notes.txt").write_text(
        "First paragraph about matching.\n\nSecond paragraph about isolation.\n", encoding="utf-8"
    )
    with zipfile.ZipFile(folder / "bundle.zip", "w") as archive:
        archive.writestr("readme.md", "# Bundled\n\nTouchstone description.\n")
        archive.writestr("sub/data.csv", "f_ghz,s11_db\n2.4,-18.5\n")
        archive.writestr("../evil.txt", "must not escape")
        nested = folder / "_nested.zip"
        with zipfile.ZipFile(nested, "w") as inner:
            inner.writestr("deep.txt", "deep text inside a nested archive\n")
        archive.write(nested, "inner.zip")
    nested.unlink()


def snapshot(root: Path) -> dict[str, tuple[int, int]]:
    """Path -> (size, mtime_ns) for every file, to prove a tree was not touched."""
    return {
        str(path.relative_to(root)): (path.stat().st_size, path.stat().st_mtime_ns)
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def rows(store: Store, sql: str, *params) -> list:
    return [dict(row) for row in store.conn.execute(sql, params)]


def file_row(store: Store, root: str, rel: str) -> dict:
    row = store.get_file(root, rel)
    assert row is not None, f"{rel} was not recorded"
    return dict(row)
