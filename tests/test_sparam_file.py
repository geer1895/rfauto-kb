from __future__ import annotations

import json
from pathlib import Path

import pytest

from design_kb.connectors import sparam_file
from design_kb.connectors.sparam_file import SParamFileConnector
from design_kb.contracts import ExtractContext, FileRecord, Level
from design_kb.readers.sparams_csv import SParamsCsvInfo

DERIVED = "extrema of the recorded magnitudes, no interpolation"

# A two-port line lists S11, S21, S12, S22. S21 and S12 differ, so a mix-up would show.
TWO_PORT_DB = [
    "! Wilkinson divider 2.4 GHz 功分器",
    "! measured 2026-11-26",
    "# GHZ S DB R 50",
    "1.0  -10 0   -3.01 10   -30 20   -20 0",
    "1.2  -23.5 0  -2.5 12    -31 20   -18 0",
    "1.4  -15 0   -4.0 8     -25 20   -22 0",
]
# Three or more ports run along the matrix rows, one row to a line.
THREE_PORT_DB = [
    "# GHZ S DB R 50",
    "1.0  -10 0  -20 0  -30 0",
    "0    -20 0  -12 0  -25 0",
    "0    -30 0  -25 0  -11 0",
    "2.0   -9 0  -22 0  -28 0",
    "0    -22 0  -10 0  -24 0",
    "0    -28 0  -24 0  -13 0",
]
REAL_IMAGINARY = ["# Hz S RI R 50", "2e9  0.1 0   1 0   0.01 0   0.1 0", "3e9  0.05 0  2 0   0.02 0   0.2 0"]
MAGNITUDE_ANGLE = ["# Hz S MA R 50", "1e9  0.5 0   0.707 0   0.1 0   0.5 0", "2e9  0.1 0   0.5 0   0.05 0   0.2 0"]

TOUCHSTONE_TWO = """[Version] 2.0
! a 2.0 file
# Hz S DB R 50
[Number of Ports] 2
[Number of Frequencies] 2
[Network Data]
1e9 0 0 0 0 0 0 0 0
2e9 0 0 0 0 0 0 0 0
[Noise Data]
1e9 1 0 0 0 0
[End]
"""

CITIFILE = """CITIFILE A.01.01
NAME DATA
VAR FREQ MAG 3
DATA S[1,1] RI
DATA S[2,1] RI
DATA S[1,2] RI
DATA S[2,2] RI
CONSTANT TIME 1999 02 26 17 33 53
BEGIN
-0.2, -0.1
0.1, 0.2
0.3, 0.4
END
"""

MDIF = """! Single parameter MDIF
VAR Vg = -1
BEGIN ACDATA
# GHz S DB R 50
%F n11x n11y n21x n21y n12x n12y n22x n22y
10 -15 45 -8 25 -20 -12 -15 10
20 -16 25 -9 30 -20 -12 -15 20
END
BEGIN NDATA
# GHz S MA R 50
%F nfmin n11x n11y rn
10 2.5 0.7 -5 190
END
VAR Vg = 0
BEGIN ACDATA
# GHz S DB R 50
%F n11x n11y n21x n21y n12x n12y n22x n22y
10 -10 45 -8 25 -20 -12 -15 10
END
"""


def context(path: Path, home: Path, **settings) -> ExtractContext:
    stat = path.stat()
    record = FileRecord(
        path=path, rel_path=path.name, name=path.name, ext=path.suffix.lstrip("."), size=stat.st_size,
        mtime_ns=stat.st_mtime_ns, content_sha256="0" * 64, root_id="r", root_path=path.parent,
    )
    return ExtractContext(record, home / "tmp" / "w", home / "derived" / "w", settings)


def read(path: Path, home: Path, **settings) -> list:
    return list(SParamFileConnector().extract(context(path, home, **settings)))


