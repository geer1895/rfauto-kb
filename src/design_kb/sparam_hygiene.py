"""Factual S-parameter physical-consistency telemetry (no health verdicts).

Computes derived numeric metrics and short factual flags over Touchstone 1.0/2.0
and VNA/openEMS CSV S-parameter files (or falls back to indexed ``fields_json``
telemetry when an asset's source file is unavailable offline).

Every output explicitly carries:
- ``"is_health_verdict": False``
- ``"derived": True``
- ``"not_a_solver_result": True``

Singular-value checks use ``numpy.linalg.svd`` when ``numpy`` is installed and
fall back to a pure-Python implementation: exact formula for 1x1, exact
closed-form eigenvalues of ``S^H S`` for 2x2, and deterministic power iteration
for ``N >= 3``.
"""

from __future__ import annotations

import math
from importlib import import_module
from pathlib import Path
from typing import Any

from .connectors.sparam_file import _complex, _is_touchstone_ext, _parse_s_name
from .readers.sparams_csv import (
    _infer_port_hint,
    _infer_single_col,
    _open_vna_text,
    _parse_vna_float,
    detect_vna_csv_dialect_from_stream,
    is_sparams_header,
    is_vna_end_marker,
    parse_freq_column,
    parse_vna_column,
    split_vna_row,
)
from .readers.touchstone import (
    info_from_parsed,
    iter_points_1x,
    iter_points_2x,
    parse_touchstone_stream,
    ports_from_name,
)
from .store import STATUS_MISSING, Store

_MAX_TOUCHSTONE_BYTES = 256 << 20
_MAX_SVD_POINTS = 50_000
_POWER_ITER_STEPS = 40
_UNITARY_BOUND = 1.001
_ASYMMETRY_DB_THRESHOLD = -40.0
_MAX_CSV_ROWS = 1_000_000
_MIN_CAUSALITY_POINTS = 16
_CAUSALITY_UNIFORM_TOL = 0.05
_PRECURSOR_RATIO_THRESHOLD = 0.05
_MAX_HALF_BINS_NUMPY = 2048
_MAX_HALF_BINS_STDLIB = 128
_DB_FLOOR_MAG = 1e-12
_CMRR_MAX_DB = 120.0
_CMRR_MIN_DB = -120.0
_INV_SQRT2 = 1.0 / math.sqrt(2.0)

_DIFF_PORT_MAPS: dict[str, tuple[int, int, int, int]] = {
    "12_34": (1, 2, 3, 4),
    "13_24": (1, 3, 2, 4),
}

_MODE_MATRIX: tuple[tuple[float, float, float, float], ...] = (
    (_INV_SQRT2, -_INV_SQRT2, 0.0, 0.0),  # D1
    (0.0, 0.0, _INV_SQRT2, -_INV_SQRT2),  # D2
    (_INV_SQRT2, _INV_SQRT2, 0.0, 0.0),   # C1
    (0.0, 0.0, _INV_SQRT2, _INV_SQRT2),   # C2
)


def _try_numpy() -> Any:
    """Return the ``numpy`` module if installed, else ``None``."""
    try:
        return import_module("numpy")
    except ImportError:
        return None


def _max_sv_stdlib(matrix: list[list[complex]]) -> tuple[float, str]:
    """Compute the largest singular value using pure Python stdlib.

    Returns ``(sigma_max, backend_label)`` where ``backend_label`` is
    ``"stdlib_exact"`` for ``N <= 2`` and ``"stdlib_power_iter"`` for ``N >= 3``.
    """
    n = len(matrix)
    if n == 0:
        return 0.0, "stdlib_exact"
    if n == 1:
        return abs(matrix[0][0]), "stdlib_exact"

    backend_label = "stdlib_exact" if n == 2 else "stdlib_power_iter"
    scale = max((abs(c) for row in matrix for c in row), default=0.0)
    if scale == 0.0:
        return 0.0, backend_label
    if not math.isfinite(scale):
        return math.nan, backend_label
    inv_scale = 1.0 / scale
    scaled = [[c * inv_scale for c in row] for row in matrix]

    if n == 2:
        s00, s01 = scaled[0][0], scaled[0][1]
        s10, s11 = scaled[1][0], scaled[1][1]
        # Exact eigenvalues of Hermitian A = S^H S = [[a, b], [conj(b), d]].
        a = (s00.real * s00.real + s00.imag * s00.imag) + (
            s10.real * s10.real + s10.imag * s10.imag
        )
        d = (s01.real * s01.real + s01.imag * s01.imag) + (
            s11.real * s11.real + s11.imag * s11.imag
        )
        b = s00.conjugate() * s01 + s10.conjugate() * s11
        b_sq = b.real * b.real + b.imag * b.imag
        diff = a - d
        lam_max = 0.5 * (a + d + math.sqrt(diff * diff + 4.0 * b_sq))
        return math.sqrt(max(0.0, lam_max)) * scale, "stdlib_exact"

    # Deterministic power iteration on A = S^H S using u = S v, w = S^H u.
    v = [complex(1.0 / (i + 1.0), 0.0) for i in range(n)]
    norm_v = math.sqrt(sum(c.real * c.real + c.imag * c.imag for c in v))
    v = [c / norm_v for c in v]

    sigma = 0.0
    for _ in range(_POWER_ITER_STEPS):
        u = [
            sum(scaled[r][c] * v[c] for c in range(n))
            for r in range(n)
        ]
        u_sq = sum(c.real * c.real + c.imag * c.imag for c in u)
        if u_sq <= 0.0 or not math.isfinite(u_sq):
            return (0.0 if u_sq <= 0.0 else math.nan), "stdlib_power_iter"
        sigma = math.sqrt(u_sq)
        w = [
            sum(scaled[r][c].conjugate() * u[r] for r in range(n))
            for c in range(n)
        ]
        w_sq = sum(c.real * c.real + c.imag * c.imag for c in w)
        if w_sq <= 0.0 or not math.isfinite(w_sq):
            break
        inv_w = 1.0 / math.sqrt(w_sq)
        v = [c * inv_w for c in w]
    return sigma * scale, "stdlib_power_iter"


