"""First-order guided-wavelength & Buckingham-Pi dimensionless analog search.

Projects recorded geometric design parameters into dimensionless ratios:

- Propagation-length ratios: ``L / lambda_g`` using either first-order
  ``lambda_g = c / (f0 * sqrt(er))`` or Hammerstad-Jensen / Kirschning-Jansen
  dispersive ``eps_eff``.
- Transverse width/gap ratios: ``W / h`` (or ``gap / h``), normalized by
  substrate thickness ``h_mm`` (constant-Z0 Hammerstad-Jensen scaling on width
  parameters when ``er`` changes).

Enforces fail-closed NDA isolation via :func:`design_kb.nda.nda_asset_ids`.
Pure Python standard library only. Every derived value carries ``derived=True``
and ``not_a_solver_result=True``.
"""

from __future__ import annotations

import json
import math
import re
import statistics
from collections.abc import Mapping
from typing import Any

from ..nda import nda_asset_ids
from ..store import Store

SCHEMA = "dkb.dimensionless.v1"
SCHEMA_V2 = "dkb.dimensionless.v2"
DERIVED_METHOD = "first_order_guided_wavelength_invariant_v1"
DERIVED_METHOD_PI = "buckingham_pi_hj_kj_dispersive_v2"
_C_MM_GHZ = 299.792458
_MU0 = 4.0e-7 * math.pi
_COPPER_SIGMA = 5.8e7  # S/m nominal annealed copper
_ETA0_OHM = 119.9169832 * math.pi

_SOLVER_WARNING = (
    "Dimensionless ratios and projected dimensions are first-order guided-wavelength estimates, "
    "not a full-wave solver result; every projected starting dimension must be verified in an EM solver."
)

DEFAULT_SUBSTRATE_TABLE: dict[str, dict[str, float]] = {
    "ro4350b": {"er": 3.66, "h_mm": 0.508},
    "rogers4350b": {"er": 3.66, "h_mm": 0.508},
    "ro4003c": {"er": 3.55, "h_mm": 0.508},
    "fr4": {"er": 4.4, "h_mm": 1.6},
    "fr-4": {"er": 4.4, "h_mm": 1.6},
    "rt5880": {"er": 2.2, "h_mm": 0.508},
    "ro5880": {"er": 2.2, "h_mm": 0.508},
    "alumina": {"er": 9.8, "h_mm": 0.635},
    "taconic_rf35": {"er": 3.5, "h_mm": 0.508},
}

_REAL_SOLVERS = frozenset({
    "hfss", "openems", "ads", "comsol", "elmer", "cst", "sonnet", "palace",
    "helm", "rfauto-helm",
})

_H_IN_NAME = re.compile(r"_h(\d+(?:\.\d+)?)(?:mm)?$", re.IGNORECASE)
_INLINE_ER = re.compile(r"(?:^|[,\s;])(?:er|eps_r|epr)\s*=\s*([0-9]+(?:\.[0-9]+)?)", re.IGNORECASE)
_INLINE_H = re.compile(r"(?:^|[,\s;])(?:h_mm|h)\s*=\s*([0-9]+(?:\.[0-9]+)?)", re.IGNORECASE)
_BAND_RANGE = re.compile(
    r"([0-9]+(?:\.[0-9]+)?)\s*[-–~]\s*([0-9]+(?:\.[0-9]+)?)\s*(ghz|mhz|khz|hz)?",
    re.IGNORECASE,
)
_BAND_SINGLE = re.compile(
    r"^\s*([0-9]+(?:\.[0-9]+)?)\s*(ghz|mhz|khz|hz)?\s*$",
    re.IGNORECASE,
)

_WIDTH_GAP_SUBSTRINGS = ("width", "gap", "slot", "space", "sep", "_w", "w_", "_s", "s_")
_WIDTH_GAP_EXCLUDES = ("loss", "bias", "s11", "s21")
_WIDTH_BARE = re.compile(r"^w\d*$", re.IGNORECASE)
_LENGTH_SUBSTRINGS = ("len", "length", "arm", "stub", "radius", "pitch", "l_")
_LENGTH_SUFFIXES = ("_l", "_len", "_mm")
_LENGTH_BARE = re.compile(r"^l\d*$", re.IGNORECASE)
_NON_GEOM_KEYS = frozenset({
    "h_mm", "h", "er", "eps_r", "epr", "tan_d", "tand", "loss_tan",
    "f0_ghz", "f_min_ghz", "f_max_ghz", "f_min_hz", "f_max_hz",
    "metal_t", "t_mm", "thickness", "sub_h", "sub_h_mm", "substrate_h",
    "substrate_h_mm", "freq_ghz", "freq_hz", "bw_pct", "n_ports",
})
_NON_GEOM_SUFFIXES = ("_db", "_ghz", "_mhz", "_khz", "_hz", "_deg", "_rad", "_ohm")


def _pos_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num) or num <= 0.0:
        return None
    return num


