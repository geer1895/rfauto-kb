"""Physics-aware derived RF waveform feature extraction (pure Python + optional NumPy).

Every quantity returned by this module (resonances, fractional bandwidth,
loaded Q, group delay, multi-port amplitude/phase imbalance, isolation coupling,
and IFFT time-domain reflectometry peaks) is *derived* from recorded S-parameter
sweeps and explicitly tagged with:

- ``"derived": True``
- ``"not_a_solver_result": True``
- ``"derived_method": ...``

Zero required third-party numerical libraries: a radix-2 Cooley-Tukey FFT/IFFT
fallback runs when ``numpy`` is unavailable, and ``numpy.fft.ifft`` is used
automatically when installed.
"""

from __future__ import annotations

import cmath
import json
import math
import re
import statistics
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .readers.sparams_csv import (
    _infer_port_hint,
    _infer_single_col,
    detect_vna_csv_dialect_from_stream,
    is_vna_end_marker,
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

DERIVED_METHOD = "rf_waveform_features_v2"
_DB_FLOOR = 1e-12
_MAX_GD_POINTS = 64
_DEFAULT_OPTION = {
    "freq_unit": "GHZ",
    "parameter": "S",
    "format": "MA",
    "reference_impedance_comment": "50",
}
_PORT_KEY_RE = re.compile(r"^s\s*\(?\s*(\d+)\s*[,_]?\s*(\d+)\s*\)?$", re.IGNORECASE)
_PORT_KEY_SEP_RE = re.compile(r"^s(\d+)_(\d+)$", re.IGNORECASE)
_NOMINAL_PHASE_DEGS = (0.0, 90.0, -90.0, 180.0)


def _get_numpy() -> Any | None:
    """Return ``numpy`` if available, otherwise ``None`` (pure-Python fallback)."""
    try:
        import numpy as np
    except ImportError:
        return None
    return np


def _to_finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _sanitize_json(obj: Any) -> Any:
    """Recursively replace non-finite floats (NaN/Inf) with ``None`` for strict JSON safety."""
    if isinstance(obj, bool) or obj is None:
        return obj
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, int | str):
        return obj
    if isinstance(obj, dict):
        return {str(k): _sanitize_json(v) for k, v in obj.items()}
    if isinstance(obj, list | tuple):
        return [_sanitize_json(v) for v in obj]
    return obj


def _normalize_port_key(key: str) -> str:
    """Normalize port-pair keys such as ``'S11'``, ``'s1_1'``, ``'S(2,1)'`` to canonical form."""
    cleaned = str(key).strip().lower()
    m_sep = _PORT_KEY_SEP_RE.match(cleaned)
    if m_sep:
        i, j = int(m_sep.group(1)), int(m_sep.group(2))
        return f"s{i}{j}" if (i < 10 and j < 10) else f"s{i}_{j}"
    m = _PORT_KEY_RE.match(cleaned)
    if m:
        i, j = int(m.group(1)), int(m.group(2))
        return f"s{i}{j}" if (i < 10 and j < 10) else f"s{i}_{j}"
    return cleaned


def _port_pair_from_key(key: str) -> tuple[int, int] | None:
    m_sep = _PORT_KEY_SEP_RE.match(key)
    if m_sep:
        return int(m_sep.group(1)), int(m_sep.group(2))
    m = _PORT_KEY_RE.match(key)
    if m:
        return int(m.group(1)), int(m.group(2))
    return None


def _to_complex(sample: Any) -> complex | None:
    """Accept ``complex`` or ``(re, im)`` 2-sequence; return ``None`` if non-finite."""
    if sample is None or isinstance(sample, bool):
        return None
    if isinstance(sample, complex):
        return sample if (math.isfinite(sample.real) and math.isfinite(sample.imag)) else None
    if isinstance(sample, tuple | list) and len(sample) == 2:
        re_v = _to_finite_float(sample[0])
        im_v = _to_finite_float(sample[1])
        if re_v is None or im_v is None:
            return None
        return complex(re_v, im_v)
    return None


def _pair_to_complex(first: float, second: float, data_format: str) -> complex | None:
    """Convert a Touchstone pair in ``RI``, ``MA``, or ``DB`` to complex ``(re, im)``."""
    fmt = data_format.upper()
    a = _to_finite_float(first)
    b = _to_finite_float(second)
    if a is None or b is None:
        return None
    if fmt == "RI":
        return complex(a, b)
    if fmt == "MA":
        if a < 0.0:
            return None
        ang = math.radians(b)
        return complex(a * math.cos(ang), a * math.sin(ang))
    if fmt == "DB":
        mag = 10.0 ** (a / 20.0)
        if not math.isfinite(mag):
            return None
        ang = math.radians(b)
        return complex(mag * math.cos(ang), mag * math.sin(ang))
    return None


def _complex_to_db(z: complex) -> float:
    return 20.0 * math.log10(max(abs(z), _DB_FLOOR))


def _unwrap_phase(phases_rad: Sequence[float]) -> list[float]:
    """Delegate phase unwrapping to shared ``waveforms.unwrap_phase``."""
    from .waveforms import unwrap_phase

    return unwrap_phase(phases_rad)


def _wrap_deg(angle_deg: float) -> float:
    """Wrap angle in degrees to ``[-180, 180]``."""
    wrapped = ((angle_deg + 180.0) % 360.0) - 180.0
    if wrapped == -180.0 and angle_deg > 0.0:
        return 180.0
    return wrapped


def _circular_dist_deg(a_deg: float, b_deg: float) -> float:
    return abs(_wrap_deg(a_deg - b_deg))


def _next_pow2(n: int) -> int:
    if n <= 1:
        return 1
    return 1 << (n - 1).bit_length()


def _fft_radix2(samples: Sequence[complex], *, inverse: bool = False) -> list[complex]:
    """Pure-Python iterative radix-2 Cooley-Tukey FFT/IFFT (zero-pads to power of 2)."""
    n_in = len(samples)
    if n_in == 0:
        return []
    n = _next_pow2(n_in)
    buf: list[complex] = [complex(s) for s in samples]
    if n > n_in:
        buf.extend([0.0j] * (n - n_in))

    # Bit-reversal permutation
    j = 0
    for i in range(1, n):
        bit = n >> 1
        while j & bit:
            j ^= bit
            bit >>= 1
        j ^= bit
        if i < j:
            buf[i], buf[j] = buf[j], buf[i]

    sign = 1.0 if inverse else -1.0
    size = 2
    while size <= n:
        half = size // 2
        angle = sign * 2.0 * math.pi / size
        w_step = cmath.exp(1j * angle)
        for start in range(0, n, size):
            w = 1.0 + 0.0j
            for k in range(half):
                u = buf[start + k]
                v = buf[start + k + half] * w
                buf[start + k] = u + v
                buf[start + k + half] = u - v
                w *= w_step
        size <<= 1

    if inverse:
        inv_n = 1.0 / n
        buf = [val * inv_n for val in buf]
    return buf


