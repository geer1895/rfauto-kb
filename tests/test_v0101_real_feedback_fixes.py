"""Regression tests for design-kb v0.10.1 real-feedback fixes (Track 2)."""

from __future__ import annotations

import codecs
import hashlib
import io
import json
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from design_kb import __version__
from design_kb.cli import app as cli_app
from design_kb.cli.common import _read_json_file
from design_kb.config import LibraryConfig
from design_kb.connectors.ads import AdsConnector
from design_kb.connectors.netlist import NetlistConnector
from design_kb.connectors.pcb import KicadConnector
from design_kb.connectors.pcb_exchange import GerberConnector
from design_kb.connectors.rfauto_knowledge import RfautoKnowledgeConnector
from design_kb.contract_bridge import _resolve_contract_exe, audit_touchstone
from design_kb.contracts import ExtractContext, FileRecord
from design_kb.eval import load_cases
from design_kb.eval_tasks import load_tasks
from design_kb.family_exchange import (
    _resolve_asset_touchstone,
    import_rfpack,
    run_hygiene_audit,
)
from design_kb.finder import compare_s_param_curves
from design_kb.rational_fingerprint import extract_rational_from_touchstone
from design_kb.readers.touchstone import read_touchstone
from design_kb.sparam_hygiene import _inspect_touchstone
from design_kb.store import Store
from design_kb.synonyms import load_synonyms
from design_kb.textutil import decode_text_bytes, decode_touchstone_bytes, read_text_auto
from design_kb.waveform_features import (
    extract_waveform_features,
    parse_port_map,
    search_by_features,
    upsert_waveform_features,
)
from design_kb.waveforms import (
    extract_waveform_signature,
    is_touchstone_ext,
    load_csv_sparams_curves,
    load_touchstone_curves,
    store_signature,
)
from design_kb.web.demo_fallback import demo_wave_search

runner = CliRunner()


def _make_ctx(path: Path, tmp_path: Path) -> ExtractContext:
    stat = path.stat()
    rec = FileRecord(
        path=path,
        rel_path=path.name,
        name=path.name,
        ext=path.suffix.lstrip(".").lower(),
        size=stat.st_size,
        mtime_ns=stat.st_mtime_ns,
        content_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
        root_id="r1",
        root_path=path.parent,
    )
    return ExtractContext(
        file=rec,
        work_dir=tmp_path / "work",
        derived_dir=tmp_path / "derived",
        settings={},
    )


def _touchstone_2p_text() -> str:
    return (
        "! 2-port test\n"
        "# GHz S DB R 50\n"
        "1.0 -15.0 0.0 -0.5 0.0 -0.5 0.0 -15.0 0.0\n"
        "2.0 -25.0 0.0 -0.2 0.0 -0.2 0.0 -25.0 0.0\n"
        "3.0 -12.0 0.0 -0.8 0.0 -0.8 0.0 -12.0 0.0\n"
    )


def _touchstone_4p_coupler_text(iso_db: float) -> str:
    def _mag(db: float) -> float:
        return 10.0 ** (db / 20.0)

    def _row(f_ghz: float) -> str:
        s11 = _mag(-22.0)
        s21 = _mag(-3.1)
        s31 = _mag(-3.2)
        s41 = _mag(iso_db)
        s32 = _mag(-35.0)
        # 4-port wrapped rows (4 complex pairs = 8 numbers per row)
        r1 = f"{f_ghz:.3f} {s11:.6f} 0.0 {s21:.6f} 0.0 {s31:.6f} 0.0 {s41:.6f} 0.0"
        r2 = f"{s21:.6f} 0.0 {s11:.6f} 0.0 {s32:.6f} 0.0 {s31:.6f} 0.0"
        r3 = f"{s31:.6f} 0.0 {s32:.6f} 0.0 {s11:.6f} 0.0 {s21:.6f} 0.0"
        r4 = f"{s41:.6f} 0.0 {s31:.6f} 0.0 {s21:.6f} 0.0 {s11:.6f} 0.0"
        return "\n".join((r1, r2, r3, r4))

    return "\n".join(["# GHz S RI R 50", _row(2.0), _row(2.4), _row(2.8)]) + "\n"


def _touchstone_5p_text() -> str:
    vals = " ".join(["0.1 0.0"] * 5)
    rows = ["# GHz S RI R 50"]
    for f in (1.0, 2.0):
        rows.append(f"{f:.1f} {vals}")
        for _ in range(4):
            rows.append(vals)
    return "\n".join(rows) + "\n"


