"""Tests for v0.14.0 multi-port divider/coupler, GB18030, feature search, and .cti/.mdf fixes."""

from __future__ import annotations

import cmath
import json
import math
from pathlib import Path

import pytest
from typer.testing import CliRunner

from design_kb.cli import app as cli_app
from design_kb.config import RootConfig
from design_kb.connectors import default_registry
from design_kb.connectors.sparam_file import SParamFileConnector
from design_kb.contracts import ExtractContext, FileRecord
from design_kb.finder import compare_s_param_curves
from design_kb.mcp_server import COMPACT_TOOLS, build_server
from design_kb.pipeline import Ingestor
from design_kb.readers.touchstone import parse_touchstone_stream, read_touchstone
from design_kb.store import SCHEMA_VERSION, Store
from design_kb.textutil import decode_touchstone_bytes
from design_kb.waveform_features import (
    align_port_channels,
    detect_port_roles,
    extract_waveform_features,
    get_waveform_features,
    load_multiport_curves,
    parse_port_map,
    search_by_features,
    upsert_waveform_features,
)
from design_kb.waveforms import (
    index_waveform_from_touchstone,
    load_touchstone_curves,
    search_by_curve,
)


def _format_snp_row(freq_ghz: float, mat_complex: list[list[complex]]) -> str:
    """Format an N-port matrix row in Touchstone 1.0 DB format."""
    parts = [f"{freq_ghz:.4f}"]
    n = len(mat_complex)
    for r in range(n):
        for c in range(n):
            z = mat_complex[r][c]
            mag = abs(z)
            db = 20.0 * math.log10(max(mag, 1e-12))
            deg = math.degrees(math.atan2(z.imag, z.real))
            parts.append(f"{db:.4f} {deg:.4f}")
    return " ".join(parts)


def _db_deg(db: float, deg: float) -> complex:
    mag = 10.0 ** (db / 20.0)
    rad = math.radians(deg)
    return mag * cmath.exp(1j * rad)


def _make_5port_divider_file(
    path: Path,
    *,
    input_port: int = 5,
    port_names: dict[int, str] | None = None,
    encoding: str = "utf-8",
    extra_comments: list[str] | None = None,
    arm_loss_db: float = -6.5,
    arm_spread_db: tuple[float, float, float, float] = (0.0, -0.2, -0.4, -0.1),
    arm_phase_spread_deg: tuple[float, float, float, float] = (0.0, 1.5, -1.0, 2.0),
    rli_center_db: float = -24.0,
    rlo_db: float = -17.0,
    iso_worst_db: float = -21.5,
    iso_other_db: float = -28.0,
    not_renormalized: bool = False,
) -> Path:
    """Write a synthetic 5-port 4-way power divider Touchstone file."""
    lines: list[str] = []
    if extra_comments:
        for c in extra_comments:
            lines.append(f"! {c}")
    if port_names:
        for k in sorted(port_names):
            lines.append(f"! Port[{k}] = {port_names[k]}")
    if not_renormalized:
        lines.append("!Data is not renormalized")
    lines.append("# GHz S DB R 50")

    outputs = [p for p in range(1, 6) if p != input_port]
    freqs_ghz = [2.6, 2.8, 3.0, 3.2, 3.4]
    for f in freqs_ghz:
        mat = [[0j for _ in range(5)] for _ in range(5)]
        # Input reflection dip centered at 3.0 GHz
        in_db = rli_center_db if abs(f - 3.0) < 1e-6 else rli_center_db + (8.0 if abs(f - 3.0) > 0.3 else 4.0)
        mat[input_port - 1][input_port - 1] = _db_deg(in_db, -30.0 * (f - 3.0))
        for idx, po in enumerate(outputs):
            mat[po - 1][po - 1] = _db_deg(rlo_db - (0.5 if abs(f - 3.0) < 1e-6 else 0.0), 10.0)
            tx = _db_deg(arm_loss_db + arm_spread_db[idx], -90.0 * (f / 3.0) + arm_phase_spread_deg[idx])
            mat[po - 1][input_port - 1] = tx
            mat[input_port - 1][po - 1] = tx
        # Pairwise output isolation: worst on outputs[1]<->outputs[2], better elsewhere (incl. 1<->4)
        for i in range(len(outputs)):
            for j in range(i + 1, len(outputs)):
                pa, pb = outputs[i], outputs[j]
                is_worst_pair = (i, j) == (1, 2)
                iso_val = iso_worst_db if (is_worst_pair and abs(f - 3.0) < 1e-6) else iso_other_db
                z_iso = _db_deg(iso_val, 0.0)
                mat[pa - 1][pb - 1] = z_iso
                mat[pb - 1][pa - 1] = z_iso
        lines.append(_format_snp_row(f, mat))

    path.write_bytes(("\n".join(lines) + "\n").encode(encoding))
    return path


