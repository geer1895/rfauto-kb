"""Regression tests for rfauto-kb (design-kb) v0.10.4 feedback fixes.

All fixtures are strictly synthetic and isolated under ``tmp_path``.
"""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from typer.testing import CliRunner

from design_kb import __version__
from design_kb.cli import app as cli_app
from design_kb.config import LibraryConfig, RootConfig
from design_kb.connectors import ansys as ansys_conn
from design_kb.connectors import cad as cad_conn
from design_kb.connectors import gds as gds_conn
from design_kb.connectors import mineru_marker
from design_kb.connectors import pcb_exchange as pcb_ex_conn
from design_kb.connectors import pdf as pdf_conn
from design_kb.contracts import ExtractContext, FileRecord
from design_kb.finder import _load_curve
from design_kb.on_demand import read_file as on_demand_read_file
from design_kb.rational_fingerprint import (
    _extract_poles_s11,
    _extract_poles_s21,
)
from design_kb.readers.sparams_csv import _open_vna_text
from design_kb.service import library_coverage, wave_fingerprint, waveform_search
from design_kb.store import Store
from design_kb.textutil import decode_touchstone_bytes
from design_kb.watch import watch_roots


def _synth_s21_curve() -> tuple[list[float], list[float]]:
    """Synthetic S21 curve: true passband peak at -0.54 dB (prom ~33 dB) and
    spurious stopband peak at -20.22 dB surrounded by deep zeros (prom ~42 dB)."""
    freqs = [1.0e9 + i * 0.05e9 for i in range(101)]
    mag_db = [-33.54] * 101
    # True low-loss passband peak around index 25 (2.25 GHz): peak = -0.54 dB, baseline = -33.54 dB -> prom = 33 dB
    for i in range(18, 33):
        mag_db[i] = -0.54 - 0.8 * (i - 25) ** 2
    mag_db[25] = -0.54
    # Deep transmission zeros flanking a spurious stopband peak around index 70 (4.50 GHz):
    # zeros = -62.22 dB, peak = -20.22 dB -> prom = 42.0 dB (> 33 dB!)
    for i in range(55, 86):
        mag_db[i] = -62.22
    mag_db[70] = -20.22
    mag_db[69] = -24.0
    mag_db[71] = -24.0
    mag_db[68] = -36.0
    mag_db[72] = -36.0
    return freqs, mag_db


def _synth_s11_curve() -> tuple[list[float], list[float]]:
    """Synthetic S11 curve: deeper dip near edge (-26 dB) with smaller prominence
    vs shallower interior dip (-14 dB) with larger prominence relative to a 0 dB ridge."""
    freqs = [1.0e9 + i * 0.05e9 for i in range(101)]
    mag_db = [-1.0] * 101
    # Drop left side slightly so left edge shoulder is -8 dB -> dip at -26 dB has prom = 18 dB
    for i in range(0, 22):
        mag_db[i] = -8.0
    mag_db[15] = -26.0
    mag_db[14] = -20.0
    mag_db[16] = -20.0
    # Interior ridge at -0.2 dB flanking a shallower dip at -22 dB -> prom = 21.8 dB (> 18 dB)
    for i in range(50, 80):
        mag_db[i] = -0.2
    mag_db[65] = -22.0
    mag_db[64] = -16.0
    mag_db[66] = -16.0
    return freqs, mag_db


def test_version_is_0104() -> None:
    assert __version__ == "0.10.4"


def test_s21_low_loss_passband_peak_beats_spurious_stopband_peak() -> None:
    freqs, mag_db = _synth_s21_curve()
    poles = _extract_poles_s21(freqs, mag_db, min_prominence_db=3.0, max_poles=5)
    assert len(poles) >= 2
    assert math.isclose(poles[0]["s_mag_db"], -0.54, abs_tol=0.1)
    assert math.isclose(poles[1]["s_mag_db"], -20.22, abs_tol=0.2)
    assert poles[1]["prominence_db"] > poles[0]["prominence_db"]


def test_s11_deeper_dip_beats_shallower_higher_prominence_dip() -> None:
    freqs, mag_db = _synth_s11_curve()
    poles = _extract_poles_s11(freqs, mag_db, min_prominence_db=3.0, max_poles=5)
    assert len(poles) >= 2
    assert math.isclose(poles[0]["s_mag_db"], -26.0, abs_tol=0.2)
    assert math.isclose(poles[1]["s_mag_db"], -22.0, abs_tol=0.2)
    assert poles[1]["prominence_db"] > poles[0]["prominence_db"]