def _norm_key(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", text.lower())


def _family_matches(left: str, right: str) -> bool:
    a = _norm_key(left or "")
    b = _norm_key(right or "")
    if not a or not b:
        return False
    if a == b:
        return True
    return len(a) >= 3 and len(b) >= 3 and (a.startswith(b) or b.startswith(a))


def _unit_to_ghz(value: float, unit: str | None) -> float:
    if not unit:
        return value
    low = unit.lower()
    if low == "mhz":
        return value * 1e-3
    if low == "khz":
        return value * 1e-6
    if low == "hz":
        return value * 1e-9
    return value


def _parse_inline_substrate(raw: str) -> tuple[float | None, float | None]:
    er_match = _INLINE_ER.search(raw)
    h_match = _INLINE_H.search(raw)
    er = _pos_float(er_match.group(1)) if er_match else None
    h_mm = _pos_float(h_match.group(1)) if h_match else None
    return er, h_mm


def _lookup_substrate_table(
    name: str,
    table: Mapping[str, Mapping[str, float]],
) -> tuple[float | None, float | None]:
    raw_low = name.strip().lower()
    material = _H_IN_NAME.sub("", raw_low)
    normalized: dict[str, Mapping[str, float]] = {}
    for key, entry in sorted(table.items(), key=lambda kv: str(kv[0]).lower()):
        if not isinstance(entry, Mapping):
            continue
        k_low = str(key).strip().lower()
        normalized.setdefault(k_low, entry)
        normalized.setdefault(_norm_key(k_low), entry)
    for candidate in (raw_low, material, _norm_key(raw_low), _norm_key(material)):
        if candidate and candidate in normalized:
            entry = normalized[candidate]
            return _pos_float(entry.get("er")), _pos_float(entry.get("h_mm"))
    return None, None


def resolve_substrate_constants(
    substrate: Any,
    *,
    er: float | None = None,
    h_mm: float | None = None,
    substrate_table: Mapping[str, Mapping[str, float]] | None = None,
) -> tuple[float | None, float | None, str | None]:
    """Resolve ``(er, h_mm, source)`` from recorded values, inline strings, overrides, or defaults."""
    resolved_er = _pos_float(er)
    resolved_h = _pos_float(h_mm)
    sources: list[str] = []
    if resolved_er is not None or resolved_h is not None:
        sources.append("recorded")

    name: str | None = None
    if isinstance(substrate, Mapping):
        if resolved_er is None:
            cand_er = _pos_float(substrate.get("er"))
            if cand_er is not None:
                resolved_er = cand_er
                sources.append("recorded_dict")
        if resolved_h is None:
            cand_h = _pos_float(substrate.get("h_mm"))
            if cand_h is not None:
                resolved_h = cand_h
                sources.append("recorded_dict")
        raw_name = substrate.get("name") or substrate.get("material")
        if isinstance(raw_name, str) and raw_name.strip():
            name = raw_name.strip()
    elif isinstance(substrate, str) and substrate.strip():
        name = substrate.strip()

    if name:
        inline_er, inline_h = _parse_inline_substrate(name)
        if resolved_er is None and inline_er is not None:
            resolved_er = inline_er
            sources.append("inline_string")
        if resolved_h is None and inline_h is not None:
            resolved_h = inline_h
            sources.append("inline_string")

        suffix_h_match = _H_IN_NAME.search(name)
        suffix_h = _pos_float(suffix_h_match.group(1)) if suffix_h_match else None

        if substrate_table and (resolved_er is None or resolved_h is None):
            tab_er, tab_h = _lookup_substrate_table(name, substrate_table)
            if resolved_er is None and tab_er is not None:
                resolved_er = tab_er
                sources.append("substrate_table")
            if resolved_h is None and suffix_h is not None:
                resolved_h = suffix_h
                sources.append("name_thickness_suffix")
            elif resolved_h is None and tab_h is not None:
                resolved_h = tab_h
                sources.append("substrate_table")

        if resolved_h is None and suffix_h is not None:
            resolved_h = suffix_h
            sources.append("name_thickness_suffix")

        if resolved_er is None or resolved_h is None:
            def_er, def_h = _lookup_substrate_table(name, DEFAULT_SUBSTRATE_TABLE)
            if resolved_er is None and def_er is not None:
                resolved_er = def_er
                sources.append("default_substrate_table")
            if resolved_h is None and def_h is not None:
                resolved_h = def_h
                sources.append("default_substrate_table")

    dedup_sources = list(dict.fromkeys(sources))
    return resolved_er, resolved_h, ("+".join(dedup_sources) if dedup_sources else None)


def _is_width_gap_key(key_low: str) -> bool:
    if key_low in _NON_GEOM_KEYS or key_low.endswith(_NON_GEOM_SUFFIXES):
        return False
    if any(bad in key_low for bad in _WIDTH_GAP_EXCLUDES):
        return False
    if _WIDTH_BARE.match(key_low):
        return True
    return any(cue in key_low for cue in _WIDTH_GAP_SUBSTRINGS)


def _is_length_key(key_low: str) -> bool:
    if key_low in _NON_GEOM_KEYS or key_low.endswith(_NON_GEOM_SUFFIXES):
        return False
    if any(bad in key_low for bad in _WIDTH_GAP_EXCLUDES):
        return False
    if _LENGTH_BARE.match(key_low):
        return True
    if any(cue in key_low for cue in _LENGTH_SUBSTRINGS):
        return True
    return key_low.endswith(_LENGTH_SUFFIXES)


def compute_invariants(
    params: Mapping[str, Any],
    *,
    f0_ghz: float | None,
    er: float | None,
    h_mm: float | None = None,
) -> dict[str, Any]:
    """Compute first-order guided-wavelength dimensionless ratios for numeric geometry params."""
    f0 = _pos_float(f0_ghz)
    er_val = _pos_float(er)
    h_val = _pos_float(h_mm)
    lambda_0_raw = (_C_MM_GHZ / f0) if f0 is not None else None
    lambda_g_raw = (
        lambda_0_raw / math.sqrt(er_val) if (lambda_0_raw is not None and er_val is not None) else None
    )

    length_over_lambda_g: dict[str, float] = {}
    width_over_h: dict[str, float] = {}
    if isinstance(params, Mapping):
        for raw_key, raw_val in sorted(params.items(), key=lambda kv: str(kv[0])):
            val = _pos_float(raw_val)
            if val is None:
                continue
            key = str(raw_key)
            key_low = key.lower()
            if _is_width_gap_key(key_low):
                if h_val is not None:
                    width_over_h[key] = round(val / h_val, 6)
            elif _is_length_key(key_low) and lambda_g_raw is not None:
                length_over_lambda_g[key] = round(val / lambda_g_raw, 6)

    return {
        "schema": SCHEMA,
        "derived": True,
        "not_a_solver_result": True,
        "derived_method": DERIVED_METHOD,
        "f0_ghz": f0,
        "er": er_val,
        "h_mm": h_val,
        "lambda_0_mm": round(lambda_0_raw, 6) if lambda_0_raw is not None else None,
        "lambda_g_mm": round(lambda_g_raw, 6) if lambda_g_raw is not None else None,
        "length_over_lambda_g": length_over_lambda_g,
        "width_over_h": width_over_h,
        "warning": _SOLVER_WARNING,
    }


def hammerstad_jensen_eps_eff(u: float, er: float) -> float:
    """Static microstrip effective permittivity via Hammerstad-Jensen (1980), pure stdlib."""
    u_val = _pos_float(u)
    er_val = _pos_float(er)
    if u_val is None or er_val is None:
        raise ValueError(f"u=W/h and er must be finite positive numbers, got u={u!r}, er={er!r}")
    if er_val <= 1.0:
        return 1.0
    if u_val > 1e70:
        return er_val
    u_sq = (u_val / 52.0) ** 2
    u4 = u_val**4
    num = u4 + u_sq
    if num <= 0.0:
        return 0.5 * (er_val + 1.0)
    a_u = (
        1.0
        + (1.0 / 49.0) * math.log(num / (u4 + 0.432))
        + (1.0 / 18.7) * math.log(1.0 + (u_val / 18.1) ** 3)
    )
    b_er = 0.564 * ((er_val - 0.9) / (er_val + 3.0)) ** 0.053
    return 0.5 * (er_val + 1.0) + 0.5 * (er_val - 1.0) * (1.0 + 10.0 / u_val) ** (-a_u * b_er)


def hammerstad_jensen_z0(u: float, er: float) -> float:
    """Static microstrip characteristic impedance Z0 (ohm) via Hammerstad-Jensen (1980)."""
    u_val = _pos_float(u)
    er_val = _pos_float(er)
    if u_val is None or er_val is None:
        raise ValueError(f"u=W/h and er must be finite positive numbers, got u={u!r}, er={er!r}")
    eps_eff = hammerstad_jensen_eps_eff(u_val, er_val)
    ratio = 30.666 / u_val
    exp_arg = -(ratio**0.7528) if ratio < 1e10 else -math.inf
    f_u = 6.0 + (2.0 * math.pi - 6.0) * math.exp(exp_arg)
    hypot_term = math.hypot(1.0, 2.0 / u_val)
    log_arg = f_u / u_val + hypot_term
    if not math.isfinite(log_arg) or log_arg <= 0.0:
        raise ValueError(f"u={u!r} is out of numeric range for Hammerstad-Jensen Z0")
    z_air = (_ETA0_OHM / (2.0 * math.pi)) * math.log(log_arg)
    return z_air / math.sqrt(eps_eff)


def hammerstad_jensen_u_for_z0(z0_ohm: float, er: float) -> float:
    """Invert Hammerstad-Jensen ``Z0(u, er)`` for ``u = W/h`` via monotone bisection in log-space."""
    z_target = _pos_float(z0_ohm)
    er_val = _pos_float(er)
    if z_target is None or er_val is None:
        raise ValueError(f"z0_ohm and er must be finite positive numbers, got z0={z0_ohm!r}, er={er!r}")
    lo_log = math.log(1e-4)
    hi_log = math.log(1e3)
    if z_target >= hammerstad_jensen_z0(math.exp(lo_log), er_val):
        return math.exp(lo_log)
    if z_target <= hammerstad_jensen_z0(math.exp(hi_log), er_val):
        return math.exp(hi_log)
    for _ in range(80):
        mid_log = 0.5 * (lo_log + hi_log)
        z_mid = hammerstad_jensen_z0(math.exp(mid_log), er_val)
        if z_mid > z_target:
            lo_log = mid_log
        else:
            hi_log = mid_log
        if abs(z_mid - z_target) <= 1e-10 * z_target:
            return math.exp(mid_log)
    return math.exp(0.5 * (lo_log + hi_log))


def hammerstad_jensen_scale_u(src_u: float, src_er: float, target_er: float) -> tuple[float, float]:
    """Scale ``u = W/h`` from ``src_er`` to ``target_er`` holding microstrip ``Z0`` constant."""
    u_val = _pos_float(src_u)
    s_er = _pos_float(src_er)
    t_er = _pos_float(target_er)
    if u_val is None or s_er is None or t_er is None:
        raise ValueError("src_u, src_er, and target_er must be finite positive numbers")
    z0_src = hammerstad_jensen_z0(u_val, s_er)
    if abs(t_er - s_er) <= 1e-12:
        return u_val, z0_src
    return hammerstad_jensen_u_for_z0(z0_src, t_er), z0_src


def kirschning_jansen_eps_eff(u: float, er: float, f_ghz: float, h_mm: float) -> float:
    """Dispersive microstrip effective permittivity via Kirschning-Jansen (1982), pure stdlib."""
    u_val = _pos_float(u)
    er_val = _pos_float(er)
    f_val = _pos_float(f_ghz)
    h_val = _pos_float(h_mm)
    if u_val is None or er_val is None or f_val is None or h_val is None:
        raise ValueError("u, er, f_ghz, and h_mm must all be finite positive numbers")
    eps_0 = hammerstad_jensen_eps_eff(u_val, er_val)
    if er_val <= 1.0:
        return 1.0
    fh = f_val * h_val
    if not math.isfinite(fh):
        return er_val
    p1 = (
        0.27488
        + (0.6315 + 0.525 / ((1.0 + 0.0157 * fh) ** 20 if fh < 1e15 else math.inf)) * u_val
        - 0.065683 * math.exp(-max(-50.0, min(50.0, 8.7513 * u_val)))
    )
    p2 = 0.33622 * (1.0 - math.exp(-max(-50.0, min(50.0, 0.03442 * er_val))))
    fh_scaled = fh / 38.7
    arg_inner = min(50.0, fh_scaled**4.97) if fh_scaled < 1e10 else 50.0
    p3 = 0.0363 * math.exp(-min(50.0, 4.6 * u_val)) * (1.0 - math.exp(-arg_inner))
    er_scaled = er_val / 15.916
    arg_p4 = min(50.0, er_scaled**8) if er_scaled < 1e6 else 50.0
    p4 = 1.0 + 2.751 * (1.0 - math.exp(-arg_p4))
    base_f = (0.1844 + p3 * p4) * fh
    if not math.isfinite(base_f) or base_f <= 0.0:
        return eps_0 if base_f <= 0.0 else er_val
    try:
        p_f = max(0.0, p1 * p2 * (base_f**1.5763))
    except OverflowError:
        return er_val
    if not math.isfinite(p_f):
        return er_val
    return er_val - (er_val - eps_0) / (1.0 + p_f)


def copper_skin_depth_mm(f_ghz: float, sigma_s_m: float = _COPPER_SIGMA) -> float:
    """Classical conductor skin depth in mm for frequency ``f_ghz`` and conductivity ``sigma_s_m``."""
    f_val = _pos_float(f_ghz)
    sig = _pos_float(sigma_s_m)
    if f_val is None or sig is None:
        raise ValueError("f_ghz and sigma_s_m must be finite positive numbers")
    return 1000.0 / math.sqrt(math.pi * (f_val * 1e9) * _MU0 * sig)


_CANONICAL_WIDTH_PRIORITY: tuple[str, ...] = (
    "w_mm", "w", "trace_w_mm", "trace_w", "line_w_mm", "line_w",
    "feed_w_mm", "feed_w", "width_mm", "width",
)
_GAP_ONLY_CUES: tuple[str, ...] = ("gap", "slot", "space", "sep")


def _infer_microstrip_width_mm(params: Mapping[str, Any], h_mm: float | None) -> float:
    """Resolve microstrip trace width deterministically, independent of dict key order."""
    if isinstance(params, Mapping):
        width_cands: list[tuple[int, str, str, float]] = []
        gap_cands: list[tuple[str, str, float]] = []
        for raw_k, raw_v in params.items():
            k_str = str(raw_k)
            k_low = k_str.lower()
            if not _is_width_gap_key(k_low):
                continue
            num = _pos_float(raw_v)
            if num is None:
                continue
            if any(cue in k_low for cue in _GAP_ONLY_CUES):
                gap_cands.append((k_low, k_str, num))
            else:
                prio = (
                    _CANONICAL_WIDTH_PRIORITY.index(k_low)
                    if k_low in _CANONICAL_WIDTH_PRIORITY
                    else len(_CANONICAL_WIDTH_PRIORITY)
                )
                width_cands.append((prio, k_low, k_str, num))
        if width_cands:
            width_cands.sort(key=lambda item: (item[0], item[1], item[2]))
            return width_cands[0][3]
        if gap_cands:
            gap_cands.sort(key=lambda item: (item[0], item[1]))
            return gap_cands[0][2]
    return (h_mm * 1.9) if (h_mm is not None and h_mm > 0.0) else 1.0


def compute_buckingham_pi_vector(
    params: Mapping[str, Any],
    *,
    f0_ghz: float,
    er: float,
    h_mm: float | None = None,
    w_mm: float | None = None,
    t_um: float = 35.0,
    q_e: float | None = None,
    k_ij: float | None = None,
) -> dict[str, Any]:
    """Compute dispersive Buckingham-Pi invariants ``(L/lambda_g, W/h, h/lambda_0, t/delta_s, Q_e, k_ij)``."""
    f0 = _pos_float(f0_ghz)
    er_val = _pos_float(er)
    if f0 is None or er_val is None:
        raise ValueError("f0_ghz and er must be finite positive numbers")
    h_val = _pos_float(h_mm)
    w_val = _pos_float(w_mm) if w_mm is not None else _infer_microstrip_width_mm(params, h_val)
    lambda_0 = _C_MM_GHZ / f0
    if h_val is not None and w_val is not None:
        u = w_val / h_val
        eps_eff_static = hammerstad_jensen_eps_eff(u, er_val)
        eps_eff_disp = kirschning_jansen_eps_eff(u, er_val, f0, h_val)
        h_over_lambda_0: float | None = round(h_val / lambda_0, 6)
        w_over_h_ref: float | None = round(u, 6)
    else:
        eps_eff_static = er_val
        eps_eff_disp = er_val
        h_over_lambda_0 = None
        w_over_h_ref = None
    lambda_g = lambda_0 / math.sqrt(eps_eff_disp)
    delta_mm = copper_skin_depth_mm(f0)
    t_mm = (_pos_float(t_um) or 35.0) * 1e-3
    t_over_delta = t_mm / delta_mm

    length_over_lambda_g: dict[str, float] = {}
    width_over_h: dict[str, float] = {}
    if isinstance(params, Mapping):
        for raw_key, raw_val in sorted(params.items(), key=lambda kv: str(kv[0])):
            val = _pos_float(raw_val)
            if val is None:
                continue
            key = str(raw_key)
            key_low = key.lower()
            if _is_width_gap_key(key_low):
                if h_val is not None:
                    width_over_h[key] = round(val / h_val, 6)
            elif _is_length_key(key_low):
                length_over_lambda_g[key] = round(val / lambda_g, 6)

    return {
        "schema": SCHEMA_V2,
        "derived": True,
        "not_a_solver_result": True,
        "derived_method": DERIVED_METHOD_PI,
        "f0_ghz": f0,
        "er": er_val,
        "h_mm": h_val,
        "w_mm": round(w_val, 6) if w_val is not None else None,
        "eps_eff_static": round(eps_eff_static, 6),
        "eps_eff_dispersive": round(eps_eff_disp, 6),
        "lambda_0_mm": round(lambda_0, 6),
        "lambda_g_mm": round(lambda_g, 6),
        "skin_depth_um": round(delta_mm * 1000.0, 6),
        "pi_vector": {
            "L_over_lambda_g": length_over_lambda_g,
            "W_over_h": width_over_h,
            "W_over_h_ref": w_over_h_ref,
            "h_over_lambda_0": h_over_lambda_0,
            "t_over_delta_s": round(t_over_delta, 4),
            "Q_e": _pos_float(q_e),
            "k_ij": _pos_float(k_ij),
        },
        "warning": (
            "Buckingham-Pi invariants use Hammerstad-Jensen static and Kirschning-Jansen dispersive "
            "effective permittivity estimates; derived starting ranges must be verified in an EM solver."
        ),
    }


def _parse_band_center_ghz(band_str: str | None) -> float | None:
    if not band_str:
        return None
    m_range = _BAND_RANGE.search(band_str)
    if m_range:
        lo = _pos_float(m_range.group(1))
        hi = _pos_float(m_range.group(2))
        if lo is not None and hi is not None:
            return _unit_to_ghz(0.5 * (lo + hi), m_range.group(3))
    m_single = _BAND_SINGLE.match(band_str)
    if m_single:
        val = _pos_float(m_single.group(1))
        if val is not None:
            return _unit_to_ghz(val, m_single.group(2))
    return None


def _extract_f0_ghz(
    f_min_ghz: Any,
    f_max_ghz: Any,
    band: str | None,
    fields: Mapping[str, Any] | None,
) -> float | None:
    lo = _pos_float(f_min_ghz)
    hi = _pos_float(f_max_ghz)
    if lo is not None and hi is not None:
        return 0.5 * (lo + hi)
    if lo is not None:
        return lo
    if hi is not None:
        return hi
    from_band = _parse_band_center_ghz(band)
    if from_band is not None:
        return from_band
    if isinstance(fields, Mapping):
        for key in ("f0_ghz", "center_ghz", "fc_ghz"):
            val = _pos_float(fields.get(key))
            if val is not None:
                return val
        for key in ("band_ghz", "freq_range_ghz"):
            b = fields.get(key)
            if isinstance(b, (list, tuple)) and len(b) >= 2:
                b_lo = _pos_float(b[0])
                b_hi = _pos_float(b[1])
                if b_lo is not None and b_hi is not None:
                    return 0.5 * (b_lo + b_hi)
            elif isinstance(b, str):
                parsed = _parse_band_center_ghz(b)
                if parsed is not None:
                    return parsed
        f_min_hz = _pos_float(fields.get("f_min_hz"))
        f_max_hz = _pos_float(fields.get("f_max_hz"))
        if f_min_hz is not None and f_max_hz is not None:
            return 0.5 * (f_min_hz + f_max_hz) * 1e-9
        params = fields.get("params")
        if isinstance(params, Mapping):
            val = _pos_float(params.get("f0_ghz"))
            if val is not None:
                return val
    return None


def _decode_json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not raw or not isinstance(raw, str):
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _table_exists(store: Store, name: str) -> bool:
    row = store.conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (name,),
    ).fetchone()
    return row is not None


