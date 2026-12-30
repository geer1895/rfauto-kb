"""Compact S-parameter waveform signatures for mask and curve similarity search.

Pure stdlib implementation with optional ``numpy`` acceleration for resampling
and RMSE evaluation. All stored blobs use little-endian IEEE 754 float32 via
:class:`array.array`.

Every value computed here (resampled bins, extrema, -10 dB bandwidth, mask
margins/violations, similarity scores) is derived from the recorded frequency
sweep and marked with ``derived=True``.
"""

from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import sys
from array import array
from collections import deque
from collections.abc import Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any

from .readers.sparams_csv import (
    _infer_port_hint,
    _infer_single_col,
    detect_vna_csv_dialect_from_stream,
    is_vna_end_marker,
    parse_freq_column,
    parse_vna_column,
    split_vna_row,
)
from .readers.touchstone import (
    _FREQ_MULTIPLIER,
    _MAX_BYTES,
    TouchstoneInfo,
    _detect_1x_layout,
    iter_points_1x,
    iter_points_2x,
    parse_touchstone_stream,
    ports_from_name,
)
from .store import Store, utcnow

DEFAULT_BINS = 64

_DERIVED_METHOD = "linear_resample_float32"
_SIMILARITY_SCALE_DB = 5.0
_NOTE_PREFIX = "note:"
_HINT_KINDS = frozenset({"design_run", "design_note", "rule", "em_project"})
_DB_FLOOR = 1e-12
_PWR_FLOOR = 1e-24
_ZERO_DB_FLOOR = 20.0 * math.log10(_DB_FLOOR)  # -240.0 dB exact-zero clamp matching _PWR_FLOOR


