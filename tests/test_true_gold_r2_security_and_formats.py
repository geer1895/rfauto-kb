"""Regression tests for Operation True Gold Round 2 (0.12.0, SCHEMA_VERSION 17)."""

from __future__ import annotations

import http.client
import json
import sqlite3
import threading
from pathlib import Path

import pytest

from design_kb import mcp_content as mc
from design_kb import mcp_server as ms
from design_kb.connectors.ads import AdsConnector, _parse_dsn_text, _parse_subst_xml
from design_kb.connectors.ansys import _parse_aedt_text
from design_kb.connectors.sparam_file import (
    _OTHER,
    _iter_citi_points,
    _iter_mdif_points,
    _parse_citifile,
    _parse_mdif,
)
from design_kb.contracts import AssetDraft, FileRecord
from design_kb.diagnose import diagnose_design
from design_kb.graph import explain_path, ppr_expand
from design_kb.memory import add_note
from design_kb.pareto import compute_pareto_front
from design_kb.priors import _template_substrate_map, suggest_scaled_bounds
from design_kb.readers.touchstone import info_from_parsed, iter_points_2x, parse_touchstone_stream
from design_kb.search import SearchQuery, _structured_rf_rank, related_hits, run_search
from design_kb.solver_convergence import analyze_library_convergence
from design_kb.store import SCHEMA_VERSION, Store
from design_kb.waveform_features import _unwrap_phase, load_multiport_curves
from design_kb.waveforms import _extract_waveform_bundle, unwrap_phase
from design_kb.web.server import MAX_POST_BYTES, MAX_SKETCH_POST_BYTES, build_app

_GHOST_TABLES = (
    "hyperedges",
    "asset_sparse_vectors",
    "visual_page_index",
    "tree_summaries",
    "pack_hypergraph",
    "substrates_dispersion",
    "stackups",
    "vendor_components",
    "pdk_tech_nodes",
    "em_manifold_index",
    "causal_remediation_edges",
    "pack_priors",
    "pack_waveform_features",
    "pack_sync_cursors",
)


def _put(
    store: Store,
    root_id: str,
    rel: str,
    drafts: list[AssetDraft],
    *,
    sha: str,
) -> list[str]:
    rec = FileRecord(
        path=None,
        rel_path=rel,
        name=rel.rsplit("/", 1)[-1],
        ext=rel.rsplit(".", 1)[-1],
        size=100,
        mtime_ns=1,
        content_sha256=sha.ljust(64, "0")[:64],
        root_id=root_id,
        root_path=Path("."),
    )
    fid = store.upsert_file(rec)
    return store.replace_assets(
        fid,
        drafts,
        content_sha256=sha.ljust(64, "0")[:64],
        connector_id="test",
        connector_version="1",
    )