def _make_4port_coupler_data() -> tuple[list[float], dict[str, list[complex]]]:
    freqs = [2.0e9, 2.5e9, 3.0e9]
    s: dict[str, list[complex]] = {}
    pairs = {
        (1, 1): -22.0, (2, 2): -22.0, (3, 3): -22.0, (4, 4): -22.0,
        (2, 1): -3.2, (1, 2): -3.2,
        (3, 1): -3.4, (1, 3): -3.4,
        (4, 1): -26.0, (1, 4): -26.0,
        (4, 2): -3.4, (2, 4): -3.4,
        (4, 3): -3.2, (3, 4): -3.2,
        (3, 2): -26.0, (2, 3): -26.0,
    }
    for (r, c), db in pairs.items():
        phase = 90.0 if {(r, c)} <= {(3, 1), (1, 3), (4, 2), (2, 4)} else 0.0
        s[f"s{r}{c}"] = [_db_deg(db, phase) for _ in freqs]
    return freqs, s


def _add_asset_row(store: Store, asset_id: str, title: str, *, root_name: str = "pub", nda: bool = False) -> None:
    store.upsert_root(root_name, root_name, f"/synthetic/{root_name}", nda, {})
    row_root = store.conn.execute("SELECT id FROM roots WHERE name = ?", (root_name,)).fetchone()
    root_id = str(row_root["id"])
    fid = f"f_{asset_id}"
    store.conn.execute(
        "INSERT OR IGNORE INTO files (file_id, root_id, rel_path, name, ext, size, mtime_ns, content_sha256, status, level, scanned_at) "
        "VALUES (?, ?, ?, ?, 's5p', 100, 1, ?, 'ok', 2, '2026-01-01T00:00:00Z')",
        (fid, root_id, f"{asset_id}.s5p", f"{asset_id}.s5p", f"sha_{asset_id}"),
    )
    store.conn.execute(
        "INSERT OR REPLACE INTO assets (asset_id, kind, title, locator, fields_json, tags_json, level, method, evidence_json, text, created_at) "
        "VALUES (?, 's_param', ?, 'root', '{}', '[]', 2, 'deterministic', '{}', ?, '2026-01-01T00:00:00Z')",
        (asset_id, title, title),
    )
    store.conn.execute(
        "INSERT OR IGNORE INTO file_assets (file_id, asset_id, ordinal) VALUES (?, ?, 0)",
        (fid, asset_id),
    )
    store.conn.commit()