def _max_sv(
    matrix: list[list[complex]],
    *,
    _np: Any = None,
    use_numpy: bool = True,
) -> tuple[float, str]:
    """Compute the spectral norm (largest singular value) of a complex square matrix.

    Uses ``numpy.linalg.svd`` when available and ``use_numpy`` is ``True``;
    otherwise uses :func:`_max_sv_stdlib`.
    """
    n = len(matrix)
    if n == 0:
        return 0.0, "stdlib_exact"
    if use_numpy:
        np_mod = _np if _np is not None else _try_numpy()
        if np_mod is not None:
            arr = np_mod.array(matrix, dtype=complex)
            sv = float(np_mod.linalg.svd(arr, compute_uv=False)[0])
            return sv, "numpy"
    return _max_sv_stdlib(matrix)


def _unit_mismatch_hint(freq_unit: str | None, f_max_raw: float | None) -> str | None:
    if not freq_unit or f_max_raw is None or not math.isfinite(f_max_raw):
        return None
    unit = freq_unit.upper()
    if unit == "HZ" and 0.0 < f_max_raw < 1000.0:
        return "hz_header_looks_like_ghz"
    if unit == "GHZ" and f_max_raw > 1e6:
        return "ghz_header_looks_like_hz"
    return None


def _is_complex_finite(val: complex) -> bool:
    return math.isfinite(val.real) and math.isfinite(val.imag)


def _base_payload() -> dict[str, Any]:
    return {
        "is_health_verdict": False,
        "derived": True,
        "not_a_solver_result": True,
    }


def _validate_diff_port_map(diff_port_map: str) -> str:
    if diff_port_map not in _DIFF_PORT_MAPS:
        allowed = ", ".join(sorted(_DIFF_PORT_MAPS))
        raise ValueError(
            f"unsupported diff_port_map: {diff_port_map!r} (expected one of: {allowed})"
        )
    return diff_port_map


def _mag_to_db(mag: float) -> float:
    return 20.0 * math.log10(max(mag, _DB_FLOOR_MAG))


def _mixed_mode_4port(
    matrix: list[list[complex]],
    diff_port_map: str = "12_34",
) -> list[list[complex]]:
    """Transform a 4x4 single-ended S-matrix into mixed-mode ``[D1, D2, C1, C2]``.

    Uses the real orthogonal (unitary) transform ``S_mm = M @ S_reordered @ M.T``
    so singular values are preserved identically.
    """
    _validate_diff_port_map(diff_port_map)
    if len(matrix) != 4 or any(len(row) != 4 for row in matrix):
        raise ValueError("expected a 4x4 S-matrix for mixed-mode transform")
    order = tuple(p - 1 for p in _DIFF_PORT_MAPS[diff_port_map])
    s_r = [[matrix[order[r]][order[c]] for c in range(4)] for r in range(4)]
    # tmp = M @ S_r
    tmp = [
        [
            sum(_MODE_MATRIX[r][k] * s_r[k][c] for k in range(4))
            for c in range(4)
        ]
        for r in range(4)
    ]
    # s_mm = tmp @ M.T
    return [
        [
            sum(tmp[r][k] * _MODE_MATRIX[c][k] for k in range(4))
            for c in range(4)
        ]
        for r in range(4)
    ]


def _radix2_fft_stdlib(buf: list[complex], *, inverse: bool = False) -> list[complex]:
    """Iterative radix-2 Cooley-Tukey FFT/IFFT over power-of-2 length."""
    n = len(buf)
    if n <= 1:
        return list(buf)
    if n & (n - 1):
        raise ValueError(f"FFT length must be a power of 2, got {n}")

    out = list(buf)
    # Bit-reversal permutation.
    j = 0
    for i in range(1, n):
        bit = n >> 1
        while j & bit:
            j ^= bit
            bit >>= 1
        j |= bit
        if i < j:
            out[i], out[j] = out[j], out[i]

    sign = 2.0 * math.pi if inverse else -2.0 * math.pi
    size = 2
    while size <= n:
        half = size >> 1
        angle = sign / size
        w_step = complex(math.cos(angle), math.sin(angle))
        for start in range(0, n, size):
            w = 1.0 + 0.0j
            for k in range(half):
                even = out[start + k]
                odd = w * out[start + k + half]
                out[start + k] = even + odd
                out[start + k + half] = even - odd
                w *= w_step
        size <<= 1

    if inverse:
        inv_n = 1.0 / n
        out = [val * inv_n for val in out]
    return out


def _empty_causality(skip_reason: str) -> dict[str, Any]:
    return {
        "checked": False,
        "skip_reason": skip_reason,
        "port_pair": None,
        "backend": None,
        "dc_extrapolated": False,
        "n_fft": None,
        "precursor_energy_ratio": None,
        "kk_residual": None,
        "non_causal_flag": False,
    }


def _interp_complex(freqs: list[float], vals: list[complex], target_f: float) -> complex:
    if target_f <= freqs[0]:
        return vals[0]
    if target_f >= freqs[-1]:
        return vals[-1]
    lo = 0
    hi = len(freqs) - 1
    while hi - lo > 1:
        mid = (lo + hi) >> 1
        if freqs[mid] <= target_f:
            lo = mid
        else:
            hi = mid
    f0, f1 = freqs[lo], freqs[hi]
    span = f1 - f0
    if span <= 0.0:
        return vals[lo]
    t = (target_f - f0) / span
    return vals[lo] + (vals[hi] - vals[lo]) * t


def _next_pow2(n: int) -> int:
    p = 1
    while p < n:
        p <<= 1
    return p