def _seed_nda_and_public(tmp_path: Path) -> tuple[Store, dict[str, str]]:
    store = Store.open(tmp_path / "dkb.sqlite3")
    pub_dir = tmp_path / "pub"
    nda_dir = tmp_path / "nda"
    pub_dir.mkdir()
    nda_dir.mkdir()
    store.upsert_root("pub", "pub", str(pub_dir), False, {})
    store.upsert_root("secret", "secret", str(nda_dir), True, {})

    pub_ids = _put(
        store,
        "pub",
        "pub_run.json",
        [
            AssetDraft(
                kind="design_run",
                title="PUB_RUN_TITLE",
                locator="r_pub",
                text="publicwilkinson HFSS converged Delta S 0.005 Pass 6",
                fields={
                    "run_id": "r_pub",
                    "template_family": "pub_filter",
                    "fidelity_tier": "openems",
                    "band_ghz": [2.4, 2.5],
                    "substrate": {"name": "ro4350b", "er": 3.48, "h_mm": 0.508},
                    "cost": 1.0,
                    "params": {"arm_len_mm": 18.0},
                    "outcome": {"s11_db_max_in_band": -18.0},
                },
            ),
            AssetDraft(
                kind="rule",
                title="PUB_RULE",
                locator="R_PUB",
                text="public rule for matching",
                fields={"id": "R_PUB", "description": "public rule", "applicable_models": ["pub_filter"]},
            ),
        ],
        sha="1",
    )
    nda_ids = _put(
        store,
        "secret",
        "nda_run.json",
        [
            AssetDraft(
                kind="design_run",
                title="NDA_SECRET_TOKEN_RUN",
                locator="r_nda",
                text="NDA_SECRET_TOKEN HFSS converged Delta S 0.001 Pass 9",
                fields={
                    "run_id": "r_nda",
                    "template_family": "nda_secret_tpl",
                    "fidelity_tier": "hfss",
                    "band_ghz": [3.5, 3.6],
                    "substrate": {"name": "secret_sub", "er": 9.9, "h_mm": 0.254},
                    "cost": 0.01,
                    "params": {"arm_len_mm": 77.7},
                    "outcome": {"s11_db_max_in_band": -40.0},
                },
            ),
            AssetDraft(
                kind="template",
                title="NDA_SECRET_TPL",
                locator="tpl_nda",
                text="NDA_SECRET_TOKEN template",
                fields={
                    "template": "nda_secret_tpl",
                    "substrate": {"name": "secret_sub", "er": 9.9, "h_mm": 0.254},
                },
            ),
            AssetDraft(
                kind="sensitivity_ranking",
                title="NDA_SECRET_SENS",
                locator="sens_nda",
                text="NDA_SECRET_TOKEN sensitivity",
                fields={"template": "nda_secret_tpl", "ranking": [{"param": "secret_w_mm"}]},
            ),
            AssetDraft(
                kind="rule",
                title="NDA_SECRET_RULE",
                locator="R_NDA",
                text="NDA_SECRET_TOKEN secret rule",
                fields={"id": "R_NDA", "description": "NDA_SECRET_TOKEN", "applicable_models": ["nda_secret_tpl"]},
            ),
        ],
        sha="2",
    )
    # Cross-link public -> NDA -> public2 so graph walks attempt to cross an NDA node!
    pub2_ids = _put(
        store,
        "pub",
        "pub_after.json",
        [
            AssetDraft(
                kind="section",
                title="PUB_AFTER",
                locator="s_after",
                text="public section behind nda node",
            ),
        ],
        sha="3",
    )
    store.set_edges([
        (pub_ids[0], nda_ids[0], "derived_from", 1.0, "test"),
        (nda_ids[0], pub2_ids[0], "derived_from", 1.0, "test"),
    ])
    nda_note = add_note(
        store,
        "NDA_SECRET_TOKEN note claim",
        [{"asset_id": nda_ids[0], "quote": "NDA_SECRET_TOKEN HFSS"}],
        scope_template="nda_secret_tpl",
        origin="person",
    )
    # Link public node to NDA note to verify related_hits excludes NDA notes.
    store.set_edges([(pub_ids[0], f"note:{nda_note['note_id']}", "supported_by", 1.0, "test")])
    store.commit()
    return store, {
        "pub_run": pub_ids[0],
        "pub_rule": pub_ids[1],
        "pub_after": pub2_ids[0],
        "nda_run": nda_ids[0],
        "nda_tpl": nda_ids[1],
        "nda_sens": nda_ids[2],
        "nda_rule": nda_ids[3],
        "nda_note": nda_note["note_id"],
    }