@pytest.mark.parametrize(
    ("bom", "enc"),
    [
        (codecs.BOM_UTF8, "utf-8"),
        (codecs.BOM_UTF16_LE, "utf-16-le"),
        (codecs.BOM_UTF16_BE, "utf-16-be"),
        (codecs.BOM_UTF32_LE, "utf-32-le"),
        (codecs.BOM_UTF32_BE, "utf-32-be"),
    ],
)
def test_unified_bom_decoding_core_and_config_readers(tmp_path: Path, bom: bytes, enc: str) -> None:
    payload = "射频滤波器 RF Filter 2.4 GHz"
    raw = bom + payload.encode(enc)
    assert decode_text_bytes(raw) == payload
    assert decode_touchstone_bytes(raw) == payload

    p_json = tmp_path / "sample.json"
    p_json.write_bytes(bom + json.dumps({"name": payload}, ensure_ascii=False).encode(enc))
    assert read_text_auto(p_json) == json.dumps({"name": payload}, ensure_ascii=False)
    assert _read_json_file(p_json)["name"] == payload

    p_yaml = tmp_path / "cases.yaml"
    p_yaml.write_bytes(bom + "- query: wilkinson\n  expect:\n    kind: rule\n".encode(enc))
    assert load_cases(p_yaml)[0]["query"] == "wilkinson"

    p_tasks = tmp_path / "tasks.yaml"
    p_tasks.write_bytes(bom + "- tool: search_assets\n  query: filter\n".encode(enc))
    assert load_tasks(p_tasks)[0]["tool"] == "search_assets"

    p_syn = tmp_path / "syn.json"
    p_syn.write_bytes(bom + json.dumps([["bpf", "bandpass filter"]]).encode(enc))
    assert load_synonyms(p_syn) == (("bpf", "bandpass filter"),)

    home = tmp_path / "cfg_home"
    home.mkdir()
    (home / "dkb.toml").write_bytes(bom + '[ingest]\nocr = false\n'.encode(enc))
    assert LibraryConfig.load(home).ingest.ocr is False


@pytest.mark.parametrize(
    ("bom", "enc"),
    [
        (codecs.BOM_UTF16_LE, "utf-16-le"),
        (codecs.BOM_UTF16_BE, "utf-16-be"),
    ],
)
def test_utf16_bom_across_touchstone_csv_pcb_gerber_netlist_and_knowledge(
    tmp_path: Path, bom: bytes, enc: str
) -> None:
    ts_path = tmp_path / "amp.s2p"
    ts_path.write_bytes(bom + _touchstone_2p_text().encode(enc))
    info = read_touchstone(ts_path)
    assert info.n_ports == 2 and info.n_points == 3
    curves = load_touchstone_curves(ts_path)
    assert curves["n_ports"] == 2 and len(curves["freqs_hz"]) == 3
    hyg = _inspect_touchstone(ts_path)
    assert hyg["n_ports"] == 2
    rfp = extract_rational_from_touchstone(ts_path)
    assert isinstance(rfp, dict) and rfp.get("fingerprint_summary") is not None

    csv_path = tmp_path / "vna.csv"
    csv_txt = "freq_hz,S11_dB,S21_dB\n1e9,-15,-0.5\n2e9,-25,-0.2\n3e9,-12,-0.8\n"
    csv_path.write_bytes(bom + csv_txt.encode(enc))
    csv_curves = load_csv_sparams_curves(csv_path)
    assert len(csv_curves["freqs_hz"]) == 3

    pcb_path = tmp_path / "board.kicad_pcb"
    pcb_txt = "(kicad_pcb (version 20221018) (layers (0 F.Cu signal)) (net 1 \"RF_IN\"))\n"
    pcb_path.write_bytes(bom + pcb_txt.encode(enc))
    pcb_drafts = list(KicadConnector().extract(_make_ctx(pcb_path, tmp_path)))
    assert pcb_drafts and pcb_drafts[0].kind in ("pcb_board", "pcb", "layout") or pcb_drafts[0].level.value >= 1

    gbr_path = tmp_path / "top.gtl"
    gbr_txt = "%FSLAX46Y46*%\n%MOMM*%\n%ADD10C,0.2000*%\nD10*\nX0Y0D02*\nX1000000Y0D01*\nM02*\n"
    gbr_path.write_bytes(bom + gbr_txt.encode(enc))
    gbr_drafts = list(GerberConnector().extract(_make_ctx(gbr_path, tmp_path)))
    assert gbr_drafts and gbr_drafts[0].fields.get("format") is not None

    know_path = tmp_path / "rules.yaml"
    know_txt = "rules:\n  - id: r1\n    category: rf\n    severity: error\n    hint: check matching\n"
    know_path.write_bytes(bom + know_txt.encode(enc))
    know_drafts = list(RfautoKnowledgeConnector().extract(_make_ctx(know_path, tmp_path)))
    assert know_drafts and know_drafts[0].kind == "rule"

    mod_path = tmp_path / "device.mod"
    mod_txt = "* SPICE model\n.model D1 D(Is=1e-14)\n"
    mod_path.write_bytes(bom + mod_txt.encode(enc))
    assert NetlistConnector().accepts(mod_path) is True
    net_drafts = list(NetlistConnector().extract(_make_ctx(mod_path, tmp_path)))
    assert net_drafts and net_drafts[0].fields.get("note", "").startswith("a binary file") is False


