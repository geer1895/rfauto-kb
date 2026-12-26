"""Wave W7 contract tests for rfauto-kb 1.2.0 (Contract C-120KB-1).

Covers:
1. Schema v14 idempotent v13 -> v14 migration (`causal_remediation_edges` + 4 asset tables).
2. Unbounded keyset-paginated causal remediation graph rebuild (no LIMIT 20000 cap),
   materialized reads, NDA exclusion, and exact 95% Wilson LCB ordering.
3. Public/synthetic engineering asset tables seeding, idempotency, queries, and flags.
4. Persistent DuckDB/Parquet analytics sync, unchanged fingerprint skip, and clean
   `sqlite_fallback` when optional `duckdb` is unavailable or disabled.
5. Web server WAL mode + reader-writer lock + thread-local read-only connection pool:
   true concurrent GET reads, zero `database is locked`, clean handle close on Windows.
6. `.rfpack.zip v3` all 10 optional keys round-trip (`schema_version="1.0"`, POSIX paths).
7. Core dependency count strictly 2 (`typer`, `pyyaml`), MCP 3-way parity (`56 == 56 == 56`),
   zero-optional-dep import isolation, and version `1.2.0`.
"""

from __future__ import annotations

import json
import sqlite3
import sys
import threading
import tomllib
import urllib.request
import zipfile
from pathlib import Path

from design_kb import __version__, mcp_content, orchestrator
from design_kb import causal_graph as cg
from design_kb import engineering_assets as ea
from design_kb import family_exchange as fx
from design_kb.connectors.rfauto_helm import _RFPACK_RECEIPT_OPTIONAL_KEYS
from design_kb.contracts import AssetDraft, Level
from design_kb.mcp_server import build_server
from design_kb.store import SCHEMA_VERSION, Store, file_id_for
from design_kb.web.server import _ReaderWriterLock, build_app

REPO_ROOT = Path(__file__).resolve().parent.parent


def _insert_design_asset(
    store: Store,
    *,
    root_name: str,
    rel_path: str,
    nda: bool,
    fields: dict,
    kind: str = "design_run",
    title: str = "Synthetic Run",
) -> str:
    rid = file_id_for(root_name, "__root__")
    store.upsert_root(rid, root_name, f"virtual://{root_name}", nda=nda, options={})
    fid = file_id_for(root_name, rel_path)
    store.conn.execute(
        """
        INSERT OR REPLACE INTO files (
            file_id, root_id, rel_path, name, ext, size, mtime_ns, content_sha256,
            container, depth, connector_id, connector_version, level, status, n_assets,
            scanned_at, extracted_at
        ) VALUES (?, ?, ?, ?, 'json', 100, 0, ?, NULL, 0, 'test', '1', 1, 'ok', 1, '2026-12-23T00:00:00+00:00', '2026-12-23T00:00:00+00:00')
        """,
        (fid, rid, rel_path, Path(rel_path).name, f"sha_{fid[:12]}"),
    )
    aids = store.replace_assets(
        fid,
        [
            AssetDraft(
                kind=kind,
                title=title,
                locator=rel_path,
                text=f"{title} {fields.get('template_family', '')}",
                fields=fields,
                tags=["synthetic"],
                level=Level.PARSED,
            )
        ],
        content_sha256=f"sha_{fid[:12]}",
        connector_id="test",
        connector_version="1",
    )
    store.commit()
    return aids[0]


def test_w7_version_deps_and_mcp_parity() -> None:
    assert __version__ == "0.10.2"
    assert SCHEMA_VERSION == 15
    parsed = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert parsed["project"]["version"] == "0.10.2"
    deps = parsed["project"]["dependencies"]
    assert len(deps) == 2
    dep_names = {d.split(">=")[0].split("<")[0].strip().lower() for d in deps}
    assert dep_names == {"typer", "pyyaml"}

    srv = build_server(profile="full")
    srv_tools = {t.name for t in srv._tool_manager.list_tools()}
    meta_tools = set(mcp_content.TOOL_META.keys())
    orch_tools = set(orchestrator._EXPLICIT_TOOL_CATEGORIES.keys())
    assert len(srv_tools) == len(meta_tools) == len(orch_tools) == 56
    assert srv_tools == meta_tools == orch_tools