def test_nda_zero_leak_across_all_surfaces(tmp_path: Path) -> None:
    store, ids = _seed_nda_and_public(tmp_path)
    try:
        # 1. MCP resources & helpers
        assert "no such asset" in mc.asset_resource(store, ids["nda_run"])
        assert "NDA_SECRET_TOKEN" not in mc.asset_resource(store, ids["nda_run"])
        assert "nda_secret_tpl" not in mc._known_templates(store)
        tpl_sum = mc.template_summary(store, "nda_secret_tpl")
        assert "No template family matching" in tpl_sum
        assert "Template families on record: pub_filter." in tpl_sum
        assert "NDA_SECRET_TOKEN" not in tpl_sum
        prior_res = mc.prior_resource(store, "nda_secret_tpl")
        assert "no template family matching" in prior_res
        assert "pub_filter" in prior_res
        assert "NDA_SECRET_TOKEN" not in prior_res
        rules_res = mc.rules_resource(store, "NDA_SECRET_TOKEN")
        assert "No recorded rule matches" in rules_res
        assert "secret rule" not in rules_res
        assert all(r["asset_id"] != ids["nda_rule"] for r in mc._all_rules(store))
        assert mc._count_runs(store, "nda_secret_tpl") == 0
        links = mc.resource_links(store, [{"asset_id": ids["nda_run"], "title": "x"}, {"asset_id": ids["pub_run"], "title": "p"}])
        assert [lnk["uri"] for lnk in links] == [f"dkb://asset/{ids['pub_run']}"]

        # 2. Graph PPR & explain_path never cross or return NDA nodes
        reached = ppr_expand(store, [ids["pub_run"]], top_k=20)
        reached_ids = {item["id"] for item in reached}
        assert ids["nda_run"] not in reached_ids
        assert ids["pub_after"] not in reached_ids  # unreachable without crossing NDA node
        assert f"note:{ids['nda_note']}" not in reached_ids
        assert ppr_expand(store, [ids["nda_run"]], top_k=10) == []
        assert explain_path(store, ids["pub_run"], ids["pub_after"])["found"] is False

        # 3. Search related_hits excludes NDA assets & notes
        pub_hits, _ = run_search(store, SearchQuery(text="publicwilkinson", limit=5))
        rel = related_hits(store, pub_hits, "publicwilkinson")
        rel_ids = {h["asset_id"] for h in rel}
        assert ids["nda_run"] not in rel_ids
        assert f"note:{ids['nda_note']}" not in rel_ids

        # 4. Convergence excludes NDA
        conv = analyze_library_convergence(store, limit=100)
        conv_ids = {r["asset_id"] for r in conv["records"]}
        assert ids["nda_run"] not in conv_ids

        # 5. Diagnose excludes NDA templates, sensitivities, notes, points
        diag = diagnose_design(store, query="NDA_SECRET_TOKEN", template_family="nda_secret_tpl")
        blob = json.dumps(diag, ensure_ascii=False)
        assert ids["nda_run"] not in blob
        assert ids["nda_sens"] not in blob
        assert ids["nda_note"] not in blob
        assert "secret_w_mm" not in blob

        # 6. Pareto excludes NDA
        front = compute_pareto_front(
            store,
            "nda_secret_tpl",
            [{"metric": "cost", "direction": "min"}, {"metric": "s11_db_max_in_band", "direction": "min"}],
        )
        assert front["n_points"] == 0 and front["front"] == []

        # 7. Priors / wavelength-scaling excludes NDA
        assert "nda_secret_tpl" not in _template_substrate_map(store)
        with pytest.raises(ValueError, match="no recorded design points"):
            suggest_scaled_bounds(store, "nda_secret_tpl", target_band_ghz=4.0)

        # 8. MCP status excludes NDA roots and assets
        st = store.status(exclude_nda=True)
        assert all(r["name"] != "secret" for r in st["roots"])
        assert st["nda_roots_excluded"] == 1
    finally:
        store.close()


def test_search_structured_rf_rank_fails_closed(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "failclosed.sqlite3")
    try:
        store.conn.execute("DROP TABLE roots")
        with pytest.raises(sqlite3.OperationalError):
            _structured_rf_rank(store, {"f0_ghz": ("eq", 2.4)})
    finally:
        store.close()


def test_mcp_lazy_db_and_exact_parity(tmp_path: Path) -> None:
    db_path = tmp_path / "dkb.sqlite3"
    srv_c = ms.build_server(tmp_path, profile="compact")
    assert not db_path.exists()
    assert {t.name for t in srv_c._tool_manager.list_tools()} == ms.COMPACT_TOOLS
    assert len(ms.COMPACT_TOOLS) == 7

    srv_f = ms.build_server(tmp_path, profile="full")
    assert not db_path.exists()
    f_names = {t.name for t in srv_f._tool_manager.list_tools()}
    assert f_names == set(mc.TOOL_META.keys())
    assert len(f_names) == 23


