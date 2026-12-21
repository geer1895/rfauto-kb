"""Parametric spec-to-design finder and read-only S-parameter curve comparison."""

from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any

from .context import _REAL, substrate_key
from .diagnose import _pick_quote
from .priors import _is_num
from .store import Store
from .waveforms import (
    _linear_resample,
    _linspace,
    load_csv_sparams_curves,
    load_touchstone_curves,
)

_DEFAULT_KINDS = ("design_run", "eval_point", "verified_design", "template", "s_param")
_BAND_SUFFIX = re.compile(r"@(\d+(?:\.\d+)?)\s*-\s*(\d+(?:\.\d+)?)$")


def _extract_band_ghz(fields: dict[str, Any]) -> tuple[float, float] | None:
    for key in ("band_ghz", "freq_range_ghz"):
        band = fields.get(key)
        if isinstance(band, list) and len(band) == 2 and _is_num(band[0]) and _is_num(band[1]):
            lo, hi = float(band[0]), float(band[1])
            return (min(lo, hi), max(lo, hi))
    if _is_num(fields.get("f_min_hz")) and _is_num(fields.get("f_max_hz")):
        lo, hi = float(fields["f_min_hz"]) * 1e-9, float(fields["f_max_hz"]) * 1e-9
        return (min(lo, hi), max(lo, hi))
    if _is_num(fields.get("f0_ghz")):
        f0 = float(fields["f0_ghz"])
        return (f0, f0)
    params = fields.get("params")
    if isinstance(params, dict) and _is_num(params.get("f0_ghz")):
        f0 = float(params["f0_ghz"])
        return (f0, f0)
    return None


def _match_band_suffixed(
    container: dict[str, Any],
    prefixes: tuple[str, ...],
    target_band: tuple[float, float] | None,
    *,
    exclude_substrings: tuple[str, ...] = (),
) -> float | None:
    if target_band is None:
        return None
    tc = 0.5 * (target_band[0] + target_band[1])
    best: tuple[int, float, float] | None = None
    for k, v in container.items():
        if not _is_num(v):
            continue
        low_k = str(k).lower()
        if any(bad in low_k for bad in exclude_substrings):
            continue
        if not any(low_k.startswith(pref) for pref in prefixes):
            continue
        m = _BAND_SUFFIX.search(low_k)
        if not m:
            continue
        lo, hi = min(float(m.group(1)), float(m.group(2))), max(float(m.group(1)), float(m.group(2)))
        covers = lo <= target_band[0] + 1e-6 and hi >= target_band[1] - 1e-6
        overlaps = hi >= target_band[0] - 1e-6 and lo <= target_band[1] + 1e-6
        if not covers and not overlaps:
            continue
        tier = 0 if covers else 1
        dist = abs(0.5 * (lo + hi) - tc)
        cand = (tier, dist, float(v))
        if best is None or cand < best:
            best = cand
    return best[2] if best is not None else None


def _extract_s11_db(fields: dict[str, Any], *, target_band: tuple[float, float] | None = None) -> float | None:
    """Extract worst in-band S11 (dB). Never substitutes single-point dip ``s11_db_min_in_band``."""
    for container_key in ("outcome", "metrics"):
        c = fields.get(container_key)
        if isinstance(c, dict):
            band_val = _match_band_suffixed(c, ("s11_db_max",), target_band, exclude_substrings=("min",))
            if band_val is not None:
                return band_val
            for key in ("s11_db_max_in_band", "s11_max_db"):
                if _is_num(c.get(key)):
                    return float(c[key])
            for k, v in c.items():
                low_k = str(k).lower()
                if low_k.startswith("s11_db_max") and "min" not in low_k and _is_num(v):
                    return float(v)
    if _is_num(fields.get("s11_max_db")):
        return float(fields["s11_max_db"])
    return None


