"""Antenna far-field pattern files: pure-stdlib deterministic parsers.

Supports:
- Ansys HFSS far-field data (``.ffd``)
- Altair FEKO far-field data (``.ffe``)
- MSI Planet antenna pattern (``.msi``, ``.pln``)
- Generic ASCII far-field pattern (``.pat``)

Nothing here runs an EM solver or fabricates missing values. Every computed
quantity (peak gain/relative level, HPBW, F/B ratio, sidelobe level, XPD, and
decimated plot cuts) is explicitly tagged with ``derived: True``,
``not_a_solver_result: True``, and ``derived_method``.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable
from typing import Any

from ..contracts import AssetDraft, ExtractContext, Level
from ..textutil import text_hash
from .catalog import catalog_fields

MAX_FILE_MB = 64
MAX_CUT_POINTS = 181
_MAX_TEXT = 40_000
_ETA0 = 376.730313668  # free-space wave impedance in ohms

_FREQ_UNITS = {
    "hz": 1.0,
    "khz": 1e3,
    "mhz": 1e6,
    "ghz": 1e9,
    "thz": 1e12,
}

_NUM_RE = re.compile(r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eEdD][-+]?\d+)?")
_FREQ_VAL_UNIT_RE = re.compile(
    r"([-+]?(?:\d+\.?\d*|\.\d+)(?:[eEdD][-+]?\d+)?)\s*(hz|khz|mhz|ghz|thz)?",
    re.IGNORECASE,
)
_GAIN_VAL_UNIT_RE = re.compile(
    r"([-+]?(?:\d+\.?\d*|\.\d+)(?:[eEdD][-+]?\d+)?)\s*(dbd|dbi|db)?",
    re.IGNORECASE,
)
_QUOTED_RE = re.compile(r'"([^"]+)"')


def _to_float(token: str) -> float:
    return float(token.replace("D", "E").replace("d", "e"))


def _parse_freq_hz(raw: str, default_unit: str = "hz") -> float | None:
    match = _FREQ_VAL_UNIT_RE.search(raw.strip())
    if not match:
        return None
    try:
        val = _to_float(match.group(1))
    except ValueError:
        return None
    unit = (match.group(2) or default_unit).lower()
    mult = _FREQ_UNITS.get(unit, 1.0)
    result = val * mult
    return result if math.isfinite(result) and result >= 0 else None


def _safe_float(val: float) -> float | None:
    return round(val, 4) if math.isfinite(val) else None


def _mag_to_db(mag: float) -> float:
    if mag <= 0.0:
        return -120.0
    return 20.0 * math.log10(mag)


def _norm_angle_360(angle: float) -> float:
    out = angle % 360.0
    return 0.0 if abs(out - 360.0) < 1e-9 else out


def _circular_diff(a: float, b: float) -> float:
    """Signed shortest angle difference from ``a`` to ``b`` in ``(-180, 180]``."""
    return ((b - a + 180.0) % 360.0) - 180.0


def _decimate_cut(
    cut: list[list[float]],
    max_points: int = MAX_CUT_POINTS,
) -> list[list[float]]:
    """Uniformly cap a cut to ``<= max_points`` while keeping endpoints and peak."""
    n = len(cut)
    if n <= max_points:
        return [[round(a, 4), round(v, 4)] for a, v in cut]
    peak_idx = max(range(n), key=lambda i: cut[i][1])
    keep = {0, n - 1, peak_idx}
    slots = max_points - len(keep)
    if slots > 0:
        step = (n - 1) / float(max_points - 1)
        for k in range(max_points):
            keep.add(min(n - 1, int(round(k * step))))
            if len(keep) >= max_points:
                break
    indices = sorted(keep)[:max_points]
    return [[round(cut[i][0], 4), round(cut[i][1], 4)] for i in indices]


def _interp_at_angle(
    cut: list[tuple[float, float]],
    target_deg: float,
    tolerance_deg: float = 15.0,
) -> float | None:
    """Linearly interpolate value at ``target_deg`` on an angle-sorted cut."""
    if not cut:
        return None
    target = _norm_angle_360(target_deg)
    best_idx = min(range(len(cut)), key=lambda i: abs(_circular_diff(cut[i][0], target)))
    best_diff = abs(_circular_diff(cut[best_idx][0], target))
    if best_diff <= 1e-6:
        return cut[best_idx][1]
    if best_diff > tolerance_deg:
        return None
    n = len(cut)
    if n == 1:
        return cut[0][1]
    # Check bracketing neighbour across wrap if full-ish circle
    span = cut[-1][0] - cut[0][0]
    wrap = span >= 300.0
    for i in range(n - 1 + (1 if wrap else 0)):
        a0, v0 = cut[i]
        a1, v1 = cut[(i + 1) % n]
        step = _norm_angle_360(a1 - a0)
        if step <= 1e-9 or step > 180.0:
            continue
        off = _norm_angle_360(target - a0)
        if 0.0 <= off <= step and step <= tolerance_deg * 2.5:
            frac = off / step
            return v0 + frac * (v1 - v0)
    return cut[best_idx][1]


def _analyze_cut(
    raw_cut: list[tuple[float, float]],
) -> dict[str, Any]:
    """Compute peak, HPBW (-3 dB), front-to-back, and sidelobe level for one cut."""
    if len(raw_cut) < 2:
        return {}
    # Deduplicate by angle (keep max gain if repeated, e.g., 0 and 360)
    by_ang: dict[float, float] = {}
    for a, v in raw_cut:
        if not (math.isfinite(a) and math.isfinite(v)):
            continue
        key = round(_norm_angle_360(a), 6)
        if key not in by_ang or v > by_ang[key]:
            by_ang[key] = v
    pts = sorted(by_ang.items(), key=lambda item: item[0])
    n = len(pts)
    if n < 2:
        return {}

    peak_idx = max(range(n), key=lambda i: pts[i][1])
    peak_angle, peak_val = pts[peak_idx]
    target_3db = peak_val - 3.0
    span = pts[-1][0] - pts[0][0]
    wrap = span >= 300.0

    def _walk_to_3db(direction: int) -> float | None:
        """Walk +1 or -1 from peak_idx and return angular distance to -3 dB crossing."""
        accum = 0.0
        cur_idx = peak_idx
        max_steps = n if wrap else (n - 1 - peak_idx if direction > 0 else peak_idx)
        for _ in range(max_steps):
            nxt_idx = (cur_idx + direction) % n if wrap else cur_idx + direction
            if nxt_idx < 0 or nxt_idx >= n:
                break
            a0, v0 = pts[cur_idx]
            a1, v1 = pts[nxt_idx]
            d_ang = abs(_circular_diff(a0, a1))
            if d_ang <= 1e-9:
                cur_idx = nxt_idx
                continue
            if v0 >= target_3db and v1 < target_3db:
                denom = v0 - v1
                frac = (v0 - target_3db) / denom if denom > 0 else 0.0
                return accum + frac * d_ang
            accum += d_ang
            cur_idx = nxt_idx
            if accum >= 180.0:
                break
        return None

    left_dist = _walk_to_3db(-1)
    right_dist = _walk_to_3db(+1)
    hpbw: float | None = None
    hpbw_symmetric = False
    if left_dist is not None and right_dist is not None:
        total = left_dist + right_dist
        if 0.0 < total <= 360.0:
            hpbw = round(total, 4)
    elif not wrap and (peak_idx == 0 and right_dist is not None) and peak_angle <= 1.0:
        total = 2.0 * right_dist
        if 0.0 < total <= 360.0:
            hpbw = round(total, 4)
            hpbw_symmetric = True
    elif not wrap and (peak_idx == n - 1 and left_dist is not None) and abs(peak_angle - 180.0) <= 1.0:
        total = 2.0 * left_dist
        if 0.0 < total <= 360.0:
            hpbw = round(total, 4)
            hpbw_symmetric = True

    # Front-to-back ratio
    back_val = _interp_at_angle(pts, peak_angle + 180.0, tolerance_deg=15.0)
    ftb: float | None = None
    if back_val is not None:
        ftb = round(peak_val - back_val, 4)

    # Sidelobe level (highest sample/peak outside main-lobe first null region)
    def _steps_to_null(direction: int) -> int:
        steps = 0
        prev_val = peak_val
        cur_idx = peak_idx
        max_steps = (n // 2) if wrap else (n - 1 - peak_idx if direction > 0 else peak_idx)
        found_drop = False
        for _ in range(max_steps):
            nxt_idx = (cur_idx + direction) % n if wrap else cur_idx + direction
            if nxt_idx < 0 or nxt_idx >= n:
                break
            val = pts[nxt_idx][1]
            if val < prev_val - 1e-4:
                found_drop = True
            elif val > prev_val + 1e-4 and found_drop:
                # Hit first null at cur_idx
                return steps
            prev_val = val
            cur_idx = nxt_idx
            steps += 1
        return steps

    main_indices = {peak_idx}
    left_null = _steps_to_null(-1)
    right_null = _steps_to_null(+1)
    has_left_null = left_null > 0 and left_null < (n // 2 if wrap else peak_idx)
    has_right_null = right_null > 0 and right_null < (n // 2 if wrap else (n - 1 - peak_idx))

    sll_db: float | None = None
    if has_left_null or has_right_null:
        for s in range(1, left_null + 1):
            idx = (peak_idx - s) % n if wrap else peak_idx - s
            if 0 <= idx < n:
                main_indices.add(idx)
        for s in range(1, right_null + 1):
            idx = (peak_idx + s) % n if wrap else peak_idx + s
            if 0 <= idx < n:
                main_indices.add(idx)
        outside = [pts[i][1] for i in range(n) if i not in main_indices]
        if outside:
            sll_db = round(max(outside) - peak_val, 4)

    return {
        "peak_angle_deg": round(peak_angle, 4),
        "peak_db": round(peak_val, 4),
        "hpbw_deg": hpbw,
        "hpbw_symmetric": hpbw_symmetric,
        "front_to_back_db": ftb,
        "sll_db": sll_db,
        "sorted_cut": pts,
    }


def _compute_antenna_metrics(
    points: list[dict[str, Any]],
    *,
    e_plane: list[tuple[float, float]] | None = None,
    h_plane: list[tuple[float, float]] | None = None,
    is_absolute_gain: bool = False,
    gain_unit: str = "dB_rel",
    method_note: str = "",
) -> dict[str, Any]:
    """Derive peak gain/level, HPBW, F/B, SLL, XPD, and plot cuts from parsed data."""
    if not points and not e_plane and not h_plane:
        return {
            "derived": True,
            "not_a_solver_result": True,
            "derived_method": "no valid pattern samples available",
        }

    # Determine overall peak
    peak_pt: dict[str, Any] | None = None
    if points:
        finite_pts = [p for p in points if math.isfinite(p["gain_db"])]
        if finite_pts:
            peak_pt = max(finite_pts, key=lambda p: p["gain_db"])

    e_cut_raw: list[tuple[float, float]] = list(e_plane) if e_plane else []
    h_cut_raw: list[tuple[float, float]] = list(h_plane) if h_plane else []

    main_theta: float | None = None
    main_phi: float | None = None
    peak_val: float | None = None
    xpd_db: float | None = None

    if peak_pt is not None:
        peak_val = peak_pt["gain_db"]
        main_theta = peak_pt.get("theta")
        main_phi = peak_pt.get("phi")
        # XPD at main lobe peak when co/cross-pol components exist
        co_mag = peak_pt.get("co_mag")
        cross_mag = peak_pt.get("cross_mag")
        if co_mag is not None and cross_mag is not None and cross_mag > 0.0 and co_mag > 0.0:
            xpd_db = round(20.0 * math.log10(max(co_mag, cross_mag) / min(co_mag, cross_mag)), 4)
        elif peak_pt.get("gain_theta_db") is not None and peak_pt.get("gain_phi_db") is not None:
            gt = peak_pt["gain_theta_db"]
            gp = peak_pt["gain_phi_db"]
            if math.isfinite(gt) and math.isfinite(gp):
                xpd_db = round(abs(gt - gp), 4)

        # Extract E-plane and H-plane cuts from 3D points if not provided directly
        if not e_cut_raw or not h_cut_raw:
            unique_phis = sorted({round(_norm_angle_360(p["phi"]), 4) for p in finite_pts if p.get("phi") is not None})
            unique_thetas = sorted({round(p["theta"], 4) for p in finite_pts if p.get("theta") is not None})
            ref_phi = _norm_angle_360(main_phi) if main_phi is not None else (unique_phis[0] if unique_phis else 0.0)
            ref_theta = main_theta if main_theta is not None else 90.0

            if not e_cut_raw and unique_phis:
                nearest_phi = min(unique_phis, key=lambda ph: abs(_circular_diff(ph, ref_phi)))
                e_cut_raw = [
                    (p["theta"], p["gain_db"])
                    for p in finite_pts
                    if p.get("phi") is not None
                    and abs(_circular_diff(p["phi"], nearest_phi)) < 1e-3
                    and p.get("theta") is not None
                ]
            elif not e_cut_raw and unique_thetas:
                e_cut_raw = [(p["theta"], p["gain_db"]) for p in finite_pts if p.get("theta") is not None]

            if not h_cut_raw and len(unique_phis) >= 2:
                orth_phi_target = _norm_angle_360(ref_phi + 90.0)
                orth_phi = min(unique_phis, key=lambda ph: abs(_circular_diff(ph, orth_phi_target)))
                orth_dist = abs(_circular_diff(orth_phi, orth_phi_target))
                near_pole = abs(ref_theta) <= 30.0 or abs(ref_theta - 180.0) <= 30.0
                if near_pole and orth_dist <= 15.0:
                    cand = [
                        (p["theta"], p["gain_db"])
                        for p in finite_pts
                        if p.get("phi") is not None
                        and abs(_circular_diff(p["phi"], orth_phi)) < 1e-3
                        and p.get("theta") is not None
                    ]
                    if len(cand) >= 3:
                        h_cut_raw = cand
                if not h_cut_raw and len(unique_phis) >= 4 and unique_thetas:
                    nearest_theta = min(unique_thetas, key=lambda th: abs(th - ref_theta))
                    cand = [
                        (p["phi"], p["gain_db"])
                        for p in finite_pts
                        if p.get("theta") is not None
                        and abs(p["theta"] - nearest_theta) < 1e-3
                        and p.get("phi") is not None
                    ]
                    if len(cand) >= 4:
                        h_cut_raw = cand
                if not h_cut_raw and orth_dist <= 15.0:
                    cand = [
                        (p["theta"], p["gain_db"])
                        for p in finite_pts
                        if p.get("phi") is not None
                        and abs(_circular_diff(p["phi"], orth_phi)) < 1e-3
                        and p.get("theta") is not None
                    ]
                    if len(cand) >= 3:
                        h_cut_raw = cand
    else:
        e_peaks = [v for _, v in e_cut_raw if math.isfinite(v)]
        h_peaks = [v for _, v in h_cut_raw if math.isfinite(v)]
        all_vals = e_peaks + h_peaks
        if all_vals:
            peak_val = max(all_vals)

    e_stats = _analyze_cut(e_cut_raw) if e_cut_raw else {}
    h_stats = _analyze_cut(h_cut_raw) if h_cut_raw else {}

    if main_theta is None and e_stats.get("peak_angle_deg") is not None:
        main_theta = e_stats["peak_angle_deg"]
    if main_phi is None and h_stats.get("peak_angle_deg") is not None:
        main_phi = h_stats["peak_angle_deg"]

    ftb_candidates = [v for v in (e_stats.get("front_to_back_db"), h_stats.get("front_to_back_db")) if v is not None]
    sll_candidates = [v for v in (e_stats.get("sll_db"), h_stats.get("sll_db")) if v is not None]

    derived_method = (
        "pure-stdlib linear interpolation for -3 dB HPBW, peak +/- 180 deg F/B, "
        "first-null outer max SLL, and co/cross-pol ratio XPD"
    )
    if e_stats.get("hpbw_symmetric") or h_stats.get("hpbw_symmetric"):
        derived_method += " (symmetric 2x half-lobe HPBW used for 0..180 deg boundary peak)"
    if method_note:
        derived_method = f"{method_note}; {derived_method}"

    metrics: dict[str, Any] = {
        "derived": True,
        "not_a_solver_result": True,
        "derived_method": derived_method,
        "gain_unit": gain_unit,
        "is_absolute_gain": is_absolute_gain,
    }
    if peak_val is not None:
        if is_absolute_gain:
            metrics["peak_gain_dbi"] = round(peak_val, 4)
        else:
            metrics["peak_relative_db"] = round(peak_val, 4)
    if main_theta is not None:
        metrics["main_lobe_theta_deg"] = round(main_theta, 4)
    if main_phi is not None:
        metrics["main_lobe_phi_deg"] = round(main_phi, 4)
    if e_stats.get("hpbw_deg") is not None:
        metrics["hpbw_e_deg"] = e_stats["hpbw_deg"]
    if h_stats.get("hpbw_deg") is not None:
        metrics["hpbw_h_deg"] = h_stats["hpbw_deg"]
    if ftb_candidates:
        metrics["front_to_back_db"] = ftb_candidates[0]
    if sll_candidates:
        metrics["sll_db"] = max(sll_candidates)
    if xpd_db is not None:
        metrics["xpd_db"] = xpd_db

    e_sorted = e_stats.get("sorted_cut") or sorted(
        [(a, v) for a, v in e_cut_raw if math.isfinite(a) and math.isfinite(v)],
        key=lambda item: item[0],
    )
    h_sorted = h_stats.get("sorted_cut") or sorted(
        [(a, v) for a, v in h_cut_raw if math.isfinite(a) and math.isfinite(v)],
        key=lambda item: item[0],
    )
    metrics["e_plane_cut"] = _decimate_cut([[a, v] for a, v in e_sorted], MAX_CUT_POINTS) if e_sorted else []
    metrics["h_plane_cut"] = _decimate_cut([[a, v] for a, v in h_sorted], MAX_CUT_POINTS) if h_sorted else []
    return metrics


def _parse_ffd(text: str) -> dict[str, Any]:
    """Parse Ansys HFSS far-field ``.ffd`` text."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.strip().startswith(("#", "!"))]
    if len(lines) < 3:
        raise ValueError("HFSS .ffd file has too few lines")

    freq_hz: float | None = None
    accepted_power: float | None = None
    radiated_power: float | None = None
    theta_grid: tuple[float, float, int] | None = None
    phi_grid: tuple[float, float, int] | None = None
    data_rows: list[list[float]] = []

    for ln in lines:
        low = ln.lower()
        if low.startswith("frequencies"):
            continue
        if low.startswith("frequency"):
            val = ln.split(None, 1)[1] if len(ln.split(None, 1)) > 1 else ""
            freq_hz = _parse_freq_hz(val)
            continue
        if "acceptedpower" in low or low.startswith("accepted power"):
            m = _NUM_RE.search(ln)
            if m:
                accepted_power = _to_float(m.group(0))
            continue
        if "radiatedpower" in low or low.startswith("radiated power"):
            m = _NUM_RE.search(ln)
            if m:
                radiated_power = _to_float(m.group(0))
            continue
        if any(low.startswith(prefix) for prefix in ("incidentpower", "incident power", "totalpower")):
            continue

        toks = ln.replace(",", " ").split()
        try:
            vals = [_to_float(t) for t in toks]
        except ValueError:
            continue

        if len(vals) == 3 and theta_grid is None and vals[2] >= 1 and float(vals[2]).is_integer() and not data_rows:
            theta_grid = (vals[0], vals[1], int(vals[2]))
            continue
        if len(vals) == 3 and phi_grid is None and vals[2] >= 1 and float(vals[2]).is_integer() and not data_rows:
            phi_grid = (vals[0], vals[1], int(vals[2]))
            continue
        if len(vals) >= 2:
            data_rows.append(vals)

    if not data_rows:
        raise ValueError("HFSS .ffd file contains no numeric field rows")

    # Build grid angles if header specified theta/phi grids
    thetas: list[float] = []
    phis: list[float] = []
    if theta_grid:
        t0, t1, nt = theta_grid
        thetas = [t0] if nt <= 1 else [t0 + i * (t1 - t0) / (nt - 1) for i in range(nt)]
    if phi_grid:
        p0, p1, np_ = phi_grid
        phis = [p0] if np_ <= 1 else [p0 + i * (p1 - p0) / (np_ - 1) for i in range(np_)]

    power_ref = accepted_power if (accepted_power and accepted_power > 0) else (
        radiated_power if (radiated_power and radiated_power > 0) else None
    )
    is_abs = power_ref is not None
    gain_unit = "dBi" if is_abs else "dB_rel"
    scale_note = (
        "HFSS rE total field converted to dBi using explicit power reference"
        if is_abs
        else "HFSS rE total field converted to 20*log10(sqrt(|E_theta|^2+|E_phi|^2)) relative dB (no power reference in file)"
    )

    points: list[dict[str, Any]] = []
    if all(len(r) == 4 for r in data_rows) and thetas and phis and len(data_rows) == len(thetas) * len(phis):
        idx = 0
        for th in thetas:
            for ph in phis:
                re_t, im_t, re_p, im_p = data_rows[idx]
                idx += 1
                e_t = math.hypot(re_t, im_t)
                e_p = math.hypot(re_p, im_p)
                e_tot = math.hypot(e_t, e_p)
                if power_ref is not None:
                    g_lin = (4.0 * math.pi * e_tot * e_tot) / (2.0 * _ETA0 * power_ref)
                    gain_db = 10.0 * math.log10(g_lin) if g_lin > 0 else -120.0
                else:
                    gain_db = _mag_to_db(e_tot)
                points.append({
                    "theta": th,
                    "phi": ph,
                    "gain_db": gain_db,
                    "co_mag": max(e_t, e_p),
                    "cross_mag": min(e_t, e_p),
                })
    elif all(len(r) >= 6 for r in data_rows):
        for r in data_rows:
            th, ph, re_t, im_t, re_p, im_p = r[:6]
            e_t = math.hypot(re_t, im_t)
            e_p = math.hypot(re_p, im_p)
            e_tot = math.hypot(e_t, e_p)
            if power_ref is not None:
                g_lin = (4.0 * math.pi * e_tot * e_tot) / (2.0 * _ETA0 * power_ref)
                gain_db = 10.0 * math.log10(g_lin) if g_lin > 0 else -120.0
            else:
                gain_db = _mag_to_db(e_tot)
            points.append({
                "theta": th,
                "phi": ph,
                "gain_db": gain_db,
                "co_mag": max(e_t, e_p),
                "cross_mag": min(e_t, e_p),
            })
    elif all(len(r) == 4 for r in data_rows):
        # 4 columns without matching grid: assume (re_t, im_t, re_p, im_p) over sequential angle
        n_rows = len(data_rows)
        for i, r in enumerate(data_rows):
            re_t, im_t, re_p, im_p = r
            e_t = math.hypot(re_t, im_t)
            e_p = math.hypot(re_p, im_p)
            e_tot = math.hypot(e_t, e_p)
            if power_ref is not None:
                g_lin = (4.0 * math.pi * e_tot * e_tot) / (2.0 * _ETA0 * power_ref)
                gain_db = 10.0 * math.log10(g_lin) if g_lin > 0 else -120.0
            else:
                gain_db = _mag_to_db(e_tot)
            th = thetas[i] if i < len(thetas) else float(i) * (180.0 / max(1, n_rows - 1))
            points.append({
                "theta": th,
                "phi": phis[0] if phis else 0.0,
                "gain_db": gain_db,
                "co_mag": max(e_t, e_p),
                "cross_mag": min(e_t, e_p),
            })
    else:
        for r in data_rows:
            if len(r) == 3:
                th, ph, g = r
                points.append({"theta": th, "phi": ph, "gain_db": g})
                is_abs = False
                gain_unit = "dB_rel"
            elif len(r) == 2:
                th, g = r
                points.append({"theta": th, "phi": 0.0, "gain_db": g})

    if not points:
        raise ValueError("HFSS .ffd file yielded zero pattern points")

    header: dict[str, Any] = {}
    if theta_grid:
        header["theta_grid"] = {"start": theta_grid[0], "stop": theta_grid[1], "count": theta_grid[2]}
    if phi_grid:
        header["phi_grid"] = {"start": phi_grid[0], "stop": phi_grid[1], "count": phi_grid[2]}
    if accepted_power is not None:
        header["accepted_power_w"] = accepted_power
    if radiated_power is not None:
        header["radiated_power_w"] = radiated_power

    metrics = _compute_antenna_metrics(
        points,
        is_absolute_gain=is_abs,
        gain_unit=gain_unit,
        method_note=scale_note,
    )
    return {
        "format": "HFSS far-field (.ffd)",
        "frequency_hz": freq_hz,
        "header": header,
        "n_points": len(points),
        "metrics": metrics,
    }