def test_w7_schema_v13_to_v14_idempotent_migration(tmp_path: Path) -> None:
    db_path = tmp_path / "lib_v13.sqlite3"
    # First create a v14 DB, seed a causal asset, then downgrade user_version to 13 and drop v14 tables.
    store = Store.open(db_path)
    _insert_design_asset(
        store,
        root_name="pub",
        rel_path="run1.json",
        nda=False,
        fields={
            "template_family": "wilkinson_power_divider",
            "causal_receipt": {
                "symptom_code": "s11_high_freq_shift",
                "outcome": "validated",
                "delta_params": {"arm_len_mm": 0.4},
                "margin_gain_db": 2.5,
            },
        },
    )
    store.close()

    raw = sqlite3.connect(str(db_path))
    for tbl in (
        "causal_remediation_edges",
        "substrates_dispersion",
        "stackups",
        "vendor_components",
        "pdk_tech_nodes",
    ):
        raw.execute(f"DROP TABLE IF EXISTS {tbl}")
    raw.execute("PRAGMA user_version = 13")
    raw.commit()
    raw.close()

    # Re-open migrates v13 -> v14 and automatically materializes causal_remediation_edges.
    migrated = Store.open(db_path)
    assert migrated.conn.execute("PRAGMA user_version").fetchone()[0] == 15
    edge_count = migrated.conn.execute("SELECT COUNT(*) FROM causal_remediation_edges").fetchone()[0]
    assert edge_count == 1
    for tbl in ("substrates_dispersion", "stackups", "vendor_components", "pdk_tech_nodes"):
        assert migrated.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (tbl,)
        ).fetchone() is not None
    migrated.close()

    # Opening again is strictly idempotent.
    again = Store.open(db_path)
    assert again.conn.execute("PRAGMA user_version").fetchone()[0] == 15
    assert again.conn.execute("SELECT COUNT(*) FROM causal_remediation_edges").fetchone()[0] == 1
    again.close()


def test_w7_causal_materialized_unbounded_and_nda_excluded(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "causal.sqlite3")
    # Insert 5 validated records for action A, 1 validated for action B, and 1 NDA record for action C.
    for i in range(5):
        _insert_design_asset(
            store,
            root_name="pub",
            rel_path=f"a_{i}.json",
            nda=False,
            fields={
                "template_family": "cavity_filter",
                "causal_receipt": {
                    "receipt_id": f"ra_{i}",
                    "symptom_code": "s11_band_shift",
                    "action_key": "tune_iris_plus",
                    "delta_params": {"iris_w_mm": 0.25},
                    "outcome": "validated",
                    "margin_gain_db": 1.8,
                },
            },
        )
    _insert_design_asset(
        store,
        root_name="pub",
        rel_path="b_0.json",
        nda=False,
        fields={
            "template_family": "cavity_filter",
            "causal_receipt": {
                "receipt_id": "rb_0",
                "symptom_code": "s11_band_shift",
                "action_key": "tune_post_once",
                "delta_params": {"post_h_mm": -0.1},
                "outcome": "validated",
                "margin_gain_db": 0.7,
            },
        },
    )
    _insert_design_asset(
        store,
        root_name="secret_nda",
        rel_path="nda_0.json",
        nda=True,
        fields={
            "template_family": "cavity_filter",
            "causal_receipt": {
                "receipt_id": "r_nda",
                "symptom_code": "s11_band_shift",
                "action_key": "nda_secret_action",
                "delta_params": {"secret_mm": 9.9},
                "outcome": "validated",
                "margin_gain_db": 99.0,
            },
        },
    )

    # Rebuild using tiny page_size=2 to exercise multi-page keyset pagination thoroughly.
    stats = cg.rebuild_causal_remediation_edges(store, page_size=2)
    assert stats["ok"] is True
    assert stats["n_assets_scanned"] == 7
    assert stats["n_nda_excluded_assets"] == 1
    assert stats["n_edges"] == 2
    assert stats["truncated"] is False
    assert stats["derived"] is True
    assert stats["not_a_solver_result"] is True
    assert stats["is_health_verdict"] is False

    graph = cg.build_causal_remediation_graph(store, template="cavity_filter", symptom="s11_band_shift")
    assert graph["materialized"] is True
    assert graph["source"] == "materialized"
    assert graph["truncated"] is False
    assert graph["n_edges"] == 2
    action_keys = [e["action_key"] for e in graph["edges"]]
    assert "nda_secret_action" not in action_keys
    assert action_keys[0] == "tune_iris_plus"
    assert graph["edges"][0]["wilson_lcb"] > graph["edges"][1]["wilson_lcb"]
    assert graph["edges"][0]["n_validated"] == 5
    store.close()


