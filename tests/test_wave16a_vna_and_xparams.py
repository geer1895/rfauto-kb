from __future__ import annotations

import cmath
import json
import math
import re
from pathlib import Path

import pytest

from design_kb.connectors import BUILTIN
from design_kb.connectors.rfauto_point import RfautoPointConnector
from design_kb.connectors.sparam_file import SParamFileConnector
from design_kb.contracts import ExtractContext, FileRecord, Level
from design_kb.readers.sparams_csv import (
    detect_vna_csv_dialect,
    looks_like_sparams,
    read_sparams_csv,
    summarize_sparams_csv,
)
from design_kb.registry import ConnectorRegistry, build_registry
from design_kb.waveform_features import extract_waveform_features, load_multiport_curves
from design_kb.waveforms import load_csv_sparams_curves


def _ctx(path: Path, home: Path) -> ExtractContext:
    stat = path.stat()
    rec = FileRecord(
        path=path,
        rel_path=path.name,
        name=path.name,
        ext=path.suffix.lstrip(".").lower(),
        size=stat.st_size,
        mtime_ns=stat.st_mtime_ns,
        content_sha256="0" * 64,
        root_id="r",
        root_path=path.parent,
    )
    return ExtractContext(rec, home / "tmp", home / "derived", {})


def _write(path: Path, content: str) -> Path:
    path.write_text(content, encoding="utf-8", newline="\n")
    return path


# ---------------------------------------------------------------------------
# 1. Registry ext_patterns + exact priority
# ---------------------------------------------------------------------------


def test_registry_resolves_dynamic_touchstone_extensions_and_skips_step() -> None:
    registry = build_registry(BUILTIN)
    for ext in ("s12p", ".s16p", "s32p", "S100P"):
        conn = registry.resolve(ext)
        assert conn is not None and conn.id == "sparam_file", f"expected sparam_file for {ext}"
        assert [c.id for c in registry.listing(ext)] == ["sparam_file"]
        assert registry.stamp(conn, ext).startswith(conn.version)
        assert registry.stamp(conn, ext, fallback=True).startswith(conn.version)

    for non_match in ("step", "stp", "s12px", "s1p_bak", "sp"):
        conn = registry.resolve(non_match)
        assert conn is None or conn.id != "sparam_file", f"unexpected sparam_file match for {non_match}"


def test_registry_exact_extension_takes_priority_over_pattern() -> None:
    class PatternConn:
        id = "pat_conn"
        version = "1"
        extensions = ()
        ext_patterns = (re.compile(r"^s\d+p$", re.IGNORECASE),)
        optional = ("_nonexistent_opt_pkg_wave16a",)

    class ExactConn:
        id = "exact_conn"
        version = "2"
        extensions = ("s12p",)

    reg = ConnectorRegistry()
    reg.register(PatternConn())  # registered FIRST
    reg.register(ExactConn())    # exact match MUST still win!

    resolved = reg.resolve("s12p")
    assert resolved is not None and resolved.id == "exact_conn"
    assert [c.id for c in reg.listing("s12p")] == ["exact_conn", "pat_conn"]
    assert reg.resolve("s32p") is not None and reg.resolve("s32p").id == "pat_conn"
    # fallback stamp collects optional libs from pattern-matched connector too
    assert reg.stamp(ExactConn(), "s32p", fallback=True) == "2+"


def test_s12p_file_extracts_via_sparam_file_connector(tmp_path: Path) -> None:
    # Minimal 12-port Touchstone 1.0 snippet (24 values/row? Use compact wrapped row with 145 tokens)
    pairs = ["0.1 0.0"] * (12 * 12)
    row = "2.4 " + " ".join(pairs)
    path = _write(tmp_path / "array12.s12p", f"# GHZ S RI R 50\n{row}\n")
    (draft,) = list(SParamFileConnector().extract(_ctx(path, tmp_path / "home")))
    assert draft.kind == "s_param"
    assert draft.level == Level.PARSED
    assert draft.fields["n_ports"] == 12
    assert draft.fields["n_points"] == 1
    assert draft.fields["f_min_hz"] == pytest.approx(2.4e9)


# ---------------------------------------------------------------------------
# 2. Keysight PNA / ENA VNA CSV
# ---------------------------------------------------------------------------

