from __future__ import annotations

from pathlib import Path

import pytest

from design_kb.connectors.cad import CadConnector, _decode_step_string
from design_kb.connectors.sparam_file import SParamFileConnector, read_curve
from design_kb.contracts import ExtractContext, FileRecord, Level
from design_kb.readers.sparams_csv import (
    detect_vna_csv_dialect,
    is_sparams_header,
    parse_freq_column,
    parse_vna_column,
    read_sparams_csv,
    summarize_sparams_csv,
)
from design_kb.readers.touchstone import (
    info_from_parsed,
    matrix_order,
    parse_touchstone_stream,
    read_touchstone,
)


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
    return ExtractContext(rec, home / "tmp" / "w", home / "derived" / "w", {})


# ---------------------------------------------------------------------------
# 1. STEP dialects & binary catalog parse_depth
# ---------------------------------------------------------------------------


def test_step_decode_escapes() -> None:
    # \X2\...\X0\ UTF-16BE ("中文")
    assert _decode_step_string(r"\X2\4E2D6587\X0\ Filter") == "中文 Filter"
    # \X4\...\X0\ UTF-32BE (U+1F600 grinning face)
    assert _decode_step_string("Tag \\X4\\0001F600\\X0\\") == "Tag \U0001f600"
    # \X\.. Latin-1 (0xC4 = 'Ä', 0xDF = 'ß')
    assert _decode_step_string(r"Geh\X\E4use") == "Gehäuse"
    # Doubled single quotes
    assert _decode_step_string("Bob''s ''bracket''") == "Bob's 'bracket'"
    # Invalid odd-length \X2\ kept verbatim rather than crashing
    assert _decode_step_string("\\X2\\123\\X0\\") == "\\X2\\123\\X0\\"


def test_step_unprefixed_si_unit_and_multiline_entities(tmp_path: Path) -> None:
    step = """ISO-10303-21;
HEADER;
FILE_DESCRIPTION(
  ('\\X2\\5C04989181544F53\\X0\\'),
  '2;1'
);
FILE_NAME(
  'housing\\X\\5F1.step',
  '2026-12-01T00:00:00',
  ('Author'),
  ('Org'),
  '',
  '',
  ''
);
FILE_SCHEMA(('AP242_MANAGED_MODEL_BASED_3D_ENGINEERING_MIM_LF'));
ENDSEC;
DATA;
#1 = (
  LENGTH_UNIT()
  NAMED_UNIT(*)
  SI_UNIT(
    $,
    .METRE.
  )
);
#2 = PRODUCT(
  '\\X2\\6CE25BFC\\X0\\ Body',
  'WG-''01''',
  '\\X2\\94DD540891D1\\X0\\'
);
#3 = PRODUCT(
  'Lid',
  'WG-02',
  ''
);
#4 = NEXT_ASSEMBLY_USAGE_OCCURRENCE(
  'u''1''',
  '\\X2\\4E0A76D6\\X0\\',
  '',
  #2,
  #3,
  .F.
);
#5 = CARTESIAN_POINT(
  '',
  (
    0.0,
    0.0,
    0.0
  )
);
#6 = CARTESIAN_POINT(
  '',
  (
    0.05,
    0.02,
    0.01
  )
);
ENDSEC;
END-ISO-10303-21;
"""
    p = tmp_path / "waveguide.step"
    p.write_text(step, encoding="utf-8")
    drafts = list(CadConnector().extract(_ctx(p, tmp_path)))
    cad = drafts[0]
    assert cad.level == Level.PARSED
    assert cad.fields["parse_depth"] == "parsed"
    assert cad.fields["length_unit"] == "m"
    assert cad.fields["description"] == "射频腔体"
    assert cad.fields["name"] == "housing_1.step"
    assert cad.fields["products"] == [
        {"name": "波导 Body", "id": "WG-'01'"},
        {"name": "Lid", "id": "WG-02"},
    ]
    assert cad.fields["assembly_links"] == [{"name": "上盖", "parent": "#2", "child": "#3"}]
    assert cad.fields["n_points"] == 2
    assert cad.fields["derived"]["unit"] == "m"
    assert cad.fields["derived"]["size"] == [0.05, 0.02, 0.01]
    parts = [d for d in drafts if d.kind == "part"]
    assert parts[0].fields["description"] == "铝合金"