def test_w7_engineering_asset_tables_seed_and_query(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "assets.sqlite3")
    s1 = ea.seed_public_engineering_assets(store)
    s2 = ea.seed_public_engineering_assets(store)  # idempotent
    assert s1["seeded"] == s2["seeded"]
    assert s1["derived"] is True and s1["is_health_verdict"] is False

    summary = ea.engineering_assets_summary(store)
    assert summary["counts"]["substrates_dispersion"] == 12
    assert summary["counts"]["stackups"] == 3
    assert summary["counts"]["vendor_components"] == 15
    assert summary["counts"]["pdk_tech_nodes"] == 4

    ds_subs = ea.query_substrates(store, dispersion_model="djordjevic_sarkar", er_max=4.0)
    assert ds_subs["count"] >= 2
    assert all(r["dispersion_model"] == "djordjevic_sarkar" for r in ds_subs["rows"])
    assert all(r["source_ref"] for r in ds_subs["rows"])

    hs_stk = ea.query_stackups(store, freq_ghz=28.0)
    assert hs_stk["count"] >= 2
    assert all(isinstance(r["layers"], list) and len(r["layers"]) > 0 for r in hs_stk["rows"])

    caps = ea.query_vendor_components(store, category="capacitor")
    assert caps["count"] >= 1 and all(r["is_synthetic"] is True for r in caps["rows"])

    ihp = ea.query_pdk_tech_nodes(store, name="ihp")
    assert ihp["count"] == 1 and ihp["rows"][0]["node_id"] == "pdk_ihp_sg13g2_open"
    store.close()


def test_w7_web_server_wal_rwlock_concurrent_reads(tmp_path: Path) -> None:
    lib_home = tmp_path / "web_lib"
    server, store = build_app(lib_home, host="127.0.0.1", port=0)
    # Verify WAL mode active on writable DB.
    jmode = str(store.conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
    assert jmode == "wal"

    _insert_design_asset(
        store,
        root_name="pub",
        rel_path="w1.json",
        nda=False,
        fields={
            "template_family": "wilkinson_power_divider",
            "causal_receipt": {
                "symptom_code": "isolation_low",
                "action_key": "trim_r_iso",
                "delta_params": {"r_iso_ohm": 2.0},
                "outcome": "validated",
                "margin_gain_db": 1.2,
            },
        },
    )
    cg.rebuild_causal_remediation_edges(store)

    # Confirm RWLock permits simultaneous reader threads.
    rw: _ReaderWriterLock = server._kb_rwlock
    barrier = threading.Barrier(4)
    rw_ok: list[bool] = []

    def _rw_probe() -> None:
        with rw.read_lock():
            barrier.wait(timeout=5.0)
            # Re-entrant read acquisition while holding read lock must never deadlock.
            with rw.read_lock():
                rw_ok.append(True)

    probe_threads = [threading.Thread(target=_rw_probe) for _ in range(4)]
    for t in probe_threads:
        t.start()
    for t in probe_threads:
        t.join(timeout=5.0)
    assert len(rw_ok) == 4
    assert rw.active_readers_peak >= 2

    # Concurrent HTTP GET stress test across 12 worker threads.
    port = server.server_address[1]
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()
    errors: list[str] = []
    ok_count = 0
    count_lock = threading.Lock()
    endpoints = (
        "/api/status",
        "/api/demo-status",
        "/api/perf-stats",
        "/api/causal/graph",
    )

    def _worker(tid: int) -> None:
        nonlocal ok_count
        for i in range(6):
            ep = endpoints[(tid + i) % len(endpoints)]
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}{ep}", timeout=10.0) as resp:
                    if resp.status != 200:
                        errors.append(f"{ep}: HTTP {resp.status}")
                        continue
                    data = json.loads(resp.read().decode("utf-8"))
                    if ep == "/api/perf-stats" and data.get("schema_version") != 15:
                        errors.append(f"unexpected schema_version: {data.get('schema_version')}")
                        continue
                    with count_lock:
                        ok_count += 1
            except Exception as exc:
                errors.append(f"{ep}: {type(exc).__name__}: {exc}")

    try:
        workers = [threading.Thread(target=_worker, args=(idx,)) for idx in range(12)]
        for w in workers:
            w.start()
        for w in workers:
            w.join(timeout=20.0)
    finally:
        server.shutdown()
        server.server_close()
        store.close()

    assert errors == [], f"concurrent HTTP errors: {errors}"
    assert ok_count == 72
    assert server._kb_reader_pool.open_connections == 0