def _parse_ffe(text: str) -> dict[str, Any]:
    """Parse Altair FEKO far-field ``.ffe`` text."""
    freq_hz: float | None = None
    col_names: list[str] = []
    header: dict[str, Any] = {}
    data_rows: list[list[float]] = []

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#"):
            stripped = line.lstrip("#").strip()
            low = stripped.lower()
            if low.startswith("frequency:"):
                freq_hz = _parse_freq_hz(stripped.split(":", 1)[1])
            elif low.startswith("column titles:"):
                rest = stripped.split(":", 1)[1].strip()
                quoted = _QUOTED_RE.findall(rest)
                col_names = quoted if quoted else rest.split()
            elif low.startswith("no. of theta"):
                m = _NUM_RE.search(stripped)
                if m:
                    header["n_theta"] = int(_to_float(m.group(0)))
            elif low.startswith("no. of phi"):
                m = _NUM_RE.search(stripped)
                if m:
                    header["n_phi"] = int(_to_float(m.group(0)))
            elif low.startswith("file type:"):
                header["file_type"] = stripped.split(":", 1)[1].strip()[:120]
            continue

        # Detect un-hashed quoted column title line
        if not col_names and line.startswith('"') and "theta" in line.lower():
            col_names = _QUOTED_RE.findall(line)
            continue

        toks = line.replace(",", " ").split()
        try:
            vals = [_to_float(t) for t in toks]
        except ValueError:
            continue
        if len(vals) >= 3:
            data_rows.append(vals)

    if not data_rows:
        raise ValueError("FEKO .ffe file contains no numeric far-field rows")

    # Map column names case-insensitively
    norm_cols = [re.sub(r"[\s_\-]+", "", c.lower()) for c in col_names]

    def _find_col(*candidates: str) -> int | None:
        for cand in candidates:
            for idx, name in enumerate(norm_cols):
                if name == cand or cand in name:
                    return idx
        return None

    idx_theta = _find_col("theta") if norm_cols else 0
    idx_phi = _find_col("phi") if norm_cols else 1
    idx_re_t = _find_col("re(etheta)", "reetheta") if norm_cols else (2 if len(data_rows[0]) >= 6 else None)
    idx_im_t = _find_col("im(etheta)", "imetheta") if norm_cols else (3 if len(data_rows[0]) >= 6 else None)
    idx_re_p = _find_col("re(ephi)", "reephi") if norm_cols else (4 if len(data_rows[0]) >= 6 else None)
    idx_im_p = _find_col("im(ephi)", "imephi") if norm_cols else (5 if len(data_rows[0]) >= 6 else None)
    idx_gain_tot = _find_col("gain(total)", "totalgain", "directivity(total)", "realizedgain(total)")
    idx_gain_t = _find_col("gain(theta)", "directivity(theta)")
    idx_gain_p = _find_col("gain(phi)", "directivity(phi)")

    if idx_theta is None or idx_phi is None:
        idx_theta, idx_phi = 0, 1

    is_abs = idx_gain_tot is not None
    gain_unit = "dBi" if is_abs else "dB_rel"
    note = (
        "FEKO Gain(Total)/Directivity(Total) column used as recorded"
        if is_abs
        else "FEKO total E-field computed as 20*log10(sqrt(|E_theta|^2+|E_phi|^2)) relative dB"
    )

    points: list[dict[str, Any]] = []
    for r in data_rows:
        if max(idx_theta, idx_phi) >= len(r):
            continue
        th = r[idx_theta]
        ph = r[idx_phi]
        pt: dict[str, Any] = {"theta": th, "phi": ph}
        if idx_gain_tot is not None and idx_gain_tot < len(r):
            pt["gain_db"] = r[idx_gain_tot]
        elif (
            idx_re_t is not None
            and idx_im_t is not None
            and idx_re_p is not None
            and idx_im_p is not None
            and max(idx_re_t, idx_im_t, idx_re_p, idx_im_p) < len(r)
        ):
            e_t = math.hypot(r[idx_re_t], r[idx_im_t])
            e_p = math.hypot(r[idx_re_p], r[idx_im_p])
            pt["gain_db"] = _mag_to_db(math.hypot(e_t, e_p))
            pt["co_mag"] = max(e_t, e_p)
            pt["cross_mag"] = min(e_t, e_p)
        elif len(r) >= 3:
            pt["gain_db"] = r[-1]
        else:
            continue

        if (
            "co_mag" not in pt
            and idx_re_t is not None
            and idx_im_t is not None
            and idx_re_p is not None
            and idx_im_p is not None
            and max(idx_re_t, idx_im_t, idx_re_p, idx_im_p) < len(r)
        ):
            e_t = math.hypot(r[idx_re_t], r[idx_im_t])
            e_p = math.hypot(r[idx_re_p], r[idx_im_p])
            pt["co_mag"] = max(e_t, e_p)
            pt["cross_mag"] = min(e_t, e_p)

        if idx_gain_t is not None and idx_gain_t < len(r):
            pt["gain_theta_db"] = r[idx_gain_t]
        if idx_gain_p is not None and idx_gain_p < len(r):
            pt["gain_phi_db"] = r[idx_gain_p]
        points.append(pt)

    if not points:
        raise ValueError("FEKO .ffe file yielded zero pattern points")

    if col_names:
        header["columns"] = col_names

    metrics = _compute_antenna_metrics(
        points,
        is_absolute_gain=is_abs,
        gain_unit=gain_unit,
        method_note=note,
    )
    return {
        "format": "FEKO far-field (.ffe)",
        "frequency_hz": freq_hz,
        "header": header,
        "n_points": len(points),
        "metrics": metrics,
    }


