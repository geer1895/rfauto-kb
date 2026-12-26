"""Adversarial black-box regression & torture suite for design-kb (v0.10.2).

Covers every P0, P1, and P2 bug from the adversarial QA audit, including an
exhaustive 56-tool MCP NDA canary isolation test.
"""

from __future__ import annotations

import asyncio
import json
import threading
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from design_kb.cli import app
from design_kb.config import LibraryConfig, RootConfig
from design_kb.connectors import default_registry
from design_kb.connectors.archive import ZipExpander
from design_kb.connectors.sparam_file import SParamFileConnector
from design_kb.connectors.structured import json_depth_error
from design_kb.connectors.text import TextConnector
from design_kb.context import context_pack, neighborhood
from design_kb.contracts import AssetDraft, ExtractContext, FileRecord, Level
from design_kb.datasheet_compare import compare_parts
from design_kb.dimensionless import search_dimensionless_analogs
from design_kb.em_manifold import search_em_manifold
from design_kb.failure_radar import build_failure_radar
from design_kb.finder import find_by_spec
from design_kb.graph import neighbors
from design_kb.knowledge_gap import analyze_knowledge_gaps
from design_kb.lineage import build_design_lineage
from design_kb.pipeline import Ingestor
from design_kb.rational_fingerprint import extract_rational_fingerprint
from design_kb.robustness import compute_robustness_atlas
from design_kb.service import (
    antenna_patterns,
    compare_design_assets,
    get_asset_or_note,
    sparam_hygiene_report,
    verify_answer_citations,
    wave_fingerprint,
    waveform_features,
)
from design_kb.store import Store, extract_design_facet
from design_kb.tree_index import browse_tree, drill_down
from design_kb.waveform_features import extract_waveform_features
from design_kb.waveforms import rebuild_waveform_signatures
from design_kb.web.server import build_app

_NDA_CANARY = "NDA_LEAK_CANARY_77441"
_NDA_SUB = "SECRET_SUB_NDA"
_NDA_RUN = "nda_run_77"
_NDA_PART = "SECRET-PART-99"
_NDA_VAL_1 = "88.88"
_NDA_VAL_2 = "9.99"
_ALL_CANARIES = (_NDA_CANARY, _NDA_SUB, _NDA_RUN, _NDA_PART, _NDA_VAL_1, _NDA_VAL_2)


