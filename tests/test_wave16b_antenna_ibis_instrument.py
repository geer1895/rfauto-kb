"""Synthetic tests for Wave 16B connectors: antenna, ibis, and instrument_trace."""

from __future__ import annotations

import math
import struct
from pathlib import Path

import pytest

from design_kb.connectors.antenna import MAX_CUT_POINTS, AntennaPatternConnector
from design_kb.connectors.ibis import MAX_PIN_SAMPLES, IbisConnector
from design_kb.connectors.instrument import InstrumentTraceConnector
from design_kb.contracts import Connector, ExtractContext, FileRecord, Level
from design_kb.textutil import text_hash


def _make_ctx(tmp_path: Path, filename: str, data: bytes) -> ExtractContext:
    src = tmp_path / "src"
    src.mkdir(parents=True, exist_ok=True)
    path = src / filename
    path.write_bytes(data)
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    rec = FileRecord(
        path=path,
        rel_path=filename,
        name=filename,
        ext=ext,
        size=len(data),
        mtime_ns=path.stat().st_mtime_ns,
        content_sha256=text_hash(data.decode("latin1")),
        root_id="test",
        root_path=src,
    )
    return ExtractContext(
        file=rec,
        work_dir=tmp_path / "work",
        derived_dir=tmp_path / "derived",
        settings={},
    )


def _dipole_gain_db(theta_deg: float, peak_db: float = 10.0, width_deg: float = 60.0) -> float:
    """Smooth synthetic pattern with main lobe at theta=0, sidelobe at ~110 deg, backlobe at 180."""
    ang = ((theta_deg + 180.0) % 360.0) - 180.0
    sigma = width_deg / 2.3548
    main = math.exp(-(ang * ang) / (2.0 * sigma * sigma))
    # Add small symmetric sidelobes around +/-100 deg so first-null SLL is detectable
    sl = 0.2 * math.exp(-((abs(ang) - 100.0) ** 2) / (2.0 * 14.0 * 14.0))
    back = 0.08 * math.exp(-((abs(ang) - 180.0) ** 2) / (2.0 * 15.0 * 15.0))
    power = max(main + sl + back, 1e-4)
    return peak_db + 10.0 * math.log10(power)


# ---------------------------------------------------------------------------
# Protocol conformance
# ---------------------------------------------------------------------------


def test_connector_protocols() -> None:
    assert isinstance(AntennaPatternConnector(), Connector)
    assert isinstance(IbisConnector(), Connector)
    assert isinstance(InstrumentTraceConnector(), Connector)


# ---------------------------------------------------------------------------
# Antenna patterns
# ---------------------------------------------------------------------------


def test_antenna_hfss_ffd_relative_and_absolute(tmp_path: Path) -> None:
    conn = AntennaPatternConnector()

    # 1) Relative .ffd (no power reference -> must NOT claim peak_gain_dbi)
    lines_rel = [
        "0 180 37",
        "0 90 2",
        "Frequencies 1",
        "Frequency 2.45e9",
    ]
    for i in range(37):
        th = i * 5.0
        g_db = _dipole_gain_db(th, peak_db=0.0, width_deg=60.0)
        e_theta = 10.0 ** (g_db / 20.0) * 5.0
        e_phi = e_theta * 0.1  # 20 dB XPD
        for _ph in (0.0, 90.0):
            lines_rel.append(f"{e_theta:.6f} 0.0 {e_phi:.6f} 0.0")
    ctx = _make_ctx(tmp_path, "patch_rel.ffd", "\n".join(lines_rel).encode("utf-8"))
    drafts = list(conn.extract(ctx))
    assert len(drafts) == 1
    d = drafts[0]
    assert d.kind == "antenna_pattern"
    assert d.level == Level.PARSED
    assert d.method == "deterministic"
    f = d.fields
    assert f["derived"] is True
    assert f["not_a_solver_result"] is True
    assert "derived_method" in f
    assert f["frequency_hz"] == pytest.approx(2.45e9)
    assert "peak_gain_dbi" not in f
    assert "peak_relative_db" in f
    assert f["main_lobe_theta_deg"] == pytest.approx(0.0)
    assert 45.0 <= f["hpbw_e_deg"] <= 80.0
    assert f["xpd_db"] == pytest.approx(20.0, abs=0.1)
    assert len(f["e_plane_cut"]) <= MAX_CUT_POINTS
    assert len(f["h_plane_cut"]) <= MAX_CUT_POINTS

    # 2) Explicit AcceptedPower -> dBi scale
    lines_abs = [
        "0 180 37",
        "0 90 2",
        "Frequencies 1",
        "Frequency 5.8e9",
        "AcceptedPower 1.0",
    ] + lines_rel[4:]
    ctx_abs = _make_ctx(tmp_path, "patch_abs.ffd", "\n".join(lines_abs).encode("utf-8"))
    d_abs = next(iter(conn.extract(ctx_abs)))
    assert "peak_gain_dbi" in d_abs.fields
    assert d_abs.fields["metrics"]["is_absolute_gain"] is True