KEYSIGHT_DB_DEG = """!Keysight Technologies,N5227B,MY12345678,A.15.00
!Date: 2026-10-01 10:00:00
!Source: Port 1
BEGIN CH1_DATA
Freq(Hz),S11(DB),S11(DEG),S21(DB),S21(DEG)
2.000000e+09,-8.0,-45.0,-3.5,120.0
2.400000e+09,-20.0,-90.0,-0.8,90.0
2.800000e+09,-9.0,-135.0,-3.0,60.0
END
! trailing line after END must be ignored
9.999999e+09,0.0,0.0,0.0,0.0
"""

KEYSIGHT_REAL_IMAG = """! ENA E5071C Export
BEGIN
Freq(Hz),S11(REAL),S11(IMAG),S21(REAL),S21(IMAG)
1.0e9,0.5,0.0,0.0,0.5
2.0e9,0.1,0.0,0.70710678,-0.70710678
END
"""

KEYSIGHT_MAG_DEG_GHZ = """! PNA Mag/Deg in GHz
BEGIN CH1_DATA
Freq(GHz),S11(MAG),S11(DEG),S21(MAG),S21(DEG)
2.0,0.5,0.0,0.8,-30.0
2.4,0.1,90.0,0.9,-60.0
2.8,0.5,180.0,0.8,-90.0
END
"""


def test_keysight_vna_csv_db_deg_full_pipeline(tmp_path: Path) -> None:
    path = _write(tmp_path / "pna_db_deg.csv", KEYSIGHT_DB_DEG)

    dialect = detect_vna_csv_dialect(path)
    assert dialect is not None
    assert dialect.dialect == "keysight_vna"
    assert dialect.delimiter == ","
    assert dialect.has_begin_end is True
    assert len(dialect.comments) == 3

    assert looks_like_sparams(path) is True
    info = read_sparams_csv(path)
    assert info is not None
    assert info.n_ports == 2
    assert info.n_points == 3  # trailing row after END ignored!
    assert info.f_min_hz == pytest.approx(2.0e9)
    assert info.f_max_hz == pytest.approx(2.8e9)
    assert info.data_format == "DB"
    assert info.freq_unit == "HZ"

    summary = summarize_sparams_csv(path)
    assert summary is not None
    assert summary["s11"]["min_db"] == pytest.approx(-20.0, abs=1e-3)
    assert summary["s11"]["f_at_min_hz"] == pytest.approx(2.4e9)
    assert summary["s21"]["max_db"] == pytest.approx(-0.8, abs=1e-3)

    # RfautoPointConnector
    conn = RfautoPointConnector()
    assert conn.accepts(path) is True
    drafts = conn.extract(_ctx(path, tmp_path / "home"))
    assert len(drafts) == 1
    assert drafts[0].kind == "s_param"
    assert drafts[0].level == Level.PARSED
    assert drafts[0].fields["vna_dialect"] == "keysight_vna"
    assert drafts[0].fields["n_points"] == 3
    assert drafts[0].fields["format"] == "DB"

    # waveforms.load_csv_sparams_curves
    curves = load_csv_sparams_curves(path)
    assert curves["n_ports"] == 2
    assert curves["freqs_hz"] == pytest.approx([2.0e9, 2.4e9, 2.8e9])
    assert curves["s11_db"] == pytest.approx([-8.0, -20.0, -9.0])
    assert curves["s11_phase_rad"] == pytest.approx([math.radians(-45.0), math.radians(-90.0), math.radians(-135.0)])
    assert curves["s21_db"] == pytest.approx([-3.5, -0.8, -3.0])

    # waveform_features.load_multiport_curves
    mp = load_multiport_curves(path)
    assert mp["n_ports"] == 2
    assert mp["freqs_hz"] == pytest.approx([2.0e9, 2.4e9, 2.8e9])
    assert "s11" in mp["s_params_complex"]
    assert "s21" in mp["s_params_complex"]
    assert mp["s_params_db"] == {}
    z11_mid = complex(*mp["s_params_complex"]["s11"][1])
    assert cmath.isclose(z11_mid, 0.1 * cmath.exp(1j * math.radians(-90.0)), abs_tol=1e-9)

    feats = extract_waveform_features(mp["freqs_hz"], mp["s_params_complex"], n_ports=mp["n_ports"])
    assert feats["f_res_ghz"] == pytest.approx(2.4, abs=1e-5)
    assert feats["gd_mean_ns"] is not None