def test_schema_v17_migration_drops_all_ghost_tables(tmp_path: Path) -> None:
    db_path = tmp_path / "v16.sqlite3"
    store = Store.open(db_path)
    assert SCHEMA_VERSION == 17
    for tbl in _GHOST_TABLES:
        store.conn.execute(f"CREATE TABLE {tbl} (id TEXT PRIMARY KEY)")
    store.conn.execute("PRAGMA user_version = 16")
    store.conn.commit()
    store.close()

    reopened = Store.open(db_path)
    try:
        tables = {
            r[0] for r in reopened.conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        assert reopened.conn.execute("PRAGMA user_version").fetchone()[0] == 17
        for tbl in _GHOST_TABLES:
            assert tbl not in tables, f"ghost table survived v17 migration: {tbl}"
    finally:
        reopened.close()


def test_web_post_413_and_400_no_rst(tmp_path: Path) -> None:

    srv, store = build_app(tmp_path, host="127.0.0.1", port=0)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=5)
        conn.putrequest("POST", "/api/waveforms/sketch-search")
        conn.putheader("Content-Type", "application/json")
        conn.putheader("Content-Length", str(MAX_SKETCH_POST_BYTES + 1024))
        conn.endheaders()
        conn.send(b"x" * 1024)
        resp = conn.getresponse()
        body = resp.read()
        conn.close()
        assert resp.status == 413
        assert b"exceeds limit" in body

        conn2 = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=5)
        conn2.putrequest("POST", "/api/verify")
        conn2.putheader("Content-Type", "application/json")
        conn2.putheader("Content-Length", str(MAX_POST_BYTES + 10))
        conn2.endheaders()
        resp2 = conn2.getresponse()
        assert resp2.status == 413
        resp2.read()
        conn2.close()
    finally:
        srv.shutdown()
        srv.server_close()
        store.close()
        t.join(timeout=5)


def test_part_c_citifile_and_mdif_fixes(tmp_path: Path) -> None:
    # C.1
    assert _OTHER["cti"] == "CITIfile"

    # C.2: default HZ + MA/MAGANGLE/DBANGLE + SEG_LIST_BEGIN
    citi_txt = """CITIFILE A.01.00
NAME demo
VAR FREQ MAG 3
DATA S[1,1] MAGANGLE
DATA S[2,1] DBANGLE
SEG_LIST_BEGIN
SEG 1000000000 3000000000 3
SEG_LIST_END
BEGIN
0.1 -30
0.2 -60
0.1 -90
END
BEGIN
-0.5 -10
-0.4 -20
-0.5 -30
END
"""
    parsed = _parse_citifile(citi_txt)
    assert parsed is not None and len(parsed["var_list"]) == 3
    pts_iter, meta = _iter_citi_points(parsed)
    pts = list(pts_iter)
    assert meta["aligned"] is True and meta["unit"] == "HZ"
    assert len(pts) == 3 and pts[0][0] == pytest.approx(1e9) and pts[-1][0] == pytest.approx(3e9)

    citi_file = tmp_path / "sample.cti"
    citi_file.write_text(citi_txt, encoding="utf-8")
    mp = load_multiport_curves(citi_file)
    assert mp["n_ports"] == 2 and len(mp["freqs_hz"]) == 3
    sig, feats = _extract_waveform_bundle(citi_file, "cti")
    assert sig is not None and feats is not None

    # C.3: MDIF free-order option line + S_PARAMS block
    mdif_txt = """BEGIN S_PARAMS
# S DB R 50 GHZ
% F S[1,1] S[2,1]
2.0 -15 -30 -0.5 -10
2.5 -20 -40 -0.4 -20
END
"""
    mparsed = _parse_mdif(mdif_txt)
    assert mparsed is not None and mparsed["option"]["freq_unit"] == "GHZ"
    m_iter, m_meta = _iter_mdif_points(mparsed)
    m_pts = list(m_iter)
    assert m_meta["found"] is True and len(m_pts) == 2

    mdf_file = tmp_path / "sample.mdf"
    mdf_file.write_text(mdif_txt, encoding="utf-8")
    mp_m = load_multiport_curves(mdf_file)
    assert mp_m["n_ports"] == 2 and len(mp_m["freqs_hz"]) == 2


