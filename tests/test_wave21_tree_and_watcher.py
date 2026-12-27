"""Tests for Wave 21B: hierarchical document tree index and live LibraryWatcher."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from design_kb.config import LibraryConfig, RootConfig
from design_kb.contracts import AssetDraft, FileRecord
from design_kb.store import STATUS_MISSING, STATUS_OK, Store
from design_kb.watcher import LibraryWatcher


def _seed_file(
    store: Store,
    root_dir: Path,
    rel_path: str,
    drafts: list[AssetDraft],
    *,
    root_id: str = "docs",
    sha: str = "sha-doc-1",
) -> str:
    store.upsert_root(root_id, root_id, str(root_dir), False, {})
    rec = FileRecord(
        path=root_dir / rel_path,
        rel_path=rel_path,
        name=Path(rel_path).name,
        ext=Path(rel_path).suffix.lstrip(".").lower(),
        size=1234,
        mtime_ns=1_700_000_000_000_000_000,
        content_sha256=sha,
        root_id=root_id,
        root_path=root_dir,
    )
    file_id = store.upsert_file(rec)
    ids = store.replace_assets(
        file_id,
        drafts,
        content_sha256=sha,
        connector_id="test_conn",
        connector_version="1",
    )
    store.finish_file(
        file_id,
        status=STATUS_OK,
        connector_id="test_conn",
        connector_version="1",
        level=2,
        n_assets=len(ids),
    )
    store.commit()
    return file_id


def _make_sample_tree_store(tmp_path: Path) -> tuple[Store, str, str]:
    db_path = tmp_path / "lib" / "dkb.sqlite3"
    root_dir = tmp_path / "docs_root"
    root_dir.mkdir(parents=True, exist_ok=True)
    store = Store.open(db_path)

    long_body = (
        "The microstrip patch operates at 2.45 GHz with a return loss of -18.5 dB "
        "and a peak gain of 6.2 dBi on a 50 Ω feedline. "
        "Substrate thickness is 0.8 mm and patch length is 38.4 mm. "
        + ("Additional verified measurement notes from the test bench. " * 6)
    )
    drafts_hp = [
        AssetDraft(
            kind="doc_section",
            title="1. Design > 1.1 Overview",
            text="Target band is 2.4 GHz to 2.5 GHz with 50 ohm input impedance.",
            fields={"heading_path": ["1. Design", "1.1 Overview"], "ordinal": 0},
            locator="sec:1.1",
            level=2,
            method="test",
        ),
        AssetDraft(
            kind="doc_section",
            title="1. Design > 1.2 Patch Geometry",
            text=long_body,
            fields={"heading_path": ["1. Design", "1.2 Patch Geometry"], "ordinal": 1},
            locator="sec:1.2",
            level=2,
            method="test",
        ),
        AssetDraft(
            kind="doc_section",
            title="1. Design > 1.2 Patch Geometry",
            text="Harmonic suppression checked at 4900 MHz with -22 dB rejection and 1.2 mm slot.",
            fields={"heading_path": ["1. Design", "1.2 Patch Geometry"], "ordinal": 2},
            locator="sec:1.2#p2",
            level=2,
            method="test",
        ),
        AssetDraft(
            kind="doc_section",
            title="2. Summary",
            text="Prototype achieved -15.0 dB S11 across 2450 MHz center.",
            fields={"heading_path": ["2. Summary"], "ordinal": 3},
            locator="sec:2",
            level=2,
            method="test",
        ),
    ]
    fid_hp = _seed_file(store, root_dir, "antenna/patch_report.md", drafts_hp, sha="sha-hp-1")

    drafts_fallback = [
        AssetDraft(
            kind="doc_section",
            title="Chapter A > Section B > Subsection C",
            text="Fallback heading parsed from title delimiter at 10 GHz and -12 dB.",
            fields={},
            locator="p:1",
            level=2,
            method="test",
        ),
    ]
    fid_fb = _seed_file(store, root_dir, "filters/fallback_doc.md", drafts_fallback, sha="sha-fb-1")
    return store, fid_hp, fid_fb


def _write_text_and_bump_mtime(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    st = path.stat()
    new_ns = max(st.st_mtime_ns + 2_000_000_000, time.time_ns())
    os.utime(path, ns=(new_ns, new_ns))


def _write_sample_s2p(path: Path) -> None:
    content = (
        "! Synthetic 2-port S-parameter file\n"
        "# GHz S dB R 50\n"
        "2.0 -5.0 0.0 -2.0 0.0 -2.0 0.0 -5.0 0.0\n"
        "2.45 -20.0 0.0 -0.5 0.0 -0.5 0.0 -20.0 0.0\n"
        "3.0 -6.0 0.0 -1.8 0.0 -1.8 0.0 -6.0 0.0\n"
    )
    _write_text_and_bump_mtime(path, content)


def test_library_watcher_lifecycle_and_incremental_events(tmp_path: Path) -> None:
    root_dir = tmp_path / "watched_root"
    root_dir.mkdir(parents=True, exist_ok=True)
    home_dir = tmp_path / "lib_home"

    _write_text_and_bump_mtime(root_dir / "initial.md", "# Initial\n\nPatch at 2.4 GHz.\n")
    _write_text_and_bump_mtime(root_dir / "ignore_me.tmp", "excluded content")
    _write_text_and_bump_mtime(root_dir / "scratch" / "skip.md", "excluded dir content")

    cfg = LibraryConfig(
        home=home_dir,
        roots=[
            RootConfig(
                name="lab",
                path=root_dir,
                exclude=["*.tmp", "scratch/**"],
            )
        ],
    )
    cfg.save()

    root_files_before = sorted(
        str(p.relative_to(root_dir)).replace("\\", "/") for p in root_dir.rglob("*") if p.is_file()
    )

    watcher = LibraryWatcher(
        home_dir,
        poll_interval_s=0.1,
        debounce_s=0.05,
        refresh_waveforms=True,
        use_watchdog=False,
        max_events=5,
    )
    assert watcher.backend == "polling"
    st0 = watcher.status()
    assert st0["running"] is False
    assert st0["backend"] == "polling"
    assert st0["roots_count"] == 1
    assert st0["n_events"] == 0

    # Initial snapshot ingests initial.md only (exclusions ignored)
    ev1 = watcher.run_once()
    assert [e["rel_path"] for e in ev1] == ["initial.md"]
    assert ev1[0]["event"] == "added"
    assert watcher.status()["last_scan_at"] != ""

    # Unchanged re-check emits nothing
    assert watcher.run_once() == []

    # Verify zero writes inside watched root
    root_files_after = sorted(
        str(p.relative_to(root_dir)).replace("\\", "/") for p in root_dir.rglob("*") if p.is_file()
    )
    assert root_files_after == root_files_before

    # Add a new file (including a synthetic Touchstone S2P)
    _write_text_and_bump_mtime(root_dir / "added.md", "# Added\n\nFeed impedance 50 Ω.\n")
    _write_sample_s2p(root_dir / "curve.s2p")
    ev2 = watcher.run_once()
    assert {(e["event"], e["rel_path"]) for e in ev2} == {
        ("added", "added.md"),
        ("added", "curve.s2p"),
    }

    # Modify existing file only
    _write_text_and_bump_mtime(
        root_dir / "initial.md", "# Initial\n\nUpdated resonance at 5.8 GHz (-21 dB).\n"
    )
    ev3 = watcher.run_once()
    assert len(ev3) == 1
    assert ev3[0]["event"] == "modified"
    assert ev3[0]["rel_path"] == "initial.md"

    # Delete a file
    (root_dir / "added.md").unlink()
    ev4 = watcher.run_once()
    assert len(ev4) == 1
    assert ev4[0]["event"] == "deleted"
    assert ev4[0]["rel_path"] == "added.md"
    assert ev4[0]["status"] == STATUS_MISSING

    # Confirm DB state
    store = Store.open(home_dir / "dkb.sqlite3")
    try:
        assert store.get_file("lab", "ignore_me.tmp") is None
        assert store.get_file("lab", "scratch/skip.md") is None
        deleted_row = store.get_file("lab", "added.md")
        assert deleted_row is not None
        assert deleted_row["status"] == STATUS_MISSING
        assert deleted_row["n_assets"] == 0
        initial_row = store.get_file("lab", "initial.md")
        assert initial_row is not None
        assert initial_row["status"] == STATUS_OK
        s2p_row = store.get_file("lab", "curve.s2p")
        assert s2p_row is not None
        assert s2p_row["status"] == STATUS_OK
    finally:
        store.close()

    # Ring buffer bounded at max_events=5
    assert len(watcher.recent_events()) == 5
    assert watcher.status()["n_events"] == 5

    # start() / stop() clean shutdown
    watcher.start()
    try:
        assert watcher.status()["running"] is True
        _write_text_and_bump_mtime(root_dir / "live.md", "# Live\n\nDetected in background.\n")
        deadline = time.time() + 5.0
        while time.time() < deadline:
            if any(e.get("rel_path") == "live.md" for e in watcher.recent_events()):
                break
            time.sleep(0.05)
        assert any(e.get("rel_path") == "live.md" for e in watcher.recent_events())
    finally:
        watcher.stop(timeout=5.0)
    assert watcher.status()["running"] is False


def test_library_watcher_watchdog_fallback_when_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import design_kb.watcher as watcher_mod

    monkeypatch.setattr(watcher_mod, "_probe_watchdog", lambda: False)
    home_dir = tmp_path / "lib_fb"
    root_dir = tmp_path / "root_fb"
    root_dir.mkdir(parents=True, exist_ok=True)
    cfg = LibraryConfig(home=home_dir, roots=[RootConfig(name="r", path=root_dir)])
    watcher = LibraryWatcher(cfg, use_watchdog=True, poll_interval_s=0.1)
    assert watcher.backend == "polling"
