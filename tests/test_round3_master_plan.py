"""Round-3 master plan regression tests: NDA lockdown, formats, rescue, coverage."""

from __future__ import annotations

import json
import math
import sqlite3
import threading
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from design_kb import __version__
from design_kb.citations import verify_citations
from design_kb.cli import app
from design_kb.config import IngestSettings, LibraryConfig
from design_kb.connectors.ads import _parse_subst_xml
from design_kb.connectors.ansys import parse_aedt_static
from design_kb.connectors.mineru_marker import MinerUMarkerBridge
from design_kb.connectors.pcb_exchange import GerberConnector
from design_kb.connectors.pdf import PdfConnector
from design_kb.connectors.sparam_file import SParamFileConnector, read_curve
from design_kb.contracts import AssetDraft, ExtractContext, FileRecord
from design_kb.eval import diff_reports, evaluate, load_cases
from design_kb.federation import AttachedLibrarySpec
from design_kb.mcp_budget import apply_token_budget, estimate_tokens
from design_kb.mcp_content import TOOL_META
from design_kb.mcp_server import COMPACT_TOOLS, build_server
from design_kb.memory import NoteRejected, add_note, notes_for
from design_kb.plugins.rfauto import RfAutoKbHook
from design_kb.priors import _map_elites_cell, build_prior_spec
from design_kb.service import (
    federated_search_assets,
    library_coverage,
    verify_answer_citations,
)
from design_kb.store import SCHEMA_VERSION, Store
from design_kb.web import demo_fallback
from design_kb.web.server import build_app


def _seed_nda_fixture(tmp_path: Path) -> tuple[Path, Store, dict[str, str]]:
    """Seed one public root and one NDA root with assets, antenna patterns, and notes."""
    home = tmp_path / "lib"
    pub_dir = tmp_path / "pub"
    nda_dir = tmp_path / "secret"
    pub_dir.mkdir(parents=True, exist_ok=True)
    nda_dir.mkdir(parents=True, exist_ok=True)
    (pub_dir / "pub.md").write_text("public wilkinson note\n", encoding="utf-8")
    (nda_dir / "nda.md").write_text("top secret alpha-999 value\n", encoding="utf-8")

    cfg = LibraryConfig.load(home)
    from design_kb.config import RootConfig

    cfg.roots = [
        RootConfig(name="pub", path=pub_dir, nda=False),
        RootConfig(name="secret", path=nda_dir, nda=True),
    ]
    cfg.save()

    store = Store.open(home / "dkb.sqlite3")
    store.upsert_root("r_pub", "pub", str(pub_dir), False, {})
    store.upsert_root("r_nda", "secret", str(nda_dir), True, {})

    pub_rec = FileRecord(
        root_id="r_pub", root_path=pub_dir, path=pub_dir / "pub.md",
        rel_path="pub.md", name="pub.md", ext="md", size=24, mtime_ns=1, content_sha256="sha_pub",
    )
    nda_rec = FileRecord(
        root_id="r_nda", root_path=nda_dir, path=nda_dir / "nda.md",
        rel_path="nda.md", name="nda.md", ext="md", size=28, mtime_ns=1, content_sha256="sha_nda",
    )
    f_pub = store.upsert_file(pub_rec)
    f_nda = store.upsert_file(nda_rec)
    a_pub = store.replace_assets(
        f_pub,
        [AssetDraft(kind="section", title="Public Guide", text="public wilkinson isolation 20 dB", locator="s1", level=1, method="t")],
        content_sha256="sha_pub", connector_id="t", connector_version="1",
    )[0]
    a_nda = store.replace_assets(
        f_nda,
        [AssetDraft(kind="section", title="Secret Spec", text="top secret alpha-999 proprietary 42.5 dB", locator="s1", level=1, method="t")],
        content_sha256="sha_nda", connector_id="t", connector_version="1",
    )[0]

    pub_ant = store.add_asset(
        f_pub,
        AssetDraft(
            kind="antenna_pattern", title="Public Patch", text="public patch pattern",
            locator="p1", level=2, method="t",
            fields={"format": "ffe", "peak_gain_dbi": 6.5, "e_plane_cut": [[0, 6.5], [90, -3.0]], "derived": True, "not_a_solver_result": True},
        ),
        connector_id="t", connector_version="1", content_sha256="sha_pub_ant",
    )
    nda_ant = store.add_asset(
        f_nda,
        AssetDraft(
            kind="antenna_pattern", title="Secret Array", text="secret array pattern",
            locator="p1", level=2, method="t",
            fields={"format": "ffe", "peak_gain_dbi": 18.0, "e_plane_cut": [[0, 18.0], [90, -10.0]], "derived": True, "not_a_solver_result": True},
        ),
        connector_id="t", connector_version="1", content_sha256="sha_nda_ant",
    )

    n_pub = add_note(
        store, "Public design note", [{"asset_id": a_pub, "quote": "isolation 20 dB"}],
        scope_template="wilkinson", origin="person",
    )["note_id"]
    n_nda = store.add_note(
        "Secret proprietary note", [(a_nda, "proprietary 42.5 dB")],
        scope_template="wilkinson", origin="person",
    )
    store.commit()
    return home, store, {
        "a_pub": a_pub,
        "a_nda": a_nda,
        "pub_ant": pub_ant,
        "nda_ant": nda_ant,
        "n_pub": n_pub,
        "n_nda": n_nda,
    }


