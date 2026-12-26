"""Regression tests for rfauto-kb 0.5.0 debloat & defect-root-cause convergence."""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
import threading
import tomllib
import urllib.error
import urllib.request
from pathlib import Path

from design_kb import __version__, mcp_content, orchestrator
from design_kb.citations import extract_and_link_paper_graph
from design_kb.features import BUILTIN_FEATURES
from design_kb.mcp_server import COMPACT_TOOLS, build_server, client_config
from design_kb.store import SCHEMA_VERSION, Store, utcnow
from design_kb.trajectory_export import export_trajectories, preview_trajectories
from design_kb.web.server import BoundedConcurrentHTTPServer, build_app

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = REPO_ROOT / "src" / "design_kb"


def test_v050_version_schema_deps_and_features() -> None:
    assert __version__ == "0.10.1"
    assert SCHEMA_VERSION == 15
    parsed = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert parsed["project"]["version"] == "0.10.1"
    deps = parsed["project"]["dependencies"]
    assert len(deps) == 2
    dep_names = {d.split(">=")[0].split("<")[0].strip().lower() for d in deps}
    assert dep_names == {"typer", "pyyaml"}
    assert len(BUILTIN_FEATURES) == 30
    assert all(spec.feature_id != "duckdb_analytics" for spec in BUILTIN_FEATURES)


def test_v050_removed_bloat_modules_absent() -> None:
    removed = (
        "visual_vlm_bridge",
        "rf_selfplay_factory",
        "step_prm",
        "causal_scm",
        "federated_privacy",
        "ed25519_pure",
        "physics_factory_index",
        "duckdb_bridge",
        "lineage_calibration_bridge",
        "xparam_loadpull",
    )
    for mod in removed:
        assert not (SRC_ROOT / f"{mod}.py").exists(), f"{mod}.py should be removed"
        assert importlib.util.find_spec(f"design_kb.{mod}") is None


def test_v050_mcp_default_compact_and_full_parity() -> None:
    srv_default = build_server()
    default_tools = {t.name for t in srv_default._tool_manager.list_tools()}
    assert default_tools == COMPACT_TOOLS
    assert len(default_tools) == 7

    cfg_default = client_config()
    assert "--profile" not in cfg_default["mcpServers"]["design-kb"]["args"]
    cfg_full = client_config(profile="full")
    assert cfg_full["mcpServers"]["design-kb"]["args"][-2:] == ["--profile", "full"]

    srv_full = build_server(profile="full")
    t_srv = {t.name for t in srv_full._tool_manager.list_tools()}
    t_meta = set(mcp_content.TOOL_META.keys())
    t_orch = set(orchestrator._EXPLICIT_TOOL_CATEGORIES.keys())
    assert len(t_srv) == len(t_meta) == len(t_orch) == 56
    assert t_srv == t_meta == t_orch


def test_v050_paper_graph_zero_cartesian_fake_edges() -> None:
    # Unlinked items must NEVER produce Cartesian-product fake edges.
    flat = extract_and_link_paper_graph(
        [{"cite_key": "p1", "title": "Paper A"}, {"cite_key": "p2", "title": "Paper B"}],
        equations=["f0 = c / (2 * L * sqrt(er))", "Z0 = 50"],
        digitized_curve_ids=["curve_a", "curve_b"],
        repro_run_ids=["run_1", "run_2"],
    )
    assert flat["n_nodes"] == 8
    assert flat["n_edges"] == 0
    assert flat["edges"] == []
    assert flat["unlinked_count"] == 8

    # Explicit shared IDs must link cleanly with recorded evidence_key.
    linked = extract_and_link_paper_graph(
        [
            {"cite_key": "smith2026", "title": "Coupler", "equations": ["Z0 = sqrt(2)*50"]},
            {"cite_key": "jones2026", "title": "Unrelated"},
        ],
        equations=[{"equation": "Z0 = sqrt(2)*50", "cite_key": "smith2026"}],
        digitized_curve_ids=[
            {"curve_id": "c_smith", "cite_key": "smith2026", "equation": "Z0 = sqrt(2)*50"},
            {"curve_id": "c_other"},
        ],
        repro_run_ids=[{"run_id": "r_smith", "curve_id": "c_smith"}],
    )
    assert linked["n_edges"] == 4
    assert all(e.get("evidence_key") for e in linked["edges"])
    edge_pairs = {(e["src"], e["dst"], e["rel"]) for e in linked["edges"]}
    assert ("curve:c_smith", "run:r_smith", "reproduced_by") in edge_pairs
    assert not any("jones2026" in e["src"] or "c_other" in e["dst"] for e in linked["edges"])


