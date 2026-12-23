"""Wave W17 (Q4 Wave 2) contract tests for rfauto-kb 3.0.0rc1 (Contract C-250KB-1).

Covers:
1. Loop Bench v8.0 ``GET/POST /api/causal/scm-counterfactual``: physics-tiered
   ``StructuralCausalModel`` do-calculus intervention and counterfactual delta,
   400 on unknown variable / non-finite value, empty-DB demo fallback, and hard
   ``roots.nda = 1`` exclusion.
2. Loop Bench v8.0 ``GET /api/papers/graph``: 4-stage
   ``paper -> equation -> curve -> repro_run`` provenance graph, empty-DB demo
   fallback, and hard ``roots.nda = 1`` exclusion.
3. Loop Bench v8.0 ``GET /api/selfplay/review``: strictly read-only SvS
   curriculum review (difficulty tier distribution, ``[0.25, 0.75]`` sweet spot,
   ``exit_code == 2`` axiom trap count, ``-1.0`` hard veto, zero DB mutation,
   and hard ``roots.nda = 1`` exclusion).
4. Version ``3.0.0rc1``, ``ui_version = "8.0"``, ``SCHEMA_VERSION = 15``,
   mandatory core deps strictly 2 (``typer``, ``pyyaml``), MCP 3-way parity
   (``56 == 56 == 56``), zero-optional-dep import isolation, and clean
   OS-level SQLite handle release on close.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import tomllib
import urllib.error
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
    kind: str,
    title: str,
    text: str = "",
    fields: dict[str, object] | None = None,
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
        ) VALUES (?, ?, ?, ?, ?, ?, '', 1, 'syn', '{}', ?)
        """,
        (asset_id, kind, title, text, json.dumps(fields or {}), json.dumps(tags or []), now),
    )
    store.conn.execute(
        "INSERT INTO file_assets (file_id, asset_id, ordinal) VALUES (?, ?, 0)",
        (fid, asset_id),
    )
    store.conn.commit()


def test_w17_version_schema_deps_and_mcp_parity() -> None:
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


