"""Wave W16 (Q4 Kickoff) contract tests for rfauto-kb 3.0.0rc1 (Contract C-240KB-1).

Covers:
1. Bounded concurrent HTTP worker pool (`BoundedConcurrentHTTPServer`) in
   `web/server.py`: `>= 16` concurrent GET requests across `/api/search`,
   `/api/bounds-coverage`, `/api/privacy-ledger`, and `/api/perf-stats` all
   return `200 OK` with zero errors/deadlocks, expose concurrency telemetry,
   and release all pool threads & read-only SQLite handles cleanly on close.
2. `GET /api/bounds-coverage`: exact 62 rules (`52 core_rf + 10 rf_system`),
   hard `roots.nda = 1` exclusion, empty-library demo fallback, and honest
   `derived=True, not_a_solver_result=True, is_health_verdict=False`.
3. `GET /api/privacy-ledger`: live `.rfkb-pack v4` `dp_ledger.json` read-back
   plus graceful empty/missing-ledger demo fallback (`k_min_policy >= 5`,
   zero sensitive path leak).
4. Version `3.0.0rc1`, `SCHEMA_VERSION = 15`, core deps strictly 2 (`typer`, `pyyaml`),
   MCP 3-way parity (`56 == 56 == 56`), zero-optional-dep import isolation.
"""

from __future__ import annotations

import json
import threading
import tomllib
import urllib.request
from pathlib import Path

from design_kb import __version__, mcp_content, orchestrator
from design_kb.mcp_server import build_server
from design_kb.store import SCHEMA_VERSION, Store, utcnow
from design_kb.web.server import BoundedConcurrentHTTPServer, build_app

REPO_ROOT = Path(__file__).resolve().parent.parent


def _seed_asset(
    store: Store,
    *,
    root_name: str,
    nda: bool,
    asset_id: str,
    fields: dict[str, object],
    tags: list[str] | None = None,
) -> None:
    now = utcnow()
    row = store.conn.execute("SELECT id FROM roots WHERE name = ?", (root_name,)).fetchone()
    if row is None:
        rid = f"r_{root_name}"
        store.conn.execute(
            "INSERT INTO roots (id, name, path, nda, options_json, added_at) VALUES (?, ?, ?, ?, '{}', ?)",
            (rid, root_name, f"/syn/{root_name}", 1 if nda else 0, now),
        )
    else:
        rid = str(row[0])
    fid = f"f_{asset_id}"
    store.conn.execute(
        """
        INSERT INTO files (
            file_id, root_id, rel_path, name, ext, size, mtime_ns, status, n_assets, scanned_at
        ) VALUES (?, ?, ?, ?, '.json', 10, 0, 'ok', 1, ?)
        """,
        (fid, rid, f"{asset_id}.json", f"{asset_id}.json", now),
    )
    store.conn.execute(
        """
        INSERT INTO assets (
            asset_id, kind, title, text, fields_json, tags_json, locator, level, method, evidence_json, created_at
        ) VALUES (?, 'design_point', ?, 'RF bound entry', ?, ?, '', 1, 'syn', '{}', ?)
        """,
        (asset_id, asset_id, json.dumps(fields), json.dumps(tags or []), now),
    )
    store.conn.execute(
        "INSERT INTO file_assets (file_id, asset_id, ordinal) VALUES (?, ?, 0)",
        (fid, asset_id),
    )
    store.conn.commit()


def test_w16_version_schema_deps_and_mcp_parity() -> None:
    assert __version__ == "3.0.0rc1"
    assert SCHEMA_VERSION == 15
    parsed = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert parsed["project"]["version"] == "3.0.0rc1"
    deps = parsed["project"]["dependencies"]
    assert len(deps) == 2
    dep_names = {d.split(">=")[0].split("<")[0].strip().lower() for d in deps}
    assert dep_names == {"typer", "pyyaml"}

    srv = build_server()
    t_srv = {t.name for t in srv._tool_manager.list_tools()}
    t_meta = set(mcp_content.TOOL_META.keys())
    t_orch = set(orchestrator._EXPLICIT_TOOL_CATEGORIES.keys())
    assert len(t_srv) == len(t_meta) == len(t_orch) == 56
    assert t_srv == t_meta == t_orch


