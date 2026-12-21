"""Parametric spec-to-design finder and read-only S-parameter curve comparison."""

from __future__ import annotations

import csv
import json
import math
import re
from pathlib import Path
from typing import Any

from .context import _REAL, substrate_key
from .diagnose import _pick_quote
from .priors import _is_num
from .store import Store

_DEFAULT_KINDS = ("design_run", "eval_point", "verified_design", "template", "s_param")
_FREQ_SCALE = {"hz": 1e-9, "khz": 1e-6, "mhz": 1e-3, "ghz": 1.0}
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


def _to_db(a: float, b: float, fmt: str) -> float:
    if fmt == "db":
        return float(a)
    if fmt == "ma":
        mag = max(float(a), 1e-12)
    else:  # ri
        mag = max(math.hypot(float(a), float(b)), 1e-12)
    return 20.0 * math.log10(mag)


def _load_touchstone(path: Path) -> tuple[Any, Any, Any | None]:
    import numpy as np

    suffix = path.suffix.lower()
    if len(suffix) < 4 or not suffix.startswith(".s") or not suffix.endswith("p"):
        raise ValueError(f"unsupported Touchstone extension: {path.suffix}")
    n_ports = int(suffix[2:-1])
    unit_scale = 1.0
    fmt = "ma"
    tokens: list[float] = []

    for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.split("!", 1)[0].strip()
        if not line:
            continue
        if line.startswith("#"):
            parts = line[1:].lower().split()
            for tok in parts:
                if tok in _FREQ_SCALE:
                    unit_scale = _FREQ_SCALE[tok]
                elif tok in ("db", "ma", "ri"):
                    fmt = tok
            continue
        tokens.extend(float(x) for x in line.split())

    stride = 1 + 2 * n_ports * n_ports
    if len(tokens) < stride:
        raise ValueError(f"Touchstone file has insufficient numeric tokens: {path.name}")
    n_freq = len(tokens) // stride
    freqs: list[float] = []
    s11: list[float] = []
    s21: list[float] = []
    for i in range(n_freq):
        row = tokens[i * stride : (i + 1) * stride]
        freqs.append(row[0] * unit_scale)
        s11.append(_to_db(row[1], row[2], fmt))
        if n_ports >= 2:
            # 2-port Touchstone orders: S11, S21, S12, S22; >=3-port: S11, S12, ... (index n_ports for S21)
            idx21 = 3 if n_ports == 2 else (1 + 2 * n_ports)
            s21.append(_to_db(row[idx21], row[idx21 + 1], fmt))
    return (
        np.asarray(freqs, dtype=float),
        np.asarray(s11, dtype=float),
        np.asarray(s21, dtype=float) if s21 else None,
    )


def _load_csv_sparams(path: Path) -> tuple[Any, Any, Any | None]:
    import numpy as np

    with path.open("r", encoding="utf-8", errors="replace", newline="") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames:
            raise ValueError(f"empty CSV file: {path.name}")
        cols = {name.strip().lower(): name for name in reader.fieldnames}
        f_col = next(
            (
                cols[k]
                for k in (
                    "freq_ghz",
                    "f_ghz",
                    "freq_mhz",
                    "f_mhz",
                    "freq_khz",
                    "f_khz",
                    "freq_hz",
                    "f_hz",
                    "freq",
                    "frequency",
                )
                if k in cols
            ),
            None,
        )
        if f_col is None:
            raise ValueError(f"no frequency column found in {path.name}")
        rows = list(reader)
    if not rows:
        raise ValueError(f"no data rows in {path.name}")

    raw_freqs = np.asarray([float(r[f_col]) for r in rows], dtype=float)
    f_low = f_col.lower()
    if "ghz" in f_low:
        scale = 1.0
    elif "mhz" in f_low:
        scale = 1e-3
    elif "khz" in f_low:
        scale = 1e-6
    elif "hz" in f_low:
        scale = 1e-9
    else:
        # Bare 'freq'/'frequency': infer unit safely by order of magnitude.
        max_f = float(np.max(np.abs(raw_freqs))) if raw_freqs.size else 0.0
        if max_f >= 1e6:
            scale = 1e-9
        elif max_f >= 1e3:
            scale = 1e-3
        else:
            scale = 1.0
    freqs = raw_freqs * scale
    if "s11_db" in cols:
        s11 = np.asarray([float(r[cols["s11_db"]]) for r in rows], dtype=float)
    elif "s11_re" in cols and "s11_im" in cols:
        s11 = np.asarray([_to_db(float(r[cols["s11_re"]]), float(r[cols["s11_im"]]), "ri") for r in rows], dtype=float)
    elif "s11_mag" in cols:
        s11 = np.asarray([_to_db(float(r[cols["s11_mag"]]), 0.0, "ma") for r in rows], dtype=float)
    else:
        raise ValueError(f"no S11 column found in {path.name}")

    s21: Any | None = None
    if "s21_db" in cols:
        s21 = np.asarray([float(r[cols["s21_db"]]) for r in rows], dtype=float)
    elif "s21_re" in cols and "s21_im" in cols:
        s21 = np.asarray([_to_db(float(r[cols["s21_re"]]), float(r[cols["s21_im"]]), "ri") for r in rows], dtype=float)
    elif "s21_mag" in cols:
        s21 = np.asarray([_to_db(float(r[cols["s21_mag"]]), 0.0, "ma") for r in rows], dtype=float)
    return freqs, s11, s21


