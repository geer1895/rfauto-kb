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


def parse_port_column(
    name: str,
    *,
    n_ports_hint: int | None = None,
    single_col: int | None = None,
) -> tuple[str, int, int] | None:
    """Parse a column name like ``re_S11``, ``im_S10_1``, ``re_S1010``, ``re_S1501``.

    Returns ``(prefix_lower, i, j)`` (1-based) or ``None``.
    For ambiguous 3-digit compact strings like ``S101`` or ``S111``, uses
    ``single_col`` (detected when a phased-array CSV records only a single
    excitation column such as ``S11..S1501``) or ``n_ports_hint`` if provided.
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
        if single_col is not None and single_col < 10 and digits[-1] == str(single_col):
            # Phased-array single-column excitation like S1011 / S1501 -> (101, 1) / (150, 1).
            i = int(digits[:-1])
            if i >= 1:
                return prefix, i, single_col
        i, j = int(digits[:2]), int(digits[2:])
        return (prefix, i, j) if i >= 1 and j >= 1 else None
    if length == 3:
        # Ambiguous between (d[0:2], d[2]) and (d[0], d[1:3])
        c1 = (int(digits[:2]), int(digits[2]))
        c2 = (int(digits[0]), int(digits[1:]))
        valid1 = c1[0] >= 1 and c1[1] >= 1
        valid2 = c2[0] >= 1 and c2[1] >= 1
        if single_col is not None:
            if valid1 and c1[1] == single_col and not (valid2 and c2[1] == single_col):
                return prefix, c1[0], c1[1]
            if valid2 and c2[1] == single_col and not (valid1 and c1[1] == single_col):
                return prefix, c2[0], c2[1]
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
    if length > 4:
        if single_col is not None:
            col_str = str(single_col)
            if digits.endswith(col_str) and len(digits) > len(col_str):
                i = int(digits[: -len(col_str)])
                if i >= 1:
                    return prefix, i, single_col
        if length % 2 == 0:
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


def _infer_single_col(names: list[str]) -> int | None:
    """Detect phased-array single-column excitation headers like ``re_S11..re_S1501``.

    Returns the shared single-digit excitation column ``j`` (e.g. ``1``) when
    every compact column shares the same trailing digit and any underscore
    column agrees on ``j``, with at least two distinct ``i`` indices. If all
    4-digit columns are zero-padded ``..01`` (e.g. ``S0101..S1501``), returns
    ``None`` so 4-digit strings keep their ``(2, 2)`` split.
    """
    sep_j: set[int] = set()
    sep_i: set[int] = set()
    compact_digits: list[str] = []
    for name in names:
        cleaned = name.strip()
        m_sep = _PORT_COLUMN_SEP.match(cleaned)
        if m_sep:
            sep_i.add(int(m_sep.group(2)))
            sep_j.add(int(m_sep.group(3)))
            continue
        m_cmp = _PORT_COLUMN_COMPACT.match(cleaned)
        if m_cmp and len(m_cmp.group(2)) >= 2:
            compact_digits.append(m_cmp.group(2))
    if not compact_digits:
        return None
    # Distinguish zero-padded 4-digit S0101..S1501 (all ending in "01" with length 4)
    # from unpadded phased-array S11..S101..S1501 (has length 2/3 or non-"01" endings).
    four_digit = [d for d in compact_digits if len(d) == 4]
    has_len2_or_3 = any(len(d) in (2, 3) for d in compact_digits)
    if four_digit and not has_len2_or_3 and all(d[2:] == "01" for d in four_digit):
        return None
    trailing = {d[-1] for d in compact_digits}
    if len(trailing) != 1:
        return None
    col_digit = next(iter(trailing))
    if col_digit == "0":
        return None
    col_j = int(col_digit)
    if sep_j and sep_j != {col_j}:
        return None
    if four_digit and all(d[2] == "0" for d in four_digit) and not any(len(d) == 3 for d in compact_digits):
        return None
    distinct_i = {int(d[:-1]) for d in compact_digits if d[:-1]} | sep_i
    if len(distinct_i) >= 2 and all(i >= 1 for i in distinct_i):
        return col_j
    return None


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
        single_col = _infer_single_col(names[1:])
        hint = _infer_port_hint(names[1:])
        for name in names[1:]:
            parsed = parse_port_column(name, n_ports_hint=hint, single_col=single_col)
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

    Returns ``s11``/``s21`` (and any other complete ``re_Sij/im_Sij`` pairs present
    in partial-port CSVs) with min/max dB and ``bw_10db`` span on diagonal terms.
    """
    with open(path, encoding="utf-8-sig", errors="replace", newline="") as handle:
        header = handle.readline()
        names = [name.strip() for name in header.strip().split(",")]
        if not is_sparams_header(names):
            return None
        single_col = _infer_single_col(names[1:])
        hint = _infer_port_hint(names[1:])
        re_cols: dict[tuple[int, int], int] = {}
        im_cols: dict[tuple[int, int], int] = {}
        for idx, name in enumerate(names):
            parsed = parse_port_column(name, n_ports_hint=hint, single_col=single_col)
            if parsed is None:
                continue
            prefix, i, j = parsed
            if prefix == "re":
                re_cols[(i, j)] = idx
            elif prefix == "im":
                im_cols[(i, j)] = idx

        pairs: dict[tuple[int, int], tuple[int, int]] = {
            ij: (re_cols[ij], im_cols[ij])
            for ij in sorted(set(re_cols) & set(im_cols))
        }
        if not pairs:
            return None

        max_idx = max(idx for pair in pairs.values() for idx in pair)
        mins: dict[tuple[int, int], tuple[float, float]] = {}
        maxs: dict[tuple[int, int], tuple[float, float]] = {}
        bws: dict[tuple[int, int], list[float]] = {}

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
            for ij, (re_idx, im_idx) in pairs.items():
                try:
                    re_v = float(cells[re_idx])
                    im_v = float(cells[im_idx])
                except ValueError:
                    continue
                if not (math.isfinite(re_v) and math.isfinite(im_v)):
                    continue
                sq = re_v * re_v + im_v * im_v
                cur_min = mins.get(ij)
                if cur_min is None or sq < cur_min[0]:
                    mins[ij] = (sq, freq)
                cur_max = maxs.get(ij)
                if cur_max is None or sq > cur_max[0]:
                    maxs[ij] = (sq, freq)
                if ij[0] == ij[1] and sq <= 0.1:  # <= -10 dB
                    cur_bw = bws.get(ij)
                    if cur_bw is None:
                        bws[ij] = [freq, freq]
                    else:
                        cur_bw[0] = min(cur_bw[0], freq)
                        cur_bw[1] = max(cur_bw[1], freq)

    n_ports = max(max(i, j) for i, j in pairs)
    out: dict[str, Any] = {}
    for ij in sorted(mins):
        i, j = ij
        key = f"s{i}_{j}" if n_ports >= 10 else f"s{i}{j}"
        info: dict[str, Any] = {
            "min_db": _json_db(mins[ij][0]),
            "f_at_min_hz": mins[ij][1],
            "max_db": _json_db(maxs[ij][0]),
            "f_at_max_hz": maxs[ij][1],
        }
        bw = bws.get(ij)
        if bw is not None:
            info["bw_10db"] = {
                "low_hz": bw[0],
                "high_hz": bw[1],
                "span_hz": round(bw[1] - bw[0], 6),
            }
        out[key] = info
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