def _ifft(samples: Sequence[complex]) -> list[complex]:
    """Compute IFFT using ``numpy.fft.ifft`` when installed, else pure-Python radix-2 FFT."""
    if not samples:
        return []
    n = _next_pow2(len(samples))
    padded: list[complex] = [complex(s) for s in samples]
    if n > len(padded):
        padded.extend([0.0j] * (n - len(padded)))

    np = _get_numpy()
    if np is not None:
        arr = np.fft.ifft(np.asarray(padded, dtype=np.complex128))
        return [complex(v) for v in arr.tolist()]
    return _fft_radix2(padded, inverse=True)


def _clean_complex_trace(
    freqs_hz: Sequence[float],
    values: Sequence[Any],
) -> tuple[list[float], list[complex]] | None:
    """Sort by frequency and deduplicate repeated points via linear complex averaging."""
    if len(freqs_hz) != len(values):
        return None
    pairs: list[tuple[float, complex]] = []
    for f_raw, v_raw in zip(freqs_hz, values, strict=True):
        f = _to_finite_float(f_raw)
        z = _to_complex(v_raw)
        if f is not None and z is not None:
            pairs.append((f, z))
    if len(pairs) < 2:
        return None
    pairs.sort(key=lambda item: item[0])

    xs: list[float] = []
    zs: list[complex] = []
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
        zs.append(acc / count)

    if len(xs) < 2 or xs[-1] <= xs[0]:
        return None
    return xs, zs


def _clean_db_trace(
    freqs_hz: Sequence[float],
    db_values: Sequence[Any],
) -> tuple[list[float], list[float]] | None:
    """Sort by frequency and deduplicate repeated points in linear power domain."""
    if len(freqs_hz) != len(db_values):
        return None
    pairs: list[tuple[float, float]] = []
    for f_raw, v_raw in zip(freqs_hz, db_values, strict=True):
        f = _to_finite_float(f_raw)
        db = _to_finite_float(v_raw)
        if f is not None and db is not None:
            pairs.append((f, db))
    if len(pairs) < 2:
        return None
    pairs.sort(key=lambda item: item[0])

    xs: list[float] = []
    dbs: list[float] = []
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
        dbs.append(10.0 * math.log10(max(mean_pwr, 1e-24)))

    if len(xs) < 2 or xs[-1] <= xs[0]:
        return None
    return xs, dbs


def _linear_interp_complex(
    xs: Sequence[float],
    zs: Sequence[complex],
    target_xs: Sequence[float],
) -> list[complex]:
    """Piecewise-linear complex interpolation on sorted ``xs``."""
    n = len(xs)
    out: list[complex] = []
    j = 0
    for tx in target_xs:
        if tx <= xs[0]:
            out.append(zs[0])
            continue
        if tx >= xs[-1]:
            out.append(zs[-1])
            continue
        while j < n - 2 and xs[j + 1] < tx:
            j += 1
        x0, x1 = xs[j], xs[j + 1]
        if x1 <= x0:
            out.append(zs[j + 1])
        else:
            t = (tx - x0) / (x1 - x0)
            out.append(zs[j] + t * (zs[j + 1] - zs[j]))
    return out


def _linear_interp_real(
    xs: Sequence[float],
    ys: Sequence[float],
    target_x: float,
) -> float | None:
    if not xs or target_x < xs[0] or target_x > xs[-1]:
        return None
    if target_x == xs[0]:
        return ys[0]
    if target_x == xs[-1]:
        return ys[-1]
    lo, hi = 0, len(xs) - 1
    while lo + 1 < hi:
        mid = (lo + hi) // 2
        if xs[mid] <= target_x:
            lo = mid
        else:
            hi = mid
    x0, x1 = xs[lo], xs[hi]
    if x1 <= x0:
        return ys[lo]
    t = (target_x - x0) / (x1 - x0)
    return ys[lo] + t * (ys[hi] - ys[lo])


def _find_dips(freqs_ghz: list[float], s11_db: list[float]) -> tuple[list[dict[str, float]], int]:
    """Return ``(dips_sorted_deepest_first, primary_idx)`` for an S11 magnitude curve."""
    n = len(s11_db)
    if n == 0:
        return [], -1

    # Detect interior local minima (including flat-bottom plateaus).
    interior: list[tuple[int, float]] = []
    i = 1
    while i < n - 1:
        y = s11_db[i]
        end = i
        while end + 1 < n - 1 and s11_db[end + 1] == y:
            end += 1
        if s11_db[i - 1] > y and s11_db[end + 1] > y:
            mid = (i + end) // 2
            left_max = max(s11_db[:mid])
            right_max = max(s11_db[mid + 1 :])
            prom = min(left_max, right_max) - y
            interior.append((mid, prom))
        i = end + 1

    if interior:
        significant = [idx for idx, prom in interior if prom >= 0.5]
        chosen = significant if significant else [min(interior, key=lambda item: s11_db[item[0]])[0]]
        chosen.sort(key=lambda idx: (s11_db[idx], freqs_ghz[idx]))
        dips = [
            {"f_ghz": round(freqs_ghz[idx], 6), "s11_db": round(s11_db[idx], 4)}
            for idx in chosen
        ]
        return dips, chosen[0]

    # Fallback: monotonic / edge-only minimum.
    g_idx = min(range(n), key=lambda k: s11_db[k])
    return [{"f_ghz": round(freqs_ghz[g_idx], 6), "s11_db": round(s11_db[g_idx], 4)}], g_idx


def _crossing_span(
    freqs_ghz: list[float],
    values_db: list[float],
    center_idx: int,
    threshold_db: float,
) -> tuple[float | None, float | None]:
    """Walk left and right from ``center_idx`` to find linear-interpolated crossings >= ``threshold_db``."""
    f_low: float | None = None
    for i in range(center_idx - 1, -1, -1):
        if values_db[i] >= threshold_db:
            y0, y1 = values_db[i], values_db[i + 1]
            f0, f1 = freqs_ghz[i], freqs_ghz[i + 1]
            if y0 == y1:
                f_low = f0
            else:
                t = (threshold_db - y0) / (y1 - y0)
                f_low = f0 + t * (f1 - f0)
            break

    f_high: float | None = None
    for j in range(center_idx + 1, len(values_db)):
        if values_db[j] >= threshold_db:
            y0, y1 = values_db[j - 1], values_db[j]
            f0, f1 = freqs_ghz[j - 1], freqs_ghz[j]
            if y0 == y1:
                f_high = f1
            else:
                t = (threshold_db - y0) / (y1 - y0)
                f_high = f0 + t * (f1 - f0)
            break

    return f_low, f_high