def test_antenna_feko_ffe(tmp_path: Path) -> None:
    conn = AntennaPatternConnector()
    lines = [
        "##File Type: Far field",
        "#Frequency: 3.50000000E+09",
        '#Column Titles: "Theta" "Phi" "Re(Etheta)" "Im(Etheta)" "Re(Ephi)" "Im(Ephi)" "Gain(Total)"',
        "#No. of Theta Samples: 37",
        "#No. of Phi Samples: 2",
    ]
    for ph in (0.0, 90.0):
        for i in range(37):
            th = i * 5.0
            gain_dbi = _dipole_gain_db(th, peak_db=8.5, width_deg=60.0)
            e_t = 10.0 ** (gain_dbi / 20.0)
            e_p = e_t * 0.05
            lines.append(f"{th:.1f} {ph:.1f} {e_t:.5f} 0.0 {e_p:.5f} 0.0 {gain_dbi:.4f}")
    ctx = _make_ctx(tmp_path, "horn.ffe", "\n".join(lines).encode("utf-8"))
    d = next(iter(conn.extract(ctx)))
    f = d.fields
    assert d.kind == "antenna_pattern"
    assert d.level == Level.PARSED
    assert f["frequency_hz"] == pytest.approx(3.5e9)
    assert f["peak_gain_dbi"] == pytest.approx(8.5, abs=0.05)
    assert 45.0 <= f["hpbw_e_deg"] <= 80.0
    assert f["front_to_back_db"] > 8.0
    assert f["sll_db"] is not None and f["sll_db"] < 0.0
    assert f["xpd_db"] == pytest.approx(26.02, abs=0.1)
    assert f["derived"] is True and f["not_a_solver_result"] is True


def test_antenna_msi_planet_and_pln(tmp_path: Path) -> None:
    conn = AntennaPatternConnector()
    lines = [
        "NAME Sector_2G6_65",
        "MAKE ExampleRF",
        "FREQUENCY 2600",
        "GAIN 15.0 dBd",
        "TILT ELECTRICAL",
        "COMMENT Synthetic sector antenna",
        "HORIZONTAL 360",
    ]
    for ang in range(360):
        atten = max(0.0, -_dipole_gain_db(float(ang), peak_db=0.0, width_deg=65.0))
        lines.append(f"{ang} {atten:.3f}")
    lines.append("VERTICAL 360")
    for ang in range(360):
        atten = max(0.0, -_dipole_gain_db(float(ang), peak_db=0.0, width_deg=12.0))
        lines.append(f"{ang} {atten:.3f}")

    for ext in ("msi", "pln"):
        ctx = _make_ctx(tmp_path, f"sector.{ext}", "\n".join(lines).encode("utf-8"))
        d = next(iter(conn.extract(ctx)))
        f = d.fields
        assert d.kind == "antenna_pattern"
        assert d.level == Level.PARSED
        assert f["frequency_hz"] == pytest.approx(2.6e9)
        assert f["peak_gain_dbi"] == pytest.approx(17.15, abs=0.05)  # 15.0 dBd + 2.15
        assert f["header"]["name"] == "Sector_2G6_65"
        assert f["header"]["make"] == "ExampleRF"
        assert len(f["e_plane_cut"]) <= MAX_CUT_POINTS
        assert len(f["h_plane_cut"]) <= MAX_CUT_POINTS
        assert f["hpbw_h_deg"] == pytest.approx(65.0, abs=3.0)
        assert f["hpbw_e_deg"] == pytest.approx(12.0, abs=2.0)
        assert f["front_to_back_db"] > 8.0
        assert f["derived"] is True and f["not_a_solver_result"] is True