def test_gb18030_decoding_unbounded_port_names_and_not_renormalized(tmp_path: Path) -> None:
    # 35 GB18030 comments before ! Port[k] declarations (exceeds MAX_COMMENTS = 30)
    extra = [f"测试注释行 {i} 合成数据" for i in range(35)]
    p_names = {1: "OUT1", 2: "OUT2", 3: "OUT3", 4: "OUT4", 5: "P0"}
    s5p = _make_5port_divider_file(
        tmp_path / "gbk_divider.s5p",
        input_port=5,
        port_names=p_names,
        encoding="gb18030",
        extra_comments=extra,
        not_renormalized=True,
    )

    decoded = decode_touchstone_bytes(s5p.read_bytes())
    assert "测试注释行 34 合成数据" in decoded

    parsed = parse_touchstone_stream(decoded, n_ports_hint=5)
    assert parsed["port_names"] == p_names
    assert parsed["is_renormalized"] is False

    info = read_touchstone(s5p)
    fields = info.to_fields()
    assert fields["port_names"] == p_names
    assert fields["is_renormalized"] is False

    conn = SParamFileConnector()
    rec = FileRecord(
        root_id="pub",
        root_path=tmp_path,
        rel_path=s5p.name,
        path=s5p,
        name=s5p.name,
        ext="s5p",
        size=s5p.stat().st_size,
        mtime_ns=s5p.stat().st_mtime_ns,
        content_sha256="sha_gbk",
    )
    ctx = ExtractContext(rec, tmp_path / "_work", tmp_path / "_derived", {})
    drafts = list(conn.extract(ctx))
    assert len(drafts) == 1
    assert drafts[0].fields["port_names"] == p_names
    assert drafts[0].fields["is_renormalized"] is False


def test_detect_port_roles_comment_and_energy_heuristic() -> None:
    # 5-port divider with Port 5 as input (comment)
    div_s = {}
    for p in range(1, 6):
        div_s[f"s{p}{p}"] = [_db_deg(-20.0, 0.0)] * 2
    for o in (1, 2, 3, 4):
        z = _db_deg(-6.5, 0.0)
        div_s[f"s{o}5"] = [z] * 2
        div_s[f"s5{o}"] = [z] * 2
    for i in range(1, 5):
        for j in range(i + 1, 5):
            iso = _db_deg(-24.0, 0.0)
            div_s[f"s{i}{j}"] = [iso] * 2
            div_s[f"s{j}{i}"] = [iso] * 2

    r_comment = detect_port_roles(5, div_s, port_names={1: "ARM1", 5: "P0"})
    assert r_comment["input_port"] == 5
    assert r_comment["output_ports"] == [1, 2, 3, 4]
    assert r_comment["isolated_ports"] == []
    assert r_comment["port_role_source"] == "comment"
    assert r_comment["device_role"] == "divider"

    # Without comment hints: energy heuristic still identifies Port 5!
    r_energy = detect_port_roles(5, div_s, port_names=None)
    assert r_energy["input_port"] == 5
    assert r_energy["output_ports"] == [1, 2, 3, 4]
    assert r_energy["port_role_source"] == "energy_heuristic"
    assert r_energy["device_role"] == "divider"

    # 4-port directional coupler without comments -> energy heuristic distinguishes coupler
    _cf, c_s = _make_4port_coupler_data()
    r_cpl = detect_port_roles(4, c_s, port_names=None)
    assert r_cpl["device_role"] == "coupler"
    assert r_cpl["isolated_ports"] == [4]
    assert r_cpl["port_role_source"] == "energy_heuristic"

    # 4-port coupler with explicit IN/ISO comment hints
    r_cpl_c = detect_port_roles(4, c_s, port_names={1: "INPUT", 2: "THRU", 3: "CPL", 4: "ISO"})
    assert r_cpl_c["input_port"] == 1
    assert r_cpl_c["isolated_ports"] == [4]
    assert r_cpl_c["device_role"] == "coupler"
    assert r_cpl_c["port_role_source"] == "comment"

    # 2-port empty fallback
    r_def = detect_port_roles(2, {}, port_names=None)
    assert r_def["input_port"] == 1
    assert r_def["port_role_source"] == "default_p1"
    assert r_def["device_role"] == "two_port"


