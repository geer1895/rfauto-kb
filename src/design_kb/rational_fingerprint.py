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


def _to_complex_list(s_values: Sequence[complex]) -> list[complex] | None:
    out: list[complex] = []
    for raw in s_values:
        if isinstance(raw, bool):
            return None
        try:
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
    poles.sort(key=lambda item: (-item["prominence_db"], item["f0_hz"]))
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
    poles.sort(key=lambda item: (-item["prominence_db"], item["f0_hz"]))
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
) -> dict[str, Any]:
    """Compute a dimensionless similarity score in ``[0, 1]`` between two fingerprints."""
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

    freq_sim = _ratio_similarity(fa_f, fb_f)
    q_a = sum_a.get("dominant_q")
    q_b = sum_b.get("dominant_q")
    q_sim = (
        _ratio_similarity(float(q_a), float(q_b))
        if (q_a is not None and q_b is not None and float(q_a) > 0.0 and float(q_b) > 0.0)
        else None
    )

    def _valid_zero_freqs(fp: dict[str, Any]) -> list[float]:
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
                out.append(fz)
        out.sort()
        return out

    zeros_a = _valid_zero_freqs(fp_a)
    zeros_b = _valid_zero_freqs(fp_b)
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


def _solve_linear_complex(mat: list[list[complex]], rhs: list[complex]) -> list[complex] | None:
    """Solve ``mat @ x = rhs`` via Gaussian elimination with partial pivoting (pure stdlib)."""
    n = len(rhs)
    aug = [list(mat[i]) + [rhs[i]] for i in range(n)]
    for col in range(n):
        pivot = max(range(col, n), key=lambda r: abs(aug[r][col]))
        if abs(aug[pivot][col]) < 1e-18:
            return None
        if pivot != col:
            aug[col], aug[pivot] = aug[pivot], aug[col]
        piv_val = aug[col][col]
        for j in range(col, n + 1):
            aug[col][j] /= piv_val
        for r in range(n):
            if r == col:
                continue
            factor = aug[r][col]
            if factor == 0j:
                continue
            for j in range(col, n + 1):
                aug[r][j] -= factor * aug[col][j]
    return [aug[i][n] for i in range(n)]


def _solve_least_squares_complex(
    a_rows: list[list[complex]],
    b_vec: list[complex],
    *,
    reg: float = 1e-12,
) -> list[complex] | None:
    """Solve regularized normal equations ``(A^H A + reg*I) x = A^H b`` (pure stdlib)."""
    m = len(a_rows)
    if m == 0:
        return None
    n = len(a_rows[0])
    ata = [[0j for _ in range(n)] for _ in range(n)]
    atb = [0j for _ in range(n)]
    for i in range(m):
        row = a_rows[i]
        bi = b_vec[i]
        for j in range(n):
            rj = row[j].conjugate()
            atb[j] += rj * bi
            for k in range(j, n):
                ata[j][k] += rj * row[k]
    for j in range(n):
        ata[j][j] += reg
        for k in range(j):
            ata[j][k] = ata[k][j].conjugate()
    return _solve_linear_complex(ata, atb)


def _eval_poly(coeffs: Sequence[complex], z: complex) -> complex:
    """Evaluate monic-leading polynomial ``coeffs[0]*z^d + ... + coeffs[d]`` via Horner's rule."""
    acc = 0j
    for c in coeffs:
        acc = acc * z + c
    return acc


def _poly_roots_complex(coeffs: Sequence[complex], *, max_iters: int = 80) -> list[complex]:
    """Find roots of a complex polynomial via Durand-Kerner iteration (pure stdlib)."""
    lead = coeffs[0]
    if abs(lead) < 1e-18:
        return []
    monic = [c / lead for c in coeffs]
    deg = len(monic) - 1
    if deg <= 0:
        return []
    if deg == 1:
        return [-monic[1]]
    seed_radius = 1.0 + max(abs(c) for c in monic[1:]) * 0.25
    roots = [
        seed_radius * complex(math.cos(2.0 * math.pi * k / deg + 0.17), math.sin(2.0 * math.pi * k / deg + 0.17))
        for k in range(deg)
    ]
    for _ in range(max_iters):
        max_step = 0.0
        for i in range(deg):
            val = _eval_poly(monic, roots[i])
            denom = 1.0 + 0j
            for j in range(deg):
                if j == i:
                    continue
                diff = roots[i] - roots[j]
                if abs(diff) < 1e-15:
                    diff = 1e-12 + 1e-12j
                denom *= diff
            step = val / denom
            roots[i] -= step
            if abs(step) > max_step:
                max_step = abs(step)
        if max_step < 1e-11:
            break
    return roots