def _to_power_db_float(value: Any) -> float | None:
    """Convert dB value to float, clamping exact zeros (``-inf``) to ``_ZERO_DB_FLOOR``."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if math.isfinite(num):
        return num
    if num == -math.inf:
        return _ZERO_DB_FLOOR
    return None
_DEFAULT_OPTION = {
    "freq_unit": "GHZ",
    "parameter": "S",
    "format": "MA",
    "reference_impedance_comment": "50",
}
_TOUCHSTONE_EXT_RE = re.compile(r"^s[1-9]\d*p$")


def is_touchstone_ext(ext: str) -> bool:
    """Return True for any Touchstone extension (.sNp, .snp, .ts) including .s5p+."""
    norm = ext.lstrip(".").lower()
    return norm in ("snp", "ts") or bool(_TOUCHSTONE_EXT_RE.fullmatch(norm))


_TS_EXTS = frozenset({"s1p", "s2p", "s3p", "s4p", "s5p", "s6p", "s7p", "s8p", "snp", "ts"})

_SUFFIX_COL = re.compile(
    r"^s(\d+)_?(\d+)_(db|re|im|mag|ang|deg|phase|ph)$",
    re.IGNORECASE,
)
_SUFFIX_COL_SEP = re.compile(
    r"^s(\d+)_(\d+)_(db|re|im|mag|ang|deg|phase|ph)$",
    re.IGNORECASE,
)
_FUNC_COL = re.compile(
    r"^(db|re|im|mag|ang|ang_deg|ang_rad|phase|ph)\s*\(\s*s\s*\(?\s*(\d+)\s*[,_]?\s*(\d+)\s*\)?\s*\)",
    re.IGNORECASE,
)
_BRACKET_COL = re.compile(
    r"^s\s*\(?\s*(\d+)\s*[,_]?\s*(\d+)\s*\)?\s*\[\s*(db|re|im|mag|deg|rad|ang|phase)\s*\]$",
    re.IGNORECASE,
)


def _get_numpy() -> Any | None:
    """Return numpy if installed, otherwise ``None`` (pure-stdlib fallback)."""
    try:
        import numpy as np
    except ImportError:
        return None
    return np


def encode_f32(vals: Sequence[float] | None) -> bytes | None:
    """Encode a float sequence as a little-endian IEEE 754 float32 BLOB."""
    if vals is None:
        return None
    seq = [float(v) for v in vals]
    if not seq:
        return None
    arr = array("f", seq)
    if sys.byteorder != "little":
        arr.byteswap()
    return arr.tobytes()


def decode_f32(blob: bytes | memoryview | None) -> list[float] | None:
    """Decode a little-endian IEEE 754 float32 BLOB back to a list of floats."""
    if blob is None:
        return None
    buf = bytes(blob)
    if not buf or len(buf) % 4 != 0:
        return None
    arr = array("f")
    arr.frombytes(buf)
    if sys.byteorder != "little":
        arr.byteswap()
    return list(arr)


def _to_finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def unwrap_phase(phases_rad: Sequence[float]) -> list[float]:
    """Unwrap phase angles (radians) by removing 2*pi discontinuities (pure Python).

    Non-finite entries are preserved in place without corrupting subsequent
    finite samples.
    """
    if not phases_rad:
        return []
    two_pi = 2.0 * math.pi
    out: list[float] = []
    prev_raw: float | None = None
    prev_unwrapped: float | None = None
    for raw in phases_rad:
        cur = float(raw)
        if not math.isfinite(cur):
            out.append(cur)
            continue
        if prev_raw is None or prev_unwrapped is None:
            out.append(cur)
            prev_raw = cur
            prev_unwrapped = cur
            continue
        delta = cur - prev_raw
        wrapped = ((delta + math.pi) % two_pi) - math.pi
        if wrapped == -math.pi and delta > 0.0:
            wrapped = math.pi
        cur_u = prev_unwrapped + wrapped
        out.append(cur_u)
        prev_raw = cur
        prev_unwrapped = cur_u
    return out


def _clean_power_series(
    freqs_hz: Sequence[float],
    db_values: Sequence[float],
) -> tuple[list[float], list[float], list[float]] | None:
    """Clean a dB magnitude trace, deduplicating duplicates in linear power domain.

    Returns ``(freqs_hz, db_values, power_values)``.
    """
    if len(freqs_hz) != len(db_values):
        return None
    pairs: list[tuple[float, float]] = []
    for f_raw, db_raw in zip(freqs_hz, db_values, strict=True):
        f = _to_finite_float(f_raw)
        db = _to_power_db_float(db_raw)
        if f is not None and db is not None:
            pairs.append((f, db))
    if len(pairs) < 2:
        return None
    pairs.sort(key=lambda item: item[0])

    xs: list[float] = []
    db_ys: list[float] = []
    pwr_ys: list[float] = []
    idx = 0
    total = len(pairs)
    while idx < total:
        freq = pairs[idx][0]
        pwr_acc = 10.0 ** (pairs[idx][1] / 10.0)
        count = 1
        idx += 1
        while idx < total and pairs[idx][0] == freq:
            pwr_acc += 10.0 ** (pairs[idx][1] / 10.0)
            count += 1
            idx += 1
        mean_pwr = pwr_acc / count
        xs.append(freq)
        pwr_ys.append(mean_pwr)
        db_ys.append(10.0 * math.log10(max(mean_pwr, _PWR_FLOOR)))

    if len(xs) < 2 or xs[-1] <= xs[0]:
        return None
    return xs, db_ys, pwr_ys


def _clean_complex_series(
    freqs_hz: Sequence[float],
    db_values: Sequence[float],
    phase_rad: Sequence[float],
) -> tuple[list[float], list[float], list[float], list[float], list[float]] | None:
    """Clean a complex trace, deduplicating repeated frequencies in linear (re, im) domain.

    Returns ``(freqs_hz, re_vals, im_vals, db_vals, unwrapped_phase_rad)``.
    """
    if len(freqs_hz) != len(db_values) or len(freqs_hz) != len(phase_rad):
        return None
    triples: list[tuple[float, float, float]] = []
    for f_raw, db_raw, ph_raw in zip(freqs_hz, db_values, phase_rad, strict=True):
        f = _to_finite_float(f_raw)
        db = _to_power_db_float(db_raw)
        ph = _to_finite_float(ph_raw)
        if f is not None and db is not None and ph is not None:
            mag = 10.0 ** (db / 20.0)
            triples.append((f, mag * math.cos(ph), mag * math.sin(ph)))
    if len(triples) < 2:
        return None
    triples.sort(key=lambda item: item[0])

    xs: list[float] = []
    res: list[float] = []
    ims: list[float] = []
    dbs: list[float] = []
    phs: list[float] = []
    idx = 0
    total = len(triples)
    while idx < total:
        freq = triples[idx][0]
        re_acc = triples[idx][1]
        im_acc = triples[idx][2]
        count = 1
        idx += 1
        while idx < total and triples[idx][0] == freq:
            re_acc += triples[idx][1]
            im_acc += triples[idx][2]
            count += 1
            idx += 1
        re_avg = re_acc / count
        im_avg = im_acc / count
        mag = math.hypot(re_avg, im_avg)
        xs.append(freq)
        res.append(re_avg)
        ims.append(im_avg)
        dbs.append(20.0 * math.log10(max(mag, _DB_FLOOR)))
        phs.append(math.atan2(im_avg, re_avg))

    if len(xs) < 2 or xs[-1] <= xs[0]:
        return None
    return xs, res, ims, dbs, unwrap_phase(phs)


def _clean_phase_only_series(
    freqs_hz: Sequence[float],
    phase_rad: Sequence[float],
) -> tuple[list[float], list[float]] | None:
    """Clean a phase-only trace using circular mean on duplicates, then unwrap."""
    if len(freqs_hz) != len(phase_rad):
        return None
    pairs: list[tuple[float, float]] = []
    for f_raw, ph_raw in zip(freqs_hz, phase_rad, strict=True):
        f = _to_finite_float(f_raw)
        ph = _to_finite_float(ph_raw)
        if f is not None and ph is not None:
            pairs.append((f, ph))
    if len(pairs) < 2:
        return None
    pairs.sort(key=lambda item: item[0])

    xs: list[float] = []
    phs: list[float] = []
    idx = 0
    total = len(pairs)
    while idx < total:
        freq = pairs[idx][0]
        c_acc = math.cos(pairs[idx][1])
        s_acc = math.sin(pairs[idx][1])
        idx += 1
        while idx < total and pairs[idx][0] == freq:
            c_acc += math.cos(pairs[idx][1])
            s_acc += math.sin(pairs[idx][1])
            idx += 1
        xs.append(freq)
        phs.append(math.atan2(s_acc, c_acc))

    if len(xs) < 2 or xs[-1] <= xs[0]:
        return None
    return xs, unwrap_phase(phs)


def _linspace(lo: float, hi: float, n: int) -> list[float]:
    if n <= 1:
        return [lo]
    step = (hi - lo) / (n - 1)
    grid = [lo + i * step for i in range(n - 1)]
    grid.append(hi)
    return grid


def _linear_resample(
    xs: list[float],
    ys: list[float],
    target_xs: list[float],
    np: Any | None = None,
    *,
    left: float = math.nan,
    right: float = math.nan,
) -> list[float]:
    """Linearly interpolate ``(xs, ys)`` at ``target_xs`` without extrapolating out of range.

    Values outside ``[xs[0], xs[-1]]`` return ``left``/``right`` (default ``NaN``).
    """
    if not xs or not ys:
        return [math.nan for _ in target_xs]
    x_lo, x_hi = xs[0], xs[-1]
    tol = max(1e-12 * max(abs(x_lo), abs(x_hi), 1.0), 1e-12)
    if np is not None:
        arr = np.interp(target_xs, xs, ys, left=left, right=right)
        out_np: list[float] = [float(v) for v in arr.tolist()]
        for i, tx in enumerate(target_xs):
            if tx < x_lo and tx >= x_lo - tol:
                out_np[i] = float(ys[0])
            elif tx > x_hi and tx <= x_hi + tol:
                out_np[i] = float(ys[-1])
        return out_np
    out: list[float] = []
    n = len(xs)
    j = 0
    for tx in target_xs:
        if tx < x_lo - tol:
            out.append(left)
            continue
        if tx <= x_lo:
            out.append(ys[0])
            continue
        if tx > x_hi + tol:
            out.append(right)
            continue
        if tx >= x_hi:
            out.append(ys[-1])
            continue
        if tx < xs[j]:
            j = 0
        while j < n - 2 and xs[j + 1] < tx:
            j += 1
        x0, x1 = xs[j], xs[j + 1]
        y0, y1 = ys[j], ys[j + 1]
        if x1 <= x0:
            out.append(y1)
        else:
            t = (tx - x0) / (x1 - x0)
            out.append(y0 + t * (y1 - y0))
    return out


def _finite_segments(
    xs: list[float],
    vals: list[float],
) -> list[tuple[list[float], list[float]]]:
    """Split a series into contiguous finite segments so interpolation never crosses NaN gaps."""
    segs: list[tuple[list[float], list[float]]] = []
    cur_x: list[float] = []
    cur_y: list[float] = []
    for x, y in zip(xs, vals, strict=True):
        if math.isfinite(x) and math.isfinite(y):
            cur_x.append(x)
            cur_y.append(y)
        else:
            if cur_x:
                segs.append((cur_x, cur_y))
                cur_x, cur_y = [], []
    if cur_x:
        segs.append((cur_x, cur_y))
    return segs


def _bandwidth_below_db(
    freqs_ghz: list[float],
    values_db: list[float],
    threshold_db: float = -10.0,
) -> float:
    """Total frequency span (GHz) where a curve stays at or below ``threshold_db``.

    Uses linear interpolation at threshold crossings between adjacent points.
    """
    if len(freqs_ghz) < 2:
        return 0.0
    bw = 0.0
    for i in range(len(freqs_ghz) - 1):
        f0, f1 = freqs_ghz[i], freqs_ghz[i + 1]
        y0, y1 = values_db[i], values_db[i + 1]
        if f1 <= f0 or not (math.isfinite(y0) and math.isfinite(y1)):
            continue
        b0 = y0 <= threshold_db
        b1 = y1 <= threshold_db
        if b0 and b1:
            bw += f1 - f0
        elif b0 and not b1:
            t = (threshold_db - y0) / (y1 - y0)
            bw += t * (f1 - f0)
        elif not b0 and b1:
            t = (threshold_db - y0) / (y1 - y0)
            bw += (1.0 - t) * (f1 - f0)
    return round(bw, 6)


def _bin_envelope_db(
    xs_hz: list[float],
    ys_db: list[float],
    f_min_hz: float,
    f_max_hz: float,
    n_bins: int,
) -> tuple[list[float | None], list[float | None]]:
    """Compute exact per-bin ``(min_bins_db, max_bins_db)`` envelopes over ``[f_min_hz, f_max_hz]``.

    Bin ``b`` owns the closed interval ``[max(f_min, c_b - step/2), min(f_max, c_b + step/2)]``.
    Every raw sample contributes to its owning bin (capturing narrow notches/peaks),
    and every piecewise-linear segment crossing a bin boundary evaluates the exact
    boundary value in both adjacent bins (zero out-of-band smearing).
    """
    mins: list[float | None] = [None] * n_bins
    maxs: list[float | None] = [None] * n_bins
    span = f_max_hz - f_min_hz
    if not xs_hz or span <= 0.0 or n_bins < 2:
        return mins, maxs
    step = span / (n_bins - 1)

    def _update(b: int, val: float) -> None:
        if 0 <= b < n_bins and math.isfinite(val):
            cur_lo = mins[b]
            cur_hi = maxs[b]
            mins[b] = val if cur_lo is None else min(cur_lo, val)
            maxs[b] = val if cur_hi is None else max(cur_hi, val)

    def _owner_bin(fx: float) -> int:
        # Bin centers sit at f_min_hz + b * step; boundaries at (b + 0.5) * step.
        idx = math.floor((fx - f_min_hz) / step + 0.5)
        return max(0, min(n_bins - 1, idx))

    prev_x: float | None = None
    prev_y: float | None = None
    for fx, vy in zip(xs_hz, ys_db, strict=True):
        vy_c = _to_power_db_float(vy)
        if not math.isfinite(fx) or vy_c is None:
            prev_x = None
            prev_y = None
            continue
        _update(_owner_bin(fx), vy_c)
        if prev_x is not None and prev_y is not None and fx > prev_x:
            b0 = _owner_bin(prev_x)
            b1 = _owner_bin(fx)
            for b in range(min(b0, b1), max(b0, b1)):
                edge_x = f_min_hz + (b + 0.5) * step
                if prev_x <= edge_x <= fx:
                    t = (edge_x - prev_x) / (fx - prev_x)
                    edge_y = prev_y + t * (vy_c - prev_y)
                    _update(b, edge_y)
                    _update(b + 1, edge_y)
        prev_x = fx
        prev_y = vy_c
    return (
        [round(v, 4) if v is not None else None for v in mins],
        [round(v, 4) if v is not None else None for v in maxs],
    )


def _window_bin_slice(
    env_raw: Any,
    n_bins_sig: int,
    row_lo: float,
    row_hi: float,
    win_lo: float,
    win_hi: float,
) -> list[float] | None:
    """Return finite envelope values for all bins whose owning interval overlaps ``[win_lo, win_hi]``."""
    if not isinstance(env_raw, list) or len(env_raw) != n_bins_sig or n_bins_sig < 2:
        return None
    row_span = row_hi - row_lo
    if row_span <= 0.0:
        return None
    step_ghz = row_span / (n_bins_sig - 1)
    tol = max(1e-12, 1e-12 * max(abs(row_lo), abs(row_hi), 1.0))
    # Bin b owns [row_lo + (b - 0.5)*step, row_lo + (b + 0.5)*step].
    b_lo = max(0, min(n_bins_sig - 1, math.floor((win_lo - row_lo) / step_ghz + 0.5 + tol)))
    b_hi = max(0, min(n_bins_sig - 1, math.ceil((win_hi - row_lo) / step_ghz - 0.5 - tol)))
    if b_hi < b_lo:
        b_hi = b_lo
    vals = [v for item in env_raw[b_lo : b_hi + 1] if (v := _to_finite_float(item)) is not None]
    return vals if vals else None


def extract_waveform_signature(
    freqs_hz: Sequence[float],
    s11_db: Sequence[float] | None = None,
    s21_db: Sequence[float] | None = None,
    s11_phase_rad: Sequence[float] | None = None,
    *,
    n_ports: int = 2,
    n_bins: int = DEFAULT_BINS,
) -> dict[str, Any] | None:
    """Build a compact resampled waveform signature dict from frequency-domain arrays.

    - Deduplicates repeated frequencies in **linear complex domain** ``(re, im)``
      when phase is paired with dB, or **linear power domain** ``10**(dB/10)``
      when only magnitude (dB) is present — never arithmetic dB averaging.
    - Unwraps phase (2*pi) before resampling.
    - Leaves non-overlapping out-of-range bins as ``NaN`` rather than clamping edges.
    """
    if isinstance(n_bins, bool) or not isinstance(n_bins, int) or n_bins < 2:
        return None
    if isinstance(n_ports, bool) or not isinstance(n_ports, int) or n_ports < 1:
        return None
    if s11_db is None and s21_db is None and s11_phase_rad is None:
        return None

    freqs_list = list(freqs_hz)
    if len(freqs_list) < 2:
        return None
    for seq in (s11_db, s21_db, s11_phase_rad):
        if seq is not None and len(seq) != len(freqs_list):
            return None

    s11_complex = (
        _clean_complex_series(freqs_list, list(s11_db), list(s11_phase_rad))
        if (s11_db is not None and s11_phase_rad is not None)
        else None
    )
    s11_power = (
        None
        if s11_complex is not None
        else (_clean_power_series(freqs_list, list(s11_db)) if s11_db is not None else None)
    )
    s21_power = _clean_power_series(freqs_list, list(s21_db)) if s21_db is not None else None
    s11_phase_only = (
        None
        if s11_complex is not None
        else (_clean_phase_only_series(freqs_list, list(s11_phase_rad)) if s11_phase_rad is not None else None)
    )

    span_lists: list[list[float]] = []
    if s11_complex is not None:
        span_lists.append(s11_complex[0])
    elif s11_power is not None:
        span_lists.append(s11_power[0])
    if s21_power is not None:
        span_lists.append(s21_power[0])
    if s11_phase_only is not None:
        span_lists.append(s11_phase_only[0])

    if not span_lists:
        return None

    f_min_hz = min(xs[0] for xs in span_lists)
    f_max_hz = max(xs[-1] for xs in span_lists)
    if not (math.isfinite(f_min_hz) and math.isfinite(f_max_hz)) or f_max_hz <= f_min_hz:
        return None

    np = _get_numpy()
    target_hz = _linspace(f_min_hz, f_max_hz, n_bins)

    resampled_s11: list[float] | None = None
    resampled_s21: list[float] | None = None
    resampled_ph: list[float] | None = None

    if s11_complex is not None:
        xs11, _re11, _im11, ys11_db, ph11_u = s11_complex
        p11 = [10.0 ** (db / 10.0) for db in ys11_db]
        p_rs = _linear_resample(xs11, p11, target_hz, np=np)
        resampled_s11 = [
            10.0 * math.log10(max(p, _PWR_FLOOR)) if math.isfinite(p) else math.nan
            for p in p_rs
        ]
        resampled_ph = _linear_resample(xs11, ph11_u, target_hz, np=np)
    else:
        if s11_power is not None:
            xs11, ys11_db, p11 = s11_power
            p_rs = _linear_resample(xs11, p11, target_hz, np=np)
            resampled_s11 = [
                10.0 * math.log10(max(p, _PWR_FLOOR)) if math.isfinite(p) else math.nan
                for p in p_rs
            ]
        if s11_phase_only is not None:
            xph, ph_u = s11_phase_only
            resampled_ph = _linear_resample(xph, ph_u, target_hz, np=np)

    if s21_power is not None:
        xs21, ys21_db, p21 = s21_power
        p_rs = _linear_resample(xs21, p21, target_hz, np=np)
        resampled_s21 = [
            10.0 * math.log10(max(p, _PWR_FLOOR)) if math.isfinite(p) else math.nan
            for p in p_rs
        ]

    n_points = max(len(xs) for xs in span_lists)
    f_min_ghz = f_min_hz / 1e9
    f_max_ghz = f_max_hz / 1e9

    s11_min_db: float | None = None
    s11_max_db: float | None = None
    s11_min_freq_ghz: float | None = None
    s11_bw_10db_ghz: float | None = None
    s11_max_bins_db: list[float | None] | None = None
    if s11_complex is not None:
        xs11_m, _, _, ys11_m, _ = s11_complex
        min_idx = min(range(len(ys11_m)), key=lambda i: ys11_m[i])
        s11_min_db = round(ys11_m[min_idx], 4)
        s11_max_db = round(max(ys11_m), 4)
        s11_min_freq_ghz = round(xs11_m[min_idx] / 1e9, 6)
        s11_bw_10db_ghz = _bandwidth_below_db([x / 1e9 for x in xs11_m], ys11_m, -10.0)
        _, s11_max_bins_db = _bin_envelope_db(xs11_m, ys11_m, f_min_hz, f_max_hz, n_bins)
    elif s11_power is not None:
        xs11_m, ys11_m, _ = s11_power
        min_idx = min(range(len(ys11_m)), key=lambda i: ys11_m[i])
        s11_min_db = round(ys11_m[min_idx], 4)
        s11_max_db = round(max(ys11_m), 4)
        s11_min_freq_ghz = round(xs11_m[min_idx] / 1e9, 6)
        s11_bw_10db_ghz = _bandwidth_below_db([x / 1e9 for x in xs11_m], ys11_m, -10.0)
        _, s11_max_bins_db = _bin_envelope_db(xs11_m, ys11_m, f_min_hz, f_max_hz, n_bins)

    s21_max_db: float | None = None
    s21_min_db: float | None = None
    s21_min_bins_db: list[float | None] | None = None
    s21_max_bins_db: list[float | None] | None = None
    if s21_power is not None:
        xs21_m, ys21_m, _ = s21_power
        s21_max_db = round(max(ys21_m), 4)
        s21_min_db = round(min(ys21_m), 4)
        s21_min_bins_db, s21_max_bins_db = _bin_envelope_db(xs21_m, ys21_m, f_min_hz, f_max_hz, n_bins)

    meta: dict[str, Any] = {
        "s11_min_db": s11_min_db,
        "s11_max_db": s11_max_db,
        "s11_min_freq_ghz": s11_min_freq_ghz,
        "s11_bw_10db_ghz": s11_bw_10db_ghz,
        "s21_max_db": s21_max_db,
        "s21_min_db": s21_min_db,
        "derived": True,
        "derived_method": _DERIVED_METHOD,
    }
    if s11_max_bins_db is not None:
        meta["s11_max_bins_db"] = s11_max_bins_db
    if s21_min_bins_db is not None:
        meta["s21_min_bins_db"] = s21_min_bins_db
    if s21_max_bins_db is not None:
        meta["s21_max_bins_db"] = s21_max_bins_db

    return {
        "n_ports": n_ports,
        "f_min_ghz": float(f_min_ghz),
        "f_max_ghz": float(f_max_ghz),
        "n_points": int(n_points),
        "n_bins": int(n_bins),
        "s11_db": resampled_s11,
        "s21_db": resampled_s21,
        "s11_phase_rad": resampled_ph,
        "meta": meta,
    }


def store_signature(
    store: Store,
    asset_id: str,
    sig: dict[str, Any],
    *,
    kind: str = "s_param",
) -> None:
    """Insert or update a waveform signature row in ``waveform_signatures``."""
    meta = sig.get("meta") if isinstance(sig.get("meta"), dict) else {}
    store.conn.execute(
        "INSERT INTO waveform_signatures "
        "(asset_id, kind, n_ports, f_min_ghz, f_max_ghz, n_points, n_bins, "
        "s11_db, s21_db, s11_phase_rad, meta_json, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(asset_id) DO UPDATE SET "
        "kind = excluded.kind, "
        "n_ports = excluded.n_ports, "
        "f_min_ghz = excluded.f_min_ghz, "
        "f_max_ghz = excluded.f_max_ghz, "
        "n_points = excluded.n_points, "
        "n_bins = excluded.n_bins, "
        "s11_db = excluded.s11_db, "
        "s21_db = excluded.s21_db, "
        "s11_phase_rad = excluded.s11_phase_rad, "
        "meta_json = excluded.meta_json, "
        "updated_at = excluded.updated_at",
        (
            str(asset_id),
            str(kind),
            int(sig["n_ports"]),
            float(sig["f_min_ghz"]),
            float(sig["f_max_ghz"]),
            int(sig["n_points"]),
            int(sig["n_bins"]),
            encode_f32(sig.get("s11_db")),
            encode_f32(sig.get("s21_db")),
            encode_f32(sig.get("s11_phase_rad")),
            json.dumps(meta, ensure_ascii=False),
            utcnow(),
        ),
    )


def _pair_to_db_phase(first: float, second: float, data_format: str) -> tuple[float, float]:
    """Convert a Touchstone data pair in ``RI``, ``MA``, or ``DB`` to ``(db, phase_rad)``."""
    fmt = data_format.upper()
    if fmt == "DB":
        return float(first), math.radians(float(second))
    if fmt == "MA":
        mag = float(first)
        ang_rad = math.radians(float(second))
        if mag < 0 or not math.isfinite(mag):
            return math.nan, ang_rad
        db = 20.0 * math.log10(max(mag, _DB_FLOOR))
        return db, ang_rad
    if fmt == "RI":
        re_val = float(first)
        im_val = float(second)
        if not (math.isfinite(re_val) and math.isfinite(im_val)):
            return math.nan, math.nan
        mag = math.hypot(re_val, im_val)
        db = 20.0 * math.log10(max(mag, _DB_FLOOR))
        return db, math.atan2(im_val, re_val)
    return math.nan, math.nan


def load_touchstone_curves(path: str | Path) -> dict[str, Any]:
    """Load S11/S21 (and S11 phase) from Touchstone 1.0/2.0 via ``readers.touchstone``.

    Raises ``ValueError`` for non-S parameter files (Y/Z/G/H), missing files,
    or unreadable/malformed Touchstone content.
    """
    file_path = Path(path)
    if not file_path.is_file():
        raise ValueError(f"Touchstone file not found: {file_path}")
    try:
        with open(file_path, "rb") as handle:
            raw = handle.read(_MAX_BYTES)
    except OSError as exc:
        raise ValueError(f"cannot read Touchstone file {file_path.name}: {exc}") from exc

    from .textutil import decode_touchstone_bytes

    text = decode_touchstone_bytes(raw)

    hint = ports_from_name(file_path.name)
    parsed = parse_touchstone_stream(text, n_ports_hint=hint)
    option = parsed.get("option") or dict(_DEFAULT_OPTION)
    parameter = str(option.get("parameter") or "S").upper()
    data_format = str(option.get("format") or "MA").upper()
    freq_unit = str(option.get("freq_unit") or "GHZ").upper()

    if parameter != "S":
        raise ValueError(
            f"unsupported Touchstone parameter type {parameter!r} in {file_path.name} (expected 'S')"
        )
    if data_format not in ("DB", "MA", "RI"):
        raise ValueError(
            f"unsupported Touchstone data format {data_format!r} in {file_path.name}"
        )
    freq_mult = _FREQ_MULTIPLIER.get(freq_unit, 1.0)

    if parsed.get("version_2"):
        point_iter_fn = lambda: iter_points_2x(parsed)[0]  # noqa: E731
        _tmp_iter, meta2 = iter_points_2x(parsed)
        if not meta2.get("assembled") or not meta2.get("n_ports"):
            raise ValueError(f"cannot assemble Touchstone 2.0 matrix in {file_path.name}")
        n_ports = int(meta2["n_ports"])
        del _tmp_iter
    else:
        rows = parsed.get("network_rows") or []
        if not rows:
            raise ValueError(f"no network data rows in {file_path.name}")
        n_ports_opt, _lines, _guessed, filler_rows, _noise = _detect_1x_layout(rows, hint)
        if n_ports_opt is None:
            raise ValueError(f"cannot infer port count from Touchstone file {file_path.name}")
        n_ports = int(n_ports_opt)
        info = TouchstoneInfo(
            n_ports=n_ports,
            n_ports_from_name=hint,
            freq_unit=freq_unit,
            freq_multiplier=freq_mult,
            parameter=parameter,
            data_format=data_format,
            columns=len(rows[0]),
            version_2=False,
        )
        parsed["_filler_rows"] = filler_rows
        point_iter_fn = lambda: iter_points_1x(parsed, info)[0]  # noqa: E731

    from .waveform_features import _port_pair_from_key, _s_key, detect_port_roles

    port_names = dict(parsed.get("port_names") or {})
    is_renormalized = parsed.get("is_renormalized")

    # Fast energy pre-pass for multiport role detection (only when N >= 3).
    mean_pwr_samples: dict[str, list[complex]] = {}
    if n_ports >= 3 and n_ports <= 16:
        pwr_sum: dict[str, float] = {}
        pwr_cnt: dict[str, int] = {}
        for freq_hz, names, pairs in point_iter_fn():
            if not math.isfinite(freq_hz):
                continue
            for n_raw, pair in zip(names, pairs, strict=True):
                k = n_raw.lower()
                db_v, ph_v = _pair_to_db_phase(pair[0], pair[1], data_format)
                if math.isfinite(db_v) and math.isfinite(ph_v):
                    mag = 10.0 ** (db_v / 20.0)
                    pwr_sum[k] = pwr_sum.get(k, 0.0) + mag * mag
                    pwr_cnt[k] = pwr_cnt.get(k, 0) + 1
        for k, cnt in pwr_cnt.items():
            if cnt > 0:
                rms = math.sqrt(pwr_sum[k] / cnt)
                mean_pwr_samples[k] = [complex(rms, 0.0)]

    roles = detect_port_roles(n_ports, mean_pwr_samples, port_names=port_names)
    input_port = int(roles["input_port"])
    output_ports = [int(p) for p in roles["output_ports"]]
    isolated_ports = [int(p) for p in roles["isolated_ports"]]
    device_role = str(roles["device_role"])
    port_role_source = str(roles["port_role_source"])

    main_out: int | None = None
    if output_ports:
        main_out = output_ports[0]
        if len(output_ports) >= 2 and device_role == "coupler" and mean_pwr_samples:
            def _arm_pwr(po: int) -> float:
                for cand_k in (_s_key(po, input_port), _s_key(input_port, po)):
                    vals = mean_pwr_samples.get(cand_k)
                    if vals:
                        return abs(vals[0]) ** 2
                return -1.0

            main_out = max(output_ports, key=lambda po: (_arm_pwr(po), -po))
    elif n_ports >= 2:
        main_out = 2 if input_port != 2 else 1

    s11_channel = _s_key(input_port, input_port)
    s21_channel = _s_key(main_out, input_port) if main_out is not None else None
    s11_keys = (s11_channel, f"s{input_port}_{input_port}")
    s21_keys = (
        (
            _s_key(main_out, input_port),
            f"s{main_out}_{input_port}",
            _s_key(input_port, main_out),
            f"s{input_port}_{main_out}",
        )
        if main_out is not None
        else ()
    )
    _ = _port_pair_from_key

    freqs_hz: list[float] = []
    s11_db: list[float] = []
    s11_phase_rad: list[float] = []
    s21_db: list[float] = []
    saw_s11 = False
    saw_s21 = False

    for freq_hz, names, pairs in point_iter_fn():
        if not math.isfinite(freq_hz):
            continue
        by_name = {n.lower(): p for n, p in zip(names, pairs, strict=True)}
        p11 = next((by_name[k] for k in s11_keys if k in by_name), None)
        p21 = next((by_name[k] for k in s21_keys if k in by_name), None) if main_out is not None else None
        if p11 is None and p21 is None:
            continue
        freqs_hz.append(float(freq_hz))
        if p11 is not None:
            saw_s11 = True
            db11, ph11 = _pair_to_db_phase(p11[0], p11[1], data_format)
            s11_db.append(db11)
            s11_phase_rad.append(ph11)
        else:
            s11_db.append(math.nan)
            s11_phase_rad.append(math.nan)
        if p21 is not None:
            saw_s21 = True
            db21, _ = _pair_to_db_phase(p21[0], p21[1], data_format)
            s21_db.append(db21)
        else:
            s21_db.append(math.nan)

    if len(freqs_hz) < 2 or not (saw_s11 or saw_s21):
        raise ValueError(f"insufficient S-parameter points in {file_path.name}")

    result_curves: dict[str, Any] = {
        "n_ports": n_ports,
        "freqs_hz": freqs_hz,
        "s11_db": s11_db if saw_s11 else None,
        "s11_phase_rad": s11_phase_rad if saw_s11 else None,
        "s21_db": s21_db if saw_s21 else None,
        "input_port": input_port,
        "output_ports": output_ports,
        "isolated_ports": isolated_ports,
        "device_role": device_role,
        "port_names": {str(k): v for k, v in sorted(port_names.items())},
        "port_role_source": port_role_source,
        "s11_channel": s11_channel,
        "s21_channel": s21_channel,
        "derived": True,
    }
    if is_renormalized is not None:
        result_curves["is_renormalized"] = is_renormalized
    return result_curves


def _classify_csv_port_col(
    name: str,
    *,
    n_ports_hint: int | None = None,
    single_col: int | None = None,
) -> tuple[str, int, int] | None:
    """Parse any supported S-parameter CSV column name via ``readers.sparams_csv`` plus suffix/array forms.

    Returns ``(kind, i, j)`` where ``kind`` is one of ``re``, ``im``, ``db``,
    ``mag``, ``ang_deg``, ``ang_rad``.
    """
    cleaned = name.strip()
    if not cleaned:
        return None

    # 1. openEMS, Keysight PNA/ENA, and R&S ZVA/ZNB headers via readers.sparams_csv
    parsed = parse_vna_column(cleaned, n_ports_hint=n_ports_hint, single_col=single_col)
    if parsed is not None:
        return parsed

    # 2. Suffix forms (s11_db, s11_re, s21_im, s10_1_db, ...)
    for pat in (_SUFFIX_COL_SEP, _SUFFIX_COL):
        m = pat.match(cleaned)
        if m:
            i, j, kind = int(m.group(1)), int(m.group(2)), m.group(3).lower()
            if i < 1 or j < 1:
                return None
            if kind in ("re", "im", "db", "mag"):
                return kind, i, j
            if kind in ("ang", "deg"):
                return "ang_deg", i, j
            return "ang_rad", i, j

    # 3. Function-style array / HFSS forms (dB(S(1,1)), re(S11), ang_deg(S(2,1)), ...)
    m_fn = _FUNC_COL.match(cleaned)
    if m_fn:
        fn, i, j = m_fn.group(1).lower(), int(m_fn.group(2)), int(m_fn.group(3))
        if i < 1 or j < 1:
            return None
        if fn in ("re", "im", "db", "mag"):
            return fn, i, j
        if fn in ("ang", "ang_deg"):
            return "ang_deg", i, j
        return "ang_rad", i, j

    # 4. Bracket-style array forms (S11 [dB], S(2,1) [mag], ...)
    m_br = _BRACKET_COL.match(cleaned)
    if m_br:
        i, j, unit = int(m_br.group(1)), int(m_br.group(2)), m_br.group(3).lower()
        if i < 1 or j < 1:
            return None
        if unit in ("re", "im", "db", "mag"):
            return unit, i, j
        if unit in ("deg", "ang"):
            return "ang_deg", i, j
        return "ang_rad", i, j

    return None


def _detect_csv_freq_col(headers: list[str]) -> tuple[int, float | None]:
    """Return ``(col_index, scale_to_hz_or_None_if_bare)`` for a CSV frequency column."""
    for idx, col in enumerate(headers):
        parsed = parse_freq_column(col)
        if parsed is not None:
            return idx, parsed[1]
    for idx, col in enumerate(headers):
        low = col.strip().lower()
        if low in ("freq", "frequency", "f"):
            return idx, None
    return -1, None


def load_csv_sparams_curves(path: str | Path) -> dict[str, Any]:
    """Load S-parameter curves from openEMS, Keysight PNA/ENA, R&S ZVA/ZNB, or HFSS CSV.

    Reuses ``readers.sparams_csv`` dialect detection and column parsing.
    Handles partial-port CSVs such as ``freq_hz,re_S12,im_S12``.
    Raises ``ValueError`` if unreadable or not a valid S-parameter CSV.
    """
    file_path = Path(path)
    if not file_path.is_file():
        raise ValueError(f"CSV file not found: {file_path}")
    from .readers.sparams_csv import _open_vna_text

    try:
        with _open_vna_text(file_path) as handle:
            dialect = detect_vna_csv_dialect_from_stream(handle)
            if dialect is None:
                raise ValueError(f"empty CSV file: {file_path.name}")
            headers = dialect.headers
            freq_idx, freq_scale_opt = _detect_csv_freq_col(headers)
            if freq_idx < 0:
                raise ValueError(f"no frequency column found in {file_path.name}")

            non_freq = [c for i, c in enumerate(headers) if i != freq_idx]
            hint = _infer_port_hint(non_freq)
            single_col = _infer_single_col(non_freq)
            cols_by_kind: dict[str, dict[tuple[int, int], int]] = {
                "re": {},
                "im": {},
                "db": {},
                "mag": {},
                "ang_deg": {},
                "ang_rad": {},
            }
            max_port = 0
            for idx, col in enumerate(headers):
                if idx == freq_idx:
                    continue
                parsed = _classify_csv_port_col(col, n_ports_hint=hint, single_col=single_col)
                if parsed is None:
                    continue
                kind, i, j = parsed
                max_port = max(max_port, i, j)
                cols_by_kind[kind][(i, j)] = idx

            if max_port == 0:
                raise ValueError(f"no S-parameter columns found in {file_path.name}")

            def _port_sources(pair: tuple[int, int]) -> dict[str, Any]:
                return {
                    "ri": (cols_by_kind["re"].get(pair), cols_by_kind["im"].get(pair)),
                    "has_ri": pair in cols_by_kind["re"] and pair in cols_by_kind["im"],
                    "db": cols_by_kind["db"].get(pair),
                    "mag": cols_by_kind["mag"].get(pair),
                    "ang_deg": cols_by_kind["ang_deg"].get(pair),
                    "ang_rad": cols_by_kind["ang_rad"].get(pair),
                }

            src11 = _port_sources((1, 1))
            src21 = _port_sources((2, 1))
            # Support partial-port CSVs such as freq_hz,re_S12,im_S12 cleanly.
            src21_pair = (2, 1)
            has_11 = bool(src11["has_ri"] or src11["db"] is not None or src11["mag"] is not None)
            has_21 = bool(src21["has_ri"] or src21["db"] is not None or src21["mag"] is not None)
            if not has_21:
                src12 = _port_sources((1, 2))
                if src12["has_ri"] or src12["db"] is not None or src12["mag"] is not None:
                    src21 = src12
                    src21_pair = (1, 2)
                    has_21 = True
            if not (has_11 or has_21):
                raise ValueError(f"no S11/S21/S12 columns found in {file_path.name}")

            raw_freqs: list[float] = []
            s11_db: list[float] = []
            s11_phase: list[float] = []
            s21_db: list[float] = []
            saw_s11 = False
            saw_s11_phase = False
            saw_s21 = False

            def _read_channel(
                cells: list[str], src: dict[str, Any]
            ) -> tuple[float, float, bool, bool]:
                if src["has_ri"]:
                    re_i, im_i = src["ri"]
                    if len(cells) > max(re_i, im_i):
                        rv = _to_finite_float(cells[re_i])
                        iv = _to_finite_float(cells[im_i])
                        if rv is not None and iv is not None:
                            db, ph = _pair_to_db_phase(rv, iv, "RI")
                            return db, ph, True, True
                    return math.nan, math.nan, False, False
                if src["db"] is not None and len(cells) > src["db"]:
                    dv = _to_finite_float(cells[src["db"]])
                    if dv is None:
                        return math.nan, math.nan, False, False
                    if src["ang_deg"] is not None and len(cells) > src["ang_deg"]:
                        av = _to_finite_float(cells[src["ang_deg"]])
                        if av is not None:
                            return dv, math.radians(av), True, True
                    if src["ang_rad"] is not None and len(cells) > src["ang_rad"]:
                        av = _to_finite_float(cells[src["ang_rad"]])
                        if av is not None:
                            return dv, av, True, True
                    return dv, math.nan, True, False
                if src["mag"] is not None and len(cells) > src["mag"]:
                    mv = _to_finite_float(cells[src["mag"]])
                    if mv is not None and mv >= 0.0:
                        db = 20.0 * math.log10(mv) if mv > 0.0 else -math.inf
                        if src["ang_deg"] is not None and len(cells) > src["ang_deg"]:
                            av = _to_finite_float(cells[src["ang_deg"]])
                            if av is not None:
                                return db, math.radians(av), True, True
                        if src["ang_rad"] is not None and len(cells) > src["ang_rad"]:
                            av = _to_finite_float(cells[src["ang_rad"]])
                            if av is not None:
                                return db, av, True, True
                        return db, math.nan, True, False
                return math.nan, math.nan, False, False

            delim = dialect.delimiter
            rows_parsed = 0
            for raw_line in handle:
                if rows_parsed >= 200_000:
                    break
                if is_vna_end_marker(raw_line):
                    break
                stripped_line = raw_line.strip()
                if not stripped_line or stripped_line.startswith("!"):
                    continue
                cells = split_vna_row(raw_line, delim)
                if len(cells) <= freq_idx:
                    continue
                f_val = _to_finite_float(cells[freq_idx])
                if f_val is None:
                    continue
                rows_parsed += 1
                raw_freqs.append(f_val)
                if has_11:
                    db11, ph11, ok11, ok_ph = _read_channel(cells, src11)
                    s11_db.append(db11)
                    s11_phase.append(ph11)
                    saw_s11 = saw_s11 or ok11
                    saw_s11_phase = saw_s11_phase or ok_ph
                if has_21:
                    db21, _ph21, ok21, _ = _read_channel(cells, src21)
                    s21_db.append(db21)
                    saw_s21 = saw_s21 or ok21
    except OSError as exc:
        raise ValueError(f"cannot read CSV file {file_path.name}: {exc}") from exc

    if len(raw_freqs) < 2 or not (saw_s11 or saw_s21):
        raise ValueError(f"insufficient S-parameter rows in {file_path.name}")

    freq_unit_inferred = freq_scale_opt is None
    csv_warnings: list[str] = []
    if freq_scale_opt is None:
        # Bare 'freq'/'frequency': infer unit by order of magnitude and flag explicitly.
        max_f = max(abs(f) for f in raw_freqs)
        if max_f >= 1e6:
            freq_scale = 1.0
            inferred_label = "Hz"
        elif max_f >= 1e3:
            freq_scale = 1e6
            inferred_label = "MHz"
        else:
            freq_scale = 1e9
            inferred_label = "GHz"
        csv_warnings.append(
            f"bare frequency header without explicit unit in {file_path.name}; "
            f"inferred {inferred_label} (scale={freq_scale:g}) from max_f={max_f:g}"
        )
    else:
        freq_scale = freq_scale_opt

    freqs_hz = [f * freq_scale for f in raw_freqs]
    out_csv: dict[str, Any] = {
        "n_ports": max_port,
        "freqs_hz": freqs_hz,
        "s11_db": s11_db if saw_s11 else None,
        "s11_phase_rad": s11_phase if (saw_s11 and saw_s11_phase) else None,
        "s21_db": s21_db if saw_s21 else None,
        "s21_source_pair": src21_pair if saw_s21 else None,
        "freq_unit_inferred": freq_unit_inferred,
        "freq_scale_applied": float(freq_scale),
    }
    if csv_warnings:
        out_csv["warnings"] = csv_warnings
    return out_csv


_CITI_MDIF_EXTS = frozenset({"cti", "cit", "cta", "cft", "mdf"})


def _attach_port_role_meta(sig: dict[str, Any], curves: dict[str, Any]) -> None:
    """Attach detected port-role metadata to a waveform signature's ``meta`` dict."""
    meta = sig.get("meta")
    if not isinstance(meta, dict):
        return
    for key in (
        "input_port",
        "output_ports",
        "isolated_ports",
        "device_role",
        "port_names",
        "port_role_source",
        "s11_channel",
        "s21_channel",
        "is_renormalized",
    ):
        if key in curves and curves[key] is not None:
            meta[key] = curves[key]