def _extract_s11_min_db(fields: dict[str, Any], *, target_band: tuple[float, float] | None = None) -> float | None:
    """Extract single-point deepest dip ``s11_db_min_in_band`` separately from worst in-band S11."""
    for container_key in ("outcome", "metrics"):
        c = fields.get(container_key)
        if isinstance(c, dict):
            band_val = _match_band_suffixed(c, ("s11_db_min",), target_band, exclude_substrings=("max",))
            if band_val is not None:
                return band_val
            for key in ("s11_db_min_in_band", "s11_min_db"):
                if _is_num(c.get(key)):
                    return float(c[key])
            for k, v in c.items():
                low_k = str(k).lower()
                if low_k.startswith("s11_db_min") and "max" not in low_k and _is_num(v):
                    return float(v)
    if _is_num(fields.get("s11_min_db")):
        return float(fields["s11_min_db"])
    return None


def _extract_s21_db(fields: dict[str, Any], *, target_band: tuple[float, float] | None = None) -> float | None:
    for container_key in ("outcome", "metrics"):
        c = fields.get(container_key)
        if isinstance(c, dict):
            band_val = _match_band_suffixed(
                c,
                ("s21_db_mean", "s21_db_min", "s21_db_"),
                target_band,
                exclude_substrings=("ripple",),
            )
            if band_val is not None:
                return band_val
            for key in ("s21_db_mean_in_band", "s21_db_min_in_band", "s21_max_db"):
                if _is_num(c.get(key)):
                    return float(c[key])
            for k, v in c.items():
                low_k = str(k).lower()
                if low_k.startswith("s21_db_") and "ripple" not in low_k and _is_num(v):
                    return float(v)
    for direct in ("s21_max_db", "s21_min_db"):
        if _is_num(fields.get(direct)):
            return float(fields[direct])
    return None