def test_antenna_pat_and_corrupt_rejection(tmp_path: Path) -> None:
    conn = AntennaPatternConnector()
    lines = [
        "# Frequency: 2.4 GHz",
        "# Units: dBi",
        "# E-plane",
    ]
    for ang in range(0, 360, 5):
        lines.append(f"{ang} {_dipole_gain_db(float(ang), peak_db=6.0, width_deg=70.0):.4f}")
    ctx = _make_ctx(tmp_path, "yagi.pat", "\n".join(lines).encode("utf-8"))
    d = next(iter(conn.extract(ctx)))
    assert d.fields["peak_gain_dbi"] == pytest.approx(6.0, abs=0.05)
    assert d.fields["frequency_hz"] == pytest.approx(2.4e9)
    assert 55.0 <= d.fields["hpbw_e_deg"] <= 85.0

    # Corrupt binary & empty text must raise ValueError
    with pytest.raises(ValueError):
        list(conn.extract(_make_ctx(tmp_path, "bad.ffd", b"\x00\x01\x02\x03binary")))
    with pytest.raises(ValueError):
        list(conn.extract(_make_ctx(tmp_path, "bad.ffe", b"not a far-field file\njust words\n")))
    with pytest.raises(ValueError):
        list(conn.extract(_make_ctx(tmp_path, "bad.msi", b"NAME Empty\nGAIN 10 dBi\n")))
    with pytest.raises(ValueError):
        list(conn.extract(_make_ctx(tmp_path, "bad.pat", b"hello world\n")))


# ---------------------------------------------------------------------------
# IBIS .ibs
# ---------------------------------------------------------------------------


def test_ibis_parser_and_pin_cap(tmp_path: Path) -> None:
    conn = IbisConnector()
    pin_lines = [f"A{i:<4} SIG_{i:<8} IO_3V3" for i in range(1, 131)]
    ibs = "\n".join([
        "[IBIS Ver]    6.1",
        "[Comment Char] |_char",
        "[File Name]   sample_chip.ibs",
        "[Date]        2026-12-01",
        "[Notes]",
        "Synthetic IBIS model for unit testing.",
        "Second note line.",
        "[Component]   SYNTH_MCU_48",
        "[Manufacturer] ExampleSemi",
        "[Package]",
        "| variable typ min max",
        "R_pkg  200m  150m  250m",
        "L_pkg  1.5n  1.0n  2.0n",
        "C_pkg  0.8p  0.6p  1.0p",
        "[Pin]  signal_name  model_name  R_pin  L_pin  C_pin",
        *pin_lines,
        "[Diff Pin]  inv_pin  vdiff  tdelay_typ",
        "A1  A2  200mV  10ps",
        "A3  A4  200mV  12ps",
        "[Model]  IO_3V3",
        "Model_type  I/O",
        "C_comp  1.2p  0.9p  1.5p",
        "Rref  50",
        "Vref  1.65",
        "[Rising Waveform]",
        "R_fixture  50",
        "V_fixture  3.3",
        "[Model]  CLK_IN",
        "Model_type  Input",
        "C_comp  0.8p  0.6p  1.0p",
        "[End]",
    ])
    ctx = _make_ctx(tmp_path, "sample_chip.ibs", ibs.encode("utf-8"))
    d = next(iter(conn.extract(ctx)))
    assert d.kind == "ibis_model"
    assert d.level == Level.PARSED
    assert d.method == "deterministic"
    f = d.fields
    assert f["ibis_ver"] == "6.1"
    assert f["file_name"] == "sample_chip.ibs"
    assert f["component"] == "SYNTH_MCU_48"
    assert f["manufacturer"] == "ExampleSemi"
    assert f["date"] == "2026-12-01"
    assert "Synthetic IBIS model" in f["notes"]
    assert f["package"]["R_pkg"]["typ"] == pytest.approx(0.2)
    assert f["package"]["L_pkg"]["typ"] == pytest.approx(1.5e-9)
    assert f["package"]["C_pkg"]["typ"] == pytest.approx(0.8e-12)
    assert f["pin_count"] == 130
    assert len(f["pins_sample"]) == MAX_PIN_SAMPLES
    assert f["diff_pin_count"] == 2
    assert len(f["diff_pins_sample"]) == 2
    assert f["n_models"] == 2
    m0 = f["models"][0]
    assert m0["name"] == "IO_3V3"
    assert m0["Model_type"] == "I/O"
    assert m0["C_comp"]["typ"] == pytest.approx(1.2e-12)
    assert m0["Rref"] == pytest.approx(50.0)
    assert m0["Vref"] == pytest.approx(1.65)
    assert m0["R_fixture"] == pytest.approx(50.0)
    assert m0["V_fixture"] == pytest.approx(3.3)

    # Reject non-IBIS and binary files
    with pytest.raises(ValueError):
        list(conn.extract(_make_ctx(tmp_path, "bad.ibs", b"\x00\x00binary")))
    with pytest.raises(ValueError):
        list(conn.extract(_make_ctx(tmp_path, "plain.ibs", b"just some random text\nno brackets here\n")))