def _write_resonant_s2p(path: Path, *, f0_ghz: float = 3.5, q: float = 10.0, n_pts: int = 101) -> None:
    """Write a synthetic passive reciprocal resonant 2-port Touchstone file."""
    lines = ["# GHZ S RI R 50"]
    f_lo = max(0.5, f0_ghz - 1.5)
    f_hi = f0_ghz + 1.5
    for i in range(n_pts):
        f = f_lo + (f_hi - f_lo) * i / (n_pts - 1)
        x = 2.0 * q * (f - f0_ghz) / f0_ghz
        denom = 1.0 + 1j * x
        s21 = 0.9 / denom
        s11 = 1.0 - s21
        lines.append(
            f"{f:.6f} {s11.real:.6f} {s11.imag:.6f} {s21.real:.6f} {s21.imag:.6f} "
            f"{s21.real:.6f} {s21.imag:.6f} {s11.real:.6f} {s11.imag:.6f}"
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_wideband_s8p(path: Path, *, n_pts: int = 41) -> None:
    """Write a broadband well-matched 8-port channel (S11 <= -14 dB across 0.5-20 GHz)."""
    lines = ["# GHZ S RI R 50"]
    s11_mag = 10.0 ** (-16.0 / 20.0)
    thru_mag = 0.85
    for i in range(n_pts):
        f = 0.5 + 19.5 * i / (n_pts - 1)
        row = [f"{f:.6f}"]
        for r in range(8):
            for c in range(8):
                if r == c:
                    row.extend([f"{s11_mag:.6f}", "0.0"])
                elif (r % 2 == 0 and c == r + 1) or (r % 2 == 1 and c == r - 1):
                    row.extend([f"{thru_mag:.6f}", "0.0"])
                else:
                    row.extend(["0.01", "0.0"])
        lines.append(" ".join(row))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _add_raw_asset(
    store: Store,
    root_name: str,
    root_id: str,
    root_path: Path,
    rel_path: str,
    draft: AssetDraft,
    sha: str,
) -> str:
    rec = FileRecord(
        path=root_path / rel_path,
        rel_path=rel_path,
        name=Path(rel_path).name,
        ext=Path(rel_path).suffix.lstrip(".").lower(),
        size=128,
        mtime_ns=1,
        content_sha256=sha,
        root_id=root_id,
        root_path=root_path,
    )
    fid = store.upsert_file(rec)
    aids = store.replace_assets(
        fid, [draft], content_sha256=sha, connector_id="test", connector_version="1"
    )
    store.finish_file(fid, status="ok", connector_id="test", connector_version="1", level=int(draft.level))
    return aids[0]


def _build_mixed_nda_library(tmp_path: Path) -> dict[str, Any]:
    """Create a populated library with both public and nda=1 canary roots."""
    home = tmp_path / "lib"
    pub_dir = tmp_path / "pub"
    nda_dir = tmp_path / "nda"
    pub_dir.mkdir(parents=True)
    nda_dir.mkdir(parents=True)
    home.mkdir(parents=True)

    # Public files
    _write_resonant_s2p(pub_dir / "filter_pub.s2p", f0_ghz=3.5, q=10.0)
    (pub_dir / "datasheet_lna.md").write_text(
        "# ACME-LNA-200 Datasheet\n\n"
        "Part Number: ACME-LNA-200\n"
        "Gain: 18.5 dB\n"
        "Noise Figure: 0.95 dB\n"
        "OIP3: 32.0 dBm\n"
        "IIP3: 13.5 dBm\n",
        encoding="utf-8",
    )
    (pub_dir / "datasheet_zeta.md").write_text(
        "# ZETA-LNA-300 Datasheet\n\n"
        "Part Number: ZETA-LNA-300\n"
        "Gain: 21.0 dB\n"
        "Noise Figure: 1.2 dB\n"
        "Substrate: RO4350B\n",
        encoding="utf-8",
    )

    # NDA files with canary values
    _write_resonant_s2p(nda_dir / "secret_filter_nda.s2p", f0_ghz=5.5, q=12.0)
    (nda_dir / "secret_ds.md").write_text(
        f"# {_NDA_PART}\n\n"
        f"Part Number: {_NDA_PART}\n"
        f"Marker: {_NDA_CANARY}\n"
        "Gain: 29.5 dB\n"
        "Noise Figure: 0.33 dB\n"
        "Dk: 12.34\n",
        encoding="utf-8",
    )

    cfg = LibraryConfig(
        home=home,
        roots=[
            RootConfig(name="pub", path=pub_dir, nda=False),
            RootConfig(name="nda", path=nda_dir, nda=True),
        ],
    )
    cfg.save()
    store = Store.open(home / "dkb.sqlite3")
    ing = Ingestor(store, default_registry(), home, cfg.ingest)
    for r in cfg.roots:
        ing.scan(r)

    pub_id = store.get_root("pub")["id"]
    nda_id = store.get_root("nda")["id"]

    # Add structured public + NDA runs, eval points, antenna pattern, and note
    pub_run_aid = _add_raw_asset(
        store,
        "pub",
        pub_id,
        pub_dir,
        "runs/pub_run.json",
        AssetDraft(
            kind="design_run",
            title="Public branchline coupler run",
            locator="run",
            text="branchline_coupler RO4350B public run",
            fields={
                "template_family": "branchline_coupler",
                "run_id": "pub_run_1",
                "band_ghz": [2.2, 2.6],
                "substrate": "RO4350B",
                "er": 3.48,
                "h_mm": 0.508,
                "fidelity_tier": "hfss",
                "solver": "hfss",
                "real_solver": True,
                "feasible": False,
                "status": "failed",
                "cost": 0.42,
                "s11_max_db": -8.0,
                "s21_min_db": -3.5,
                "params": {"w_mm": 1.1, "l_mm": 18.0},
            },
            level=Level.PARSED,
        ),
        sha="a" * 64,
    )
    pub_eval_aid = _add_raw_asset(
        store,
        "pub",
        pub_id,
        pub_dir,
        "runs/pub_eval.json",
        AssetDraft(
            kind="eval_point",
            title="Public eval point",
            locator="trial1",
            text="branchline_coupler RO4350B public eval",
            fields={
                "template_family": "branchline_coupler",
                "run_id": "pub_run_1",
                "band_ghz": [2.2, 2.6],
                "substrate": "RO4350B",
                "er": 3.48,
                "h_mm": 0.508,
                "fidelity_tier": "hfss",
                "solver": "hfss",
                "real_solver": True,
                "feasible": True,
                "cost": 0.12,
                "s11_max_db": -18.0,
                "s21_min_db": -3.1,
                "params": {"w_mm": 1.2, "l_mm": 17.5},
            },
            level=Level.PARSED,
        ),
        sha="b" * 64,
    )
    nda_run_aid = _add_raw_asset(
        store,
        "nda",
        nda_id,
        nda_dir,
        "runs/nda_run.json",
        AssetDraft(
            kind="design_run",
            title=f"{_NDA_CANARY} run",
            locator="s1",
            text=f"branchline_coupler {_NDA_CANARY} {_NDA_SUB} {_NDA_RUN} {_NDA_VAL_1} {_NDA_VAL_2}",
            fields={
                "template_family": "branchline_coupler",
                "run_id": _NDA_RUN,
                "band_ghz": [2.2, 2.6],
                "substrate": _NDA_SUB,
                "er": 9.99,
                "h_mm": 1.5,
                "fidelity_tier": "hfss",
                "solver": "hfss",
                "real_solver": True,
                "feasible": False,
                "status": "failed",
                "cost": 0.99,
                "s11_max_db": -4.0,
                "s21_min_db": -7.0,
                "params": {"secret_w": 88.88, "secret_l": 9.99},
            },
            level=Level.PARSED,
        ),
        sha="c" * 64,
    )
    nda_eval_aid = _add_raw_asset(
        store,
        "nda",
        nda_id,
        nda_dir,
        "runs/nda_eval.json",
        AssetDraft(
            kind="eval_point",
            title=f"{_NDA_CANARY} eval",
            locator="s1",
            text=f"branchline_coupler {_NDA_CANARY} {_NDA_SUB} {_NDA_VAL_1} {_NDA_VAL_2}",
            fields={
                "template_family": "branchline_coupler",
                "run_id": _NDA_RUN,
                "band_ghz": [2.2, 2.6],
                "substrate": _NDA_SUB,
                "er": 9.99,
                "h_mm": 1.5,
                "fidelity_tier": "hfss",
                "solver": "hfss",
                "real_solver": True,
                "feasible": True,
                "cost": 0.05,
                "s11_max_db": -25.0,
                "s21_min_db": -3.0,
                "params": {"secret_w": 88.88, "secret_l": 9.99},
            },
            level=Level.PARSED,
        ),
        sha="d" * 64,
    )
    nda_ant_aid = _add_raw_asset(
        store,
        "nda",
        nda_id,
        nda_dir,
        "ant/nda_ant.json",
        AssetDraft(
            kind="antenna_pattern",
            title=f"{_NDA_CANARY} antenna",
            locator="p1",
            text=_NDA_CANARY,
            fields={"peak_gain_dbi": 19.5, "secret": _NDA_CANARY},
            level=Level.PARSED,
        ),
        sha="e" * 64,
    )
    # Create an NDA note referencing nda_run_aid
    nda_note_id = store.add_note(
        f"Secret insight {_NDA_CANARY} on {_NDA_SUB}",
        [(nda_run_aid, _NDA_CANARY)],
        scope_template="branchline_coupler",
        origin="person",
        status="approved",
    )
    store.conn.commit()
    rebuild_waveform_signatures(store)

    pub_s2p_row = store.conn.execute(
        "SELECT fa.asset_id FROM file_assets fa JOIN files f ON f.file_id = fa.file_id "
        "WHERE f.rel_path = 'filter_pub.s2p' LIMIT 1"
    ).fetchone()
    nda_s2p_row = store.conn.execute(
        "SELECT fa.asset_id, f.file_id FROM file_assets fa JOIN files f ON f.file_id = fa.file_id "
        "WHERE f.rel_path = 'secret_filter_nda.s2p' LIMIT 1"
    ).fetchone()
    nda_ds_row = store.conn.execute(
        "SELECT fa.asset_id, f.file_id FROM file_assets fa JOIN files f ON f.file_id = fa.file_id "
        "WHERE f.rel_path = 'secret_ds.md' LIMIT 1"
    ).fetchone()
    store.close()

    return {
        "home": home,
        "pub_dir": pub_dir,
        "nda_dir": nda_dir,
        "cfg": cfg,
        "pub_run_aid": pub_run_aid,
        "pub_eval_aid": pub_eval_aid,
        "nda_run_aid": nda_run_aid,
        "nda_eval_aid": nda_eval_aid,
        "nda_ant_aid": nda_ant_aid,
        "nda_note_id": str(nda_note_id),
        "pub_s2p_aid": str(pub_s2p_row[0]),
        "nda_s2p_aid": str(nda_s2p_row[0]),
        "nda_s2p_fid": str(nda_s2p_row[1]),
        "nda_ds_aid": str(nda_ds_row[0]),
        "nda_ds_fid": str(nda_ds_row[1]),
    }


def _assert_no_canary(
    payload: Any,
    label: str,
    *,
    ignore: tuple[str, ...] = (),
) -> None:
    blob = json.dumps(payload, ensure_ascii=False, default=str)
    for canary in _ALL_CANARIES:
        if canary in ignore:
            continue
        assert canary not in blob, f"NDA canary {canary!r} leaked via {label}: {blob[:600]}"


# ---------------------------------------------------------------------------
# P0 Tests
# ---------------------------------------------------------------------------


def test_p0_em_manifold_readonly_web_no_delete(tmp_path: Path) -> None:
    env = _build_mixed_nda_library(tmp_path)
    db_path = env["home"] / "dkb.sqlite3"
    # Ensure em_manifold_index is empty while design_facets is populated
    rw = Store.open(db_path)
    rw.conn.execute("DELETE FROM em_manifold_index")
    rw.conn.commit()
    assert rw.conn.execute("SELECT COUNT(*) FROM design_facets").fetchone()[0] > 0
    rw.close()

    # Direct read-only search_em_manifold must not raise OperationalError
    ro_store = Store.open(db_path, readonly=True)
    try:
        res = search_em_manifold(ro_store, target_features={"f0_ghz": 2.4, "er": 3.5}, top_k=5)
        assert res["derived"] is True
        assert ro_store.conn.execute("SELECT COUNT(*) FROM em_manifold_index").fetchone()[0] == 0
    finally:
        ro_store.close()

    # Web GET /api/em-manifold on read-only DB must return HTTP 200 JSON (never drop TCP)
    server, main_store = build_app(env["home"], port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/api/em-manifold?f0=3.5"
        with urllib.request.urlopen(url, timeout=10) as resp:
            assert resp.status == 200
            data = json.loads(resp.read().decode("utf-8"))
            assert data["derived"] is True
    finally:
        server.shutdown()
        server.server_close()
        main_store.close()
        thread.join(timeout=5)


def test_p0_deep_nested_json_guard_keeps_db_healthy(tmp_path: Path) -> None:
    deep_json = "[" * 2000 + "1" + "]" * 2000
    assert json_depth_error(deep_json) is not None
    assert json_depth_error('{"a": "[[[[[not nesting"}') is None

    home = tmp_path / "lib"
    data = tmp_path / "data"
    home.mkdir()
    data.mkdir()
    (data / "deep_nested.json").write_text(deep_json, encoding="utf-8")
    (data / "ok.json").write_text('{"n_ports": 2, "kind": "filter"}', encoding="utf-8")

    cfg = LibraryConfig(home=home, roots=[RootConfig(name="r", path=data)])
    cfg.save()
    store = Store.open(home / "dkb.sqlite3")
    Ingestor(store, default_registry(), home, cfg.ingest).scan(cfg.roots[0])
    bad_count = store.conn.execute(
        "SELECT COUNT(*) FROM assets WHERE json_valid(fields_json) = 0"
    ).fetchone()[0]
    assert bad_count == 0
    store.close()

    runner = CliRunner()
    r_stats = runner.invoke(app, ["--home", str(home), "stats", "--by", "kind", "--json"])
    assert r_stats.exit_code == 0, r_stats.stdout + r_stats.stderr
    assert json.loads(r_stats.stdout)["by"] == "kind"

    r_search = runner.invoke(app, ["--home", str(home), "search", "filter", "--where", "n_ports=2", "--json"])
    assert r_search.exit_code == 0, r_search.stdout + r_search.stderr
    json.loads(r_search.stdout)


def test_p0_wave_fingerprint_by_asset_id_matches_by_path(tmp_path: Path) -> None:
    env = _build_mixed_nda_library(tmp_path)
    store = Store.open(env["home"] / "dkb.sqlite3")
    try:
        fp_id = wave_fingerprint(store, env["pub_s2p_aid"])
        fp_path = wave_fingerprint(store, str(env["pub_dir"] / "filter_pub.s2p"))
        assert fp_id["has_features"] is True
        assert fp_path["has_features"] is True
        assert fp_id["fingerprint_summary"]["n_poles"] >= 1
        assert fp_id["fingerprint_summary"]["dominant_f0_hz"] == pytest.approx(
            fp_path["fingerprint_summary"]["dominant_f0_hz"], rel=0.05
        )
        # Also verify direct tuple input works in extract_rational_fingerprint
        freqs = [1e9 + i * 1e8 for i in range(41)]
        tuples = [(1.0 / (1.0 + 1j * (f - 3e9) / 0.2e9)) for f in freqs]
        pairs = [(z.real, z.imag) for z in tuples]
        fp_tup = extract_rational_fingerprint(freqs, pairs, mode="s21")
        assert fp_tup["has_features"] is True
    finally:
        store.close()


def test_p0_datasheet_compare_multiline_oip3_iip3_and_substrate(tmp_path: Path) -> None:
    env = _build_mixed_nda_library(tmp_path)
    store = Store.open(env["home"] / "dkb.sqlite3")
    try:
        res = compare_parts(store, ["ACME-LNA-200", "ZETA-LNA-300"])
        assert "gain_db" in res["metrics"]
        assert "nf_db" in res["metrics"]
        assert "oip3_dbm" in res["metrics"]
        assert "iip3_dbm" in res["metrics"]
        assert res["matrix"]["gain_db"]["ACME-LNA-200"]["value"] == pytest.approx(18.5)
        assert res["matrix"]["nf_db"]["ACME-LNA-200"]["value"] == pytest.approx(0.95)
        assert res["matrix"]["oip3_dbm"]["ACME-LNA-200"]["value"] == pytest.approx(32.0)
        assert res["matrix"]["iip3_dbm"]["ACME-LNA-200"]["value"] == pytest.approx(13.5)
        assert not any(c["metric"] in ("ip3_dbm", "oip3_dbm", "iip3_dbm") for c in res["conflicts"])

        tm = {row["part"]: row for row in res["tradeoff_matrix"]}
        assert tm["ACME-LNA-200"]["substrate"] is None  # never falls back to part name
        assert tm["ZETA-LNA-300"]["substrate"] == "RO4350B"
    finally:
        store.close()


# ---------------------------------------------------------------------------
# P1 Tests: 8 NDA modules + direct-ID gates + 56-tool MCP exhaustive test
# ---------------------------------------------------------------------------


def test_p1_all_8_modules_block_nda_canaries(tmp_path: Path) -> None:
    env = _build_mixed_nda_library(tmp_path)
    store = Store.open(env["home"] / "dkb.sqlite3")
    try:
        _assert_no_canary(context_pack(store, "branchline_coupler"), "context_pack")
        _assert_no_canary(build_failure_radar(store), "failure_radar")
        _assert_no_canary(analyze_knowledge_gaps(store), "knowledge_gap")
        _assert_no_canary(build_design_lineage(store, "branchline_coupler"), "lineage")
        _assert_no_canary(compute_robustness_atlas(store, template="branchline_coupler"), "robustness")
        _assert_no_canary(find_by_spec(store, template_family="branchline_coupler"), "finder")
        _assert_no_canary(
            search_dimensionless_analogs(store, target_f0_ghz=2.4, target_er=3.5),
            "dimensionless",
        )
        ds_res = compare_parts(store, [_NDA_PART, "ACME-LNA-200"])
        assert ds_res["coverage"][_NDA_PART]["matched_assets"] == 0
        assert ds_res["coverage"][_NDA_PART]["populated_metrics"] == 0
        for row in ds_res["matrix"].values():
            assert row[_NDA_PART] is None
        _assert_no_canary(ds_res, "datasheet_compare", ignore=(_NDA_PART,))
    finally:
        store.close()


def test_p1_direct_id_nda_gates_service_cli_and_web(tmp_path: Path) -> None:
    env = _build_mixed_nda_library(tmp_path)
    store = Store.open(env["home"] / "dkb.sqlite3")
    try:
        assert get_asset_or_note(store, env["nda_run_aid"]) is None
        assert get_asset_or_note(store, f"note:{env['nda_note_id']}") is None
        with pytest.raises(ValueError):
            compare_design_assets(store, [env["pub_run_aid"], env["nda_run_aid"]])
        with pytest.raises(ValueError):
            neighborhood(store, env["nda_run_aid"])
        _assert_no_canary(neighbors(store, [env["nda_run_aid"]]), "graph.neighbors")
        assert browse_tree(store, file_id=env["nda_ds_fid"])["files"] == []
        assert drill_down(store, file_id=env["nda_ds_fid"], locator="s1")["found"] is False
        with pytest.raises(KeyError):
            sparam_hygiene_report(store, env["nda_s2p_aid"])
        assert waveform_features(store, env["nda_s2p_aid"]) is None
        with pytest.raises(KeyError):
            wave_fingerprint(store, env["nda_s2p_aid"])
        assert antenna_patterns(store, env["nda_ant_aid"])["found"] is False
        _assert_no_canary(antenna_patterns(store), "antenna_patterns list")
        cit = verify_answer_citations(store, [{"asset_id": env["nda_run_aid"], "quote": _NDA_CANARY}])
        assert cit["verified"] == 0
        assert cit["items"][0]["ok"] is False
        _assert_no_canary(cit, "verify_answer_citations", ignore=(_NDA_CANARY,))
    finally:
        store.close()

    runner = CliRunner()
    assert runner.invoke(app, ["--home", str(env["home"]), "get", env["nda_run_aid"]]).exit_code != 0
    assert (
        runner.invoke(
            app, ["--home", str(env["home"]), "compare", f"{env['pub_run_aid']},{env['nda_run_aid']}"]
        ).exit_code
        != 0
    )

    server, main_store = build_app(env["home"], port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        for ep in (
            f"/api/asset/{env['nda_run_aid']}",
            f"/api/graph/{env['nda_run_aid']}",
            f"/api/waveform-features?asset_id={env['nda_s2p_aid']}",
        ):
            with pytest.raises(urllib.error.HTTPError) as exc:
                urllib.request.urlopen(base + ep, timeout=5)
            assert exc.value.code == 404, ep
        # /api/lineage without template on non-empty DB must return 400
        with pytest.raises(urllib.error.HTTPError) as exc_lin:
            urllib.request.urlopen(base + "/api/lineage", timeout=5)
        assert exc_lin.value.code == 400
    finally:
        server.shutdown()
        server.server_close()
        main_store.close()
        thread.join(timeout=5)


def test_p1_exhaustive_all_56_mcp_tools_zero_nda_leak(tmp_path: Path) -> None:
    mcp_mod = pytest.importorskip("design_kb.mcp_server")
    env = _build_mixed_nda_library(tmp_path)
    server = mcp_mod.build_server(env["home"], profile="full")

    async def _run() -> list[str]:
        tools = await server.list_tools()
        names = [t.name for t in tools]
        assert len(names) == 56, f"expected 56 full MCP tools, got {len(names)}"

        call_args: dict[str, dict[str, Any]] = {
            "dkb_search": {"query": "branchline_coupler"},
            "dkb_get": {"asset_id": env["nda_run_aid"]},
            "dkb_verify_citations": {"citations": [{"asset_id": env["nda_run_aid"], "quote": _NDA_CANARY}]},
            "dkb_read_file": {"root": "nda", "rel_path": "secret_ds.md"},
            "dkb_case": {"template": "branchline_coupler"},
            "dkb_accelerate": {"template": "branchline_coupler"},
            "dkb_wave_search": {"f_min_ghz": 1.0, "f_max_ghz": 10.0},
            "dkb_status": {},
            "dkb_coverage": {},
            "dkb_stats": {"by": "kind"},
            "dkb_prior_pack": {"template_family": "branchline_coupler"},
            "dkb_context": {"query": "branchline_coupler"},
            "dkb_graph": {"asset_id": env["nda_run_aid"]},
            "dkb_scan": {"dry_run": True},
            "dkb_diagnose": {"template": "branchline_coupler", "symptom": "return loss"},
            "dkb_prior_spec": {"template_family": "branchline_coupler"},
            "dkb_compare": {"asset_ids": [env["pub_run_aid"], env["nda_run_aid"]]},
            "dkb_find_design": {"template_family": "branchline_coupler"},
            "dkb_graph_neighbors": {"asset_ids": [env["nda_run_aid"]]},
            "dkb_pareto_front": {
                "template_family": "branchline_coupler",
                "objectives": ["s11_max_db:min", "s21_min_db:max"],
            },
            "dkb_transfer_prior": {
                "template_family": "branchline_coupler",
                "target_f0_ghz": 2.4,
            },
            "dkb_record_note": {
                "claim": "public test note",
                "evidence": [{"asset_id": env["pub_run_aid"], "quote": "branchline_coupler"}],
            },
            "dkb_nearest_eval": {"template": "branchline_coupler", "params": {"w_mm": 1.1}},
            "dkb_jacobian": {"template": "branchline_coupler"},
            "dkb_waveform_features": {"asset_id": env["nda_s2p_aid"]},
            "dkb_consolidate_summary": {},
            "dkb_compare_curves": {
                "asset_id_a": env["pub_s2p_aid"],
                "asset_id_b": env["nda_s2p_aid"],
            },
            "dkb_dimensionless_analogs": {"target_f0_ghz": 2.4, "target_er": 3.5},
            "dkb_fidelity_bias": {"template": "branchline_coupler"},
            "dkb_hypergraph_impact": {"template": "branchline_coupler", "param": "w_mm"},
            "dkb_antenna_patterns": {},
            "dkb_features": {},
            "dkb_search_explain": {"query": "branchline_coupler"},
            "dkb_browse_tree": {"file_id": env["nda_ds_fid"]},
            "dkb_note_conflicts": {"template": "branchline_coupler"},
            "dkb_failure_radar": {},
            "dkb_em_manifold": {"target_features": {"f0_ghz": 2.4, "er": 3.5}},
            "dkb_knowledge_gap": {},
            "dkb_design_lineage": {"template": "branchline_coupler"},
            "dkb_auto_dossier": {"template": "branchline_coupler"},
            "dkb_bench_diagnose": {"template": "branchline_coupler"},
            "dkb_robustness": {"template": "branchline_coupler"},
            "dkb_sparam_hygiene": {"asset_id": env["nda_s2p_aid"]},
            "dkb_compat": {"folder": str(env["nda_dir"])},
            "dkb_manifest": {},
            "dkb_discover_tools": {"query": "search"},
            "dkb_design_brief": {"template": "branchline_coupler"},
            "dkb_convergence": {},
            "dkb_compare_parts": {"names": [_NDA_PART, "ACME-LNA-200"]},
            "dkb_solver_hints": {"template": "branchline_coupler"},
            "dkb_export_targets": {"template": "branchline_coupler"},
            "dkb_diagnose_symptom": {"symptom": "poor_isolation"},
            "dkb_hygiene_audit": {},
            "dkb_inspect_rfpack": {"zip_path": str(env["nda_dir"] / "missing.rfpack.zip")},
            "dkb_export_trajectories": {"out_path": str(tmp_path / "traj.jsonl")},
            "dkb_wave_fingerprint": {"target": env["nda_s2p_aid"]},
        }
        assert set(call_args) == set(names)
        leaks: list[str] = []
        for name in names:
            res = await server.call_tool(name, call_args[name])
            ignore: tuple[str, ...] = ()
            if name == "dkb_verify_citations":
                ignore = (_NDA_CANARY,)
            elif name == "dkb_compare_parts":
                ignore = (_NDA_PART,)
            try:
                _assert_no_canary(res, f"MCP:{name}", ignore=ignore)
            except AssertionError as exc:
                leaks.append(str(exc).splitlines()[0])
        assert not leaks, "NDA leaks detected across 56 MCP tools:\n" + "\n".join(leaks)
        return names

    tested = asyncio.run(_run())
    assert len(tested) == 56


def test_p1_touchstone_negative_freq_and_reciprocity_null(tmp_path: Path) -> None:
    p_neg = tmp_path / "neg.s2p"
    p_neg.write_text(
        "# GHZ S RI R 50\n"
        "-1.0 0.1 0.0 0.9 0.0 0.9 0.0 0.1 0.0\n"
        "1.0 0.1 0.0 0.9 0.0 0.9 0.0 0.1 0.0\n"
        "2.0 0.1 0.0 0.9 0.0 0.9 0.0 0.1 0.0\n",
        encoding="utf-8",
    )
    rec = FileRecord(
        path=p_neg,
        rel_path="neg.s2p",
        name="neg.s2p",
        ext="s2p",
        size=p_neg.stat().st_size,
        mtime_ns=1,
        content_sha256="0" * 64,
        root_id="r",
        root_path=tmp_path,
    )
    ctx = ExtractContext(file=rec, work_dir=tmp_path, derived_dir=tmp_path, settings={})
    draft = next(iter(SParamFileConnector().extract(ctx)))
    assert draft.fields["f_min_hz"] >= 0.0
    assert draft.fields["derived"]["quality"]["reciprocity_dev_db"] is None
    facet = extract_design_facet("s_param", draft.fields)
    assert facet is None or facet["f_min_ghz"] is None or facet["f_min_ghz"] >= 0.0
    assert facet is None or facet["bw_pct"] is None or facet["bw_pct"] < 200.0


def test_p1_wideband_s8p_no_bogus_3900_fbw(tmp_path: Path) -> None:
    p8 = tmp_path / "diff_channel_8p.s8p"
    _write_wideband_s8p(p8)
    freqs = [0.5e9 + 19.5e9 * i / 40 for i in range(41)]
    s11 = [(10.0 ** (-16.0 / 20.0), 0.0)] * 41
    s21 = [(0.85, 0.0)] * 41
    feats = extract_waveform_features(freqs, {"s11": s11, "s21": s21}, n_ports=8)
    assert feats["fbw_10db_pct"] is None
    assert "bw_10db_unavailable_no_crossings_in_sweep" in (feats.get("warnings") or [])


# ---------------------------------------------------------------------------
# P2 Tests
# ---------------------------------------------------------------------------


def test_p2_cli_uninit_status_init_hint_home_hoist_and_commas(tmp_path: Path) -> None:
    runner = CliRunner()
    uninit = tmp_path / "uninit"
    r_status = runner.invoke(app, ["--home", str(uninit), "status", "--json"])
    assert r_status.exit_code != 0
    assert not (uninit / "dkb.sqlite3").exists()

    fresh = tmp_path / "fresh"
    r_init = runner.invoke(app, ["--home", str(fresh), "init"])
    assert r_init.exit_code == 0
    assert "missing dkb.sqlite3" not in (r_init.output or "")

    # Global --home placed after subcommand
    r_hoist = runner.invoke(app, ["status", "--home", str(fresh), "--json"])
    assert r_hoist.exit_code == 0, r_hoist.output

    # compare-parts splits comma-separated names
    r_cmp = runner.invoke(app, ["--home", str(fresh), "compare-parts", "ACME-LNA-200,ZETA-LNA-300", "--json"])
    assert r_cmp.exit_code == 0, r_cmp.output
    assert json.loads(r_cmp.stdout)["parts"] == ["ACME-LNA-200", "ZETA-LNA-300"]


def test_p2_wave_search_standalone_smith_chart(tmp_path: Path) -> None:
    env = _build_mixed_nda_library(tmp_path)
    runner = CliRunner()
    r = runner.invoke(
        app,
        ["--home", str(env["home"]), "wave-search", "--gamma-re", "0.0", "--gamma-im", "0.0", "--gamma-radius", "1.0", "--json"],
    )
    assert r.exit_code == 0, r.output
    payload = json.loads(r.stdout)
    assert payload["mode"] == "mask"
    _assert_no_canary(payload, "wave-search smith chart")


def test_p2_text_binary_utf16_tail_and_zip_bomb_guard(tmp_path: Path) -> None:
    # 1. Binary blob disguised as .txt must be rejected
    bin_txt = tmp_path / "binary_as_txt.txt"
    bin_txt.write_bytes(b"\x80\xff\x00\xfe\x9f\x81\x00\xfe" * 20)
    rec_bin = FileRecord(
        path=bin_txt, rel_path="binary_as_txt.txt", name="binary_as_txt.txt", ext="txt",
        size=bin_txt.stat().st_size, mtime_ns=1, content_sha256="1" * 64, root_id="r", root_path=tmp_path,
    )
    with pytest.raises(ValueError, match="binary"):
        list(TextConnector().extract(ExtractContext(file=rec_bin, work_dir=tmp_path, derived_dir=tmp_path, settings={})))

    # 2. Oversized UTF-16 LE text file (>400 KB) must decode tail without U+FFFD
    big_u16 = tmp_path / "big_utf16.txt"
    content = ("RF filter measurement line 12345\n" * 10_000)
    big_u16.write_bytes(content.encode("utf-16"))
    assert big_u16.stat().st_size > 400_000
    rec_u16 = FileRecord(
        path=big_u16, rel_path="big_utf16.txt", name="big_utf16.txt", ext="txt",
        size=big_u16.stat().st_size, mtime_ns=1, content_sha256="2" * 64, root_id="r", root_path=tmp_path,
    )
    drafts = list(TextConnector().extract(ExtractContext(file=rec_u16, work_dir=tmp_path, derived_dir=tmp_path, settings={})))
    assert drafts
    for d in drafts:
        assert "\ufffd" not in (d.text or "")

    # 3. 5 KB -> 5 MB zip bomb blocked by default compression ratio guard
    bomb = tmp_path / "bomb_5mb.zip"
    with zipfile.ZipFile(bomb, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("aaa.txt", b"A" * (5 * 1024 * 1024))
    work = tmp_path / "work"
    work.mkdir()
    rec_bomb = FileRecord(
        path=bomb, rel_path="bomb_5mb.zip", name="bomb_5mb.zip", ext="zip",
        size=bomb.stat().st_size, mtime_ns=1, content_sha256="3" * 64, root_id="r", root_path=tmp_path,
    )
    out = list(ZipExpander().expand(ExtractContext(file=rec_bomb, work_dir=work, derived_dir=tmp_path, settings={"interesting": ("txt",)})))
    assert out == []