def test_v050_fts_writes_restricted_to_store_and_rebuild(tmp_path: Path) -> None:
    write_rx = re.compile(
        r"\b(INSERT\s+(OR\s+\w+\s+)?INTO|DELETE\s+FROM|UPDATE|DROP\s+TABLE)\s+assets_fts\b",
        re.IGNORECASE,
    )
    allowed = {SRC_ROOT / "store.py", SRC_ROOT / "search.py"}
    offenders: list[str] = []
    for path in sorted(SRC_ROOT.rglob("*.py")):
        if path in allowed:
            continue
        text = path.read_text(encoding="utf-8")
        if write_rx.search(text):
            offenders.append(str(path.relative_to(REPO_ROOT)))
    assert offenders == [], f"direct assets_fts SQL writes outside Store: {offenders}"

    # Verify Store fts_add / fts_remove keeps fts_rows synchronized.
    store = Store.open(tmp_path / "fts.sqlite3")
    try:
        now = utcnow()
        store.conn.execute(
            """
            INSERT INTO assets (
                asset_id, kind, title, text, fields_json, tags_json, locator, level, method, evidence_json, created_at
            ) VALUES ('a1', 'section', 'Coupler', 'branchline coupler 2.4 GHz', '{}', '[]', '', 1, 'syn', '{}', ?)
            """,
            (now,),
        )
        store.fts_add("a1", "coupler", "branchline coupler 2 4 ghz", "")
        store.commit()
        n_fts = store.conn.execute("SELECT COUNT(*) FROM assets_fts").fetchone()[0]
        n_map = store.conn.execute("SELECT COUNT(*) FROM fts_rows").fetchone()[0]
        assert n_fts == n_map == 1
        store.fts_remove("a1")
        store.commit()
        assert store.conn.execute("SELECT COUNT(*) FROM assets_fts").fetchone()[0] == 0
        assert store.conn.execute("SELECT COUNT(*) FROM fts_rows").fetchone()[0] == 0
    finally:
        store.close()


def test_v050_removed_web_routes_return_404_and_pool_closes_cleanly(tmp_path: Path) -> None:
    lib_home = tmp_path / "web_lib"
    server, store = build_app(lib_home, host="127.0.0.1", port=0, max_workers=8)
    assert isinstance(server, BoundedConcurrentHTTPServer)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        for route in (
            "/api/bounds-coverage",
            "/api/privacy-ledger",
            "/api/causal/scm-counterfactual",
            "/api/papers/graph",
            "/api/selfplay/review",
            "/api/waveform/coupling-compare",
        ):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}{route}", timeout=5)
                raise AssertionError(f"removed route unexpectedly returned 200: {route}")
            except urllib.error.HTTPError as exc:
                assert exc.code == 404, f"{route}: expected 404, got {exc.code}"

        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/causal/scm-counterfactual",
            data=json.dumps({"do_var": "arm_len_mm"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            urllib.request.urlopen(req, timeout=5)
            raise AssertionError("removed POST route unexpectedly returned 200")
        except urllib.error.HTTPError as exc:
            assert exc.code == 404

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=5) as resp:
            assert resp.status == 200
            status = json.loads(resp.read().decode("utf-8"))
            assert status["demo_fallback"] is True
    finally:
        server.shutdown()
        server.server_close()
        store.close()

    assert server._kb_reader_pool.open_connections == 0
    assert server._kb_reader_pool.close_errors == []
    db_file = lib_home / "dkb.sqlite3"
    assert db_file.is_file()
    db_file.unlink()
    assert not db_file.exists()


def test_v050_trajectory_export_only_sft_and_dpo(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "traj.sqlite3")
    try:
        for removed_fmt in ("grpo", "rlvr", "step_prm", "prm_dpo"):
            try:
                preview_trajectories(store, format=removed_fmt)
                raise AssertionError(f"expected ValueError for removed format {removed_fmt!r}")
            except ValueError:
                pass
            try:
                export_trajectories(store, tmp_path / f"{removed_fmt}.jsonl", format=removed_fmt)
                raise AssertionError(f"expected ValueError for removed format {removed_fmt!r}")
            except ValueError:
                pass
        res = preview_trajectories(store, format="sft")
        assert res["format"] == "sft"
        assert res["emitted"] == 0
    finally:
        store.close()


def test_v050_zero_optional_deps_import_isolation() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys; "
                "import design_kb, design_kb.citations, design_kb.mcp_server, "
                "design_kb.trajectory_export, design_kb.web.server; "
                "assert 'rfauto' not in sys.modules"
            ),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
