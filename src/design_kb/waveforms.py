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
_DEFAULT_OPTION = {
    "freq_unit": "GHZ",
    "parameter": "S",
    "format": "MA",
    "reference_impedance_comment": "50",
}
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


def _clean_series(
    freqs_hz: Sequence[float],
    values: Sequence[float],
) -> tuple[list[float], list[float]] | None:
    """Pair, validate finite values, sort by frequency, and average duplicates."""
    if len(freqs_hz) != len(values):
        return None
    pairs: list[tuple[float, float]] = []
    for f_raw, v_raw in zip(freqs_hz, values, strict=True):
        f = _to_finite_float(f_raw)
        v = _to_finite_float(v_raw)
        if f is not None and v is not None:
            pairs.append((f, v))
    if len(pairs) < 2:
        return None
    pairs.sort(key=lambda item: item[0])

    xs: list[float] = []
    ys: list[float] = []
    idx = 0
    total = len(pairs)
    while idx < total:
        freq = pairs[idx][0]
        acc = pairs[idx][1]
        count = 1
        idx += 1
        while idx < total and pairs[idx][0] == freq:
            acc += pairs[idx][1]
            count += 1
            idx += 1
        xs.append(freq)
        ys.append(acc / count)

    if len(xs) < 2 or xs[-1] <= xs[0]:
        return None
    return xs, ys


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
        db = _to_finite_float(db_raw)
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
        db = _to_finite_float(db_raw)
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
        xs11, re11, im11, ys11_db, ph11_u = s11_complex
        re_rs = _linear_resample(xs11, re11, target_hz, np=np)
        im_rs = _linear_resample(xs11, im11, target_hz, np=np)
        resampled_s11 = [
            20.0 * math.log10(max(math.hypot(r, im), _DB_FLOOR))
            if (math.isfinite(r) and math.isfinite(im))
            else math.nan
            for r, im in zip(re_rs, im_rs, strict=True)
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
    s11_min_freq_ghz: float | None = None
    s11_bw_10db_ghz: float | None = None
    if s11_complex is not None:
        xs11_m, _, _, ys11_m, _ = s11_complex
        min_idx = min(range(len(ys11_m)), key=lambda i: ys11_m[i])
        s11_min_db = round(ys11_m[min_idx], 4)
        s11_min_freq_ghz = round(xs11_m[min_idx] / 1e9, 6)
        s11_bw_10db_ghz = _bandwidth_below_db([x / 1e9 for x in xs11_m], ys11_m, -10.0)
    elif s11_power is not None:
        xs11_m, ys11_m, _ = s11_power
        min_idx = min(range(len(ys11_m)), key=lambda i: ys11_m[i])
        s11_min_db = round(ys11_m[min_idx], 4)
        s11_min_freq_ghz = round(xs11_m[min_idx] / 1e9, 6)
        s11_bw_10db_ghz = _bandwidth_below_db([x / 1e9 for x in xs11_m], ys11_m, -10.0)

    s21_max_db: float | None = None
    s21_min_db: float | None = None
    if s21_power is not None:
        _, ys21_m, _ = s21_power
        s21_max_db = round(max(ys21_m), 4)
        s21_min_db = round(min(ys21_m), 4)

    meta: dict[str, Any] = {
        "s11_min_db": s11_min_db,
        "s11_min_freq_ghz": s11_min_freq_ghz,
        "s11_bw_10db_ghz": s11_bw_10db_ghz,
        "s21_max_db": s21_max_db,
        "s21_min_db": s21_min_db,
        "derived": True,
        "derived_method": _DERIVED_METHOD,
    }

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
        db = 20.0 * math.log10(mag) if mag > 0.0 else -math.inf
        return db, ang_rad
    if fmt == "RI":
        re_val = float(first)
        im_val = float(second)
        if not (math.isfinite(re_val) and math.isfinite(im_val)):
            return math.nan, math.nan
        mag = math.hypot(re_val, im_val)
        db = 20.0 * math.log10(mag) if mag > 0.0 else -math.inf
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

    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    text = raw.decode("latin-1")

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
        point_iter, meta2 = iter_points_2x(parsed)
        if not meta2.get("assembled") or not meta2.get("n_ports"):
            raise ValueError(f"cannot assemble Touchstone 2.0 matrix in {file_path.name}")
        n_ports = int(meta2["n_ports"])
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
        point_iter, _ = iter_points_1x(parsed, info)

    freqs_hz: list[float] = []
    s11_db: list[float] = []
    s11_phase_rad: list[float] = []
    s21_db: list[float] = []
    saw_s11 = False
    saw_s21 = False

    s11_keys = ("s11", "s1_1")
    s21_keys = ("s21", "s2_1")

    for freq_hz, names, pairs in point_iter:
        if not math.isfinite(freq_hz):
            continue
        by_name = {n.lower(): p for n, p in zip(names, pairs, strict=True)}
        p11 = next((by_name[k] for k in s11_keys if k in by_name), None)
        p21 = next((by_name[k] for k in s21_keys if k in by_name), None) if n_ports >= 2 else None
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

    return {
        "n_ports": n_ports,
        "freqs_hz": freqs_hz,
        "s11_db": s11_db if saw_s11 else None,
        "s11_phase_rad": s11_phase_rad if saw_s11 else None,
        "s21_db": s21_db if saw_s21 else None,
    }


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
    try:
        with open(file_path, encoding="utf-8-sig", errors="replace", newline="") as handle:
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

    if freq_scale_opt is None:
        # Bare 'freq'/'frequency': infer unit safely by order of magnitude.
        max_f = max(abs(f) for f in raw_freqs)
        if max_f >= 1e6:
            freq_scale = 1.0
        elif max_f >= 1e3:
            freq_scale = 1e6
        else:
            freq_scale = 1e9
    else:
        freq_scale = freq_scale_opt

    freqs_hz = [f * freq_scale for f in raw_freqs]
    return {
        "n_ports": max_port,
        "freqs_hz": freqs_hz,
        "s11_db": s11_db if saw_s11 else None,
        "s11_phase_rad": s11_phase if (saw_s11 and saw_s11_phase) else None,
        "s21_db": s21_db if saw_s21 else None,
        "s21_source_pair": src21_pair if saw_s21 else None,
    }


def _attach_rational_fingerprint(feats: dict[str, Any], mp: dict[str, Any]) -> None:
    """Attach pure-stdlib pole/Q/zero fingerprint to extracted waveform features."""
    try:
        from .rational_fingerprint import extract_rational_fingerprint

        s_comp = mp.get("s_params_complex") or {}
        if "s21" in s_comp and len(s_comp["s21"]) >= 5:
            feats["rational_fingerprint"] = extract_rational_fingerprint(
                mp["freqs_hz"], s_comp["s21"], mode="s21"
            )
        elif "s11" in s_comp and len(s_comp["s11"]) >= 5:
            feats["rational_fingerprint"] = extract_rational_fingerprint(
                mp["freqs_hz"], s_comp["s11"], mode="s11"
            )
    except Exception:
        return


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
        )
        _attach_rational_fingerprint(feats, mp)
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
    store_signature(store, asset_id, sig, kind=kind)
    _index_features_best_effort(store, asset_id, path)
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
    if ext in _TS_EXTS or ext == "csv":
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
        if os.path.commonpath([str(root_resolved), str(target_resolved)]) != str(root_resolved):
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
    try:
        if ext in _TS_EXTS:
            curves = load_touchstone_curves(target)
        elif ext == "csv":
            curves = load_csv_sparams_curves(target)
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

    feats: dict[str, Any] | None = None
    try:
        from .waveform_features import extract_waveform_features, load_multiport_curves

        mp = load_multiport_curves(target)
        feats = extract_waveform_features(
            mp["freqs_hz"],
            mp["s_params_complex"],
            s_params_db=mp.get("s_params_db"),
            n_ports=mp["n_ports"],
        )
        _attach_rational_fingerprint(feats, mp)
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
                if ext in _TS_EXTS:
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
            if target is None or (ext not in _TS_EXTS and ext != "csv"):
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


