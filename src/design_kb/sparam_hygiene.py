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
    if n == 2:
        s00, s01 = matrix[0][0], matrix[0][1]
        s10, s11 = matrix[1][0], matrix[1][1]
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
        return math.sqrt(max(0.0, lam_max)), "stdlib_exact"

    # Deterministic power iteration on A = S^H S using u = S v, w = S^H u.
    v = [complex(1.0 / (i + 1.0), 0.0) for i in range(n)]
    norm_v = math.sqrt(sum(c.real * c.real + c.imag * c.imag for c in v))
    v = [c / norm_v for c in v]

    sigma = 0.0
    for _ in range(_POWER_ITER_STEPS):
        u = [
            sum(matrix[r][c] * v[c] for c in range(n))
            for r in range(n)
        ]
        u_sq = sum(c.real * c.real + c.imag * c.imag for c in u)
        if u_sq <= 0.0 or not math.isfinite(u_sq):
            return (0.0 if u_sq <= 0.0 else math.nan), "stdlib_power_iter"
        sigma = math.sqrt(u_sq)
        w = [
            sum(matrix[r][c].conjugate() * u[r] for r in range(n))
            for c in range(n)
        ]
        w_sq = sum(c.real * c.real + c.imag * c.imag for c in w)
        if w_sq <= 0.0 or not math.isfinite(w_sq):
            break
        inv_w = 1.0 / math.sqrt(w_sq)
        v = [c * inv_w for c in w]
    return sigma, "stdlib_power_iter"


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
    ) -> None:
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
            "flags": flags,
            "svd_backend": self.svd_backend,
        })
        return out


def _inspect_touchstone(path: Path, *, use_numpy: bool = True) -> dict[str, Any]:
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


def _inspect_sparams_csv(path: Path, *, use_numpy: bool = True) -> dict[str, Any]:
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
                            by_ij[ij] = complex(10.0 ** (db_v / 20.0), 0.0)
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


def inspect_sparam_file(path: Path | str, *, use_numpy: bool = True) -> dict[str, Any]:
    """Inspect a Touchstone (``.sNp``/``.ts``) or VNA/openEMS CSV S-parameter file.

    Returns factual numeric consistency telemetry with ``is_health_verdict=False``,
    ``derived=True``, and ``not_a_solver_result=True``.
    """
    file_path = Path(path)
    ext = file_path.suffix.lstrip(".").lower()
    if _is_touchstone_ext(ext) or ext == "ts":
        return _inspect_touchstone(file_path, use_numpy=use_numpy)
    if ext == "csv":
        return _inspect_sparams_csv(file_path, use_numpy=use_numpy)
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
        "flags": flags,
        "svd_backend": None,
    })
    return out


def inspect_sparam_asset(store: Store, asset_id: str, *, use_numpy: bool = True) -> dict[str, Any]:
    """Inspect an indexed S-parameter asset, preferring its file on disk.

    Validates that every linked file path resolves strictly inside its
    registered root directory, rejecting path traversal attempts with
    ``ValueError``. Falls back to indexed ``fields_json`` telemetry when the
    file is absent or offline.
    """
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
            report = inspect_sparam_file(resolved, use_numpy=use_numpy)
            report["source"] = "file"
            report["asset_id"] = asset_id
            report["rel_path"] = rel_path
            report["root"] = str(row["root_name"])
            return report

    return _telemetry_from_indexed_fields(asset, first_rel_path)