def _eval_rational(num: Sequence[complex], den: Sequence[complex], s: complex) -> complex:
    nv = _eval_poly(num, s)
    dv = _eval_poly(den, s)
    if abs(dv) < 1e-18:
        return complex(0.0, 0.0)
    return nv / dv


def fit_complex_loewner_vf(
    freqs_hz: Sequence[float],
    s_values: Sequence[complex],
    *,
    order: int = 4,
    num_order: int | None = None,
    max_iters: int = 6,
) -> dict[str, Any]:
    """Fit a complex rational model ``P(s)/Q(s)`` in normalized frequency (Sanathanan-Koerner / VF).

    Pure standard library (zero required NumPy). Explicitly marks
    ``derived=True``, ``not_a_solver_result=True``, ``is_health_verdict=False``.
    """
    freqs = _to_float_list(freqs_hz)
    vals = _to_complex_list(s_values)
    base: dict[str, Any] = {
        "has_fit": False,
        "method": "sanathanan_koerner_vf_stdlib",
        "order": 0,
        "n_finite_zeros": 0,
        "poles_hz": [],
        "zeros_hz": [],
        "fit_rmse_db": None,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }
    if freqs is None or vals is None or len(freqs) != len(vals) or len(freqs) < 6:
        return {**base, "skip_reason": "insufficient_or_invalid_samples"}
    if freqs[-1] <= freqs[0]:
        return {**base, "skip_reason": "degenerate_frequency_span"}

    n_den = max(1, min(int(order), 8, (len(freqs) - 2) // 2))
    n_num = n_den if num_order is None else max(0, min(int(num_order), n_den))
    f_mid = 0.5 * (freqs[0] + freqs[-1])
    half_span = 0.5 * (freqs[-1] - freqs[0])
    s_grid = [complex(0.0, (f - f_mid) / half_span) for f in freqs]

    # Sanathanan-Koerner iteratively reweighted linear rational fit:
    # sum_{j=0..n_num} b_j s^j - H(s) sum_{k=1..n_den} a_k s^k = H(s)  (a_0 = 1)
    weights = [1.0 for _ in s_grid]
    best_num: list[complex] | None = None
    best_den: list[complex] | None = None
    best_rmse = math.inf
    for _ in range(max(1, int(max_iters))):
        a_rows: list[list[complex]] = []
        b_vec: list[complex] = []
        for sk, hk, wk in zip(s_grid, vals, weights, strict=True):
            row: list[complex] = []
            p = 1.0 + 0j
            for _j in range(n_num + 1):
                row.append(wk * p)
                p *= sk
            p = sk
            for _k in range(1, n_den + 1):
                row.append(-wk * hk * p)
                p *= sk
            a_rows.append(row)
            b_vec.append(wk * hk)
        sol = _solve_least_squares_complex(a_rows, b_vec, reg=1e-12)
        if sol is None:
            break
        num_asc = sol[: n_num + 1]
        den_asc = [1.0 + 0j, *sol[n_num + 1 :]]
        num_desc = list(reversed(num_asc))
        den_desc = list(reversed(den_asc))
        sq_err = 0.0
        new_weights: list[float] = []
        for sk, hk in zip(s_grid, vals, strict=True):
            dv = _eval_poly(den_desc, sk)
            new_weights.append(1.0 / max(abs(dv), 1e-4))
            h_hat = _eval_rational(num_desc, den_desc, sk)
            db_ref = 20.0 * math.log10(max(abs(hk), _MAG_FLOOR))
            db_hat = 20.0 * math.log10(max(abs(h_hat), _MAG_FLOOR))
            diff = db_hat - db_ref
            sq_err += diff * diff
        rmse_db = math.sqrt(sq_err / len(s_grid))
        if math.isfinite(rmse_db) and rmse_db < best_rmse:
            best_rmse = rmse_db
            best_num = num_desc
            best_den = den_desc
        weights = new_weights

    if best_num is None or best_den is None:
        return {**base, "skip_reason": "singular_rational_fit"}

    raw_poles = _poly_roots_complex(best_den)
    raw_zeros = _poly_roots_complex(best_num)
    poles_out: list[dict[str, Any]] = []
    for p in raw_poles:
        sigma_hz = p.real * half_span
        f_hz = f_mid + p.imag * half_span
        bw_hz = 2.0 * abs(sigma_hz)
        q_val = (abs(f_hz) / bw_hz) if bw_hz > 1e-6 else None
        poles_out.append({
            "sigma_hz": round(sigma_hz, 3),
            "f_hz": round(f_hz, 3),
            "q": round(q_val, 4) if q_val is not None else None,
        })
    poles_out.sort(key=lambda item: item["f_hz"])

    zeros_out: list[dict[str, Any]] = []
    for z in raw_zeros:
        sigma_hz = z.real * half_span
        f_hz = f_mid + z.imag * half_span
        zeros_out.append({
            "sigma_hz": round(sigma_hz, 3),
            "f_hz": round(f_hz, 3),
        })
    zeros_out.sort(key=lambda item: item["f_hz"])

    return {
        "has_fit": True,
        "skip_reason": None,
        "method": "sanathanan_koerner_vf_stdlib",
        "order": n_den,
        "n_finite_zeros": len(zeros_out),
        "poles_hz": poles_out,
        "zeros_hz": zeros_out,
        "fit_rmse_db": round(best_rmse, 4),
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }


def _eval_coupling_s_params(
    m_mat: list[list[float]],
    omega_norm: float,
) -> tuple[complex, complex]:
    """Forward evaluate ``(S11, S21)`` for an ``(N+2)x(N+2)`` coupling matrix ``M``."""
    dim = len(m_mat)
    # A = -j*R + Omega*W + M (nodes: 0=S, 1..N=resonators, N+1=L)
    a_mat = [[complex(m_mat[i][j], 0.0) for j in range(dim)] for i in range(dim)]
    a_mat[0][0] += complex(0.0, -1.0)
    a_mat[dim - 1][dim - 1] += complex(0.0, -1.0)
    for k in range(1, dim - 1):
        a_mat[k][k] += complex(omega_norm, 0.0)
    rhs = [1.0 + 0j if i == 0 else 0j for i in range(dim)]
    col0 = _solve_linear_complex(a_mat, rhs)
    if col0 is None:
        return complex(0.0, 0.0), complex(0.0, 0.0)
    s11 = 1.0 + 2.0j * col0[0]
    s21 = -2.0j * col0[dim - 1]
    return s11, s21


def _fold_coupling_matrix(m_mat: list[list[float]]) -> list[list[float]]:
    """Apply exact orthogonal Givens similarity rotations to fold an ``(N+2)x(N+2)`` matrix."""
    dim = len(m_mat)
    mat = [list(row) for row in m_mat]
    if dim <= 3:
        return mat

    def apply_givens(p: int, q: int, c: float, s: float) -> None:
        # Left multiply by G^T and right multiply by G on indices (p, q).
        for j in range(dim):
            ap, aq = mat[p][j], mat[q][j]
            mat[p][j] = c * ap + s * aq
            mat[q][j] = -s * ap + c * aq
        for i in range(dim):
            ap, aq = mat[i][p], mat[i][q]
            mat[i][p] = c * ap + s * aq
            mat[i][q] = -s * ap + c * aq

    # Zero M[0, k] for k >= 2 by rotating (1, k), keeping M[0, 1] as main input coupling.
    for k in range(dim - 2, 1, -1):
        x, y = mat[0][1], mat[0][k]
        r = math.hypot(x, y)
        if r > 1e-15 and abs(y) > 1e-15:
            c, s = x / r, y / r
            apply_givens(1, k, c, s)

    # Zero M[i, i+2..dim-2] sequentially along the interior chain.
    for pivot in range(1, dim - 3):
        for k in range(dim - 2, pivot + 1, -1):
            x, y = mat[pivot][pivot + 1], mat[pivot][k]
            r = math.hypot(x, y)
            if r > 1e-15 and abs(y) > 1e-15:
                c, s = x / r, y / r
                apply_givens(pivot + 1, k, c, s)

    # Symmetrize floating-point rounding residuals.
    for i in range(dim):
        for j in range(i + 1, dim):
            avg = 0.5 * (mat[i][j] + mat[j][i])
            mat[i][j] = avg
            mat[j][i] = avg
    return mat


def extract_coupling_matrix_n2(
    freqs_hz: Sequence[float],
    s11_values: Sequence[complex],
    s21_values: Sequence[complex],
    *,
    f0_hz: float | None = None,
    bw_hz: float | None = None,
    order: int | None = None,
) -> dict[str, Any]:
    """Extract a canonical folded real-symmetric ``N+2`` coupling matrix ``M_ij``.

    Converts bandpass ``(S11, S21)`` sweeps to lowpass prototype ``Omega`` and
    impedance ``Z21``/``Z11``, fits transversal poles/residues via pure-stdlib
    least squares, applies orthogonal Givens folding, and computes the honest
    forward reconstruction residual ``reconstruction_rmse_db``.
    """
    freqs = _to_float_list(freqs_hz)
    s11_c = _to_complex_list(s11_values)
    s21_c = _to_complex_list(s21_values)
    empty: dict[str, Any] = {
        "has_matrix": False,
        "order": 0,
        "n_finite_zeros": 0,
        "f0_hz": None,
        "bw_hz": None,
        "m_matrix": [],
        "couplings": {},
        "reconstruction_rmse_db": None,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }
    if (
        freqs is None
        or s11_c is None
        or s21_c is None
        or len(freqs) != len(s11_c)
        or len(freqs) != len(s21_c)
        or len(freqs) < 7
    ):
        return {**empty, "skip_reason": "insufficient_or_invalid_samples"}

    # Estimate f0 and BW if caller omitted them.
    s21_db = [20.0 * math.log10(max(abs(v), _MAG_FLOOR)) for v in s21_c]
    fp_s21 = extract_rational_fingerprint(freqs, s21_c, mode="s21")
    sum_s21 = fp_s21.get("fingerprint_summary") or {}
    eff_f0 = float(f0_hz) if (f0_hz is not None and f0_hz > 0.0) else (sum_s21.get("dominant_f0_hz") or 0.5 * (freqs[0] + freqs[-1]))
    eff_bw = float(bw_hz) if (bw_hz is not None and bw_hz > 0.0) else (sum_s21.get("bandwidth_hz") or 0.25 * (freqs[-1] - freqs[0]))
    if eff_f0 <= 0.0 or eff_bw <= 0.0:
        return {**empty, "skip_reason": "invalid_center_or_bandwidth"}

    omegas = [(eff_f0 / eff_bw) * (f / eff_f0 - eff_f0 / f) for f in freqs]

    # Determine filter order N from argument or S11 dips / S21 poles inside passband.
    if order is not None:
        n_order = max(1, min(int(order), 6))
    else:
        fp_s11 = extract_rational_fingerprint(freqs, s11_c, mode="s11", max_poles=6)
        n_cand = len(fp_s11.get("poles") or [])
        n_order = max(1, min(n_cand if n_cand >= 1 else 2, 6))

    # Build transversal prototype impedance Z(j*Omega) = (I + S)(I - S)^(-1)
    # Matching A = -j*R + Omega*W + M (S11 = 1 + 2j[A^-1]_00, S21 = -2j[A^-1]_N+1,0):
    #   Z(j*Omega) = j*M_SL - j * B^T (Omega*I + M_core)^(-1) B
    #              = j*M_SL + sum_k r_k / (j*(Omega - lam_k))
    z11_pts: list[complex] = []
    z21_pts: list[complex] = []
    valid_w: list[float] = []
    for w, s11, s21 in zip(omegas, s11_c, s21_c, strict=True):
        # Symmetric 2-port assumption (S22=S11, S12=S21) for 2-trace input.
        delta = (1.0 - s11) * (1.0 - s11) - s21 * s21
        if abs(delta) < 1e-6:
            continue
        valid_w.append(w)
        z11_pts.append(((1.0 + s11) * (1.0 - s11) + s21 * s21) / delta)
        z21_pts.append((2.0 * s21) / delta)

    if len(valid_w) < max(5, n_order + 2):
        return {**empty, "skip_reason": "insufficient_well_conditioned_z_points"}

    # Fit resonator frequencies lam_k via VF on Z21(s) with s = j*Omega.
    # For M_SL != 0, Z21 has degree (n_order, n_order); try strictly proper first.
    f_pseudo = [eff_f0 + 0.5 * eff_bw * w for w in valid_w]
    vf_z = fit_complex_loewner_vf(
        f_pseudo,
        z21_pts,
        order=n_order,
        num_order=max(0, n_order - 1),
    )
    if (
        not vf_z.get("has_fit")
        or len(vf_z.get("poles_hz") or []) != n_order
        or float(vf_z.get("fit_rmse_db") or math.inf) > 1.0
    ):
        vf_z_alt = fit_complex_loewner_vf(
            f_pseudo,
            z21_pts,
            order=n_order,
            num_order=n_order,
        )
        if vf_z_alt.get("has_fit") and len(vf_z_alt.get("poles_hz") or []) == n_order:
            alt_rmse = float(vf_z_alt.get("fit_rmse_db") or math.inf)
            cur_rmse = float(vf_z.get("fit_rmse_db") or math.inf)
            if not vf_z.get("has_fit") or alt_rmse < cur_rmse:
                vf_z = vf_z_alt

    lam_vals: list[float] = []
    if vf_z.get("has_fit") and len(vf_z["poles_hz"]) == n_order:
        for p in vf_z["poles_hz"]:
            lam_vals.append(2.0 * (float(p["f_hz"]) - eff_f0) / eff_bw)
    else:
        lam_vals = [
            -1.0 + 2.0 * k / max(1, n_order - 1) if n_order > 1 else 0.0
            for k in range(n_order)
        ]

    # Solve transversal residues r11_k, r21_k via linear least squares on Z(j*Omega).
    a_z11: list[list[complex]] = []
    a_z21: list[list[complex]] = []
    for w in valid_w:
        row: list[complex] = []
        for lam in lam_vals:
            denom = complex(0.0, w - lam)
            if abs(denom) < 1e-4:
                denom = complex(1e-4, w - lam)
            row.append(1.0 / denom)
        a_z11.append(row)
        a_z21.append([*row, 1.0j])

    r11 = _solve_least_squares_complex(a_z11, z11_pts, reg=1e-10)
    r21 = _solve_least_squares_complex(a_z21, z21_pts, reg=1e-10)
    if r11 is None or r21 is None:
        return {**empty, "skip_reason": "singular_residue_fit"}

    # Construct real-symmetric transversal (N+2)x(N+2) coupling matrix.
    dim = n_order + 2
    m_trans = [[0.0 for _ in range(dim)] for _ in range(dim)]
    m_sl = float(r21[-1].real)
    if abs(m_sl) > 1e-6:
        m_trans[0][dim - 1] = m_trans[dim - 1][0] = m_sl
    for k in range(n_order):
        r11_mag = max(0.0, r11[k].real if r11[k].real > 0.0 else abs(r11[k]))
        ms = math.sqrt(r11_mag)
        if ms > 1e-9:
            ml = r21[k].real / ms
            # Clamp extreme numerical noise while preserving exact symmetric ratio.
            if abs(ml) > 3.0 * ms:
                ml = math.copysign(ms, r21[k].real)
        else:
            ml = 0.0
        m_trans[0][k + 1] = m_trans[k + 1][0] = ms
        m_trans[dim - 1][k + 1] = m_trans[k + 1][dim - 1] = ml
        m_trans[k + 1][k + 1] = -lam_vals[k]

    m_folded = _fold_coupling_matrix(m_trans)

    # Evaluate reconstruction RMSE against measured S21/S11 in dB.
    sq_err = 0.0
    for w, s11_ref, s21_ref in zip(omegas, s11_c, s21_c, strict=True):
        s11_fit, s21_fit = _eval_coupling_s_params(m_folded, w)
        d11 = 20.0 * math.log10(max(abs(s11_fit), _MAG_FLOOR)) - 20.0 * math.log10(max(abs(s11_ref), _MAG_FLOOR))
        d21 = 20.0 * math.log10(max(abs(s21_fit), _MAG_FLOOR)) - 20.0 * math.log10(max(abs(s21_ref), _MAG_FLOOR))
        sq_err += 0.5 * (d11 * d11 + d21 * d21)
    recon_rmse_db = math.sqrt(sq_err / len(omegas))

    m_rounded = [[round(val, 6) for val in row] for row in m_folded]
    m_main = [round(m_folded[i][i + 1], 6) for i in range(1, dim - 2)]
    m_diag = [round(m_folded[i][i], 6) for i in range(1, dim - 1)]
    m_cross: list[dict[str, Any]] = []
    for i in range(1, dim - 1):
        for j in range(i + 2, dim - 1):
            if abs(m_folded[i][j]) > 1e-4:
                m_cross.append({"i": i, "j": j, "value": round(m_folded[i][j], 6)})

    # Count finite zeros from extracted S21 fingerprint.
    n_zeros = int(sum_s21.get("n_zeros") or 0)
    return {
        "has_matrix": True,
        "skip_reason": None,
        "order": n_order,
        "n_finite_zeros": n_zeros,
        "f0_hz": round(eff_f0, 3),
        "bw_hz": round(eff_bw, 3),
        "m_matrix": m_rounded,
        "couplings": {
            "m_sl": round(m_folded[0][dim - 1], 6),
            "m_s1": round(m_folded[0][1], 6),
            "m_nl": round(m_folded[dim - 2][dim - 1], 6),
            "m_diag": m_diag,
            "m_main": m_main,
            "m_cross": m_cross,
        },
        "reconstruction_rmse_db": round(recon_rmse_db, 4),
        "s21_peak_db": round(max(s21_db), 4),
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }


def compare_coupling_matrices(
    cm_a: dict[str, Any],
    cm_b: dict[str, Any],
) -> dict[str, Any]:
    """Scale-invariant Frobenius similarity between two canonical ``N+2`` coupling matrices."""
    if not cm_a.get("has_matrix") or not cm_b.get("has_matrix"):
        return {
            "similarity": None,
            "skip_reason": "missing_coupling_matrix",
            "derived": True,
            "not_a_solver_result": True,
            "is_health_verdict": False,
        }
    ma = cm_a.get("m_matrix") or []
    mb = cm_b.get("m_matrix") or []
    if len(ma) != len(mb) or not ma:
        return {
            "similarity": 0.0,
            "skip_reason": "order_mismatch",
            "order_a": cm_a.get("order"),
            "order_b": cm_b.get("order"),
            "derived": True,
            "not_a_solver_result": True,
            "is_health_verdict": False,
        }
    diff_sq = 0.0
    norm_a = 0.0
    norm_b = 0.0
    for i in range(len(ma)):
        for j in range(len(ma)):
            va, vb = abs(float(ma[i][j])), abs(float(mb[i][j]))
            diff_sq += (va - vb) ** 2
            norm_a += va * va
            norm_b += vb * vb
    denom = math.sqrt(norm_a) + math.sqrt(norm_b)
    rel_err = (math.sqrt(diff_sq) / denom) if denom > 1e-12 else 0.0
    return {
        "similarity": round(max(0.0, min(1.0, 1.0 - rel_err)), 6),
        "skip_reason": None,
        "order": cm_a.get("order"),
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
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    text = raw.decode("latin-1")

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