def _index_features_best_effort(store: Store, asset_id: str, path: str | Path) -> None:
    """Extract and upsert physics-aware waveform features without aborting signature indexing."""
    try:
        from .waveform_features import (
            extract_waveform_features,
            load_multiport_curves,
            upsert_waveform_features,
        )

        mp = load_multiport_curves(path)
        feats = extract_waveform_features(
            mp["freqs_hz"],
            mp["s_params_complex"],
            s_params_db=mp.get("s_params_db"),
            n_ports=mp["n_ports"],
            port_names=mp.get("port_names"),
        )
        upsert_waveform_features(store, asset_id, feats)
    except Exception:
        return


def index_waveform_from_touchstone(
    store: Store,
    asset_id: str,
    path: str | Path,
    *,
    kind: str = "s_param",
    n_bins: int = DEFAULT_BINS,
) -> bool:
    """Parse a Touchstone 1.0/2.0 file via ``readers.touchstone`` and store its signature.

    Returns ``True`` when a signature was extracted and stored, ``False`` otherwise.
    """
    try:
        curves = load_touchstone_curves(path)
    except (ValueError, OSError):
        return False

    sig = extract_waveform_signature(
        curves["freqs_hz"],
        s11_db=curves["s11_db"],
        s21_db=curves["s21_db"],
        s11_phase_rad=curves["s11_phase_rad"],
        n_ports=curves["n_ports"],
        n_bins=n_bins,
    )
    if sig is None:
        return False
    _attach_port_role_meta(sig, curves)
    store_signature(store, asset_id, sig, kind=kind)
    _index_features_best_effort(store, asset_id, path)
    return True