def test_5port_port5_input_divider_metrics_and_schema_invariant(tmp_path: Path) -> None:
    assert SCHEMA_VERSION == 17
    s5p = _make_5port_divider_file(
        tmp_path / "div5_p5.s5p",
        input_port=5,
        port_names={1: "OUT1", 2: "OUT2", 3: "OUT3", 4: "OUT4", 5: "SUM"},
        arm_loss_db=-6.5,
        arm_spread_db=(0.0, -0.2, -0.5, -0.1),  # full 4-arm spread = 0.5 dB
        arm_phase_spread_deg=(0.0, 1.5, -1.5, 0.5),  # full 4-arm spread = 3.0 deg
        rli_center_db=-24.0,
        rlo_db=-17.0,
        iso_worst_db=-21.5,  # between outputs 2 & 3 (NOT S41!)
        iso_other_db=-29.0,  # S41 is -29 dB
    )

    curves = load_touchstone_curves(s5p)
    assert curves["input_port"] == 5
    assert curves["output_ports"] == [1, 2, 3, 4]
    assert curves["isolated_ports"] == []
    assert curves["port_role_source"] == "comment"
    assert curves["s11_channel"] == "s55"
    assert curves["s21_channel"] == "s15"
    assert min(curves["s11_db"]) == pytest.approx(-24.0, abs=0.05)

    mp = load_multiport_curves(s5p)
    feats = extract_waveform_features(
        mp["freqs_hz"],
        mp["s_params_complex"],
        n_ports=mp["n_ports"],
        port_names=mp.get("port_names"),
    )
    assert feats["derived"] is True
    assert feats["input_port"] == 5
    assert feats["output_ports"] == [1, 2, 3, 4]
    assert feats["isolated_ports"] == []
    assert feats["device_role"] == "divider"
    assert feats["rli_min_db"] == pytest.approx(-24.0, abs=0.05)
    assert feats["rli_worst_db"] == pytest.approx(-16.0, abs=0.05)
    assert feats["rlo_min_db"] == pytest.approx(-17.5, abs=0.05)
    assert feats["rlo_worst_db"] == pytest.approx(-17.0, abs=0.05)
    # Pairwise output isolation catches -21.5 dB on S23, NOT -29.0 dB on S41
    assert feats["iso_worst_db"] == pytest.approx(-21.5, abs=0.05)
    assert feats["isolation_min_db"] == pytest.approx(-21.5, abs=0.05)
    assert feats["ideal_split_db"] == pytest.approx(-6.0206, abs=0.002)
    assert feats["excess_il_db"] == pytest.approx(-6.0206 - (-7.0), abs=0.01)
    assert feats["amp_imbalance_db"] == pytest.approx(0.5, abs=0.02)
    assert feats["phase_imbalance_deg"] == pytest.approx(3.0, abs=0.05)
    assert feats["tx_phase_delta_deg"] is not None

    # Persist into store and verify waveform_signatures.meta_json and n_ports column
    store = Store.open(tmp_path / "lib.sqlite3")
    try:
        _add_asset_row(store, "div5-a", "Synthetic 5-port divider P5")
        assert index_waveform_from_touchstone(store, "div5-a", s5p) is True

        meta_row = store.conn.execute(
            "SELECT meta_json FROM waveform_signatures WHERE asset_id = 'div5-a'"
        ).fetchone()
        meta = json.loads(meta_row["meta_json"])
        assert meta["input_port"] == 5
        assert meta["output_ports"] == [1, 2, 3, 4]
        assert meta["isolated_ports"] == []
        assert meta["port_role_source"] == "comment"
        assert meta["s11_channel"] == "s55"
        assert meta["s21_channel"] == "s15"
        assert meta["port_names"]["5"] == "SUM"

        feat_row = store.conn.execute(
            "SELECT n_ports FROM waveform_features WHERE asset_id = 'div5-a'"
        ).fetchone()
        assert feat_row["n_ports"] == 5
        got = get_waveform_features(store, "div5-a")
        assert got is not None and got["n_ports"] == 5

        plan = store.conn.execute(
            "EXPLAIN QUERY PLAN SELECT asset_id FROM waveform_features "
            "WHERE n_ports = 5 AND f_res_ghz BETWEEN 2.5 AND 3.5"
        ).fetchall()
        plan_text = " ".join(str(r[3]) for r in plan)
        assert "idx_wf_feat_ports_fres" in plan_text
    finally:
        store.close()


