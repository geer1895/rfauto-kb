"""Touchstone 1.0 reader: header, sweep and port count, with no numerical library.

Two things here deserve a comment because both have caused false conclusions
elsewhere:

- The port count is taken from the layout of the data. The ``.sNp`` in the file
  name is only a hint and is reported next to the measured count, so a mismatch
  is visible instead of silent.
- Single-excitation solvers write a full matrix in which everything they did not
  excite is exactly zero. That looks like a measurement and is not. The reader
  flags a matrix whose off-diagonal terms are all zero; it does not decide what
  that means.

The reference impedance token is kept as the comment it is. Some exporters
always write the same value there regardless of what was used.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from pathlib import Path

_MAX_BYTES = 256 << 20
_OPTION = re.compile(
    r"^(?:#\s*)?(GHZ|MHZ|KHZ|HZ)\s+(S|Y|Z|G|H)\s+(DB|MA|RI)\s+R\s*=?\s*([0-9.+eE-]*)",
    re.IGNORECASE,
)
_FREQ_MULTIPLIER = {"HZ": 1.0, "KHZ": 1e3, "MHZ": 1e6, "GHZ": 1e9}


@dataclass
class TouchstoneInfo:
    n_ports: int | None = None  # from the layout of the data rows
    n_ports_from_name: int | None = None  # from the ".sNp" extension; can be wrong
    freq_unit: str | None = None
    freq_multiplier: float = 1.0  # to hertz
    parameter: str | None = None  # S, Y, Z, G, H
    data_format: str | None = None  # DB, MA, RI
    reference_text: str | None = None  # the "R n" token, as written
    n_points: int = 0
    f_min_hz: float | None = None
    f_max_hz: float | None = None
    columns: int = 0
    comment_lines: int = 0
    offdiagonal_all_zero: bool | None = None  # only set for full matrices read to the end
    truncated: bool = False
    version_2: bool = False
    issues: list[str] = field(default_factory=list)

    def to_fields(self) -> dict:
        data = {
            "n_ports": self.n_ports,
            "n_ports_from_name": self.n_ports_from_name,
            "freq_unit": self.freq_unit,
            "parameter": self.parameter,
            "format": self.data_format,
            "reference_impedance_comment": self.reference_text,
            "n_points": self.n_points,
            "f_min_hz": self.f_min_hz,
            "f_max_hz": self.f_max_hz,
            "columns": self.columns,
            "offdiagonal_all_zero": self.offdiagonal_all_zero,
            "truncated": self.truncated,
            "version_2": self.version_2,
        }
        if self.issues:
            data["issues"] = self.issues
        return data


def ports_from_name(name: str) -> int | None:
    match = re.search(r"\.s(\d+)p$", name.lower())
    return int(match.group(1)) if match else None


def _to_float(token: str) -> float:
    return float(token.replace("D", "E").replace("d", "e"))


def read_touchstone(path: str | Path, *, max_points: int = 2_000_000) -> TouchstoneInfo:
    info = TouchstoneInfo(n_ports_from_name=ports_from_name(Path(path).name))
    with open(path, "rb") as handle:
        text = handle.read(_MAX_BYTES).decode("latin-1")

    rows: list[list[float]] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("!"):
            info.comment_lines += 1
            continue
        if line.startswith("["):
            info.version_2 = True
            return info  # Touchstone 2.0 has a different layout; not read here
        if info.data_format is None:
            option = _OPTION.match(line)
            if option:
                info.freq_unit = option.group(1).upper()
                info.freq_multiplier = _FREQ_MULTIPLIER[info.freq_unit]
                info.parameter = option.group(2).upper()
                info.data_format = option.group(3).upper()
                info.reference_text = option.group(4) or None
                continue
        tokens = line.split()
        try:
            numbers = [_to_float(token) for token in tokens]
        except ValueError:
            continue  # a stray non-numeric line
        if len(numbers) >= 3:
            rows.append(numbers)
            if len(rows) > max_points * 16:
                info.truncated = True
                break
    if not rows:
        info.issues.append("no data rows")
        return info
    info.columns = len(rows[0])
    rows = [row for row in rows if len(row) == info.columns]

    n_ports, lines_per_point, guessed = _infer_ports(info.columns, info.n_ports_from_name, rows)
    if n_ports is None:
        info.issues.append(f"cannot infer the port count from {info.columns} columns")
        return info
    info.n_ports = n_ports
    if guessed:
        info.issues.append(f"port count of {n_ports} inferred from the layout of the data")
    elif info.n_ports_from_name not in (None, n_ports):
        info.issues.append(
            f"file name says {info.n_ports_from_name} ports, data has {n_ports}"
        )
    if info.data_format is None:
        info.issues.append("no option line; format and units are not recorded")

    points = rows[::lines_per_point]
    info.n_points = len(points)
    frequencies = [point[0] for point in points]
    info.f_min_hz = min(frequencies) * info.freq_multiplier
    info.f_max_hz = max(frequencies) * info.freq_multiplier
    if n_ports >= 2 and not info.truncated and info.parameter == "S":
        info.offdiagonal_all_zero = _offdiagonal_all_zero(rows, n_ports, lines_per_point)
    return info


def _infer_ports(columns: int, hint: int | None, rows: list[list[float]]) -> tuple[int | None, int, bool]:
    """Return (ports, data lines per frequency point, whether this was a guess).

    One line holds a full matrix when ``columns == 1 + 2 * n * n``. For three or
    more ports the matrix is wrapped over ``n`` lines of ``2 * n + 1`` numbers.
    The two shapes collide whenever ``n * n`` ports fit on one line: a four-port
    wrapped matrix is nine columns wide, exactly like a two-port line.
    """
    half = (columns - 1) / 2
    if hint is not None and columns == 2 * hint + 1 and hint >= 3:
        return hint, hint, False
    if half != int(half):
        return None, 1, False
    area = int(half)
    square = math.isqrt(area)
    if square * square == area and square >= 1:
        wrapped = square * square
        if wrapped >= 3 and not _frequencies_increase(rows):
            return wrapped, wrapped, True
        return square, 1, False
    if area >= 3:
        return area, area, True
    return None, 1, False


def _frequencies_increase(rows: list[list[float]]) -> bool:
    """True when the first column runs upwards, as a frequency axis would."""
    first = [row[0] for row in rows[:12]]
    return all(later > earlier for earlier, later in zip(first, first[1:], strict=False))


def _offdiagonal_all_zero(rows: list[list[float]], n_ports: int, lines_per_point: int) -> bool | None:
    """Whether every off-diagonal term of every complete record is exactly zero.

    The first number of each line is a frequency or a filler and is skipped, so
    the same walk serves a one-line matrix and a wrapped one.
    """
    seen_complete_record = False
    for start in range(0, len(rows) - lines_per_point + 1, lines_per_point):
        pairs: list[float] = []
        for line in rows[start : start + lines_per_point]:
            pairs.extend(line[1:])
        if len(pairs) != 2 * n_ports * n_ports:
            continue
        seen_complete_record = True
        for index in range(n_ports * n_ports):
            if index // n_ports == index % n_ports:
                continue
            if pairs[2 * index] != 0.0 or pairs[2 * index + 1] != 0.0:
                return False
    return True if seen_complete_record else None