def _compute_causality_telemetry(
    *,
    parameter: str,
    n_points: int,
    non_finite_count: int,
    freq_monotonic_strict: bool,
    s21_series: list[tuple[float, complex]],
    s11_series: list[tuple[float, complex]],
    np_mod: Any,
) -> dict[str, Any]:
    """Compute windowed Hermitian-IFFT precursor ratio and Kramers-Kronig residual."""
    if parameter != "S":
        return _empty_causality("non_s_parameter")
    if n_points < _MIN_CAUSALITY_POINTS:
        return _empty_causality("insufficient_points")
    if non_finite_count > 0:
        return _empty_causality("non_finite_values")
    if not freq_monotonic_strict:
        return _empty_causality("non_monotonic_freq")

    if len(s21_series) >= _MIN_CAUSALITY_POINTS:
        port_pair = "S21"
        series = s21_series
    elif len(s11_series) >= _MIN_CAUSALITY_POINTS:
        port_pair = "S11"
        series = s11_series
    else:
        return _empty_causality("missing_s21_and_s11")

    freqs = [pt[0] for pt in series]
    vals = [pt[1] for pt in series]
    if not all(later > earlier for earlier, later in zip(freqs, freqs[1:], strict=False)):
        return _empty_causality("non_monotonic_freq")
    if freqs[0] < 0.0:
        return _empty_causality("negative_freq")

    dfs = [later - earlier for earlier, later in zip(freqs, freqs[1:], strict=False)]
    dfs_sorted = sorted(dfs)
    mid_idx = len(dfs_sorted) // 2
    if len(dfs_sorted) % 2 == 1:
        df_med = dfs_sorted[mid_idx]
    else:
        df_med = 0.5 * (dfs_sorted[mid_idx - 1] + dfs_sorted[mid_idx])
    if df_med <= 0.0 or not math.isfinite(df_med):
        return _empty_causality("non_uniform_freq")
    if any(abs(d - df_med) / df_med > _CAUSALITY_UNIFORM_TOL for d in dfs):
        return _empty_causality("non_uniform_freq")

    f_min = freqs[0]
    f_max = freqs[-1]
    if f_max <= f_min:
        return _empty_causality("zero_span_freq")

    dc_extrapolated = abs(f_min) > 1e-12 * df_med
    if dc_extrapolated:
        n_dc = max(1, round(f_min / df_med))
        ext_freqs = [0.0, *freqs]
        ext_vals = [complex(vals[0].real, 0.0), *vals]
        raw_half_bins = n_dc + len(freqs) - 1
    else:
        ext_freqs = freqs
        ext_vals = vals
        raw_half_bins = len(freqs) - 1

    max_half_bins = _MAX_HALF_BINS_NUMPY if np_mod is not None else _MAX_HALF_BINS_STDLIB
    # Choose power-of-2 half-spectrum size M so N_fft = 2*M is radix-2 friendly.
    m = min(max_half_bins, _next_pow2(max(16, raw_half_bins)))
    n_fft = 2 * m

    df_grid = f_max / m
    pos_spec = [_interp_complex(ext_freqs, ext_vals, k * df_grid) for k in range(m + 1)]
    pos_spec[0] = complex(pos_spec[0].real, 0.0)
    pos_spec[m] = complex(pos_spec[m].real, 0.0)

    # Half-Hann (Tukey upper 25%) taper to suppress Gibbs ringing.
    taper_start = int(0.75 * m)
    taper_len = max(1, m - taper_start)
    tapered = list(pos_spec)
    for k in range(taper_start, m + 1):
        w = 0.5 * (1.0 + math.cos(math.pi * (k - taper_start) / taper_len))
        tapered[k] = pos_spec[k] * w
    tapered[m] = complex(tapered[m].real, 0.0)

    s_full = [
        *tapered[:m],
        complex(tapered[m].real, 0.0),
        *(val.conjugate() for val in reversed(tapered[1:m])),
    ]

    # Real-even spectrum for Kramers-Kronig causal projection (exact Hilbert transform).
    r_full = [
        *(val.real + 0.0j for val in pos_spec[:m]),
        pos_spec[m].real + 0.0j,
        *(val.real + 0.0j for val in reversed(pos_spec[1:m])),
    ]

    if np_mod is not None:
        backend = "numpy_fft"
        h_arr = np_mod.fft.ifft(np_mod.asarray(s_full, dtype=complex)).real
        h_vals = [float(x) for x in h_arr]
        r_time = np_mod.fft.ifft(np_mod.asarray(r_full, dtype=complex))
        c_time = np_mod.zeros(n_fft, dtype=complex)
        c_time[0] = r_time[0]
        c_time[1:m] = 2.0 * r_time[1:m]
        c_time[m] = r_time[m]
        h_kk = np_mod.fft.fft(c_time)
        kk_im_pred = [float(h_kk[k].imag) for k in range(m + 1)]
    else:
        backend = "stdlib_dft"
        h_vals = [val.real for val in _radix2_fft_stdlib(s_full, inverse=True)]
        r_time = _radix2_fft_stdlib(r_full, inverse=True)
        c_time_list = [0.0j] * n_fft
        c_time_list[0] = r_time[0]
        for idx in range(1, m):
            c_time_list[idx] = 2.0 * r_time[idx]
        c_time_list[m] = r_time[m]
        h_kk_list = _radix2_fft_stdlib(c_time_list, inverse=False)
        kk_im_pred = [h_kk_list[k].imag for k in range(m + 1)]

    h_scale = max((abs(v) for v in h_vals), default=0.0)
    guard = max(4, n_fft // 32)
    acausal_end = max(m, n_fft - guard)
    if h_scale == 0.0:
        precursor_ratio = 0.0
    elif not math.isfinite(h_scale):
        precursor_ratio = math.nan
    else:
        inv_h = 1.0 / h_scale
        total_energy = sum((v * inv_h) ** 2 for v in h_vals)
        acausal_energy = sum((h_vals[idx] * inv_h) ** 2 for idx in range(m, acausal_end))
        precursor_ratio = acausal_energy / max(total_energy, 1e-30)

    kk_scale = max(
        max((abs(pos_spec[k]) for k in range(m + 1)), default=0.0),
        max((abs(kk_im_pred[k]) for k in range(m + 1)), default=0.0),
    )
    if kk_scale == 0.0:
        kk_residual = 0.0
    elif not math.isfinite(kk_scale):
        kk_residual = math.nan
    else:
        inv_kk = 1.0 / kk_scale
        kk_num = sum(((pos_spec[k].imag - kk_im_pred[k]) * inv_kk) ** 2 for k in range(m + 1))
        kk_den = sum(
            (pos_spec[k].real * inv_kk) ** 2 + (pos_spec[k].imag * inv_kk) ** 2
            for k in range(m + 1)
        )
        kk_residual = math.sqrt(kk_num / max(kk_den, 1e-30))

    precursor_ratio_r = round(precursor_ratio, 6) if math.isfinite(precursor_ratio) else None
    kk_residual_r = round(kk_residual, 6) if math.isfinite(kk_residual) else None
    non_causal_flag = bool(
        math.isfinite(precursor_ratio) and precursor_ratio > _PRECURSOR_RATIO_THRESHOLD
    )

    return {
        "checked": True,
        "skip_reason": None,
        "port_pair": port_pair,
        "backend": backend,
        "dc_extrapolated": dc_extrapolated,
        "n_fft": n_fft,
        "precursor_energy_ratio": precursor_ratio_r,
        "kk_residual": kk_residual_r,
        "non_causal_flag": non_causal_flag,
    }


def _finalize_flags(
    *,
    exceeds_unitary_bound: bool,
    asymmetric_matrix: bool,
    n_points: int,
    freq_monotonic_strict: bool,
    duplicate_freq_count: int,
    non_finite_count: int,
    unit_mismatch_hint: str | None,
    zero_offdiagonal_flag: bool,
    dc_extrapolation_risk: bool,
    non_causal_flag: bool = False,
) -> list[str]:
    flags: list[str] = []
    if exceeds_unitary_bound:
        flags.append("exceeds_unitary_bound")
    if asymmetric_matrix:
        flags.append("asymmetric_matrix")
    if n_points >= 2 and not freq_monotonic_strict:
        flags.append("non_monotonic_freq")
    if duplicate_freq_count > 0:
        flags.append("duplicate_freq")
    if non_finite_count > 0:
        flags.append("non_finite_values")
    if unit_mismatch_hint is not None:
        flags.append(unit_mismatch_hint)
    if zero_offdiagonal_flag:
        flags.append("zero_offdiagonal")
    if dc_extrapolation_risk:
        flags.append("dc_extrapolation_risk")
    if non_causal_flag:
        flags.append("non_causal_precursor_detected")
    return flags


class _SweepAccumulator:
    """Running physical-consistency telemetry accumulator across frequency points."""

    def __init__(
        self,
        *,
        n_ports: int | None,
        freq_unit: str | None,
        freq_multiplier: float,
        parameter: str = "S",
        data_format: str = "RI",
        use_numpy: bool = True,
        diff_port_map: str = "12_34",
    ) -> None:
        self.diff_port_map = _validate_diff_port_map(diff_port_map)
        self.n_ports = n_ports
        self.freq_unit = freq_unit.upper() if freq_unit else None
        self.freq_multiplier = freq_multiplier if freq_multiplier > 0 else 1.0
        self.parameter = (parameter or "S").upper()
        self.data_format = (data_format or "RI").upper()
        self._np = _try_numpy() if use_numpy else None
        self._use_numpy = use_numpy and (self._np is not None)

        self.finite_freqs_hz: list[float] = []
        self.f_max_raw: float | None = None
        self.non_finite_count = 0
        self.max_sv: float | None = None
        self.max_sv_at_hz: float | None = None
        self.svd_backend: str | None = None
        self.svd_points = 0
        self.max_recip_diff: float | None = None
        self.recip_at_hz: float | None = None
        self.saw_full_multiport = False
        self.all_offdiag_zero = True
        self.seen_max_port = 0

        # Causality series collection.
        self._s21_series: list[tuple[float, complex]] = []
        self._s11_series: list[tuple[float, complex]] = []

        # 4-port mixed-mode accumulators.
        self._mm_points = 0
        self._sdd11_min_db: float | None = None
        self._sdd21_max_db: float | None = None
        self._sdd21_min_db: float | None = None
        self._scc21_max_db: float | None = None
        self._sdc21_max_db: float | None = None
        self._scd21_max_db: float | None = None
        self._cmrr_min_db: float | None = None

    def add_point(self, freq_hz: float, by_ij: dict[tuple[int, int], complex], *, raw_freq: float | None = None) -> None:
        freq_finite = math.isfinite(freq_hz)
        if not freq_finite:
            self.non_finite_count += 1
        else:
            self.finite_freqs_hz.append(freq_hz)
            rf = raw_freq if raw_freq is not None else (freq_hz / self.freq_multiplier)
            if math.isfinite(rf) and (self.f_max_raw is None or rf > self.f_max_raw):
                self.f_max_raw = rf

        point_non_finite = False
        for (i, j), val in by_ij.items():
            if i > self.seen_max_port:
                self.seen_max_port = i
            if j > self.seen_max_port:
                self.seen_max_port = j
            if not _is_complex_finite(val):
                point_non_finite = True
        if point_non_finite:
            self.non_finite_count += 1

        if self.parameter != "S" or not by_ij:
            return

        size = self.n_ports or self.seen_max_port
        expected_full = size >= 2 and all(
            (r + 1, c + 1) in by_ij for r in range(size) for c in range(size)
        )
        if expected_full:
            self.saw_full_multiport = True
            if self.all_offdiag_zero:
                for r in range(size):
                    for c in range(size):
                        if r == c:
                            continue
                        val = by_ij[(r + 1, c + 1)]
                        if val != 0j:
                            self.all_offdiag_zero = False
                            break
                    if not self.all_offdiag_zero:
                        break

        # Reciprocity deviation across recorded symmetric pairs.
        if freq_finite:
            for (i, j), c1 in by_ij.items():
                if i >= j:
                    continue
                c2 = by_ij.get((j, i))
                if c2 is None:
                    continue
                if not (_is_complex_finite(c1) and _is_complex_finite(c2)):
                    continue
                diff = abs(c1 - c2)
                if self.max_recip_diff is None or diff > self.max_recip_diff:
                    self.max_recip_diff = diff
                    self.recip_at_hz = freq_hz

        # Causality series points (finite S21 / S11).
        if freq_finite:
            s21_val = by_ij.get((2, 1))
            if s21_val is not None and _is_complex_finite(s21_val):
                self._s21_series.append((freq_hz, s21_val))
            s11_val = by_ij.get((1, 1))
            if s11_val is not None and _is_complex_finite(s11_val):
                self._s11_series.append((freq_hz, s11_val))

        # Largest singular value over complete square S-matrix.
        is_square = size >= 1 and all(
            (r + 1, c + 1) in by_ij for r in range(size) for c in range(size)
        )
        if (
            is_square
            and freq_finite
            and not point_non_finite
            and self.svd_points < _MAX_SVD_POINTS
        ):
            matrix = [
                [by_ij[(r + 1, c + 1)] for c in range(size)]
                for r in range(size)
            ]
            sv, backend = _max_sv(matrix, _np=self._np, use_numpy=self._use_numpy)
            self.svd_backend = backend
            self.svd_points += 1
            if math.isfinite(sv) and (self.max_sv is None or sv > self.max_sv):
                self.max_sv = sv
                self.max_sv_at_hz = freq_hz

            if size == 4:
                s_mm = _mixed_mode_4port(matrix, self.diff_port_map)
                sdd11_db = _mag_to_db(abs(s_mm[0][0]))
                sdd21_mag = abs(s_mm[1][0])
                sdd21_db = _mag_to_db(sdd21_mag)
                scc21_db = _mag_to_db(abs(s_mm[3][2]))
                sdc21_mag = abs(s_mm[1][2])
                sdc21_db = _mag_to_db(sdc21_mag)
                scd21_mag = abs(s_mm[3][0])
                scd21_db = _mag_to_db(scd21_mag)
                cmrr_raw = 20.0 * math.log10(
                    max(sdd21_mag, _DB_FLOOR_MAG) / max(sdc21_mag, _DB_FLOOR_MAG)
                )
                cmrr_db = max(_CMRR_MIN_DB, min(_CMRR_MAX_DB, cmrr_raw))

                self._mm_points += 1
                if self._sdd11_min_db is None or sdd11_db < self._sdd11_min_db:
                    self._sdd11_min_db = sdd11_db
                if self._sdd21_max_db is None or sdd21_db > self._sdd21_max_db:
                    self._sdd21_max_db = sdd21_db
                if self._sdd21_min_db is None or sdd21_db < self._sdd21_min_db:
                    self._sdd21_min_db = sdd21_db
                if self._scc21_max_db is None or scc21_db > self._scc21_max_db:
                    self._scc21_max_db = scc21_db
                if self._sdc21_max_db is None or sdc21_db > self._sdc21_max_db:
                    self._sdc21_max_db = sdc21_db
                if self._scd21_max_db is None or scd21_db > self._scd21_max_db:
                    self._scd21_max_db = scd21_db
                if self._cmrr_min_db is None or cmrr_db < self._cmrr_min_db:
                    self._cmrr_min_db = cmrr_db

    def finalize(self) -> dict[str, Any]:
        freqs = self.finite_freqs_hz
        n_points = len(freqs)
        f_min_hz = min(freqs) if freqs else None
        f_max_hz = max(freqs) if freqs else None
        freq_monotonic_strict = (
            n_points >= 1
            and all(later > earlier for earlier, later in zip(freqs, freqs[1:], strict=False))
        )
        duplicate_freq_count = n_points - len(set(freqs))

        n_ports = self.n_ports if self.n_ports is not None else (self.seen_max_port or None)
        max_sv_rounded = round(self.max_sv, 6) if self.max_sv is not None else None
        passivity_margin = round(1.0 - self.max_sv, 6) if self.max_sv is not None else None
        exceeds_unitary_bound = bool(self.max_sv is not None and self.max_sv > _UNITARY_BOUND)

        if self.max_recip_diff is not None and self.max_recip_diff > 0.0:
            max_recip_db: float | None = round(20.0 * math.log10(self.max_recip_diff), 4)
            reciprocity_at_hz: float | None = self.recip_at_hz
        else:
            max_recip_db = None
            reciprocity_at_hz = None

        asymmetric_matrix = bool(
            n_ports is not None
            and n_ports >= 2
            and max_recip_db is not None
            and max_recip_db > _ASYMMETRY_DB_THRESHOLD
        )

        unit_hint = _unit_mismatch_hint(self.freq_unit, self.f_max_raw)
        zero_offdiag = bool(
            n_ports is not None
            and n_ports >= 2
            and self.saw_full_multiport
            and self.all_offdiag_zero
        )
        dc_risk = bool(f_min_hz is not None and f_min_hz > 0.0)

        causality = _compute_causality_telemetry(
            parameter=self.parameter,
            n_points=n_points,
            non_finite_count=self.non_finite_count,
            freq_monotonic_strict=freq_monotonic_strict,
            s21_series=self._s21_series,
            s11_series=self._s11_series,
            np_mod=self._np if self._use_numpy else None,
        )

        mixed_mode: dict[str, Any] | None = None
        if n_ports == 4 and self._mm_points > 0:
            mixed_mode = {
                "available": True,
                "diff_port_map": self.diff_port_map,
                "n_points": self._mm_points,
                "sdd11_min_db": round(self._sdd11_min_db, 4) if self._sdd11_min_db is not None else None,
                "sdd21_max_db": round(self._sdd21_max_db, 4) if self._sdd21_max_db is not None else None,
                "sdd21_min_db": round(self._sdd21_min_db, 4) if self._sdd21_min_db is not None else None,
                "scc21_max_db": round(self._scc21_max_db, 4) if self._scc21_max_db is not None else None,
                "sdc21_max_db": round(self._sdc21_max_db, 4) if self._sdc21_max_db is not None else None,
                "scd21_max_db": round(self._scd21_max_db, 4) if self._scd21_max_db is not None else None,
                "cmrr_min_db": round(self._cmrr_min_db, 4) if self._cmrr_min_db is not None else None,
                "derived": True,
                "not_a_solver_result": True,
            }

        flags = _finalize_flags(
            exceeds_unitary_bound=exceeds_unitary_bound,
            asymmetric_matrix=asymmetric_matrix,
            n_points=n_points,
            freq_monotonic_strict=freq_monotonic_strict,
            duplicate_freq_count=duplicate_freq_count,
            non_finite_count=self.non_finite_count,
            unit_mismatch_hint=unit_hint,
            zero_offdiagonal_flag=zero_offdiag,
            dc_extrapolation_risk=dc_risk,
            non_causal_flag=bool(causality["non_causal_flag"]),
        )

        out = _base_payload()
        out.update({
            "parameter": self.parameter,
            "n_ports": n_ports,
            "n_points": n_points,
            "f_min_hz": f_min_hz,
            "f_max_hz": f_max_hz,
            "freq_unit": self.freq_unit,
            "max_singular_value": max_sv_rounded,
            "max_sv_at_hz": self.max_sv_at_hz,
            "passivity_margin": passivity_margin,
            "exceeds_unitary_bound": exceeds_unitary_bound,
            "max_reciprocity_dev_db": max_recip_db,
            "reciprocity_at_hz": reciprocity_at_hz,
            "asymmetric_matrix": asymmetric_matrix,
            "freq_monotonic_strict": freq_monotonic_strict,
            "duplicate_freq_count": duplicate_freq_count,
            "non_finite_count": self.non_finite_count,
            "unit_mismatch_hint": unit_hint,
            "zero_offdiagonal_flag": zero_offdiag,
            "dc_extrapolation_risk": dc_risk,
            "causality": causality,
            "mixed_mode": mixed_mode,
            "flags": flags,
            "svd_backend": self.svd_backend,
        })
        return out


def _inspect_touchstone(
    path: Path,
    *,
    use_numpy: bool = True,
    diff_port_map: str = "12_34",
) -> dict[str, Any]:
    _validate_diff_port_map(diff_port_map)
    with open(path, "rb") as handle:
        raw = handle.read(_MAX_TOUCHSTONE_BYTES)
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    text = raw.decode("latin-1")

    hint = ports_from_name(path.name)
    parsed = parse_touchstone_stream(text, n_ports_hint=hint)
    info = info_from_parsed(parsed, name=path.name)

    if info.version_2:
        point_iter, meta = iter_points_2x(parsed)
        option = parsed["option"] or {}
        n_ports = meta.get("n_ports")
        freq_unit = meta.get("freq_unit") or option.get("freq_unit") or "GHZ"
        mult = float(meta.get("multiplier") or 1.0)
        parameter = str(option.get("parameter") or "S").upper()
        data_format = str(option.get("format") or "MA").upper()
        acc = _SweepAccumulator(
            n_ports=n_ports,
            freq_unit=freq_unit,
            freq_multiplier=mult,
            parameter=parameter,
            data_format=data_format,
            use_numpy=use_numpy,
            diff_port_map=diff_port_map,
        )
        if meta.get("assembled") and not meta.get("sparse"):
            for freq_hz, names, pairs in point_iter:
                by_ij: dict[tuple[int, int], complex] = {}
                for name, pair in zip(names, pairs, strict=True):
                    ij = _parse_s_name(name, n_ports_hint=n_ports)
                    if ij is None:
                        continue
                    cval = _complex(pair[0], pair[1], data_format)
                    if cval is not None:
                        by_ij[ij] = cval
                acc.add_point(freq_hz, by_ij)
        result = acc.finalize()
        result["file_format"] = "touchstone_2"
        return result

    n_ports = info.n_ports
    # Disambiguate Touchstone 1.x width collision (e.g. 2-port single-line width 9
    # vs 4-port wrapped width 9) when non-monotonic/duplicate frequencies confuse
    # the layout heuristic into guessing the wrapped port count.
    if (
        hint is not None
        and n_ports != hint
        and parsed["network_rows"]
        and all(len(row) == 1 + 2 * hint * hint for row in parsed["network_rows"])
    ):
        n_ports = hint
        info.n_ports = hint
        info.columns = 1 + 2 * hint * hint
        parsed["_filler_rows"] = False

    freq_unit = info.freq_unit or "GHZ"
    mult = float(info.freq_multiplier or 1.0)
    parameter = str(info.parameter or "S").upper()
    data_format = str(info.data_format or "MA").upper()
    acc = _SweepAccumulator(
        n_ports=n_ports,
        freq_unit=freq_unit,
        freq_multiplier=mult,
        parameter=parameter,
        data_format=data_format,
        use_numpy=use_numpy,
        diff_port_map=diff_port_map,
    )
    if n_ports is not None:
        point_iter, _noise = iter_points_1x(parsed, info)
        for freq_hz, names, pairs in point_iter:
            by_ij = {}
            for name, pair in zip(names, pairs, strict=True):
                ij = _parse_s_name(name, n_ports_hint=n_ports)
                if ij is None:
                    continue
                cval = _complex(pair[0], pair[1], data_format)
                if cval is not None:
                    by_ij[ij] = cval
            acc.add_point(freq_hz, by_ij)
    result = acc.finalize()
    result["file_format"] = "touchstone_1"
    return result


def _inspect_sparams_csv(
    path: Path,
    *,
    use_numpy: bool = True,
    diff_port_map: str = "12_34",
) -> dict[str, Any]:
    _validate_diff_port_map(diff_port_map)
    with _open_vna_text(path) as handle:
        dialect = detect_vna_csv_dialect_from_stream(handle)
        if dialect is None:
            raise ValueError(f"not a recognized S-parameter CSV: {path.name}")
        names = dialect.headers
        if not is_sparams_header(names):
            raise ValueError(f"header is not a recognized S-parameter CSV: {path.name}")

        freq_idx = -1
        freq_unit = "HZ"
        freq_scale = 1.0
        for idx, name in enumerate(names):
            parsed_f = parse_freq_column(name)
            if parsed_f is not None:
                freq_idx = idx
                freq_unit, freq_scale = parsed_f
                break
        if freq_idx < 0:
            raise ValueError(f"no unit-tagged frequency column in CSV: {path.name}")

        non_freq = [name for idx, name in enumerate(names) if idx != freq_idx]
        single_col = _infer_single_col(non_freq)
        hint = _infer_port_hint(non_freq)

        cols_by_ij: dict[tuple[int, int], dict[str, int]] = {}
        ports: set[int] = set()
        for idx, name in enumerate(names):
            if idx == freq_idx:
                continue
            parsed = parse_vna_column(name, n_ports_hint=hint, single_col=single_col)
            if parsed is None:
                continue
            kind, i, j = parsed
            cols_by_ij.setdefault((i, j), {})[kind] = idx
            ports.update((i, j))

        n_ports = max(ports) if ports else None
        acc = _SweepAccumulator(
            n_ports=n_ports,
            freq_unit=freq_unit,
            freq_multiplier=freq_scale,
            parameter="S",
            data_format="RI",
            use_numpy=use_numpy,
            diff_port_map=diff_port_map,
        )

        delim = dialect.delimiter
        rows_seen = 0
        for raw_line in handle:
            if rows_seen >= _MAX_CSV_ROWS:
                break
            if is_vna_end_marker(raw_line):
                break
            stripped = raw_line.strip()
            if not stripped or stripped.startswith("!"):
                continue
            cells = split_vna_row(raw_line, delim)
            if len(cells) <= freq_idx:
                continue
            try:
                raw_freq = _parse_vna_float(cells[freq_idx], delim)
            except ValueError:
                acc.non_finite_count += 1
                continue
            if not math.isfinite(raw_freq):
                acc.non_finite_count += 1
                continue
            freq_hz = raw_freq * freq_scale
            rows_seen += 1

            by_ij: dict[tuple[int, int], complex] = {}
            for ij, kind_map in cols_by_ij.items():
                try:
                    if "re" in kind_map and "im" in kind_map:
                        ri, ii = kind_map["re"], kind_map["im"]
                        if ri >= len(cells) or ii >= len(cells):
                            continue
                        re_v = _parse_vna_float(cells[ri], delim)
                        im_v = _parse_vna_float(cells[ii], delim)
                        by_ij[ij] = complex(re_v, im_v)
                    elif "db" in kind_map:
                        di = kind_map["db"]
                        if di >= len(cells):
                            continue
                        db_v = _parse_vna_float(cells[di], delim)
                        if "ang_deg" in kind_map and kind_map["ang_deg"] < len(cells):
                            ang = _parse_vna_float(cells[kind_map["ang_deg"]], delim)
                            cval = _complex(db_v, ang, "DB")
                            by_ij[ij] = cval if cval is not None else complex(math.nan, math.nan)
                        elif "ang_rad" in kind_map and kind_map["ang_rad"] < len(cells):
                            ang_deg = math.degrees(_parse_vna_float(cells[kind_map["ang_rad"]], delim))
                            cval = _complex(db_v, ang_deg, "DB")
                            by_ij[ij] = cval if cval is not None else complex(math.nan, math.nan)
                        elif math.isfinite(db_v):
                            try:
                                by_ij[ij] = complex(10.0 ** (db_v / 20.0), 0.0)
                            except OverflowError:
                                by_ij[ij] = complex(math.nan, math.nan)
                        elif math.isinf(db_v) and db_v < 0:
                            by_ij[ij] = 0j
                        else:
                            by_ij[ij] = complex(math.nan, math.nan)
                    elif "mag" in kind_map:
                        mi = kind_map["mag"]
                        if mi >= len(cells):
                            continue
                        mag_v = _parse_vna_float(cells[mi], delim)
                        if "ang_deg" in kind_map and kind_map["ang_deg"] < len(cells):
                            ang = _parse_vna_float(cells[kind_map["ang_deg"]], delim)
                            cval = _complex(mag_v, ang, "MA")
                            by_ij[ij] = cval if cval is not None else complex(math.nan, math.nan)
                        elif "ang_rad" in kind_map and kind_map["ang_rad"] < len(cells):
                            ang_deg = math.degrees(_parse_vna_float(cells[kind_map["ang_rad"]], delim))
                            cval = _complex(mag_v, ang_deg, "MA")
                            by_ij[ij] = cval if cval is not None else complex(math.nan, math.nan)
                        else:
                            by_ij[ij] = complex(mag_v, 0.0)
                except ValueError:
                    acc.non_finite_count += 1
                    continue

            acc.add_point(freq_hz, by_ij, raw_freq=raw_freq)

    result = acc.finalize()
    result["file_format"] = "sparams_csv"
    return result


def inspect_sparam_file(
    path: Path | str,
    *,
    use_numpy: bool = True,
    diff_port_map: str = "12_34",
) -> dict[str, Any]:
    """Inspect a Touchstone (``.sNp``/``.ts``) or VNA/openEMS CSV S-parameter file.

    Returns factual numeric consistency telemetry with ``is_health_verdict=False``,
    ``derived=True``, and ``not_a_solver_result=True``.
    """
    _validate_diff_port_map(diff_port_map)
    file_path = Path(path)
    ext = file_path.suffix.lstrip(".").lower()
    if _is_touchstone_ext(ext) or ext == "ts":
        return _inspect_touchstone(file_path, use_numpy=use_numpy, diff_port_map=diff_port_map)
    if ext == "csv":
        return _inspect_sparams_csv(file_path, use_numpy=use_numpy, diff_port_map=diff_port_map)
    raise ValueError(f"unsupported S-parameter file extension: {file_path.suffix!r}")


def _telemetry_from_indexed_fields(asset: dict[str, Any], rel_path: str | None) -> dict[str, Any]:
    fields = asset.get("fields") or {}
    derived = fields.get("derived") if isinstance(fields.get("derived"), dict) else {}
    quality = derived.get("quality") if isinstance(derived.get("quality"), dict) else {}

    def _pick_float(*sources: Any) -> float | None:
        for val in sources:
            if isinstance(val, bool) or val is None:
                continue
            try:
                num = float(val)
            except (TypeError, ValueError):
                continue
            if math.isfinite(num):
                return num
        return None

    n_ports = fields.get("n_ports")
    n_points = fields.get("n_points") or fields.get("n_points_recorded")
    f_min_hz = _pick_float(fields.get("f_min_hz"))
    f_max_hz = _pick_float(fields.get("f_max_hz"))
    freq_unit = fields.get("freq_unit")
    max_sv = _pick_float(quality.get("max_singular_value"), fields.get("max_singular_value"))
    max_sv_at_hz = _pick_float(quality.get("max_sv_at_hz"), fields.get("max_sv_at_hz"))
    passivity_margin = round(1.0 - max_sv, 6) if max_sv is not None else None
    exceeds_unitary = bool(max_sv is not None and max_sv > _UNITARY_BOUND)

    recip_db = _pick_float(
        quality.get("reciprocity_dev_db"),
        fields.get("reciprocity_dev_db"),
        fields.get("max_reciprocity_dev_db"),
    )
    recip_at_hz = _pick_float(quality.get("reciprocity_at_hz"), fields.get("reciprocity_at_hz"))
    asymmetric = bool(
        isinstance(n_ports, int)
        and n_ports >= 2
        and recip_db is not None
        and recip_db > _ASYMMETRY_DB_THRESHOLD
    )
    zero_offdiag = bool(fields.get("offdiagonal_all_zero"))
    dc_risk = bool(f_min_hz is not None and f_min_hz > 0.0)

    flags = _finalize_flags(
        exceeds_unitary_bound=exceeds_unitary,
        asymmetric_matrix=asymmetric,
        n_points=int(n_points) if isinstance(n_points, int) else 0,
        freq_monotonic_strict=True,
        duplicate_freq_count=0,
        non_finite_count=0,
        unit_mismatch_hint=None,
        zero_offdiagonal_flag=zero_offdiag,
        dc_extrapolation_risk=dc_risk,
    )

    out = _base_payload()
    out.update({
        "source": "indexed_fields",
        "asset_id": asset.get("asset_id"),
        "rel_path": rel_path,
        "parameter": fields.get("parameter") or "S",
        "n_ports": n_ports,
        "n_points": n_points,
        "f_min_hz": f_min_hz,
        "f_max_hz": f_max_hz,
        "freq_unit": freq_unit,
        "max_singular_value": round(max_sv, 6) if max_sv is not None else None,
        "max_sv_at_hz": max_sv_at_hz,
        "passivity_margin": passivity_margin,
        "exceeds_unitary_bound": exceeds_unitary,
        "max_reciprocity_dev_db": round(recip_db, 4) if recip_db is not None else None,
        "reciprocity_at_hz": recip_at_hz,
        "asymmetric_matrix": asymmetric,
        "freq_monotonic_strict": None,
        "duplicate_freq_count": None,
        "non_finite_count": None,
        "unit_mismatch_hint": None,
        "zero_offdiagonal_flag": zero_offdiag,
        "dc_extrapolation_risk": dc_risk,
        "causality": _empty_causality("file_unavailable_offline"),
        "mixed_mode": None,
        "flags": flags,
        "svd_backend": None,
    })
    return out


def inspect_sparam_asset(
    store: Store,
    asset_id: str,
    *,
    use_numpy: bool = True,
    diff_port_map: str = "12_34",
) -> dict[str, Any]:
    """Inspect an indexed S-parameter asset, preferring its file on disk.

    Validates that every linked file path resolves strictly inside its
    registered root directory, rejecting path traversal attempts with
    ``ValueError``. Falls back to indexed ``fields_json`` telemetry when the
    file is absent or offline.
    """
    _validate_diff_port_map(diff_port_map)
    asset = store.get_asset(asset_id)
    if asset is None:
        raise KeyError(f"asset not found: {asset_id}")

    rows = store.conn.execute(
        "SELECT f.rel_path, r.name AS root_name, r.path AS root_path "
        "FROM file_assets fa "
        "JOIN files f ON f.file_id = fa.file_id "
        "JOIN roots r ON r.id = f.root_id "
        "WHERE fa.asset_id = ? AND f.status != ? "
        "ORDER BY f.rel_path",
        (asset_id, STATUS_MISSING),
    ).fetchall()

    first_rel_path: str | None = None
    for row in rows:
        rel_path = str(row["rel_path"] or "")
        if first_rel_path is None and rel_path:
            first_rel_path = rel_path
        if "\x00" in rel_path:
            raise ValueError("invalid path containing null byte")
        root_resolved = Path(str(row["root_path"])).resolve()
        resolved = (root_resolved / rel_path).resolve()
        if not resolved.is_relative_to(root_resolved):
            raise ValueError(f"path traversal rejected for asset {asset_id}: {rel_path!r}")

        ext = resolved.suffix.lstrip(".").lower()
        if resolved.is_file() and (_is_touchstone_ext(ext) or ext in ("ts", "csv")):
            report = inspect_sparam_file(
                resolved,
                use_numpy=use_numpy,
                diff_port_map=diff_port_map,
            )
            report["source"] = "file"
            report["asset_id"] = asset_id
            report["rel_path"] = rel_path
            report["root"] = str(row["root_name"])
            return report

    return _telemetry_from_indexed_fields(asset, first_rel_path)