def _facet_columns(store: Store) -> set[str]:
    if not _table_exists(store, "design_facets"):
        return set()
    rows = store.conn.execute("PRAGMA table_info(design_facets)").fetchall()
    return {str(row[1]) for row in rows}


def _extract_row_inputs(
    row: Mapping[str, Any],
    *,
    substrate_table: Mapping[str, Mapping[str, float]] | None = None,
) -> tuple[dict[str, Any], float | None, float | None, float | None, str | None]:
    params = _decode_json_dict(row.get("params_json"))
    fields = _decode_json_dict(row.get("fields_json"))
    f0_ghz = _extract_f0_ghz(row.get("f_min_ghz"), row.get("f_max_ghz"), row.get("band"), fields)
    substrate_raw: Any = row.get("substrate") or fields.get("substrate")
    if isinstance(row.get("substrate"), str) and row.get("substrate") and isinstance(fields.get("substrate"), Mapping):
        substrate_raw = fields.get("substrate")
    er, h_mm, sub_source = resolve_substrate_constants(
        substrate_raw,
        er=row.get("er"),
        h_mm=row.get("h_mm"),
        substrate_table=substrate_table,
    )
    return params, f0_ghz, er, h_mm, sub_source


def _solver_tier_score(solver: str, fidelity_tier: str, real_solver: Any) -> float:
    tier_low = (fidelity_tier or "").strip().lower()
    solver_low = (solver or "").strip().lower()
    if tier_low in ("hfss", "helm", "rfauto-helm") or solver_low in ("hfss", "helm", "rfauto-helm") or "hfss" in tier_low or "helm" in tier_low:
        return 0.15
    if tier_low == "openems" or solver_low == "openems" or "openems" in tier_low:
        return 0.12
    if tier_low in _REAL_SOLVERS or solver_low in _REAL_SOLVERS or real_solver == 1:
        return 0.05
    return 0.0