def test_part_c_touchstone_2x_mixedmode_and_noise_rollback() -> None:
    # C.4 & C.5
    ts2_txt = """[Version] 2.0
# GHz S DB R 50
[Number of Ports] 2
[Number of Frequencies] 2
[Mixed-Mode Order] D1,2 C1,2
[Matrix Format] Full
[Network Data]
2.0 -18 -20 -35 -10 -35 -10 -12 -5
3.0 -22 -40 -36 -12 -36 -12 -14 -8
[End]
"""
    parsed = parse_touchstone_stream(ts2_txt, n_ports_hint=2)
    info = info_from_parsed(parsed, name="diff.s2p")
    assert info.n_ports == 2 and info.n_points == 2
    assert info.f_min_hz == pytest.approx(2e9) and info.f_max_hz == pytest.approx(3e9)
    gen, meta = iter_points_2x(parsed)
    assert meta["mixed_mode"] is True
    _f, names, _pairs = next(gen)
    assert names[0] == "sdd11"

    # C.6: Touchstone 1.0 noise block split by frequency rollback
    ts1_noise = """# GHz S MA R 50
1.0 0.1 -10 0.9 -20 0.9 -20 0.1 -10
2.0 0.2 -20 0.8 -40 0.8 -40 0.2 -20
1.0 1.2 0.3 45 0.05
2.0 1.4 0.35 55 0.06
"""
    p1 = parse_touchstone_stream(ts1_noise, n_ports_hint=2)
    i1 = info_from_parsed(p1, name="lna.s2p")
    assert i1.n_ports == 2 and i1.n_points == 2
    assert i1.f_min_hz == pytest.approx(1e9) and i1.f_max_hz == pytest.approx(2e9)


def test_part_c_unwrap_dedup_and_ads_ansys_metadata(tmp_path: Path) -> None:
    # C.7: shared unwrap_phase
    seq = [0.0, 2.5, -2.5, -1.0]
    assert _unwrap_phase(seq) == unwrap_phase(seq)

    # C.8: ADS .subst XML & .dsn MSUB
    subst_xml = """<SubstrateModel><dielectric name="RO4350B" er="3.48" tand="0.0037" thickness="0.508" thickness_unit="mm"/></SubstrateModel>"""
    sub_parsed = _parse_subst_xml(subst_xml)
    assert sub_parsed is not None
    assert sub_parsed["substrate"] == {"er": 3.48, "tan_delta": 0.0037, "h_mm": 0.508}
    assert "subst" in AdsConnector.extensions

    dsn_txt = "Component MSUB1 MSUB Er=4.4 TanD=0.02 H=1.6mm\nVAR L=18\n"
    dsn_parsed = _parse_dsn_text(dsn_txt)
    assert dsn_parsed is not None
    assert dsn_parsed["substrate"] == {"er": 4.4, "tan_delta": 0.02, "h_mm": 1.6}

    # C.9: Ansys custom materials & RangeStart/RangeEnd -> GHz
    aedt_lines = [
        "$begin 'AnsoftProject'",
        "  $begin 'Materials'",
        "    $begin 'MyRogers'",
        "      permittivity='3.66'",
        "      dielectric_loss_tangent='0.0037'",
        "    $end 'MyRogers'",
        "  $end 'Materials'",
        "  $begin 'HFSSModel'",
        "    Name='Filter1'",
        "    $begin 'AnalysisSetups'",
        "      $begin 'Setup1'",
        "        $begin 'Sweeps'",
        "          $begin 'Sweep1'",
        "            RangeStart='2000MHz'",
        "            RangeEnd='4GHz'",
        "          $end 'Sweep1'",
        "        $end 'Sweeps'",
        "      $end 'Setup1'",
        "    $end 'AnalysisSetups'",
        "  $end 'HFSSModel'",
        "$end 'AnsoftProject'",
    ]
    res = _parse_aedt_text(aedt_lines, fallback_project="demo")
    assert res is not None
    assert res["material_properties"]["MyRogers"]["permittivity"] == pytest.approx(3.66)
    assert res["material_properties"]["MyRogers"]["dielectric_loss_tangent"] == pytest.approx(0.0037)
    sw = res["sweeps"][0]
    assert sw["f_min_ghz"] == pytest.approx(2.0)
    assert sw["f_max_ghz"] == pytest.approx(4.0)