def _parse_msi(text: str) -> dict[str, Any]:
    """Parse MSI Planet antenna pattern (``.msi`` / ``.pln``)."""
    header: dict[str, Any] = {}
    comments: list[str] = []
    freq_hz: float | None = None
    peak_gain_dbi: float | None = None
    gain_note = ""
    h_atten: list[tuple[float, float]] = []
    v_atten: list[tuple[float, float]] = []
    section: str | None = None

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        kw = parts[0].upper()
        rest = parts[1].strip() if len(parts) > 1 else ""

        if kw == "NAME":
            header["name"] = rest[:200]
            section = None
        elif kw == "MAKE":
            header["make"] = rest[:200]
            section = None
        elif kw == "FREQUENCY":
            # MSI Planet frequencies are commonly in MHz when no unit is given
            freq_hz = _parse_freq_hz(rest, default_unit="mhz")
            header["frequency_raw"] = rest[:80]
            section = None
        elif kw == "GAIN":
            header["gain_raw"] = rest[:80]
            m = _GAIN_VAL_UNIT_RE.search(rest)
            if m:
                val = _to_float(m.group(1))
                unit = (m.group(2) or "").lower()
                if unit == "dbd":
                    peak_gain_dbi = val + 2.15
                    header["gain_unit"] = "dBd"
                    header["gain_dbd"] = val
                    gain_note = "MSI Planet GAIN converted from dBd to dBi (+2.15 dB)"
                elif unit == "dbi":
                    peak_gain_dbi = val
                    header["gain_unit"] = "dBi"
                    gain_note = "MSI Planet GAIN recorded directly in dBi"
                else:
                    peak_gain_dbi = val
                    header["gain_unit"] = "unspecified"
                    gain_note = "MSI Planet GAIN unit omitted; used numeric peak as recorded"
            section = None
        elif kw == "TILT":
            header["tilt"] = rest[:80]
            section = None
        elif kw == "COMMENT":
            if len(comments) < 20:
                comments.append(rest[:240])
            section = None
        elif kw == "HORIZONTAL":
            section = "H"
        elif kw == "VERTICAL":
            section = "V"
        elif section in ("H", "V"):
            toks = line.replace(",", " ").split()
            if len(toks) >= 2:
                try:
                    ang = _to_float(toks[0])
                    atten = _to_float(toks[1])
                except ValueError:
                    continue
                if section == "H":
                    h_atten.append((ang, atten))
                else:
                    v_atten.append((ang, atten))

    if not h_atten and not v_atten:
        raise ValueError("MSI Planet file contains no HORIZONTAL or VERTICAL pattern tables")

    if comments:
        header["comments"] = comments

    is_abs = peak_gain_dbi is not None
    ref_peak = peak_gain_dbi if peak_gain_dbi is not None else 0.0
    gain_unit = "dBi" if is_abs else "dB_rel"
    note = gain_note or "MSI Planet attenuation table converted via gain_db = 0 - atten_db (no GAIN header)"

    e_plane = [(ang, ref_peak - atten) for ang, atten in v_atten]
    h_plane = [(ang, ref_peak - atten) for ang, atten in h_atten]

    metrics = _compute_antenna_metrics(
        [],
        e_plane=e_plane,
        h_plane=h_plane,
        is_absolute_gain=is_abs,
        gain_unit=gain_unit,
        method_note=note,
    )
    return {
        "format": "MSI Planet (.msi/.pln)",
        "frequency_hz": freq_hz,
        "header": header,
        "n_points": len(h_atten) + len(v_atten),
        "metrics": metrics,
    }