def test_ads_removeprefix_preserves_internal_bom_bytes(tmp_path: Path) -> None:
    wrk = tmp_path / "demo.wrk"
    # Single leading UTF-8 BOM stripped, content parsed normally
    xml_body = '<?xml version="1.0" encoding="utf-8"?><Workspace name="MyWS"><Library name="RF_Lib"/></Workspace>'
    wrk.write_bytes(codecs.BOM_UTF8 + xml_body.encode("utf-8"))
    drafts = list(AdsConnector().extract(_make_ctx(wrk, tmp_path)))
    assert drafts and drafts[0].fields.get("workspace_name") == "MyWS"


def test_wave_search_n_ports_alias_and_feature_mode(tmp_path: Path) -> None:
    home = tmp_path / "kb"
    store = Store.open(home / "dkb.sqlite3")
    try:
        freqs = [2.0e9, 2.4e9, 2.8e9]
        for aid, ports, q_val in (("a2", 2, 12.0), ("a4", 4, 15.0)):
            store.conn.execute(
                "INSERT INTO assets (asset_id, kind, title, locator, text, fields_json, tags_json, level, method, evidence_json, created_at) "
                "VALUES (?, 's_param', ?, 'root', 'test', '{}', '[]', 2, 'deterministic', '{}', '2026-01-01T00:00:00Z')",
                (aid, f"asset {aid}"),
            )
            sig = extract_waveform_signature(freqs, s11_db=[-10.0, -25.0, -10.0], n_ports=ports)
            assert sig is not None
            store_signature(store, aid, sig)
            upsert_waveform_features(
                store,
                aid,
                {"f_res_ghz": 2.4, "s11_min_db": -25.0, "q_loaded": q_val, "fbw_10db_pct": 10.0},
            )
        store.commit()

        hits4 = search_by_features(store, q_min=5.0, n_ports=4)
        assert [h["asset_id"] for h in hits4] == ["a4"]
    finally:
        store.close()

    res = runner.invoke(
        cli_app,
        ["--home", str(home), "wave-search", "--q-min", "5", "--n-ports", "4", "--json"],
    )
    assert res.exit_code == 0, res.output
    payload = json.loads(res.stdout)
    assert [h["asset_id"] for h in payload["hits"]] == ["a4"]

    demo = demo_wave_search(f_min_ghz=2.0, f_max_ghz=3.0, n_ports=4)
    assert demo["results"][0]["n_ports"] == 4