def test_step_imperial_conversion_based_unit_overrides_si_unit(tmp_path: Path) -> None:
    step = """ISO-10303-21;
HEADER;
FILE_DESCRIPTION(('Imperial bracket'),'2;1');
FILE_NAME('bracket.stp','2026-12-01T00:00:00',(''),(''),'','','');
FILE_SCHEMA(('AUTOMOTIVE_DESIGN'));
ENDSEC;
DATA;
#1 = (CONVERSION_BASED_UNIT('DEGREE', #2) NAMED_UNIT(#3) PLANE_ANGLE_UNIT());
#4 = (LENGTH_UNIT() NAMED_UNIT(*) SI_UNIT(.MILLI., .METRE.));
#5 = (
  CONVERSION_BASED_UNIT('INCH', #6)
  LENGTH_UNIT()
  NAMED_UNIT(#7)
);
#8 = PRODUCT('Bracket','BRK-1','');
ENDSEC;
END-ISO-10303-21;
"""
    p = tmp_path / "bracket.stp"
    p.write_text(step, encoding="utf-8")
    drafts = list(CadConnector().extract(_ctx(p, tmp_path)))
    cad = drafts[0]
    assert cad.fields["length_unit"] == "inch"
    assert cad.fields["parse_depth"] == "parsed"

    # Also check FOOT, MIL, MICROMETER
    for unit_name, expected in (("FOOT", "ft"), ("MIL", "mil"), ("MICROMETER", "micron")):
        text = step.replace("'INCH'", f"'{unit_name}'")
        q = tmp_path / f"u_{expected}.step"
        q.write_text(text, encoding="utf-8")
        draft = list(CadConnector().extract(_ctx(q, tmp_path)))[0]
        assert draft.fields["length_unit"] == expected


def test_binary_cad_catalog_only_parse_depth(tmp_path: Path) -> None:
    for ext in ("dwg", "sab", "x_b"):
        p = tmp_path / f"model.{ext}"
        p.write_bytes(b"\x00\x01\x02\x03" * 16)
        (draft,) = list(CadConnector().extract(_ctx(p, tmp_path)))
        assert draft.level == Level.CATALOG
        assert draft.fields["parse_depth"] == "catalog_only"


# ---------------------------------------------------------------------------
# 2. Touchstone 2.0 dialects & wrapped multi-port files
# ---------------------------------------------------------------------------


def test_touchstone_matrix_order_two_port() -> None:
    assert matrix_order(2, "Full") == [(0, 0), (1, 0), (0, 1), (1, 1)]
    assert matrix_order(2, "Full", "21_12") == [(0, 0), (1, 0), (0, 1), (1, 1)]
    assert matrix_order(2, "Full", "12_21") == [(0, 0), (0, 1), (1, 0), (1, 1)]