def _parse_pat(text: str) -> dict[str, Any]:
    """Parse generic ASCII far-field ``.pat`` text."""
    header: dict[str, Any] = {}
    freq_hz: float | None = None
    is_abs = False
    section: str | None = None
    e_plane: list[tuple[float, float]] = []
    h_plane: list[tuple[float, float]] = []
    points: list[dict[str, Any]] = []

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith(("#", "!", ";", "//")):
            body = line.lstrip("#!; /").strip()
            low = body.lower()
            if "e-plane" in low or "e_plane" in low or "vertical" in low:
                section = "E"
            elif "h-plane" in low or "h_plane" in low or "horizontal" in low:
                section = "H"
            if ":" in body or "=" in body:
                sep = ":" if ":" in body else "="
                k, v = body.split(sep, 1)
                kl = k.strip().lower()
                vs = v.strip()
                if kl in ("frequency", "freq"):
                    freq_hz = _parse_freq_hz(vs)
                elif kl in ("name", "model", "antenna", "units", "unit"):
                    header[kl] = vs[:120]
                    if kl in ("units", "unit") and "dbi" in vs.lower():
                        is_abs = True
                elif "dbi" in kl or "dbi" in vs.lower():
                    is_abs = True
            elif body and len(header.get("comments", [])) < 8:
                header.setdefault("comments", []).append(body[:160])
            continue

        low = line.lower()
        if low in ("e-plane", "e_plane", "vertical"):
            section = "E"
            continue
        if low in ("h-plane", "h_plane", "horizontal"):
            section = "H"
            continue
        if ":" in line or "=" in line:
            sep = ":" if ":" in line else "="
            k, v = line.split(sep, 1)
            kl = k.strip().lower()
            vs = v.strip()
            if kl in ("frequency", "freq"):
                freq_hz = _parse_freq_hz(vs)
                continue
            if kl in ("name", "model", "antenna", "units", "unit", "gain"):
                header[kl] = vs[:120]
                if "dbi" in vs.lower():
                    is_abs = True
                continue

        toks = line.replace(",", " ").replace(";", " ").split()
        try:
            vals = [_to_float(t) for t in toks]
        except ValueError:
            continue
        if len(vals) == 2:
            ang, g = vals
            if section == "H":
                h_plane.append((ang, g))
            else:
                e_plane.append((ang, g))
        elif len(vals) >= 3:
            th, ph, g = vals[0], vals[1], vals[2]
            pt: dict[str, Any] = {"theta": th, "phi": ph, "gain_db": g}
            if len(vals) >= 4:
                pt["gain_theta_db"] = vals[2]
                pt["gain_phi_db"] = vals[3]
            points.append(pt)

    if not points and not e_plane and not h_plane:
        raise ValueError("ASCII .pat file contains no recognizable numeric pattern rows")

    metrics = _compute_antenna_metrics(
        points,
        e_plane=e_plane or None,
        h_plane=h_plane or None,
        is_absolute_gain=is_abs,
        gain_unit="dBi" if is_abs else "dB_rel",
        method_note="generic ASCII .pat far-field pattern",
    )
    return {
        "format": "ASCII far-field (.pat)",
        "frequency_hz": freq_hz,
        "header": header,
        "n_points": len(points) + len(e_plane) + len(h_plane),
        "metrics": metrics,
    }