def _extract_resonance(
    freqs_hz: list[float],
    s11_db: list[float],
    warnings: list[str],
) -> dict[str, Any]:
    freqs_ghz = [f * 1e-9 for f in freqs_hz]
    dips, primary_idx = _find_dips(freqs_ghz, s11_db)
    if primary_idx < 0:
        return {
            "dips": [],
            "f_res_ghz": None,
            "s11_min_db": None,
            "bw_10db_ghz": None,
            "fbw_10db_pct": None,
            "q_loaded": None,
        }

    f_res_ghz = freqs_ghz[primary_idx]
    s11_min_db = s11_db[primary_idx]

    # Contiguous -10 dB bandwidth around the primary dip.
    bw_10db_ghz: float | None = None
    fbw_10db_pct: float | None = None
    if s11_min_db <= -10.0:
        f_low, f_high = _crossing_span(freqs_ghz, s11_db, primary_idx, -10.0)
        if f_low is None and f_high is None:
            # Wideband matched channel stays below -10 dB across the whole sweep:
            # never fabricate an enormous fractional bandwidth from sweep edges.
            warnings.append("bw_10db_unavailable_no_crossings_in_sweep")
        else:
            clipped = False
            if f_low is None:
                f_low = freqs_ghz[0]
                clipped = True
            if f_high is None:
                f_high = freqs_ghz[-1]
                clipped = True
            if f_high > f_low:
                bw_10db_ghz = round(f_high - f_low, 6)
                if f_res_ghz > 0.0:
                    fbw_10db_pct = round(100.0 * bw_10db_ghz / f_res_ghz, 4)
            if clipped:
                warnings.append("bw_10db_clipped_at_sweep_edge")

    # Loaded Q = f_res / df from -3 dB above dip return-loss width.
    # Never guess if dip is shallow (> -6 dB) or either crossing is outside sweep.
    q_loaded: float | None = None
    if s11_min_db <= -6.0:
        f_q_low, f_q_high = _crossing_span(freqs_ghz, s11_db, primary_idx, s11_min_db + 3.0)
        if f_q_low is not None and f_q_high is not None and f_q_high > f_q_low:
            q_loaded = round(f_res_ghz / (f_q_high - f_q_low), 4)
        else:
            warnings.append("q_loaded_unavailable_crossing_outside_sweep")
    else:
        warnings.append("q_loaded_unavailable_shallow_dip_gt_neg6db")

    return {
        "dips": dips,
        "f_res_ghz": round(f_res_ghz, 6),
        "s11_min_db": round(s11_min_db, 4),
        "bw_10db_ghz": bw_10db_ghz,
        "fbw_10db_pct": fbw_10db_pct,
        "q_loaded": q_loaded,
    }


def _downsample_pair(
    xs: list[float],
    ys: list[float],
    max_pts: int = _MAX_GD_POINTS,
) -> tuple[list[float], list[float]]:
    n = len(xs)
    if n <= max_pts:
        return xs, ys
    idxs = [round(i * (n - 1) / (max_pts - 1)) for i in range(max_pts)]
    return [xs[k] for k in idxs], [ys[k] for k in idxs]


def _extract_tdr(
    freqs_hz: list[float],
    s11_complex: list[complex],
    warnings: list[str],
) -> dict[str, Any]:
    """Compute IFFT TDR peak delays and unsigned approximate reflection ratios from complex S11."""
    n_pts = len(freqs_hz)
    bw_hz = freqs_hz[-1] - freqs_hz[0]
    if n_pts < 2 or bw_hz <= 0.0:
        return {"tdr_peaks": [], "tdr_res_ps": None}

    tdr_res_ps = 1e12 / (2.0 * bw_hz)
    if bw_hz < 1e9:
        warnings.append("tdr_narrow_bandwidth_lt_1ghz")
    if n_pts < 16:
        warnings.append("tdr_few_points_lt_16")

    # Uniformly resample complex S11 across [f0, f1].
    df_hz = bw_hz / (n_pts - 1)
    uniform_freqs = [freqs_hz[0] + k * df_hz for k in range(n_pts)]
    resampled = _linear_interp_complex(freqs_hz, s11_complex, uniform_freqs)

    # Apply Hann window renormalized by its coherent gain.
    if n_pts >= 4:
        win = [0.5 * (1.0 - math.cos(2.0 * math.pi * k / (n_pts - 1))) for k in range(n_pts)]
        coherent_gain = sum(win) / n_pts
    else:
        win = [1.0] * n_pts
        coherent_gain = 1.0

    if coherent_gain <= 1e-12:
        win = [1.0] * n_pts
        coherent_gain = 1.0

    windowed = [s * (w / coherent_gain) for s, w in zip(resampled, win, strict=True)]

    n_fft = max(128, _next_pow2(4 * n_pts))
    padded = windowed + [0.0j] * (n_fft - n_pts)
    impulse = _ifft(padded)
    # Compensate zero-padding scaling so a single tone S11 = Gamma * exp(-j*2*pi*f*tau)
    # yields peak magnitude |h| == |Gamma|.
    scale = n_fft / n_pts
    half_len = n_fft // 2 + 1
    mags = [abs(impulse[n]) * scale for n in range(half_len)]

    # Locate local maxima in [0, N_fft // 2].
    dt_ps = 1e12 / (n_fft * df_hz)
    candidates: list[tuple[int, float]] = []
    if half_len >= 2 and mags[0] >= mags[1] and mags[0] >= 1e-3:
        candidates.append((0, mags[0]))
    for n in range(1, half_len - 1):
        m = mags[n]
        if m >= 1e-3 and m >= mags[n - 1] and m >= mags[n + 1] and (m > mags[n - 1] or m > mags[n + 1]):
            candidates.append((n, m))

    candidates.sort(key=lambda item: (-item[1], item[0]))

    # Enforce minimum separation so Hann mainlobe shoulders aren't double-counted.
    min_sep = max(3, int(round(1.5 * n_fft / max(n_pts, 1))))
    selected: list[dict[str, Any]] = []
    selected_bins: list[int] = []
    for bin_idx, mag in candidates:
        if any(abs(bin_idx - prev) < min_sep for prev in selected_bins):
            continue
        selected_bins.append(bin_idx)
        # 3-point parabolic sub-bin refinement for interior peaks.
        frac = 0.0
        if 0 < bin_idx < half_len - 1:
            y_l, y_c, y_r = mags[bin_idx - 1], mags[bin_idx], mags[bin_idx + 1]
            denom = y_l - 2.0 * y_c + y_r
            if abs(denom) > 1e-12:
                frac = max(-0.5, min(0.5, 0.5 * (y_l - y_r) / denom))
        delay_ps = max(0.0, (bin_idx + frac) * dt_ps)
        approx_z = (1.0 + mag) / max(1.0 - mag, 1e-6)
        selected.append(
            {
                "delay_ps": round(delay_ps, 3),
                "amplitude": round(mag, 6),
                "approx_z_ratio": round(approx_z, 4),
                "approx_z_note": "unsigned approximate reflection magnitude proxy, not signed polarity",
            }
        )
        if len(selected) >= 3:
            break

    return {
        "tdr_peaks": selected,
        "tdr_res_ps": round(tdr_res_ps, 4),
    }