# ---------------------------------------------------------------------------
# Instrument traces
# ---------------------------------------------------------------------------


def test_instrument_tektronix_isf(tmp_path: Path) -> None:
    conn = InstrumentTraceConnector()
    payload = b"\x01\x02\x80\xff\x05\x06\x07\x08"
    header = (
        ':WFMPRE:BYT_NR 1;BIT_NR 8;ENC BIN;BN_FMT RI;BYT_OR MSB;'
        'NR_PT 8;WFID "Ch1, DC coupling, 1.0V/div";PT_FMT Y;'
        'XUNIT "s";XINCR 1.0E-9;XZERO 0.0;YMULT 0.01;YOFF 0.0;YZERO 0.0;YUNIT "V";'
        'CURVE #18'
    ).encode("ascii")
    ctx = _make_ctx(tmp_path, "scope.isf", header + payload)
    d = next(iter(conn.extract(ctx)))
    assert d.kind == "instrument_trace"
    assert d.level == Level.PARSED
    h = d.fields["header"]
    assert h["NR_PT"] == 8
    assert h["XINCR"] == pytest.approx(1e-9)
    assert h["XUNIT"] == "s"
    assert h["YMULT"] == pytest.approx(0.01)
    assert h["YUNIT"] == "V"
    assert h["BYT_NR"] == 1
    assert h["BIT_NR"] == 8
    assert h["PT_FMT"] == "Y"
    assert "Ch1" in h["WFID"]
    assert d.fields["payload_bytes"] == 8
    # Binary payload must not leak into searchable text
    assert "\xff" not in d.text
    assert "\x01" not in d.text


def _build_lecroy_wavedesc(endian: str) -> bytes:
    buf = bytearray(346)
    buf[0:8] = b"WAVEDESC"
    struct.pack_into(f"{endian}H", buf, 32, 1)  # word
    # COMM_ORDER at offset 34: 1=LOFIRST (<), 0=HIFIRST (>)
    struct.pack_into("<H", buf, 34, 1 if endian == "<" else 0)
    buf[76:86] = b"WAVERUNNER"
    buf[96:100] = b"CH1 "
    struct.pack_into(f"{endian}I", buf, 116, 1024)
    struct.pack_into(f"{endian}ff", buf, 156, 0.002, -0.1)
    struct.pack_into(f"{endian}f", buf, 176, 2.5e-10)
    struct.pack_into(f"{endian}d", buf, 180, -1.25e-7)
    buf[196:197] = b"V"
    buf[244:245] = b"s"
    return bytes(buf)


@pytest.mark.parametrize("endian,label", [("<", "LOFIRST"), (">", "HIFIRST")])
def test_instrument_lecroy_trc(tmp_path: Path, endian: str, label: str) -> None:
    conn = InstrumentTraceConnector()
    ctx = _make_ctx(tmp_path, f"lecroy_{label}.trc", _build_lecroy_wavedesc(endian))
    d = next(iter(conn.extract(ctx)))
    assert d.kind == "instrument_trace"
    assert d.level == Level.PARSED
    h = d.fields["header"]
    assert h["comm_order"] == label
    assert h["INSTRUMENT_NAME"] == "WAVERUNNER"
    assert h["WAVE_ARRAY_COUNT"] == 1024
    assert h["VERTICAL_GAIN"] == pytest.approx(0.002, rel=1e-5)
    assert h["VERTICAL_OFFSET"] == pytest.approx(-0.1, rel=1e-5)
    assert h["HORIZ_INTERVAL"] == pytest.approx(2.5e-10, rel=1e-5)
    assert h["HORIZ_OFFSET"] == pytest.approx(-1.25e-7, rel=1e-5)
    assert h["VERTUNIT"] == "V"
    assert h["HORUNIT"] == "s"


