from __future__ import annotations

import math
from pathlib import Path

import pytest

from design_kb.connectors.sparam_file import SParamFileConnector, _complex, _Quality, read_curve
from design_kb.contracts import ExtractContext, FileRecord
from design_kb.readers.sparams_csv import parse_port_column, read_sparams_csv, summarize_sparams_csv
from design_kb.readers.touchstone import parse_option_line, read_touchstone


def _ctx(path: Path, home: Path) -> ExtractContext:
    stat = path.stat()
    record = FileRecord(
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
    return ExtractContext(record, home / "tmp" / "w", home / "derived" / "w", {})


def test_free_order_option_line_and_defaults() -> None:
    assert parse_option_line("#") == {
        "freq_unit": "GHZ",
        "parameter": "S",
        "format": "MA",
        "reference_impedance_comment": "50",
    }
    opt = parse_option_line("# R 75 RI S MHZ")
    assert opt == {
        "freq_unit": "MHZ",
        "parameter": "S",
        "format": "RI",
        "reference_impedance_comment": "75",
    }


def test_touchstone_inline_comments_and_continuation_without_filler(tmp_path: Path) -> None:
    text = (
        "! header comment\n"
        "# GHZ S RI R 50 ! inline option comment\n"
        "1.0  0.1 0.0  0.2 0.0  0.3 0.0 ! row 1\n"
        "     0.2 0.0  0.1 0.0  0.4 0.0 ! row 2 no freq\n"
        "     0.3 0.0  0.4 0.0  0.1 0.0 ! row 3 no freq\n"
        "2.0  0.05 0.0 0.25 0.0 0.35 0.0\n"
        "     0.25 0.0 0.05 0.0 0.45 0.0\n"
        "     0.35 0.0 0.45 0.0 0.05 0.0\n"
    )
    p = tmp_path / "three.s3p"
    p.write_text(text, encoding="utf-8")
    info = read_touchstone(p)
    assert info.n_ports == 3
    assert info.n_points == 2
    assert info.f_min_hz == 1e9 and info.f_max_hz == 2e9
    assert info.offdiagonal_all_zero is False

    curve = read_curve(p)
    assert curve["n_points_file"] == 2
    assert curve["s"]["12"] == [[0.2, 0.0], [0.25, 0.0]]
    assert curve["s"]["23"] == [[0.4, 0.0], [0.45, 0.0]]


def test_touchstone_db_complex_conversion_and_quality(tmp_path: Path) -> None:
    assert _complex(-math.inf, 45.0, "DB") == 0j
    val = _complex(-20.0, 90.0, "DB")
    assert val is not None
    assert val.real == pytest.approx(0.0, abs=1e-12)
    assert val.imag == pytest.approx(0.1, rel=1e-9)

    text = (
        "# GHZ S DB R 50\n"
        "1.0  -20 0  -3 90  -3 0  -20 0\n"
    )
    p = tmp_path / "db_phase.s2p"
    p.write_text(text, encoding="utf-8")
    (asset,) = list(SParamFileConnector().extract(_ctx(p, tmp_path)))
    q = asset.fields["derived"]["quality"]
    # Complex reciprocity distinguishes 90 deg from 0 deg!
    assert "reciprocity_dev_db" in q
    assert "reciprocity_dev_mag_db" not in q
    assert q["reciprocity_dev_db"] > -10.0

    curve = read_curve(p)
    re_21, im_21 = curve["s"]["21"][0]
    mag = 10 ** (-3.0 / 20.0)
    assert re_21 == pytest.approx(0.0, abs=1e-12)
    assert im_21 == pytest.approx(mag, rel=1e-9)


def test_touchstone_v2_lower_and_upper_matrix(tmp_path: Path) -> None:
    ts_lower = """[Version] 2.0
# GHZ S RI R 50
[Number of Ports] 2
[Number of Frequencies] 1
[Matrix Format] Lower
[Network Data]
1.0 0.1 0.0  0.8 0.1  0.2 0.0
[Noise Data]
1.0 1.2 0.1 0.0 50
[End]
"""
    p = tmp_path / "sym.ts"
    p.write_text(ts_lower, encoding="utf-8")
    curve = read_curve(p)
    assert curve["n_points_file"] == 1
    assert curve["s"]["11"] == [[0.1, 0.0]]
    assert curve["s"]["21"] == [[0.8, 0.1]]
    assert curve["s"]["12"] == [[0.8, 0.1]]  # mirrored symmetrically
    assert curve["s"]["22"] == [[0.2, 0.0]]

    (asset,) = list(SParamFileConnector().extract(_ctx(p, tmp_path)))
    assert asset.fields["derived"]["n_noise_rows"] == 1
    assert asset.fields["derived"]["quality"]["reciprocity_dev_db"] == "-inf"


def test_quality_supports_10_ports_and_incomplete_matrix() -> None:
    q = _Quality("RI", "S", None)
    # Incomplete 2x2-like set (missing s22) must not raise KeyError
    q.add(1e9, ["s11", "s12", "s21", "s10_10"], [(0.1, 0.0), (0.2, 0.0), (0.2, 0.0), (0.05, 0.0)])
    assert q.square is False
    res, _method, _omitted = q.result()
    assert "s11_bw_10db" in res
    assert "s10_10_bw_10db" in res


def test_mdif_separates_col_idx_and_val_idx(tmp_path: Path) -> None:
    mdf = """BEGIN ACDATA
# GHZ S RI R 50
% freq S[1,1] S[2,1] S[1,2] S[2,2]
1.0  0.1 0.0  0.8 0.0  0.8 0.0  0.2 0.0
2.0  0.05 0.0 0.9 0.0  0.9 0.0  0.1 0.0
END
"""
    p = tmp_path / "ads.mdf"
    p.write_text(mdf, encoding="utf-8")
    curve = read_curve(p)
    assert curve["n_points_file"] == 2
    assert curve["freq_hz"] == [1e9, 2e9]
    assert curve["s"]["11"] == [[0.1, 0.0], [0.05, 0.0]]
    assert curve["s"]["21"] == [[0.8, 0.0], [0.9, 0.0]]
    assert curve["s"]["12"] == [[0.8, 0.0], [0.9, 0.0]]
    assert curve["s"]["22"] == [[0.2, 0.0], [0.1, 0.0]]


def test_citifile_multi_segment_alignment(tmp_path: Path) -> None:
    citi = """CITIFILE A.01.01
NAME MULTI
VAR FREQ MAG 2
VAR_LIST_BEGIN
1GHZ
2GHZ
VAR_LIST_END
DATA S[1,1] RI
DATA S[2,1] RI
DATA S[1,2] RI
DATA S[2,2] RI
BEGIN
0.1, 0.0
0.2, 0.0
END
BEGIN
0.8, 0.0
0.9, 0.0
END
BEGIN
0.75, 0.0
0.85, 0.0
END
BEGIN
0.15, 0.0
0.25, 0.0
END
"""
    p = tmp_path / "multi.cit"
    p.write_text(citi, encoding="utf-8")
    curve = read_curve(p)
    assert curve["n_points_file"] == 2
    assert curve["freq_hz"] == [1e9, 2e9]
    assert curve["s"]["11"] == [[0.1, 0.0], [0.2, 0.0]]
    assert curve["s"]["21"] == [[0.8, 0.0], [0.9, 0.0]]
    assert curve["s"]["12"] == [[0.75, 0.0], [0.85, 0.0]]
    assert curve["s"]["22"] == [[0.15, 0.0], [0.25, 0.0]]


def test_sparams_csv_bom_unsorted_freq_multiport_and_summary(tmp_path: Path) -> None:
    assert parse_port_column("re_S10_1") == ("re", 10, 1)
    assert parse_port_column("im_S1_10") == ("im", 1, 10)
    assert parse_port_column("re_S101") == ("re", 10, 1)
    assert parse_port_column("re_S110", n_ports_hint=10) == ("re", 1, 10)

    csv_path = tmp_path / "sparams.csv"
    csv_path.write_bytes(
        b"\xef\xbb\xbf"
        b"freq_hz,re_S11,im_S11,re_S21,im_S21\n"
        b"3e9,0.5,0.0,0.7,0.0\n"
        b"1e9,0.1,0.0,0.9,0.0\n"
        b"2e9,0.2,0.0,0.8,0.0\n"
    )
    info = read_sparams_csv(csv_path)
    assert info is not None
    assert info.f_min_hz == 1e9 and info.f_max_hz == 3e9
    assert info.issues  # non-monotonic flagged

    summary = summarize_sparams_csv(csv_path)
    assert summary is not None
    assert summary["s11"]["min_db"] == pytest.approx(-20.0, abs=1e-3)
    assert summary["s11"]["bw_10db"]["low_hz"] == 1e9
    assert summary["s11"]["bw_10db"]["high_hz"] == 2e9
    assert summary["s21"]["max_db"] == pytest.approx(20 * math.log10(0.9), abs=1e-3)