def _extract_transmission_and_gd(
    s21_complex: tuple[list[float], list[complex]] | None,
    s21_db_only: tuple[list[float], list[float]] | None,
    band_ghz: tuple[float, float] | None,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "s21_min_db": None,
        "s21_median_db": None,
        "s21_ripple_db": None,
        "gd_mean_ns": None,
        "gd_ripple_ns": None,
        "gd_freqs_ghz": [],
        "gd_ns": [],
    }
    if s21_complex is not None:
        xs_hz, zs = s21_complex
        dbs = [_complex_to_db(z) for z in zs]
        raw_phase = [math.atan2(z.imag, z.real) for z in zs]
        # Unwrap across the ENTIRE sorted sweep before slicing to target band.
        unwrapped = _unwrap_phase(raw_phase)

        xs_ghz = [f * 1e-9 for f in xs_hz]
        if band_ghz is not None:
            band_dbs = [db for f, db in zip(xs_ghz, dbs, strict=True) if band_ghz[0] <= f <= band_ghz[1]]
        else:
            band_dbs = dbs
        if band_dbs:
            result["s21_min_db"] = round(min(band_dbs), 4)
            result["s21_median_db"] = round(float(statistics.median(band_dbs)), 4)
            result["s21_ripple_db"] = round(max(band_dbs) - min(band_dbs), 4)

        # Midpoint finite-difference group delay on unwrapped phase: tau_g = -(1/(2*pi)) * dphi/df.
        gd_f_all: list[float] = []
        gd_ns_all: list[float] = []
        two_pi = 2.0 * math.pi
        for i in range(len(xs_hz) - 1):
            df_hz = xs_hz[i + 1] - xs_hz[i]
            if df_hz <= 0.0:
                continue
            dphi = unwrapped[i + 1] - unwrapped[i]
            tau_ns = -(dphi / (two_pi * df_hz)) * 1e9
            if math.isfinite(tau_ns):
                gd_f_all.append(0.5 * (xs_ghz[i] + xs_ghz[i + 1]))
                gd_ns_all.append(tau_ns)

        if band_ghz is not None:
            filtered = [
                (f, g)
                for f, g in zip(gd_f_all, gd_ns_all, strict=True)
                if band_ghz[0] <= f <= band_ghz[1]
            ]
            if filtered:
                gd_f_band = [f for f, _ in filtered]
                gd_ns_band = [g for _, g in filtered]
            else:
                gd_f_band, gd_ns_band = [], []
        else:
            gd_f_band, gd_ns_band = gd_f_all, gd_ns_all

        if gd_ns_band:
            result["gd_mean_ns"] = round(sum(gd_ns_band) / len(gd_ns_band), 6)
            result["gd_ripple_ns"] = round(max(gd_ns_band) - min(gd_ns_band), 6)
            ds_f, ds_g = _downsample_pair(gd_f_band, gd_ns_band, _MAX_GD_POINTS)
            result["gd_freqs_ghz"] = [round(v, 6) for v in ds_f]
            result["gd_ns"] = [round(v, 6) for v in ds_g]
        return result

    if s21_db_only is not None:
        xs_hz, dbs = s21_db_only
        xs_ghz = [f * 1e-9 for f in xs_hz]
        if band_ghz is not None:
            band_dbs = [db for f, db in zip(xs_ghz, dbs, strict=True) if band_ghz[0] <= f <= band_ghz[1]]
        else:
            band_dbs = dbs
        if band_dbs:
            result["s21_min_db"] = round(min(band_dbs), 4)
            result["s21_median_db"] = round(float(statistics.median(band_dbs)), 4)
            result["s21_ripple_db"] = round(max(band_dbs) - min(band_dbs), 4)
    return result


def parse_port_map(spec: str) -> tuple[int, int, int, int]:
    """Parse a 4-port coupler mapping ``in,thru,cpl,iso`` (e.g. ``'1,2,3,4'``)."""
    parts = [p for p in re.split(r"[\s,:;/]+", str(spec).strip()) if p]
    if len(parts) != 4:
        raise ValueError(f"port-map must have exactly 4 distinct positive integers (in,thru,cpl,iso), got {spec!r}")
    try:
        vals = [int(p) for p in parts]
    except ValueError as exc:
        raise ValueError(f"port-map entries must be integers, got {spec!r}") from exc
    if any(v < 1 for v in vals) or len(set(vals)) != 4:
        raise ValueError(f"port-map must contain 4 distinct positive port indices, got {spec!r}")
    return (vals[0], vals[1], vals[2], vals[3])


def _s_key(i: int, j: int) -> str:
    return f"s{i}{j}" if (i < 10 and j < 10) else f"s{i}_{j}"