def _valid_precomputed(raw: Any) -> dict[str, Any] | None:
    parsed = _decode_json_dict(raw)
    if not parsed:
        return None
    if _pos_float(parsed.get("f0_ghz")) is None or _pos_float(parsed.get("er")) is None or _pos_float(parsed.get("lambda_g_mm")) is None:
        return None
    if not isinstance(parsed.get("length_over_lambda_g"), dict) or not isinstance(parsed.get("width_over_h"), dict):
        return None
    return parsed


def search_buckingham_pi_analogs(
    store: Store,
    *,
    template: str | None = None,
    target_f0_ghz: float,
    target_er: float,
    target_h_mm: float | None = None,
    target_w_mm: float | None = None,
    target_t_um: float = 35.0,
    top_k: int = 10,
    allow_fake: bool = False,
    substrate_table: Mapping[str, Mapping[str, float]] | None = None,
) -> dict[str, Any]:
    """Scale-invariant cross-band/cross-substrate analog retrieval (fail-closed NDA)."""
    nda_blocked = nda_asset_ids(store)
    target_f0 = _pos_float(target_f0_ghz)
    target_er_val = _pos_float(target_er)
    if target_f0 is None or target_er_val is None:
        raise ValueError("target_f0_ghz and target_er must be finite positive numbers")
    target_h_val: float | None = None
    if target_h_mm is not None:
        target_h_val = _pos_float(target_h_mm)
        if target_h_val is None:
            raise ValueError("target_h_mm must be a finite positive number when provided")
    target_w_val: float | None = None
    if target_w_mm is not None:
        target_w_val = _pos_float(target_w_mm)
        if target_w_val is None:
            raise ValueError("target_w_mm must be a finite positive number when provided")
    target_pi = compute_buckingham_pi_vector(
        {},
        f0_ghz=target_f0,
        er=target_er_val,
        h_mm=target_h_val,
        w_mm=target_w_val,
        t_um=target_t_um,
    )
    target_lambda_g = float(target_pi["lambda_g_mm"])
    k = max(0, int(top_k))

    result: dict[str, Any] = {
        "schema": SCHEMA_V2,
        "derived": True,
        "not_a_solver_result": True,
        "cross_band_projected": True,
        "derived_method": DERIVED_METHOD_PI,
        "solver_check_required": True,
        "warning": target_pi["warning"],
        "query": {
            "template": template,
            "target_f0_ghz": target_f0,
            "target_er": target_er_val,
            "target_h_mm": target_h_val,
            "target_eps_eff_static": target_pi["eps_eff_static"],
            "target_eps_eff_dispersive": target_pi["eps_eff_dispersive"],
            "target_lambda_0_mm": target_pi["lambda_0_mm"],
            "target_lambda_g_mm": target_lambda_g,
            "target_skin_depth_um": target_pi["skin_depth_um"],
            "top_k": k,
            "allow_fake": bool(allow_fake),
        },
        "analogs": [],
        "projected_starting_ranges": {},
        "citations": [],
        "candidate_count": 0,
        "returned_count": 0,
    }
    cols = _facet_columns(store)
    if not cols:
        return result
    where_clauses = [
        "df.params_json IS NOT NULL",
        "df.params_json != ''",
        "df.params_json != '{}'",
    ]
    if not allow_fake:
        where_clauses.append("LOWER(TRIM(COALESCE(df.fidelity_tier, ''))) != 'fake'")
        where_clauses.append("LOWER(TRIM(COALESCE(df.solver, ''))) != 'fake'")
    sql = (
        "SELECT df.asset_id, df.kind, df.template, df.run_id, df.band, df.substrate, "
        "df.er, df.h_mm, df.f_min_ghz, df.f_max_ghz, df.feasible, df.solver, "
        "df.fidelity_tier, df.real_solver, df.params_json, a.fields_json "
        "FROM design_facets df "
        "LEFT JOIN assets a ON a.asset_id = df.asset_id "
        f"WHERE {' AND '.join(where_clauses)}"
    )
    analogs: list[dict[str, Any]] = []
    for row in store.conn.execute(sql).fetchall():
        data = dict(row)
        if str(data.get("asset_id") or "") in nda_blocked:
            continue
        row_tpl = str(data.get("template") or "")
        tpl_match = bool(template and _family_matches(template, row_tpl))
        if template and not tpl_match:
            continue
        params, src_f0, src_er, src_h, sub_source = _extract_row_inputs(
            data, substrate_table=substrate_table
        )
        if src_f0 is None or src_er is None or not params:
            continue
        src_pi = compute_buckingham_pi_vector(
            params, f0_ghz=src_f0, er=src_er, h_mm=src_h, t_um=target_t_um
        )
        l_ratios = src_pi["pi_vector"]["L_over_lambda_g"]
        w_ratios = src_pi["pi_vector"]["W_over_h"]
        if not l_ratios and not w_ratios:
            continue
        src_lambda_g = float(src_pi["lambda_g_mm"])
        scale_factor = target_lambda_g / src_lambda_g
        h_scale = (target_h_val / src_h) if (target_h_val is not None and src_h is not None and src_h > 0) else None
        projected_params: dict[str, dict[str, Any]] = {}
        for pk, ratio in l_ratios.items():
            projected_params[pk] = {
                "value_mm": round(ratio * target_lambda_g, 6),
                "ratio": ratio,
                "basis": "L_over_lambda_g_dispersive",
                "scale_factor": round(scale_factor, 6),
                "source_value": _pos_float(params.get(pk)),
                "derived": True,
                "not_a_solver_result": True,
                "cross_band_projected": True,
                "derived_method": DERIVED_METHOD_PI,
            }
        if target_h_val is not None and h_scale is not None:
            for pk, ratio in w_ratios.items():
                is_gap_like = any(cue in pk.lower() for cue in ("gap", "slot", "space", "sep"))
                if not is_gap_like and src_er is not None and abs(target_er_val - src_er) > 1e-12:
                    target_u, z0_src = hammerstad_jensen_scale_u(ratio, src_er, target_er_val)
                    proj_val = target_u * target_h_val
                    src_val = _pos_float(params.get(pk))
                    eff_scale = (proj_val / src_val) if (src_val is not None and src_val > 0.0) else (target_u / ratio) * h_scale
                    projected_params[pk] = {
                        "value_mm": round(proj_val, 6),
                        "ratio": round(target_u, 6),
                        "source_ratio": ratio,
                        "z0_ohm": round(z0_src, 4),
                        "basis": "hj_constant_z0",
                        "scale_factor": round(eff_scale, 6),
                        "source_value": src_val,
                        "derived": True,
                        "not_a_solver_result": True,
                        "cross_band_projected": True,
                        "derived_method": DERIVED_METHOD_PI,
                    }
                else:
                    projected_params[pk] = {
                        "value_mm": round(ratio * target_h_val, 6),
                        "ratio": ratio,
                        "basis": "W_over_h",
                        "scale_factor": round(h_scale, 6),
                        "source_value": _pos_float(params.get(pk)),
                        "derived": True,
                        "not_a_solver_result": True,
                        "cross_band_projected": True,
                        "derived_method": DERIVED_METHOD_PI,
                    }
        tpl_score = 0.45 if tpl_match else 0.0
        tier_score = _solver_tier_score(
            str(data.get("solver") or ""), str(data.get("fidelity_tier") or ""), data.get("real_solver")
        )
        feas_score = 0.15 if data.get("feasible") == 1 else 0.0
        t_hl = target_pi["pi_vector"]["h_over_lambda_0"]
        s_hl = src_pi["pi_vector"]["h_over_lambda_0"]
        hl_dist = abs(math.log10(t_hl / s_hl)) if (t_hl and s_hl) else 0.5
        eps_dist = abs(target_pi["eps_eff_dispersive"] - src_pi["eps_eff_dispersive"]) / max(
            target_pi["eps_eff_dispersive"], 1.0
        )
        prox_score = 0.25 * math.exp(-0.8 * (hl_dist + eps_dist))
        analogs.append({
            "asset_id": str(data["asset_id"]),
            "kind": str(data.get("kind") or ""),
            "template": row_tpl,
            "run_id": str(data.get("run_id") or ""),
            "substrate": str(data.get("substrate") or ""),
            "substrate_source": sub_source,
            "solver": str(data.get("solver") or ""),
            "fidelity_tier": str(data.get("fidelity_tier") or ""),
            "feasible": data.get("feasible"),
            "src_f0_ghz": src_f0,
            "src_er": src_er,
            "src_h_mm": src_h,
            "src_eps_eff_static": src_pi["eps_eff_static"],
            "src_eps_eff_dispersive": src_pi["eps_eff_dispersive"],
            "src_lambda_g_mm": src_lambda_g,
            "scale_factor": round(scale_factor, 6),
            "h_scale": round(h_scale, 6) if h_scale is not None else None,
            "compatibility_score": round(tpl_score + tier_score + feas_score + prox_score, 6),
            "pi_vector": src_pi["pi_vector"],
            "projected_params": projected_params,
            "cross_band_projected": True,
            "derived": True,
            "not_a_solver_result": True,
            "derived_method": DERIVED_METHOD_PI,
            "solver_check_required": True,
        })

    analogs.sort(key=lambda item: (-item["compatibility_score"], item["asset_id"]))
    top_analogs = analogs[:k]
    grouped: dict[str, list[tuple[float, str, str]]] = {}
    for item in top_analogs:
        aid = item["asset_id"]
        for pk, pinfo in item["projected_params"].items():
            grouped.setdefault(pk, []).append((float(pinfo["value_mm"]), aid, str(pinfo["basis"])))
    projected_starting_ranges: dict[str, dict[str, Any]] = {}
    for pk in sorted(grouped):
        entries = grouped[pk]
        vals = [e[0] for e in entries]
        bases = sorted({e[2] for e in entries})
        projected_starting_ranges[pk] = {
            "min_mm": round(min(vals), 6),
            "median_mm": round(float(statistics.median(vals)), 6),
            "max_mm": round(max(vals), 6),
            "count": len(vals),
            "basis": bases[0] if len(bases) == 1 else "mixed",
            "asset_ids": sorted({e[1] for e in entries}),
            "cross_band_projected": True,
            "derived": True,
            "not_a_solver_result": True,
            "derived_method": DERIVED_METHOD_PI,
            "solver_check_required": True,
        }
    result["analogs"] = top_analogs
    result["projected_starting_ranges"] = projected_starting_ranges
    result["citations"] = sorted({item["asset_id"] for item in top_analogs})
    result["candidate_count"] = len(analogs)
    result["returned_count"] = len(top_analogs)
    return result