def test_wave_fingerprint_recomputes_when_port_pair_differs_from_cached(tmp_path: Path) -> None:
    # Build a synthetic 2-port Touchstone file where S11 has a dip at 2.0 GHz and S21 has a peak at 3.0 GHz.
    root_dir = tmp_path / "data"
    root_dir.mkdir()
    s2p = root_dir / "dut.s2p"
    lines = ["# GHz S DB R 50"]
    for i in range(61):
        f_ghz = 1.0 + i * 0.05
        s11_db = -25.0 * math.exp(-((f_ghz - 2.0) / 0.12) ** 2) - 1.5
        s21_db = -0.8 - 28.0 * (1.0 - math.exp(-((f_ghz - 3.0) / 0.15) ** 2))
        lines.append(f"{f_ghz:.4f} {s11_db:.3f} 0.0 {s21_db:.3f} 0.0 {s21_db:.3f} 0.0 {s11_db:.3f} 0.0")
    s2p.write_text("\n".join(lines) + "\n", encoding="utf-8")

    home = tmp_path / "lib"
    home.mkdir()
    store = Store.open(home / "dkb.sqlite3")
    try:
        store.upsert_root("r1", "synth", str(root_dir), False, {})
        store.conn.execute(
            "INSERT INTO files(file_id, root_id, rel_path, name, ext, size, mtime_ns, content_sha256, status, level, scanned_at) "
            "VALUES ('f1', 'r1', 'dut.s2p', 'dut.s2p', 's2p', ?, 0, 'abc', 'ok', 1, '2026-12-27T00:00:00Z')",
            (s2p.stat().st_size,),
        )
        asset_id = "synth:dut.s2p:sparam"
        store.conn.execute(
            "INSERT INTO assets(asset_id, kind, title, text, fields_json, tags_json, locator, level, method, evidence_json, created_at) "
            "VALUES (?, 's_param', 'dut', '', '{}', '[]', 's_param:dut.s2p', 1, 'deterministic', '{}', '2026-12-27T00:00:00Z')",
            (asset_id,),
        )
        store.conn.execute(
            "INSERT INTO file_assets(file_id, asset_id, ordinal) VALUES ('f1', ?, 0)",
            (asset_id,),
        )
        cached_fp = {
            "has_features": True,
            "detected_mode": "s21",
            "poles": [
                {"f0_hz": 3.0e9, "s_mag_db": -0.8, "prominence_db": 28.0, "bw_hz": 2e8, "q_loaded": 15.0},
                {"f0_hz": 3.6e9, "s_mag_db": -12.0, "prominence_db": 10.0, "bw_hz": 1e8, "q_loaded": 36.0},
            ],
            "zeros": [
                {"f_zero_hz": 1.5e9, "s_mag_db": -35.0, "depth_db": 34.0, "prominence_db": 10.0},
                {"f_zero_hz": 3.8e9, "s_mag_db": -30.0, "depth_db": 29.0, "prominence_db": 8.0},
            ],
            "fingerprint_summary": {"n_poles": 2, "n_zeros": 2, "dominant_f0_hz": 3.0e9, "dominant_q": 15.0},
        }
        store.conn.execute(
            "INSERT INTO waveform_features(asset_id, features_json, updated_at) VALUES (?, ?, '2026-12-27T00:00:00Z')",
            (asset_id, json.dumps({"rational_fingerprint": cached_fp})),
        )
        store.commit()

        # Matching port_pair=(2,1) reuses cached stored_features and slices poles/zeros.
        reused = wave_fingerprint(store, asset_id, port_pair=(2, 1), mode="auto", max_poles=1, max_zeros=1)
        assert reused["source"] == "stored_features"
        assert len(reused["poles"]) == 1
        assert len(reused["zeros"]) == 1
        assert reused["fingerprint_summary"]["n_poles"] == 1
        assert reused["fingerprint_summary"]["n_zeros"] == 1

        # Explicit port_pair=(1,1) ignores cached (2,1) stored_features and recomputes from source file.
        recomputed = wave_fingerprint(store, asset_id, port_pair=(1, 1), mode="auto", max_poles=3, max_zeros=3)
        assert recomputed["source"] == "source_file"
        assert recomputed["detected_mode"] == "s11"
        assert abs(recomputed["poles"][0]["f0_hz"] - 2.0e9) < 0.2e9
    finally:
        store.close()


def test_cli_version_flags_and_no_db_created(tmp_path: Path) -> None:
    runner = CliRunner()
    for flag in ("--version", "-V"):
        fresh_home = tmp_path / f"home_{flag.lstrip('-')}"
        res = runner.invoke(cli_app, ["--home", str(fresh_home), flag])
        assert res.exit_code == 0
        assert res.stdout.strip() == f"design-kb {__version__}"
        assert not (fresh_home / "dkb.sqlite3").exists()