def _extract_multiport(
    complex_traces: dict[str, tuple[list[float], list[complex]]],
    db_traces: dict[str, tuple[list[float], list[float]]],
    band_ghz: tuple[float, float] | None,
    *,
    n_ports: int | None = None,
    port_map: tuple[int, int, int, int] | None = None,
) -> dict[str, Any]:
    if port_map is not None:
        p_in, p_thru, p_cpl, p_iso = port_map
        thru_key = _s_key(p_thru, p_in)
        cpl_key = _s_key(p_cpl, p_in)
        iso_keys: tuple[str, str] = (_s_key(p_iso, p_in), _s_key(p_in, p_iso))
    else:
        thru_key, cpl_key = "s21", "s31"
        has_41_14 = any(k in complex_traces or k in db_traces for k in ("s41", "s14"))
        if n_ports is not None and n_ports >= 4 and has_41_14:
            iso_keys = ("s41", "s14")
        else:
            iso_keys = ("s32", "s23")

    result: dict[str, Any] = {
        "amp_imbalance_db": None,
        "phase_diff_deg": None,
        "phase_nominal_deg": None,
        "phase_imbalance_deg": None,
        "isolation_min_db": None,
        "isolation_port_pair": None,
        "isolation_note": f"worst (highest dB) isolation coupling max({'_db/'.join(iso_keys)}_db) across active band",
    }
    if port_map is not None:
        result["port_map"] = list(port_map)

    # Amplitude and phase balance between thru and coupled ports.
    if thru_key in complex_traces and cpl_key in complex_traces:
        x21, z21 = complex_traces[thru_key]
        x31, z31 = complex_traces[cpl_key]
        ov_lo = max(x21[0], x31[0])
        ov_hi = min(x21[-1], x31[-1])
        if band_ghz is not None:
            ov_lo = max(ov_lo, band_ghz[0] * 1e9)
            ov_hi = min(ov_hi, band_ghz[1] * 1e9)
        if ov_hi >= ov_lo:
            eval_freqs = sorted({f for f in x21 if ov_lo <= f <= ov_hi} | {f for f in x31 if ov_lo <= f <= ov_hi})
            if eval_freqs:
                e21 = _linear_interp_complex(x21, z21, eval_freqs)
                e31 = _linear_interp_complex(x31, z31, eval_freqs)
                amp_diffs = [abs(_complex_to_db(a) - _complex_to_db(b)) for a, b in zip(e21, e31, strict=True)]
                result["amp_imbalance_db"] = round(max(amp_diffs), 4)

                # Circular mean of angle(thru) - angle(cpl).
                phase_diffs_rad = [
                    math.atan2(a.imag, a.real) - math.atan2(b.imag, b.real)
                    for a, b in zip(e21, e31, strict=True)
                ]
                mean_sin = sum(math.sin(d) for d in phase_diffs_rad) / len(phase_diffs_rad)
                mean_cos = sum(math.cos(d) for d in phase_diffs_rad) / len(phase_diffs_rad)
                if math.hypot(mean_sin, mean_cos) >= 1e-6:
                    mean_deg = _wrap_deg(math.degrees(math.atan2(mean_sin, mean_cos)))
                    nominal = min(_NOMINAL_PHASE_DEGS, key=lambda nom: _circular_dist_deg(mean_deg, nom))
                    devs = [
                        _circular_dist_deg(math.degrees(d), nominal)
                        for d in phase_diffs_rad
                    ]
                    result["phase_diff_deg"] = round(mean_deg, 4)
                    result["phase_nominal_deg"] = nominal
                    result["phase_imbalance_deg"] = round(max(devs), 4)
    elif (thru_key in complex_traces or thru_key in db_traces) and (cpl_key in complex_traces or cpl_key in db_traces):
        if thru_key in complex_traces:
            x21, z21 = complex_traces[thru_key]
            d21 = [_complex_to_db(z) for z in z21]
        else:
            x21, d21 = db_traces[thru_key]
        if cpl_key in complex_traces:
            x31, z31 = complex_traces[cpl_key]
            d31 = [_complex_to_db(z) for z in z31]
        else:
            x31, d31 = db_traces[cpl_key]
        ov_lo = max(x21[0], x31[0])
        ov_hi = min(x21[-1], x31[-1])
        if band_ghz is not None:
            ov_lo = max(ov_lo, band_ghz[0] * 1e9)
            ov_hi = min(ov_hi, band_ghz[1] * 1e9)
        if ov_hi >= ov_lo:
            eval_freqs = sorted({f for f in x21 if ov_lo <= f <= ov_hi} | {f for f in x31 if ov_lo <= f <= ov_hi})
            diffs: list[float] = []
            for f in eval_freqs:
                v21 = _linear_interp_real(x21, d21, f)
                v31 = _linear_interp_real(x31, d31, f)
                if v21 is not None and v31 is not None:
                    diffs.append(abs(v21 - v31))
            if diffs:
                result["amp_imbalance_db"] = round(max(diffs), 4)

    # Worst isolation coupling across active band.
    iso_vals: list[float] = []
    used_iso_keys: list[str] = []
    for iso_key in iso_keys:
        if iso_key in complex_traces:
            xs_hz, zs = complex_traces[iso_key]
            xs_ghz = [f * 1e-9 for f in xs_hz]
            dbs = [_complex_to_db(z) for z in zs]
        elif iso_key in db_traces:
            xs_hz, dbs = db_traces[iso_key]
            xs_ghz = [f * 1e-9 for f in xs_hz]
        else:
            continue
        if band_ghz is not None:
            sel = [db for f, db in zip(xs_ghz, dbs, strict=True) if band_ghz[0] <= f <= band_ghz[1]]
        else:
            sel = dbs
        if sel:
            used_iso_keys.append(iso_key)
            iso_vals.extend(sel)
    if iso_vals:
        result["isolation_min_db"] = round(max(iso_vals), 4)
        result["isolation_port_pair"] = "/".join(used_iso_keys)

    return result


def extract_waveform_features(
    freqs_hz: Sequence[float],
    s_params_complex: Mapping[str, Sequence[Any]],
    *,
    s_params_db: Mapping[str, Sequence[Any]] | None = None,
    n_ports: int | None = None,
    target_band_ghz: Sequence[float] | None = None,
    port_map: tuple[int, int, int, int] | None = None,
) -> dict[str, Any]:
    """Extract physics-aware RF waveform features from complex (and optional dB-only) S-parameters.

    Parameters
    ----------
    freqs_hz:
        Sweep frequencies in Hz. Unsorted arrays are sorted cleanly.
    s_params_complex:
        Mapping of port-pair keys (e.g. ``"s11"``, ``"s21"``, ``"s31"``, ``"s32"``,
        case-insensitive) to sequences of ``(re, im)`` pairs or Python ``complex`` values.
    s_params_db:
        Optional mapping of magnitude-only dB traces (used for CSV files without phase).
        Phase-dependent outputs (group delay, phase imbalance, TDR) are never fabricated
        from magnitude-only traces.
    n_ports:
        Optional port count override; inferred from keys if omitted.
    target_band_ghz:
        Optional ``(f_lo_ghz, f_hi_ghz)`` active band for transmission, group delay,
        and multi-port metrics.
    """
    warnings: list[str] = []
    freqs_list = list(freqs_hz)

    band_ghz: tuple[float, float] | None = None
    if target_band_ghz is not None and len(target_band_ghz) == 2:
        b0 = _to_finite_float(target_band_ghz[0])
        b1 = _to_finite_float(target_band_ghz[1])
        if b0 is not None and b1 is not None and b1 >= b0:
            band_ghz = (b0, b1)

    complex_traces: dict[str, tuple[list[float], list[complex]]] = {}
    inferred_ports = 0
    for raw_key, raw_vals in (s_params_complex or {}).items():
        key = _normalize_port_key(raw_key)
        cleaned = _clean_complex_trace(freqs_list, list(raw_vals))
        if cleaned is not None:
            complex_traces[key] = cleaned
            pp = _port_pair_from_key(key)
            if pp is not None:
                inferred_ports = max(inferred_ports, pp[0], pp[1])

    db_traces: dict[str, tuple[list[float], list[float]]] = {}
    for raw_key, raw_vals in (s_params_db or {}).items():
        key = _normalize_port_key(raw_key)
        if key in complex_traces:
            continue
        cleaned_db = _clean_db_trace(freqs_list, list(raw_vals))
        if cleaned_db is not None:
            db_traces[key] = cleaned_db
            pp = _port_pair_from_key(key)
            if pp is not None:
                inferred_ports = max(inferred_ports, pp[0], pp[1])

    resolved_ports = int(n_ports) if (n_ports is not None and int(n_ports) >= 1) else (inferred_ports or None)

    # 1. Resonance & Bandwidth on S11
    if "s11" in complex_traces:
        s11_freqs, s11_c = complex_traces["s11"]
        s11_db = [_complex_to_db(z) for z in s11_c]
        res = _extract_resonance(s11_freqs, s11_db, warnings)
        tdr = _extract_tdr(s11_freqs, s11_c, warnings)
    elif "s11" in db_traces:
        s11_freqs, s11_db = db_traces["s11"]
        res = _extract_resonance(s11_freqs, s11_db, warnings)
        tdr = {"tdr_peaks": [], "tdr_res_ps": None}
        warnings.append("tdr_unavailable_no_s11_phase")
    else:
        res = {
            "dips": [],
            "f_res_ghz": None,
            "s11_min_db": None,
            "bw_10db_ghz": None,
            "fbw_10db_pct": None,
            "q_loaded": None,
        }
        tdr = {"tdr_peaks": [], "tdr_res_ps": None}

    # 2. Transmission & Group Delay on S21 (or reciprocal S12 fallback if S21 absent)
    s21_c = complex_traces.get("s21") or complex_traces.get("s12")
    s21_d = db_traces.get("s21") or db_traces.get("s12")
    tx = _extract_transmission_and_gd(s21_c, s21_d, band_ghz)

    # 3. Multi-Port Symmetry & Isolation
    mp = _extract_multiport(complex_traces, db_traces, band_ghz, n_ports=resolved_ports, port_map=port_map)

    feats: dict[str, Any] = {
        "derived": True,
        "not_a_solver_result": True,
        "derived_method": DERIVED_METHOD,
        "n_ports": resolved_ports,
        "ports_present": sorted(set(complex_traces) | set(db_traces)),
        "target_band_ghz": list(band_ghz) if band_ghz is not None else None,
        **res,
        **tx,
        **mp,
        **tdr,
        "warnings": warnings,
    }
    return _sanitize_json(feats)