def test_four_port_coupler_port_map_and_isolation_symptom(tmp_path: Path) -> None:
    assert parse_port_map("1,2,3,4") == (1, 2, 3, 4)
    assert parse_port_map("1:3:2:4") == (1, 3, 2, 4)
    with pytest.raises(ValueError):
        parse_port_map("1,1,2,3")

    good = tmp_path / "good.s4p"
    bad = tmp_path / "bad.s4p"
    good.write_text(_touchstone_4p_coupler_text(-28.0), encoding="utf-8")
    bad.write_text(_touchstone_4p_coupler_text(-14.0), encoding="utf-8")

    # Default on 4-port with s41/s14 present prefers s41/s14 over s32/s23 (-35 dB)
    freqs = [2.0e9, 2.4e9, 2.8e9]
    s41 = [complex(10.0 ** (-14.0 / 20.0), 0.0)] * 3
    s32 = [complex(10.0 ** (-35.0 / 20.0), 0.0)] * 3
    s21 = [complex(10.0 ** (-3.1 / 20.0), 0.0)] * 3
    s31 = [complex(10.0 ** (-3.2 / 20.0), 0.0)] * 3
    feats_default = extract_waveform_features(
        freqs,
        {"s21": s21, "s31": s31, "s32": s32, "s41": s41},
        n_ports=4,
    )
    assert feats_default["isolation_port_pair"] == "s41"
    assert feats_default["isolation_min_db"] == pytest.approx(-14.0, abs=0.02)

    # Explicit port_map overrides default selection
    feats_mapped = extract_waveform_features(
        freqs,
        {"s21": s21, "s31": s31, "s32": s32, "s41": s41},
        n_ports=4,
        port_map=(2, 1, 4, 3),
    )
    assert feats_mapped["port_map"] == [2, 1, 4, 3]
    assert feats_mapped["isolation_min_db"] == pytest.approx(-35.0, abs=0.02)

    store = Store.open(tmp_path / "rules.sqlite3")
    try:
        store.conn.execute(
            "INSERT INTO assets (asset_id, kind, title, locator, text, fields_json, tags_json, level, method, evidence_json, created_at) "
            "VALUES ('r_iso', 'rule', 'Coupler isolation check', 'rule:1', "
            "'Improve port isolation and reduce S41 leakage/crosstalk', '{}', '[]', 2, 'deterministic', '{}', "
            "'2026-01-01T00:00:00Z')"
        )
        store.commit()
        comp = compare_s_param_curves(good, bad, port_map=(1, 2, 3, 4), store=store)
    finally:
        store.close()
    assert comp["delta"]["delta_isolation_min_db"] == pytest.approx(14.0, abs=0.05)
    assert "poor_isolation" in comp["delta"]["symptoms"]
    assert any(r["asset_id"] == "r_iso" for r in comp["suggested_rules"])


def test_s5p_and_s10p_touchstone_parity(tmp_path: Path) -> None:
    assert is_touchstone_ext("s5p")
    assert is_touchstone_ext("s10p")
    assert is_touchstone_ext(".S32P")
    assert not is_touchstone_ext("s0p")
    assert not is_touchstone_ext("csv")

    p5 = tmp_path / "net.s5p"
    p10 = tmp_path / "net.s10p"
    p5.write_text(_touchstone_5p_text(), encoding="utf-8")
    p10.write_text(_touchstone_5p_text(), encoding="utf-8")

    store = Store.open(tmp_path / "ts.sqlite3")
    try:
        store.conn.execute(
            "INSERT INTO roots (id, name, path, nda, options_json, added_at) VALUES ('r1', 'src', ?, 0, '{}', '2026-01-01T00:00:00Z')",
            (str(tmp_path),),
        )
        store.commit()
        assert _resolve_asset_touchstone(store, {"files": [{"root": "src", "rel_path": "net.s5p"}]}) == p5.resolve()
        assert _resolve_asset_touchstone(store, {"files": [{"root": "src", "rel_path": "net.s10p"}]}) == p10.resolve()
    finally:
        store.close()