def test_w16_bounded_server_16_concurrent_reads_and_dashboards(tmp_path: Path) -> None:
    lib_home = tmp_path / "w16_lib"
    server, store = build_app(lib_home, host="127.0.0.1", port=0, max_workers=16)
    assert isinstance(server, BoundedConcurrentHTTPServer)

    # First verify empty-DB demo fallbacks for both new endpoints.
    port = server.server_address[1]
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/bounds-coverage", timeout=10) as resp:
            demo_b = json.loads(resp.read().decode("utf-8"))
            assert resp.status == 200 and demo_b["demo_fallback"] is True
            assert demo_b["total_rules"] == 62 and demo_b["core_rf"] == 52 and demo_b["rf_system"] == 10
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/privacy-ledger", timeout=10) as resp:
            demo_p = json.loads(resp.read().decode("utf-8"))
            assert resp.status == 200 and demo_p["demo_fallback"] is True
            assert demo_p["k_min_policy"] >= 5

        # Seed public + NDA assets and a live dp_ledger.json.
        _seed_asset(
            store,
            root_name="pub",
            nda=False,
            asset_id="a_pub_b1",
            fields={"contract_verified": True, "rule_ids": ["B1", "B59", "B61"]},
            tags=["B1", "B59"],
        )
        _seed_asset(
            store,
            root_name="secret",
            nda=True,
            asset_id="a_nda_b42",
            fields={"contract_verified": True, "rule_ids": ["B42"]},
            tags=["B42"],
        )
        (lib_home / "dp_ledger.json").write_text(
            json.dumps({
                "schema": "rfkb.dp_ledger.v1",
                "epsilon_max": 2.0,
                "epsilon_used": 0.75,
                "delta_max": 1e-4,
                "delta_used": 2e-5,
                "entries": [
                    {
                        "at": "2026-12-23T10:00:00+00:00",
                        "purpose": "rfkb_pack_v4_export",
                        "epsilon": 0.75,
                        "delta": 2e-5,
                        "pack_sha256": "abc123",
                    }
                ],
            }),
            encoding="utf-8",
        )

        # Verify live /api/bounds-coverage excludes NDA asset (B42 stays uncovered!).
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/bounds-coverage", timeout=10) as resp:
            live_b = json.loads(resp.read().decode("utf-8"))
            assert live_b["demo"] is False
            assert live_b["n_nda_excluded_assets"] == 1
            assert live_b["covered_count"] == 3
            by_code = {r["b_code"]: r for r in live_b["rules"]}
            assert by_code["B1"]["verified_count"] == 1
            assert by_code["B59"]["verified_count"] == 1
            assert by_code["B61"]["verified_count"] == 1
            assert by_code["B42"]["asset_count"] == 0
            assert live_b["derived"] is True and live_b["is_health_verdict"] is False

        # Verify live /api/privacy-ledger.
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/privacy-ledger", timeout=10) as resp:
            live_p = json.loads(resp.read().decode("utf-8"))
            assert live_p["demo"] is False
            assert live_p["epsilon_budget"] == 2.0
            assert live_p["epsilon_spent"] == 0.75
            assert live_p["epsilon_remaining"] == 1.25
            assert live_p["k_min_policy"] >= 5
            assert live_p["n_exports"] == 1
            assert live_p["exhausted"] is False

        # 20 concurrent HTTP threads hitting all 4 read endpoints simultaneously (>= 16 required).
        endpoints = (
            "/api/search?q=bound",
            "/api/bounds-coverage",
            "/api/privacy-ledger",
            "/api/perf-stats",
        )
        errors: list[str] = []
        ok_count = 0
        c_lock = threading.Lock()
        barrier = threading.Barrier(20)

        def _worker(tid: int) -> None:
            nonlocal ok_count
            barrier.wait(timeout=5.0)
            for step in range(3):
                ep = endpoints[(tid + step) % len(endpoints)]
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}{ep}", timeout=10) as resp:
                        if resp.status != 200:
                            errors.append(f"{ep}: HTTP {resp.status}")
                            continue
                        _ = json.loads(resp.read().decode("utf-8"))
                        with c_lock:
                            ok_count += 1
                except Exception as exc:
                    errors.append(f"{ep}: {type(exc).__name__}: {exc}")

        threads = [threading.Thread(target=_worker, args=(i,)) for i in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=20.0)

        assert errors == [], f"concurrent errors: {errors}"
        assert ok_count == 60

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/perf-stats", timeout=10) as resp:
            ps = json.loads(resp.read().decode("utf-8"))
            assert ps["executor_max_workers"] == 16
            assert ps["requests_total"] >= 64
            assert ps["in_flight_peak"] >= 2
            assert ps["wal_enabled"] is True
            assert ps["read_only_mode"] is True
            assert "pool_connections_active" in ps
    finally:
        server.shutdown()
        server.server_close()
        store.close()

    # Zero leaked reader connections or close errors after close (verify OS unlink on Windows).
    assert server._kb_reader_pool.open_connections == 0
    assert server._kb_reader_pool.close_errors == []
    assert server._pool_closed is True
    db_file = lib_home / "dkb.sqlite3"
    assert db_file.is_file()
    db_file.unlink()
    assert not db_file.exists()


def test_w16_zero_optional_deps_import_isolation() -> None:
    import subprocess
    import sys

    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; import design_kb.web.server; assert 'rfauto' not in sys.modules",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