def _load_multiport_citi_or_mdif(file_path: Path) -> dict[str, Any]:
    """Load complex S-parameters from CITIfile (.cti/.cit/.cta/.cft) or MDIF (.mdf)."""
    from .connectors.sparam_file import (
        _iter_citi_points,
        _iter_mdif_points,
        _parse_citifile,
        _parse_mdif,
    )
    from .textutil import decode_touchstone_bytes

    raw = file_path.read_bytes()[:_MAX_BYTES]
    text = decode_touchstone_bytes(raw)
    ext = file_path.suffix.lower().lstrip(".")
    if ext == "mdf":
        parsed = _parse_mdif(text, max_rows=100_000)
        if parsed is None:
            raise ValueError(f"cannot parse MDIF file: {file_path.name}")
        pt_iter, meta = _iter_mdif_points(parsed)
    else:
        parsed = _parse_citifile(text)
        if parsed is None:
            raise ValueError(f"cannot parse CITIfile: {file_path.name}")
        pt_iter, meta = _iter_citi_points(parsed)
    if not meta.get("aligned", meta.get("found", False)):
        raise ValueError(str(meta.get("error") or f"cannot extract points from {file_path.name}"))
    data_fmt = str(meta.get("format") or "RI").upper()
    freqs_hz: list[float] = []
    s_complex: dict[str, list[complex]] = {}
    for freq_hz, names, pairs in pt_iter:
        if not math.isfinite(freq_hz) or freq_hz < 0.0:
            continue
        freqs_hz.append(freq_hz)
        for name, pair in zip(names, pairs, strict=False):
            key = name.lower()
            s_complex.setdefault(key, []).append(_pair_to_complex(pair[0], pair[1], data_fmt))
    if not freqs_hz or not s_complex:
        raise ValueError(f"no S-parameter points extracted from {file_path.name}")
    # Infer port count from parameter names (e.g. s11, s21 -> 2 ports).
    n_ports = 1
    for key in s_complex:
        if key.startswith("s"):
            digits = [ch for ch in key[1:] if ch.isdigit()]
            if digits:
                n_ports = max(n_ports, max(int(d) for d in digits))
    return {
        "freqs_hz": freqs_hz,
        "s_params_complex": s_complex,
        "s_params_db": {},
        "n_ports": n_ports,
        "format": data_fmt,
    }


def load_multiport_curves(path: str | Path) -> dict[str, Any]:
    """Load all complex port-pair traces from Touchstone, S-parameter CSV, CITIfile, or MDIF."""
    file_path = Path(path)
    if not file_path.is_file():
        raise ValueError(f"curve file not found: {file_path}")
    ext = file_path.suffix.lower()
    if ext == ".csv":
        return _load_multiport_csv(file_path)
    if ext in (".cti", ".cit", ".cta", ".cft", ".mdf"):
        return _load_multiport_citi_or_mdif(file_path)
    return _load_multiport_touchstone(file_path)


def _load_multiport_touchstone(file_path: Path) -> dict[str, Any]:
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
    channels: dict[str, list[tuple[float, float] | None]] = {}
    for freq_hz, names, pairs in point_iter:
        if not math.isfinite(freq_hz):
            continue
        row_idx = len(freqs_hz)
        freqs_hz.append(float(freq_hz))
        for raw_name, pair in zip(names, pairs, strict=True):
            key = _normalize_port_key(raw_name)
            if key not in channels:
                channels[key] = [None] * row_idx
            z = _pair_to_complex(pair[0], pair[1], data_format)
            channels[key].append((z.real, z.imag) if z is not None else None)
        for _key, buf in channels.items():
            if len(buf) < row_idx + 1:
                buf.append(None)

    if len(freqs_hz) < 2 or not channels:
        raise ValueError(f"insufficient S-parameter points in {file_path.name}")

    return {
        "n_ports": n_ports,
        "freqs_hz": freqs_hz,
        "s_params_complex": channels,
        "s_params_db": {},
    }