def test_keysight_vna_csv_real_imag_and_mag_deg_ghz(tmp_path: Path) -> None:
    ri_path = _write(tmp_path / "ena_ri.csv", KEYSIGHT_REAL_IMAG)
    info_ri = read_sparams_csv(ri_path)
    assert info_ri is not None and info_ri.data_format == "RI" and info_ri.n_points == 2
    c_ri = load_csv_sparams_curves(ri_path)
    assert c_ri["s11_db"][0] == pytest.approx(20.0 * math.log10(0.5), abs=1e-4)
    assert c_ri["s21_db"][1] == pytest.approx(0.0, abs=1e-4)
    mp_ri = load_multiport_curves(ri_path)
    assert mp_ri["s_params_complex"]["s21"][0] == pytest.approx((0.0, 0.5))

    md_path = _write(tmp_path / "pna_md_ghz.csv", KEYSIGHT_MAG_DEG_GHZ)
    info_md = read_sparams_csv(md_path)
    assert info_md is not None
    assert info_md.freq_unit == "GHZ"
    assert info_md.data_format == "MA"
    assert info_md.f_min_hz == pytest.approx(2.0e9)
    assert info_md.f_max_hz == pytest.approx(2.8e9)
    c_md = load_csv_sparams_curves(md_path)
    assert c_md["freqs_hz"] == pytest.approx([2.0e9, 2.4e9, 2.8e9])
    assert c_md["s11_db"][1] == pytest.approx(-20.0, abs=1e-4)
    assert c_md["s11_phase_rad"][1] == pytest.approx(math.radians(90.0))
    mp_md = load_multiport_curves(md_path)
    z11_mid = complex(*mp_md["s_params_complex"]["s11"][1])
    assert cmath.isclose(z11_mid, 0.1j, abs_tol=1e-9)


# ---------------------------------------------------------------------------
# 3. Rohde & Schwarz ZVA / ZNB semicolon CSV
# ---------------------------------------------------------------------------

RS_RI = """freq[Hz];re:Trc1_S11;im:Trc1_S11;re:Trc1_S21;im:Trc1_S21;
1.0e9;0.5;0.0;0.8;0.0;
2.0e9;0.1;0.0;0.9;-0.1;
3.0e9;0.5;0.0;0.8;0.0;
"""

RS_DB_ANG = """freq[Hz];dB:Trc1_S11;ang:Trc1_S11;dB:Trc1_S21;ang:Trc1_S21
2.0e9;-6.0;0.0;-2.0;-30.0
2.5e9;-18.0;-45.0;-0.5;-60.0
3.0e9;-6.0;-90.0;-2.0;-90.0
"""

RS_BRACKET_GHZ = """freq[GHz];S11[dB];S11[deg];S21[dB];S21[deg]
2.0;-8.0;10.0;-3.0;-20.0
2.4;-22.0;0.0;-0.7;-40.0
2.8;-8.0;-10.0;-3.0;-60.0
"""

RS_PAREN_IN_SEMI = """freq[Hz];dB:Trc1_S(2,1);ang:Trc1_S(2,1)
1.0e9;-1.5;-45.0
2.0e9;-2.5;-90.0
"""


