"""S-parameter CSV as openEMS-based runs write it: ``freq_hz,re_S11,im_S11,...``.

The number of ports is read from the column names, not from the folder or file
name. Frequency bounds use min/max across all finite rows so unsorted or
reversed sweeps still report correct bounds. Multi-port column names support
both compact forms (``re_S11`` .. ``re_S99``, ``re_S1010``) and underscore
forms (``re_S10_1``, ``re_S1_10``).
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_PORT_COLUMN_SEP = re.compile(r"^([a-z]+)_s(\d+)_(\d+)$", re.IGNORECASE)
_PORT_COLUMN_COMPACT = re.compile(r"^([a-z]+)_s(\d+)$", re.IGNORECASE)
_MAX_ROWS = 1_000_000


def parse_port_column(name: str, *, n_ports_hint: int | None = None) -> tuple[str, int, int] | None:
    """Parse a column name like ``re_S11``, ``im_S10_1``, ``re_S1010``.

    Returns ``(prefix_lower, i, j)`` (1-based) or ``None``.
    For ambiguous 3-digit compact strings like ``S101``, uses ``n_ports_hint`` if
    provided; otherwise splits as ``(10, 1)`` if the second digit is ``0``, else
    leaves it unambiguous only when ``hint`` identifies which port is >= 10.
    """
    cleaned = name.strip()
    match = _PORT_COLUMN_SEP.match(cleaned)
    if match:
        return match.group(1).lower(), int(match.group(2)), int(match.group(3))
    match = _PORT_COLUMN_COMPACT.match(cleaned)
    if not match:
        return None
    prefix, digits = match.group(1).lower(), match.group(2)
    length = len(digits)
    if length == 2:
        i, j = int(digits[0]), int(digits[1])
        return (prefix, i, j) if i >= 1 and j >= 1 else None
    if length == 4:
        i, j = int(digits[:2]), int(digits[2:])
        return (prefix, i, j) if i >= 1 and j >= 1 else None
    if length == 3:
        # Ambiguous between (d[0:2], d[2]) and (d[0], d[1:3])
        c1 = (int(digits[:2]), int(digits[2]))
        c2 = (int(digits[0]), int(digits[1:]))
        valid1 = c1[0] >= 1 and c1[1] >= 1
        valid2 = c2[0] >= 1 and c2[1] >= 1
        if n_ports_hint is not None:
            fit1 = valid1 and c1[0] <= n_ports_hint and c1[1] <= n_ports_hint
            fit2 = valid2 and c2[0] <= n_ports_hint and c2[1] <= n_ports_hint
            if fit1 and not fit2:
                return prefix, c1[0], c1[1]
            if fit2 and not fit1:
                return prefix, c2[0], c2[1]
        if valid1 and not valid2:
            return prefix, c1[0], c1[1]
        if valid2 and not valid1:
            return prefix, c2[0], c2[1]
        # Default when both are valid (e.g. S101 -> 10, 1 when digits[1] == '0'; else 1, 12)
        if digits[1] == "0":
            return prefix, c1[0], c1[1]
        return prefix, c2[0], c2[1]
    if length > 4 and length % 2 == 0:
        half = length // 2
        i, j = int(digits[:half]), int(digits[half:])
        return (prefix, i, j) if i >= 1 and j >= 1 else None
    return None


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

    def to_fields(self) -> dict[str, Any]:
        data: dict[str, Any] = {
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


def _infer_port_hint(names: list[str]) -> int | None:
    """Infer max port count from unambiguous columns (underscore or 2/4-digit)."""
    ports: set[int] = set()
    for name in names:
        cleaned = name.strip()
        m_sep = _PORT_COLUMN_SEP.match(cleaned)
        if m_sep:
            ports.update((int(m_sep.group(2)), int(m_sep.group(3))))
            continue
        m_cmp = _PORT_COLUMN_COMPACT.match(cleaned)
        if m_cmp and len(m_cmp.group(2)) in (2, 4):
            d = m_cmp.group(2)
            if len(d) == 2:
                ports.update((int(d[0]), int(d[1])))
            else:
                ports.update((int(d[:2]), int(d[2:])))
    return max(ports) if ports else None


def is_sparams_header(names: list[str]) -> bool:
    lowered = [name.strip().lstrip("\ufeff").lower() for name in names]
    return bool(lowered) and lowered[0] == "freq_hz" and any(
        parse_port_column(name) is not None for name in lowered[1:]
    )


def read_sparams_csv(path: str | Path) -> SParamsCsvInfo | None:
    """Read the header and the frequency axis. None when this is not that kind of file."""
    ports: set[int] = set()
    with open(path, encoding="utf-8-sig", errors="replace", newline="") as handle:
        header = handle.readline()
        names = [name.strip() for name in header.strip().split(",")]
        if not is_sparams_header(names):
            return None
        hint = _infer_port_hint(names[1:])
        for name in names[1:]:
            parsed = parse_port_column(name, n_ports_hint=hint)
            if parsed is not None:
                ports.update((parsed[1], parsed[2]))
        count = 0
        bad = 0
        f_min: float | None = None
        f_max: float | None = None
        prev_freq: float | None = None
        non_monotonic = False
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
            if not math.isfinite(frequency):
                bad += 1
                continue
            count += 1
            if f_min is None or frequency < f_min:
                f_min = frequency
            if f_max is None or frequency > f_max:
                f_max = frequency
            if prev_freq is not None and frequency < prev_freq:
                non_monotonic = True
            prev_freq = frequency
            if count >= _MAX_ROWS:
                truncated = True
                break
    if not ports or f_min is None or f_max is None:
        return None
    info = SParamsCsvInfo(
        n_ports=max(ports),
        n_points=count,
        columns=names,
        f_min_hz=f_min,
        f_max_hz=f_max,
        truncated=truncated,
        non_numeric_rows=bad,
    )
    if count < 2 or non_monotonic:
        info.issues.append("the frequency column does not run upwards")
    return info


def _json_db(mag_sq: float) -> float | str:
    if mag_sq <= 0.0:
        return "-inf"
    return round(10.0 * math.log10(mag_sq), 4)


def summarize_sparams_csv(path: str | Path) -> dict[str, Any] | None:
    """Compute a lightweight derived quality summary for an S-parameter CSV.

    Returns ``s11`` (min/max dB, ``bw_10db`` span) and ``s21`` (min/max dB) when
    ``re_S11/im_S11`` or ``re_S21/im_S21`` columns are present.
    """
    with open(path, encoding="utf-8-sig", errors="replace", newline="") as handle:
        header = handle.readline()
        names = [name.strip() for name in header.strip().split(",")]
        if not is_sparams_header(names):
            return None
        hint = _infer_port_hint(names[1:])
        re_cols: dict[tuple[int, int], int] = {}
        im_cols: dict[tuple[int, int], int] = {}
        for idx, name in enumerate(names):
            parsed = parse_port_column(name, n_ports_hint=hint)
            if parsed is None:
                continue
            prefix, i, j = parsed
            if prefix == "re":
                re_cols[(i, j)] = idx
            elif prefix == "im":
                im_cols[(i, j)] = idx

        s11_pair = (re_cols.get((1, 1)), im_cols.get((1, 1)))
        s21_pair = (re_cols.get((2, 1)), im_cols.get((2, 1)))
        has_s11 = s11_pair[0] is not None and s11_pair[1] is not None
        has_s21 = s21_pair[0] is not None and s21_pair[1] is not None
        if not (has_s11 or has_s21):
            return None

        max_idx = max(
            idx for pair in (s11_pair, s21_pair) for idx in pair if idx is not None
        )
        s11_min: tuple[float, float] | None = None
        s11_max: tuple[float, float] | None = None
        s11_bw: list[float] | None = None
        s21_min: tuple[float, float] | None = None
        s21_max: tuple[float, float] | None = None

        rows_seen = 0
        for raw in handle:
            if rows_seen >= _MAX_ROWS:
                break
            cells = raw.split(",")
            if len(cells) <= max_idx:
                continue
            try:
                freq = float(cells[0])
            except ValueError:
                continue
            if not math.isfinite(freq):
                continue
            rows_seen += 1
            if has_s11:
                try:
                    re_v = float(cells[s11_pair[0]])  # type: ignore[index]
                    im_v = float(cells[s11_pair[1]])  # type: ignore[index]
                except ValueError:
                    pass
                else:
                    if math.isfinite(re_v) and math.isfinite(im_v):
                        sq = re_v * re_v + im_v * im_v
                        if s11_min is None or sq < s11_min[0]:
                            s11_min = (sq, freq)
                        if s11_max is None or sq > s11_max[0]:
                            s11_max = (sq, freq)
                        if sq <= 0.1:  # <= -10 dB
                            if s11_bw is None:
                                s11_bw = [freq, freq]
                            else:
                                s11_bw[0] = min(s11_bw[0], freq)
                                s11_bw[1] = max(s11_bw[1], freq)
            if has_s21:
                try:
                    re_v = float(cells[s21_pair[0]])  # type: ignore[index]
                    im_v = float(cells[s21_pair[1]])  # type: ignore[index]
                except ValueError:
                    pass
                else:
                    if math.isfinite(re_v) and math.isfinite(im_v):
                        sq = re_v * re_v + im_v * im_v
                        if s21_min is None or sq < s21_min[0]:
                            s21_min = (sq, freq)
                        if s21_max is None or sq > s21_max[0]:
                            s21_max = (sq, freq)

    out: dict[str, Any] = {}
    if s11_min is not None and s11_max is not None:
        s11_info: dict[str, Any] = {
            "min_db": _json_db(s11_min[0]),
            "f_at_min_hz": s11_min[1],
            "max_db": _json_db(s11_max[0]),
            "f_at_max_hz": s11_max[1],
        }
        if s11_bw is not None:
            s11_info["bw_10db"] = {
                "low_hz": s11_bw[0],
                "high_hz": s11_bw[1],
                "span_hz": round(s11_bw[1] - s11_bw[0], 6),
            }
        out["s11"] = s11_info
    if s21_min is not None and s21_max is not None:
        out["s21"] = {
            "min_db": _json_db(s21_min[0]),
            "f_at_min_hz": s21_min[1],
            "max_db": _json_db(s21_max[0]),
            "f_at_max_hz": s21_max[1],
        }
    return out or None


def looks_like_sparams(path: str | Path) -> bool:
    """A cheap test used before committing to a folder: name, or the header line."""
    if Path(path).name.lower() in ("sparams.csv", "sparameters.csv", "s_params.csv"):
        return True
    try:
        with open(path, encoding="utf-8-sig", errors="replace") as handle:
            names = [name.strip() for name in handle.readline().strip().split(",")]
    except OSError:
        return False
    return is_sparams_header(names)