def search_dimensionless_analogs(
    store: Store,
    *,
    template: str | None = None,
    target_f0_ghz: float,
    target_er: float,
    target_h_mm: float | None = None,
    top_k: int = 10,
    allow_fake: bool = False,
    substrate_table: Mapping[str, Mapping[str, float]] | None = None,
) -> dict[str, Any]:
    """Find non-NDA prior RF designs and project first-order starting-range hints."""
    nda_blocked = nda_asset_ids(store)
    target_f0 = _pos_float(target_f0_ghz)
    if target_f0 is None:
        raise ValueError("target_f0_ghz must be a positive finite number")
    target_er_val = _pos_float(target_er)
    if target_er_val is None:
        raise ValueError("target_er must be a positive finite number")
    target_h_val: float | None = None
    if target_h_mm is not None:
        target_h_val = _pos_float(target_h_mm)
        if target_h_val is None:
            raise ValueError("target_h_mm must be a positive finite number when provided")

    k = max(0, int(top_k))
    target_lambda_0_raw = _C_MM_GHZ / target_f0
    target_lambda_g_raw = target_lambda_0_raw / math.sqrt(target_er_val)

    base_result: dict[str, Any] = {
        "schema": SCHEMA,
        "derived": True,
        "not_a_solver_result": True,
        "derived_method": DERIVED_METHOD,
        "solver_check_required": True,
        "warning": _SOLVER_WARNING,
        "query": {
            "template": template,
            "target_f0_ghz": target_f0,
            "target_er": target_er_val,
            "target_h_mm": target_h_val,
            "target_lambda_0_mm": round(target_lambda_0_raw, 6),
            "target_lambda_g_mm": round(target_lambda_g_raw, 6),
            "top_k": k,
            "allow_fake": bool(allow_fake),
        },
        "analogs": [],
        "projected_starting_ranges": {},
        "citations": [],
        "candidate_count": 0,
        "returned_count": 0,
    }

    cols = _facet_columns(store)
    if not cols:
        return base_result
    has_dim_col = "dimensionless_json" in cols
    dim_select = "df.dimensionless_json" if has_dim_col else "NULL AS dimensionless_json"
    where_clauses = [
        "df.params_json IS NOT NULL",
        "df.params_json != ''",
        "df.params_json != '{}'",
    ]
    if not allow_fake:
        where_clauses.append("LOWER(TRIM(COALESCE(df.fidelity_tier, ''))) != 'fake'")
        where_clauses.append("LOWER(TRIM(COALESCE(df.solver, ''))) != 'fake'")
    sql = (
        f"SELECT df.asset_id, df.kind, df.template, df.run_id, df.band, df.substrate, "
        f"df.er, df.h_mm, df.f_min_ghz, df.f_max_ghz, df.feasible, df.solver, "
        f"df.fidelity_tier, df.real_solver, df.params_json, {dim_select}, a.fields_json "
        f"FROM design_facets df "
        f"LEFT JOIN assets a ON a.asset_id = df.asset_id "
        f"WHERE {' AND '.join(where_clauses)}"
    )
    analogs: list[dict[str, Any]] = []
    for row in store.conn.execute(sql).fetchall():
        if str(row["asset_id"]) in nda_blocked:
            continue
        data = dict(row)
        row_template = str(data.get("template") or "")
        tpl_match = bool(template and _family_matches(template, row_template))
        if template and not tpl_match:
            continue

        params, f0_ghz, er, h_mm, sub_source = _extract_row_inputs(
            data, substrate_table=substrate_table
        )
        precomputed = _valid_precomputed(data.get("dimensionless_json")) if has_dim_col else None
        if precomputed is not None:
            inv = precomputed
            src_f0 = _pos_float(inv.get("f0_ghz"))
            src_er = _pos_float(inv.get("er"))
            src_h = _pos_float(inv.get("h_mm")) or h_mm
            src_lambda_g = _pos_float(inv.get("lambda_g_mm"))
            length_ratios = {
                str(pk): float(pv)
                for pk, pv in inv["length_over_lambda_g"].items()
                if _pos_float(pv) is not None
            }
            width_ratios = {
                str(pk): float(pv)
                for pk, pv in inv["width_over_h"].items()
                if _pos_float(pv) is not None
            }
        else:
            if f0_ghz is None or er is None or not params:
                continue
            inv = compute_invariants(params, f0_ghz=f0_ghz, er=er, h_mm=h_mm)
            src_f0 = _pos_float(inv.get("f0_ghz"))
            src_er = _pos_float(inv.get("er"))
            src_h = _pos_float(inv.get("h_mm"))
            src_lambda_g = _pos_float(inv.get("lambda_g_mm"))
            length_ratios = inv["length_over_lambda_g"]
            width_ratios = inv["width_over_h"]

        if src_f0 is None or src_er is None or src_lambda_g is None or (not length_ratios and not width_ratios):
            continue

        src_lambda_g_exact = _C_MM_GHZ / (src_f0 * math.sqrt(src_er))
        scale_factor = target_lambda_g_raw / src_lambda_g_exact
        h_scale = (target_h_val / src_h) if (target_h_val is not None and src_h is not None and src_h > 0) else None
        tpl_score = 0.45 if tpl_match else 0.0
        tier_score = _solver_tier_score(
            str(data.get("solver") or ""), str(data.get("fidelity_tier") or ""), data.get("real_solver")
        )
        feas_score = 0.15 if data.get("feasible") == 1 else 0.0
        freq_log_dist = abs(math.log10(target_f0 / src_f0))
        er_rel_dist = abs(target_er_val - src_er) / target_er_val
        prox_score = 0.25 * math.exp(-1.5 * (freq_log_dist + er_rel_dist))
        total_score = round(tpl_score + tier_score + feas_score + prox_score, 6)

        projected_params: dict[str, dict[str, Any]] = {}
        for pk, ratio in length_ratios.items():
            projected_params[pk] = {
                "value_mm": round(ratio * target_lambda_g_raw, 6),
                "ratio": ratio,
                "basis": "length_over_lambda_g",
                "scale_factor": round(scale_factor, 6),
                "source_value": _pos_float(params.get(pk)),
                "derived": True,
                "not_a_solver_result": True,
                "derived_method": DERIVED_METHOD,
            }
        if target_h_val is not None and h_scale is not None:
            for pk, ratio in width_ratios.items():
                projected_params[pk] = {
                    "value_mm": round(ratio * target_h_val, 6),
                    "ratio": ratio,
                    "basis": "width_over_h",
                    "scale_factor": round(h_scale, 6),
                    "source_value": _pos_float(params.get(pk)),
                    "derived": True,
                    "not_a_solver_result": True,
                    "derived_method": DERIVED_METHOD,
                }

        analogs.append({
            "asset_id": str(data["asset_id"]),
            "kind": str(data.get("kind") or ""),
            "template": row_template,
            "run_id": str(data.get("run_id") or ""),
            "substrate": str(data.get("substrate") or ""),
            "substrate_source": inv.get("substrate_source") or sub_source,
            "solver": str(data.get("solver") or ""),
            "fidelity_tier": str(data.get("fidelity_tier") or ""),
            "real_solver": data.get("real_solver"),
            "feasible": data.get("feasible"),
            "src_f0_ghz": src_f0,
            "src_er": src_er,
            "src_h_mm": src_h,
            "src_lambda_g_mm": round(src_lambda_g_exact, 6),
            "scale_factor": round(scale_factor, 6),
            "h_scale": round(h_scale, 6) if h_scale is not None else None,
            "compatibility_score": total_score,
            "score_breakdown": {
                "template": round(tpl_score, 6),
                "solver_tier": round(tier_score, 6),
                "feasible": round(feas_score, 6),
                "proximity": round(prox_score, 6),
                "freq_log_distance": round(freq_log_dist, 6),
                "er_rel_distance": round(er_rel_dist, 6),
            },
            "length_over_lambda_g": length_ratios,
            "width_over_h": width_ratios,
            "projected_params": projected_params,
            "derived": True,
            "not_a_solver_result": True,
            "derived_method": DERIVED_METHOD,
            "solver_check_required": True,
        })

    analogs.sort(
        key=lambda item: (
            -item["compatibility_score"],
            item["score_breakdown"]["freq_log_distance"],
            item["asset_id"],
        )
    )
    top_analogs = analogs[:k]
    grouped: dict[str, list[tuple[float, str, str]]] = {}
    for item in top_analogs:
        aid = item["asset_id"]
        for pk, pinfo in item["projected_params"].items():
            grouped.setdefault(pk, []).append((float(pinfo["value_mm"]), aid, str(pinfo["basis"])))
    projected_starting_ranges: dict[str, dict[str, Any]] = {}
    for pk in sorted(grouped):
        entries = grouped[pk]
        vals = [e[0] for e in entries]
        bases = sorted({e[2] for e in entries})
        projected_starting_ranges[pk] = {
            "min_mm": round(min(vals), 6),
            "median_mm": round(float(statistics.median(vals)), 6),
            "max_mm": round(max(vals), 6),
            "count": len(vals),
            "basis": bases[0] if len(bases) == 1 else "mixed",
            "asset_ids": sorted({e[1] for e in entries}),
            "derived": True,
            "not_a_solver_result": True,
            "derived_method": DERIVED_METHOD,
            "solver_check_required": True,
        }
    base_result["analogs"] = top_analogs
    base_result["projected_starting_ranges"] = projected_starting_ranges
    base_result["citations"] = sorted({item["asset_id"] for item in top_analogs})
    base_result["candidate_count"] = len(analogs)
    base_result["returned_count"] = len(top_analogs)
    return base_result