def test_cli_hints_and_early_guards(tmp_path: Path) -> None:
    runner = CliRunner()
    fresh_home = tmp_path / "fresh"
    # Uninitialized scan hint uses `dkb --home ... root add <name> <path>` (not stale `add-root`).
    res_uninit = runner.invoke(cli_app, ["--home", str(fresh_home), "scan"])
    assert res_uninit.exit_code == 2
    assert "no initialized library" in res_uninit.output.lower()
    assert f"dkb --home {fresh_home} root add <name> <path>" in res_uninit.output
    assert "add-root" not in res_uninit.output

    # Register one root and test scan <dir> hints.
    reg_dir = tmp_path / "registered_dir"
    unreg_dir = tmp_path / "unregistered_dir"
    reg_dir.mkdir()
    unreg_dir.mkdir()
    assert runner.invoke(cli_app, ["--home", str(fresh_home), "init"]).exit_code == 0
    assert runner.invoke(cli_app, ["--home", str(fresh_home), "root", "add", "lab", str(reg_dir)]).exit_code == 0

    res_reg = runner.invoke(cli_app, ["--home", str(fresh_home), "scan", str(reg_dir)])
    assert res_reg.exit_code == 1
    assert f"unknown root: {reg_dir}" in res_reg.output
    assert "dkb scan lab" in res_reg.output

    res_unreg = runner.invoke(cli_app, ["--home", str(fresh_home), "scan", str(unreg_dir)])
    assert res_unreg.exit_code == 1
    assert f"unknown root: {unreg_dir}" in res_unreg.output
    assert f'dkb root add <name> "{unreg_dir}" then dkb scan <name>' in res_unreg.output

    # Swapped root add arguments emit actionable hint.
    res_swap = runner.invoke(cli_app, ["--home", str(fresh_home), "root", "add", str(unreg_dir), "myname"])
    assert res_swap.exit_code == 1
    assert "swapped" in res_swap.output.lower()

    # wave-fingerprint <dir> and missing .s2p exit 2 without creating DB.
    no_db_home = tmp_path / "no_db"
    res_wf_dir = runner.invoke(cli_app, ["--home", str(no_db_home), "wave-fingerprint", str(unreg_dir)])
    assert res_wf_dir.exit_code == 2
    assert not (no_db_home / "dkb.sqlite3").exists()

    res_wf_miss = runner.invoke(cli_app, ["--home", str(no_db_home), "wave-fingerprint", "missing.s2p"])
    assert res_wf_miss.exit_code == 2
    assert not (no_db_home / "dkb.sqlite3").exists()

    # sparam-hygiene <dir> exits 2 without creating DB.
    res_sh_dir = runner.invoke(cli_app, ["--home", str(no_db_home), "sparam-hygiene", str(unreg_dir)])
    assert res_sh_dir.exit_code == 2
    assert not (no_db_home / "dkb.sqlite3").exists()

    # finder._load_curve distinguishes directory input.
    with pytest.raises(ValueError, match="directory"):
        _load_curve(unreg_dir)

    # Service/on_demand/watch hints on unknown root and empty waveform_search.
    store = Store.open(fresh_home / "dkb.sqlite3")
    try:
        # Before any scan populates the roots table in SQLite, library_coverage gives the empty-roots hint.
        with pytest.raises(ValueError, match="no roots registered yet"):
            library_coverage(store, "ghost")
        store.upsert_root("r_lab", "lab", str(reg_dir), False, {})
        store.commit()
        with pytest.raises(ValueError, match="unknown root: ghost.*lab"):
            library_coverage(store, "ghost")
        with pytest.raises(ValueError, match="--f-min/--f-max"):
            waveform_search(store)
        cfg = LibraryConfig(home=fresh_home, roots=[RootConfig(name="lab", path=reg_dir)])
        with pytest.raises(ValueError, match="unknown root: ghost.*lab"):
            on_demand_read_file(store, cfg, "ghost", "a.txt")
        with pytest.raises(ValueError, match="unknown root: ghost.*lab"):
            watch_roots(cfg, store, root_name="ghost", max_cycles=1)
    finally:
        store.close()


