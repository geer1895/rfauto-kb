from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from design_kb.config import LibraryConfig, RootConfig
from design_kb.connectors import default_registry
from design_kb.contracts import AssetDraft
from design_kb.daemon import (
    ALLOW_LISTED_METHODS,
    DAEMON_META_NAME,
    DaemonClient,
    daemon_status,
    rpc_call,
    start_daemon,
    stop_daemon,
)
from design_kb.pipeline import Ingestor
from design_kb.store import Store
from design_kb.waveforms import rebuild_waveform_signatures

_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _make_touchstone_s2p(f_res_ghz: float, *, n_pts: int = 21) -> str:
    lines = [
        "! synthetic 2-port S-parameter file",
        "# GHZ S DB R 50",
    ]
    f_lo = 1.0
    f_hi = 5.0
    for i in range(n_pts):
        f = f_lo + (f_hi - f_lo) * i / (n_pts - 1)
        det = abs(f - f_res_ghz)
        s11_db = -3.0 - 22.0 / (1.0 + (det / 0.25) ** 2)
        s21_db = -0.6 - 10.0 * min(det / 2.0, 1.0) ** 2
        s12_db = s21_db
        s22_db = s11_db
        ph11 = -40.0 * f
        ph21 = -90.0 * f
        lines.append(
            f"{f:.4f} {s11_db:.3f} {ph11:.2f} {s21_db:.3f} {ph21:.2f} "
            f"{s12_db:.3f} {ph21:.2f} {s22_db:.3f} {ph11:.2f}"
        )
    return "\n".join(lines) + "\n"


def _make_sparam_csv(f_res_ghz: float, *, n_pts: int = 21) -> str:
    import math

    lines = ["freq_hz,re_S11,im_S11,re_S21,im_S21"]
    for i in range(n_pts):
        f_ghz = 1.0 + 4.0 * i / (n_pts - 1)
        det = abs(f_ghz - f_res_ghz)
        s11_db = -2.5 - 20.0 / (1.0 + (det / 0.3) ** 2)
        s21_db = -0.8 - 8.0 * min(det / 2.0, 1.0) ** 2
        m11 = 10.0 ** (s11_db / 20.0)
        m21 = 10.0 ** (s21_db / 20.0)
        ph11 = math.radians(-40.0 * f_ghz)
        ph21 = math.radians(-90.0 * f_ghz)
        lines.append(
            f"{f_ghz * 1e9:.1f},"
            f"{m11 * math.cos(ph11):.6f},{m11 * math.sin(ph11):.6f},"
            f"{m21 * math.cos(ph21):.6f},{m21 * math.sin(ph21):.6f}"
        )
    return "\n".join(lines) + "\n"


def _build_synthetic_root(root_dir: Path) -> None:
    _write_text(
        root_dir / "docs" / "design_notes.md",
        "# Wilkinson Power Divider\n\n## Band\nTarget 2.4 GHz on FR4.\n\n## Matching\nKeep S11 <= -15 dB.\n",
    )
    _write_text(
        root_dir / "docs" / "coupler_guide.md",
        "# Branchline Coupler\n\n## Impedance\nSeries 35.35 ohm, shunt 50 ohm.\n",
    )
    _write_text(
        root_dir / "docs" / "readme.txt",
        "Plain notes for patch antenna optimization on RO4350B substrate.\n",
    )
    _write_text(
        root_dir / "docs" / "empty.md",
        "",
    )
    _write_text(
        root_dir / "rules" / "matching_rule.yaml",
        (
            "id: rule_s11_match\n"
            "kind: rule\n"
            "title: S11 Matching Guideline\n"
            "template_family: wilkinson_power_divider\n"
            "statement: Tune arm length before changing isolation resistor.\n"
            "tags: [wilkinson, matching]\n"
        ),
    )
    _write_text(
        root_dir / "rules" / "patch_template.yaml",
        (
            "id: tpl_patch\n"
            "kind: template\n"
            "title: Patch Antenna Template\n"
            "template_family: patch_antenna\n"
            "params:\n"
            "  length_mm: {low: 20.0, high: 40.0}\n"
            "  width_mm: {low: 25.0, high: 45.0}\n"
        ),
    )
    for idx, f_res in enumerate((2.0, 2.4, 2.8, 3.2, 3.6, 4.0), start=1):
        _write_text(root_dir / "sparams" / f"design_{idx}.s2p", _make_touchstone_s2p(f_res))
    for idx, f_res in enumerate((2.2, 2.6, 3.0, 3.4), start=1):
        _write_text(root_dir / "sparams" / f"sweep_{idx}.csv", _make_sparam_csv(f_res))