def find_by_spec(
    store: Store,
    *,
    f0_ghz: float | None = None,
    band_ghz: list[float] | None = None,
    s11_max_db: float | None = None,
    s21_min_db: float | None = None,
    n_ports: int | None = None,
    substrate: str | None = None,
    template_family: str | None = None,
    fidelity: str | None = None,
    allow_fake: bool = False,
    kinds: list[str] | None = None,
    limit: int = 20,
    include_unverified: bool = False,
) -> dict[str, Any]:
    """Filter and rank recorded designs/runs/S-params meeting explicit electrical specs."""
    target_band: tuple[float, float] | None = None
    if band_ghz and len(band_ghz) == 2:
        target_band = (min(float(band_ghz[0]), float(band_ghz[1])), max(float(band_ghz[0]), float(band_ghz[1])))
    elif f0_ghz is not None:
        target_band = (float(f0_ghz), float(f0_ghz))

    kept_kinds = list(kinds) if kinds else list(_DEFAULT_KINDS)
    marks = ",".join("?" * len(kept_kinds))
    rows = store.conn.execute(
        f"SELECT asset_id, kind, title, locator, fields_json FROM assets WHERE kind IN ({marks})",
        kept_kinds,
    ).fetchall()

    from .contract_bridge import is_contract_verified

    matches: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    scanned = 0
    for row in rows:
        scanned += 1
        fields = json.loads(row["fields_json"] or "{}")
        if not include_unverified and is_contract_verified(fields) is False:
            continue
        tier = str(fields.get("fidelity_tier") or fields.get("channel") or "unknown")
        if not allow_fake and tier == "fake":
            continue
        if fidelity and tier != fidelity:
            continue
        tpl = fields.get("template_family") or fields.get("template")
        if template_family and tpl != template_family:
            continue
        sub = fields.get("substrate")
        if substrate:
            if not sub or substrate_key(substrate) not in substrate_key(sub):
                continue
        if n_ports is not None:
            rec_ports = fields.get("n_ports")
            if rec_ports is None or int(rec_ports) != int(n_ports):
                continue

        band = _extract_band_ghz(fields)
        band_dist = 0.0
        band_covers = True
        if target_band is not None:
            if band is None:
                continue
            if not (band[0] <= target_band[0] + 1e-6 and band[1] >= target_band[1] - 1e-6):
                continue
            target_c = 0.5 * (target_band[0] + target_band[1])
            rec_c = 0.5 * (band[0] + band[1])
            band_dist = abs(rec_c - target_c)

        s11 = _extract_s11_db(fields, target_band=target_band)
        s11_dip = _extract_s11_min_db(fields, target_band=target_band)
        s11_margin: float | None = None
        if s11_max_db is not None:
            if s11 is None or s11 > float(s11_max_db):
                continue
            s11_margin = round(float(s11_max_db) - s11, 4)

        s21 = _extract_s21_db(fields, target_band=target_band)
        s21_margin: float | None = None
        if s21_min_db is not None:
            if s21 is None or s21 < float(s21_min_db):
                continue
            s21_margin = round(s21 - float(s21_min_db), 4)

        tier_rank = 0 if tier in _REAL else (1 if tier == "unknown" else 2)
        margins = [m for m in (s11_margin, s21_margin) if m is not None]
        min_margin = min(margins) if margins else 0.0
        cost = float(fields["cost"]) if _is_num(fields.get("cost")) else 1e6

        entry = {
            "asset_id": row["asset_id"],
            "kind": row["kind"],
            "title": row["title"],
            "locator": row["locator"],
            "template_family": tpl,
            "fidelity_tier": tier,
            "substrate": sub,
            "band_ghz": list(band) if band else None,
            "n_ports": fields.get("n_ports"),
            "cost": fields.get("cost"),
            "params": fields.get("params") or fields.get("nominal_params"),
            "metrics": {
                "s11_db": round(s11, 4) if s11 is not None else None,
                "s11_min_db": round(s11_dip, 4) if s11_dip is not None else None,
                "s21_db": round(s21, 4) if s21 is not None else None,
            },
            "spec_check": {
                "band_covers_target": band_covers if target_band is not None else None,
                "s11_margin_db": s11_margin,
                "s21_margin_db": s21_margin,
            },
        }
        sort_key = (tier_rank, round(band_dist, 6), -min_margin, cost, row["asset_id"])
        matches.append((sort_key, entry))

    matches.sort(key=lambda item: item[0])
    chosen = [item[1] for item in matches[: max(limit, 1)]]

    citations: list[dict[str, Any]] = []
    for entry in chosen:
        asset = store.get_asset(entry["asset_id"])
        files = [{"root": f["root"], "path": f["rel_path"]} for f in (asset or {}).get("files", [])[:3]]
        entry["files"] = files
        if len(citations) < 5 and asset is not None:
            cite: dict[str, Any] = {
                "claim": f"Spec match {entry['kind']} {entry['asset_id']}",
                "asset_id": entry["asset_id"],
                "quote": _pick_quote(asset),
            }
            if files:
                cite["expected_path"] = files[0]["path"]
            citations.append(cite)

    return {
        "specs": {
            "f0_ghz": f0_ghz,
            "band_ghz": band_ghz,
            "s11_max_db": s11_max_db,
            "s21_min_db": s21_min_db,
            "n_ports": n_ports,
            "substrate": substrate,
            "template_family": template_family,
            "fidelity": fidelity,
            "allow_fake": allow_fake,
        },
        "scanned": scanned,
        "total_matches": len(matches),
        "hits": chosen,
        "citations": citations,
    }


def _load_touchstone(path: Path) -> tuple[list[float], list[float], list[float] | None]:
    curves = load_touchstone_curves(path)
    freqs = [f * 1e-9 for f in curves["freqs_hz"]]
    s11 = curves["s11_db"]
    if s11 is None:
        raise ValueError(f"no S11 data found in {path.name}")
    return freqs, list(s11), list(curves["s21_db"]) if curves["s21_db"] is not None else None


def _load_csv_sparams(path: Path) -> tuple[list[float], list[float], list[float] | None]:
    curves = load_csv_sparams_curves(path)
    freqs = [f * 1e-9 for f in curves["freqs_hz"]]
    s11 = curves["s11_db"]
    if s11 is None:
        raise ValueError(f"no S11 column found in {path.name}")
    return freqs, list(s11), list(curves["s21_db"]) if curves["s21_db"] is not None else None


def _load_curve(path: Path) -> tuple[list[float], list[float], list[float] | None]:
    if not path.is_file():
        raise ValueError(f"curve file not found: {path}")
    if path.suffix.lower() == ".csv":
        return _load_csv_sparams(path)
    return _load_touchstone(path)