def test_non_ascii_decoders_and_temp_staging(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. UTF-8 Touchstone comments decoded strictly before latin-1 fallback.
    utf8_ts = "! 中文注释 滤波器\n# GHz S DB R 50\n1.0 -10 0 -1 0 -1 0 -10 0\n".encode()
    decoded = decode_touchstone_bytes(utf8_ts)
    assert "中文注释" in decoded
    assert "滤波器" in decoded

    # 2. GB18030 CSV decoded before latin-1 fallback.
    csv_path = tmp_path / "中文测试.csv"
    csv_path.write_bytes("! 备注: 实测曲线\nFreq(GHz),S11(dB),S21(dB)\n1.0,-15.0,-0.5\n".encode("gb18030"))
    with _open_vna_text(csv_path) as fh:
        content = fh.read()
    assert "备注: 实测曲线" in content

    # 3. mineru_marker copies PDF to ASCII scratch / "input.pdf".
    src_pdf = tmp_path / "中文论文.pdf"
    src_pdf.write_bytes(b"%PDF-1.4\n%fake\n")
    work_dir = tmp_path / "work"
    seen_cmd: list[str] = []

    def fake_run(cmd, **_kwargs):
        seen_cmd.extend(cmd)
        out_dir = work_dir / "mineru_out"
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "result.md").write_text("# ok\n", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(mineru_marker.subprocess, "run", fake_run)
    runner = mineru_marker.MinerUMarkerBridge("mineru")
    monkeypatch.setattr(runner, "executable", lambda: sys.executable)
    md = runner.convert_pdf_to_markdown(src_pdf, work_dir)
    assert "# ok" in md
    assert str(work_dir / "input.pdf") in seen_cmd
    assert (work_dir / "input.pdf").is_file()

    # 4. pdfium opens via binary file stream with autoclose=True and closes handle on failure.
    opened_args: list[tuple[object, dict[str, object]]] = []

    class FakePdfium:
        @staticmethod
        def PdfDocument(src, **kwargs):
            opened_args.append((src, kwargs))
            raise RuntimeError("boom")

    ctx = ExtractContext(
        file=FileRecord(
            path=src_pdf,
            rel_path="中文论文.pdf",
            name="中文论文.pdf",
            ext="pdf",
            size=src_pdf.stat().st_size,
            mtime_ns=0,
            content_sha256="abc",
            root_id="r1",
            root_path=tmp_path,
        ),
        work_dir=work_dir,
        derived_dir=tmp_path / "derived",
        settings={},
        logger=MagicMock(),
    )
    with pytest.raises(ValueError, match="PDF could not be opened"):
        list(pdf_conn._read_default(FakePdfium, ctx))
    assert len(opened_args) == 1
    stream, kwargs = opened_args[0]
    assert hasattr(stream, "read")
    assert getattr(stream, "closed", False) is True
    assert kwargs.get("autoclose") is True

    # 5. gds._oasis copies non-ASCII path to ASCII work_dir/input.oas on Windows.
    oas_src = tmp_path / "版图测试.oas"
    oas_src.write_bytes(b"%SEMI-OASIS\r\n")
    oas_calls: list[str] = []
    fake_gdstk = SimpleNamespace(
        read_oas=lambda p: (oas_calls.append(p) or SimpleNamespace(name="lib", unit=1e-6, precision=1e-9, cells=[]))
    )
    monkeypatch.setattr(gds_conn, "library", lambda name: fake_gdstk if name == "gdstk" else None)
    oas_ctx = ExtractContext(
        file=FileRecord(
            path=oas_src,
            rel_path="版图测试.oas",
            name="版图测试.oas",
            ext="oas",
            size=oas_src.stat().st_size,
            mtime_ns=0,
            content_sha256="abc",
            root_id="r1",
            root_path=tmp_path,
        ),
        work_dir=tmp_path / "oas_work",
        derived_dir=tmp_path / "oas_derived",
        settings={},
        logger=MagicMock(),
    )
    _info, _cells, notes = gds_conn._oasis(oas_ctx)
    assert not notes
    assert len(oas_calls) == 1
    if os.name == "nt":
        assert oas_calls[0].endswith("input.oas")

    # 6. Legacy CP437/GB18030 ZIP member name decoding reused in cad/pcb_exchange/ansys.
    cn_name = "说明/中文模型.txt"
    gb_bytes = cn_name.encode("gb18030")
    placeholder = b"x" * len(gb_bytes)
    zpath = tmp_path / "legacy.zip"
    with zipfile.ZipFile(zpath, "w") as zf:
        zf.writestr("3D/3dmodel.xml", '<model unit="millimeter"></model>')
        zf.writestr(placeholder.decode("ascii"), b"hello")
    zpath.write_bytes(zpath.read_bytes().replace(placeholder, gb_bytes))
    cad_ctx = ExtractContext(
        file=FileRecord(
            path=zpath,
            rel_path="legacy.zip",
            name="legacy.zip",
            ext="3mf",
            size=zpath.stat().st_size,
            mtime_ns=0,
            content_sha256="abc",
            root_id="r1",
            root_path=tmp_path,
        ),
        work_dir=tmp_path / "cad_work",
        derived_dir=tmp_path / "cad_derived",
        settings={},
        logger=MagicMock(),
    )
    cad_fields, _, _ = cad_conn._container(cad_ctx)
    assert cn_name in cad_fields["members"]
    odb_names, _, _ = pcb_ex_conn._zip(zpath)
    assert cn_name in odb_names
    assert ansys_conn._decode_zip_member_name is cad_conn._decode_zip_member_name