def test_cross_venv_rfauto_contract_cli_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_exe = tmp_path / "fake-contract.exe"
    fake_exe.write_text("stub", encoding="utf-8")
    assert _resolve_contract_exe(fake_exe) == str(fake_exe)

    monkeypatch.setenv("RFAUTO_CONTRACT_EXE", str(fake_exe))
    assert _resolve_contract_exe() == str(fake_exe)

    s2p = tmp_path / "dut.s2p"
    s2p.write_text(_touchstone_2p_text(), encoding="utf-8")

    class _FakeProc:
        returncode = 1
        stdout = json.dumps({
            "overall_status": "FAIL",
            "forensics_clean": False,
            "metadata": {"root_causes": ["mock_non_passive"]},
            "results": [{"rule_id": "PASSIVITY-01", "status": "FAIL"}],
        })
        stderr = ""

    with (
        patch("design_kb.contract_bridge._try_in_process_touchstone", return_value=None),
        patch("design_kb.contract_bridge.subprocess.run", return_value=_FakeProc()) as m_run,
    ):
        verdict = audit_touchstone(s2p, contract_exe=fake_exe)
    assert verdict["available"] is True
    assert verdict["source"] == "cli"
    assert verdict["physics_verified"] is False
    assert m_run.call_args[0][0][0] == str(fake_exe)

    home = tmp_path / "hyg_home"
    store = Store.open(home / "dkb.sqlite3")
    try:
        store.conn.execute(
            "INSERT INTO roots (id, name, path, nda, options_json, added_at) VALUES ('r1', 'src', ?, 0, '{}', '2026-01-01T00:00:00Z')",
            (str(tmp_path),),
        )
        store.conn.execute(
            "INSERT INTO files (file_id, root_id, rel_path, name, ext, size, mtime_ns, content_sha256, container, depth, connector_id, connector_version, level, status, n_assets, scanned_at, extracted_at) "
            "VALUES ('f1', 'r1', 'dut.s2p', 'dut.s2p', 's2p', 100, 0, 'abc', NULL, 0, 'sparam_file', '1', 1, 'ok', 1, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
        )
        store.conn.execute(
            "INSERT INTO assets (asset_id, kind, title, locator, text, fields_json, tags_json, level, method, evidence_json, created_at) "
            "VALUES ('a1', 's_param', 'dut', 'root', 'dut', '{}', '[]', 2, 'deterministic', '{}', '2026-01-01T00:00:00Z')"
        )
        store.conn.execute("INSERT INTO file_assets (file_id, asset_id, ordinal) VALUES ('f1', 'a1', 0)")
        store.commit()
        with (
            patch("importlib.util.find_spec", return_value=None),
            patch("design_kb.contract_bridge._try_in_process_touchstone", return_value=None),
            patch("design_kb.contract_bridge.subprocess.run", return_value=_FakeProc()),
        ):
            hyg = run_hygiene_audit(store, check_physics=True, contract_exe=fake_exe)
    finally:
        store.close()
    assert hyg["physics_audit_status"] == "ran"
    assert len(hyg["poison_samples"]) == 1


def test_import_rfpack_surfaces_parse_error_and_hygiene_truncation(tmp_path: Path) -> None:
    bad_ts = b"not a valid touchstone file\n"
    manifest = {
        "bundle_type": "rfauto_rfpack",
        "schema_version": "1.0",
        "touchstone": "bad.s2p",
        "touchstone_sha256": hashlib.sha256(bad_ts).hexdigest(),
        "files": {},
        "template_family": "demo_filter",
    }
    zip_path = tmp_path / "bad_ts.rfpack.zip"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("manifest.json", json.dumps(manifest))
        zf.writestr("bad.s2p", bad_ts)
    zip_path.write_bytes(buf.getvalue())

    home = tmp_path / "rfpack_home"
    store = Store.open(home / "dkb.sqlite3")
    try:
        res = import_rfpack(store, zip_path)
        assert res["touchstone_parse_error"] is not None
        assert res["warnings"]

        for i in range(4):
            store.conn.execute(
                "INSERT INTO assets (asset_id, kind, title, locator, text, fields_json, tags_json, level, method, evidence_json, created_at) "
                "VALUES (?, 'design_note', ?, 'root', 'note', '{}', '[]', 1, 'deterministic', '{}', '2026-01-01T00:00:00Z')",
                (f"n{i}", f"note {i}"),
            )
        store.commit()
        hyg = run_hygiene_audit(store, limit=2)
        assert hyg["assets_scanned"] == 2
        assert hyg["total_assets"] >= 4
        assert hyg["truncated"] is True
    finally:
        store.close()


def test_cli_hygiene_audit_and_rfpack_close_sessions(tmp_path: Path) -> None:
    home = tmp_path / "cli_home"
    closed: list[bool] = []
    real_close = __import__("design_kb.cli.common", fromlist=["Session"]).Session.close

    def _spy_close(self) -> None:
        closed.append(True)
        real_close(self)

    with patch("design_kb.cli.common.Session.close", _spy_close):
        res1 = runner.invoke(cli_app, ["--home", str(home), "hygiene-audit", "--json"])
        res2 = runner.invoke(cli_app, ["--home", str(home), "import-rfpack", str(tmp_path / "missing.rfpack.zip")])
        res3 = runner.invoke(cli_app, ["--home", str(home), "export-rfpack", "no_such_id", "--out", str(tmp_path / "o.zip")])
        res4 = runner.invoke(cli_app, ["--home", str(home), "diagnose-symptom", "--symptom", "loss", "--json"])

    assert res1.exit_code == 0
    assert res2.exit_code == 2
    assert res3.exit_code == 2
    assert res4.exit_code == 0
    assert len(closed) >= 4
    assert __version__ == "0.10.2"