def parse_antenna_text(text: str, ext: str) -> dict[str, Any]:
    """Dispatch an antenna pattern file to its pure-stdlib parser by extension."""
    if "\x00" in text[:4096]:
        raise ValueError("Antenna pattern file could not be read: contains binary data")
    ext_l = ext.lower().lstrip(".")
    if ext_l == "ffd":
        return _parse_ffd(text)
    if ext_l == "ffe":
        return _parse_ffe(text)
    if ext_l in ("msi", "pln"):
        return _parse_msi(text)
    if ext_l == "pat":
        return _parse_pat(text)
    raise ValueError(f"Unsupported antenna pattern extension: .{ext_l}")


class AntennaPatternConnector:
    id = "antenna"
    version = "1"
    extensions = ("ffd", "ffe", "msi", "pln", "pat")

    def extract(self, ctx: ExtractContext) -> Iterable[AssetDraft]:
        rec = ctx.file
        if rec.size > MAX_FILE_MB << 20:
            raise ValueError(f"Antenna pattern file exceeds {MAX_FILE_MB} MB parse limit")
        raw = ctx.read_bytes(limit=(MAX_FILE_MB << 20))
        from ..textutil import decode_touchstone_bytes, has_binary_nul

        if has_binary_nul(raw[:4096]):
            raise ValueError("Antenna pattern file could not be read: binary or corrupt content")
        text = decode_touchstone_bytes(raw)
        parsed = parse_antenna_text(text, rec.ext)

        base = catalog_fields(rec)
        metrics = parsed["metrics"]
        header = parsed["header"]
        freq_hz = parsed.get("frequency_hz")

        from .rfauto_common import redact

        parts: list[str] = [rec.name, parsed["format"]]
        for hk in ("name", "make", "model", "antenna", "notes"):
            if header.get(hk):
                parts.append(str(redact(str(header[hk]))))
        for cm in (header.get("comments") or [])[:8]:
            if str(cm).strip():
                parts.append(str(redact(str(cm).strip())))
        if freq_hz is not None:
            parts.append(f"{freq_hz / 1e9:.6g} GHz" if freq_hz >= 1e9 else f"{freq_hz / 1e6:.6g} MHz")
        if "peak_gain_dbi" in metrics:
            parts.append(f"peak gain {metrics['peak_gain_dbi']} dBi")
        elif "peak_relative_db" in metrics:
            parts.append(f"peak relative {metrics['peak_relative_db']} dB")
        if "hpbw_e_deg" in metrics:
            parts.append(f"HPBW-E {metrics['hpbw_e_deg']} deg")
        if "hpbw_h_deg" in metrics:
            parts.append(f"HPBW-H {metrics['hpbw_h_deg']} deg")
        if "front_to_back_db" in metrics:
            parts.append(f"F/B {metrics['front_to_back_db']} dB")
        if "sll_db" in metrics:
            parts.append(f"SLL {metrics['sll_db']} dB")
        if "xpd_db" in metrics:
            parts.append(f"XPD {metrics['xpd_db']} dB")
        search_text = "\n".join(dict.fromkeys(p for p in parts if p))[:_MAX_TEXT]

        fields: dict[str, Any] = {
            **base,
            "format": parsed["format"],
            "n_points": parsed["n_points"],
            **({"frequency_hz": freq_hz} if freq_hz is not None else {}),
            **({"header": header} if header else {}),
            "derived": True,
            "not_a_solver_result": True,
            "derived_method": metrics["derived_method"],
            "metrics": metrics,
            **{k: v for k, v in metrics.items() if k not in ("derived", "not_a_solver_result", "derived_method")},
        }

        yield AssetDraft(
            kind="antenna_pattern",
            title=rec.name,
            locator="root",
            text=search_text,
            fields=fields,
            tags=["antenna", "antenna_pattern", rec.ext.lower()],
            level=Level.PARSED,
            method="deterministic",
            evidence={"text_sha256": text_hash(search_text), "parser": f"antenna_{rec.ext.lower()}"},
        )