class DimensionlessAnalyzer:
    """AnalyzerPlugin wrapper for Buckingham-Pi & guided-wavelength analog search."""

    id = "dimensionless"
    version = "1"
    optional: tuple[str, ...] = ()
    summary = "Buckingham-Pi cross-band / cross-substrate analog search with HJ/KJ scaling."

    def run(self, store: Store, **kwargs: Any) -> dict[str, Any]:
        def _opt_float(val: Any, name: str) -> float | None:
            if val is None:
                return None
            if isinstance(val, bool):
                raise ValueError(f"{name} must be numeric, not bool")
            return float(val)

        target_f0 = kwargs.get("target_f0_ghz")
        if target_f0 is None:
            target_f0 = kwargs.get("f0_ghz")
        target_er = kwargs.get("target_er")
        if target_er is None:
            target_er = kwargs.get("er")
        if target_f0 is None or target_er is None:
            raise ValueError("dimensionless requires 'target_f0_ghz' and 'target_er'")
        f0_val = _opt_float(target_f0, "target_f0_ghz")
        er_val = _opt_float(target_er, "target_er")
        assert f0_val is not None and er_val is not None
        mode = str(kwargs.get("mode") or "buckingham_pi").strip().lower()
        target_h = kwargs.get("target_h_mm")
        if target_h is None:
            target_h = kwargs.get("h_mm")
        target_w = kwargs.get("target_w_mm")
        if target_w is None:
            target_w = kwargs.get("w_mm")
        h_val = _opt_float(target_h, "target_h_mm")
        w_val = _opt_float(target_w, "target_w_mm")
        raw_top_k = kwargs.get("top_k", kwargs.get("limit", 10))
        if isinstance(raw_top_k, bool):
            raise ValueError("top_k must be an integer, not bool")
        top_k = int(raw_top_k)
        allow_fake = bool(kwargs.get("allow_fake", False))
        template = kwargs.get("template")
        if mode == "first_order":
            return search_dimensionless_analogs(
                store,
                template=template,
                target_f0_ghz=f0_val,
                target_er=er_val,
                target_h_mm=h_val,
                top_k=top_k,
                allow_fake=allow_fake,
            )
        if mode != "buckingham_pi":
            raise ValueError(
                f"unsupported dimensionless mode {mode!r}; expected 'buckingham_pi' or 'first_order'"
            )
        return search_buckingham_pi_analogs(
            store,
            template=template,
            target_f0_ghz=f0_val,
            target_er=er_val,
            target_h_mm=h_val,
            target_w_mm=w_val,
            top_k=top_k,
            allow_fake=allow_fake,
        )


dimensionless_analyzer = DimensionlessAnalyzer()

__all__ = [
    "DEFAULT_SUBSTRATE_TABLE",
    "DERIVED_METHOD",
    "DERIVED_METHOD_PI",
    "DimensionlessAnalyzer",
    "SCHEMA",
    "SCHEMA_V2",
    "compute_buckingham_pi_vector",
    "compute_invariants",
    "copper_skin_depth_mm",
    "dimensionless_analyzer",
    "hammerstad_jensen_eps_eff",
    "hammerstad_jensen_scale_u",
    "hammerstad_jensen_u_for_z0",
    "hammerstad_jensen_z0",
    "kirschning_jansen_eps_eff",
    "resolve_substrate_constants",
    "search_buckingham_pi_analogs",
    "search_dimensionless_analogs",
]
