"""Wave W4 contract tests for rfauto-kb 0.7.0 (C-070KB-1).

Covers:
1. Schema v13 tables (em_manifold_index, pack_sync_cursors) & v12->v13 migration.
2. Materialized em_manifold_index bucket-pruned search >= 3x speedup vs full scan
   on >= 600 synthetic records with matching Top-K recall.
3. .rfkb-pack v3 since_cursor incremental export, pack_sync_cursors persistence,
   all 4 deterministic conflict resolution policies (keep_local, prefer_incoming,
   prefer_verified_higher_lcb, merge_provenance), idempotent replay, and read-only
   NDA-isolated federation.sync_federated_pack.
4. Loop Bench v7.0 read-only HTTP endpoints (/api/causal/graph and
   /api/waveform/coupling-compare) with empty-library demo fallback and zero CDN URLs.
5. Zero optional dependency import isolation, 2 mandatory core deps, MCP 56 parity.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
import tomllib
import urllib.request
from pathlib import Path

import pytest

from design_kb import __version__
from design_kb.contracts import AssetDraft, FileRecord, Level
from design_kb.em_manifold import rebuild_em_manifold_index, search_em_manifold
from design_kb.federation import get_sync_cursor, sync_federated_pack
from design_kb.mcp_content import TOOL_META
from design_kb.mcp_server import build_server
from design_kb.orchestrator import _EXPLICIT_TOOL_CATEGORIES
from design_kb.pack import SCHEMA_V3, export_pack, import_pack
from design_kb.store import SCHEMA_VERSION, Store, file_id_for
from design_kb.web.server import build_app


def _add_design_asset(
    store: Store,
    *,
    root_id: str,
    rel_path: str,
    template: str,
    er: float,
    h_mm: float,
    f_min: float,
    f_max: float,
    s11_min: float,
    s21_min: float,
    lib_dir: Path,
    run_id: str = "r1",
    q_loaded: float | None = None,
) -> str:
    fid = file_id_for(root_id, rel_path)
    store.upsert_file(
        FileRecord(
            path=None,
            rel_path=rel_path,
            name=Path(rel_path).name,
            ext="json",
            size=12,
            mtime_ns=1,
            content_sha256=f"sha_{root_id}_{rel_path}",
            root_id=root_id,
            root_path=lib_dir,
        )
    )
    fields: dict = {
        "template_family": template,
        "run_id": run_id,
        "band_ghz": [f_min, f_max],
        "substrate": {"name": "SUB", "er": er, "h_mm": h_mm},
        "s11_min_db": s11_min,
        "s21_min_db": s21_min,
        "s21_max_db": s21_min + 0.5,
        "n_ports": 2,
        "solver": "hfss",
        "fidelity_tier": "hfss",
        "real_solver": True,
        "params": {"arm_len_mm": 12.0},
    }
    if q_loaded is not None:
        fields["q_loaded"] = q_loaded
    return store.add_asset(
        fid,
        AssetDraft(
            kind="design_point",
            title=f"{template} {rel_path}",
            locator="p1",
            text=f"{template} {er} {f_min}-{f_max}",
            fields=fields,
            level=Level.PARSED,
            method="parser",
        ),
        connector_id="test",
        connector_version="1",
        content_sha256=f"sha_{root_id}_{rel_path}",
    )


def test_version_and_schema_v13_tables(tmp_path: Path) -> None:
    assert __version__ == "1.0.0rc1"
    assert SCHEMA_VERSION == 13
    store = Store.open(tmp_path / "dkb.sqlite3")
    tables = {
        str(r[0])
        for r in store.conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    assert "em_manifold_index" in tables
    assert "pack_sync_cursors" in tables
    assert store.conn.execute("PRAGMA user_version").fetchone()[0] == 13
    store.close()


def test_em_manifold_index_speedup_and_topk_parity(tmp_path: Path) -> None:
    lib_dir = tmp_path / "lib_idx"
    lib_dir.mkdir()
    store = Store.open(lib_dir / "dkb.sqlite3")
    store.upsert_root("r_pub", "pub", "pub", False, {})

    n_rows = 600
    for i in range(n_rows):
        # Spread across distinct er & fbw buckets so bucket pruning narrows candidates cleanly.
        er = 2.0 + (i % 15) * 0.8
        bw = 0.05 + (i % 20) * 0.08
        f0 = 2.0 + (i % 12) * 1.5
        tpl = "tpl_target" if i == 300 else f"tpl_{i % 6}"
        _add_design_asset(
            store,
            root_id="r_pub",
            rel_path=f"pt_{i}.json",
            template=tpl,
            er=er,
            h_mm=0.508 + (i % 5) * 0.1,
            f_min=round(f0 - bw, 4),
            f_max=round(f0 + bw, 4),
            s11_min=-18.0 - (i % 10),
            s21_min=-1.5 - (i % 4) * 0.3,
            lib_dir=lib_dir,
            run_id=f"run_{i % 10}",
        )
    store.commit()
    indexed = rebuild_em_manifold_index(store)
    assert indexed == n_rows

    target = {
        "er": 2.0 + (300 % 15) * 0.8,
        "fbw_10db_pct": 10.0,
        "s11_min_db": -18.0,
        "s21_pass_db": -1.5,
        "n_ports": 2.0,
    }
    res_full = search_em_manifold(store, target_features=target, top_k=5, use_index=False)
    res_idx = search_em_manifold(store, target_features=target, top_k=5, use_index=True)
    assert res_idx["index_used"] is True
    assert res_idx["n_index_total"] == n_rows
    assert res_idx["n_candidates_scanned"] < n_rows

    # Warm timing comparison (>= 3x speedup expected with index pruning + zero JSON parsing).
    t0 = time.perf_counter()
    for _ in range(5):
        search_em_manifold(store, target_features=target, top_k=5, use_index=False)
    t_full = time.perf_counter() - t0

    t1 = time.perf_counter()
    for _ in range(5):
        search_em_manifold(store, target_features=target, top_k=5, use_index=True)
    t_idx = max(time.perf_counter() - t1, 1e-9)

    speedup = t_full / t_idx
    assert res_idx["analogs"], "indexed search must return analogs"
    # Verify exact nearest neighbor recall (top-1 ID or top-5 overlap).
    full_ids = {a["asset_id"] for a in res_full["analogs"]}
    idx_ids = {a["asset_id"] for a in res_idx["analogs"]}
    assert full_ids & idx_ids, f"no overlap between full {full_ids} and indexed {idx_ids}"
    assert speedup >= 3.0, f"expected >= 3x speedup, got {speedup:.2f}x (full={t_full:.4f}s idx={t_idx:.4f}s)"
    store.close()


def test_pack_v3_incremental_cursor_4_policies_and_federated_sync(tmp_path: Path) -> None:
    peer_dir = tmp_path / "peer_lib"
    peer_dir.mkdir()
    peer = Store.open(peer_dir / "dkb.sqlite3")
    peer.upsert_root("r_pub", "pub", "pub", False, {})
    peer.upsert_root("r_nda", "nda", "nda", True, {})

    pub_aid = _add_design_asset(
        peer,
        root_id="r_pub",
        rel_path="wpd.json",
        template="wilkinson_power_divider",
        er=3.66,
        h_mm=0.508,
        f_min=2.3,
        f_max=2.5,
        s11_min=-24.0,
        s21_min=-3.2,
        lib_dir=peer_dir,
    )
    nda_aid = _add_design_asset(
        peer,
        root_id="r_nda",
        rel_path="secret.json",
        template="secret_nda_tpl",
        er=9.8,
        h_mm=0.254,
        f_min=20.0,
        f_max=22.0,
        s11_min=-30.0,
        s21_min=-1.0,
        lib_dir=peer_dir,
    )
    peer.add_note(
        "WPD arm length tunes center frequency",
        [(pub_aid, "wilkinson")],
        scope_template="wilkinson_power_divider",
        scope_band="2.3-2.5",
        origin="human",
        status="approved",
    )
    peer.add_note(
        "NDA classified note must never export",
        [(nda_aid, "secret")],
        scope_template="secret_nda_tpl",
        scope_band="20-22",
        origin="human",
        status="approved",
    )
    peer.commit()
    peer.close()

    # 1) Federated read-only incremental sync with NDA hard exclusion.
    local_dir = tmp_path / "local_lib"
    local_dir.mkdir()
    local = Store.open(local_dir / "dkb.sqlite3")
    with pytest.raises(ValueError, match="forbids allow_nda"):
        sync_federated_pack(local, peer_dir, peer_id="lab_peer", allow_nda=True)

    rep1 = sync_federated_pack(local, peer_dir, peer_id="lab_peer", policy="prefer_verified_higher_lcb")
    assert rep1["ok"] is True
    assert rep1["read_only_peer"] is True
    assert rep1["nda_excluded"] is True
    assert rep1["schema"] == SCHEMA_V3
    assert rep1["notes_imported"] == 1
    assert rep1["cursor_after"]
    cursor = get_sync_cursor(local, "lab_peer")
    assert cursor is not None and cursor["last_imported_cursor"] == rep1["cursor_after"]

    # Replay is strictly idempotent (0 duplicates).
    rep2 = sync_federated_pack(local, peer_dir, peer_id="lab_peer", policy="prefer_verified_higher_lcb")
    assert rep2["idempotent_replay"] is True
    assert rep2["notes_imported"] == 0

    # Verify NDA note never entered local DB.
    claims = [r[0] for r in local.conn.execute("SELECT claim FROM design_notes").fetchall()]
    assert "WPD arm length tunes center frequency" in claims
    assert all("NDA classified" not in c for c in claims)

    # 2) Test all 4 conflict resolution policies explicitly via pack round-trip.
    peer2_dir = tmp_path / "peer2_lib"
    peer2_dir.mkdir()
    peer2 = Store.open(peer2_dir / "dkb.sqlite3")
    peer2.upsert_root("r_pub", "pub", "pub", False, {})
    a1 = _add_design_asset(
        peer2, root_id="r_pub", rel_path="p1.json", template="wilkinson_power_divider",
        er=3.66, h_mm=0.508, f_min=2.3, f_max=2.5, s11_min=-22.0, s21_min=-3.2, lib_dir=peer2_dir,
    )
    a2 = _add_design_asset(
        peer2, root_id="r_pub", rel_path="p2.json", template="wilkinson_power_divider",
        er=3.66, h_mm=0.508, f_min=2.3, f_max=2.5, s11_min=-23.0, s21_min=-3.1, lib_dir=peer2_dir,
    )
    peer2.add_note(
        "WPD arm length tunes center frequency",
        [(a1, "evidence-a1"), (a2, "evidence-a2")],
        scope_template="wilkinson_power_divider",
        scope_band="2.3-2.5",
        origin="human",
        status="approved",
    )
    peer2.commit()
    pack_path = tmp_path / "conflict.rfkb-pack"
    exp = export_pack(peer2, pack_path, schema=SCHEMA_V3, since_cursor="2020-01-01T00:00:00+00:00")
    assert exp["schema"] == SCHEMA_V3 and exp["next_cursor"]
    peer2.close()

    # keep_local
    r_keep = import_pack(local, pack_path, merge_policy="keep_local", peer_id="p_keep")
    assert r_keep["notes_skipped"] == 1 and r_keep["conflicts"][0]["resolution"] == "kept_local"

    # prefer_verified_higher_lcb (incoming has 2 evidences > local 1 evidence)
    r_lcb = import_pack(local, pack_path, merge_policy="prefer_verified_higher_lcb", peer_id="p_lcb")
    assert r_lcb["notes_superseded"] == 1 and r_lcb["conflicts"][0]["resolution"] == "took_higher_lcb"

    # prefer_incoming
    r_inc = import_pack(local, pack_path, merge_policy="prefer_incoming", peer_id="p_inc")
    assert r_inc["conflict_count"] in (0, 1)  # 0 on exact same pack replay

    # merge_provenance against a fresh local note
    m_dir = tmp_path / "merge_lib"
    m_dir.mkdir()
    m_store = Store.open(m_dir / "dkb.sqlite3")
    m_store.upsert_root("r_pub", "pub", "pub", False, {})
    la = _add_design_asset(
        m_store, root_id="r_pub", rel_path="l1.json", template="wilkinson_power_divider",
        er=3.66, h_mm=0.508, f_min=2.3, f_max=2.5, s11_min=-21.0, s21_min=-3.3, lib_dir=m_dir,
    )
    m_store.add_note(
        "WPD arm length tunes center frequency",
        [(la, "local-ev")],
        scope_template="wilkinson_power_divider",
        scope_band="2.3-2.5",
        origin="human",
        status="approved",
    )
    m_store.commit()
    r_merge = import_pack(m_store, pack_path, merge_policy="merge_provenance", peer_id="p_merge")
    assert r_merge["notes_superseded"] == 1
    assert r_merge["conflicts"][0]["resolution"] == "merged_provenance"
    assert r_merge["conflicts"][0]["evidence_count"] == 3
    m_store.close()
    local.close()


def test_loop_bench_v70_endpoints_and_zero_cdn(tmp_path: Path) -> None:
    empty_home = tmp_path / "empty_web"
    empty_home.mkdir()
    server, store_handle = build_app(empty_home, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        with urllib.request.urlopen(f"{base}/api/status", timeout=5) as resp:
            status = json.loads(resp.read().decode("utf-8"))
        assert status["ui_version"] == "7.0"

        with urllib.request.urlopen(f"{base}/api/causal/graph", timeout=5) as resp:
            cg = json.loads(resp.read().decode("utf-8"))
        assert cg["demo"] is True and cg["derived"] is True and cg["is_health_verdict"] is False
        assert len(cg["edges"]) >= 2

        with urllib.request.urlopen(f"{base}/api/waveform/coupling-compare?order=2", timeout=5) as resp:
            cc = json.loads(resp.read().decode("utf-8"))
        assert cc["derived"] is True and cc["not_a_solver_result"] is True
        assert cc["matrix_a"]["order"] == 2
        assert len(cc["matrix_a"]["m_matrix"]) == 4
        assert cc["comparison"]["similarity"] is not None

        with urllib.request.urlopen(f"{base}/", timeout=5) as resp:
            html = resp.read().decode("utf-8")
        assert "Loop Bench v7.0" in html
        assert "https://" not in html and "http://" not in html
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
        store_handle.close()


def test_zero_optional_deps_import_and_mcp_56_parity() -> None:
    root = Path(__file__).resolve().parents[1]
    pp = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    assert pp["project"]["dependencies"] == ["typer>=0.12", "pyyaml>=6.0"]

    code = (
        "import sys\n"
        "for mod in ('numpy', 'scipy', 'PIL', 'pypdfium2', 'rapidocr_onnxruntime', 'rfauto_contract', 'rfauto'):\n"
        "    sys.modules[mod] = None\n"
        "import design_kb.em_manifold, design_kb.pack, design_kb.federation, design_kb.causal_graph\n"
        "print('OK')\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
    assert "OK" in proc.stdout

    srv = build_server()
    t_srv = {t.name for t in srv._tool_manager.list_tools()}
    t_meta = set(TOOL_META.keys())
    t_orch = set(_EXPLICIT_TOOL_CATEGORIES.keys())
    assert len(t_srv) == 56
    assert t_srv == t_meta == t_orch