def test_rs_vna_semicolon_csv_full_pipeline(tmp_path: Path) -> None:
    ri_path = _write(tmp_path / "zva_ri.csv", RS_RI)
    dialect = detect_vna_csv_dialect(ri_path)
    assert dialect is not None and dialect.dialect == "rs_vna" and dialect.delimiter == ";"
    assert dialect.headers == ["freq[Hz]", "re:Trc1_S11", "im:Trc1_S11", "re:Trc1_S21", "im:Trc1_S21"]

    info = read_sparams_csv(ri_path)
    assert info is not None
    assert info.n_ports == 2
    assert info.n_points == 3
    assert info.f_min_hz == pytest.approx(1.0e9)
    assert info.f_max_hz == pytest.approx(3.0e9)
    assert info.data_format == "RI"
    assert info.delimiter == ";"

    conn = RfautoPointConnector()
    assert conn.accepts(ri_path) is True
    (draft,) = conn.extract(_ctx(ri_path, tmp_path / "home"))
    assert draft.fields["vna_dialect"] == "rs_vna"
    assert draft.fields["delimiter"] == ";"
    assert draft.fields["n_ports"] == 2

    curves = load_csv_sparams_curves(ri_path)
    assert curves["freqs_hz"] == pytest.approx([1.0e9, 2.0e9, 3.0e9])
    assert curves["s11_db"][1] == pytest.approx(-20.0, abs=1e-4)
    assert curves["s21_db"][1] == pytest.approx(20.0 * math.log10(math.hypot(0.9, -0.1)), abs=1e-4)

    mp = load_multiport_curves(ri_path)
    assert mp["s_params_complex"]["s21"][1] == pytest.approx((0.9, -0.1))

    # dB / ang trace form
    da_path = _write(tmp_path / "znb_db_ang.csv", RS_DB_ANG)
    info_da = read_sparams_csv(da_path)
    assert info_da is not None and info_da.data_format == "DB"
    c_da = load_csv_sparams_curves(da_path)
    assert c_da["s11_db"] == pytest.approx([-6.0, -18.0, -6.0])
    assert c_da["s11_phase_rad"][1] == pytest.approx(math.radians(-45.0))
    mp_da = load_multiport_curves(da_path)
    z11_da = complex(*mp_da["s_params_complex"]["s11"][1])
    assert cmath.isclose(z11_da, (10 ** (-18.0 / 20.0)) * cmath.exp(1j * math.radians(-45.0)), abs_tol=1e-9)

    # freq[GHz];S11[dB];S11[deg]
    br_path = _write(tmp_path / "znb_bracket.csv", RS_BRACKET_GHZ)
    info_br = read_sparams_csv(br_path)
    assert info_br is not None and info_br.freq_unit == "GHZ"
    assert info_br.f_min_hz == pytest.approx(2.0e9)
    assert info_br.f_max_hz == pytest.approx(2.8e9)
    c_br = load_csv_sparams_curves(br_path)
    assert c_br["freqs_hz"] == pytest.approx([2.0e9, 2.4e9, 2.8e9])
    assert c_br["s11_db"][1] == pytest.approx(-22.0)

    # Comma inside S(2,1) must not confuse delimiter auto-detection
    sp_path = _write(tmp_path / "zva_s21_paren.csv", RS_PAREN_IN_SEMI)
    d_sp = detect_vna_csv_dialect(sp_path)
    assert d_sp is not None and d_sp.delimiter == ";"
    c_sp = load_csv_sparams_curves(sp_path)
    assert c_sp["s21_db"] == pytest.approx([-1.5, -2.5])


# ---------------------------------------------------------------------------
# 4. Keysight X-Parameters (.xnp) and P2D (.p2d)
# ---------------------------------------------------------------------------

XNP_SAMPLE = """! Keysight X-Parameters exported from PNA-X
! Device: GaN PA 2.4GHz
REM Measured at 25C
VAR F_fund(real) = 2.4GHz
VAR Vdc1(real) = 28.0
VAR Vdc2(real) = -2.8
VAR Idd(real) = 0.25
VAR Nharm(int) = 3
VAR Nports(int) = 2
BEGIN XPARAMS
# GHZ S RI R 50
% freq(real) X_S(1,1,1,1) X_S(2,1,1,1) X_S(2,3,1,1)
2.0 0.45 0.10 -0.20 0.30 0.01 -0.02
2.4 0.35 0.08 -0.15 0.40 0.02 -0.01
2.8 0.42 0.12 -0.18 0.32 0.01 0.01
END
"""

P2D_SAMPLE = """! P2D Nonlinear RF Dataset
! DUT: X-Band LNA
VAR Vds = 3.3
VAR Ids = 0.045
VAR Fundamental = 10.0GHz
BEGIN P2D
# GHZ S MA R 50
% freq(real) pin(real) s11(complex) s21(complex)
8.0 -20.0 0.2 10 3.0 -40
10.0 -15.0 0.15 5 2.8 -50
12.0 -10.0 0.18 8 2.5 -60
END
"""