def _channel_finite_span(
    f_lo: float,
    f_hi: float,
    vals: list[float],
) -> tuple[float, float] | None:
    """Return ``(first_finite_f, last_finite_f)`` for a uniformly spaced signature array."""
    xs = _linspace(f_lo, f_hi, len(vals))
    finite_xs = [x for x, v in zip(xs, vals, strict=True) if math.isfinite(v)]
    if not finite_xs:
        return None
    return finite_xs[0], finite_xs[-1]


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
    f_min_ghz: float,
    f_max_ghz: float,
    s11_max_db: float | None = None,
    s21_min_db: float | None = None,
    s21_max_db: float | None = None,
    n_ports: int | None = None,
    min_coverage: float = 0.8,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Rank stored waveforms against an S-parameter specification mask.

    Filters overlapping frequency ranges first, skips ``NaN`` gaps without
    extrapolating, evaluates dense points in narrow bands, computes
    ``coverage_ratio`` across ``[f_min_ghz, f_max_ghz]``, and requires
    ``coverage_ratio >= min_coverage`` for ``satisfied=True``.
    """
    if limit <= 0:
        return []
    lo = _to_finite_float(f_min_ghz)
    hi = _to_finite_float(f_max_ghz)
    if lo is None or hi is None or hi < lo:
        return []

    s11_ub = _to_finite_float(s11_max_db)
    s21_lb = _to_finite_float(s21_min_db)
    s21_ub = _to_finite_float(s21_max_db)
    need_s11 = s11_ub is not None
    need_s21 = s21_lb is not None or s21_ub is not None
    cov_req = max(0.0, min(1.0, float(min_coverage)))

    np = _get_numpy()
    rows = _query_candidates(store, lo, hi, n_ports)
    results: list[dict[str, Any]] = []

    for row in rows:
        row_lo = float(row["f_min_ghz"])
        row_hi = float(row["f_max_ghz"])
        win_lo = max(lo, row_lo)
        win_hi = min(hi, row_hi)
        if win_hi < win_lo:
            continue

        s11_vals = decode_f32(row["s11_db"]) if need_s11 else None
        s21_vals = decode_f32(row["s21_db"]) if need_s21 else None
        if need_s11 and (not s11_vals or len(s11_vals) < 2):
            continue
        if need_s21 and (not s21_vals or len(s21_vals) < 2):
            continue

        margins: list[float] = []
        violations: list[float] = []
        cov_ratios: list[float] = []

        if need_s11 and s11_vals is not None and s11_ub is not None:
            cov_ratios.append(_channel_coverage(row_lo, row_hi, s11_vals, lo, hi))
            sampled = _uniform_sample_window(row_lo, row_hi, s11_vals, win_lo, win_hi, np=np)
            for val in sampled:
                margin = s11_ub - val
                margins.append(margin)
                violations.append(max(0.0, -margin))

        if need_s21 and s21_vals is not None:
            cov_ratios.append(_channel_coverage(row_lo, row_hi, s21_vals, lo, hi))
            sampled = _uniform_sample_window(row_lo, row_hi, s21_vals, win_lo, win_hi, np=np)
            if s21_lb is not None:
                for val in sampled:
                    margin = val - s21_lb
                    margins.append(margin)
                    violations.append(max(0.0, -margin))
            if s21_ub is not None:
                for val in sampled:
                    margin = s21_ub - val
                    margins.append(margin)
                    violations.append(max(0.0, -margin))

        if not need_s11 and not need_s21:
            span = hi - lo
            coverage_ratio = 1.0 if span <= 0.0 else max(0.0, min(1.0, (win_hi - win_lo) / span))
            margin_db = 0.0
            violation_db = 0.0
            satisfied = coverage_ratio >= cov_req
        else:
            if not margins:
                continue
            coverage_ratio = min(cov_ratios) if cov_ratios else 0.0
            margin_db = min(margins)
            violation_db = max(violations)
            satisfied = violation_db == 0.0 and coverage_ratio >= cov_req

        results.append(
            {
                "asset_id": str(row["asset_id"]),
                "kind": str(row["kind"]),
                "n_ports": int(row["n_ports"]),
                "f_min_ghz": row_lo,
                "f_max_ghz": row_hi,
                "satisfied": satisfied,
                "coverage_ratio": round(coverage_ratio, 4),
                "violation_db": round(violation_db, 4),
                "margin_db": round(margin_db, 4),
                "meta": _load_meta(row["meta_json"]),
                "derived": True,
            }
        )

    results.sort(
        key=lambda item: (
            0 if item["satisfied"] else 1,
            item["violation_db"],
            -item["coverage_ratio"],
            -item["margin_db"],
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
            visited.add(target)
            next_depth = depth + 1
            hint = _describe_hint_node(store, target, rel, direction, next_depth)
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
) -> dict[str, Any] | None:
    if node_id.startswith(_NOTE_PREFIX):
        note_id = node_id[len(_NOTE_PREFIX) :]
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


def search_by_curve(
    store: Store,
    query_freqs_hz: Sequence[float],
    *,
    s11_db: Sequence[float] | None = None,
    s21_db: Sequence[float] | None = None,
    kind: str = "similar",
    n_ports: int | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Search stored waveforms by L2/RMSE similarity to a query curve."""
    if kind not in ("similar", "diagnose"):
        raise ValueError(f"unsupported search kind: {kind!r} (expected 'similar' or 'diagnose')")
    if limit <= 0:
        return []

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

    if not query_channels:
        return []

    q_min_ghz = min(xs[0] for xs, _, _ in query_channels.values())
    q_max_ghz = max(xs[-1] for xs, _, _ in query_channels.values())
    if q_max_ghz <= q_min_ghz:
        return []

    np = _get_numpy()
    rows = _query_candidates(store, q_min_ghz, q_max_ghz, n_ports)
    results: list[dict[str, Any]] = []

    for row in rows:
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
        score = 1.0 / (1.0 + rmse_db / _SIMILARITY_SCALE_DB)
        q_span = q_max_ghz - q_min_ghz
        overlap_ratio = min(1.0, (ov_hi_best - ov_lo_best) / q_span) if q_span > 0 else 0.0

        item: dict[str, Any] = {
            "asset_id": str(row["asset_id"]),
            "kind": str(row["kind"]),
            "n_ports": int(row["n_ports"]),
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
        results.append(item)

    results.sort(key=lambda item: (-item["score"], item["rmse_db"], item["asset_id"]))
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
    results: list[dict[str, Any]] = []
    primary_ch = "s11_db" if "s11_db" in query_channels else "s21_db"
    q_f0_rep = query_channels[primary_ch][3]
    q_bw_rep = query_channels[primary_ch][4]

    for row in rows:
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


# ---------------------------------------------------------------------------
# Wave W8: PAA / SAX lower-bound pruning & lightweight IVF-PQ waveform search
# ---------------------------------------------------------------------------

_SAX_BREAKPOINTS: dict[int, tuple[float, ...]] = {
    3: (-0.430727, 0.430727),
    4: (-0.674490, 0.0, 0.674490),
    5: (-0.841621, -0.253347, 0.253347, 0.841621),
    6: (-0.967422, -0.430727, 0.0, 0.430727, 0.967422),
    7: (-1.067571, -0.565949, -0.180012, 0.180012, 0.565949, 1.067571),
    8: (-1.150349, -0.674490, -0.318639, 0.0, 0.318639, 0.674490, 1.150349),
    9: (-1.220640, -0.764710, -0.430727, -0.139710, 0.139710, 0.430727, 0.764710, 1.220640),
    10: (-1.281552, -0.841621, -0.524401, -0.253347, 0.0, 0.253347, 0.524401, 0.841621, 1.281552),
}


def _z_normalize_curve(values: Sequence[float]) -> list[float]:
    clean = [float(v) if math.isfinite(float(v)) else 0.0 for v in values]
    n = len(clean)
    if n == 0:
        return []
    mean = sum(clean) / n
    var = sum((x - mean) * (x - mean) for x in clean) / n
    std = math.sqrt(var)
    if std <= 1e-12:
        return [0.0] * n
    return [(x - mean) / std for x in clean]


def compute_paa(
    curve: Sequence[float],
    segments: int = 8,
    *,
    z_norm: bool = True,
) -> list[float]:
    """Compute Piecewise Aggregate Approximation (PAA) of a 1-D waveform curve."""
    seg_n = max(1, int(segments))
    src = _z_normalize_curve(curve) if z_norm else [float(v) if math.isfinite(float(v)) else 0.0 for v in curve]
    n = len(src)
    if n == 0:
        return [0.0] * seg_n
    if seg_n >= n:
        return [src[min(n - 1, int(i * n / seg_n))] for i in range(seg_n)]
    out: list[float] = []
    for i in range(seg_n):
        lo = i * n / seg_n
        hi = (i + 1) * n / seg_n
        i_lo = int(math.floor(lo))
        i_hi = int(math.ceil(hi))
        acc = 0.0
        w_sum = 0.0
        for idx in range(i_lo, min(i_hi, n)):
            ov = min(hi, float(idx + 1)) - max(lo, float(idx))
            if ov > 0.0:
                acc += ov * src[idx]
                w_sum += ov
        out.append(acc / w_sum if w_sum > 0.0 else 0.0)
    return out


def compute_sax(
    curve: Sequence[float],
    segments: int = 8,
    alphabet_size: int = 8,
) -> str:
    """Compute Symbolic Aggregate approXimation (SAX) string with Gaussian breakpoints."""
    alpha = int(alphabet_size)
    if alpha not in _SAX_BREAKPOINTS:
        raise ValueError(f"alphabet_size must be in 3..10, got {alphabet_size}")
    bps = _SAX_BREAKPOINTS[alpha]
    paa = compute_paa(curve, segments=segments, z_norm=True)
    chars: list[str] = []
    for val in paa:
        idx = 0
        while idx < len(bps) and val >= bps[idx]:
            idx += 1
        chars.append(chr(ord("a") + idx))
    return "".join(chars)


def sax_mindist(
    sax_a: str,
    sax_b: str,
    *,
    original_len: int,
    alphabet_size: int = 8,
) -> float:
    """Exact SAX MINDIST lower bound to Euclidean distance of z-normalized curves."""
    if len(sax_a) != len(sax_b) or not sax_a:
        raise ValueError("SAX strings must be non-empty and have equal length")
    alpha = int(alphabet_size)
    if alpha not in _SAX_BREAKPOINTS:
        raise ValueError(f"alphabet_size must be in 3..10, got {alphabet_size}")
    bps = _SAX_BREAKPOINTS[alpha]
    n = max(1, int(original_len))
    w = len(sax_a)
    acc = 0.0
    for ca, cb in zip(sax_a, sax_b, strict=True):
        ia = ord(ca) - ord("a")
        ib = ord(cb) - ord("a")
        if abs(ia - ib) <= 1:
            continue
        hi_idx = max(ia, ib)
        lo_idx = min(ia, ib)
        d = bps[hi_idx - 1] - bps[lo_idx]
        acc += d * d
    return math.sqrt((n / w) * acc)


def _sq_l2(a: Sequence[float], b: Sequence[float]) -> float:
    return sum((x - y) * (x - y) for x, y in zip(a, b, strict=True))


def _kmeans_deterministic(
    vecs: list[list[float]],
    k: int,
    *,
    seed: int = 42,
    max_iters: int = 8,
) -> tuple[list[list[float]], list[int]]:
    import random

    n = len(vecs)
    if n == 0:
        return [], []
    dim = len(vecs[0])
    k_eff = max(1, min(int(k), n))
    rng = random.Random(seed)
    # Deterministic spread init starting from a fixed seed sample.
    first = rng.randrange(n)
    centroids = [list(vecs[first])]
    for _ in range(1, k_eff):
        best_idx = 0
        best_d = -1.0
        step = max(1, n // 64)
        for idx in range(0, n, step):
            d_min = min(_sq_l2(vecs[idx], c) for c in centroids)
            if d_min > best_d:
                best_d = d_min
                best_idx = idx
        centroids.append(list(vecs[best_idx]))

    assign = [0] * n
    for _ in range(max(1, int(max_iters))):
        changed = False
        sums = [[0.0] * dim for _ in range(k_eff)]
        counts = [0] * k_eff
        for i, v in enumerate(vecs):
            best_c = 0
            best_d = _sq_l2(v, centroids[0])
            for c_idx in range(1, k_eff):
                d = _sq_l2(v, centroids[c_idx])
                if d < best_d:
                    best_d = d
                    best_c = c_idx
            if assign[i] != best_c:
                assign[i] = best_c
                changed = True
            counts[best_c] += 1
            s_row = sums[best_c]
            for j in range(dim):
                s_row[j] += v[j]
        for c_idx in range(k_eff):
            cnt = counts[c_idx]
            if cnt > 0:
                inv = 1.0 / cnt
                centroids[c_idx] = [x * inv for x in sums[c_idx]]
        if not changed:
            break
    return centroids, assign


class IvfPqWaveformIndex:
    """Clean-room IVF-PQ approximate waveform search index (pure stdlib, optional NumPy)."""

    def __init__(
        self,
        *,
        n_lists: int = 16,
        n_subspaces: int = 8,
        n_codewords: int = 16,
        seed: int = 42,
    ) -> None:
        self.n_lists = max(1, int(n_lists))
        self.n_subspaces = max(1, int(n_subspaces))
        self.n_codewords = max(2, min(int(n_codewords), 64))
        self.seed = int(seed)
        self._dim = 0
        self._sub_slices: list[tuple[int, int]] = []
        self._centroids: list[list[float]] = []
        self._codebooks: list[list[list[float]]] = []
        self._lists: list[list[tuple[int, bytes]]] = []
        self._ids: list[str] = []
        self._curves: list[list[float]] = []
        self._curves_np: Any = None
        self._centroids_np: Any = None

    def build(
        self,
        ids: Sequence[str],
        curves: Sequence[Sequence[float]],
        *,
        max_train: int = 512,
        max_iters: int = 6,
    ) -> IvfPqWaveformIndex:
        if len(ids) != len(curves):
            raise ValueError("ids and curves must have equal length")
        self._ids = [str(i) for i in ids]
        self._curves = [[float(v) if math.isfinite(float(v)) else 0.0 for v in c] for c in curves]
        n = len(self._curves)
        if n == 0:
            self._dim = 0
            self._centroids = []
            self._codebooks = []
            self._lists = []
            self._curves_np = None
            self._centroids_np = None
            return self
        dim = len(self._curves[0])
        if dim == 0 or any(len(c) != dim for c in self._curves):
            raise ValueError("all curves must be non-empty and share identical length")
        self._dim = dim
        m = min(self.n_subspaces, dim)
        self._sub_slices = [
            (i * dim // m, (i + 1) * dim // m)
            for i in range(m)
        ]

        stride = max(1, n // max(1, int(max_train)))
        train_vecs = self._curves[::stride]
        k_lists = max(1, min(self.n_lists, n))
        self._centroids, _ = _kmeans_deterministic(
            train_vecs, k_lists, seed=self.seed, max_iters=max_iters
        )

        # Compute residual codebooks per subspace from training vectors.
        self._codebooks = []
        for s_idx, (lo, hi) in enumerate(self._sub_slices):
            sub_train = [v[lo:hi] for v in train_vecs]
            k_cw = max(1, min(self.n_codewords, len(sub_train)))
            cb, _ = _kmeans_deterministic(
                sub_train, k_cw, seed=self.seed + 17 * (s_idx + 1), max_iters=max_iters
            )
            self._codebooks.append(cb)

        self._lists = [[] for _ in range(len(self._centroids))]
        np = _get_numpy()
        if np is not None:
            c_mat = np.asarray(self._curves, dtype=np.float32)
            cent_mat = np.asarray(self._centroids, dtype=np.float32)
            self._curves_np = c_mat
            self._centroids_np = cent_mat
            # Fast coarse assignment via matrix distance.
            c_sq = np.sum(c_mat * c_mat, axis=1, keepdims=True)
            cent_sq = np.sum(cent_mat * cent_mat, axis=1, keepdims=True).T
            dists = c_sq + cent_sq - 2.0 * (c_mat @ cent_mat.T)
            list_assign = np.argmin(dists, axis=1).tolist()
            # Fast PQ encoding per subspace.
            codes_cols: list[list[int]] = []
            for s_idx, (lo, hi) in enumerate(self._sub_slices):
                sub_mat = c_mat[:, lo:hi]
                cb_mat = np.asarray(self._codebooks[s_idx], dtype=np.float32)
                s_sq = np.sum(sub_mat * sub_mat, axis=1, keepdims=True)
                cb_sq = np.sum(cb_mat * cb_mat, axis=1, keepdims=True).T
                sd = s_sq + cb_sq - 2.0 * (sub_mat @ cb_mat.T)
                codes_cols.append(np.argmin(sd, axis=1).tolist())
            for i in range(n):
                code = bytes(col[i] for col in codes_cols)
                self._lists[int(list_assign[i])].append((i, code))
        else:
            self._curves_np = None
            self._centroids_np = None
            for i, vec in enumerate(self._curves):
                best_l = 0
                best_ld = _sq_l2(vec, self._centroids[0])
                for l_idx in range(1, len(self._centroids)):
                    d = _sq_l2(vec, self._centroids[l_idx])
                    if d < best_ld:
                        best_ld = d
                        best_l = l_idx
                code_bytes = bytearray(len(self._sub_slices))
                for s_idx, (lo, hi) in enumerate(self._sub_slices):
                    sub = vec[lo:hi]
                    cb = self._codebooks[s_idx]
                    best_cw = 0
                    best_cd = _sq_l2(sub, cb[0])
                    for cw_idx in range(1, len(cb)):
                        d = _sq_l2(sub, cb[cw_idx])
                        if d < best_cd:
                            best_cd = d
                            best_cw = cw_idx
                    code_bytes[s_idx] = best_cw
                self._lists[best_l].append((i, bytes(code_bytes)))
        return self

    def search(
        self,
        query_curve: Sequence[float],
        *,
        top_k: int = 10,
        n_probe: int = 4,
        rerank_factor: int = 4,
    ) -> dict[str, Any]:
        n = len(self._ids)
        if n == 0 or not self._centroids:
            return {
                "results": [],
                "n_candidates_scored": 0,
                "n_reranked": 0,
                "n_total": 0,
                "derived": True,
                "not_a_solver_result": True,
                "is_health_verdict": False,
            }
        q = [float(v) if math.isfinite(float(v)) else 0.0 for v in query_curve]
        if len(q) != self._dim:
            raise ValueError(f"query length {len(q)} does not match index dim {self._dim}")

        probe_n = max(1, min(int(n_probe), len(self._centroids)))
        k_out = max(1, min(int(top_k), n))
        rerank_n = max(k_out, min(n, k_out * max(1, int(rerank_factor))))

        # 1) Find nearest coarse inverted lists.
        list_dists = [(_sq_l2(q, c), idx) for idx, c in enumerate(self._centroids)]
        list_dists.sort(key=lambda pair: (pair[0], pair[1]))
        probed = [idx for _d, idx in list_dists[:probe_n]]

        # 2) Precompute Asymmetric Distance Computation (ADC) lookup table.
        adc_tables: list[list[float]] = []
        for s_idx, (lo, hi) in enumerate(self._sub_slices):
            q_sub = q[lo:hi]
            adc_tables.append([_sq_l2(q_sub, cw) for cw in self._codebooks[s_idx]])

        # 3) Score candidates in probed buckets via O(M) table lookups.
        approx: list[tuple[float, int]] = []
        m = len(self._sub_slices)
        for l_idx in probed:
            for doc_idx, code in self._lists[l_idx]:
                dist_est = 0.0
                for s_idx in range(m):
                    dist_est += adc_tables[s_idx][code[s_idx]]
                approx.append((dist_est, doc_idx))

        approx.sort(key=lambda pair: (pair[0], pair[1]))
        shortlist = [doc_idx for _d, doc_idx in approx[:rerank_n]]

        # 4) Exact RMSE rerank on shortlisted candidates.
        inv_dim = 1.0 / self._dim
        exact_scored: list[tuple[float, str]] = []
        for doc_idx in shortlist:
            rmse = math.sqrt(_sq_l2(q, self._curves[doc_idx]) * inv_dim)
            exact_scored.append((rmse, self._ids[doc_idx]))
        exact_scored.sort(key=lambda pair: (pair[0], pair[1]))

        out = [
            {
                "asset_id": aid,
                "rmse_db": round(rmse, 6),
                "score": round(1.0 / (1.0 + rmse / _SIMILARITY_SCALE_DB), 6),
                "derived": True,
                "not_a_solver_result": True,
                "is_health_verdict": False,
            }
            for rmse, aid in exact_scored[:k_out]
        ]
        return {
            "results": out,
            "n_candidates_scored": len(approx),
            "n_reranked": len(shortlist),
            "n_lists_probed": probe_n,
            "n_total": n,
            "derived": True,
            "not_a_solver_result": True,
            "is_health_verdict": False,
        }