def test_touchstone_two_port_data_order_12_21_vs_21_12_no_swap(tmp_path: Path) -> None:
    def _make_ts(order: str) -> str:
        return (
            "[Version] 2.0\r\n"
            "! asymmetric 2-port amplifier\r\n"
            "# GHZ\tS\tDB\tR 50 ! inline comment\r\n"
            "[Number of Ports] 2\r\n"
            f"[Two-Port Data Order] {order}\r\n"
            "[Mixed-Mode Order] D1,2 D3,4 C1,2 C3,4\r\n"
            "[Reference]\r\n"
            "50\t75\r\n"
            "[Number of Frequencies] 2\r\n"
            "[Network Data]\r\n"
            "1.0\t-15 0\t-25 10\t-3 20\t-12 0 ! point 1\r\n"
            "2.0\t-18 0\t-28 15\t-4 25\t-14 0 ! point 2\r\n"
            "[Noise Data]\r\n"
            "1.0\t1.5\t0.2\t10\t0.4\r\n"
            "[End]\r\n"
        )

    p12 = tmp_path / "amp_12_21.ts"
    p12.write_bytes(b"\xef\xbb\xbf" + _make_ts("12_21").encode("utf-8"))
    p21 = tmp_path / "amp_21_12.ts"
    p21.write_bytes(b"\xef\xbb\xbf" + _make_ts("21_12").encode("utf-8"))

    # TouchstoneInfo metadata propagation
    parsed12 = parse_touchstone_stream(p12.read_text(encoding="utf-8-sig"))
    info12 = info_from_parsed(parsed12, name=p12.name)
    fields12 = info12.to_fields()
    assert fields12["two_port_data_order"] == "12_21"
    assert fields12["mixed_mode_order"] == "D1,2 D3,4 C1,2 C3,4"
    assert fields12["port_reference_ohms"] == [50.0, 75.0]

    # SParamFileConnector.extract()
    (d12,) = list(SParamFileConnector().extract(_ctx(p12, tmp_path)))
    (d21,) = list(SParamFileConnector().extract(_ctx(p21, tmp_path)))

    assert d12.fields["two_port_data_order"] == "12_21"
    assert d12.fields["mixed_mode_order"] == "D1,2 D3,4 C1,2 C3,4"
    assert d12.fields["port_reference_ohms"] == [50.0, 75.0]
    assert d12.fields["reference_impedances"] == [50.0, 75.0]
    assert d12.fields["derived"]["n_noise_rows"] == 1

    # With 12_21: second pair (-25) is S12, third pair (-3) is S21
    assert d12.fields["derived"]["s12"]["max_db"] == pytest.approx(-25.0)
    assert d12.fields["derived"]["s21"]["max_db"] == pytest.approx(-3.0)
    # With 21_12: second pair (-25) is S21, third pair (-3) is S12
    assert d21.fields["derived"]["s21"]["max_db"] == pytest.approx(-25.0)
    assert d21.fields["derived"]["s12"]["max_db"] == pytest.approx(-3.0)

    # read_curve() must agree with extract()
    c12 = read_curve(p12)
    c21 = read_curve(p21)
    assert c12["n_points_file"] == 2
    s12_mag_12 = abs(complex(*c12["s"]["12"][0]))
    s21_mag_12 = abs(complex(*c12["s"]["21"][0]))
    assert s12_mag_12 == pytest.approx(10 ** (-25.0 / 20.0), rel=1e-6)
    assert s21_mag_12 == pytest.approx(10 ** (-3.0 / 20.0), rel=1e-6)
    s12_mag_21 = abs(complex(*c21["s"]["12"][0]))
    s21_mag_21 = abs(complex(*c21["s"]["21"][0]))
    assert s12_mag_21 == pytest.approx(10 ** (-3.0 / 20.0), rel=1e-6)
    assert s21_mag_21 == pytest.approx(10 ** (-25.0 / 20.0), rel=1e-6)


def test_touchstone_v1_fields_omit_optional_v2_keys(tmp_path: Path) -> None:
    p = tmp_path / "plain.s2p"
    p.write_text("# GHZ S RI R 50\n1.0 0.1 0 0.8 0 0.8 0 0.2 0\n", encoding="utf-8")
    fields = read_touchstone(p).to_fields()
    assert "two_port_data_order" not in fields
    assert "mixed_mode_order" not in fields
    assert "port_reference_ohms" not in fields


def _wrapped_touchstone_body(n_ports: int, freqs: list[float], *, per_line: int = 4) -> str:
    """Build standard Touchstone 4-pairs-per-line wrapped body (no filler frequencies)."""
    lines: list[str] = []
    for f_idx, freq in enumerate(freqs):
        for r in range(n_ports):
            row_pairs = []
            for c in range(n_ports):
                val = 0.01 * (r + 1) + 0.001 * (c + 1) + 0.1 * f_idx
                row_pairs.append((round(val, 6), round(0.005 * (c + 1), 6)))
            for start in range(0, n_ports, per_line):
                chunk = row_pairs[start : start + per_line]
                prefix = f"{freq}\t" if (r == 0 and start == 0) else "\t"
                tokens = " ".join(f"{re_v} {im_v}" for re_v, im_v in chunk)
                lines.append(f"{prefix}{tokens} ! r{r + 1}")
    return "\r\n".join(lines) + "\r\n"


