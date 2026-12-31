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
_INPUT_NAME_RE = re.compile(
    r"(?:^|[^a-z0-9])(p0|in|input|sum|com|common|port_in)(?:$|[^a-z0-9])",
    re.IGNORECASE,
)
_ISO_NAME_RE = re.compile(
    r"(?:^|[^a-z0-9])(iso|isol|isolated|isolation|term|terminated|termination)(?:$|[^a-z0-9])",
    re.IGNORECASE,
)
_EXACT_INPUT_NAMES = frozenset({"p0", "in", "input", "sum", "com", "port_in"})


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


def _crossing_span_below(
    freqs_ghz: list[float],
    values_db: list[float],
    center_idx: int,
    threshold_db: float,
) -> tuple[float | None, float | None]:
    """Walk left and right from ``center_idx`` to find linear-interpolated crossings <= ``threshold_db``."""
    f_low: float | None = None
    for i in range(center_idx - 1, -1, -1):
        if values_db[i] <= threshold_db:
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
        if values_db[j] <= threshold_db:
            y0, y1 = values_db[j - 1], values_db[j]
            f0, f1 = freqs_ghz[j - 1], freqs_ghz[j]
            if y0 == y1:
                f_high = f1
            else:
                t = (threshold_db - y0) / (y1 - y0)
                f_high = f0 + t * (f1 - f0)
            break

    return f_low, f_high