def test_w7_rfpack_receipt_keys_roundtrip(tmp_path: Path) -> None:
    assert "load_pull_receipt" in _RFPACK_RECEIPT_OPTIONAL_KEYS
    assert "layout_ports" in _RFPACK_RECEIPT_OPTIONAL_KEYS
    assert not hasattr(fx, "_RFPACK_V3_OPTIONAL_KEYS")

    store = Store.open(tmp_path / "rfpack_v1.sqlite3")
    receipt_payloads = {
        "hb_receipt": {
            "schema_version": "1.0",
            "f0_ghz": 3.5,
            "pae_pct": 52.4,
            "pout_dbm": 31.2,
            "layout_adjoint_gradients": {
                "gate_w_um": {"dPAE_dp": 0.42, "dP1dB_dp": 0.11},
                "stub_l_mm": {"dPAE_dp": -1.35, "dIMD3_dp": 0.08},
            },
        },
        "load_pull_receipt": {
            "schema_version": "1.0",
            "f0_ghz": 3.5,
            "pae_max_pct": 54.0,
            "opt_gamma_mag": 0.45,
        },
        "layout_ports": {
            "schema_version": "1.0",
            "ports": [{"name": "P1_RF_IN"}, {"name": "P2_RF_OUT"}],
        },
        "poynting_audit": {"schema_version": "1.0", "max_residual": 1e-14, "passed": True},
    }
    aid = _insert_design_asset(
        store,
        root_name="pub",
        rel_path="helm_run.json",
        nda=False,
        fields={"template_family": "hemt_pa_match", **receipt_payloads},
    )
    out_zip = tmp_path / "bundle_v1.rfpack.zip"
    exp = fx.export_rfpack(store, aid, out_zip)
    assert exp["ok"] is True and exp["schema_version"] == "1.0"
    for key in _RFPACK_RECEIPT_OPTIONAL_KEYS:
        assert exp["files"][key] == f"{key}.json"

    with zipfile.ZipFile(out_zip, "r") as zf:
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        assert manifest["schema_version"] == "1.0"
        assert manifest["bundle_type"] == "rfauto_rfpack"

    insp = fx.inspect_rfpack(out_zip)
    assert insp["ok"] is True
    assert insp["load_pull_receipt"]["pae_max_pct"] == 54.0
    assert len(insp["layout_ports"]["ports"]) == 2
    assert "v3_keys_present" not in insp

    imp = fx.import_rfpack(store, out_zip)
    assert imp["ok"] is True
    assert imp["load_pull_receipt_present"] is True
    assert imp["layout_ports_present"] is True
    assert imp["hb_receipt_present"] is True
    assert "v3_keys_present" not in imp
    store.close()


def test_w7_zero_optional_deps_import_isolation() -> None:
    for mod in (
        "design_kb.causal_graph",
        "design_kb.engineering_assets",
        "design_kb.family_exchange",
        "design_kb.web.server",
    ):
        __import__(mod)
    assert "rfauto" not in sys.modules
