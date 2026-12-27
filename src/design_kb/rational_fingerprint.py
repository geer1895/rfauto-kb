"""Dominant poles/Q and finite transmission zeros fingerprint for S-parameters.

Pure-stdlib core with zero top-level numerical library imports. Extracts
local resonant modes (peaks in ``|S21|`` or dips in ``|S11|``) with 3-point
parabolic refinement, loaded ``Q`` factors, damped pole approximations, and
finite transmission zeros (sharp notches in ``|S21|``).

All outputs are derived descriptive telemetry and explicitly carry:
- ``derived=True``
- ``not_a_solver_result=True``
- ``is_health_verdict=False``
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from importlib import import_module
from pathlib import Path
from typing import Any

from .connectors.sparam_file import _complex, _parse_s_name
from .readers.touchstone import (
    info_from_parsed,
    iter_points_1x,
    iter_points_2x,
    parse_touchstone_stream,
    ports_from_name,
)

_MAX_TOUCHSTONE_BYTES = 256 << 20
_MIN_SWEEP_POINTS = 5
_MAG_FLOOR = 1e-12
_FLAT_RANGE_DB = 0.5
_HALF_POWER_DB = -10.0 * math.log10(0.5)  # ~3.0103 dB exact RLC half-power drop
_VALID_MODES = frozenset({"auto", "s11", "s21"})


def _try_numpy() -> Any:
    """Lazily import optional ``numpy`` if needed by callers; core uses pure stdlib."""
    try:
        return import_module("numpy")
    except ImportError:
        return None


def _base_empty(skip_reason: str, *, mode: str = "auto", n_points: int = 0) -> dict[str, Any]:
    return {
        "has_features": False,
        "skip_reason": skip_reason,
        "mode_requested": mode,
        "detected_mode": None,
        "n_points": n_points,
        "f_min_hz": None,
        "f_max_hz": None,
        "poles": [],
        "zeros": [],
        "fingerprint_summary": {
            "n_poles": 0,
            "n_zeros": 0,
            "dominant_f0_hz": None,
            "dominant_q": None,
            "lowest_zero_hz": None,
            "highest_zero_hz": None,
            "bandwidth_hz": None,
        },
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }


def _to_complex_list(s_values: Sequence[complex | tuple[float, float] | list[float]]) -> list[complex] | None:
    out: list[complex] = []
    for raw in s_values:
        if isinstance(raw, bool):
            return None
        try:
            if isinstance(raw, (tuple, list)):
                if len(raw) != 2 or isinstance(raw[0], bool) or isinstance(raw[1], bool):
                    return None
                c = complex(float(raw[0]), float(raw[1]))
            else:
                c = complex(raw)
        except (TypeError, ValueError):
            return None
        if not (math.isfinite(c.real) and math.isfinite(c.imag)):
            return None
        out.append(c)
    return out


def _to_float_list(values: Sequence[float]) -> list[float] | None:
    out: list[float] = []
    for raw in values:
        if isinstance(raw, bool):
            return None
        try:
            f = float(raw)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(f):
            return None
        out.append(f)
    return out


def _find_local_maxima(ys: Sequence[float]) -> list[int]:
    """Return indices of strict local maxima (using center index for flat plateaus)."""
    n = len(ys)
    indices: list[int] = []
    i = 1
    while i < n - 1:
        if ys[i] >= ys[i - 1]:
            start = i
            while i + 1 < n and ys[i + 1] == ys[start]:
                i += 1
            end = i
            if end < n - 1 and ys[start] > ys[start - 1] and ys[end] > ys[end + 1]:
                indices.append((start + end) // 2)
        i += 1
    return indices


def _peak_prominence(ys: Sequence[float], idx: int) -> tuple[float, float, float]:
    """Exact 1D topographic prominence for a local maximum at ``idx``.

    Returns ``(prominence, left_min, right_min)``.
    """
    y0 = ys[idx]
    n = len(ys)

    left_min = y0
    j = idx - 1
    while j >= 0:
        if ys[j] < left_min:
            left_min = ys[j]
        if ys[j] > y0:
            break
        j -= 1

    right_min = y0
    j = idx + 1
    while j < n:
        if ys[j] < right_min:
            right_min = ys[j]
        if ys[j] > y0:
            break
        j += 1

    ref = max(left_min, right_min)
    return max(0.0, y0 - ref), left_min, right_min


def _refine_extremum(
    freqs: Sequence[float],
    ys: Sequence[float],
    idx: int,
    *,
    is_max: bool,
) -> tuple[float, float]:
    """3-point quadratic refinement around ``idx`` supporting non-uniform grids.

    Returns ``(f_refined_hz, y_refined)``.
    """
    if idx <= 0 or idx >= len(freqs) - 1:
        return freqs[idx], ys[idx]

    x0 = freqs[idx - 1] - freqs[idx]
    x2 = freqs[idx + 1] - freqs[idx]
    scale = max(abs(x0), abs(x2))
    if scale <= 0.0:
        return freqs[idx], ys[idx]

    u0 = x0 / scale
    u2 = x2 / scale
    y0, y1, y2 = ys[idx - 1], ys[idx], ys[idx + 1]

    d0 = u0 * (u0 - u2)
    d1 = -u0 * u2
    d2 = u2 * (u2 - u0)
    if d0 == 0.0 or d1 == 0.0 or d2 == 0.0:
        return freqs[idx], ys[idx]

    a = y0 / d0 + y1 / d1 + y2 / d2
    b = -(y0 * u2 / d0) - (y1 * (u0 + u2) / d1) - (y2 * u0 / d2)

    if is_max and a >= 0.0:
        return freqs[idx], ys[idx]
    if not is_max and a <= 0.0:
        return freqs[idx], ys[idx]

    u_v = -b / (2.0 * a)
    if not math.isfinite(u_v) or u_v < u0 or u_v > u2:
        return freqs[idx], ys[idx]
    max_step = 0.5 * min(abs(u0), abs(u2))
    if abs(u_v) > max_step:
        return freqs[idx], ys[idx]

    y_v = a * u_v * u_v + b * u_v + y1
    if not math.isfinite(y_v):
        return freqs[idx], ys[idx]
    max_y_delta = max(abs(y1 - y0), abs(y2 - y1))
    if abs(y_v - y1) > max_y_delta:
        return freqs[idx], ys[idx]
    if is_max and y_v < y1:
        y_v = y1
    elif not is_max and y_v > y1:
        y_v = y1
    return freqs[idx] + u_v * scale, y_v


def _interpolate_crossing_left(
    freqs: Sequence[float],
    ys: Sequence[float],
    idx: int,
    target: float,
    *,
    above_to_below: bool,
) -> float | None:
    for j in range(idx - 1, -1, -1):
        y_cur = ys[j]
        y_prev = ys[j + 1]
        if above_to_below:
            hit = y_cur <= target < y_prev
        else:
            hit = y_cur >= target > y_prev
        if hit:
            span = y_prev - y_cur
            if span == 0.0:
                return freqs[j]
            t = (target - y_cur) / span
            return freqs[j] + t * (freqs[j + 1] - freqs[j])
    return None


def _interpolate_crossing_right(
    freqs: Sequence[float],
    ys: Sequence[float],
    idx: int,
    target: float,
    *,
    above_to_below: bool,
) -> float | None:
    n = len(ys)
    for j in range(idx + 1, n):
        y_cur = ys[j]
        y_prev = ys[j - 1]
        if above_to_below:
            hit = y_cur <= target < y_prev
        else:
            hit = y_cur >= target > y_prev
        if hit:
            span = y_prev - y_cur
            if span == 0.0:
                return freqs[j]
            t = (y_prev - target) / span
            return freqs[j - 1] + t * (freqs[j] - freqs[j - 1])
    return None


def _median(values: Sequence[float]) -> float:
    s = sorted(values)
    mid = len(s) // 2
    if len(s) % 2 == 1:
        return s[mid]
    return 0.5 * (s[mid - 1] + s[mid])


def _detect_mode(mag_db: Sequence[float], min_prominence_db: float) -> str:
    """Heuristically classify a sweep as ``s11``-like or ``s21``-like."""
    max_db = max(mag_db)
    min_db = min(mag_db)
    med_db = _median(mag_db)

    # Check whether the curve has at least one prominent local maximum (passband peak).
    max_indices = _find_local_maxima(mag_db)
    has_peak = any(_peak_prominence(mag_db, i)[0] >= min_prominence_db for i in max_indices)

    neg_db = [-v for v in mag_db]
    min_indices = _find_local_maxima(neg_db)
    has_dip = any(_peak_prominence(neg_db, i)[0] >= min_prominence_db for i in min_indices)

    if has_peak and not has_dip:
        return "s21"
    if has_dip and not has_peak:
        # High baseline (median close to max) with isolated sharp dips matches S11.
        if (max_db - med_db) <= max(3.0, 0.25 * (max_db - min_db)):
            return "s11"
        return "s21"
    # Both peaks and dips exist: bandpass with transmission zeros -> s21.
    if has_peak and has_dip:
        return "s21"
    return "s21"


def _extract_poles_s21(
    freqs: Sequence[float],
    mag_db: Sequence[float],
    *,
    min_prominence_db: float,
    max_poles: int,
) -> list[dict[str, Any]]:
    poles: list[dict[str, Any]] = []
    for idx in _find_local_maxima(mag_db):
        prom, _left_min, _right_min = _peak_prominence(mag_db, idx)
        if prom < min_prominence_db:
            continue
        f0_hz, peak_db = _refine_extremum(freqs, mag_db, idx, is_max=True)
        target_db = peak_db - _HALF_POWER_DB
        f_low = _interpolate_crossing_left(freqs, mag_db, idx, target_db, above_to_below=True)
        f_high = _interpolate_crossing_right(freqs, mag_db, idx, target_db, above_to_below=True)
        if f_low is not None and f_high is not None and f_high > f_low:
            bw_hz: float | None = f_high - f_low
            q_loaded: float | None = f0_hz / bw_hz if bw_hz > 0.0 else None
            pole_approx: list[float] | None = [-bw_hz / 2.0, f0_hz]
        else:
            bw_hz = None
            q_loaded = None
            pole_approx = None
        poles.append({
            "f0_hz": f0_hz,
            "s_mag_db": peak_db,
            "prominence_db": prom,
            "bw_hz": bw_hz,
            "q_loaded": q_loaded,
            "pole_approx_hz": pole_approx,
            "index": idx,
        })
    poles.sort(key=lambda item: (-item["s_mag_db"], -item["prominence_db"], item["f0_hz"]))
    return poles[: max(0, max_poles)]


def _extract_poles_s11(
    freqs: Sequence[float],
    mag_db: Sequence[float],
    *,
    min_prominence_db: float,
    max_poles: int,
) -> list[dict[str, Any]]:
    neg_db = [-v for v in mag_db]
    saddle_indices = _find_local_maxima(mag_db)
    n = len(mag_db)
    poles: list[dict[str, Any]] = []
    for idx in _find_local_maxima(neg_db):
        prom, _left_neg_min, _right_neg_min = _peak_prominence(neg_db, idx)
        if prom < min_prominence_db:
            continue
        f0_hz, dip_db = _refine_extremum(freqs, mag_db, idx, is_max=False)
        # Clamp left/right scans at adjacent local maxima (saddle points) and use
        # the lower adjacent shoulder as the local baseline so dual-resonance notches
        # do not merge and halve loaded Q.
        left_bound = max((m for m in saddle_indices if m < idx), default=0)
        right_bound = min((m for m in saddle_indices if m > idx), default=n - 1)
        left_peak_db = max(mag_db[left_bound : idx + 1])
        right_peak_db = max(mag_db[idx : right_bound + 1])
        baseline_db = min(left_peak_db, right_peak_db)
        p_base = 10.0 ** (baseline_db / 10.0)
        p_dip = 10.0 ** (dip_db / 10.0)
        target_db = 10.0 * math.log10(max(0.5 * (p_base + p_dip), _MAG_FLOOR * _MAG_FLOOR))
        sub_freqs = freqs[left_bound : right_bound + 1]
        sub_ys = mag_db[left_bound : right_bound + 1]
        sub_idx = idx - left_bound
        f_low = _interpolate_crossing_left(sub_freqs, sub_ys, sub_idx, target_db, above_to_below=False)
        f_high = _interpolate_crossing_right(sub_freqs, sub_ys, sub_idx, target_db, above_to_below=False)
        if f_low is not None and f_high is not None and f_high > f_low:
            bw_hz: float | None = f_high - f_low
            q_loaded: float | None = f0_hz / bw_hz if bw_hz > 0.0 else None
            pole_approx: list[float] | None = [-bw_hz / 2.0, f0_hz]
        else:
            bw_hz = None
            q_loaded = None
            pole_approx = None
        poles.append({
            "f0_hz": f0_hz,
            "s_mag_db": dip_db,
            "prominence_db": prom,
            "bw_hz": bw_hz,
            "q_loaded": q_loaded,
            "pole_approx_hz": pole_approx,
            "index": idx,
        })
    poles.sort(key=lambda item: (item["s_mag_db"], -item["prominence_db"], item["f0_hz"]))
    return poles[: max(0, max_poles)]


def _extract_zeros_s21(
    freqs: Sequence[float],
    mag_db: Sequence[float],
    *,
    min_prominence_db: float,
    max_zeros: int,
) -> list[dict[str, Any]]:
    neg_db = [-v for v in mag_db]
    global_max = max(mag_db)
    zeros: list[dict[str, Any]] = []
    for idx in _find_local_maxima(neg_db):
        prom, _left_neg_min, _right_neg_min = _peak_prominence(neg_db, idx)
        if prom < min_prominence_db:
            continue
        f_zero_hz, zero_db = _refine_extremum(freqs, mag_db, idx, is_max=False)
        depth_db = global_max - zero_db
        if depth_db < min_prominence_db:
            continue
        zeros.append({
            "f_zero_hz": f_zero_hz,
            "s_mag_db": zero_db,
            "depth_db": depth_db,
            "prominence_db": prom,
            "index": idx,
        })
    zeros.sort(key=lambda item: (-item["depth_db"], -item["prominence_db"], item["f_zero_hz"]))
    return zeros[: max(0, max_zeros)]


def extract_rational_fingerprint(
    freqs_hz: Sequence[float],
    s_values: Sequence[complex],
    *,
    mode: str = "auto",
    max_poles: int = 6,
    max_zeros: int = 6,
    min_prominence_db: float = 3.0,
) -> dict[str, Any]:
    """Extract dominant poles/Q and finite transmission zeros from a complex S(f) sweep."""
    mode_norm = str(mode or "auto").strip().lower()
    if mode_norm not in _VALID_MODES:
        raise ValueError(f"mode must be one of {sorted(_VALID_MODES)}, got {mode!r}")

    if len(freqs_hz) != len(s_values):
        return _base_empty("length_mismatch", mode=mode_norm, n_points=min(len(freqs_hz), len(s_values)))
    n = len(freqs_hz)
    if n < _MIN_SWEEP_POINTS:
        return _base_empty("insufficient_points", mode=mode_norm, n_points=n)

    freqs = _to_float_list(freqs_hz)
    if freqs is None:
        return _base_empty("non_finite_freq", mode=mode_norm, n_points=n)
    vals = _to_complex_list(s_values)
    if vals is None:
        return _base_empty("non_finite_values", mode=mode_norm, n_points=n)

    if any(later <= earlier for earlier, later in zip(freqs, freqs[1:], strict=False)):
        return _base_empty("non_monotonic_freq", mode=mode_norm, n_points=n)

    mag_db = [20.0 * math.log10(max(abs(v), _MAG_FLOOR)) for v in vals]
    span_db = max(mag_db) - min(mag_db)
    if span_db < _FLAT_RANGE_DB:
        return _base_empty("flat_response", mode=mode_norm, n_points=n)

    prom_thr = max(0.1, float(min_prominence_db))
    detected_mode = _detect_mode(mag_db, prom_thr) if mode_norm == "auto" else mode_norm

    if detected_mode == "s11":
        poles = _extract_poles_s11(
            freqs, mag_db, min_prominence_db=prom_thr, max_poles=max_poles
        )
        zeros: list[dict[str, Any]] = []
    else:
        poles = _extract_poles_s21(
            freqs, mag_db, min_prominence_db=prom_thr, max_poles=max_poles
        )
        zeros = _extract_zeros_s21(
            freqs, mag_db, min_prominence_db=prom_thr, max_zeros=max_zeros
        )

    has_features = bool(poles or zeros)
    summary = {
        "n_poles": len(poles),
        "n_zeros": len(zeros),
        "dominant_f0_hz": poles[0]["f0_hz"] if poles else None,
        "dominant_q": poles[0]["q_loaded"] if poles else None,
        "lowest_zero_hz": min((z["f_zero_hz"] for z in zeros), default=None),
        "highest_zero_hz": max((z["f_zero_hz"] for z in zeros), default=None),
        "bandwidth_hz": poles[0]["bw_hz"] if poles else None,
    }
    return {
        "has_features": has_features,
        "skip_reason": None if has_features else "no_prominent_features",
        "mode_requested": mode_norm,
        "detected_mode": detected_mode,
        "n_points": n,
        "f_min_hz": freqs[0],
        "f_max_hz": freqs[-1],
        "poles": poles,
        "zeros": zeros,
        "fingerprint_summary": summary,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }


def _ratio_similarity(a: float, b: float) -> float | None:
    if a <= 0.0 or b <= 0.0 or not (math.isfinite(a) and math.isfinite(b)):
        return None
    return min(a, b) / max(a, b)


def compare_rational_fingerprints(
    fp_a: dict[str, Any],
    fp_b: dict[str, Any],
    *,
    normalize_band: bool = False,
) -> dict[str, Any]:
    """Compute a dimensionless similarity score in ``[0, 1]`` between two fingerprints.

    When ``normalize_band=True``, pole and zero frequencies are normalized by each
    fingerprint's dominant mode frequency ``f0`` so equivalent topologies operating
    at scaled frequency bands (e.g., 2.4 GHz vs 10 GHz) compare directly.
    """
    sum_a = fp_a.get("fingerprint_summary") or {}
    sum_b = fp_b.get("fingerprint_summary") or {}

    f_a = sum_a.get("dominant_f0_hz")
    f_b = sum_b.get("dominant_f0_hz")
    fa_f: float | None = None
    fb_f: float | None = None
    if f_a is not None and not isinstance(f_a, bool):
        try:
            fa_f = float(f_a)
        except (TypeError, ValueError):
            fa_f = None
    if f_b is not None and not isinstance(f_b, bool):
        try:
            fb_f = float(f_b)
        except (TypeError, ValueError):
            fb_f = None
    if (
        fa_f is None
        or fb_f is None
        or not (math.isfinite(fa_f) and math.isfinite(fb_f))
        or fa_f <= 0.0
        or fb_f <= 0.0
    ):
        return {
            "similarity": None,
            "skip_reason": "missing_dominant_mode",
            "normalized_band": bool(normalize_band),
            "freq_scale_ratio": None,
            "components": {
                "freq_similarity": None,
                "q_similarity": None,
                "zero_count_similarity": None,
                "zero_freq_similarity": None,
            },
            "derived": True,
            "not_a_solver_result": True,
            "is_health_verdict": False,
        }

    scale_a = fa_f if normalize_band else 1.0
    scale_b = fb_f if normalize_band else 1.0
    freq_scale_ratio = round(fb_f / fa_f, 6)

    def _valid_pole_freqs(fp: dict[str, Any], scale: float) -> list[float]:
        out: list[float] = []
        for p in fp.get("poles") or []:
            raw_p = p.get("f0_hz") if isinstance(p, dict) else None
            if raw_p is None or isinstance(raw_p, bool):
                continue
            try:
                fpz = float(raw_p)
            except (TypeError, ValueError):
                continue
            if math.isfinite(fpz) and fpz > 0.0:
                out.append(fpz / scale)
        out.sort()
        return out

    if normalize_band:
        poles_a = _valid_pole_freqs(fp_a, scale_a)
        poles_b = _valid_pole_freqs(fp_b, scale_b)
        if poles_a and poles_b:
            pair_p = min(len(poles_a), len(poles_b))
            p_ratios = [_ratio_similarity(poles_a[i], poles_b[i]) for i in range(pair_p)]
            p_valid = [r for r in p_ratios if r is not None]
            freq_sim = (sum(p_valid) / len(p_valid)) if p_valid else 1.0
        else:
            freq_sim = 1.0
    else:
        freq_sim = _ratio_similarity(fa_f, fb_f)

    q_a = sum_a.get("dominant_q")
    q_b = sum_b.get("dominant_q")
    q_sim = (
        _ratio_similarity(float(q_a), float(q_b))
        if (q_a is not None and q_b is not None and float(q_a) > 0.0 and float(q_b) > 0.0)
        else None
    )

    def _valid_zero_freqs(fp: dict[str, Any], scale: float) -> list[float]:
        out: list[float] = []
        for z in fp.get("zeros") or []:
            raw_z = z.get("f_zero_hz") if isinstance(z, dict) else None
            if raw_z is None or isinstance(raw_z, bool):
                continue
            try:
                fz = float(raw_z)
            except (TypeError, ValueError):
                continue
            if math.isfinite(fz) and fz > 0.0:
                out.append(fz / scale)
        out.sort()
        return out

    zeros_a = _valid_zero_freqs(fp_a, scale_a)
    zeros_b = _valid_zero_freqs(fp_b, scale_b)
    nz_a, nz_b = len(zeros_a), len(zeros_b)
    if nz_a == 0 and nz_b == 0:
        zero_count_sim = 1.0
        zero_freq_sim: float | None = None
    elif nz_a == 0 or nz_b == 0:
        zero_count_sim = 0.0
        zero_freq_sim = None
    else:
        zero_count_sim = min(nz_a, nz_b) / max(nz_a, nz_b)
        pair_count = min(nz_a, nz_b)
        ratios = [
            _ratio_similarity(zeros_a[i], zeros_b[i])
            for i in range(pair_count)
        ]
        valid = [r for r in ratios if r is not None]
        zero_freq_sim = sum(valid) / len(valid) if valid else None

    weighted: list[tuple[float, float]] = []
    if freq_sim is not None:
        weighted.append((0.45, freq_sim))
    if q_sim is not None:
        weighted.append((0.25, q_sim))
    weighted.append((0.15, zero_count_sim))
    if zero_freq_sim is not None:
        weighted.append((0.15, zero_freq_sim))

    total_w = sum(w for w, _ in weighted)
    score = sum(w * v for w, v in weighted) / total_w if total_w > 0.0 else None
    if score is not None:
        score = max(0.0, min(1.0, score))

    return {
        "similarity": round(score, 6) if score is not None else None,
        "skip_reason": None if score is not None else "insufficient_overlap",
        "normalized_band": bool(normalize_band),
        "freq_scale_ratio": freq_scale_ratio,
        "components": {
            "freq_similarity": round(freq_sim, 6) if freq_sim is not None else None,
            "q_similarity": round(q_sim, 6) if q_sim is not None else None,
            "zero_count_similarity": round(zero_count_sim, 6),
            "zero_freq_similarity": round(zero_freq_sim, 6) if zero_freq_sim is not None else None,
        },
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }


def extract_rational_from_touchstone(
    path: Path | str,
    *,
    port_pair: tuple[int, int] = (2, 1),
    mode: str = "auto",
    max_poles: int = 6,
    max_zeros: int = 6,
    min_prominence_db: float = 3.0,
) -> dict[str, Any]:
    """Read a Touchstone 1.0/2.0 file via ``design_kb.readers.touchstone`` and fingerprint it."""
    file_path = Path(path)
    mode_norm = str(mode or "auto").strip().lower()
    if mode_norm not in _VALID_MODES:
        raise ValueError(f"mode must be one of {sorted(_VALID_MODES)}, got {mode!r}")

    if not file_path.is_file():
        return _base_empty("file_not_found", mode=mode_norm)

    with open(file_path, "rb") as handle:
        raw = handle.read(_MAX_TOUCHSTONE_BYTES)
    from .textutil import decode_touchstone_bytes

    text = decode_touchstone_bytes(raw)

    hint = ports_from_name(file_path.name)
    parsed = parse_touchstone_stream(text, n_ports_hint=hint)
    info = info_from_parsed(parsed, name=file_path.name)

    option = parsed.get("option") or {}
    parameter = str(option.get("parameter") or info.parameter or "").upper()
    data_format = str(option.get("format") or info.data_format or "").upper()
    if parameter != "S":
        return _base_empty("non_s_parameter", mode=mode_norm)
    if data_format not in ("DB", "MA", "RI"):
        return _base_empty("unsupported_format", mode=mode_norm)

    if info.version_2:
        points_iter, meta = iter_points_2x(parsed)
        n_ports_hint = meta.get("n_ports")
        if not meta.get("assembled"):
            return _base_empty("touchstone_2x_not_assembled", mode=mode_norm)
    else:
        if info.n_ports is None:
            return _base_empty("unknown_port_count", mode=mode_norm)
        points_iter, _ = iter_points_1x(parsed, info)
        n_ports_hint = info.n_ports

    target_ij = (int(port_pair[0]), int(port_pair[1]))
    freqs_hz: list[float] = []
    s_values: list[complex] = []

    for freq_hz, names, pairs in points_iter:
        size = math.isqrt(len(names))
        port_hint = n_ports_hint or (size if size * size == len(names) else None)
        found: complex | None = None
        for name, (first, second) in zip(names, pairs, strict=False):
            ij = _parse_s_name(name, n_ports_hint=port_hint)
            if ij == target_ij:
                found = _complex(first, second, data_format)
                break
        if found is None:
            continue
        freqs_hz.append(float(freq_hz))
        s_values.append(found)

    if not freqs_hz:
        return _base_empty("port_pair_not_found", mode=mode_norm)

    eff_mode = mode_norm
    if eff_mode == "auto":
        eff_mode = "s11" if target_ij[0] == target_ij[1] else "s21"

    fp = extract_rational_fingerprint(
        freqs_hz,
        s_values,
        mode=eff_mode,
        max_poles=max_poles,
        max_zeros=max_zeros,
        min_prominence_db=min_prominence_db,
    )
    fp["port_pair"] = list(target_ij)
    fp["source_file"] = file_path.name
    return fp
