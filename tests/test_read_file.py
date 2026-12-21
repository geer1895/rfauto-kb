from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from design_kb.config import LibraryConfig, RootConfig
from design_kb.on_demand import (
    LOCK_REL,
    acquire_ansys_lock,
    check_aedt_policy,
    read_file,
    release_ansys_lock,
)
from design_kb.store import Store


def test_read_one_ingests_single_file_and_is_idempotent(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    (data / "alpha.md").write_text("# Alpha\nFirst note.\n", encoding="utf-8")
    (data / "beta.md").write_text("# Beta\nUntouched file.\n", encoding="utf-8")
    home = tmp_path / "lib"
    cfg = LibraryConfig(home=home, roots=[RootConfig(name="demo", path=data)])
    cfg.save()
    store = Store.open(home / "dkb.sqlite3")
    try:
        r1 = read_file(store, cfg, "demo", "alpha.md", guard=False)
        assert r1["status"] == "ok" and r1["cached"] is False
        assert r1["assets"]
        assert store.get_file("demo", "beta.md") is None

        r2 = read_file(store, cfg, "demo", "alpha.md", guard=False)
        assert r2["cached"] is True and r2["status"] == "ok"

        r3 = read_file(store, cfg, "demo", "alpha.md", force=True, guard=False)
        assert r3["cached"] is False and r3["status"] == "ok"
    finally:
        store.close()


def test_read_one_rejects_traversal_and_excluded(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    (data / "skip.log").write_text("ignored\n", encoding="utf-8")
    home = tmp_path / "lib"
    cfg = LibraryConfig(home=home, roots=[RootConfig(name="demo", path=data, exclude=["*.log"])])
    cfg.save()
    store = Store.open(home / "dkb.sqlite3")
    try:
        with pytest.raises(ValueError, match="relative|escapes"):
            read_file(store, cfg, "demo", "../outside.md", guard=False)
        with pytest.raises(ValueError, match="excluded"):
            read_file(store, cfg, "demo", "skip.log", guard=False)
    finally:
        store.close()


def test_aedt_policy_and_static_fallback(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    aedt = data / "patch.aedt"
    aedt.write_text("$begin 'AnsoftProject'\n\tProjectName='patch'\n$end 'AnsoftProject'\n", encoding="utf-8")
    home = tmp_path / "lib"
    cfg = LibraryConfig(home=home, roots=[RootConfig(name="demo", path=data)])
    cfg.save()
    store = Store.open(home / "dkb.sqlite3")
    try:
        ok, _ = check_aedt_policy(cfg, allow_aedt=False)
        assert ok is False

        with pytest.raises(PermissionError, match="ansys_read"):
            read_file(store, cfg, "demo", "patch.aedt", allow_aedt=True, guard=False)

        res = read_file(store, cfg, "demo", "patch.aedt", allow_aedt=False, guard=False)
        assert res["aedt_mode"] == "static_l1"
        assert res["l2_allowed"] is False
    finally:
        store.close()


def test_ansys_lock_blocks_concurrent_and_reclaims_stale(tmp_path: Path) -> None:
    home = tmp_path / "lib"
    lock_path, token = acquire_ansys_lock(home, stale_after_s=600)
    with pytest.raises(RuntimeError, match="already running"):
        acquire_ansys_lock(home, stale_after_s=600)
    # Wrong token must not release someone else's lock.
    release_ansys_lock(lock_path, "wrong-token")
    assert lock_path.exists()
    release_ansys_lock(lock_path, token)
    assert not lock_path.exists()

    # Stale lock (expired timestamp) is cleaned up and reclaimed.
    lock_file = home / LOCK_REL
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    lock_file.write_text(
        json.dumps({"pid": os.getpid(), "started": time.time() - 9999, "token": "old"}),
        encoding="utf-8",
    )
    lp2, tok2 = acquire_ansys_lock(home, stale_after_s=60)
    assert tok2 != "old"
    release_ansys_lock(lp2, tok2)
    assert not lp2.exists()