def test_instrument_rs_ascii_trc_and_spa(tmp_path: Path) -> None:
    conn = InstrumentTraceConnector()

    rs_trc = "\n".join([
        "Type;FSV30;",
        "Center Freq;2.4e9;",
        "x-Unit;Hz;",
        "y-Unit;dBm;",
        "2.39e9;-82.0",
        "2.40e9;-12.5",
        "2.41e9;-80.0",
        "2.42e9;-84.0",
    ])
    d_rs = next(iter(conn.extract(_make_ctx(tmp_path, "rs_trace.trc", rs_trc.encode("utf-8")))))
    assert d_rs.level == Level.PARSED
    assert d_rs.fields["derived"] is True
    assert d_rs.fields["not_a_solver_result"] is True
    assert d_rs.fields["peak_freq_hz"] == pytest.approx(2.4e9)
    assert d_rs.fields["peak_power"] == pytest.approx(-12.5)
    assert d_rs.fields["noise_floor_median"] == pytest.approx(-81.0)

    spa = "\n".join([
        "CENTER: 5.8 GHz",
        "SPAN: 100 MHz",
        "RBW: 100 kHz",
        "VBW: 30 kHz",
        "REF: 0 dBm",
        "UNIT: dBm",
        "SWEEP: 10 ms",
        "5.75e9 -92.0",
        "5.80e9 -8.2",
        "5.81e9 -90.0",
        "5.85e9 -94.0",
    ])
    d_spa = next(iter(conn.extract(_make_ctx(tmp_path, "capture.spa", spa.encode("utf-8")))))
    assert d_spa.kind == "instrument_trace"
    assert d_spa.level == Level.PARSED
    assert d_spa.fields["header"]["center_hz"] == pytest.approx(5.8e9)
    assert d_spa.fields["header"]["span_hz"] == pytest.approx(100e6)
    assert d_spa.fields["header"]["rbw_hz"] == pytest.approx(100e3)
    assert d_spa.fields["peak_freq_hz"] == pytest.approx(5.8e9)
    assert d_spa.fields["peak_power"] == pytest.approx(-8.2)
    assert d_spa.fields["noise_floor_median"] == pytest.approx(-91.0)
    assert d_spa.fields["derived"] is True
    assert d_spa.fields["not_a_solver_result"] is True


def test_instrument_wfm_and_corrupt(tmp_path: Path) -> None:
    conn = InstrumentTraceConnector()

    d_tek = next(iter(conn.extract(_make_ctx(tmp_path, "tek.wfm", b"\x0f\x0f:WFM#003" + b"\x00" * 64))))
    assert d_tek.kind == "instrument_trace"
    assert d_tek.level == Level.CATALOG
    assert d_tek.fields["header"]["vendor"] == "Tektronix"
    assert d_tek.fields["header"]["signature"] == "WFM#003"

    d_rigol = next(iter(conn.extract(_make_ctx(tmp_path, "rigol.wfm", b"\x01\x00\xff\xfe" + b"\x00" * 64))))
    assert d_rigol.level == Level.CATALOG
    assert d_rigol.fields["header"]["vendor"] == "Rigol"

    d_unk = next(iter(conn.extract(_make_ctx(tmp_path, "unknown.wfm", b"\xde\xad\xbe\xef" + b"\x00" * 32))))
    assert d_unk.level == Level.CATALOG
    assert d_unk.fields["header"]["recognized"] is False

    # Corrupt/invalid cases
    with pytest.raises(ValueError):
        list(conn.extract(_make_ctx(tmp_path, "empty.wfm", b"")))
    with pytest.raises(ValueError):
        list(conn.extract(_make_ctx(tmp_path, "bad.trc", b"\x00\x01\x02\x03not_wavedesc")))
    with pytest.raises(ValueError):
        list(conn.extract(_make_ctx(tmp_path, "bad.spa", b"\x00\x01binary")))
    with pytest.raises(ValueError):
        list(conn.extract(_make_ctx(tmp_path, "bad.isf", b"just ascii without marker")))