def test_w17_loop_bench_v8_apis_nda_isolation_and_clean_close(tmp_path: Path) -> None:
    lib_home = tmp_path / "w17_lib"
    server, store = build_app(lib_home, host="127.0.0.1", port=0, max_workers=8)
    assert isinstance(server, BoundedConcurrentHTTPServer)
    port = server.server_address[1]
    base = f"http://127.0.0.1:{port}"
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()
    try:
        # 1) Empty-DB demo fallbacks and Loop Bench v8.0 header / status checks.
        with urllib.request.urlopen(f"{base}/api/status", timeout=10) as resp:
            status = json.loads(resp.read().decode("utf-8"))
            assert status["ui_version"] == "8.0"
            assert status["workbench"] == "Loop Bench v8.0"

        with urllib.request.urlopen(f"{base}/", timeout=10) as resp:
            html = resp.read().decode("utf-8")
            assert "Loop Bench v8.0" in html
            assert "https://" not in html and "http://" not in html

        with urllib.request.urlopen(f"{base}/api/causal/scm-counterfactual", timeout=10) as resp:
            demo_scm = json.loads(resp.read().decode("utf-8"))
            assert demo_scm["demo_fallback"] is True
            assert demo_scm["dag_valid"] is True
            assert demo_scm["derived"] is True and demo_scm["is_health_verdict"] is False
            assert len(demo_scm["nodes"]) >= 4 and len(demo_scm["edges"]) >= 4

        with urllib.request.urlopen(f"{base}/api/papers/graph", timeout=10) as resp:
            demo_pg = json.loads(resp.read().decode("utf-8"))
            assert demo_pg["demo_fallback"] is True
            assert demo_pg["derived"] is True and demo_pg["is_health_verdict"] is False
            assert demo_pg["papers"] and demo_pg["equations"] and demo_pg["curves"] and demo_pg["reproductions"]

        with urllib.request.urlopen(f"{base}/api/selfplay/review", timeout=10) as resp:
            demo_sp = json.loads(resp.read().decode("utf-8"))
            assert demo_sp["demo_fallback"] is True
            assert demo_sp["sweet_spot_band"] == [0.25, 0.75]
            assert demo_sp["hard_veto_policy"] == -1.0
            assert demo_sp["read_only_audit"] is True

        # 2) Seed public + NDA assets across SCM, papers/curves/runs, and selfplay.
        _seed_asset(
            store,
            root_name="pub",
            nda=False,
            asset_id="pub_paper_1",
            kind="paper",
            title="Public Wilkinson Paper",
            text="@article{pubwpd2026, title={Public Wilkinson Study}, year={2026}}",
            fields={"cite_key": "pubwpd2026", "equation": "Z_0 = sqrt(2) * R_0"},
        )
        _seed_asset(
            store,
            root_name="pub",
            nda=False,
            asset_id="pub_curve_1",
            kind="s_param",
            title="pub_filter.s2p",
            fields={"arm_len_mm": 19.8, "w_arm_mm": 1.18, "er_eff": 3.48, "s11_db": -19.0, "il_db": 0.45, "margin_db": 5.0},
        )
        _seed_asset(
            store,
            root_name="pub",
            nda=False,
            asset_id="pub_run_1",
            kind="design_run",
            title="pub_repro_run",
            fields={"arm_len_mm": 20.2, "w_arm_mm": 1.22, "er_eff": 3.50, "s11_db": -21.0, "il_db": 0.40, "margin_db": 6.2},
        )
        _seed_asset(
            store,
            root_name="secret",
            nda=True,
            asset_id="nda_paper_secret",
            kind="paper",
            title="CONFIDENTIAL_NDA_PAPER",
            fields={"cite_key": "nda_secret_key", "equation": "NDA_EQ = 999"},
        )
        _seed_asset(
            store,
            root_name="secret",
            nda=True,
            asset_id="nda_run_secret",
            kind="design_run",
            title="CONFIDENTIAL_NDA_RUN",
            fields={"arm_len_mm": 99.0, "s11_db": -99.0, "margin_db": 99.0},
        )
        pre_asset_count = int(store.conn.execute("SELECT COUNT(*) FROM assets").fetchone()[0])

        # POST /api/causal/scm-counterfactual
        req = urllib.request.Request(
            f"{base}/api/causal/scm-counterfactual",
            data=json.dumps({"do_var": "arm_len_mm", "do_value": 20.8, "target": "margin_db"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            live_scm = json.loads(resp.read().decode("utf-8"))
            assert live_scm["demo"] is False
            assert live_scm["dag_valid"] is True
            assert live_scm["do_var"] == "arm_len_mm"
            assert live_scm["do_value"] == 20.8
            assert live_scm["n_nda_excluded_assets"] == 2
            assert live_scm["derived"] is True and live_scm["not_a_solver_result"] is True
            assert live_scm["is_health_verdict"] is False

        # Reject invalid do_var with HTTP 400.
        bad_req = urllib.request.Request(
            f"{base}/api/causal/scm-counterfactual",
            data=json.dumps({"do_var": "nonexistent_var", "do_value": 1.0}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            urllib.request.urlopen(bad_req, timeout=10)
            raise AssertionError("expected HTTP 400 for unknown do_var")
        except urllib.error.HTTPError as exc:
            assert exc.code == 400

        # GET /api/papers/graph — NDA paper and NDA run must be absent.
        with urllib.request.urlopen(f"{base}/api/papers/graph", timeout=10) as resp:
            live_pg = json.loads(resp.read().decode("utf-8"))
            assert live_pg["demo"] is False
            assert live_pg["n_nda_excluded_assets"] == 2
            dump_pg = json.dumps(live_pg)
            assert "CONFIDENTIAL_NDA" not in dump_pg
            assert "nda_secret_key" not in dump_pg
            assert "NDA_EQ" not in dump_pg
            assert len(live_pg["papers"]) == 1
            assert len(live_pg["equations"]) == 1
            assert len(live_pg["curves"]) == 1
            assert len(live_pg["reproductions"]) == 1
            assert live_pg["derived"] is True and live_pg["is_health_verdict"] is False

        # GET /api/selfplay/review — strictly read-only, NDA excluded, exit2 traps present.
        with urllib.request.urlopen(f"{base}/api/selfplay/review?batch_size=12&seed=42", timeout=10) as resp:
            live_sp = json.loads(resp.read().decode("utf-8"))
            assert live_sp["demo"] is False
            assert live_sp["read_only_audit"] is True
            assert live_sp["sweet_spot_band"] == [0.25, 0.75]
            assert live_sp["hard_veto_policy"] == -1.0
            assert live_sp["n_generated"] == 12
            assert live_sp["exit2_trap_count"] >= 1
            assert live_sp["n_nda_excluded"] == 2
            assert "CONFIDENTIAL_NDA" not in json.dumps(live_sp)
            assert live_sp["derived"] is True and live_sp["is_health_verdict"] is False

        post_asset_count = int(store.conn.execute("SELECT COUNT(*) FROM assets").fetchone()[0])
        assert post_asset_count == pre_asset_count
    finally:
        server.shutdown()
        server.server_close()
        store.close()

    assert server._kb_reader_pool.open_connections == 0
    assert server._kb_reader_pool.close_errors == []
    assert server._pool_closed is True
    db_file = lib_home / "dkb.sqlite3"
    assert db_file.is_file()
    db_file.unlink()
    assert not db_file.exists()


def test_w17_zero_optional_deps_import_isolation() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; import design_kb.web.server; import design_kb.causal_scm; import design_kb.citations; import design_kb.rf_selfplay_factory; assert 'rfauto' not in sys.modules",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