def test_parse_port_map_variable_and_legacy() -> None:
    assert parse_port_map("5:1,2,3,4") == {
        "input_port": 5,
        "output_ports": [1, 2, 3, 4],
        "isolated_ports": [],
    }
    assert parse_port_map("1:2,3,4,5") == {
        "input_port": 1,
        "output_ports": [2, 3, 4, 5],
        "isolated_ports": [],
    }
    assert parse_port_map("1:2,3:4") == {
        "input_port": 1,
        "output_ports": [2, 3],
        "isolated_ports": [4],
    }
    assert parse_port_map("1,2,3,4") == (1, 2, 3, 4)
    with pytest.raises(ValueError):
        parse_port_map("1:1,2,3")
    with pytest.raises(ValueError):
        parse_port_map("1:2:3:4")


def test_feature_search_cli_keys_mcp_and_nda_isolation(tmp_path: Path) -> None:
    lib_dir = tmp_path / "lib"
    lib_dir.mkdir()
    store = Store.open(lib_dir / "dkb.sqlite3")
    try:
        _add_asset_row(store, "good-div", "Good 5-port divider", root_name="pub", nda=False)
        _add_asset_row(store, "bad-div", "Bad 5-port divider", root_name="pub", nda=False)
        _add_asset_row(store, "nda-div", "Secret 5-port divider", root_name="secret", nda=True)

        upsert_waveform_features(
            store,
            "good-div",
            {
                "derived": True,
                "n_ports": 5,
                "f_res_ghz": 3.0,
                "s11_min_db": -25.0,
                "fbw_10db_pct": 18.5,
                "q_loaded": 14.2,
                "rli_worst_db": -16.0,
                "rlo_worst_db": -18.0,
                "excess_il_db": 0.45,
                "iso_worst_db": -23.0,
                "isolation_min_db": -23.0,
                "phase_imbalance_deg": 2.0,
                "tx_phase_delta_deg": 1.2,
                "device_role": "divider",
                "input_port": 5,
                "output_ports": [1, 2, 3, 4],
                "isolated_ports": [],
            },
        )
        upsert_waveform_features(
            store,
            "bad-div",
            {
                "derived": True,
                "n_ports": 5,
                "f_res_ghz": 3.0,
                "s11_min_db": -12.0,
                "fbw_10db_pct": 6.0,
                "q_loaded": 30.0,
                "rli_worst_db": -9.0,
                "rlo_worst_db": -10.0,
                "excess_il_db": 1.8,
                "iso_worst_db": -14.0,
                "isolation_min_db": -14.0,
                "phase_imbalance_deg": 8.0,
                "tx_phase_delta_deg": 6.5,
                "device_role": "divider",
                "input_port": 1,
                "output_ports": [2, 3, 4, 5],
                "isolated_ports": [],
            },
        )
        upsert_waveform_features(
            store,
            "nda-div",
            {
                "derived": True,
                "n_ports": 5,
                "f_res_ghz": 3.0,
                "s11_min_db": -35.0,
                "fbw_10db_pct": 25.0,
                "q_loaded": 10.0,
                "rli_worst_db": -22.0,
                "rlo_worst_db": -22.0,
                "excess_il_db": 0.2,
                "iso_worst_db": -30.0,
                "isolation_min_db": -30.0,
                "phase_imbalance_deg": 0.5,
                "tx_phase_delta_deg": 0.3,
                "device_role": "divider",
                "input_port": 5,
                "output_ports": [1, 2, 3, 4],
                "isolated_ports": [],
            },
        )
        store.commit()

        hits = search_by_features(
            store,
            n_ports=5,
            rli_max_db=-15.0,
            rlo_max_db=-15.0,
            excess_il_max_db=0.8,
            iso_max_db=-20.0,
            phase_imbalance_max_deg=3.0,
            tx_phase_delta_max_deg=2.0,
            exclude_nda=True,
        )
        assert [h["asset_id"] for h in hits] == ["good-div"]
    finally:
        store.close()

    # CLI human-readable output checks fixed keys fbw_10db_pct and q_loaded + new flags
    runner = CliRunner()
    res = runner.invoke(
        cli_app,
        [
            "--home",
            str(lib_dir),
            "wave-search",
            "--rli-max",
            "-15",
            "--rlo-max",
            "-15",
            "--excess-il-max",
            "0.8",
            "--iso-max",
            "-20",
            "--phase-imb-max",
            "3",
        ],
    )
    assert res.exit_code == 0, res.output
    assert "good-div" in res.output
    assert "nda-div" not in res.output
    assert "fbw_10db_pct=18.5" in res.output
    assert "q_loaded=14.2" in res.output
    assert "fbw_pct=" not in res.output
    assert "loaded_q=" not in res.output

    # MCP compact/full counts unchanged + new filter params work & exclude NDA
    srv_c = build_server(lib_dir, profile="compact")
    c_tools = {t.name for t in srv_c._tool_manager.list_tools()}
    assert c_tools == COMPACT_TOOLS and len(c_tools) == 7

    srv_f = build_server(lib_dir, profile="full")
    f_tools = {t.name: t for t in srv_f._tool_manager.list_tools()}
    assert len(f_tools) == 29
    ws_out = f_tools["dkb_wave_search"].fn(
        n_ports=5,
        rli_max_db=-15.0,
        rlo_max_db=-15.0,
        excess_il_max_db=0.8,
        iso_max_db=-20.0,
        phase_imbalance_max_deg=3.0,
        tx_phase_delta_max_deg=2.0,
    )
    assert ws_out["ok"] is True
    assert [h["asset_id"] for h in ws_out["hits"]] == ["good-div"]
    assert "port_map" in f_tools["dkb_compare_curves"].parameters["properties"]


