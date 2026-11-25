"""S-parameter CSV as openEMS-based runs write it: ``freq_hz,re_S11,im_S11,...``.

The number of ports is read from the column names, not from the folder or file
name. Only the frequency column is scanned row by row; the complex values are
not interpreted here.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

_PORT_COLUMN = re.compile(r"^[a-z]+_s(\d+)(\d+)$", re.IGNORECASE)
_MAX_ROWS = 1_000_000


@dataclass
class SParamsCsvInfo:
    n_ports: int
    n_points: int
    columns: list[str]
    f_min_hz: float
    f_max_hz: float
    truncated: bool = False
    non_numeric_rows: int = 0
    issues: list[str] = field(default_factory=list)

    def to_fields(self) -> dict:
        data = {
            "n_ports": self.n_ports,
            "n_points": self.n_points,
            "columns": len(self.columns),
            "column_names": self.columns,
            "f_min_hz": self.f_min_hz,
            "f_max_hz": self.f_max_hz,
            "freq_unit": "HZ",
            "format": "RI",
            "truncated": self.truncated,
        }
        if self.non_numeric_rows:
            data["non_numeric_rows"] = self.non_numeric_rows
        if self.issues:
            data["issues"] = self.issues
        return data


def is_sparams_header(names: list[str]) -> bool:
    lowered = [name.strip().lower() for name in names]
    return bool(lowered) and lowered[0] == "freq_hz" and any(
        _PORT_COLUMN.match(name) for name in lowered[1:]
    )


def read_sparams_csv(path: str | Path) -> SParamsCsvInfo | None:
    """Read the header and the frequency axis. None when this is not that kind of file."""
    ports: set[int] = set()
    with open(path, encoding="utf-8", errors="replace", newline="") as handle:
        header = handle.readline()
        names = [name.strip() for name in header.strip().split(",")]
        if not is_sparams_header(names):
            return None
        for name in names[1:]:
            match = _PORT_COLUMN.match(name)
            if match:
                ports.update((int(match.group(1)), int(match.group(2))))
        count = 0
        bad = 0
        first: float | None = None
        last: float | None = None
        truncated = False
        for line in handle:
            piece = line.split(",", 1)[0].strip()
            if not piece:
                continue
            try:
                frequency = float(piece)
            except ValueError:
                bad += 1
                continue
            count += 1
            if first is None:
                first = frequency
            last = frequency
            if count >= _MAX_ROWS:
                truncated = True
                break
    if not ports or first is None:
        return None
    info = SParamsCsvInfo(
        n_ports=max(ports), n_points=count, columns=names, f_min_hz=first, f_max_hz=last,
        truncated=truncated, non_numeric_rows=bad,
    )
    if count < 2 or last < first:
        info.issues.append("the frequency column does not run upwards")
    return info


def looks_like_sparams(path: str | Path) -> bool:
    """A cheap test used before committing to a folder: name, or the header line."""
    if Path(path).name.lower() in ("sparams.csv", "sparameters.csv", "s_params.csv"):
        return True
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            names = [name.strip() for name in handle.readline().strip().split(",")]
    except OSError:
        return False
    return is_sparams_header(names)