def index_waveform_from_citi_or_mdif(
    store: Store,
    asset_id: str,
    path: str | Path,
    *,
    kind: str = "s_param",
    n_bins: int = DEFAULT_BINS,
) -> bool:
    """Parse a CITIfile (``.cti``) or MDIF (``.mdf``) file and store its signature & features."""
    file_path = Path(path)
    ext = file_path.suffix.lstrip(".").lower()
    if ext not in _CITI_MDIF_EXTS:
        return False
    sig, feats = _extract_waveform_bundle(file_path, ext, n_bins=n_bins)
    if sig is None:
        return False
    store_signature(store, asset_id, sig, kind=kind)
    if feats is not None:
        try:
            from .waveform_features import upsert_waveform_features

            upsert_waveform_features(store, asset_id, feats)
        except Exception:
            pass
    return True


def index_waveform_from_csv(
    store: Store,
    asset_id: str,
    path: str | Path,
    *,
    kind: str = "s_param",
    n_bins: int = DEFAULT_BINS,
) -> bool:
    """Parse an S-parameter CSV via ``load_csv_sparams_curves`` and store its signature."""
    try:
        curves = load_csv_sparams_curves(path)
    except (ValueError, OSError):
        return False

    sig = extract_waveform_signature(
        curves["freqs_hz"],
        s11_db=curves["s11_db"],
        s21_db=curves["s21_db"],
        s11_phase_rad=curves["s11_phase_rad"],
        n_ports=curves["n_ports"],
        n_bins=n_bins,
    )
    if sig is None:
        return False
    store_signature(store, asset_id, sig, kind=kind)
    _index_features_best_effort(store, asset_id, path)
    return True


def _resolve_sparam_target(row: sqlite3.Row) -> tuple[Path | None, str]:
    """Resolve an ``s_param`` asset row to a concrete on-disk curve path inside its root.

    Supports both direct Touchstone/CSV files and ``rfauto_run`` ``meta.json``
    assets whose curve path lives in ``fields['file']``, ``fields['source_file']``,
    or ``locator='s_param:<relpath>'``.
    """
    root_path = Path(str(row["root_path"]))
    rel_path = str(row["rel_path"])
    ext = str(row["ext"] or "").lstrip(".").lower()
    file_path = root_path / rel_path
    if is_touchstone_ext(ext) or ext == "csv" or ext in _CITI_MDIF_EXTS:
        return (file_path, ext) if file_path.is_file() else (None, ext)

    if ext != "json":
        return None, ext

    fields: dict[str, Any] = {}
    raw_fields = row["fields_json"] if "fields_json" in row.keys() else None
    if raw_fields:
        try:
            parsed = json.loads(raw_fields)
            if isinstance(parsed, dict):
                fields = parsed
        except (TypeError, ValueError):
            fields = {}

    locator = str(row["locator"] if "locator" in row.keys() else "")
    ref = str(
        fields.get("file")
        or fields.get("source_file")
        or (locator[len("s_param:") :] if locator.startswith("s_param:") else "")
        or ""
    ).strip()
    if not ref:
        return None, ext

    ref_path = Path(ref)
    if ref_path.is_absolute():
        return None, ext

    try:
        root_resolved = root_path.resolve(strict=False)
        target_resolved = (file_path.parent / ref_path).resolve(strict=False)
        root_norm = os.path.normcase(str(root_resolved))
        target_norm = os.path.normcase(str(target_resolved))
        if os.path.commonpath([root_norm, target_norm]) != root_norm:
            return None, ext
    except (OSError, ValueError):
        return None, ext

    if not target_resolved.is_file():
        return None, ext
    return target_resolved, target_resolved.suffix.lstrip(".").lower()