def _load_multiport_csv(file_path: Path) -> dict[str, Any]:
    from .readers.sparams_csv import _open_vna_text
    from .waveforms import _classify_csv_port_col, _detect_csv_freq_col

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
            pairs_seen: set[tuple[int, int]] = set()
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
                pairs_seen.add((i, j))

            if not pairs_seen:
                raise ValueError(f"no S-parameter columns found in {file_path.name}")

            complex_keys: dict[str, dict[str, Any]] = {}
            db_only_keys: dict[str, dict[str, Any]] = {}
            for pair in sorted(pairs_seen):
                i, j = pair
                key = f"s{i}{j}" if (i < 10 and j < 10) else f"s{i}_{j}"
                has_ri = pair in cols_by_kind["re"] and pair in cols_by_kind["im"]
                db_col = cols_by_kind["db"].get(pair)
                mag_col = cols_by_kind["mag"].get(pair)
                ad_col = cols_by_kind["ang_deg"].get(pair)
                ar_col = cols_by_kind["ang_rad"].get(pair)
                src = {
                    "re": cols_by_kind["re"].get(pair),
                    "im": cols_by_kind["im"].get(pair),
                    "db": db_col,
                    "mag": mag_col,
                    "ang_deg": ad_col,
                    "ang_rad": ar_col,
                }
                if has_ri or ((db_col is not None or mag_col is not None) and (ad_col is not None or ar_col is not None)):
                    complex_keys[key] = src
                elif db_col is not None or mag_col is not None:
                    db_only_keys[key] = src

            raw_freqs: list[float] = []
            s_complex: dict[str, list[tuple[float, float] | None]] = {k: [] for k in complex_keys}
            s_db: dict[str, list[float | None]] = {k: [] for k in db_only_keys}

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
                fv = _to_finite_float(cells[freq_idx])
                if fv is None:
                    continue
                rows_parsed += 1
                raw_freqs.append(fv)

                for key, src in complex_keys.items():
                    z: complex | None = None
                    if src["re"] is not None and src["im"] is not None:
                        if len(cells) > max(src["re"], src["im"]):
                            rv = _to_finite_float(cells[src["re"]])
                            iv = _to_finite_float(cells[src["im"]])
                            if rv is not None and iv is not None:
                                z = complex(rv, iv)
                    elif src["db"] is not None and len(cells) > src["db"]:
                        dv = _to_finite_float(cells[src["db"]])
                        if dv is not None:
                            ang_rad = None
                            if src["ang_deg"] is not None and len(cells) > src["ang_deg"]:
                                av = _to_finite_float(cells[src["ang_deg"]])
                                if av is not None:
                                    ang_rad = math.radians(av)
                            elif src["ang_rad"] is not None and len(cells) > src["ang_rad"]:
                                ang_rad = _to_finite_float(cells[src["ang_rad"]])
                            if ang_rad is not None:
                                mag = 10.0 ** (dv / 20.0)
                                if math.isfinite(mag):
                                    z = complex(mag * math.cos(ang_rad), mag * math.sin(ang_rad))
                    elif src["mag"] is not None and len(cells) > src["mag"]:
                        mv = _to_finite_float(cells[src["mag"]])
                        if mv is not None and mv >= 0.0:
                            ang_rad = None
                            if src["ang_deg"] is not None and len(cells) > src["ang_deg"]:
                                av = _to_finite_float(cells[src["ang_deg"]])
                                if av is not None:
                                    ang_rad = math.radians(av)
                            elif src["ang_rad"] is not None and len(cells) > src["ang_rad"]:
                                ang_rad = _to_finite_float(cells[src["ang_rad"]])
                            if ang_rad is not None:
                                z = complex(mv * math.cos(ang_rad), mv * math.sin(ang_rad))
                    s_complex[key].append((z.real, z.imag) if z is not None else None)

                for key, src in db_only_keys.items():
                    db_val: float | None = None
                    if src["db"] is not None and len(cells) > src["db"]:
                        db_val = _to_finite_float(cells[src["db"]])
                    elif src["mag"] is not None and len(cells) > src["mag"]:
                        mv = _to_finite_float(cells[src["mag"]])
                        if mv is not None and mv >= 0.0:
                            db_val = 20.0 * math.log10(max(mv, _DB_FLOOR))
                    s_db[key].append(db_val)
    except OSError as exc:
        raise ValueError(f"cannot read CSV file {file_path.name}: {exc}") from exc

    if len(raw_freqs) < 2:
        raise ValueError(f"insufficient S-parameter rows in {file_path.name}")

    if freq_scale_opt is None:
        max_f = max(abs(f) for f in raw_freqs)
        if max_f >= 1e6:
            freq_scale = 1.0
        elif max_f >= 1e3:
            freq_scale = 1e6
        else:
            freq_scale = 1e9
    else:
        freq_scale = freq_scale_opt

    return {
        "n_ports": max_port,
        "freqs_hz": [f * freq_scale for f in raw_freqs],
        "s_params_complex": s_complex,
        "s_params_db": s_db,
    }


def upsert_waveform_features(store: Store, asset_id: str, feats: dict[str, Any]) -> None:
    """Persist derived waveform features into Schema v9 table ``waveform_features``."""
    clean = _sanitize_json(feats)
    tdr_peaks = clean.get("tdr_peaks") if isinstance(clean.get("tdr_peaks"), list) else []
    tdr_peaks_json = json.dumps(tdr_peaks, ensure_ascii=False, allow_nan=False)
    features_json = json.dumps(clean, ensure_ascii=False, allow_nan=False)

    store.conn.execute(
        "INSERT INTO waveform_features "
        "(asset_id, f_res_ghz, s11_min_db, fbw_10db_pct, q_loaded, "
        "s21_min_db, s21_ripple_db, gd_mean_ns, gd_ripple_ns, "
        "amp_imbalance_db, phase_diff_deg, phase_imbalance_deg, isolation_min_db, "
        "tdr_peaks_json, tdr_res_ps, features_json, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(asset_id) DO UPDATE SET "
        "f_res_ghz = excluded.f_res_ghz, "
        "s11_min_db = excluded.s11_min_db, "
        "fbw_10db_pct = excluded.fbw_10db_pct, "
        "q_loaded = excluded.q_loaded, "
        "s21_min_db = excluded.s21_min_db, "
        "s21_ripple_db = excluded.s21_ripple_db, "
        "gd_mean_ns = excluded.gd_mean_ns, "
        "gd_ripple_ns = excluded.gd_ripple_ns, "
        "amp_imbalance_db = excluded.amp_imbalance_db, "
        "phase_diff_deg = excluded.phase_diff_deg, "
        "phase_imbalance_deg = excluded.phase_imbalance_deg, "
        "isolation_min_db = excluded.isolation_min_db, "
        "tdr_peaks_json = excluded.tdr_peaks_json, "
        "tdr_res_ps = excluded.tdr_res_ps, "
        "features_json = excluded.features_json, "
        "updated_at = excluded.updated_at",
        (
            str(asset_id),
            _to_finite_float(clean.get("f_res_ghz")),
            _to_finite_float(clean.get("s11_min_db")),
            _to_finite_float(clean.get("fbw_10db_pct")),
            _to_finite_float(clean.get("q_loaded")),
            _to_finite_float(clean.get("s21_min_db")),
            _to_finite_float(clean.get("s21_ripple_db")),
            _to_finite_float(clean.get("gd_mean_ns")),
            _to_finite_float(clean.get("gd_ripple_ns")),
            _to_finite_float(clean.get("amp_imbalance_db")),
            _to_finite_float(clean.get("phase_diff_deg")),
            _to_finite_float(clean.get("phase_imbalance_deg")),
            _to_finite_float(clean.get("isolation_min_db")),
            tdr_peaks_json,
            _to_finite_float(clean.get("tdr_res_ps")),
            features_json,
            utcnow(),
        ),
    )


