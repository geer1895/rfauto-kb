"""read_curve: the recorded points of a located S-parameter file, for drawing.

The extraction contract (the fields, the derived extrema) is covered by
``test_sparam_file.py``; here only the point-level reader is asked for what a
curve needs: the axis in hertz, the pairs with their phase where the file
records one, dB only where it does not, the ends kept under a cap, and a
``ValueError`` with a reason for everything it cannot line up.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from design_kb.connectors.sparam_file import read_curve

# A two-port line lists S11, S21, S12, S22. Every value below differs, so a
# mix-up of pairs or of parameters would show.
TWO_PORT_RI = [
    "! a drawn curve",
    "# GHZ S RI R 50",
    "1.0  0.10 0.00  0.90 0.05  0.010 0.005  0.30 -0.20",
    "2.0  0.05 -0.05 0.95 0.00  0.020 0.010  0.20 -0.10",
    "3.0  0.03 0.01  0.92 -0.05 0.030 -0.010 0.10 -0.05",
]
MAGNITUDE_ANGLE = ["# MHZ S MA R 50", "10  0.5 0   0.707 90   0.1 0   0.5 0", "20  0.1 90  0.5 0     0.05 0   0.2 0"]
DB_ONLY = ["# GHZ S DB R 50", "1.0  -20 0   -0.92 10   -40 20   -10.6 0", "2.0  -26 -30 -1.2 5     -34 15   -14 0"]

TOUCHSTONE_TWO_RI = """[Version] 2.0
# GHZ S RI R 50
[Number of Ports] 2
[Number of Frequencies] 2
[Network Data]
1.0 0.2 0 0.8 0 0.1 0 0.2 0
2.0 0.1 0 0.9 0 0.1 0 0.1 0
[End]
"""

CITIFILE_ALIGNED = """CITIFILE A.01.01
NAME MEASURED
VAR FREQ MAG 2
VAR_LIST_BEGIN
1GHZ, 2GHZ
VAR_LIST_END
DATA S[1,1] RI
DATA S[2,1] RI
DATA S[1,2] RI
DATA S[2,2] RI
BEGIN
0.1, 0, 0.8, 0, 0.1, 0, 0.2, 0
0.2, 0, 0.9, 0, 0.1, 0, 0.1, 0
END
"""

MDIF = """! two sweeps, the first drawn
VAR Vg = -1
BEGIN ACDATA
# GHZ S DB R 50
%F n11x n11y n21x n21y n12x n12y n22x n22y
1 -20 0 -1 10 -40 20 -10.6 0
2 -26 -30 -1.2 5 -34 15 -14 0
END
BEGIN NDATA
# GHZ S MA R 50
%F nfmin n11x n11y rn
1 2.5 0.7 50
END
"""


def csv_text(points: int = 3) -> str:
    lines = ["freq_hz,re_S11,im_S11,re_S21,im_S21,re_S12,im_S12,re_S22,im_S22"]
    for index in range(points):
        freq = 2.0e9 + index * 1.0e6
        lines.append(f"{freq:.1f},0.1,0.0,0.9,0.0,0.01,0.0,0.3,0.0")
    return "\n".join(lines) + "\n"


def written(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def test_a_touchstone_file_hands_back_its_recorded_points(tmp_path: Path) -> None:
    curve = read_curve(written(tmp_path / "dut.s2p", "\n".join(TWO_PORT_RI) + "\n"))
    json.dumps(curve, allow_nan=False)  # JSON-safe: finite numbers only

    assert curve["format"] == "RI" and curve["n_points_file"] == 3
    assert curve["freq_hz"] == [1e9, 2e9, 3e9]
    # Pairs in the order the file lists them, real and imaginary parts as recorded.
    assert curve["s"]["11"] == [[0.10, 0.00], [0.05, -0.05], [0.03, 0.01]]
    assert curve["s"]["21"] == [[0.90, 0.05], [0.95, 0.00], [0.92, -0.05]]
    assert curve["s"]["12"] == [[0.010, 0.005], [0.020, 0.010], [0.030, -0.010]]
    assert curve["s"]["22"] == [[0.30, -0.20], [0.20, -0.10], [0.10, -0.05]]


def test_ma_pairs_are_converted_and_db_records_only_magnitudes(tmp_path: Path) -> None:
    ma = read_curve(written(tmp_path / "dut.s2p", "\n".join(MAGNITUDE_ANGLE) + "\n"))
    assert ma["format"] == "MA" and ma["freq_hz"] == [1e7, 2e7]
    # 0.5 at 0 degrees, then 0.1 at 90 degrees: the file's own magnitudes and angles.
    assert ma["s"]["11"] == [[0.5, 0.0], [pytest.approx(0.0, abs=1e-12), 0.1]]
    assert ma["s"]["21"][0] == [pytest.approx(0.0, abs=1e-12), 0.707]  # 0.707 at 90 degrees

    db = read_curve(written(tmp_path / "dut.s2p", "\n".join(DB_ONLY) + "\n"))
    assert db["format"] == "DB"
    # Touchstone DB is dB magnitude + phase angle (deg), converted to complex [re, im].
    assert db["s"]["11"][0] == [pytest.approx(0.1, rel=1e-9), pytest.approx(0.0, abs=1e-12)]
    mag20 = 10 ** (-26.0 / 20.0)
    assert db["s"]["11"][1] == [
        pytest.approx(mag20 * math.cos(math.radians(-30.0)), rel=1e-9),
        pytest.approx(mag20 * math.sin(math.radians(-30.0)), rel=1e-9),
    ]
    mag21 = 10 ** (-0.92 / 20.0)
    assert db["s"]["21"][0] == [
        pytest.approx(mag21 * math.cos(math.radians(10.0)), rel=1e-9),
        pytest.approx(mag21 * math.sin(math.radians(10.0)), rel=1e-9),
    ]


def test_points_are_capped_by_max_points_with_the_ends_kept(tmp_path: Path) -> None:
    lines = ["# GHZ S RI R 50"]
    for index in range(50):
        lines.append(f"{1.0 + index * 0.02:.3f}  0.{index:02d} 0  0.9 0  0.01 0  0.3 0")
    curve = read_curve(written(tmp_path / "sweep.s2p", "\n".join(lines) + "\n"), max_points=10)

    assert curve["n_points_file"] == 50 and len(curve["freq_hz"]) == 10
    assert curve["freq_hz"][0] == 1e9 and curve["freq_hz"][-1] == pytest.approx(1.98e9)
    freqs = curve["freq_hz"]
    assert all(later > earlier for earlier, later in zip(freqs, freqs[1:], strict=False))  # still in sweep order
    assert len(curve["s"]["11"]) == 10

    whole = read_curve(written(tmp_path / "sweep.s2p", "\n".join(lines) + "\n"), max_points=500)
    assert whole["n_points_file"] == 50 and len(whole["freq_hz"]) == 50  # nothing dropped under the cap


def test_the_sparams_csv_layout_is_read_as_ri(tmp_path: Path) -> None:
    curve = read_curve(written(tmp_path / "sparams.csv", csv_text(4)))
    assert curve["format"] == "RI" and curve["n_points_file"] == 4
    assert curve["freq_hz"][0] == 2e9 and curve["freq_hz"][-1] == pytest.approx(2.003e9)
    assert curve["s"]["11"] == [[0.1, 0.0]] * 4
    assert curve["s"]["21"] == [[0.9, 0.0]] * 4
    assert sorted(curve["s"]) == ["11", "12", "21", "22"]

    # A stray non-numeric row is skipped; a header with no re/im pairs is refused.
    mixed = "freq_hz,re_S11,im_S11,re_S21,im_S21\n1e9,0.1,0,0.9,0\nrow of words\n2e9,0.2,0,0.8,0\n"
    partial = read_curve(written(tmp_path / "sparams.csv", mixed))
    assert partial["n_points_file"] == 2 and partial["freq_hz"] == [1e9, 2e9]
    with pytest.raises(ValueError, match="no re/im, dB/angle, or mag/angle S-parameter pair"):
        read_curve(written(tmp_path / "mag.csv", "freq_hz,mag_S11\n2.4e9,0.15\n"))
    with pytest.raises(ValueError, match="does not read as an S-parameter CSV"):
        read_curve(written(tmp_path / "db.csv", "freq_hz,s11_db\n2.4,-18.5\n"))


def test_touchstone_two_citifile_and_mdif_are_read_the_same_way(tmp_path: Path) -> None:
    two = read_curve(written(tmp_path / "amp.ts", TOUCHSTONE_TWO_RI))
    assert two["format"] == "RI" and two["n_points_file"] == 2
    assert two["freq_hz"] == [1e9, 2e9] and two["s"]["11"] == [[0.2, 0.0], [0.1, 0.0]]
    assert two["s"]["21"] == [[0.8, 0.0], [0.9, 0.0]]

    citi = read_curve(written(tmp_path / "measured.cit", CITIFILE_ALIGNED))
    assert citi["format"] == "RI" and citi["n_points_file"] == 2 and citi["freq_hz"] == [1e9, 2e9]
    assert citi["s"]["11"] == [[0.1, 0.0], [0.2, 0.0]]

    mdif = read_curve(written(tmp_path / "bias.mdf", MDIF))
    assert mdif["format"] == "DB" and mdif["n_points_file"] == 2  # the NDATA block is not an ACDATA sweep
    assert mdif["freq_hz"] == [1e9, 2e9]
    assert mdif["s"]["11"][0] == [pytest.approx(0.1, rel=1e-9), pytest.approx(0.0, abs=1e-12)]
    mag21 = 10 ** (-1.0 / 20.0)
    assert mdif["s"]["21"][0] == [
        pytest.approx(mag21 * math.cos(math.radians(10.0)), rel=1e-9),
        pytest.approx(mag21 * math.sin(math.radians(10.0)), rel=1e-9),
    ]


def test_what_cannot_be_read_raises_and_says_why(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="unsupported curve format"):
        read_curve(written(tmp_path / "notes.txt", "1 2 3\n"))
    with pytest.raises(ValueError, match="could not be laid out|no data rows"):
        read_curve(written(tmp_path / "junk.s2p", "hello world\n!\n1 2\n"))
    with pytest.raises(ValueError, match="no data format"):
        read_curve(written(tmp_path / "old.s2p", "1.0 -5 10 -3 20 -30 0 -20 0\n"))
    with pytest.raises(ValueError, match="does not read as an S-parameter CSV"):
        read_curve(written(tmp_path / "table.csv", "a,b,c\n1,2,3\n"))
    with pytest.raises(ValueError, match="not a Touchstone 2.0"):
        read_curve(written(tmp_path / "plain.ts", "# GHZ S RI R 50\n1.0 0.1 0 0.9 0 0.01 0 0.3 0\n"))
    missing = tmp_path / "not-there.s2p"
    with pytest.raises(OSError):
        read_curve(missing)


def test_a_recorded_zero_keeps_a_finite_answer_for_the_caller(tmp_path: Path) -> None:
    hollow = ["# GHZ S RI R 50", "1.0  0.1 0  0 0  0.01 0  0.2 0"]
    curve = read_curve(written(tmp_path / "hollow.s2p", "\n".join(hollow) + "\n"))
    # The pair is handed back as recorded; turning it into dB is the caller's convert,
    # and a zero magnitude there must not become -inf.
    assert curve["s"]["21"] == [[0.0, 0.0]]
    magnitude = math.hypot(*curve["s"]["21"][0])
    assert magnitude == 0.0  # the caller clamps and says so; the file's zero stands