def _detect_s21_passband(
    freqs_ghz: list[float],
    s21_db: list[float],
) -> dict[str, Any] | None:
    """Detect a closed interior S21 bandpass peak using passband-level-first ranking.

    Returns ``None`` for flat thrus, lowpass/highpass responses, or notch filters
    where either contiguous -3 dB crossing lies outside the sweep.
    """
    n = len(s21_db)
    if n < 3 or len(freqs_ghz) != n:
        return None
    finite_vals = [v for v in s21_db if math.isfinite(v)]
    if len(finite_vals) < 3:
        return None
    max_db = max(finite_vals)
    min_db = min(finite_vals)
    if max_db - min_db < 6.0:
        return None

    # Interior local maxima (including flat-top plateaus).
    peaks: list[int] = []
    i = 1
    while i < n - 1:
        y = s21_db[i]
        end = i
        while end + 1 < n - 1 and s21_db[end + 1] == y:
            end += 1
        if s21_db[i - 1] < y and s21_db[end + 1] < y:
            peaks.append((i + end) // 2)
        i = end + 1
    if not peaks:
        peaks = [max(range(n), key=lambda k: s21_db[k])]

    # Passband level first: peaks within 6 dB of max(S21_dB) strictly outrank deeper bumps.
    peaks.sort(key=lambda idx: (0 if s21_db[idx] >= max_db - 6.0 else 1, -s21_db[idx], freqs_ghz[idx]))
    peak_idx = peaks[0]
    peak_db = s21_db[peak_idx]
    thresh_3db = peak_db - 3.0
    f_low, f_high = _crossing_span_below(freqs_ghz, s21_db, peak_idx, thresh_3db)
    if f_low is None or f_high is None or f_high <= f_low:
        return None

    f0_ghz = 0.5 * (f_low + f_high)
    bw_3db_ghz = f_high - f_low
    q_loaded = f0_ghz / bw_3db_ghz if bw_3db_ghz > 0.0 and math.isfinite(f0_ghz / bw_3db_ghz) else None
    pb_indices = [k for k, f in enumerate(freqs_ghz) if f_low <= f <= f_high]
    return {
        "peak_idx": peak_idx,
        "peak_db": peak_db,
        "f_low_ghz": f_low,
        "f_high_ghz": f_high,
        "f0_ghz": f0_ghz,
        "bw_3db_ghz": bw_3db_ghz,
        "q_loaded": q_loaded,
        "pb_indices": pb_indices,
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
        active_band = band_ghz
        if active_band is None:
            pb = _detect_s21_passband(xs_ghz, dbs)
            if pb is not None:
                active_band = (pb["f_low_ghz"], pb["f_high_ghz"])
                result["_passband"] = pb
        if active_band is not None:
            band_dbs = [db for f, db in zip(xs_ghz, dbs, strict=True) if active_band[0] <= f <= active_band[1]]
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

        if active_band is not None:
            filtered = [
                (f, g)
                for f, g in zip(gd_f_all, gd_ns_all, strict=True)
                if active_band[0] <= f <= active_band[1]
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
        active_band = band_ghz
        if active_band is None:
            pb = _detect_s21_passband(xs_ghz, dbs)
            if pb is not None:
                active_band = (pb["f_low_ghz"], pb["f_high_ghz"])
                result["_passband"] = pb
        if active_band is not None:
            band_dbs = [db for f, db in zip(xs_ghz, dbs, strict=True) if active_band[0] <= f <= active_band[1]]
        else:
            band_dbs = dbs
        if band_dbs:
            result["s21_min_db"] = round(min(band_dbs), 4)
            result["s21_median_db"] = round(float(statistics.median(band_dbs)), 4)
            result["s21_ripple_db"] = round(max(band_dbs) - min(band_dbs), 4)
    return result


def _normalize_port_names(
    port_names: Mapping[int | str, str] | None,
    n_ports: int | None = None,
) -> dict[int, str]:
    """Normalize port name mappings to ``{1-based int: stripped name}``."""
    out: dict[int, str] = {}
    if not isinstance(port_names, Mapping):
        return out
    for raw_k, raw_v in port_names.items():
        if isinstance(raw_k, bool):
            continue
        try:
            idx = int(str(raw_k).strip())
        except (TypeError, ValueError):
            continue
        if idx < 1 or (n_ports is not None and n_ports >= 1 and idx > n_ports):
            continue
        label = str(raw_v).strip()
        if label:
            out[idx] = label
    return out


def _compute_mean_power_matrix(
    s_params_complex: Mapping[str, Sequence[Any]] | None,
    s_params_db: Mapping[str, Sequence[Any]] | None = None,
) -> dict[tuple[int, int], float]:
    """Compute mean linear power ``mean(|S_{i,j}|^2)`` for each recorded port pair."""
    pwr: dict[tuple[int, int], float] = {}
    for raw_key, samples in (s_params_complex or {}).items():
        key = _normalize_port_key(raw_key)
        pp = _port_pair_from_key(key)
        if pp is None:
            continue
        acc = 0.0
        cnt = 0
        for samp in samples:
            z = _to_complex(samp)
            if z is not None:
                acc += z.real * z.real + z.imag * z.imag
                cnt += 1
        if cnt > 0:
            pwr[pp] = acc / cnt
    for raw_key, samples in (s_params_db or {}).items():
        key = _normalize_port_key(raw_key)
        pp = _port_pair_from_key(key)
        if pp is None or pp in pwr:
            continue
        acc = 0.0
        cnt = 0
        for samp in samples:
            db = _to_finite_float(samp)
            if db is not None:
                acc += 10.0 ** (db / 10.0)
                cnt += 1
        if cnt > 0:
            pwr[pp] = acc / cnt
    return pwr


def detect_port_roles(
    n_ports: int,
    s_params_complex: Mapping[str, Sequence[Any]] | None,
    port_names: Mapping[int | str, str] | None = None,
    *,
    s_params_db: Mapping[str, Sequence[Any]] | None = None,
) -> dict[str, Any]:
    """Identify input/output/isolated ports and device role using pure stdlib logic.

    Priority:
    1. Explicit ``port_names`` comments (``P0``/``IN``/``INPUT``/``SUM``/``COM``/``PORT_IN``
       as input; ``ISO``/``TERM`` as isolated).
    2. Deterministic off-diagonal linear-power matrix heuristic for ``N >= 3``.
    3. Safe fallback to Port 1 as input (``port_role_source="default_p1"``).
    """
    n = max(1, int(n_ports))
    norm_names = _normalize_port_names(port_names, n_ports=n)
    pwr = _compute_mean_power_matrix(s_params_complex, s_params_db)

    def _edge_pwr(j: int, i: int) -> float | None:
        if (j, i) in pwr:
            return pwr[(j, i)]
        if (i, j) in pwr:
            return pwr[(i, j)]
        return None

    iso_from_comment = sorted(p for p, lbl in norm_names.items() if _ISO_NAME_RE.search(lbl))
    in_from_comment = [
        p
        for p, lbl in norm_names.items()
        if p not in iso_from_comment and _INPUT_NAME_RE.search(lbl)
    ]

    if in_from_comment:
        in_from_comment.sort(
            key=lambda p: (
                0 if norm_names[p].lower() in _EXACT_INPUT_NAMES else 1,
                p,
            )
        )
        p_in = in_from_comment[0]
        iso_ports = [p for p in iso_from_comment if p != p_in]
        out_ports = [p for p in range(1, n + 1) if p != p_in and p not in iso_ports]
        if n == 2:
            device_role = "two_port"
        elif iso_ports:
            device_role = "coupler"
        elif n == 4 and len(out_ports) == 3:
            scored = [(p, _edge_pwr(p, p_in)) for p in out_ports]
            if all(v is not None for _p, v in scored):
                scored_db = sorted(
                    ((p, 10.0 * math.log10(max(float(v), 1e-12))) for p, v in scored),
                    key=lambda item: -item[1],
                )
                if scored_db[0][1] > -25.0 and (scored_db[1][1] - scored_db[2][1]) >= 10.0:
                    iso_ports = [scored_db[2][0]]
                    out_ports = [scored_db[0][0], scored_db[1][0]]
                    device_role = "coupler"
                else:
                    device_role = "divider"
            else:
                device_role = "divider"
        elif n >= 3 and len(out_ports) >= 2:
            device_role = "divider"
        else:
            device_role = "multiport"
        return {
            "input_port": p_in,
            "output_ports": out_ports,
            "isolated_ports": iso_ports,
            "device_role": device_role,
            "port_role_source": "comment",
            "port_names": norm_names,
        }

    # Special comment case: ISO/TERM port named on a 4-port coupler without IN comment.
    if n == 4 and iso_from_comment and pwr:
        iso_p = iso_from_comment[0]
        cand_in = [(p, _edge_pwr(p, iso_p)) for p in range(1, n + 1) if p != iso_p]
        if all(v is not None for _p, v in cand_in):
            p_in = min(cand_in, key=lambda item: (float(item[1]), item[0]))[0]
            out_ports = [p for p in range(1, n + 1) if p not in (p_in, iso_p)]
            out_ports.sort(key=lambda p: (-(float(_edge_pwr(p, p_in) or 0.0)), p))
            return {
                "input_port": p_in,
                "output_ports": out_ports,
                "isolated_ports": [iso_p],
                "device_role": "coupler",
                "port_role_source": "comment",
                "port_names": norm_names,
            }

    # Deterministic energy matrix heuristic for N >= 3 when comments do not state input port.
    if n >= 3 and pwr:
        totals: dict[int, float] = {}
        seen_counts: dict[int, int] = {}
        partner_dbs: dict[int, dict[int, float]] = {}
        for p in range(1, n + 1):
            p_map: dict[int, float] = {}
            tot = 0.0
            for q in range(1, n + 1):
                if q == p:
                    continue
                ep = _edge_pwr(q, p)
                if ep is not None:
                    tot += ep
                    p_map[q] = 10.0 * math.log10(max(ep, 1e-12))
            totals[p] = tot
            seen_counts[p] = len(p_map)
            partner_dbs[p] = p_map

        best = max(range(1, n + 1), key=lambda p: (totals[p], seen_counts[p], -p))
        best_dbs = list(partner_dbs[best].values())
        second_total = max((totals[p] for p in range(1, n + 1) if p != best), default=0.0)

        if (
            len(best_dbs) >= 2
            and max(best_dbs) > -25.0
            and (max(best_dbs) - min(best_dbs)) <= 10.0
            and (second_total <= 0.0 or totals[best] >= 1.2 * second_total)
        ):
            out_ports = [q for q in range(1, n + 1) if q != best]
            return {
                "input_port": best,
                "output_ports": out_ports,
                "isolated_ports": [],
                "device_role": "divider",
                "port_role_source": "energy_heuristic",
                "port_names": norm_names,
            }

        # Check 4-port directional coupler symmetry (2 coupled/thru arms + 1 isolated port).
        if n == 4:
            p_in = 1 if seen_counts.get(1, 0) == 3 else max(
                range(1, n + 1), key=lambda p: (seen_counts[p], totals[p], -p)
            )
            if seen_counts.get(p_in, 0) == 3:
                ranked = sorted(partner_dbs[p_in].items(), key=lambda item: (-item[1], item[0]))
                if ranked[0][1] > -25.0 and (ranked[1][1] - ranked[2][1]) >= 6.0:
                    iso_p = ranked[2][0]
                    out_ports = [ranked[0][0], ranked[1][0]]
                    return {
                        "input_port": p_in,
                        "output_ports": out_ports,
                        "isolated_ports": [iso_p],
                        "device_role": "coupler",
                        "port_role_source": "energy_heuristic",
                        "port_names": norm_names,
                    }

    return {
        "input_port": 1,
        "output_ports": list(range(2, n + 1)),
        "isolated_ports": [],
        "device_role": "two_port" if n == 2 else "multiport",
        "port_role_source": "default_p1",
        "port_names": norm_names,
    }


def align_port_channels(
    mp_a: Mapping[str, Any],
    mp_b: Mapping[str, Any],
) -> tuple[dict[str, str], dict[str, Any]]:
    """Compute port and S-parameter channel mapping from ``mp_a`` onto ``mp_b``.

    Returns ``(channel_map_a_to_b, alignment_info)`` where ``alignment_info``
    records ``method`` (``"identity" | "port_name" | "port_role"``),
    ``port_map`` (1-based ``a -> b``), and ``channel_map``.
    """
    n_a = int(mp_a.get("n_ports") or 0)
    n_b = int(mp_b.get("n_ports") or 0)
    if n_a <= 0 or n_b <= 0:
        return {}, {"method": "identity", "port_map": {}, "channel_map": {}}

    names_a = _normalize_port_names(mp_a.get("port_names"), n_ports=n_a)
    names_b = _normalize_port_names(mp_b.get("port_names"), n_ports=n_b)

    port_map: dict[int, int] = {}
    method = "identity"

    # 1. Exact normalized port-name matching when both carry overlapping names.
    if names_a and names_b:
        b_by_norm: dict[str, int] = {}
        for pb, lbl in names_b.items():
            norm = lbl.strip().lower()
            if norm not in b_by_norm:
                b_by_norm[norm] = pb
        candidate_map: dict[int, int] = {}
        used_b: set[int] = set()
        for pa, lbl in names_a.items():
            norm = lbl.strip().lower()
            if norm in b_by_norm and b_by_norm[norm] not in used_b:
                pb = b_by_norm[norm]
                candidate_map[pa] = pb
                used_b.add(pb)
        if len(candidate_map) >= min(n_a, n_b, 2):
            port_map = candidate_map
            method = "port_name"

    # 2. Fallback to detected port-role alignment (input -> input, iso -> iso, outputs -> outputs).
    if not port_map:
        roles_a = mp_a.get("port_roles") or detect_port_roles(
            n_a,
            mp_a.get("s_params_complex"),
            port_names=names_a,
            s_params_db=mp_a.get("s_params_db"),
        )
        roles_b = mp_b.get("port_roles") or detect_port_roles(
            n_b,
            mp_b.get("s_params_complex"),
            port_names=names_b,
            s_params_db=mp_b.get("s_params_db"),
        )
        in_a, in_b = int(roles_a["input_port"]), int(roles_b["input_port"])
        out_a, out_b = list(roles_a["output_ports"]), list(roles_b["output_ports"])
        iso_a, iso_b = list(roles_a["isolated_ports"]), list(roles_b["isolated_ports"])
        candidate_map = {in_a: in_b}
        for oa, ob in zip(out_a, out_b, strict=False):
            candidate_map[oa] = ob
        for ia, ib in zip(iso_a, iso_b, strict=False):
            candidate_map[ia] = ib
        non_id = any(k != v for k, v in candidate_map.items())
        if non_id and (
            roles_a.get("port_role_source") != "default_p1"
            or roles_b.get("port_role_source") != "default_p1"
        ):
            port_map = candidate_map
            method = "port_role"

    if not port_map:
        n_shared = min(n_a, n_b)
        port_map = {p: p for p in range(1, n_shared + 1)}
        method = "identity"
    elif all(k == v for k, v in port_map.items()):
        method = "identity"

    ch_map: dict[str, str] = {}
    for i, bi in port_map.items():
        for j, bj in port_map.items():
            ch_map[_s_key(i, j)] = _s_key(bi, bj)

    info = {
        "method": method,
        "port_map": {str(k): v for k, v in sorted(port_map.items())},
        "channel_map": ch_map if method != "identity" else {},
    }
    return ch_map, info


def parse_port_map(spec: str) -> dict[str, Any] | tuple[int, int, int, int]:
    """Parse a port mapping specification.

    Supports:
    - Variable-length divider syntax ``"in:out1,out2,..."`` (e.g. ``"5:1,2,3,4"``, ``"1:2,3,4,5"``)
    - Variable-length coupler syntax ``"in:out1,out2,...:iso1,..."`` (e.g. ``"1:2,3:4"``)
    - Legacy 4-tuple coupler syntax ``"in,thru,cpl,iso"`` (e.g. ``"1,2,3,4"``)
    """
    raw = str(spec).strip()
    if not raw:
        raise ValueError("port-map cannot be empty")
    if ":" in raw:
        sections = [sec.strip() for sec in raw.split(":")]
        if len(sections) not in (2, 3):
            raise ValueError(
                f"variable port-map must be 'in:out1,out2,...' or 'in:out1,out2,...:iso1,...', got {spec!r}"
            )
        try:
            p_in_tokens = [int(tok) for tok in re.split(r"[\s,;]+", sections[0]) if tok]
            out_tokens = [int(tok) for tok in re.split(r"[\s,;]+", sections[1]) if tok]
            iso_tokens = (
                [int(tok) for tok in re.split(r"[\s,;]+", sections[2]) if tok]
                if len(sections) == 3 and sections[2]
                else []
            )
        except ValueError as exc:
            raise ValueError(f"port-map entries must be integers, got {spec!r}") from exc
        if len(p_in_tokens) != 1 or not out_tokens:
            raise ValueError(
                f"port-map requires exactly 1 input port and at least 1 output port, got {spec!r}"
            )
        all_ports = p_in_tokens + out_tokens + iso_tokens
        if any(p < 1 for p in all_ports) or len(set(all_ports)) != len(all_ports):
            raise ValueError(f"port-map must contain distinct positive port indices, got {spec!r}")
        return {
            "input_port": p_in_tokens[0],
            "output_ports": out_tokens,
            "isolated_ports": iso_tokens,
        }

    parts = [p for p in re.split(r"[\s,;/]+", raw) if p]
    if len(parts) != 4:
        raise ValueError(
            f"port-map must be 4 distinct integers (in,thru,cpl,iso) or colon syntax (e.g. '5:1,2,3,4'), got {spec!r}"
        )
    try:
        vals = [int(p) for p in parts]
    except ValueError as exc:
        raise ValueError(f"port-map entries must be integers, got {spec!r}") from exc
    if any(v < 1 for v in vals) or len(set(vals)) != 4:
        raise ValueError(f"port-map must contain 4 distinct positive port indices, got {spec!r}")
    return (vals[0], vals[1], vals[2], vals[3])


def _s_key(i: int, j: int) -> str:
    return f"s{i}{j}" if (i < 10 and j < 10) else f"s{i}_{j}"


def _resolve_roles_from_inputs(
    n_ports: int | None,
    complex_traces: Mapping[str, tuple[list[float], list[complex]]],
    db_traces: Mapping[str, tuple[list[float], list[float]]],
    *,
    port_names: Mapping[int | str, str] | None = None,
    port_map: tuple[int, int, int, int] | Mapping[str, Any] | str | None = None,
) -> dict[str, Any]:
    """Resolve effective ``input_port``, ``output_ports``, ``isolated_ports``, ``device_role``."""
    norm_names = _normalize_port_names(port_names, n_ports=n_ports)
    if port_map is not None:
        parsed_pm = parse_port_map(port_map) if isinstance(port_map, str) else port_map
        if isinstance(parsed_pm, Mapping):
            p_in = int(parsed_pm["input_port"])
            out_ports = [int(p) for p in parsed_pm.get("output_ports") or []]
            iso_ports = [int(p) for p in parsed_pm.get("isolated_ports") or []]
            if iso_ports:
                role = "coupler"
            elif len(out_ports) >= 2:
                role = "divider"
            elif len(out_ports) == 1 and not iso_ports:
                role = "two_port"
            else:
                role = "multiport"
            return {
                "input_port": p_in,
                "output_ports": out_ports,
                "isolated_ports": iso_ports,
                "device_role": role,
                "port_role_source": "port_map",
                "port_names": norm_names,
            }
        if isinstance(parsed_pm, tuple) and len(parsed_pm) == 4:
            p_in, p_thru, p_cpl, p_iso = (int(x) for x in parsed_pm)
            return {
                "input_port": p_in,
                "output_ports": [p_thru, p_cpl],
                "isolated_ports": [p_iso],
                "device_role": "coupler",
                "port_role_source": "port_map",
                "port_names": norm_names,
            }
    inferred_n = n_ports or 1
    c_raw: dict[str, Sequence[Any]] = {k: v[1] for k, v in complex_traces.items()}
    d_raw: dict[str, Sequence[Any]] = {k: v[1] for k, v in db_traces.items()}
    return detect_port_roles(inferred_n, c_raw, port_names=norm_names, s_params_db=d_raw)


def _trace_db_in_band(
    key: str,
    complex_traces: Mapping[str, tuple[list[float], list[complex]]],
    db_traces: Mapping[str, tuple[list[float], list[float]]],
    band_ghz: tuple[float, float] | None,
) -> list[float]:
    if key in complex_traces:
        xs_hz, zs = complex_traces[key]
        dbs = [_complex_to_db(z) for z in zs]
    elif key in db_traces:
        xs_hz, dbs = db_traces[key]
    else:
        return []
    if band_ghz is not None:
        return [db for f, db in zip(xs_hz, dbs, strict=True) if band_ghz[0] <= f * 1e-9 <= band_ghz[1]]
    return list(dbs)


def _trace_db_series(
    key: str,
    complex_traces: Mapping[str, tuple[list[float], list[complex]]],
    db_traces: Mapping[str, tuple[list[float], list[float]]],
) -> tuple[list[float], list[float]] | None:
    if key in complex_traces:
        xs_hz, zs = complex_traces[key]
        return xs_hz, [_complex_to_db(z) for z in zs]
    if key in db_traces:
        return db_traces[key]
    return None


def _extract_multiport(
    complex_traces: dict[str, tuple[list[float], list[complex]]],
    db_traces: dict[str, tuple[list[float], list[float]]],
    band_ghz: tuple[float, float] | None,
    *,
    n_ports: int | None = None,
    port_map: tuple[int, int, int, int] | Mapping[str, Any] | str | None = None,
    roles: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    resolved_roles = dict(roles) if roles is not None else _resolve_roles_from_inputs(
        n_ports, complex_traces, db_traces, port_map=port_map
    )
    p_in = int(resolved_roles["input_port"])
    output_ports = [int(p) for p in resolved_roles["output_ports"]]
    isolated_ports = [int(p) for p in resolved_roles["isolated_ports"]]
    device_role = str(resolved_roles["device_role"])
    port_role_source = str(resolved_roles["port_role_source"])

    # Return loss: input (S_{in,in}) and output (all S_{o,o} for o in output_ports).
    rli_vals = _trace_db_in_band(_s_key(p_in, p_in), complex_traces, db_traces, band_ghz)
    rli_worst_db = round(max(rli_vals), 4) if rli_vals else None
    rli_min_db = round(min(rli_vals), 4) if rli_vals else None

    rlo_vals: list[float] = []
    for po in output_ports:
        rlo_vals.extend(_trace_db_in_band(_s_key(po, po), complex_traces, db_traces, band_ghz))
    rlo_worst_db = round(max(rlo_vals), 4) if rlo_vals else None
    rlo_min_db = round(min(rlo_vals), 4) if rlo_vals else None

    # Candidate forward transmission keys S_{o,in} (with reciprocal fallback S_{in,o}).
    arm_complex: dict[int, tuple[list[float], list[complex]]] = {}
    arm_db: dict[int, tuple[list[float], list[float]]] = {}
    arm_used_key: dict[int, str] = {}
    for po in output_ports:
        fwd = _s_key(po, p_in)
        rev = _s_key(p_in, po)
        if fwd in complex_traces:
            arm_complex[po] = complex_traces[fwd]
            arm_used_key[po] = fwd
        elif rev in complex_traces:
            arm_complex[po] = complex_traces[rev]
            arm_used_key[po] = rev
        elif fwd in db_traces:
            arm_db[po] = db_traces[fwd]
            arm_used_key[po] = fwd
        elif rev in db_traces:
            arm_db[po] = db_traces[rev]
            arm_used_key[po] = rev

    avail_out_ports = [po for po in output_ports if po in arm_complex or po in arm_db]
    complex_out_ports = [po for po in output_ports if po in arm_complex]

    # Ideal split and excess insertion loss (positive dB above ideal split).
    ideal_split_db: float | None = None
    excess_il_db: float | None = None
    if device_role == "divider" and len(output_ports) >= 2:
        ideal_split_db = round(-10.0 * math.log10(len(output_ports)), 4)
        all_arm_dbs: list[float] = []
        for po in avail_out_ports:
            all_arm_dbs.extend(_trace_db_in_band(arm_used_key[po], complex_traces, db_traces, band_ghz))
        if all_arm_dbs:
            excess_il_db = round(ideal_split_db - min(all_arm_dbs), 4)
    elif device_role == "two_port" and avail_out_ports:
        ideal_split_db = 0.0
        all_arm_dbs = _trace_db_in_band(arm_used_key[avail_out_ports[0]], complex_traces, db_traces, band_ghz)
        if all_arm_dbs:
            excess_il_db = round(0.0 - min(all_arm_dbs), 4)

    # Isolation: couplers measure S_{iso,in}; dividers measure worst pairwise output isolation max_{i<j}|S_{ij}|.
    iso_candidates: list[tuple[str, str]] = []
    if isolated_ports:
        for p_iso in isolated_ports:
            iso_candidates.append((_s_key(p_iso, p_in), _s_key(p_in, p_iso)))
        iso_note = "worst (highest dB) coupler isolation S_{iso,in} across active band"
    elif device_role == "divider" or (n_ports is not None and n_ports >= 3 and len(output_ports) >= 2):
        for i_idx in range(len(output_ports)):
            for j_idx in range(i_idx + 1, len(output_ports)):
                pa, pb = output_ports[i_idx], output_ports[j_idx]
                iso_candidates.append((_s_key(pb, pa), _s_key(pa, pb)))
        iso_note = "worst (highest dB) pairwise output isolation max_{i<j in outputs}(|Sij|_dB) across active band"
    else:
        iso_note = "no isolated port or multi-arm output pair available"

    result: dict[str, Any] = {
        "input_port": p_in,
        "output_ports": output_ports,
        "isolated_ports": isolated_ports,
        "device_role": device_role,
        "port_role_source": port_role_source,
        "rli_worst_db": rli_worst_db,
        "rli_min_db": rli_min_db,
        "rlo_worst_db": rlo_worst_db,
        "rlo_min_db": rlo_min_db,
        "ideal_split_db": ideal_split_db,
        "excess_il_db": excess_il_db,
        "amp_imbalance_db": None,
        "phase_diff_deg": None,
        "phase_nominal_deg": None,
        "phase_imbalance_deg": None,
        "tx_phase_delta_deg": None,
        "isolation_min_db": None,
        "iso_worst_db": None,
        "isolation_port_pair": None,
        "isolation_note": iso_note,
    }
    if port_map is not None:
        if isinstance(port_map, tuple):
            result["port_map"] = list(port_map)
        elif isinstance(port_map, Mapping):
            result["port_map"] = {
                "input_port": p_in,
                "output_ports": output_ports,
                "isolated_ports": isolated_ports,
            }
        else:
            result["port_map"] = str(port_map)

    # Full-output amplitude imbalance: max_f (max_{o in outputs} dB - min_{o in outputs} dB).
    if len(avail_out_ports) >= 2:
        series_map: dict[int, tuple[list[float], list[float]]] = {}
        for po in avail_out_ports:
            ser = _trace_db_series(arm_used_key[po], complex_traces, db_traces)
            if ser is not None:
                series_map[po] = ser
        if len(series_map) >= 2:
            ov_lo = max(xs[0] for xs, _ in series_map.values())
            ov_hi = min(xs[-1] for xs, _ in series_map.values())
            if band_ghz is not None:
                ov_lo = max(ov_lo, band_ghz[0] * 1e9)
                ov_hi = min(ov_hi, band_ghz[1] * 1e9)
            if ov_hi >= ov_lo:
                eval_freqs = sorted(
                    {f for xs, _ in series_map.values() for f in xs if ov_lo <= f <= ov_hi}
                )
                spreads: list[float] = []
                for f in eval_freqs:
                    vals_at_f: list[float] = []
                    for xs, dbs in series_map.values():
                        v = _linear_interp_real(xs, dbs, f)
                        if v is not None:
                            vals_at_f.append(v)
                    if len(vals_at_f) >= 2:
                        spreads.append(max(vals_at_f) - min(vals_at_f))
                if spreads:
                    result["amp_imbalance_db"] = round(max(spreads), 4)

    # Full-output phase imbalance and transmission phase delta.
    if len(complex_out_ports) >= 2:
        ov_lo = max(arm_complex[po][0][0] for po in complex_out_ports)
        ov_hi = min(arm_complex[po][0][-1] for po in complex_out_ports)
        if band_ghz is not None:
            ov_lo = max(ov_lo, band_ghz[0] * 1e9)
            ov_hi = min(ov_hi, band_ghz[1] * 1e9)
        if ov_hi >= ov_lo:
            eval_freqs = sorted(
                {f for po in complex_out_ports for f in arm_complex[po][0] if ov_lo <= f <= ov_hi}
            )
            if eval_freqs:
                interp_arms = {
                    po: _linear_interp_complex(arm_complex[po][0], arm_complex[po][1], eval_freqs)
                    for po in complex_out_ports
                }
                if len(complex_out_ports) == 2:
                    p0, p1 = complex_out_ports[0], complex_out_ports[1]
                    phase_diffs_rad = [
                        math.atan2(a.imag, a.real) - math.atan2(b.imag, b.real)
                        for a, b in zip(interp_arms[p0], interp_arms[p1], strict=True)
                    ]
                    mean_sin = sum(math.sin(d) for d in phase_diffs_rad) / len(phase_diffs_rad)
                    mean_cos = sum(math.cos(d) for d in phase_diffs_rad) / len(phase_diffs_rad)
                    if math.hypot(mean_sin, mean_cos) >= 1e-6:
                        mean_deg = _wrap_deg(math.degrees(math.atan2(mean_sin, mean_cos)))
                        nominal = min(_NOMINAL_PHASE_DEGS, key=lambda nom: _circular_dist_deg(mean_deg, nom))
                        devs = [_circular_dist_deg(math.degrees(d), nominal) for d in phase_diffs_rad]
                        result["phase_diff_deg"] = round(mean_deg, 4)
                        result["phase_nominal_deg"] = nominal
                        result["phase_imbalance_deg"] = round(max(devs), 4)
                        result["tx_phase_delta_deg"] = round(mean_deg, 4)
                else:
                    # K >= 3 output arms: measure worst pairwise circular spread at each frequency
                    # and circular mean phase offset relative to the first output arm.
                    ref_arm = complex_out_ports[0]
                    rel_means: list[float] = []
                    rel_all_rad: list[float] = []
                    for po in complex_out_ports[1:]:
                        diffs_rad = [
                            math.atan2(a.imag, a.real) - math.atan2(b.imag, b.real)
                            for a, b in zip(interp_arms[ref_arm], interp_arms[po], strict=True)
                        ]
                        rel_all_rad.extend(diffs_rad)
                        ms = sum(math.sin(d) for d in diffs_rad) / len(diffs_rad)
                        mc = sum(math.cos(d) for d in diffs_rad) / len(diffs_rad)
                        if math.hypot(ms, mc) >= 1e-6:
                            rel_means.append(_wrap_deg(math.degrees(math.atan2(ms, mc))))
                    if rel_all_rad:
                        mean_sin = sum(math.sin(d) for d in rel_all_rad) / len(rel_all_rad)
                        mean_cos = sum(math.cos(d) for d in rel_all_rad) / len(rel_all_rad)
                        if math.hypot(mean_sin, mean_cos) >= 1e-6:
                            mean_deg = _wrap_deg(math.degrees(math.atan2(mean_sin, mean_cos)))
                            nominal = min(_NOMINAL_PHASE_DEGS, key=lambda nom: _circular_dist_deg(mean_deg, nom))
                            result["phase_diff_deg"] = round(mean_deg, 4)
                            result["phase_nominal_deg"] = nominal
                            result["tx_phase_delta_deg"] = (
                                round(max(rel_means, key=lambda d: abs(d)), 4) if rel_means else round(mean_deg, 4)
                            )
                    worst_spread = 0.0
                    for idx_f in range(len(eval_freqs)):
                        angs = [
                            math.degrees(math.atan2(interp_arms[po][idx_f].imag, interp_arms[po][idx_f].real))
                            for po in complex_out_ports
                        ]
                        for i_a in range(len(angs)):
                            for j_a in range(i_a + 1, len(angs)):
                                d = _circular_dist_deg(angs[i_a], angs[j_a])
                                if d > worst_spread:
                                    worst_spread = d
                    result["phase_imbalance_deg"] = round(worst_spread, 4)

    # Worst isolation coupling across active band.
    worst_iso_db: float | None = None
    worst_iso_pair: str | None = None
    for k_fwd, k_rev in iso_candidates:
        pair_vals: list[float] = []
        used_keys: list[str] = []
        for iso_key in (k_fwd, k_rev):
            sel = _trace_db_in_band(iso_key, complex_traces, db_traces, band_ghz)
            if sel:
                used_keys.append(iso_key)
                pair_vals.extend(sel)
        if pair_vals:
            pair_worst = max(pair_vals)
            if worst_iso_db is None or pair_worst > worst_iso_db:
                worst_iso_db = pair_worst
                worst_iso_pair = "/".join(used_keys)
    if worst_iso_db is not None:
        rounded_iso = round(worst_iso_db, 4)
        result["isolation_min_db"] = rounded_iso
        result["iso_worst_db"] = rounded_iso
        result["isolation_port_pair"] = worst_iso_pair

    return result


def extract_waveform_features(
    freqs_hz: Sequence[float],
    s_params_complex: Mapping[str, Sequence[Any]],
    *,
    s_params_db: Mapping[str, Sequence[Any]] | None = None,
    n_ports: int | None = None,
    target_band_ghz: Sequence[float] | None = None,
    port_map: tuple[int, int, int, int] | Mapping[str, Any] | str | None = None,
    port_names: Mapping[int | str, str] | None = None,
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
    port_map:
        Optional explicit port mapping (legacy 4-tuple, colon string, or role dict).
    port_names:
        Optional ``{1-based port index: label}`` mapping parsed from ``! Port[k]`` comments.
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
    roles = _resolve_roles_from_inputs(
        resolved_ports,
        complex_traces,
        db_traces,
        port_names=port_names,
        port_map=port_map,
    )
    p_in = int(roles["input_port"])
    out_ports = [int(p) for p in roles["output_ports"]]
    s_in_key = _s_key(p_in, p_in)

    # 1. Resonance & Bandwidth on input reflection S_{in,in}
    if s_in_key in complex_traces:
        s11_freqs, s11_c = complex_traces[s_in_key]
        s11_db = [_complex_to_db(z) for z in s11_c]
        res = _extract_resonance(s11_freqs, s11_db, warnings)
        tdr = _extract_tdr(s11_freqs, s11_c, warnings)
    elif s_in_key in db_traces:
        s11_freqs, s11_db = db_traces[s_in_key]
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

    # 2. Transmission & Group Delay on primary output S_{out,in} (or reciprocal fallback)
    main_out = out_ports[0] if out_ports else (2 if resolved_ports and resolved_ports >= 2 and p_in != 2 else None)
    if len(out_ports) >= 2 and roles.get("device_role") == "coupler":
        best_po = main_out
        best_pwr = -1.0
        for po in out_ports:
            k_fwd, k_rev = _s_key(po, p_in), _s_key(p_in, po)
            vals_c = complex_traces.get(k_fwd) or complex_traces.get(k_rev)
            vals_d = db_traces.get(k_fwd) or db_traces.get(k_rev)
            if vals_c is not None and vals_c[1]:
                mpwr = sum(z.real * z.real + z.imag * z.imag for z in vals_c[1]) / len(vals_c[1])
            elif vals_d is not None and vals_d[1]:
                mpwr = sum(10.0 ** (d / 10.0) for d in vals_d[1]) / len(vals_d[1])
            else:
                mpwr = -1.0
            if mpwr > best_pwr:
                best_pwr = mpwr
                best_po = po
        main_out = best_po

    s21_c = None
    s21_d = None
    if main_out is not None:
        s21_c = complex_traces.get(_s_key(main_out, p_in)) or complex_traces.get(_s_key(p_in, main_out))
        s21_d = db_traces.get(_s_key(main_out, p_in)) or db_traces.get(_s_key(p_in, main_out))
    tx = _extract_transmission_and_gd(s21_c, s21_d, band_ghz)
    pb_info = tx.pop("_passband", None)
    if isinstance(pb_info, dict) and pb_info.get("q_loaded") is not None:
        res["q_loaded"] = round(float(pb_info["q_loaded"]), 4)
        warnings[:] = [
            w
            for w in warnings
            if w not in ("q_loaded_unavailable_crossing_outside_sweep", "q_loaded_unavailable_shallow_dip_gt_neg6db")
        ]
        f_lo_pb = float(pb_info["f_low_ghz"])
        f_hi_pb = float(pb_info["f_high_ghz"])
        if res.get("f_res_ghz") is None or not (f_lo_pb <= float(res["f_res_ghz"]) <= f_hi_pb):
            res["f_res_ghz"] = round(float(pb_info["f0_ghz"]), 6)

    # 3. Multi-Port Symmetry, Return Loss & Isolation
    mp = _extract_multiport(
        complex_traces,
        db_traces,
        band_ghz,
        n_ports=resolved_ports,
        port_map=port_map,
        roles=roles,
    )

    feats: dict[str, Any] = {
        "derived": True,
        "not_a_solver_result": True,
        "derived_method": DERIVED_METHOD,
        "n_ports": resolved_ports,
        "ports_present": sorted(set(complex_traces) | set(db_traces)),
        "target_band_ghz": list(band_ghz) if band_ghz is not None else None,
        "s11_channel": s_in_key,
        "s21_channel": _s_key(main_out, p_in) if main_out is not None else None,
        **res,
        **tx,
        **mp,
        **tdr,
        "warnings": warnings,
    }
    if roles.get("port_names"):
        feats["port_names"] = {str(k): v for k, v in sorted(roles["port_names"].items())}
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
    # Infer port count from parameter names (e.g. s11, s21 -> 2; s10_1 -> 10).
    n_ports = 1
    for key in s_complex:
        pp = _port_pair_from_key(key)
        if pp is not None:
            n_ports = max(n_ports, pp[0], pp[1])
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

    out_mp: dict[str, Any] = {
        "n_ports": n_ports,
        "freqs_hz": freqs_hz,
        "s_params_complex": channels,
        "s_params_db": {},
    }
    port_names = parsed.get("port_names") or {}
    if port_names:
        out_mp["port_names"] = dict(port_names)
    if parsed.get("is_renormalized") is not None:
        out_mp["is_renormalized"] = parsed["is_renormalized"]
    return out_mp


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
    """Persist derived waveform features into Schema v17 table ``waveform_features``."""
    clean = _sanitize_json(feats)
    tdr_peaks = clean.get("tdr_peaks") if isinstance(clean.get("tdr_peaks"), list) else []
    tdr_peaks_json = json.dumps(tdr_peaks, ensure_ascii=False, allow_nan=False)
    features_json = json.dumps(clean, ensure_ascii=False, allow_nan=False)
    raw_ports = clean.get("n_ports")
    n_ports_val: int | None = None
    if isinstance(raw_ports, int) and not isinstance(raw_ports, bool) and raw_ports >= 1:
        n_ports_val = int(raw_ports)

    store.conn.execute(
        "INSERT INTO waveform_features "
        "(asset_id, f_res_ghz, s11_min_db, fbw_10db_pct, q_loaded, "
        "s21_min_db, s21_ripple_db, gd_mean_ns, gd_ripple_ns, "
        "amp_imbalance_db, phase_diff_deg, phase_imbalance_deg, isolation_min_db, "
        "tdr_peaks_json, tdr_res_ps, features_json, n_ports, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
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
        "n_ports = excluded.n_ports, "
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
            n_ports_val,
            utcnow(),
        ),
    )


def get_waveform_features(store: Store, asset_id: str) -> dict[str, Any] | None:
    """Fetch a stored ``waveform_features`` row by ``asset_id``."""
    row = store.conn.execute(
        "SELECT asset_id, n_ports, f_res_ghz, s11_min_db, fbw_10db_pct, q_loaded, "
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
        "n_ports": row["n_ports"],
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
    iso_max_db: float | None = None,
    rli_max_db: float | None = None,
    rlo_max_db: float | None = None,
    excess_il_max_db: float | None = None,
    tx_phase_delta_max_deg: float | None = None,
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

    def _add_json_bound(expr: str, op: str, val: float | None) -> None:
        num = _to_finite_float(val)
        if num is not None:
            clauses.append(f"({expr}) IS NOT NULL AND ({expr}) {op} ?")
            params.append(num)

    _add_bound("f_res_ghz", ">=", f_res_min_ghz)
    _add_bound("f_res_ghz", "<=", f_res_max_ghz)
    _add_bound("fbw_10db_pct", ">=", fbw_min_pct)
    _add_bound("q_loaded", ">=", q_min)
    _add_bound("q_loaded", "<=", q_max)
    _add_bound("amp_imbalance_db", "<=", amp_imbalance_max_db)
    _add_bound("phase_imbalance_deg", "<=", phase_imbalance_max_deg)
    _add_bound("isolation_min_db", "<=", isolation_max_db)
    _add_json_bound("COALESCE(json_extract(wf.features_json, '$.iso_worst_db'), wf.isolation_min_db)", "<=", iso_max_db)
    _add_json_bound("json_extract(wf.features_json, '$.rli_worst_db')", "<=", rli_max_db)
    _add_json_bound("json_extract(wf.features_json, '$.rlo_worst_db')", "<=", rlo_max_db)
    _add_json_bound("json_extract(wf.features_json, '$.excess_il_db')", "<=", excess_il_max_db)
    _add_json_bound("ABS(json_extract(wf.features_json, '$.tx_phase_delta_deg'))", "<=", tx_phase_delta_max_deg)
    _add_bound("gd_ripple_ns", "<=", gd_ripple_max_ns)
    if n_ports is not None:
        clauses.append("(wf.n_ports = ? OR (wf.n_ports IS NULL AND ws.n_ports = ?))")
        params.extend([int(n_ports), int(n_ports)])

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
        "wf.tdr_peaks_json, wf.tdr_res_ps, wf.features_json, wf.updated_at, "
        "a.title, a.kind AS asset_kind, "
        "COALESCE(wf.n_ports, ws.n_ports) AS n_ports, ws.f_min_ghz, ws.f_max_ghz "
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

        try:
            feat_meta = json.loads(row["features_json"] or "{}")
            if not isinstance(feat_meta, dict):
                feat_meta = {}
        except (TypeError, ValueError):
            feat_meta = {}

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
                "iso_worst_db": feat_meta.get("iso_worst_db", row["isolation_min_db"]),
                "rli_worst_db": feat_meta.get("rli_worst_db"),
                "rlo_worst_db": feat_meta.get("rlo_worst_db"),
                "ideal_split_db": feat_meta.get("ideal_split_db"),
                "excess_il_db": feat_meta.get("excess_il_db"),
                "tx_phase_delta_deg": feat_meta.get("tx_phase_delta_deg"),
                "device_role": feat_meta.get("device_role"),
                "input_port": feat_meta.get("input_port"),
                "output_ports": feat_meta.get("output_ports"),
                "isolated_ports": feat_meta.get("isolated_ports"),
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