def _http_json(url: str, *, method: str = "GET", body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if body is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


# ------------------------------------------------------------ Item 2: 7 NDA leaks
def test_nda_sealed_citations_and_note_quote_oracle(tmp_path: Path) -> None:
    _home, store, ids = _seed_nda_fixture(tmp_path)
    try:
        missing_id = "nonexistent_asset_xyz"
        res_nda = verify_citations(store, [{"asset_id": ids["a_nda"], "quote": "proprietary 42.5 dB"}])
        res_missing = verify_citations(store, [{"asset_id": missing_id, "quote": "proprietary 42.5 dB"}])
        assert res_nda["verified"] == 0 and res_nda["failed"] == 1
        assert res_nda["items"][0]["reason"] == f"asset not found: {ids['a_nda']}"
        assert res_missing["items"][0]["reason"] == f"asset not found: {missing_id}"

        # No "__nda_blocked__" existence oracle in service.verify_answer_citations.
        svc_nda = verify_answer_citations(store, [{"asset_id": ids["a_nda"], "quote": "proprietary 42.5 dB"}])
        assert svc_nda["items"][0]["reason"] == f"asset not found: {ids['a_nda']}"
        assert "__nda_blocked__" not in json.dumps(svc_nda)

        # memory.add_note must reject NDA evidence verbatim quote oracle identically.
        with pytest.raises(NoteRejected) as exc_info:
            add_note(store, "Attempt leak", [{"asset_id": ids["a_nda"], "quote": "proprietary 42.5 dB"}])
        assert f"asset not found: {ids['a_nda']}" in str(exc_info.value.verification["items"][0]["reason"])
        assert exc_info.value.verification["items"][0]["provenance"] is None
    finally:
        store.close()


def test_nda_sealed_coverage_scan_and_rfauto_hook(tmp_path: Path) -> None:
    home, store, ids = _seed_nda_fixture(tmp_path)
    try:
        cov = library_coverage(store)
        assert cov["families"]  # public root still counted
        with pytest.raises(ValueError, match="unknown root: secret"):
            library_coverage(store, root="secret")
        assert "secret" not in str(library_coverage(store, include_nda=False))

        # Explicit include_nda=True only for trusted local caller.
        cov_nda = library_coverage(store, root="secret", include_nda=True)
        assert cov_nda["families"]

        # RfAutoKbHook._handle_pre_solve must exclude NDA-linked notes.
        hook = RfAutoKbHook()
        pre = hook._handle_pre_solve(home, "pre_solve", {"template": "wilkinson"})
        note_ids = {n["note_id"] for n in pre["approved_notes"]}
        assert ids["n_pub"] in note_ids
        assert ids["n_nda"] not in note_ids

        # Direct memory.notes_for check.
        assert {n["note_id"] for n in notes_for(store, template="wilkinson", include_nda=False)} == {ids["n_pub"]}
    finally:
        store.close()


def test_nda_sealed_mcp_scan_and_28_tool_parity(tmp_path: Path) -> None:
    home, store, _ids = _seed_nda_fixture(tmp_path)
    store.close()

    server = build_server(home, profile="full")
    names = sorted(server._tool_manager._tools.keys())
    assert len(names) == 28
    assert set(names) == set(TOOL_META.keys())
    assert len(COMPACT_TOOLS) == 7
    assert {"dkb_prior_spec", "dkb_transfer_prior", "dkb_graph_neighbors", "dkb_hygiene_audit", "dkb_coverage"} <= set(names)

    scan_fn = server._tool_manager._tools["dkb_scan"].fn
    all_scan = scan_fn(dry_run=True)
    scanned_roots = {s["root"] for s in all_scan["scans"]}
    assert "pub" in scanned_roots
    assert "secret" not in scanned_roots

    bad_scan = scan_fn(root="secret", dry_run=True)
    assert "error" in bad_scan
    assert "secret" not in bad_scan["roots"]
    assert "pub" in bad_scan["roots"]


def test_nda_sealed_web_antenna_perf_and_active_routes(tmp_path: Path) -> None:
    home, store, ids = _seed_nda_fixture(tmp_path)
    store.close()

    httpd, app_store = build_app(home, host="127.0.0.1", port=0)
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{port}"
    try:
        st, ant_list = _http_json(f"{base}/api/antenna-patterns")
        assert st == 200
        ant_ids = {p["asset_id"] for p in ant_list["patterns"]}
        assert ids["pub_ant"] in ant_ids
        assert ids["nda_ant"] not in ant_ids

        st_nda, _ = _http_json(f"{base}/api/antenna-patterns?asset_id={ids['nda_ant']}")
        assert st_nda == 404

        st_perf, perf = _http_json(f"{base}/api/perf-stats")
        assert st_perf == 200
        assert perf["counts"]["files"] == 1
        assert perf["counts"]["assets"] == 2
        assert perf["counts"]["antenna_patterns"] == 1

        st_doc, doc = _http_json(f"{base}/api/models-doctor")
        assert st_doc == 200
        assert "duckdb_available" not in doc

        st_feat, feat = _http_json(f"{base}/api/features")
        assert st_feat == 200
        assert len(feat["features"]) == 9

        st_conv, _ = _http_json(f"{base}/api/convergence?solver=auto")
        assert st_conv == 200

        st_ver, ver = _http_json(
            f"{base}/api/verify",
            method="POST",
            body={"citations": [{"asset_id": ids["a_nda"], "quote": "proprietary 42.5 dB"}]},
        )
        assert st_ver == 200
        assert ver["items"][0]["reason"] == f"asset not found: {ids['a_nda']}"
    finally:
        httpd.shutdown()
        httpd.server_close()
        app_store.close()


# ------------------------------------------------------------ Item 3: Formats & CLI
def test_touchstone_v2_lower_s2p_and_matrix_order(tmp_path: Path) -> None:
    p = tmp_path / "lower_2p.s2p"
    p.write_text(
        "[Version] 2.0\n"
        "# GHz S RI R 50\n"
        "[Number of Ports] 2\n"
        "[Two-Port Data Order] 12_21\n"
        "[Matrix Format] Lower\n"
        "[Network Data]\n"
        "1.0  0.1 0.0\n"
        "     0.5 0.0  0.2 0.0\n"
        "2.0  0.1 0.0\n"
        "     0.6 0.0  0.2 0.0\n",
        encoding="utf-8",
    )
    curve = read_curve(p)
    assert curve["freq_hz"] == [1e9, 2e9]
    assert math.isclose(curve["s"]["11"][0][0], 0.1, abs_tol=1e-9)
    assert math.isclose(curve["s"]["21"][0][0], 0.5, abs_tol=1e-9)
    assert math.isclose(curve["s"]["22"][0][0], 0.2, abs_tol=1e-9)

    conn = SParamFileConnector()
    rec = FileRecord(
        root_id="r", root_path=tmp_path, path=p, rel_path=p.name,
        name=p.name, ext="s2p", size=p.stat().st_size, mtime_ns=1, content_sha256="s",
    )
    drafts = list(conn.extract(ExtractContext(file=rec, work_dir=tmp_path / "w", derived_dir=tmp_path / "d", settings={})))
    assert drafts and drafts[0].fields["format_version"] == "2.0"
    assert drafts[0].fields["file_format"] == "touchstone_2"
    assert drafts[0].fields["matrix_format"] == "Lower"


def test_read_curve_cti_and_vna_db_angle_csv(tmp_path: Path) -> None:
    cti = tmp_path / "sample.cti"
    cti.write_text(
        "CITIFILE A.01.00\n"
        "NAME DATA\n"
        "VAR FREQ MAG 2\n"
        "DATA S[1,1] DBANGLE\n"
        "DATA S[2,1] DBANGLE\n"
        "VAR_LIST_BEGIN\n"
        "1000000000\n"
        "2000000000\n"
        "VAR_LIST_END\n"
        "BEGIN\n"
        "-20.0,0.0\n"
        "-10.0,0.0\n"
        "END\n"
        "BEGIN\n"
        "-3.0,0.0\n"
        "-6.0,0.0\n"
        "END\n",
        encoding="utf-8",
    )
    c_cti = read_curve(cti)
    assert c_cti["freq_hz"] == [1e9, 2e9]
    assert math.isclose(c_cti["s"]["11"][0][0], 0.1, abs_tol=1e-6)

    vna_csv = tmp_path / "vna_db_deg.csv"
    vna_csv.write_text(
        "! Keysight PNA export\n"
        "Freq(GHz),S11(DB),S11(DEG),S21(DB),S21(DEG)\n"
        "2.0,-20.0,0.0,-3.0,90.0\n"
        "3.0,-10.0,0.0,-6.0,0.0\n",
        encoding="utf-8",
    )
    c_csv = read_curve(vna_csv)
    assert c_csv["freq_hz"] == [2e9, 3e9]
    assert c_csv["format"] == "DB"
    assert math.isclose(c_csv["s"]["11"][0][0], 0.1, abs_tol=1e-6)
    assert math.isclose(c_csv["s"]["21"][0][1], 10 ** (-3.0 / 20.0), abs_tol=1e-6)


def test_ads_subst_xml_real_units_and_materials_lookup() -> None:
    xml_text = (
        '<?xml version="1.0" encoding="utf-8"?>'
        "<SubstrateModel>"
        "<materials>"
        '<material name="RO4350B" er="3.48" tand="0.0037" />'
        "</materials>"
        "<stack>"
        '<layer name="diel1" materialname="RO4350B" thick="508" thickunit="micron" />'
        "</stack>"
        "</SubstrateModel>"
    )
    parsed = _parse_subst_xml(xml_text)
    assert parsed is not None
    assert math.isclose(parsed["substrate"]["er"], 3.48, abs_tol=1e-9)
    assert math.isclose(parsed["substrate"]["tan_delta"], 0.0037, abs_tol=1e-9)
    assert math.isclose(parsed["substrate"]["h_mm"], 0.508, abs_tol=1e-6)


def test_ansys_aedt_extracts_adaptive_freq_and_max_passes(tmp_path: Path) -> None:
    aedt = tmp_path / "patch.aedt"
    aedt.write_text(
        "$begin 'AnsoftProject'\n"
        "\tName='patch'\n"
        "\t$begin 'HFSSModel'\n"
        "\t\tName='HFSSDesign1'\n"
        "\t\t$begin 'AnalysisSetups'\n"
        "\t\t\t$begin 'Setup1'\n"
        "\t\t\t\tAdaptiveFreq='2.45GHz'\n"
        "\t\t\t\tMaximumPasses=16\n"
        "\t\t\t\tMaxDeltaS=0.02\n"
        "\t\t\t$end 'Setup1'\n"
        "\t\t$end 'AnalysisSetups'\n"
        "\t$end 'HFSSModel'\n"
        "$end 'AnsoftProject'\n",
        encoding="utf-8",
    )
    parsed = parse_aedt_static(aedt)
    assert parsed is not None
    assert parsed["adaptive_freq_ghz"] == pytest.approx(2.45)
    assert parsed["maximum_passes"] == 16
    assert parsed["max_delta_s"] == pytest.approx(0.02)
    assert parsed["designs"][0]["setup_details"]["Setup1"]["maximum_passes"] == 16


def test_transfer_prior_requires_band_and_demo_fallback_hint(tmp_path: Path) -> None:
    assert "dkb root add" in demo_fallback.EMPTY_LIBRARY_NOTICE
    home = tmp_path / "cli_lib"
    runner = CliRunner()
    assert runner.invoke(app, ["--home", str(home), "init"]).exit_code == 0
    res = runner.invoke(app, ["--home", str(home), "transfer-prior", "wilkinson"])
    assert res.exit_code != 0


def test_store_v17_migration_drops_episode_ghost_tables(tmp_path: Path) -> None:
    db = tmp_path / "legacy_v16.sqlite3"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE agent_episodes (id TEXT PRIMARY KEY)")
    conn.execute("CREATE TABLE episode_steps (id TEXT PRIMARY KEY)")
    conn.execute("PRAGMA user_version = 16")
    conn.commit()
    conn.close()

    store = Store.open(db)
    try:
        tables = {r[0] for r in store.conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert "agent_episodes" not in tables
        assert "episode_steps" not in tables
        assert store.conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION == 17
    finally:
        store.close()


# ------------------------------------------------------------ Item 1 & 5: Rescue & Prune
def test_eval_rescue_and_cam_map_elites_federation_budget_mineru(tmp_path: Path) -> None:
    assert __version__ == "0.13.0"
    assert not hasattr(IngestSettings, "digitize_pdf_figures")
    assert "digitize_pdf_figures" not in PdfConnector.settings

    # eval.py + diff_reports
    _home, store, _ids = _seed_nda_fixture(tmp_path)
    try:
        eval_yaml = tmp_path / "eval.yaml"
        eval_yaml.write_text(
            "- query: public wilkinson\n"
            "  expect:\n"
            "    file: pub.md\n"
            "- query: nonexistent_zzz_term\n"
            "  unanswerable: true\n",
            encoding="utf-8",
        )
        cases = load_cases(eval_yaml)
        report = evaluate(store, cases, k=3)
        assert report["recall_at_k"] == 1.0
        assert report["unanswerable_abstention_rate"] == 1.0
        diff = diff_reports(report, report)
        assert diff["recall_down"] is False

        # federation
        peer_dir = tmp_path / "peer"
        peer_dir.mkdir()
        peer_db = peer_dir / "dkb.sqlite3"
        pstore = Store.open(peer_db)
        pstore.close()
        fed = federated_search_assets(store, "wilkinson", [AttachedLibrarySpec(name="peer", path=peer_db)])
        assert "hits" in fed
    finally:
        store.close()

    # MAP-Elites helper
    cell = _map_elites_cell({"band_ghz": [2.4, 2.5], "s11_max_db": -20.0}, None)
    assert isinstance(cell, tuple)

    # build_prior_spec smoke
    st2 = Store.open(tmp_path / "p.sqlite")
    try:
        spec = build_prior_spec(st2, "wilkinson")
        assert spec["template_family"] == "wilkinson"
    finally:
        st2.close()

    # Gerber G02/G03 arc parsing
    gbr = tmp_path / "top.gbr"
    gbr.write_text(
        "%FSLAX46Y46*%\n%MOMM*%\n%ADD10C,0.2000*%\nD10*\n"
        "X0Y0D02*\nG02X1000000Y1000000I1000000J0D01*\nM02*\n",
        encoding="utf-8",
    )
    g_rec = FileRecord(
        root_id="r", root_path=tmp_path, path=gbr, rel_path=gbr.name,
        name=gbr.name, ext="gbr", size=gbr.stat().st_size, mtime_ns=1, content_sha256="g",
    )
    g_drafts = list(GerberConnector().extract(ExtractContext(file=g_rec, work_dir=tmp_path / "gw", derived_dir=tmp_path / "gd", settings={})))
    assert g_drafts and g_drafts[0].fields.get("derived")

    # mcp_budget
    assert estimate_tokens("hello world 你好") > 0
    budgeted = apply_token_budget({"items": ["x" * 200 for _ in range(10)]}, max_tokens=40)
    assert budgeted["_budget"]["truncated"] is True

    # mineru_marker lightweight mock test
    pdf = tmp_path / "doc.pdf"
    pdf.write_bytes(b"%PDF-1.4\n%%EOF\n")
    bridge = MinerUMarkerBridge("mineru")

    def _fake_run(cmd, cwd, capture_output, text, encoding, errors, timeout, check):
        out_dir = Path(cmd[cmd.index("-o") + 1])
        (out_dir / "result.md").write_text("# Heading\n\nBody text with $S_{11}$.\n", encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    with patch("shutil.which", return_value="mineru"), patch("subprocess.run", side_effect=_fake_run):
        md = bridge.convert_pdf_to_markdown(pdf, tmp_path / "work")
    assert "Heading" in md and "$S_{11}$" in md