def _sort_curve(
    freqs: list[float],
    s11: list[float],
    s21: list[float] | None,
) -> tuple[list[float], list[float], list[float] | None]:
    order = sorted(range(len(freqs)), key=lambda i: freqs[i])
    fa = [freqs[i] for i in order]
    s11_s = [s11[i] for i in order]
    s21_s = [s21[i] for i in order] if s21 is not None else None
    return fa, s11_s, s21_s


def _pearson(xs: list[float], ys: list[float]) -> float | None:
    n = len(xs)
    if n < 2:
        return None
    mx = sum(xs) / n
    my = sum(ys) / n
    vx = sum((x - mx) ** 2 for x in xs)
    vy = sum((y - my) ** 2 for y in ys)
    if vx <= 1e-18 or vy <= 1e-18:
        return None
    cov = sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True))
    return cov / math.sqrt(vx * vy)


def _curve_error_metrics(
    a: list[float],
    b: list[float],
) -> tuple[float, float]:
    pairs = [(x, y) for x, y in zip(a, b, strict=True) if math.isfinite(x) and math.isfinite(y)]
    if not pairs:
        raise ValueError("no finite overlapping S-parameter values to compare")
    diffs = [x - y for x, y in pairs]
    rmse = math.sqrt(sum(d * d for d in diffs) / len(diffs))
    mae = sum(abs(d) for d in diffs) / len(diffs)
    return rmse, mae


def compare_s_param_curves(
    path_a: Path,
    path_b: Path,
    *,
    band_ghz: list[float] | None = None,
) -> dict[str, Any]:
    """Compare two Touchstone (.sNp) or S-parameter CSV curves on their overlapping frequency grid (pure Python)."""
    fa, s11_a, s21_a = _sort_curve(*_load_curve(Path(path_a)))
    fb, s11_b, s21_b = _sort_curve(*_load_curve(Path(path_b)))

    lo = max(fa[0], fb[0])
    hi = min(fa[-1], fb[-1])
    if band_ghz and len(band_ghz) == 2:
        lo = max(lo, min(float(band_ghz[0]), float(band_ghz[1])))
        hi = min(hi, max(float(band_ghz[0]), float(band_ghz[1])))
    if hi <= lo:
        raise ValueError("no overlapping frequency band between the two S-parameter curves")

    n_a = sum(1 for f in fa if lo <= f <= hi)
    n_b = sum(1 for f in fb if lo <= f <= hi)
    n_grid = max(2, min(max(n_a, n_b, 2), 201))
    grid = _linspace(lo, hi, n_grid)

    ia = _linear_resample(fa, s11_a, grid)
    ib = _linear_resample(fb, s11_b, grid)
    finite_pairs = [(x, y) for x, y in zip(ia, ib, strict=True) if math.isfinite(x) and math.isfinite(y)]
    if not finite_pairs:
        raise ValueError("no finite overlapping S11 values between the two curves")
    ia_f = [x for x, _ in finite_pairs]
    ib_f = [y for _, y in finite_pairs]
    rmse, mae = _curve_error_metrics(ia_f, ib_f)
    corr = _pearson(ia_f, ib_f)

    out: dict[str, Any] = {
        "derived": True,
        "derived_method": "interpolated_s_param_curve_comparison",
        "overlap_band_ghz": [round(lo, 6), round(hi, 6)],
        "grid_points": n_grid,
        "s11_db_rmse": round(rmse, 4),
        "s11_db_mae": round(mae, 4),
        "s11_db_corr": round(corr, 4) if corr is not None else None,
        "s11_min_a_db": round(min(ia_f), 4),
        "s11_min_b_db": round(min(ib_f), 4),
    }
    if s21_a is not None and s21_b is not None:
        i21_a = _linear_resample(fa, s21_a, grid)
        i21_b = _linear_resample(fb, s21_b, grid)
        rmse21, mae21 = _curve_error_metrics(i21_a, i21_b)
        out["s21_db_rmse"] = round(rmse21, 4)
        out["s21_db_mae"] = round(mae21, 4)
    return out