def written(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def test_a_touchstone_file_keeps_the_shared_fields_and_adds_its_own(tmp_path: Path) -> None:
    (dut,) = read(written(tmp_path / "amp.s2p", "\n".join(TWO_PORT_DB) + "\n"), tmp_path)
    fields = dut.fields
    json.dumps(fields, allow_nan=False)  # strict JSON: every value can be stored

    assert dut.kind == "s_param" and dut.locator == "root" and dut.title == "amp.s2p"
    assert dut.level == Level.PARSED and dut.method == "deterministic"
    # The sweep as the shared reader reports it.
    assert (fields["n_ports"], fields["n_points"], fields["freq_unit"], fields["format"]) == (2, 3, "GHZ", "DB")
    assert fields["reference_impedance_comment"] == "50" and fields["parameter"] == "S"
    assert fields["f_min_hz"] == 1e9 and fields["f_max_hz"] == pytest.approx(1.4e9)
    assert fields["file_format"] == "touchstone" and fields["version_2"] is False
    # What the reader leaves out: the file's own description and the axis in the unit it uses.
    assert fields["comments"] == ["Wilkinson divider 2.4 GHz 功分器", "measured 2026-11-26"]
    assert fields["freq_range_recorded"] == {"min": 1.0, "max": 1.4, "unit": "GHZ"}
    assert "Wilkinson divider" in dut.text

    # The extremes of what was recorded, with the frequency each sits at, and the sentence saying so.
    rest = {key: value for key, value in fields["derived"].items() if not key.startswith("quality")}
    assert rest == {
        "has_noise_data": False, "noise_rows": 0,
        "s11": {"min_db": -23.5, "f_at_min_hz": 1.2e9}, "s22": {"min_db": -22.0, "f_at_min_hz": 1.4e9},
        "s21": {"max_db": -2.5, "f_at_max_hz": 1.2e9}, "s12": {"max_db": -25.0, "f_at_max_hz": 1.4e9},
    }
    # The quality of the sweep, computed from the recorded pairs: Touchstone DB records dB + angle (deg).
    q = fields["derived"]["quality"]
    assert q["s11_bw_10db"] == {"low_hz": 1.0e9, "high_hz": 1.4e9, "span_hz": round(1.4e9 - 1.0e9, 6)}
    assert q["s22_bw_10db"] == {"low_hz": 1.0e9, "high_hz": 1.4e9, "span_hz": round(1.4e9 - 1.0e9, 6)}
    assert "reciprocity_dev_db" in q and q["reciprocity_at_hz"] == 1.2e9
    assert "reciprocity_dev_mag_db" not in q
    if sparam_file._numpy() is not None:
        assert q["max_singular_value"] == pytest.approx(0.781399, abs=1e-5)
        assert q["max_sv_at_hz"] == 1.0e9
    assert "20*log10(|Sij - Sji|)" in fields["derived"]["quality_method"]
    assert fields["derived_method"] == DERIVED and fields["derived_db_from"] == "the dB column as written"
    assert dut.evidence["derived"] == DERIVED


def test_pairs_are_named_as_the_format_lists_them(tmp_path: Path) -> None:
    (tee,) = read(written(tmp_path / "tee.s3p", "\n".join(THREE_PORT_DB) + "\n"), tmp_path)

    assert (tee.fields["n_ports"], tee.fields["n_points"], tee.fields["columns"]) == (3, 2, 7)
    assert tee.fields["derived"]["s11"] == {"min_db": -10.0, "f_at_min_hz": 1e9}
    assert tee.fields["derived"]["s12"] == {"max_db": -20.0, "f_at_max_hz": 1e9}  # row 1: S11 S12 S13
    assert tee.fields["derived"]["s13"] == {"max_db": -28.0, "f_at_max_hz": 2e9}
    assert tee.fields["derived"]["s22"] == {"min_db": -12.0, "f_at_min_hz": 1e9}
    assert tee.fields["derived"]["s33"] == {"min_db": -13.0, "f_at_min_hz": 2e9}
    assert sorted(tee.fields["derived"]) == sorted(["has_noise_data", "noise_rows", "s11", "s12", "s13", "s21",
                                                    "s22", "s23", "s31", "s32", "s33", "quality",
                                                    "quality_method"])
    q = tee.fields["derived"]["quality"]
    assert q["s11_bw_10db"] == {"low_hz": 1e9, "high_hz": 1e9, "span_hz": 0.0}
    assert q["s22_bw_10db"] == {"low_hz": 1e9, "high_hz": 2e9, "span_hz": 1e9}
    assert q["s33_bw_10db"] == {"low_hz": 1e9, "high_hz": 2e9, "span_hz": 1e9}
    assert q["reciprocity_dev_db"] == "-inf" and q["reciprocity_at_hz"] == 1e9
    if sparam_file._numpy() is not None:
        assert "max_singular_value" in q and q["max_singular_value"] < 1.0

    (one,) = read(written(tmp_path / "dut.s1p", "# GHZ S DB R 50\n1.0 -5 0\n2.0 -7 0\n"), tmp_path)
    assert one.fields["derived"]["s11"] == {"min_db": -7.0, "f_at_min_hz": 2e9} and "s12" not in one.fields["derived"]
    one_q = one.fields["derived"].get("quality", {})
    assert "s11_bw_10db" not in one_q  # neither point reaches -10 dB
    if sparam_file._numpy() is not None:
        assert one_q["max_singular_value"] == pytest.approx(10 ** (-5.0 / 20.0), abs=1e-5)


def test_magnitudes_are_converted_to_db_and_say_how(tmp_path: Path) -> None:
    (ri,) = read(written(tmp_path / "dut.s2p", "\n".join(REAL_IMAGINARY) + "\n"), tmp_path)
    assert ri.fields["format"] == "RI" and ri.fields["derived"]["s11"] == {"min_db": -26.0206, "f_at_min_hz": 3e9}
    assert ri.fields["derived"]["s21"] == {"max_db": 6.0206, "f_at_max_hz": 3e9}  # |2| = 6.0206 dB
    assert ri.fields["derived"]["s12"] == {"max_db": -33.9794, "f_at_max_hz": 3e9}  # |0.02| = -33.9794 dB
    assert ri.fields["derived_db_from"] == "20*log10(|re+j*im|) of the recorded RI pair"

    (ma,) = read(written(tmp_path / "dut.s2p", "\n".join(MAGNITUDE_ANGLE) + "\n"), tmp_path)
    assert ma.fields["derived"]["s21"] == {"max_db": -3.0116, "f_at_max_hz": 1e9}  # 0.707 = -3.0116 dB
    assert ma.fields["derived"]["s11"] == {"min_db": -20.0, "f_at_min_hz": 2e9}  # 0.1 = -20 dB
    assert ma.fields["derived_db_from"] == "20*log10 of the recorded MA magnitude"
    assert ma.fields["derived_method"] == DERIVED and ma.method == "deterministic"  # only the block is derived


def test_noise_rows_a_missing_format_and_a_recorded_zero_are_handled_without_guessing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    noisy = "\n".join([*TWO_PORT_DB, "1.0  1.2  0.1 0.0  1.5 0.3", "1.2  1.3  0.2 0.1  1.6 0.3"]) + "\n"
    (dut,) = read(written(tmp_path / "noisy.s2p", noisy), tmp_path)
    assert dut.fields["n_points"] == 3  # the rows after the sweep are not sweep points
    assert dut.fields["derived"]["has_noise_data"] is True and dut.fields["derived"]["noise_rows"] == 2

    # No option line: the format is not recorded, so nothing is converted and the file says why.
    (old,) = read(written(tmp_path / "old.s2p", "1.0 -5 10 -3 20 -30 0 -20 0\n"), tmp_path)
    assert old.fields["format"] is None and old.fields["issues"]
    assert old.fields["derived"] == {"has_noise_data": False, "noise_rows": 0}
    assert old.fields["derived_omitted"] == "no data format is recorded: the magnitudes were not walked"
    assert "derived_db_from" not in old.fields

    source = written(tmp_path / "amp.s2p", "\n".join(TWO_PORT_DB) + "\n")
    monkeypatch.setattr(sparam_file, "MAX_ENTRIES", 1)  # a smaller matrix than this file has
    (wide,) = read(source, tmp_path)
    assert wide.fields["derived_omitted"] == "there are more than 1 ports: the magnitudes were not walked"
    assert "s11" not in wide.fields["derived"]
    monkeypatch.setattr(sparam_file, "MAX_ENTRIES", 64)

    # An off-diagonal recorded as exactly zero has no finite maximum: it is written out, not dropped or fudged.
    (hollow,) = read(written(tmp_path / "hollow.s2p", "# GHZ S RI R 50\n1.0  0.1 0  0 0  0.01 0  0.2 0\n"), tmp_path)
    assert hollow.fields["derived"]["s21"] == {"max_db": "-inf", "f_at_max_hz": 1e9}
    assert hollow.fields["derived"]["s12"] == {"max_db": -40.0, "f_at_max_hz": 1e9}
    json.dumps(hollow.fields, allow_nan=False)


def test_touchstone_two_is_read_for_what_it_states(tmp_path: Path) -> None:
    (dut,) = read(written(tmp_path / "amp.ts", TOUCHSTONE_TWO), tmp_path)

    assert dut.kind == "s_param" and dut.level == Level.PARSED
    assert dut.fields["file_format"] == "touchstone_2" and dut.fields["format_version"] == "2.0"
    assert dut.fields["n_ports"] == 2 and dut.fields["n_points"] == 2  # what the header blocks state
    assert (dut.fields["freq_unit"], dut.fields["format"]) == ("HZ", "DB")
    assert dut.fields["blocks"] == ["Version", "Number of Ports", "Number of Frequencies", "Network Data",
                                    "Noise Data", "End"]
    rest = {key: value for key, value in dut.fields["derived"].items() if not key.startswith("quality")}
    assert rest == {
        "has_noise_data": True,
        "n_data_rows": 2,
        "n_noise_rows": 1,
        "s11": {"min_db": 0.0, "f_at_min_hz": 1e9},
        "s12": {"max_db": 0.0, "f_at_max_hz": 1e9},
        "s21": {"max_db": 0.0, "f_at_max_hz": 1e9},
        "s22": {"min_db": 0.0, "f_at_min_hz": 1e9},
    }
    # The rows of [Network Data] were assembled and walked like 1.x data, with DB+angle complex conversion.
    q = dut.fields["derived"]["quality"]
    assert q["reciprocity_dev_db"] == "-inf" and q["reciprocity_at_hz"] == 1e9
    if sparam_file._numpy() is not None:
        assert q["max_singular_value"] == pytest.approx(2.0, abs=1e-6)
    assert dut.fields["n_points_recorded"] == 2
    assert dut.fields["f_min_hz"] == 1e9 and dut.fields["f_max_hz"] == 2e9
    assert dut.fields["freq_range_recorded"] == {"min": 1e9, "max": 2e9, "unit": "HZ"}
    assert dut.fields["comments"] == ["a 2.0 file"]

    (entry,) = read(written(tmp_path / "odd.ts", "nothing block-like here\n1 2 3\n"), tmp_path)
    assert entry.kind == "file" and entry.level == Level.CATALOG
    assert entry.fields["note"] == "not recognised as Touchstone 2.0: registered, not parsed"


def test_citifile_and_mdif_are_read_for_their_structure(tmp_path: Path) -> None:
    (dut,) = read(written(tmp_path / "dut.cit", CITIFILE), tmp_path)
    assert dut.fields["file_format"] == "citifile" and dut.fields["format_version"] == "A.01.01"
    assert dut.fields["name"] == "DATA"  # the package name in the header
    assert dut.fields["variables"] == [{"name": "FREQ", "format": "MAG", "n_points": 3}]
    assert dut.fields["data_arrays"][:2] == [{"name": "S[1,1]", "format": "RI"}, {"name": "S[2,1]", "format": "RI"}]
    assert dut.fields["derived"] == {"n_segments": 1, "n_data_rows": 3, "n_ports": 2}
    assert dut.fields["derived_method"].endswith("highest index of the S[i,j] arrays")

    (bias,) = read(written(tmp_path / "bias.mdf", MDIF), tmp_path)
    assert bias.fields["file_format"] == "mdif" and bias.fields["variables"] == ["Vg"]
    assert bias.fields["sweeps"][0] == {"kind": "ACDATA", "variables": {"Vg": "-1"},
                                        "columns": ["n11x", "n11y", "n21x", "n21y", "n12x", "n12y", "n22x", "n22y"]}
    assert [sweep["kind"] for sweep in bias.fields["sweeps"]] == ["ACDATA", "NDATA", "ACDATA"]
    assert (bias.fields["freq_unit"], bias.fields["parameter"], bias.fields["format"]) == ("GHZ", "S", "DB")
    rest = {key: value for key, value in bias.fields["derived"].items() if not key.startswith("quality")}
    assert rest == {"n_sweeps": 3, "rows_per_sweep": [2, 1, 1], "n_ports": 2}
    # The first ACDATA sweep, walked like a Touchstone sweep. The format line glues the frequency
    # column to its % marker, so the frequency came from the rows' first value.
    assert bias.fields["freq_range_recorded"] == {"min": 10.0, "max": 20.0, "unit": "GHZ"}
    q = bias.fields["derived"]["quality"]
    assert q["s11_bw_10db"] == {"low_hz": 1e10, "high_hz": 2e10, "span_hz": 1e10}
    assert q["s22_bw_10db"] == {"low_hz": 1e10, "high_hz": 2e10, "span_hz": 1e10}
    assert "reciprocity_dev_db" in q and q["reciprocity_at_hz"] == 1e10
    if sparam_file._numpy() is not None:
        assert "max_singular_value" in q and q["max_singular_value"] < 1.0
    assert bias.fields["derived"]["quality_method"].startswith("of the first ACDATA sweep: the -10 dB")

    for name, label in (("odd.cit", "CITIfile"), ("odd.cta", "CITIfile"), ("odd.mdf", "MDIF")):
        (entry,) = read(written(tmp_path / name, "1 2 3\n4 5 6\n"), tmp_path)
        assert entry.level == Level.CATALOG
        assert entry.fields["note"] == f"not recognised as {label}: registered, not parsed"


def test_what_cannot_be_read_is_reported_and_nothing_is_invented(tmp_path: Path,
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValueError, match="Touchstone file could not be read: no data rows"):
        read(written(tmp_path / "junk.s2p", "hello world\n!\n1 2\n"), tmp_path)
    assert read(written(tmp_path / "empty.s2p", " \n"), tmp_path) == []

    source = written(tmp_path / "amp.s2p", "\n".join(TWO_PORT_DB) + "\n")
    monkeypatch.setattr(sparam_file, "MAX_MB", 0)  # the limit is lowered rather than a 65 MB file written
    (entry,) = read(source, tmp_path)
    assert entry.kind == "file" and entry.level == Level.CATALOG
    assert entry.fields["note"] == "larger than 0 MB: registered, not parsed" and "n_ports" not in entry.fields


def test_crlf_a_bom_and_a_chinese_comment_survive_as_the_description(tmp_path: Path) -> None:
    source = tmp_path / "divider.s2p"
    source.write_bytes(b"\xef\xbb\xbf" + "! 功分器\r\n# GHZ S DB R 50\r\n1.0 -5 0\r\n".encode())

    (dut,) = read(source, tmp_path)
    assert dut.fields["comments"] == ["功分器"] and "功分器" in dut.text
    assert dut.fields["n_points"] == 1 and dut.fields["n_ports"] == 1 and dut.fields["n_ports_from_name"] == 2
    assert dut.fields["issues"] == ["file name says 2 ports, data has 1"]  # reported, not resolved


TOUCHSTONE_TWO_RI = """[Version] 2.0
! a 2.0 file with per-port references
# GHZ S RI R 50
[Number of Ports] 2
[Number of Frequencies] 3
[Reference] 50 75
[Matrix Format] Full
[Port Order] 1,2,0,3
[Network Data]
1.0 0.5 0 0.3 0 0.29 0 0.5 0
2.0 0.4 0 0.2 0 0.2 0 0.4 0
3.0 0.2 0 0.1 0 0.1 0 0.2 0
[Noise Data]
1.0 0.5 0 0 0.1 0
[End]
"""

TOUCHSTONE_TWO_SPARSE = """[Version] 2.0
# GHZ S RI R 50
[Number of Ports] 4
[Number of Frequencies] 1
[Matrix Format] Sparse
[Network Data]
1.0 0 0 0.5 0
[End]
"""

TOUCHSTONE_TWO_TRUNCATED = """[Version] 2.0
# GHZ S RI R 50
[Number of Ports] 2
[Number of Frequencies] 3
[Network Data]
1.0 0.5 0 0.3 0 0.3 0 0.5 0
2.0 not a number at all
[End]
"""

CITIFILE_ALIGNED = """CITIFILE A.01.01
NAME MEASURED
VAR FREQ MAG 3
VAR_LIST_BEGIN
1GHZ, 2GHZ, 3GHZ
VAR_LIST_END
DATA S[1,1] RI
DATA S[2,1] RI
DATA S[1,2] RI
DATA S[2,2] RI
BEGIN
0.5, 0, 0.3, 0, 0.29, 0, 0.5, 0
0.4, 0, 0.2, 0, 0.2, 0, 0.4, 0
0.2, 0, 0.1, 0, 0.1, 0, 0.2, 0
END
"""

CITIFILE_NO_LIST = """CITIFILE A.01.01
NAME MEASURED
VAR FREQ MAG 2
DATA S[1,1] RI
DATA S[2,1] RI
DATA S[1,2] RI
DATA S[2,2] RI
BEGIN
0.5, 0, 0.3, 0, 0.29, 0, 0.5, 0
0.4, 0, 0.2, 0, 0.2, 0, 0.4, 0
END
"""


def test_the_field_names_are_the_ones_run_folders_use(tmp_path: Path) -> None:
    (dut,) = read(written(tmp_path / "amp.s2p", "\n".join(TWO_PORT_DB) + "\n"), tmp_path)
    table = SParamsCsvInfo(n_ports=2, n_points=3, columns=["freq_hz"], f_min_hz=1.0, f_max_hz=1.4).to_fields()
    shared = {"n_ports", "n_points", "f_min_hz", "f_max_hz", "freq_unit", "format"}
    assert shared <= set(table) and shared <= set(dut.fields)
    assert dut.fields["format"] == "DB" and table["format"] == "RI"  # the same key, each file's own format


def test_touchstone_two_data_is_assembled_and_walked_for_quality(tmp_path: Path) -> None:
    np = sparam_file._numpy()
    (dut,) = read(written(tmp_path / "amp.ts", TOUCHSTONE_TWO_RI), tmp_path)
    fields = dut.fields
    json.dumps(fields, allow_nan=False)

    assert fields["file_format"] == "touchstone_2" and fields["version_2"] is True
    assert (fields["n_ports"], fields["n_points"]) == (2, 3)  # as the header blocks state
    assert fields["reference_impedances"] == [50.0, 75.0]
    assert fields["matrix_format"] == "Full" and fields["port_order"] == "1,2,0,3"
    assert fields["freq_range_recorded"] == {"min": 1.0, "max": 3.0, "unit": "GHZ"}
    assert fields["f_min_hz"] == 1e9 and fields["f_max_hz"] == 3e9
    assert fields["n_points_recorded"] == 3

    derived = fields["derived"]
    assert derived["has_noise_data"] is True and derived["n_data_rows"] == 3 and derived["n_noise_rows"] == 1
    assert derived["quality"] == {
        "s11_bw_10db": {"low_hz": 3e9, "high_hz": 3e9, "span_hz": 0.0},
        "s22_bw_10db": {"low_hz": 3e9, "high_hz": 3e9, "span_hz": 0.0},
        "reciprocity_dev_db": -40.0, "reciprocity_at_hz": 1e9,  # |0.3 - 0.29|, the phase is recorded
        **({} if np is None else {
            "max_singular_value": round(float(np.linalg.svd(
                np.array([[0.5, 0.3], [0.29, 0.5]], dtype=complex), compute_uv=False)[0]), 6),
            "max_sv_at_hz": 1e9,
        }),
    }
    assert "the recorded square matrix" in derived["quality_method"] if np is not None else \
        "no singular values: numpy is not installed" in derived["quality_method"]

    # Without numpy the singular values are left out and the sentence says so.
    source = written(tmp_path / "amp.ts", TOUCHSTONE_TWO_RI)
    monkey = pytest.MonkeyPatch()
    monkey.setattr(sparam_file, "_numpy", lambda: None)
    try:
        (plain,) = read(source, tmp_path)
    finally:
        monkey.undo()
    assert "max_singular_value" not in plain.fields["derived"]["quality"]
    assert "no singular values: numpy is not installed" in plain.fields["derived"]["quality_method"]


def test_a_sparse_or_truncated_touchstone_two_is_counted_not_invented(tmp_path: Path) -> None:
    (sparse,) = read(written(tmp_path / "sparse.ts", TOUCHSTONE_TWO_SPARSE), tmp_path)
    assert sparse.fields["matrix_format"] == "Sparse" and sparse.fields["n_ports"] == 4
    assert sparse.fields["derived"]["n_data_rows"] == 1 and "quality" not in sparse.fields["derived"]
    assert sparse.fields["derived"]["quality_omitted"] == (
        "the [Matrix Format] block states a sparse matrix: entries are counted, not assembled")
    json.dumps(sparse.fields, allow_nan=False)

    (cut,) = read(written(tmp_path / "cut.ts", TOUCHSTONE_TWO_TRUNCATED), tmp_path)
    assert cut.fields["n_points"] == 3  # what the header states
    assert cut.fields["derived"]["n_data_rows"] == 1  # only one row held numbers
    assert cut.fields["n_points_recorded"] == 1  # the row of words is skipped, the rest stands
    assert cut.fields["derived"]["quality"]["reciprocity_dev_db"] == "-inf"  # S21 and S12 are equal
    assert cut.fields["derived"]["quality"]["max_singular_value"] == 0.8
    json.dumps(cut.fields, allow_nan=False)

    (junk,) = read(written(tmp_path / "junk.ts", "nothing block-like here\n1 2 3\n"), tmp_path)
    assert junk.level == Level.CATALOG  # covered before; still true now the reader is bigger


def test_an_aligned_citifile_is_walked_for_quality(tmp_path: Path) -> None:
    np = sparam_file._numpy()
    (dut,) = read(written(tmp_path / "measured.cit", CITIFILE_ALIGNED), tmp_path)
    fields = dut.fields
    json.dumps(fields, allow_nan=False)
    assert fields["file_format"] == "citifile" and fields["name"] == "MEASURED"
    assert fields["freq_range_recorded"] == {"min": 1.0, "max": 3.0, "unit": "GHZ"}

    derived = fields["derived"]
    assert derived == {
        "n_segments": 1, "n_data_rows": 3, "n_ports": 2, "points_read": 3,
        "quality": {
            "s11_bw_10db": {"low_hz": 3e9, "high_hz": 3e9, "span_hz": 0.0},
            "s22_bw_10db": {"low_hz": 3e9, "high_hz": 3e9, "span_hz": 0.0},
            "reciprocity_dev_db": -40.0, "reciprocity_at_hz": 1e9,
            **({} if np is None else {
                "max_singular_value": round(float(np.linalg.svd(
                    np.array([[0.5, 0.3], [0.29, 0.5]], dtype=complex), compute_uv=False)[0]), 6),
                "max_sv_at_hz": 1e9,
            }),
        },
        "quality_method": derived["quality_method"],
    }
    assert "nothing is interpolated" in derived["quality_method"]

    # Without the variable's values the quality is said to be missing, not skipped silently.
    (bare,) = read(written(tmp_path / "bare.cit", CITIFILE_NO_LIST), tmp_path)
    assert "freq_range_recorded" not in bare.fields
    assert bare.fields["derived"]["quality_omitted"] == (
        "the independent variable's values do not line up with the rows, or carry no frequency unit")
    assert bare.fields["derived"]["n_data_rows"] == 2 and "quality" not in bare.fields["derived"]
    json.dumps(bare.fields, allow_nan=False)