def test_port_name_auto_alignment_in_compare_and_rerank(tmp_path: Path) -> None:
    root = tmp_path / "curves"
    root.mkdir()
    p5_file = _make_5port_divider_file(
        root / "div_p5.s5p",
        input_port=5,
        port_names={1: "OUT1", 2: "OUT2", 3: "OUT3", 4: "OUT4", 5: "P0"},
        arm_spread_db=(0.0, -0.1, -0.2, -0.15),
        arm_phase_spread_deg=(0.0, 0.5, -0.5, 0.2),
    )
    # Permute identical divider so P0 is at Port 1
    p1_file = _make_5port_divider_file(
        root / "div_p1.s5p",
        input_port=1,
        port_names={1: "P0", 2: "OUT1", 3: "OUT2", 4: "OUT3", 5: "OUT4"},
        arm_spread_db=(0.0, -0.1, -0.2, -0.15),
        arm_phase_spread_deg=(0.0, 0.5, -0.5, 0.2),
    )

    mp5 = load_multiport_curves(p5_file)
    mp1 = load_multiport_curves(p1_file)
    ch_map, info = align_port_channels(mp5, mp1)
    assert info["method"] == "port_name"
    assert ch_map["s55"] == "s11"
    assert ch_map["s15"] == "s21"

    cmp_res = compare_s_param_curves(p5_file, p1_file)
    assert cmp_res["port_alignment"]["method"] == "port_name"
    assert cmp_res["s11_db_rmse"] == pytest.approx(0.0, abs=1e-3)
    assert cmp_res["s21_db_rmse"] == pytest.approx(0.0, abs=1e-3)

    # Exact rerank alignment
    lib_dir = tmp_path / "lib"
    lib_dir.mkdir()
    store = Store.open(lib_dir / "dkb.sqlite3")
    try:
        store.upsert_root("pub", "pub", str(root), False, {})
        root_id = str(store.conn.execute("SELECT id FROM roots WHERE name = 'pub'").fetchone()["id"])
        fid = "f_cand_p1"
        store.conn.execute(
            "INSERT INTO files (file_id, root_id, rel_path, name, ext, size, mtime_ns, content_sha256, status, level, scanned_at) "
            "VALUES (?, ?, ?, ?, 's5p', ?, 1, 'sha_p1', 'ok', 2, '2026-01-01T00:00:00Z')",
            (fid, root_id, p1_file.name, p1_file.name, p1_file.stat().st_size),
        )
        store.conn.execute(
            "INSERT INTO assets (asset_id, kind, title, locator, fields_json, tags_json, level, method, evidence_json, text, created_at) "
            "VALUES ('cand-p1', 's_param', 'div_p1', 'root', '{}', '[]', 2, 'deterministic', '{}', 'div_p1', '2026-01-01T00:00:00Z')"
        )
        store.conn.execute("INSERT INTO file_assets (file_id, asset_id, ordinal) VALUES (?, 'cand-p1', 0)", (fid,))
        assert index_waveform_from_touchstone(store, "cand-p1", p1_file) is True
        store.commit()

        q_curves = load_touchstone_curves(p5_file)
        hits = search_by_curve(
            store,
            q_curves["freqs_hz"],
            s11_db=q_curves["s11_db"],
            s21_db=q_curves["s21_db"],
            query_path=p5_file,
            exact_rerank=True,
        )
        assert hits and hits[0]["asset_id"] == "cand-p1"
        assert hits[0]["reranked_exact"] is True
        assert hits[0]["port_alignment"]["method"] == "port_name"
        assert hits[0]["rmse_db"] == pytest.approx(0.0, abs=1e-2)
    finally:
        store.close()