def _raw_http(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: dict | None = None,
) -> tuple[int, dict]:
    hdrs = dict(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    try:
        with _NO_PROXY_OPENER.open(req, timeout=5.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def _dump_db_state(store: Store) -> dict[str, list[tuple]]:
    files = store.conn.execute(
        "SELECT rel_path, ext, size, content_sha256, status, connector_id, level, n_assets "
        "FROM files ORDER BY rel_path"
    ).fetchall()
    assets = store.conn.execute(
        "SELECT asset_id, kind, title, locator, level FROM assets ORDER BY asset_id"
    ).fetchall()
    sigs = store.conn.execute(
        "SELECT asset_id, kind, n_ports, f_min_ghz, f_max_ghz, n_points, n_bins, s11_db, s21_db, s11_phase_rad, meta_json "
        "FROM waveform_signatures ORDER BY asset_id"
    ).fetchall()
    feats = store.conn.execute(
        "SELECT asset_id, f_res_ghz, s11_min_db, fbw_10db_pct, q_loaded, s21_min_db, s21_ripple_db, "
        "gd_mean_ns, gd_ripple_ns, amp_imbalance_db, phase_diff_deg, phase_imbalance_deg, "
        "isolation_min_db, tdr_peaks_json, tdr_res_ps, features_json, n_ports "
        "FROM waveform_features ORDER BY asset_id"
    ).fetchall()
    return {
        "files": [tuple(r) for r in files],
        "assets": [tuple(r) for r in assets],
        "sigs": [tuple(r) for r in sigs],
        "feats": [tuple(r) for r in feats],
    }


def _seed_daemon_library(home: Path) -> None:
    cfg = LibraryConfig(home=home)
    cfg.models.vector_encoder = "hashing"
    cfg.save()
    store = Store.open(home / "dkb.sqlite3")
    try:
        store.upsert_root("demo", "demo", str(home.parent / "demo_root"), False, {})
        rec_file = store.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
        assert rec_file == 0
        from design_kb.contracts import FileRecord

        rec = FileRecord(
            path=home.parent / "demo_root" / "run1.json",
            rel_path="run1.json",
            name="run1.json",
            ext="json",
            size=100,
            mtime_ns=1,
            content_sha256="sha-run1",
            root_id="demo",
            root_path=home.parent / "demo_root",
        )
        fid = store.upsert_file(rec)
        ids = store.replace_assets(
            fid,
            [
                AssetDraft(
                    kind="design_run",
                    title="Wilkinson 2.4 GHz HFSS Run",
                    locator="run:1",
                    text="Wilkinson power divider 2.4 GHz FR4 return loss S11 -22 dB",
                    fields={
                        "run_id": "run-1",
                        "template_family": "wilkinson_power_divider",
                        "fidelity_tier": "hfss",
                        "band_ghz": [2.2, 2.6],
                        "substrate": "FR4",
                        "cost": 0.42,
                        "verdict": "pass",
                        "params": {"arm_len_mm": 18.2, "r_iso_ohm": 100.0},
                    },
                    tags=["wilkinson", "hfss"],
                )
            ],
            content_sha256="sha-run1",
            connector_id="test",
            connector_version="1",
        )
        store.finish_file(fid, status="ok", connector_id="test", connector_version="1", level=3, n_assets=len(ids))
        store.commit()
    finally:
        store.close()


def test_daemon_status_missing_home_does_not_create_dir(tmp_path: Path) -> None:
    missing_home = tmp_path / "does_not_exist_yet"
    status = daemon_status(missing_home)
    assert status["running"] is False
    assert not missing_home.exists()
    assert DaemonClient.try_connect(missing_home) is None
    assert rpc_call(missing_home, "search", {"text": "wilkinson"}) is None
    assert not missing_home.exists()


def test_daemon_rejects_non_loopback_bind(tmp_path: Path) -> None:
    home = tmp_path / "lib"
    _seed_daemon_library(home)
    with pytest.raises(ValueError, match="127.0.0.1"):
        start_daemon(home, host="0.0.0.0", port=0, preload_models=False)
    assert not (home / DAEMON_META_NAME).exists()


def test_daemon_lifecycle_auth_and_rpc(tmp_path: Path) -> None:
    home = tmp_path / "lib"
    _seed_daemon_library(home)

    handle = start_daemon(home, host="127.0.0.1", port=0, preload_models=True)
    meta_file = home / DAEMON_META_NAME
    try:
        assert meta_file.is_file()
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
        assert meta["pid"] == os.getpid()
        assert meta["host"] == "127.0.0.1"
        assert meta["port"] == handle.port
        assert len(meta["token"]) == 64
        assert meta["started_at"]
        assert meta["version"]

        base = f"http://127.0.0.1:{handle.port}"
        code, body = _raw_http(f"{base}/health")
        assert code == 401 and body["ok"] is False

        code, body = _raw_http(
            f"{base}/rpc",
            method="POST",
            headers={"Authorization": "Bearer wrong-token"},
            body={"method": "search", "params": {"text": "wilkinson"}},
        )
        assert code == 401 and body["ok"] is False

        client = DaemonClient.try_connect(home)
        assert client is not None
        health = client.health()
        assert health["ok"] is True
        assert health["pid"] == os.getpid()
        assert health["encoder"] is not None
        assert health["reranker"] is None
        assert health["queries_served"] == 0

        search_resp = client.call("search", {"text": "wilkinson", "limit": 5})
        assert search_resp["ok"] is True
        assert search_resp["result"]["total"] >= 1
        assert search_resp["result"]["hits"][0]["title"] == "Wilkinson 2.4 GHz HFSS Run"

        cons_resp = rpc_call(home, "consolidate_template", {"template": "wilkinson_power_divider"})
        assert cons_resp is not None and cons_resp["ok"] is True
        assert cons_resp["result"]["template"] == "wilkinson_power_divider"

        assert "consolidate_template" in ALLOW_LISTED_METHODS
        assert client.health()["queries_served"] == 2

        code, err = _raw_http(
            f"{base}/rpc",
            method="POST",
            headers={"Authorization": f"Bearer {meta['token']}"},
            body={"method": "delete_everything", "params": {}},
        )
        assert code == 400
        assert err == {"ok": False, "error": "unknown method"}

        status = daemon_status(home)
        assert status["running"] is True
        assert status["port"] == handle.port

        stopped = stop_daemon(home)
        assert stopped["ok"] is True and stopped["stopped"] is True
        assert not meta_file.exists()
        assert daemon_status(home)["running"] is False
    finally:
        handle.stop()
        assert not meta_file.exists()


def test_parallel_scan_matches_sequential(tmp_path: Path) -> None:
    root_dir = tmp_path / "data"
    _build_synthetic_root(root_dir)
    root_cfg = RootConfig(name="syn", path=root_dir)

    home1 = tmp_path / "lib1"
    home4 = tmp_path / "lib4"
    store1 = Store.open(home1 / "dkb.sqlite3")
    store4 = Store.open(home4 / "dkb.sqlite3")
    try:
        ing1 = Ingestor(store1, default_registry(), home1)
        ing4 = Ingestor(store4, default_registry(), home4)

        rep1 = ing1.scan(root_cfg, workers=1)
        rep4 = ing4.scan(root_cfg, workers=4)

        for attr in ("seen", "skipped", "ok", "empty", "degraded", "failed", "assets_written", "bytes_hashed"):
            assert getattr(rep4, attr) == getattr(rep1, attr), f"mismatch for {attr}"

        state1 = _dump_db_state(store1)
        state4 = _dump_db_state(store4)
        assert state4["files"] == state1["files"]
        assert state4["assets"] == state1["assets"]
        assert state4["sigs"] == state1["sigs"]
        assert state4["feats"] == state1["feats"]

        # Re-scan unchanged tree in parallel writes nothing new.
        rep4_again = ing4.scan(root_cfg, workers=4)
        assert rep4_again.skipped == rep4.seen
        assert rep4_again.ok == 0
        assert rep4_again.assets_written == 0
    finally:
        store1.close()
        store4.close()


def test_parallel_rebuild_waveform_signatures_matches_sequential(tmp_path: Path) -> None:
    root_dir = tmp_path / "data"
    _build_synthetic_root(root_dir)
    root_cfg = RootConfig(name="syn", path=root_dir)

    home1 = tmp_path / "wf1"
    home4 = tmp_path / "wf4"
    store1 = Store.open(home1 / "dkb.sqlite3")
    store4 = Store.open(home4 / "dkb.sqlite3")
    try:
        Ingestor(store1, default_registry(), home1).scan(root_cfg, workers=1)
        Ingestor(store4, default_registry(), home4).scan(root_cfg, workers=1)

        for st in (store1, store4):
            st.conn.execute("DELETE FROM waveform_signatures")
            st.conn.execute("DELETE FROM waveform_features")
            st.commit()

        res1 = rebuild_waveform_signatures(store1, n_bins=32, workers=1)
        res4 = rebuild_waveform_signatures(store4, n_bins=32, workers=4)

        assert res4 == res1
        assert res1["indexed"] >= 10

        state1 = _dump_db_state(store1)
        state4 = _dump_db_state(store4)
        assert len(state1["sigs"]) >= 10
        assert len(state1["feats"]) >= 10
        assert state4["sigs"] == state1["sigs"]
        assert state4["feats"] == state1["feats"]
    finally:
        store1.close()
        store4.close()