def _extract_waveform_bundle(
    target: Path,
    ext: str,
    *,
    n_bins: int = DEFAULT_BINS,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Pure file I/O + signature/physics-feature extraction (no SQLite access)."""
    ext_low = ext.lstrip(".").lower()
    mp: dict[str, Any] | None = None
    try:
        if is_touchstone_ext(ext_low):
            curves = load_touchstone_curves(target)
        elif ext_low == "csv":
            curves = load_csv_sparams_curves(target)
        elif ext_low in _CITI_MDIF_EXTS:
            from .waveform_features import _s_key, detect_port_roles, load_multiport_curves

            mp = load_multiport_curves(target)
            s_comp = mp.get("s_params_complex") or {}
            roles_cm = detect_port_roles(int(mp["n_ports"]), s_comp, port_names=mp.get("port_names"))
            p_in_cm = int(roles_cm["input_port"])
            outs_cm = [int(p) for p in roles_cm["output_ports"]]
            main_out_cm = outs_cm[0] if outs_cm else (2 if int(mp["n_ports"]) >= 2 and p_in_cm != 2 else None)
            s11_key_cm = _s_key(p_in_cm, p_in_cm)
            s21_key_cm = _s_key(main_out_cm, p_in_cm) if main_out_cm is not None else None
            s11_c = s_comp.get(s11_key_cm)
            s21_c = (
                (s_comp.get(s21_key_cm) or s_comp.get(_s_key(p_in_cm, main_out_cm)))
                if (s21_key_cm is not None and main_out_cm is not None)
                else None
            )

            def _to_db(vals: list[complex | None] | None) -> list[float] | None:
                if not vals:
                    return None
                return [
                    20.0 * math.log10(max(abs(v), 1e-12))
                    if (v is not None and math.isfinite(v.real) and math.isfinite(v.imag))
                    else math.nan
                    for v in vals
                ]

            curves = {
                "freqs_hz": mp["freqs_hz"],
                "s11_db": _to_db(s11_c),
                "s21_db": _to_db(s21_c),
                "s11_phase_rad": [
                    math.atan2(v.imag, v.real) if (v is not None and math.isfinite(v.real) and math.isfinite(v.imag)) else math.nan
                    for v in s11_c
                ] if s11_c else None,
                "n_ports": mp["n_ports"],
                "input_port": p_in_cm,
                "output_ports": outs_cm,
                "isolated_ports": roles_cm["isolated_ports"],
                "device_role": roles_cm["device_role"],
                "port_names": {str(k): v for k, v in sorted(roles_cm["port_names"].items())},
                "port_role_source": roles_cm["port_role_source"],
                "s11_channel": s11_key_cm,
                "s21_channel": s21_key_cm,
            }
        else:
            return None, None
    except (ValueError, OSError):
        return None, None

    sig = extract_waveform_signature(
        curves["freqs_hz"],
        s11_db=curves["s11_db"],
        s21_db=curves["s21_db"],
        s11_phase_rad=curves["s11_phase_rad"],
        n_ports=curves["n_ports"],
        n_bins=n_bins,
    )
    if sig is None:
        return None, None
    _attach_port_role_meta(sig, curves)

    feats: dict[str, Any] | None = None
    try:
        from .waveform_features import extract_waveform_features, load_multiport_curves

        if mp is None:
            mp = load_multiport_curves(target)
        feats = extract_waveform_features(
            mp["freqs_hz"],
            mp["s_params_complex"],
            s_params_db=mp.get("s_params_db"),
            n_ports=mp["n_ports"],
            port_names=mp.get("port_names"),
        )
    except Exception:
        feats = None
    return sig, feats


def rebuild_waveform_signatures(
    store: Store,
    *,
    n_bins: int = DEFAULT_BINS,
    limit: int | None = None,
    workers: int = 1,
) -> dict[str, int]:
    """Scan all on-disk ``s_param`` assets (incl. run-bundled ``meta.json``) and populate ``waveform_signatures``."""
    sql = (
        "SELECT a.asset_id, a.locator, a.fields_json, r.path AS root_path, f.rel_path, f.ext "
        "FROM assets a "
        "JOIN file_assets fa ON fa.asset_id = a.asset_id "
        "JOIN files f ON f.file_id = fa.file_id "
        "JOIN roots r ON r.id = f.root_id "
        "WHERE a.kind = 's_param' AND f.status != 'missing' AND f.container IS NULL "
        "GROUP BY a.asset_id"
    )
    if limit is not None and limit > 0:
        sql += f" LIMIT {int(limit)}"
    rows = store.conn.execute(sql).fetchall()
    indexed = 0
    skipped = 0
    failed = 0
    max_workers = max(1, min(int(workers), 8))
    if max_workers <= 1:
        for row in rows:
            target, ext = _resolve_sparam_target(row)
            if target is None:
                skipped += 1
                continue
            try:
                if is_touchstone_ext(ext):
                    ok = index_waveform_from_touchstone(store, row["asset_id"], target, n_bins=n_bins)
                elif ext == "csv":
                    ok = index_waveform_from_csv(store, row["asset_id"], target, n_bins=n_bins)
                else:
                    skipped += 1
                    continue
            except Exception:
                failed += 1
                continue
            if ok:
                indexed += 1
            else:
                skipped += 1
        store.commit()
        return {"scanned": len(rows), "indexed": indexed, "skipped": skipped, "failed": failed}

    jobs: list[tuple[str, Future[tuple[dict[str, Any] | None, dict[str, Any] | None]]]] = []
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        for row in rows:
            target, ext = _resolve_sparam_target(row)
            if target is None or (not is_touchstone_ext(ext) and ext != "csv"):
                skipped += 1
                continue
            jobs.append(
                (str(row["asset_id"]), pool.submit(_extract_waveform_bundle, target, ext, n_bins=n_bins))
            )

        since_commit = 0
        for asset_id, fut in jobs:
            try:
                sig, feats = fut.result()
            except Exception:
                failed += 1
                continue
            if sig is None:
                skipped += 1
                continue
            try:
                store_signature(store, asset_id, sig, kind="s_param")
                if feats is not None:
                    try:
                        from .waveform_features import upsert_waveform_features

                        upsert_waveform_features(store, asset_id, feats)
                    except Exception:
                        pass
            except Exception:
                failed += 1
                continue
            indexed += 1
            since_commit += 1
            if since_commit >= 100:
                store.commit()
                since_commit = 0
    store.commit()
    return {"scanned": len(rows), "indexed": indexed, "skipped": skipped, "failed": failed}


def _load_meta(raw: Any) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError):
        return {}


def _uniform_sample_window(
    f_lo: float,
    f_hi: float,
    vals: list[float],
    win_lo: float,
    win_hi: float,
    np: Any | None = None,
    *,
    min_samples: int = 9,
) -> list[float]:
    """Evaluate finite segments of a uniformly sampled curve over ``[win_lo, win_hi]``.

    Never interpolates across ``NaN`` gaps and densifies narrow bands with at
    least ``min_samples`` evaluation points.
    """
    xs = _linspace(f_lo, f_hi, len(vals))
    segs = _finite_segments(xs, vals)
    if not segs:
        return []
    dense = _linspace(win_lo, win_hi, min_samples) if win_hi > win_lo else [win_lo]
    out: list[float] = []
    for seg_x, seg_y in segs:
        s_lo, s_hi = seg_x[0], seg_x[-1]
        if len(seg_x) == 1:
            if win_lo <= s_lo <= win_hi:
                out.append(seg_y[0])
            continue
        ov_lo = max(win_lo, s_lo)
        ov_hi = min(win_hi, s_hi)
        if ov_hi < ov_lo:
            continue
        targets: list[float] = [ov_lo]
        for tx in dense:
            if ov_lo < tx < ov_hi:
                targets.append(tx)
        for bx in seg_x:
            if ov_lo < bx < ov_hi:
                targets.append(bx)
        if ov_hi > ov_lo:
            targets.append(ov_hi)
        targets.sort()
        sampled = _linear_resample(seg_x, seg_y, targets, np=np)
        out.extend(v for v in sampled if math.isfinite(v))
    return out


def _channel_coverage(
    f_lo: float,
    f_hi: float,
    vals: list[float],
    req_lo: float,
    req_hi: float,
) -> float:
    """Fraction of ``[req_lo, req_hi]`` covered by finite segments of ``vals``."""
    xs = _linspace(f_lo, f_hi, len(vals))
    segs = _finite_segments(xs, vals)
    if not segs:
        return 0.0
    if req_hi <= req_lo:
        for seg_x, _ in segs:
            if seg_x[0] <= req_lo <= seg_x[-1]:
                return 1.0
        return 0.0
    covered = 0.0
    for seg_x, _ in segs:
        ov_lo = max(req_lo, seg_x[0])
        ov_hi = min(req_hi, seg_x[-1])
        if ov_hi > ov_lo:
            covered += ov_hi - ov_lo
    return max(0.0, min(1.0, covered / (req_hi - req_lo)))


def _parse_gamma_target(raw: Any) -> tuple[float, float] | None:
    """Parse target reflection coefficient Gamma as ``(re, im)`` tuple."""
    if raw is None:
        return None
    if isinstance(raw, complex):
        re_val, im_val = float(raw.real), float(raw.imag)
    elif isinstance(raw, dict):
        re_opt = _to_finite_float(raw.get("re"))
        im_opt = _to_finite_float(raw.get("im"))
        if re_opt is None or im_opt is None:
            raise ValueError("gamma_target dict must contain finite numeric 're' and 'im' keys")
        re_val, im_val = re_opt, im_opt
    elif isinstance(raw, (list, tuple)) and len(raw) == 2:
        re_opt = _to_finite_float(raw[0])
        im_opt = _to_finite_float(raw[1])
        if re_opt is None or im_opt is None:
            raise ValueError("gamma_target pair must contain two finite numbers (re, im)")
        re_val, im_val = re_opt, im_opt
    else:
        raise ValueError("gamma_target must be a complex number, (re, im) pair, or {'re', 'im'} dict")
    if not (math.isfinite(re_val) and math.isfinite(im_val)):
        raise ValueError("gamma_target components must be finite")
    return re_val, im_val


def _estimate_cand_center_ghz(
    row_lo: float,
    row_hi: float,
    s11_vals: list[float] | None,
    s21_vals: list[float] | None,
    meta: dict[str, Any],
) -> float:
    """Estimate a candidate waveform's center frequency (GHz) for scale-invariant search."""
    meta_f0 = _to_finite_float(meta.get("s11_min_freq_ghz"))
    if meta_f0 is not None and meta_f0 > 0.0 and row_lo * 0.999 <= meta_f0 <= row_hi * 1.001:
        return meta_f0
    if s11_vals and len(s11_vals) >= 2:
        xs = _linspace(row_lo, row_hi, len(s11_vals))
        finite = [(x, y) for x, y in zip(xs, s11_vals, strict=True) if math.isfinite(y)]
        if finite:
            dip_x, _ = min(finite, key=lambda pair: pair[1])
            if dip_x > 0.0:
                return dip_x
    if s21_vals and len(s21_vals) >= 2:
        xs = _linspace(row_lo, row_hi, len(s21_vals))
        finite = [(x, y) for x, y in zip(xs, s21_vals, strict=True) if math.isfinite(y)]
        if finite:
            peak_x, _ = max(finite, key=lambda pair: pair[1])
            if peak_x > 0.0:
                return peak_x
    return 0.5 * (row_lo + row_hi)


def _sample_complex_gamma_window(
    f_lo: float,
    f_hi: float,
    s11_db_vals: list[float],
    s11_ph_vals: list[float],
    win_lo: float,
    win_hi: float,
    np: Any | None = None,
    *,
    min_samples: int = 9,
) -> list[tuple[float, float]]:
    """Sample complex S11 ``(re, im)`` points inside ``[win_lo, win_hi]`` avoiding NaN gaps."""
    if len(s11_db_vals) < 2 or len(s11_ph_vals) < 2:
        return []
    xs_db = _linspace(f_lo, f_hi, len(s11_db_vals))
    xs_ph = _linspace(f_lo, f_hi, len(s11_ph_vals))
    segs_db = _finite_segments(xs_db, s11_db_vals)
    segs_ph = _finite_segments(xs_ph, s11_ph_vals)
    if not segs_db or not segs_ph:
        return []

    out: list[tuple[float, float]] = []
    for dx, dy in segs_db:
        if len(dx) < 2:
            continue
        for px, py in segs_ph:
            if len(px) < 2:
                continue
            ov_lo = max(win_lo, dx[0], px[0])
            ov_hi = min(win_hi, dx[-1], px[-1])
            if ov_hi < ov_lo:
                continue
            targets = _linspace(ov_lo, ov_hi, min_samples) if ov_hi > ov_lo else [ov_lo]
            db_s = _linear_resample(dx, dy, targets, np=np)
            ph_s = _linear_resample(px, py, targets, np=np)
            for db_v, ph_v in zip(db_s, ph_s, strict=True):
                if math.isfinite(db_v) and math.isfinite(ph_v):
                    mag = 10.0 ** (db_v / 20.0)
                    out.append((mag * math.cos(ph_v), mag * math.sin(ph_v)))
    return out


def _query_all_candidates(store: Store, n_ports: int | None) -> list[sqlite3.Row]:
    if n_ports is not None:
        return store.conn.execute(
            "SELECT asset_id, kind, n_ports, f_min_ghz, f_max_ghz, n_points, n_bins, "
            "s11_db, s21_db, s11_phase_rad, meta_json "
            "FROM waveform_signatures WHERE n_ports = ?",
            (int(n_ports),),
        ).fetchall()
    return store.conn.execute(
        "SELECT asset_id, kind, n_ports, f_min_ghz, f_max_ghz, n_points, n_bins, "
        "s11_db, s21_db, s11_phase_rad, meta_json "
        "FROM waveform_signatures"
    ).fetchall()


def _query_candidates(
    store: Store,
    f_min_ghz: float,
    f_max_ghz: float,
    n_ports: int | None,
) -> list[sqlite3.Row]:
    if n_ports is not None:
        return store.conn.execute(
            "SELECT asset_id, kind, n_ports, f_min_ghz, f_max_ghz, n_points, n_bins, "
            "s11_db, s21_db, s11_phase_rad, meta_json "
            "FROM waveform_signatures "
            "WHERE n_ports = ? AND f_min_ghz <= ? AND f_max_ghz >= ?",
            (int(n_ports), float(f_max_ghz), float(f_min_ghz)),
        ).fetchall()
    return store.conn.execute(
        "SELECT asset_id, kind, n_ports, f_min_ghz, f_max_ghz, n_points, n_bins, "
        "s11_db, s21_db, s11_phase_rad, meta_json "
        "FROM waveform_signatures "
        "WHERE f_min_ghz <= ? AND f_max_ghz >= ?",
        (float(f_max_ghz), float(f_min_ghz)),
    ).fetchall()


def search_by_mask(
    store: Store,
    *,
    f_min_ghz: float | None = None,
    f_max_ghz: float | None = None,
    s11_max_db: float | None = None,
    s21_min_db: float | None = None,
    s21_max_db: float | None = None,
    n_ports: int | None = None,
    min_coverage: float = 0.8,
    allow_out_of_band: bool = False,
    scale_invariant: bool = False,
    reactance_sign: str | None = None,
    gamma_target: complex | Sequence[float] | dict[str, float] | None = None,
    gamma_radius: float | None = None,
    exclude_nda: bool = True,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Rank stored waveforms against an S-parameter specification mask.

    Filters overlapping frequency ranges first, skips ``NaN`` gaps without
    extrapolating, evaluates dense points in narrow bands, computes
    ``coverage_ratio`` across ``[f_min_ghz, f_max_ghz]``, and requires
    ``coverage_ratio >= min_coverage`` for ``satisfied=True``.

    When ``allow_out_of_band`` is ``False`` (default), candidates with zero
    in-band finite coverage (``coverage_ratio <= 0.0``), endpoint-touch-only
    ranges (``win_hi <= win_lo`` when ``f_max_ghz > f_min_ghz``), or any
    requested channel lacking finite in-band samples are excluded. Partial
    overlaps (``0 < coverage_ratio < min_coverage``) remain included with
    ``satisfied=False``.

    When ``scale_invariant`` is ``True``, matches normalized frequency
    ``f / f_center`` and fractional bandwidth across bands, returning
    ``scale_factor = f_query_center / f_hit_center`` on every hit.

    When ``reactance_sign`` (``"inductive"`` | ``"capacitive"``) or
    ``gamma_target`` / ``gamma_radius`` are specified, evaluates stored complex
    S11 fingerprints (``s11_db`` + ``s11_phase_rad``) and gracefully skips
    assets lacking complex data.
    """
    if limit <= 0:
        return []
    lo = _to_finite_float(f_min_ghz)
    hi = _to_finite_float(f_max_ghz)
    has_band = lo is not None and hi is not None
    if (lo is None) != (hi is None):
        return []
    if has_band and hi < lo:
        return []

    norm_reactance: str | None = None
    if reactance_sign is not None:
        tok = str(reactance_sign).strip().lower()
        if tok:
            if tok not in ("inductive", "capacitive"):
                raise ValueError(
                    f"unsupported reactance_sign {reactance_sign!r} (expected 'inductive' or 'capacitive')"
                )
            norm_reactance = tok

    parsed_gamma = _parse_gamma_target(gamma_target)
    g_rad: float | None = None
    if gamma_radius is not None:
        g_rad = _to_finite_float(gamma_radius)
        if g_rad is None or g_rad < 0.0:
            raise ValueError(f"gamma_radius must be a finite non-negative number, got {gamma_radius!r}")
    need_complex = norm_reactance is not None or parsed_gamma is not None
    if not has_band and not need_complex:
        return []

    f_q_center = 0.5 * (lo + hi) if has_band else 0.0
    fbw_q = ((hi - lo) / f_q_center) if (has_band and f_q_center > 0.0) else 0.0
    if scale_invariant and (not has_band or f_q_center <= 0.0):
        return []

    s11_ub = _to_finite_float(s11_max_db)
    s21_lb = _to_finite_float(s21_min_db)
    s21_ub = _to_finite_float(s21_max_db)
    need_s11 = s11_ub is not None
    need_s21 = s21_lb is not None or s21_ub is not None
    cov_req = max(0.0, min(1.0, float(min_coverage)))

    np = _get_numpy()
    from .nda import nda_asset_ids

    nda_blocked = nda_asset_ids(store) if exclude_nda else set()
    rows = (
        _query_all_candidates(store, n_ports)
        if (scale_invariant or not has_band)
        else _query_candidates(store, lo, hi, n_ports)
    )
    results: list[dict[str, Any]] = []

    for row in rows:
        if str(row["asset_id"]) in nda_blocked:
            continue
        row_lo = float(row["f_min_ghz"])
        row_hi = float(row["f_max_ghz"])
        meta = _load_meta(row["meta_json"])

        s11_vals: list[float] | None = decode_f32(row["s11_db"]) if (need_s11 or need_complex or scale_invariant) else None
        s21_vals: list[float] | None = decode_f32(row["s21_db"]) if (need_s21 or scale_invariant) else None

        scale_factor: float | None = None
        cand_f_center: float | None = None
        eval_lo = lo if has_band else row_lo
        eval_hi = hi if has_band else row_hi
        if scale_invariant:
            cand_f_center = _estimate_cand_center_ghz(row_lo, row_hi, s11_vals, s21_vals, meta)
            if not math.isfinite(cand_f_center) or cand_f_center <= 0.0:
                continue
            scale_factor = f_q_center / cand_f_center
            eval_lo = lo / scale_factor
            eval_hi = hi / scale_factor

        win_lo = max(eval_lo, row_lo)
        win_hi = min(eval_hi, row_hi)
        if win_hi < win_lo:
            continue
        if not allow_out_of_band and eval_hi > eval_lo and win_hi <= win_lo:
            continue

        if need_s11 and (not s11_vals or len(s11_vals) < 2):
            continue
        if need_s21 and (not s21_vals or len(s21_vals) < 2):
            continue

        smith_info: dict[str, Any] | None = None
        gamma_dist: float | None = None
        if need_complex:
            s11_ph_vals = decode_f32(row["s11_phase_rad"])
            if not s11_vals or len(s11_vals) < 2 or not s11_ph_vals or len(s11_ph_vals) < 2:
                continue
            gamma_pts = _sample_complex_gamma_window(
                row_lo, row_hi, s11_vals, s11_ph_vals, win_lo, win_hi, np=np
            )
            if not gamma_pts:
                continue
            mean_re = sum(p[0] for p in gamma_pts) / len(gamma_pts)
            mean_im = sum(p[1] for p in gamma_pts) / len(gamma_pts)
            mean_mag = math.hypot(mean_re, mean_im)
            obs_sign = (
                "inductive" if mean_im > 1e-9 else ("capacitive" if mean_im < -1e-9 else "resistive")
            )
            if norm_reactance is not None and obs_sign != norm_reactance:
                continue
            if norm_reactance == "inductive":
                sign_frac = sum(1 for _r, im in gamma_pts if im > 0.0) / len(gamma_pts)
            elif norm_reactance == "capacitive":
                sign_frac = sum(1 for _r, im in gamma_pts if im < 0.0) / len(gamma_pts)
            else:
                sign_frac = 1.0
            smith_info = {
                "mean_gamma_re": round(mean_re, 5),
                "mean_gamma_im": round(mean_im, 5),
                "mean_gamma_mag": round(mean_mag, 5),
                "phase_deg": round(math.degrees(math.atan2(mean_im, mean_re)), 3),
                "reactance_sign": obs_sign,
                "sign_match_fraction": round(sign_frac, 4),
                "n_complex_samples": len(gamma_pts),
            }
            if parsed_gamma is not None:
                t_re, t_im = parsed_gamma
                gamma_dist = math.hypot(mean_re - t_re, mean_im - t_im)
                smith_info["gamma_target"] = [round(t_re, 5), round(t_im, 5)]
                smith_info["gamma_distance"] = round(gamma_dist, 5)
                if g_rad is not None:
                    within = gamma_dist <= g_rad
                    smith_info["gamma_radius"] = round(g_rad, 5)
                    smith_info["gamma_within_radius"] = within
                    if not within:
                        continue

        margins: list[float] = []
        violations: list[float] = []
        cov_ratios: list[float] = []
        missing_in_band_channel = False
        n_points_raw = int(row["n_points"] or 0)
        n_bins_sig = int(row["n_bins"] or 0)
        aliasing_risk = n_points_raw > n_bins_sig
        span_tol = max(1e-9, 1e-9 * max(abs(row_lo), abs(row_hi), 1.0))
        full_span_covered = eval_lo <= row_lo + span_tol and eval_hi >= row_hi - span_tol
        unverified_meta_bound = False

        if need_s11 and s11_vals is not None and s11_ub is not None:
            ch_cov = _channel_coverage(row_lo, row_hi, s11_vals, eval_lo, eval_hi)
            cov_ratios.append(ch_cov)
            sampled = _uniform_sample_window(row_lo, row_hi, s11_vals, win_lo, win_hi, np=np)
            if ch_cov <= 0.0 or not sampled:
                missing_in_band_channel = True
            for val in sampled:
                margin = s11_ub - val
                margins.append(margin)
                violations.append(max(0.0, -margin))
            if full_span_covered:
                meta_s11_max = _to_finite_float(meta.get("s11_max_db"))
                if meta_s11_max is not None:
                    margin = s11_ub - meta_s11_max
                    margins.append(margin)
                    violations.append(max(0.0, -margin))
                elif aliasing_risk:
                    unverified_meta_bound = True
            else:
                env_s11_max = _window_bin_slice(
                    meta.get("s11_max_bins_db"), n_bins_sig, row_lo, row_hi, win_lo, win_hi
                )
                if env_s11_max is not None:
                    margin = s11_ub - max(env_s11_max)
                    margins.append(margin)
                    violations.append(max(0.0, -margin))
                elif aliasing_risk:
                    unverified_meta_bound = True

        if need_s21 and s21_vals is not None:
            ch_cov = _channel_coverage(row_lo, row_hi, s21_vals, eval_lo, eval_hi)
            cov_ratios.append(ch_cov)
            sampled = _uniform_sample_window(row_lo, row_hi, s21_vals, win_lo, win_hi, np=np)
            if ch_cov <= 0.0 or not sampled:
                missing_in_band_channel = True
            if s21_lb is not None:
                for val in sampled:
                    margin = val - s21_lb
                    margins.append(margin)
                    violations.append(max(0.0, -margin))
                if full_span_covered:
                    meta_s21_min = _to_finite_float(meta.get("s21_min_db"))
                    if meta_s21_min is not None:
                        margin = meta_s21_min - s21_lb
                        margins.append(margin)
                        violations.append(max(0.0, -margin))
                    elif aliasing_risk:
                        unverified_meta_bound = True
                else:
                    env_s21_min = _window_bin_slice(
                        meta.get("s21_min_bins_db"), n_bins_sig, row_lo, row_hi, win_lo, win_hi
                    )
                    if env_s21_min is not None:
                        margin = min(env_s21_min) - s21_lb
                        margins.append(margin)
                        violations.append(max(0.0, -margin))
                    elif aliasing_risk:
                        unverified_meta_bound = True
            if s21_ub is not None:
                for val in sampled:
                    margin = s21_ub - val
                    margins.append(margin)
                    violations.append(max(0.0, -margin))
                if full_span_covered:
                    meta_s21_max = _to_finite_float(meta.get("s21_max_db"))
                    if meta_s21_max is not None:
                        margin = s21_ub - meta_s21_max
                        margins.append(margin)
                        violations.append(max(0.0, -margin))
                    elif aliasing_risk:
                        unverified_meta_bound = True
                else:
                    env_s21_max = _window_bin_slice(
                        meta.get("s21_max_bins_db"), n_bins_sig, row_lo, row_hi, win_lo, win_hi
                    )
                    if env_s21_max is not None:
                        margin = s21_ub - max(env_s21_max)
                        margins.append(margin)
                        violations.append(max(0.0, -margin))
                    elif aliasing_risk:
                        unverified_meta_bound = True

        if not need_s11 and not need_s21:
            span = eval_hi - eval_lo
            coverage_ratio = 1.0 if span <= 0.0 else max(0.0, min(1.0, (win_hi - win_lo) / span))
            if not allow_out_of_band and coverage_ratio <= 0.0:
                continue
            margin_db = 0.0
            violation_db = 0.0
            satisfied = coverage_ratio >= cov_req
        else:
            if not allow_out_of_band and missing_in_band_channel:
                continue
            if not margins:
                continue
            coverage_ratio = min(cov_ratios) if cov_ratios else 0.0
            if not allow_out_of_band and coverage_ratio <= 0.0:
                continue
            margin_db = min(margins)
            violation_db = max(violations)
            satisfied = (
                violation_db == 0.0
                and coverage_ratio >= cov_req
                and not unverified_meta_bound
            )

        item: dict[str, Any] = {
            "asset_id": str(row["asset_id"]),
            "kind": str(row["kind"]),
            "n_ports": int(row["n_ports"]),
            "f_min_ghz": row_lo,
            "f_max_ghz": row_hi,
            "satisfied": satisfied,
            "coverage_ratio": round(coverage_ratio, 4),
            "violation_db": round(violation_db, 4),
            "margin_db": round(margin_db, 4),
            "recall_only": True,
            "verified_full_band": False,
            "aliasing_risk": aliasing_risk,
            "meta": meta,
            "derived": True,
        }
        if scale_invariant and scale_factor is not None and cand_f_center is not None:
            cand_bw = _to_finite_float(meta.get("s11_bw_10db_ghz"))
            item["scale_invariant"] = True
            item["scale_factor"] = round(scale_factor, 6)
            item["query_f_center_ghz"] = round(f_q_center, 6)
            item["cand_f_center_ghz"] = round(cand_f_center, 6)
            item["query_fbw"] = round(fbw_q, 6)
            item["mapped_band_ghz"] = [round(eval_lo, 6), round(eval_hi, 6)]
            if cand_bw is not None and cand_bw > 0.0:
                item["cand_fbw_10db"] = round(cand_bw / cand_f_center, 6)
        if smith_info is not None:
            item["smith_region"] = smith_info
            if gamma_dist is not None:
                item["gamma_distance"] = round(gamma_dist, 5)
        results.append(item)

    results.sort(
        key=lambda item: (
            0 if item["satisfied"] else 1,
            item["violation_db"],
            float(item["gamma_distance"]) if parsed_gamma is not None and "gamma_distance" in item else 0.0,
            -item["coverage_ratio"],
            -item["margin_db"],
            abs(math.log(max(float(item["scale_factor"]), 1e-9))) if scale_invariant and "scale_factor" in item else 0.0,
            item["asset_id"],
        )
    )
    return results[: int(limit)]


def _rmse(a: list[float], b: list[float], np: Any | None = None) -> float:
    if not a:
        return math.inf
    if np is not None:
        arr_a = np.asarray(a, dtype=np.float64)
        arr_b = np.asarray(b, dtype=np.float64)
        return float(np.sqrt(np.mean((arr_a - arr_b) ** 2)))
    sq = sum((x - y) ** 2 for x, y in zip(a, b, strict=True))
    return math.sqrt(sq / len(a))


def _related_hints(
    store: Store,
    start_asset_id: str,
    *,
    max_hops: int = 2,
    max_hints: int = 20,
    max_fanout: int = 64,
) -> list[dict[str, Any]]:
    """Walk ``asset_edges`` around a waveform asset to gather diagnostic clues."""
    from .nda import nda_asset_ids

    nda_blocked = nda_asset_ids(store)
    visited: set[str] = {start_asset_id}
    found: dict[str, dict[str, Any]] = {}
    queue: deque[tuple[str, int]] = deque([(start_asset_id, 0)])

    while queue and len(found) < max_hints * 2:
        node, depth = queue.popleft()
        if depth >= max_hops:
            continue
        out_rows = store.conn.execute(
            "SELECT dst_id AS target, rel FROM asset_edges WHERE src_id = ? LIMIT ?",
            (node, max_fanout),
        ).fetchall()
        in_rows = store.conn.execute(
            "SELECT src_id AS target, rel FROM asset_edges WHERE dst_id = ? LIMIT ?",
            (node, max_fanout),
        ).fetchall()
        neighbors = [(str(r["target"]), str(r["rel"]), "out") for r in out_rows] + [
            (str(r["target"]), str(r["rel"]), "in") for r in in_rows
        ]
        for target, rel, direction in neighbors:
            if target in visited:
                continue
            if not target.startswith(_NOTE_PREFIX) and target in nda_blocked:
                visited.add(target)
                continue
            visited.add(target)
            next_depth = depth + 1
            hint = _describe_hint_node(store, target, rel, direction, next_depth, nda_blocked=nda_blocked)
            if hint is not None and target not in found:
                found[target] = hint
            if next_depth < max_hops:
                queue.append((target, next_depth))

    hints = list(found.values())
    hints.sort(key=lambda h: (h["hops"], h["kind"], h["id"]))
    return hints[:max_hints]


def _describe_hint_node(
    store: Store,
    node_id: str,
    rel: str,
    direction: str,
    hops: int,
    *,
    nda_blocked: set[str] | None = None,
) -> dict[str, Any] | None:
    if node_id.startswith(_NOTE_PREFIX):
        note_id = node_id[len(_NOTE_PREFIX) :]
        if nda_blocked is not None:
            ev_rows = store.conn.execute(
                "SELECT asset_id FROM design_note_evidence WHERE note_id = ?",
                (note_id,),
            ).fetchall()
            if any(str(r[0]) in nda_blocked for r in ev_rows):
                return None
        row = store.conn.execute(
            "SELECT note_id, claim, status FROM design_notes WHERE note_id = ?",
            (note_id,),
        ).fetchone()
        if row is None:
            return None
        return {
            "id": node_id,
            "kind": "design_note",
            "title": str(row["claim"]),
            "status": str(row["status"]),
            "rel": rel,
            "direction": direction,
            "hops": hops,
        }
    if nda_blocked is not None and node_id in nda_blocked:
        return None
    row = store.conn.execute(
        "SELECT asset_id, kind, title FROM assets WHERE asset_id = ?",
        (node_id,),
    ).fetchone()
    if row is None:
        return None
    asset_kind = str(row["kind"])
    if asset_kind not in _HINT_KINDS:
        return None
    return {
        "id": str(row["asset_id"]),
        "kind": asset_kind,
        "title": str(row["title"]),
        "rel": rel,
        "direction": direction,
        "hops": hops,
    }


def _wrapped_phase_diff_rad(a: float, b: float) -> float:
    """Shortest signed angular distance between two angles in radians ([-pi, pi])."""
    return math.atan2(math.sin(a - b), math.cos(a - b))


def _exact_sha_asset_ids(store: Store, query_sha256: str, nda_blocked: set[str]) -> set[str]:
    """Return non-NDA ``asset_id``s backed by a live file matching ``query_sha256``."""
    sha = query_sha256.strip().lower()
    if not sha:
        return set()
    rows = store.conn.execute(
        "SELECT DISTINCT fa.asset_id FROM file_assets fa "
        "JOIN files f ON f.file_id = fa.file_id "
        "JOIN roots r ON r.id = f.root_id "
        "WHERE lower(f.content_sha256) = ? AND r.nda = 0 AND f.status != 'missing'",
        (sha,),
    ).fetchall()
    return {str(r[0]) for r in rows if str(r[0]) not in nda_blocked}


def _extract_mp_channel_series(
    mp: dict[str, Any],
) -> tuple[list[float], dict[str, tuple[list[float], list[float], list[float]]], dict[str, tuple[list[float], list[float]]]]:
    """Build per-channel power and unwrapped-phase series from ``load_multiport_curves`` output."""
    freqs_raw = list(mp.get("freqs_hz") or [])
    mag_map: dict[str, tuple[list[float], list[float], list[float]]] = {}
    phase_map: dict[str, tuple[list[float], list[float]]] = {}
    s_comp = mp.get("s_params_complex") or {}
    for ch_key, samples in s_comp.items():
        if not isinstance(samples, Sequence) or len(samples) != len(freqs_raw):
            continue
        db_vals: list[float] = []
        ph_vals: list[float] = []
        has_valid = False
        for samp in samples:
            z: complex | None = None
            if isinstance(samp, complex):
                z = samp if (math.isfinite(samp.real) and math.isfinite(samp.imag)) else None
            elif isinstance(samp, (tuple, list)) and len(samp) == 2:
                re_v = _to_finite_float(samp[0])
                im_v = _to_finite_float(samp[1])
                if re_v is not None and im_v is not None:
                    z = complex(re_v, im_v)
            if z is None:
                db_vals.append(math.nan)
                ph_vals.append(math.nan)
            else:
                mag = math.hypot(z.real, z.imag)
                db_vals.append(20.0 * math.log10(max(mag, _DB_FLOOR)))
                ph_vals.append(math.atan2(z.imag, z.real))
                has_valid = True
        if not has_valid:
            continue
        cleaned_c = _clean_complex_series(freqs_raw, db_vals, ph_vals)
        if cleaned_c is not None:
            xs_hz, _re, _im, c_db, c_ph_u = cleaned_c
            xs_ghz = [x / 1e9 for x in xs_hz]
            c_pwr = [10.0 ** (db / 10.0) for db in c_db]
            mag_map[str(ch_key)] = (xs_ghz, c_db, c_pwr)
            phase_map[str(ch_key)] = (xs_ghz, c_ph_u)
        else:
            cleaned_p = _clean_power_series(freqs_raw, db_vals)
            if cleaned_p is not None:
                xs_hz, c_db, c_pwr = cleaned_p
                mag_map[str(ch_key)] = ([x / 1e9 for x in xs_hz], c_db, c_pwr)

    s_db = mp.get("s_params_db") or {}
    for ch_key, raw_db in s_db.items():
        if str(ch_key) in mag_map or not isinstance(raw_db, Sequence) or len(raw_db) != len(freqs_raw):
            continue
        db_vals = [v if (v := _to_finite_float(x)) is not None else math.nan for x in raw_db]
        cleaned_p = _clean_power_series(freqs_raw, db_vals)
        if cleaned_p is not None:
            xs_hz, c_db, c_pwr = cleaned_p
            mag_map[str(ch_key)] = ([x / 1e9 for x in xs_hz], c_db, c_pwr)
    return freqs_raw, mag_map, phase_map


def _rerank_candidates_exact(
    store: Store,
    candidates: list[dict[str, Any]],
    query_path: str | Path,
    *,
    channels: Sequence[str] | None,
    phase_aware: bool,
    eff_phase_weight: float,
    nda_blocked: set[str],
    exclude_nda: bool,
    np: Any | None,
) -> list[dict[str, Any]]:
    """Rerank top-K curve-search candidates using full on-disk multi-port S-parameters."""
    from .waveform_features import _normalize_port_key, align_port_channels, load_multiport_curves

    req_channels: list[str] | None = None
    if channels:
        import re as _re

        normed: list[str] = []
        for raw in channels:
            for part in _re.split(r",(?![^(]*\))", str(raw)):
                tok = part.strip()
                if tok:
                    key = _normalize_port_key(tok)
                    if key not in normed:
                        normed.append(key)
        if normed:
            req_channels = normed

    try:
        q_mp = load_multiport_curves(query_path)
    except (ValueError, OSError):
        for item in candidates:
            item["reranked_exact"] = False
        return candidates

    _q_freqs, q_mag_map, q_ph_map = _extract_mp_channel_series(q_mp)
    if not q_mag_map:
        for item in candidates:
            item["reranked_exact"] = False
        return candidates

    q_avail = set(q_mag_map.keys())
    if req_channels is not None:
        target_pool = [ch for ch in req_channels if ch in q_avail]
    else:
        target_pool = sorted(q_avail)
    if not target_pool:
        for item in candidates:
            item["reranked_exact"] = False
        return candidates

    c_ids = [str(item["asset_id"]) for item in candidates if str(item["asset_id"]) not in nda_blocked]
    rows_by_id: dict[str, list[sqlite3.Row]] = {}
    if c_ids:
        nda_clause = "AND r.nda = 0 " if exclude_nda else ""
        placeholders = ",".join("?" for _ in c_ids)
        sql = (
            "SELECT a.asset_id, a.locator, a.fields_json, r.path AS root_path, f.rel_path, f.ext "
            "FROM assets a "
            "JOIN file_assets fa ON fa.asset_id = a.asset_id "
            "JOIN files f ON f.file_id = fa.file_id "
            "JOIN roots r ON r.id = f.root_id "
            f"WHERE a.asset_id IN ({placeholders}) {nda_clause}"
            "AND f.status != 'missing' AND f.container IS NULL"
        )
        for row in store.conn.execute(sql, c_ids).fetchall():
            rows_by_id.setdefault(str(row["asset_id"]), []).append(row)

    for item in candidates:
        aid = str(item["asset_id"])
        if aid in nda_blocked:
            continue
        cand_path: Path | None = None
        for row in rows_by_id.get(aid, ()):
            resolved, _ext = _resolve_sparam_target(row)
            if resolved is not None and resolved.is_file():
                cand_path = resolved
                break
        if cand_path is None:
            item["reranked_exact"] = False
            continue
        try:
            c_mp = load_multiport_curves(cand_path)
        except (ValueError, OSError):
            item["reranked_exact"] = False
            continue

        _c_freqs, c_mag_map, c_ph_map = _extract_mp_channel_series(c_mp)
        ch_map, align_info = align_port_channels(q_mp, c_mp)
        common_pairs: list[tuple[str, str]] = []
        for q_ch in target_pool:
            c_ch = ch_map.get(q_ch, q_ch)
            if c_ch in c_mag_map:
                common_pairs.append((q_ch, c_ch))
        if not common_pairs:
            item["reranked_exact"] = False
            continue

        all_qa: list[float] = []
        all_cb: list[float] = []
        ch_rmse: dict[str, float] = {}
        compared_chs: list[str] = []
        p_sq_diffs: list[float] = []
        ov_lo_best: float | None = None
        ov_hi_best: float | None = None

        for ch, c_ch in common_pairs:
            q_xs, _q_db, q_pwr = q_mag_map[ch]
            c_xs, _c_db, c_pwr = c_mag_map[c_ch]
            ov_lo = max(q_xs[0], c_xs[0])
            ov_hi = min(q_xs[-1], c_xs[-1])
            if ov_hi <= ov_lo:
                continue
            n_eval = max(16, min(DEFAULT_BINS, max(len(q_xs), len(c_xs))))
            grid = _linspace(ov_lo, ov_hi, n_eval)
            q_sp = _linear_resample(q_xs, q_pwr, grid, np=np)
            c_sp = _linear_resample(c_xs, c_pwr, grid, np=np)
            ch_qa: list[float] = []
            ch_cb: list[float] = []
            for qa_p, cb_p in zip(q_sp, c_sp, strict=True):
                if math.isfinite(qa_p) and math.isfinite(cb_p):
                    ch_qa.append(10.0 * math.log10(max(qa_p, _PWR_FLOOR)))
                    ch_cb.append(10.0 * math.log10(max(cb_p, _PWR_FLOOR)))
            if not ch_qa:
                continue
            ch_rmse[ch] = _rmse(ch_qa, ch_cb, np=np)
            all_qa.extend(ch_qa)
            all_cb.extend(ch_cb)
            compared_chs.append(ch)
            ov_lo_best = ov_lo if ov_lo_best is None else min(ov_lo_best, ov_lo)
            ov_hi_best = ov_hi if ov_hi_best is None else max(ov_hi_best, ov_hi)

            if phase_aware and eff_phase_weight > 0.0 and ch in q_ph_map and c_ch in c_ph_map:
                q_pxs, q_ph_u = q_ph_map[ch]
                c_pxs, c_ph_u = c_ph_map[c_ch]
                ov_p_lo = max(q_pxs[0], c_pxs[0])
                ov_p_hi = min(q_pxs[-1], c_pxs[-1])
                if ov_p_hi > ov_p_lo:
                    p_grid = _linspace(ov_p_lo, ov_p_hi, n_eval)
                    q_ps = _linear_resample(q_pxs, q_ph_u, p_grid, np=np)
                    c_ps = _linear_resample(c_pxs, c_ph_u, p_grid, np=np)
                    for qp, cp in zip(q_ps, c_ps, strict=True):
                        if math.isfinite(qp) and math.isfinite(cp):
                            d = _wrapped_phase_diff_rad(qp, cp)
                            p_sq_diffs.append(d * d)

        if not compared_chs or not all_qa:
            item["reranked_exact"] = False
            continue

        rmse_db = _rmse(all_qa, all_cb, np=np)
        mag_score = 1.0 / (1.0 + rmse_db / _SIMILARITY_SCALE_DB)
        score = mag_score
        phase_compared = False
        phase_rmse_rad: float | None = None
        if phase_aware and eff_phase_weight > 0.0:
            if p_sq_diffs:
                phase_rmse_rad = math.sqrt(sum(p_sq_diffs) / len(p_sq_diffs))
                phase_score = max(0.0, 1.0 - phase_rmse_rad / math.pi)
                score = (1.0 - eff_phase_weight) * mag_score + eff_phase_weight * phase_score
                phase_compared = True
            else:
                score = (1.0 - eff_phase_weight) * mag_score + eff_phase_weight * 0.5

        item["reranked_exact"] = True
        item["channel_rmse_db"] = {k: round(v, 4) for k, v in ch_rmse.items()}
        item["channels_compared"] = compared_chs
        if align_info.get("method") != "identity":
            item["port_alignment"] = align_info
        item["rmse_db"] = round(rmse_db, 4)
        item["score"] = round(score, 6)
        if ov_lo_best is not None and ov_hi_best is not None:
            item["overlap_ghz"] = [round(ov_lo_best, 6), round(ov_hi_best, 6)]
        if phase_aware:
            item["phase_compared"] = phase_compared
            item["phase_rmse_rad"] = round(phase_rmse_rad, 4) if phase_rmse_rad is not None else None
            item["mag_score"] = round(mag_score, 6)

        cand_ports = max(int(item["n_ports"]), int(c_mp.get("n_ports") or 0))
        q_ports = int(q_mp.get("n_ports") or 0)
        if req_channels is not None:
            missing_req = [ch for ch in req_channels if ch not in compared_chs]
            item["channels_total"] = len(req_channels)
            item["channels_omitted_count"] = len(missing_req)
            if not missing_req:
                item["partial_channel_coverage"] = False
                item.pop("partial_channel_coverage_warning", None)
            else:
                item["partial_channel_coverage"] = True
                item["partial_channel_coverage_warning"] = (
                    f"Exact rerank compared {len(compared_chs)} of {len(req_channels)} requested "
                    f"channel(s); missing: {', '.join(missing_req)}."
                )
        else:
            total_expected = max(cand_ports * cand_ports, q_ports * q_ports, len(q_avail))
            omitted = max(0, total_expected - len(compared_chs))
            item["channels_total"] = total_expected
            item["channels_omitted_count"] = omitted
            if omitted == 0:
                item["partial_channel_coverage"] = False
                item.pop("partial_channel_coverage_warning", None)
            else:
                item["partial_channel_coverage"] = True
                item["partial_channel_coverage_warning"] = (
                    f"Exact rerank compared {len(compared_chs)} of {total_expected} "
                    f"channel(s) ({omitted} omitted)."
                )
    return candidates


def search_by_curve(
    store: Store,
    query_freqs_hz: Sequence[float],
    *,
    s11_db: Sequence[float] | None = None,
    s21_db: Sequence[float] | None = None,
    s11_phase_rad: Sequence[float] | None = None,
    phase_aware: bool = False,
    phase_weight: float = 0.25,
    kind: str = "similar",
    n_ports: int | None = None,
    exclude_nda: bool = True,
    query_sha256: str | None = None,
    query_path: str | Path | None = None,
    channels: Sequence[str] | None = None,
    exact_rerank: bool = True,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Search stored waveforms by L2/RMSE similarity to a query curve.

    When ``phase_aware=True`` and ``s11_phase_rad`` is provided, wrapped phase
    distance (radians) against stored ``s11_phase_rad`` BLOBs is blended into
    the similarity score using ``phase_weight`` in ``[0, 1]``. Candidates
    missing stored phase fall back honestly to magnitude-only scoring with
    ``phase_compared=False``.
    """
    if kind not in ("similar", "diagnose"):
        raise ValueError(f"unsupported search kind: {kind!r} (expected 'similar' or 'diagnose')")
    if limit <= 0:
        return []
    eff_phase_weight = max(0.0, min(1.0, float(phase_weight)))

    freqs_list = list(query_freqs_hz)
    if len(freqs_list) < 2:
        return []

    query_channels: dict[str, tuple[list[float], list[float], list[float]]] = {}
    for ch_name, raw_vals in (("s11_db", s11_db), ("s21_db", s21_db)):
        if raw_vals is None:
            continue
        cleaned = _clean_power_series(freqs_list, list(raw_vals))
        if cleaned is not None:
            xs_hz, ys_db, ys_pwr = cleaned
            query_channels[ch_name] = ([x / 1e9 for x in xs_hz], ys_db, ys_pwr)

    q_phase: tuple[list[float], list[float]] | None = None
    if phase_aware and s11_phase_rad is not None and len(s11_phase_rad) == len(freqs_list):
        cleaned_ph = _clean_phase_only_series(freqs_list, list(s11_phase_rad))
        if cleaned_ph is not None:
            ph_xs_hz, ph_unwrapped = cleaned_ph
            q_phase = ([x / 1e9 for x in ph_xs_hz], ph_unwrapped)

    if not query_channels:
        return []

    q_min_ghz = min(xs[0] for xs, _, _ in query_channels.values())
    q_max_ghz = max(xs[-1] for xs, _, _ in query_channels.values())
    if q_max_ghz <= q_min_ghz:
        return []

    np = _get_numpy()
    from .nda import nda_asset_ids

    nda_blocked = nda_asset_ids(store) if exclude_nda else set()
    sha_matches = (
        _exact_sha_asset_ids(store, query_sha256, nda_blocked)
        if query_sha256 and isinstance(query_sha256, str)
        else set()
    )
    rows = _query_candidates(store, q_min_ghz, q_max_ghz, n_ports)
    results: list[dict[str, Any]] = []

    for row in rows:
        if str(row["asset_id"]) in nda_blocked:
            continue
        cand_lo = float(row["f_min_ghz"])
        cand_hi = float(row["f_max_ghz"])
        if cand_hi <= cand_lo:
            continue

        eval_a: list[float] = []
        eval_b: list[float] = []
        compared: list[str] = []
        ov_lo_best: float | None = None
        ov_hi_best: float | None = None

        for ch_name, (q_xs, _q_ys, q_pwr) in query_channels.items():
            blob = row[ch_name]
            if blob is None:
                continue
            cand_vals = decode_f32(blob)
            if not cand_vals or len(cand_vals) < 2:
                continue
            cand_xs = _linspace(cand_lo, cand_hi, len(cand_vals))
            segs = _finite_segments(cand_xs, cand_vals)
            if not segs:
                continue
            ch_hit = False
            for seg_x, seg_y in segs:
                if len(seg_x) < 2:
                    continue
                ov_lo = max(q_xs[0], seg_x[0])
                ov_hi = min(q_xs[-1], seg_x[-1])
                if ov_hi <= ov_lo:
                    continue
                n_eval = max(16, min(DEFAULT_BINS, max(int(row["n_bins"]), len(q_xs))))
                grid = _linspace(ov_lo, ov_hi, n_eval)
                seg_pwr = [10.0 ** (v / 10.0) for v in seg_y]
                q_sample_p = _linear_resample(q_xs, q_pwr, grid, np=np)
                c_sample_p = _linear_resample(seg_x, seg_pwr, grid, np=np)
                for qa_p, cb_p in zip(q_sample_p, c_sample_p, strict=True):
                    if math.isfinite(qa_p) and math.isfinite(cb_p):
                        eval_a.append(10.0 * math.log10(max(qa_p, _PWR_FLOOR)))
                        eval_b.append(10.0 * math.log10(max(cb_p, _PWR_FLOOR)))
                        ch_hit = True
                if ch_hit:
                    ov_lo_best = ov_lo if ov_lo_best is None else min(ov_lo_best, ov_lo)
                    ov_hi_best = ov_hi if ov_hi_best is None else max(ov_hi_best, ov_hi)
            if ch_hit:
                compared.append(ch_name)

        if not compared or ov_lo_best is None or ov_hi_best is None:
            continue

        rmse_db = _rmse(eval_a, eval_b, np=np)
        if not math.isfinite(rmse_db):
            continue
        mag_score = 1.0 / (1.0 + rmse_db / _SIMILARITY_SCALE_DB)
        score = mag_score
        phase_compared = False
        phase_rmse_rad: float | None = None
        if q_phase is not None and eff_phase_weight > 0.0 and row["s11_phase_rad"] is not None:
            c_phase_vals = decode_f32(row["s11_phase_rad"])
            if c_phase_vals and len(c_phase_vals) >= 2:
                c_pxs = _linspace(cand_lo, cand_hi, len(c_phase_vals))
                c_segs = _finite_segments(c_pxs, c_phase_vals)
                q_pxs, q_ph_u = q_phase
                p_sq_diffs: list[float] = []
                for seg_x, seg_p in c_segs:
                    if len(seg_x) < 2:
                        continue
                    ov_p_lo = max(q_pxs[0], seg_x[0])
                    ov_p_hi = min(q_pxs[-1], seg_x[-1])
                    if ov_p_hi <= ov_p_lo:
                        continue
                    n_p_eval = max(16, min(DEFAULT_BINS, max(int(row["n_bins"]), len(q_pxs))))
                    p_grid = _linspace(ov_p_lo, ov_p_hi, n_p_eval)
                    q_ps = _linear_resample(q_pxs, q_ph_u, p_grid, np=np)
                    c_ps = _linear_resample(seg_x, seg_p, p_grid, np=np)
                    for qp, cp in zip(q_ps, c_ps, strict=True):
                        if math.isfinite(qp) and math.isfinite(cp):
                            d = _wrapped_phase_diff_rad(qp, cp)
                            p_sq_diffs.append(d * d)
                if p_sq_diffs:
                    phase_rmse_rad = math.sqrt(sum(p_sq_diffs) / len(p_sq_diffs))
                    phase_score = max(0.0, 1.0 - phase_rmse_rad / math.pi)
                    score = (1.0 - eff_phase_weight) * mag_score + eff_phase_weight * phase_score
                    phase_compared = True
                    if "s11_phase_rad" not in compared:
                        compared.append("s11_phase_rad")
        if q_phase is not None and eff_phase_weight > 0.0 and not phase_compared:
            # Uniform phase prior over [-pi, pi]: E[1 - |d|/pi] = 0.5 so verified phase
            # matches rank above missing-phase curves, which rank above anti-phase mismatches.
            score = (1.0 - eff_phase_weight) * mag_score + eff_phase_weight * 0.5

        q_span = q_max_ghz - q_min_ghz
        overlap_ratio = min(1.0, (ov_hi_best - ov_lo_best) / q_span) if q_span > 0 else 0.0

        cand_n_ports = int(row["n_ports"])
        item: dict[str, Any] = {
            "asset_id": str(row["asset_id"]),
            "kind": str(row["kind"]),
            "n_ports": cand_n_ports,
            "f_min_ghz": cand_lo,
            "f_max_ghz": cand_hi,
            "score": round(score, 6),
            "rmse_db": round(rmse_db, 4),
            "overlap_ghz": [round(ov_lo_best, 6), round(ov_hi_best, 6)],
            "overlap_ratio": round(overlap_ratio, 4),
            "channels_compared": compared,
            "meta": _load_meta(row["meta_json"]),
            "derived": True,
        }
        if query_sha256:
            item["exact_file_match"] = str(row["asset_id"]) in sha_matches
        if cand_n_ports > 2:
            ch_total = cand_n_ports * cand_n_ports
            mag_compared = sum(1 for c in compared if c in ("s11_db", "s21_db"))
            omitted = max(0, ch_total - mag_compared)
            item["channels_total"] = ch_total
            item["channels_omitted_count"] = omitted
            item["partial_channel_coverage"] = True
            item["partial_channel_coverage_warning"] = (
                f"Signature-only comparison covers {mag_compared} of {ch_total} "
                f"{cand_n_ports}-port S-parameter channels ({omitted} omitted); "
                "supply query_path with exact_rerank=True for full multi-port comparison."
            )
        if phase_aware:
            item["phase_compared"] = phase_compared
            item["phase_rmse_rad"] = round(phase_rmse_rad, 4) if phase_rmse_rad is not None else None
            item["mag_score"] = round(mag_score, 6)
        results.append(item)

    results.sort(key=lambda item: (-item["score"], item["rmse_db"], item["asset_id"]))
    if query_path is not None and (exact_rerank or bool(channels)):
        rerank_k = max(int(limit) * 3, 25)
        head = results[:rerank_k]
        _rerank_candidates_exact(
            store,
            head,
            query_path,
            channels=channels,
            phase_aware=phase_aware,
            eff_phase_weight=eff_phase_weight,
            nda_blocked=nda_blocked,
            exclude_nda=exclude_nda,
            np=np,
        )
        head.sort(
            key=lambda item: (
                -item["score"],
                0 if item.get("reranked_exact") else 1,
                item["rmse_db"],
                item["asset_id"],
            )
        )
        top = head[: int(limit)]
    else:
        top = results[: int(limit)]
    if kind == "diagnose":
        for item in top:
            item["related_hints"] = _related_hints(store, item["asset_id"])
    return top


def _estimate_center_and_bw_ghz(
    xs_ghz: list[float],
    ys_db: list[float],
    channel: str,
) -> tuple[float, float] | None:
    """Estimate ``(f0_ghz, bw_ghz)`` for normalized coordinate ``u = (f - f0) / BW``."""
    finite = [(x, y) for x, y in zip(xs_ghz, ys_db, strict=True) if math.isfinite(x) and math.isfinite(y)]
    if len(finite) < 2:
        return None
    fxs = [p[0] for p in finite]
    fys = [p[1] for p in finite]
    span = fxs[-1] - fxs[0]
    if span <= 0.0:
        return None

    if channel == "s21_db":
        peak_idx = max(range(len(fys)), key=lambda i: fys[i])
        f0 = fxs[peak_idx]
        peak_db = fys[peak_idx]
        # -3 dB passband width below peak using negated curve helper.
        bw = _bandwidth_below_db(fxs, [-v for v in fys], -(peak_db - 3.0))
    else:
        dip_idx = min(range(len(fys)), key=lambda i: fys[i])
        f0 = fxs[dip_idx]
        bw = _bandwidth_below_db(fxs, fys, -10.0)
        if bw <= 0.0:
            half_drop = max(fys) - 0.5 * (max(fys) - fys[dip_idx])
            bw = _bandwidth_below_db(fxs, fys, half_drop)
    if bw <= 0.0 or not math.isfinite(bw):
        bw = span
    if bw <= 0.0 or not math.isfinite(f0):
        return None
    return f0, bw


def search_by_normalized_shape(
    store: Store,
    query_freqs_hz: Sequence[float],
    *,
    s11_db: Sequence[float] | None = None,
    s21_db: Sequence[float] | None = None,
    f0_ghz: float | None = None,
    bw_ghz: float | None = None,
    n_ports: int | None = None,
    kind: str = "similar",
    exclude_nda: bool = True,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Cross-band waveform shape search using normalized frequency ``u = (f - f0) / BW``.

    Removes the absolute frequency overlap requirement so scaled filters/antennas
    (e.g., 2.4 GHz vs 10 GHz) match by normalized response shape.
    """
    if kind not in ("similar", "diagnose"):
        raise ValueError(f"unsupported search kind: {kind!r} (expected 'similar' or 'diagnose')")
    if limit <= 0:
        return []
    freqs_list = list(query_freqs_hz)
    if len(freqs_list) < 2:
        return []

    query_channels: dict[str, tuple[list[float], list[float], list[float], float, float]] = {}
    q_f0_opt = _to_finite_float(f0_ghz)
    q_bw_opt = _to_finite_float(bw_ghz)
    for ch_name, raw_vals in (("s11_db", s11_db), ("s21_db", s21_db)):
        if raw_vals is None:
            continue
        cleaned = _clean_power_series(freqs_list, list(raw_vals))
        if cleaned is None:
            continue
        xs_hz, ys_db, ys_pwr = cleaned
        xs_ghz = [x / 1e9 for x in xs_hz]
        est = _estimate_center_and_bw_ghz(xs_ghz, ys_db, ch_name)
        if est is None:
            continue
        eff_f0 = q_f0_opt if (q_f0_opt is not None and q_f0_opt > 0.0) else est[0]
        eff_bw = q_bw_opt if (q_bw_opt is not None and q_bw_opt > 0.0) else est[1]
        if eff_bw <= 0.0:
            continue
        u_vals = [(x - eff_f0) / eff_bw for x in xs_ghz]
        query_channels[ch_name] = (u_vals, ys_db, ys_pwr, eff_f0, eff_bw)

    if not query_channels:
        return []

    if n_ports is not None:
        rows = store.conn.execute(
            "SELECT asset_id, kind, n_ports, f_min_ghz, f_max_ghz, n_points, n_bins, "
            "s11_db, s21_db, s11_phase_rad, meta_json "
            "FROM waveform_signatures WHERE n_ports = ?",
            (int(n_ports),),
        ).fetchall()
    else:
        rows = store.conn.execute(
            "SELECT asset_id, kind, n_ports, f_min_ghz, f_max_ghz, n_points, n_bins, "
            "s11_db, s21_db, s11_phase_rad, meta_json "
            "FROM waveform_signatures"
        ).fetchall()

    np = _get_numpy()
    from .nda import nda_asset_ids

    nda_blocked = nda_asset_ids(store) if exclude_nda else set()
    results: list[dict[str, Any]] = []
    primary_ch = "s11_db" if "s11_db" in query_channels else "s21_db"
    q_f0_rep = query_channels[primary_ch][3]
    q_bw_rep = query_channels[primary_ch][4]

    for row in rows:
        if str(row["asset_id"]) in nda_blocked:
            continue
        cand_lo = float(row["f_min_ghz"])
        cand_hi = float(row["f_max_ghz"])
        if cand_hi <= cand_lo:
            continue

        eval_a: list[float] = []
        eval_b: list[float] = []
        compared: list[str] = []
        ov_lo_best: float | None = None
        ov_hi_best: float | None = None
        cand_f0_rep: float | None = None
        cand_bw_rep: float | None = None

        cand_meta = _load_meta(row["meta_json"])
        for ch_name, (q_u, _q_db, q_pwr, _qf0, _qbw) in query_channels.items():
            blob = row[ch_name]
            if blob is None:
                continue
            cand_vals = decode_f32(blob)
            if not cand_vals or len(cand_vals) < 2:
                continue
            cand_xs = _linspace(cand_lo, cand_hi, len(cand_vals))
            segs = _finite_segments(cand_xs, cand_vals)
            if not segs:
                continue
            meta_f0 = _to_finite_float(cand_meta.get("s11_min_freq_ghz")) if ch_name == "s11_db" else None
            meta_bw = _to_finite_float(cand_meta.get("s11_bw_10db_ghz")) if ch_name == "s11_db" else None
            if meta_f0 is not None and meta_f0 > 0.0 and meta_bw is not None and meta_bw > 0.0:
                est_c: tuple[float, float] | None = (meta_f0, meta_bw)
            else:
                est_c = _estimate_center_and_bw_ghz(cand_xs, cand_vals, ch_name)
                if est_c is not None and meta_f0 is not None and meta_f0 > 0.0:
                    est_c = (meta_f0, est_c[1])
            if est_c is None:
                continue
            c_f0, c_bw = est_c
            if cand_f0_rep is None or ch_name == primary_ch:
                cand_f0_rep, cand_bw_rep = c_f0, c_bw

            ch_hit = False
            for seg_x, seg_y in segs:
                if len(seg_x) < 2:
                    continue
                seg_u = [(x - c_f0) / c_bw for x in seg_x]
                ov_lo = max(q_u[0], seg_u[0])
                ov_hi = min(q_u[-1], seg_u[-1])
                if ov_hi <= ov_lo:
                    continue
                n_eval = max(16, min(DEFAULT_BINS, max(int(row["n_bins"]), len(q_u))))
                grid = _linspace(ov_lo, ov_hi, n_eval)
                seg_pwr = [10.0 ** (v / 10.0) for v in seg_y]
                q_sample_p = _linear_resample(q_u, q_pwr, grid, np=np)
                c_sample_p = _linear_resample(seg_u, seg_pwr, grid, np=np)
                for qa_p, cb_p in zip(q_sample_p, c_sample_p, strict=True):
                    if math.isfinite(qa_p) and math.isfinite(cb_p):
                        eval_a.append(10.0 * math.log10(max(qa_p, _PWR_FLOOR)))
                        eval_b.append(10.0 * math.log10(max(cb_p, _PWR_FLOOR)))
                        ch_hit = True
                if ch_hit:
                    ov_lo_best = ov_lo if ov_lo_best is None else min(ov_lo_best, ov_lo)
                    ov_hi_best = ov_hi if ov_hi_best is None else max(ov_hi_best, ov_hi)
            if ch_hit:
                compared.append(ch_name)

        if not compared or ov_lo_best is None or ov_hi_best is None:
            continue

        rmse_db = _rmse(eval_a, eval_b, np=np)
        if not math.isfinite(rmse_db):
            continue
        score = 1.0 / (1.0 + rmse_db / _SIMILARITY_SCALE_DB)
        q_u_span = query_channels[primary_ch][0][-1] - query_channels[primary_ch][0][0]
        overlap_ratio = min(1.0, (ov_hi_best - ov_lo_best) / q_u_span) if q_u_span > 0 else 0.0
        scale_ratio = (
            round(cand_f0_rep / q_f0_rep, 6)
            if (cand_f0_rep is not None and q_f0_rep > 0.0)
            else None
        )
        results.append(
            {
                "asset_id": str(row["asset_id"]),
                "kind": str(row["kind"]),
                "n_ports": int(row["n_ports"]),
                "f_min_ghz": cand_lo,
                "f_max_ghz": cand_hi,
                "score": round(score, 6),
                "rmse_db": round(rmse_db, 4),
                "query_f0_ghz": round(q_f0_rep, 6),
                "query_bw_ghz": round(q_bw_rep, 6),
                "cand_f0_ghz": round(cand_f0_rep, 6) if cand_f0_rep is not None else None,
                "cand_bw_ghz": round(cand_bw_rep, 6) if cand_bw_rep is not None else None,
                "freq_scale_ratio": scale_ratio,
                "u_overlap": [round(ov_lo_best, 4), round(ov_hi_best, 4)],
                "overlap_ratio": round(overlap_ratio, 4),
                "channels_compared": compared,
                "normalized": True,
                "meta": _load_meta(row["meta_json"]),
                "derived": True,
                "not_a_solver_result": True,
            }
        )

    results.sort(key=lambda item: (-item["score"], item["rmse_db"], item["asset_id"]))
    top = results[: int(limit)]
    if kind == "diagnose":
        for item in top:
            item["related_hints"] = _related_hints(store, item["asset_id"])
    return top