def _load_curve(path: Path) -> tuple[Any, Any, Any | None]:
    if not path.is_file():
        raise ValueError(f"curve file not found: {path}")
    if path.suffix.lower() == ".csv":
        return _load_csv_sparams(path)
    return _load_touchstone(path)


def compare_s_param_curves(
    path_a: Path,
    path_b: Path,
    *,
    band_ghz: list[float] | None = None,
) -> dict[str, Any]:
    """Compare two Touchstone (.sNp) or S-parameter CSV curves on their overlapping frequency grid."""
    import numpy as np

    fa, s11_a, s21_a = _load_curve(Path(path_a))
    fb, s11_b, s21_b = _load_curve(Path(path_b))

    order_a, order_b = np.argsort(fa), np.argsort(fb)
    fa, s11_a = fa[order_a], s11_a[order_a]
    fb, s11_b = fb[order_b], s11_b[order_b]
    if s21_a is not None:
        s21_a = s21_a[order_a]
    if s21_b is not None:
        s21_b = s21_b[order_b]

    lo = max(float(fa[0]), float(fb[0]))
    hi = min(float(fa[-1]), float(fb[-1]))
    if band_ghz and len(band_ghz) == 2:
        lo = max(lo, min(float(band_ghz[0]), float(band_ghz[1])))
        hi = min(hi, max(float(band_ghz[0]), float(band_ghz[1])))
    if hi <= lo:
        raise ValueError("no overlapping frequency band between the two S-parameter curves")

    n_a = int(np.sum((fa >= lo) & (fa <= hi)))
    n_b = int(np.sum((fb >= lo) & (fb <= hi)))
    n_grid = max(2, min(max(n_a, n_b, 2), 201))
    grid = np.linspace(lo, hi, n_grid)

    ia = np.interp(grid, fa, s11_a)
    ib = np.interp(grid, fb, s11_b)
    diff = ia - ib
    rmse = float(np.sqrt(np.mean(diff ** 2)))
    mae = float(np.mean(np.abs(diff)))
    corr: float | None = None
    if float(np.std(ia)) > 1e-9 and float(np.std(ib)) > 1e-9:
        corr = float(np.corrcoef(ia, ib)[0, 1])

    out: dict[str, Any] = {
        "derived": True,
        "derived_method": "interpolated_s_param_curve_comparison",
        "overlap_band_ghz": [round(lo, 6), round(hi, 6)],
        "grid_points": n_grid,
        "s11_db_rmse": round(rmse, 4),
        "s11_db_mae": round(mae, 4),
        "s11_db_corr": round(corr, 4) if corr is not None else None,
        "s11_min_a_db": round(float(np.min(ia)), 4),
        "s11_min_b_db": round(float(np.min(ib)), 4),
    }
    if s21_a is not None and s21_b is not None:
        i21_a = np.interp(grid, fa, s21_a)
        i21_b = np.interp(grid, fb, s21_b)
        d21 = i21_a - i21_b
        out["s21_db_rmse"] = round(float(np.sqrt(np.mean(d21 ** 2))), 4)
        out["s21_db_mae"] = round(float(np.mean(np.abs(d21))), 4)
    return out