def test_xnp_and_p2d_ascii_parsing_and_registry(tmp_path: Path) -> None:
    registry = build_registry(BUILTIN)
    assert registry.resolve("xnp") is not None and registry.resolve("xnp").id == "sparam_file"
    assert registry.resolve("p2d") is not None and registry.resolve("p2d").id == "sparam_file"

    xnp_path = _write(tmp_path / "gan_pa.xnp", XNP_SAMPLE)
    (xnp,) = list(SParamFileConnector().extract(_ctx(xnp_path, tmp_path / "home")))
    json.dumps(xnp.fields, allow_nan=False)
    assert xnp.kind == "nonlinear_rf"
    assert xnp.level == Level.PARSED
    assert xnp.method == "deterministic"
    assert xnp.fields["file_format"] == "xparams"
    assert xnp.fields["n_ports"] == 2
    assert xnp.fields["n_harmonics"] == 3
    assert xnp.fields["fundamental_hz"] == pytest.approx(2.4e9)
    assert xnp.fields["bias"] == {"Vdc1": 28.0, "Vdc2": -2.8, "Idd": 0.25}
    assert xnp.fields["f_min_hz"] == pytest.approx(2.0e9)
    assert xnp.fields["f_max_hz"] == pytest.approx(2.8e9)
    assert xnp.fields["n_points"] == 3
    assert len(xnp.fields["blocks"]) == 1
    assert xnp.fields["blocks"][0]["kind"] == "XPARAMS"
    assert "Measured at 25C" in xnp.fields["comments"]

    p2d_path = _write(tmp_path / "lna.p2d", P2D_SAMPLE)
    (p2d,) = list(SParamFileConnector().extract(_ctx(p2d_path, tmp_path / "home")))
    json.dumps(p2d.fields, allow_nan=False)
    assert p2d.kind == "nonlinear_rf"
    assert p2d.level == Level.PARSED
    assert p2d.method == "deterministic"
    assert p2d.fields["file_format"] == "p2d"
    assert p2d.fields["n_ports"] == 2
    assert p2d.fields["fundamental_hz"] == pytest.approx(10.0e9)
    assert p2d.fields["bias"] == {"Vds": 3.3, "Ids": 0.045}
    assert p2d.fields["f_min_hz"] == pytest.approx(8.0e9)
    assert p2d.fields["f_max_hz"] == pytest.approx(12.0e9)
    assert p2d.fields["n_points"] == 3
    assert p2d.fields["blocks"][0]["kind"] == "P2D"


def test_xnp_and_p2d_binary_and_corrupt_handling(tmp_path: Path) -> None:
    conn = SParamFileConnector()

    # Corrupt binary garbage raises ValueError
    bin_path = tmp_path / "corrupt.xnp"
    bin_path.write_bytes(b"\x01\x02\x00\xff\xfe\x00junkbinarydata")
    with pytest.raises(ValueError, match="binary or corrupt"):
        list(conn.extract(_ctx(bin_path, tmp_path / "home")))

    # Unrecognised corrupt ASCII raises ValueError
    bad_ascii = _write(tmp_path / "bad.p2d", "not a real p2d file\n{{{corrupt}}}\n")
    with pytest.raises(ValueError, match="not a recognised"):
        list(conn.extract(_ctx(bad_ascii, tmp_path / "home")))

    # Unclosed BEGIN with no data raises ValueError
    unclosed = _write(tmp_path / "unclosed.xnp", "BEGIN XPARAMS\nnot_numbers_here\n")
    with pytest.raises(ValueError, match="corrupt"):
        list(conn.extract(_ctx(unclosed, tmp_path / "home")))

    # Valid binary container (HDF5 magic) gracefully falls back to Level.CATALOG
    h5_xnp = tmp_path / "packed.xnp"
    h5_xnp.write_bytes(b"\x89HDF\r\n\x1a\n" + b"\x00" * 32)
    (cat,) = list(conn.extract(_ctx(h5_xnp, tmp_path / "home")))
    assert cat.level == Level.CATALOG
    assert cat.kind == "file"
    assert "binary container" in cat.fields["note"]