def test_pipeline_indexes_cti_and_mdf_waveforms(tmp_path: Path) -> None:
    src = tmp_path / "rf_src"
    src.mkdir()
    lib = tmp_path / "lib"
    lib.mkdir()

    cti = src / "synth.cti"
    cti.write_text(
        "CITIFILE A.01.00\n"
        "NAME DATA\n"
        "VAR FREQ MAG 3\n"
        "DATA S[1,1] DBANGLE\n"
        "DATA S[2,1] DBANGLE\n"
        "VAR_LIST_BEGIN\n"
        "2.0GHZ\n"
        "2.4GHZ\n"
        "2.8GHZ\n"
        "VAR_LIST_END\n"
        "BEGIN\n"
        "-12 0\n"
        "-22 -45\n"
        "-12 -90\n"
        "END\n"
        "BEGIN\n"
        "-1.0 -20\n"
        "-0.5 -40\n"
        "-1.0 -60\n"
        "END\n",
        encoding="utf-8",
    )

    mdf = src / "synth.mdf"
    mdf.write_text(
        "BEGIN ACDATA\n"
        "# GHZ S DB R 50\n"
        "% F S[1,1] S[2,1]\n"
        "2.0 -11 0 -1.2 -10\n"
        "2.4 -24 -30 -0.4 -30\n"
        "2.8 -11 -60 -1.2 -50\n"
        "END\n",
        encoding="utf-8",
    )

    root_cfg = RootConfig(name="rf", path=str(src))
    store = Store.open(lib / "dkb.sqlite3")
    try:
        ingestor = Ingestor(store, default_registry(), home=lib, guard=False)
        ingestor.scan(root_cfg)

        rows = store.conn.execute(
            "SELECT a.title, ws.n_ports, wf.n_ports AS feat_ports, wf.s11_min_db "
            "FROM assets a "
            "JOIN waveform_signatures ws ON ws.asset_id = a.asset_id "
            "LEFT JOIN waveform_features wf ON wf.asset_id = a.asset_id "
            "WHERE a.kind = 's_param' ORDER BY a.title"
        ).fetchall()
        by_title = {r["title"]: dict(r) for r in rows}
        assert "synth.cti" in by_title
        assert "synth.mdf" in by_title
        assert by_title["synth.cti"]["n_ports"] == 2
        assert by_title["synth.cti"]["feat_ports"] == 2
        assert by_title["synth.cti"]["s11_min_db"] == pytest.approx(-22.0, abs=0.05)
        assert by_title["synth.mdf"]["n_ports"] == 2
        assert by_title["synth.mdf"]["feat_ports"] == 2
        assert by_title["synth.mdf"]["s11_min_db"] == pytest.approx(-24.0, abs=0.05)
    finally:
        store.close()