@pytest.mark.parametrize("n_ports", [5, 6, 12])
def test_touchstone_wrapped_multiport_v1_and_v2(tmp_path: Path, n_ports: int) -> None:
    freqs = [1.0, 2.0]
    body = _wrapped_touchstone_body(n_ports, freqs)

    # Touchstone 1.0 with BOM + CRLF + tabs + inline comments
    p1 = tmp_path / f"dut.s{n_ports}p"
    p1.write_bytes(b"\xef\xbb\xbf" + f"! {n_ports}-port\r\n# GHZ S RI R 50\r\n{body}".encode())
    info1 = read_touchstone(p1)
    assert info1.n_ports == n_ports
    assert info1.n_points == 2
    assert info1.offdiagonal_all_zero is False
    c1 = read_curve(p1)
    assert c1["n_points_file"] == 2
    assert len(c1["s"]) == n_ports * n_ports
    last_key = f"{n_ports}_{n_ports}" if n_ports >= 10 else f"{n_ports}{n_ports}"
    expected_last = round(0.01 * n_ports + 0.001 * n_ports, 6)
    assert c1["s"][last_key][0][0] == pytest.approx(expected_last)

    # Touchstone 2.0
    p2 = tmp_path / f"dut_{n_ports}.ts"
    v2_text = (
        "[Version] 2.0\r\n"
        "# GHZ S RI R 50\r\n"
        f"[Number of Ports] {n_ports}\r\n"
        "[Number of Frequencies] 2\r\n"
        "[Matrix Format] Full\r\n"
        "[Network Data]\r\n"
        f"{body}"
        "[End]\r\n"
    )
    p2.write_bytes(b"\xef\xbb\xbf" + v2_text.encode("utf-8"))
    (draft2,) = list(SParamFileConnector().extract(_ctx(p2, tmp_path)))
    assert draft2.fields["n_ports"] == n_ports
    assert draft2.fields["n_points_recorded"] == 2
    c2 = read_curve(p2)
    assert c2["n_points_file"] == 2
    assert c2["s"][last_key][0][0] == pytest.approx(expected_last)


# ---------------------------------------------------------------------------
# 3. VNA CSV encodings, European decimal commas, and header variants
# ---------------------------------------------------------------------------


def test_vna_csv_utf16_le_be_and_latin1_encodings(tmp_path: Path) -> None:
    content = (
        "! VNA Export\n"
        "Freq(MHz),S11(DB),S11(DEG)\n"
        "1000.0,-10.0,0.0\n"
        "2400.0,-22.5,-90.0\n"
        "3000.0,-8.0,-180.0\n"
    )
    for label, enc in (("le", "utf-16-le"), ("be", "utf-16-be")):
        bom = b"\xff\xfe" if label == "le" else b"\xfe\xff"
        p = tmp_path / f"utf16_{label}.csv"
        p.write_bytes(bom + content.encode(enc))
        info = read_sparams_csv(p)
        assert info is not None
        assert info.n_ports == 1
        assert info.n_points == 3
        assert info.f_min_hz == pytest.approx(1e9)
        assert info.f_max_hz == pytest.approx(3e9)
        summary = summarize_sparams_csv(p)
        assert summary is not None and summary["s11"]["min_db"] == pytest.approx(-22.5)

    # Latin-1 fallback (contains raw 0xB0 degree sign & umlaut 0xE4)
    p_lat = tmp_path / "latin1.csv"
    raw_lat = "! Gerät phase in °\nFreq(MHz);S11[dB];S11[deg]\n2400,0;-18,45;-90,0\n".encode("latin-1")
    p_lat.write_bytes(raw_lat)
    info_lat = read_sparams_csv(p_lat)
    assert info_lat is not None
    assert info_lat.delimiter == ";"
    assert info_lat.n_points == 1
    assert info_lat.f_min_hz == pytest.approx(2.4e9)
    assert "Gerät" in info_lat.comments[0]