def get_waveform_features(store: Store, asset_id: str) -> dict[str, Any] | None:
    """Fetch a stored ``waveform_features`` row by ``asset_id``."""
    row = store.conn.execute(
        "SELECT asset_id, f_res_ghz, s11_min_db, fbw_10db_pct, q_loaded, "
        "s21_min_db, s21_ripple_db, gd_mean_ns, gd_ripple_ns, "
        "amp_imbalance_db, phase_diff_deg, phase_imbalance_deg, isolation_min_db, "
        "tdr_peaks_json, tdr_res_ps, features_json, updated_at "
        "FROM waveform_features WHERE asset_id = ?",
        (str(asset_id),),
    ).fetchone()
    if row is None:
        return None
    try:
        tdr_peaks = json.loads(row["tdr_peaks_json"] or "[]")
    except (TypeError, ValueError):
        tdr_peaks = []
    try:
        features = json.loads(row["features_json"] or "{}")
    except (TypeError, ValueError):
        features = {}
    return {
        "asset_id": str(row["asset_id"]),
        "f_res_ghz": row["f_res_ghz"],
        "s11_min_db": row["s11_min_db"],
        "fbw_10db_pct": row["fbw_10db_pct"],
        "q_loaded": row["q_loaded"],
        "s21_min_db": row["s21_min_db"],
        "s21_ripple_db": row["s21_ripple_db"],
        "gd_mean_ns": row["gd_mean_ns"],
        "gd_ripple_ns": row["gd_ripple_ns"],
        "amp_imbalance_db": row["amp_imbalance_db"],
        "phase_diff_deg": row["phase_diff_deg"],
        "phase_imbalance_deg": row["phase_imbalance_deg"],
        "isolation_min_db": row["isolation_min_db"],
        "tdr_peaks": tdr_peaks,
        "tdr_res_ps": row["tdr_res_ps"],
        "features": features,
        "updated_at": row["updated_at"],
        "derived": True,
        "not_a_solver_result": True,
    }


def search_by_features(
    store: Store,
    *,
    f_res_min_ghz: float | None = None,
    f_res_max_ghz: float | None = None,
    fbw_min_pct: float | None = None,
    q_min: float | None = None,
    q_max: float | None = None,
    amp_imbalance_max_db: float | None = None,
    phase_imbalance_max_deg: float | None = None,
    phase_diff_target_deg: float | None = None,
    phase_diff_tol_deg: float = 15.0,
    isolation_max_db: float | None = None,
    gd_ripple_max_ns: float | None = None,
    tdr_peak_min_ps: float | None = None,
    tdr_peak_max_ps: float | None = None,
    n_ports: int | None = None,
    exclude_nda: bool = True,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Query ``waveform_features`` joined with ``assets`` and ``waveform_signatures``."""
    if limit <= 0:
        return []

    clauses: list[str] = []
    params: list[Any] = []

    def _add_bound(col: str, op: str, val: float | None) -> None:
        num = _to_finite_float(val)
        if num is not None:
            clauses.append(f"wf.{col} {op} ?")
            params.append(num)

    _add_bound("f_res_ghz", ">=", f_res_min_ghz)
    _add_bound("f_res_ghz", "<=", f_res_max_ghz)
    _add_bound("fbw_10db_pct", ">=", fbw_min_pct)
    _add_bound("q_loaded", ">=", q_min)
    _add_bound("q_loaded", "<=", q_max)
    _add_bound("amp_imbalance_db", "<=", amp_imbalance_max_db)
    _add_bound("phase_imbalance_deg", "<=", phase_imbalance_max_deg)
    _add_bound("isolation_min_db", "<=", isolation_max_db)
    _add_bound("gd_ripple_ns", "<=", gd_ripple_max_ns)
    if n_ports is not None:
        clauses.append("ws.n_ports = ?")
        params.append(int(n_ports))

    ph_target = _to_finite_float(phase_diff_target_deg)
    ph_tol = max(0.0, float(_to_finite_float(phase_diff_tol_deg) or 15.0))
    if ph_target is not None:
        clauses.append("wf.phase_diff_deg IS NOT NULL")

    tdr_lo = _to_finite_float(tdr_peak_min_ps)
    tdr_hi = _to_finite_float(tdr_peak_max_ps)
    if tdr_lo is not None or tdr_hi is not None:
        clauses.append("wf.tdr_peaks_json != '[]'")

    where_sql = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = (
        "SELECT wf.asset_id, wf.f_res_ghz, wf.s11_min_db, wf.fbw_10db_pct, wf.q_loaded, "
        "wf.s21_min_db, wf.s21_ripple_db, wf.gd_mean_ns, wf.gd_ripple_ns, "
        "wf.amp_imbalance_db, wf.phase_diff_deg, wf.phase_imbalance_deg, wf.isolation_min_db, "
        "wf.tdr_peaks_json, wf.tdr_res_ps, wf.updated_at, "
        "a.title, a.kind AS asset_kind, "
        "ws.n_ports, ws.f_min_ghz, ws.f_max_ghz "
        "FROM waveform_features wf "
        "LEFT JOIN assets a ON a.asset_id = wf.asset_id "
        "LEFT JOIN waveform_signatures ws ON ws.asset_id = wf.asset_id"
        f"{where_sql} "
        "ORDER BY (wf.s11_min_db IS NULL), wf.s11_min_db ASC, wf.asset_id ASC"
    )
    rows = store.conn.execute(sql, params).fetchall()
    nda_blocked: set[str] = set()
    if exclude_nda:
        from .nda import nda_asset_ids

        nda_blocked = nda_asset_ids(store)

    results: list[dict[str, Any]] = []
    for row in rows:
        if exclude_nda and str(row["asset_id"]) in nda_blocked:
            continue
        if ph_target is not None:
            ph_val = _to_finite_float(row["phase_diff_deg"])
            if ph_val is None or _circular_dist_deg(ph_val, ph_target) > ph_tol:
                continue
        try:
            tdr_peaks = json.loads(row["tdr_peaks_json"] or "[]")
        except (TypeError, ValueError):
            tdr_peaks = []
        if tdr_lo is not None or tdr_hi is not None:
            if not isinstance(tdr_peaks, list) or not tdr_peaks:
                continue
            hit_peak = False
            for pk in tdr_peaks:
                if not isinstance(pk, dict):
                    continue
                d_ps = _to_finite_float(pk.get("delay_ps"))
                if d_ps is None:
                    continue
                if tdr_lo is not None and d_ps < tdr_lo:
                    continue
                if tdr_hi is not None and d_ps > tdr_hi:
                    continue
                hit_peak = True
                break
            if not hit_peak:
                continue

        results.append(
            {
                "asset_id": str(row["asset_id"]),
                "title": row["title"],
                "kind": row["asset_kind"],
                "n_ports": row["n_ports"],
                "f_min_ghz": row["f_min_ghz"],
                "f_max_ghz": row["f_max_ghz"],
                "f_res_ghz": row["f_res_ghz"],
                "s11_min_db": row["s11_min_db"],
                "fbw_10db_pct": row["fbw_10db_pct"],
                "q_loaded": row["q_loaded"],
                "s21_min_db": row["s21_min_db"],
                "s21_ripple_db": row["s21_ripple_db"],
                "gd_mean_ns": row["gd_mean_ns"],
                "gd_ripple_ns": row["gd_ripple_ns"],
                "amp_imbalance_db": row["amp_imbalance_db"],
                "phase_diff_deg": row["phase_diff_deg"],
                "phase_imbalance_deg": row["phase_imbalance_deg"],
                "isolation_min_db": row["isolation_min_db"],
                "tdr_peaks": tdr_peaks,
                "tdr_res_ps": row["tdr_res_ps"],
                "updated_at": row["updated_at"],
                "derived": True,
                "not_a_solver_result": True,
            }
        )
        if len(results) >= int(limit):
            break

    return results