def test_vna_csv_european_decimal_comma_only_for_semicolon(tmp_path: Path) -> None:
    eu_csv = (
        "freq[Hz];S11[dB];S11[deg];S21[dB];S21[deg]\n"
        "2,000000E+09;-8,50;-45,25;-2,10;30,0\n"
        "2,400000E+09;-18,45;-90,00;-0,75;15,5\n"
        "2,800000E+09;-9,20;-135,75;-1,90;0,0\n"
    )
    p_eu = tmp_path / "eu.csv"
    p_eu.write_text(eu_csv, encoding="utf-8")
    dialect = detect_vna_csv_dialect(p_eu)
    assert dialect is not None and dialect.delimiter == ";"
    info = read_sparams_csv(p_eu)
    assert info is not None
    assert info.n_ports == 2
    assert info.n_points == 3
    assert info.f_min_hz == pytest.approx(2.0e9)
    assert info.f_max_hz == pytest.approx(2.8e9)
    summary = summarize_sparams_csv(p_eu)
    assert summary is not None
    assert summary["s11"]["min_db"] == pytest.approx(-18.45, abs=1e-4)
    assert summary["s11"]["f_at_min_hz"] == pytest.approx(2.4e9)
    assert summary["s21"]["max_db"] == pytest.approx(-0.75, abs=1e-4)

    # Comma-delimited file must NOT treat commas as decimal points
    us_csv = "Freq(Hz),S11(DB),S11(DEG)\n2.4e9,-18.45,-90.0\n"
    p_us = tmp_path / "us.csv"
    p_us.write_text(us_csv, encoding="utf-8")
    info_us = read_sparams_csv(p_us)
    assert info_us is not None and info_us.delimiter == ","
    assert info_us.f_min_hz == pytest.approx(2.4e9)


def test_vna_csv_anritsu_fieldfox_nanovna_headers(tmp_path: Path) -> None:
    assert parse_freq_column("Freq(MHz)") == ("MHZ", 1e6)
    assert parse_freq_column("Frequency (Hz)") == ("HZ", 1.0)
    assert parse_vna_column("S11 Log Mag(dB)") == ("db", 1, 1)
    assert parse_vna_column("S11 Phase(deg)") == ("ang_deg", 1, 1)
    assert parse_vna_column("S11 Real") == ("re", 1, 1)
    assert parse_vna_column("S11 Imag") == ("im", 1, 1)
    assert parse_vna_column("S21(dB)") == ("db", 2, 1)
    assert parse_vna_column("CH1_S11_DB") == ("db", 1, 1)

    # Plain table suffix format must remain excluded
    assert is_sparams_header(["f_ghz", "s11_db"]) is False
    assert is_sparams_header(["freq_hz", "s11_db"]) is False

    # Full CSV parse with FieldFox / Anritsu style headers
    ff = (
        "! FieldFox Export\n"
        "Frequency (Hz),S11 Log Mag(dB),S11 Phase(deg),S21(dB)\n"
        "2.0e9,-9.5,-30.0,-2.0\n"
        "2.4e9,-21.0,-85.0,-0.6\n"
    )
    p_ff = tmp_path / "fieldfox.csv"
    p_ff.write_text(ff, encoding="utf-8")
    info_ff = read_sparams_csv(p_ff)
    assert info_ff is not None and info_ff.n_ports == 2 and info_ff.data_format == "DB"
    sum_ff = summarize_sparams_csv(p_ff)
    assert sum_ff is not None
    assert sum_ff["s11"]["min_db"] == pytest.approx(-21.0)
    assert sum_ff["s21"]["max_db"] == pytest.approx(-0.6)

    # Channel-prefixed header + Real/Imag NanoVNA style
    nv = (
        "Freq(MHz),S11 Real,S11 Imag,CH1_S11_DB\n"
        "1000.0,0.5,0.0,-6.02\n"
        "2400.0,0.1,0.0,-20.0\n"
    )
    p_nv = tmp_path / "nanovna.csv"
    p_nv.write_text(nv, encoding="utf-8")
    info_nv = read_sparams_csv(p_nv)
    assert info_nv is not None and info_nv.n_ports == 1 and info_nv.freq_unit == "MHZ"
    assert info_nv.f_max_hz == pytest.approx(2.4e9)
