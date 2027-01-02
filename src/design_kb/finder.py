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

_DEFAULT_KINDS = ("design_run", "eval_point", "verified_design", "template", "s_param", "design")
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


def _has_band_suffixed(
    container: dict[str, Any],
    prefixes: tuple[str, ...],
    *,
    exclude_substrings: tuple[str, ...] = (),
) -> bool:
    for k, v in container.items():
        if not _is_num(v):
            continue
        low_k = str(k).lower()
        if any(bad in low_k for bad in exclude_substrings):
            continue
        if any(low_k.startswith(pref) for pref in prefixes) and _BAND_SUFFIX.search(low_k):
            return True
    return False


def _extract_s11_db(fields: dict[str, Any], *, target_band: tuple[float, float] | None = None) -> float | None:
    """Extract worst in-band S11 (dB). Never substitutes single-point dip ``s11_db_min_in_band``."""
    containers = [c for ck in ("outcome", "metrics") if isinstance((c := fields.get(ck)), dict)]
    if target_band is not None:
        for c in containers:
            band_val = _match_band_suffixed(c, ("s11_db_max",), target_band, exclude_substrings=("min",))
            if band_val is not None:
                return band_val
        if any(_has_band_suffixed(c, ("s11_db_max",), exclude_substrings=("min",)) for c in containers):
            return None
    for c in containers:
        for key in ("s11_db_max_in_band", "s11_max_db"):
            if _is_num(c.get(key)):
                return float(c[key])
        for k, v in c.items():
            low_k = str(k).lower()
            if "@" in low_k:
                continue
            if low_k.startswith("s11_db_max") and "min" not in low_k and _is_num(v):
                return float(v)
    if _is_num(fields.get("s11_max_db")):
        return float(fields["s11_max_db"])
    return None


def _extract_s11_min_db(fields: dict[str, Any], *, target_band: tuple[float, float] | None = None) -> float | None:
    """Extract single-point deepest dip ``s11_db_min_in_band`` separately from worst in-band S11."""
    containers = [c for ck in ("outcome", "metrics") if isinstance((c := fields.get(ck)), dict)]
    if target_band is not None:
        for c in containers:
            band_val = _match_band_suffixed(c, ("s11_db_min",), target_band, exclude_substrings=("max",))
            if band_val is not None:
                return band_val
        if any(_has_band_suffixed(c, ("s11_db_min",), exclude_substrings=("max",)) for c in containers):
            return None
    for c in containers:
        for key in ("s11_db_min_in_band", "s11_min_db"):
            if _is_num(c.get(key)):
                return float(c[key])
        for k, v in c.items():
            low_k = str(k).lower()
            if "@" in low_k:
                continue
            if low_k.startswith("s11_db_min") and "max" not in low_k and _is_num(v):
                return float(v)
    if _is_num(fields.get("s11_min_db")):
        return float(fields["s11_min_db"])
    return None


def _extract_s21_db(fields: dict[str, Any], *, target_band: tuple[float, float] | None = None) -> float | None:
    """Extract worst-case minimum in-band S21 (dB) for ``S21 >= limit`` specs.

    Never substitutes ``s21_max_db`` for a lower-bound check, prefers any ``min``
    key across ``outcome``/``metrics``/top-level before ``mean``, and never falls
    back to a disjoint ``@lo-hi`` band suffix when ``target_band`` is provided.
    """
    containers = [c for ck in ("outcome", "metrics") if isinstance((c := fields.get(ck)), dict)]
    if target_band is not None:
        for c in containers:
            band_val = _match_band_suffixed(
                c, ("s21_db_min",), target_band, exclude_substrings=("ripple", "max")
            )
            if band_val is not None:
                return band_val
        for c in containers:
            band_val = _match_band_suffixed(
                c, ("s21_db_mean", "s21_db_"), target_band, exclude_substrings=("ripple", "max")
            )
            if band_val is not None:
                return band_val
        if any(
            _has_band_suffixed(
                c, ("s21_db_min", "s21_db_mean", "s21_db_"), exclude_substrings=("ripple", "max")
            )
            for c in containers
        ):
            return None
    # Pass 1: prefer worst-case minimum keys across all containers and top-level fields.
    for c in containers:
        for key in ("s21_db_min_in_band", "s21_min_db"):
            if _is_num(c.get(key)):
                return float(c[key])
    for direct in ("s21_min_db", "s21_db_min_in_band"):
        if _is_num(fields.get(direct)):
            return float(fields[direct])
    # Pass 2: only fall back to mean/other non-max, non-ripple, non-@band keys when no min exists.
    for c in containers:
        if _is_num(c.get("s21_db_mean_in_band")):
            return float(c["s21_db_mean_in_band"])
        for k, v in c.items():
            low_k = str(k).lower()
            if "@" in low_k:
                continue
            if low_k.startswith("s21_db_") and "ripple" not in low_k and "max" not in low_k and _is_num(v):
                return float(v)
    return None


def _fetch_assets_by_ids(store: Store, asset_ids: list[str]) -> list[Any]:
    rows: list[Any] = []
    for start in range(0, len(asset_ids), 400):
        chunk = asset_ids[start : start + 400]
        marks = ",".join("?" * len(chunk))
        rows.extend(
            store.conn.execute(
                f"SELECT asset_id, kind, title, locator, fields_json FROM assets WHERE asset_id IN ({marks})",
                chunk,
            ).fetchall()
        )
    return rows


def _facet_candidate_ids(
    store: Store,
    *,
    kept_kinds: list[str],
    target_band: tuple[float, float] | None,
    s11_max_db: float | None,
    s21_min_db: float | None,
    n_ports: int | None,
    substrate: str | None,
    template_family: str | None,
    allow_fake: bool,
    include_unverified: bool,
) -> list[str] | None:
    """Use indexed ``design_facets`` to narrow candidate ``asset_id``s.

    Returns ``None`` when ``design_facets`` has no rows for ``kept_kinds`` while
    ``assets`` does (caller falls back to legacy scan).
    """
    marks = ",".join("?" * len(kept_kinds))
    try:
        has_facet = store.conn.execute(
            f"SELECT 1 FROM design_facets WHERE kind IN ({marks}) LIMIT 1",
            kept_kinds,
        ).fetchone()
    except Exception:
        return None
    if has_facet is None:
        return None

    clauses = [f"kind IN ({marks})"]
    params: list[Any] = list(kept_kinds)
    if template_family:
        clauses.append("template = ?")
        params.append(template_family)
    if not include_unverified:
        clauses.append("(contract_verified IS NULL OR contract_verified != 0)")
    if not allow_fake:
        clauses.append("LOWER(fidelity_tier) != 'fake'")
    if n_ports is not None:
        clauses.append("n_ports = ?")
        params.append(int(n_ports))
    if substrate:
        sub_norm = substrate_key(substrate)
        if sub_norm:
            clauses.append("LOWER(REPLACE(REPLACE(REPLACE(substrate, '-', ''), '_', ''), ' ', '')) LIKE ?")
            params.append(f"%{sub_norm}%")
    if target_band is not None:
        clauses.append("f_min_ghz IS NOT NULL AND f_max_ghz IS NOT NULL AND f_min_ghz <= ? AND f_max_ghz >= ?")
        params.extend((target_band[0] + 1e-6, target_band[1] - 1e-6))
    # Only push scalar S11/S21 bounds into SQL when no multi-band target ambiguity exists.
    if s11_max_db is not None and target_band is None:
        clauses.append("s11_max_db IS NOT NULL AND s11_max_db <= ?")
        params.append(float(s11_max_db))
    if s21_min_db is not None and target_band is None:
        clauses.append("s21_min_db IS NOT NULL AND s21_min_db >= ?")
        params.append(float(s21_min_db))
    where = " AND ".join(clauses)
    id_rows = store.conn.execute(f"SELECT asset_id FROM design_facets WHERE {where}", params).fetchall()
    return [str(r[0]) for r in id_rows]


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
    cand_ids = _facet_candidate_ids(
        store,
        kept_kinds=kept_kinds,
        target_band=target_band,
        s11_max_db=s11_max_db,
        s21_min_db=s21_min_db,
        n_ports=n_ports,
        substrate=substrate,
        template_family=template_family,
        allow_fake=allow_fake,
        include_unverified=include_unverified,
    )
    from .contract_bridge import is_contract_untrusted_for_prior, is_contract_verified
    from .nda import nda_asset_ids

    nda_blocked = nda_asset_ids(store)
    if cand_ids is not None:
        rows = _fetch_assets_by_ids(store, [aid for aid in cand_ids if aid not in nda_blocked])
    else:
        marks = ",".join("?" * len(kept_kinds))
        rows = [
            r
            for r in store.conn.execute(
                f"SELECT asset_id, kind, title, locator, fields_json FROM assets WHERE kind IN ({marks})",
                kept_kinds,
            ).fetchall()
            if str(r["asset_id"]) not in nda_blocked
        ]

    matches: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    scanned = 0
    for row in rows:
        scanned += 1
        fields = json.loads(row["fields_json"] or "{}")
        if not include_unverified and is_contract_untrusted_for_prior(fields):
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

        cv_out = is_contract_verified(fields)
        audit_obj = fields.get("contract_audit") if isinstance(fields.get("contract_audit"), dict) else {}
        ev_raw = audit_obj.get("evidence_complete") if "evidence_complete" in audit_obj else fields.get("evidence_complete")
        ev_out: bool | None = ev_raw if isinstance(ev_raw, bool) else None
        entry = {
            "asset_id": row["asset_id"],
            "kind": row["kind"],
            "title": row["title"],
            "locator": row["locator"],
            "template_family": tpl,
            "fidelity_tier": tier,
            "physics_verified": cv_out,
            "evidence_complete": ev_out,
            "contract_verified": cv_out,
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

    warnings: list[str] = []
    if any(entry.get("contract_verified") is not True for entry in chosen):
        warnings.append("unverified record included")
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
        **({"warnings": warnings} if warnings else {}),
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
    if path.is_dir():
        raise ValueError(f"curve path is a directory, not a file: {path} (expected .sNp/.ts, .cti/.mdf, or .csv)")
    if not path.is_file():
        raise ValueError(f"curve file not found: {path}")
    ext = path.suffix.lower().lstrip(".")
    if ext == "csv":
        return _load_csv_sparams(path)
    if ext in ("cti", "cit", "cta", "cft", "mdf"):
        from .waveform_features import _s_key, detect_port_roles, load_multiport_curves

        mp = load_multiport_curves(path)
        roles = detect_port_roles(int(mp["n_ports"]), mp.get("s_params_complex"), port_names=mp.get("port_names"))
        p_in = int(roles["input_port"])
        outs = [int(p) for p in roles["output_ports"]]
        main_out = outs[0] if outs else (2 if int(mp["n_ports"]) >= 2 and p_in != 2 else None)
        s_comp = mp.get("s_params_complex") or {}
        s11_raw = s_comp.get(_s_key(p_in, p_in))
        if not s11_raw:
            raise ValueError(f"no S{p_in}{p_in} data found in {path.name}")
        freqs = [f * 1e-9 for f in mp["freqs_hz"]]
        s11_db = [
            20.0 * math.log10(max(abs(v), 1e-12)) if (v is not None and math.isfinite(v.real) and math.isfinite(v.imag)) else math.nan
            for v in s11_raw
        ]
        s21_db: list[float] | None = None
        if main_out is not None:
            s21_raw = s_comp.get(_s_key(main_out, p_in)) or s_comp.get(_s_key(p_in, main_out))
            if s21_raw:
                s21_db = [
                    20.0 * math.log10(max(abs(v), 1e-12)) if (v is not None and math.isfinite(v.real) and math.isfinite(v.imag)) else math.nan
                    for v in s21_raw
                ]
        return freqs, s11_db, s21_db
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


_SYMPTOM_KEYWORDS: dict[str, tuple[str, ...]] = {
    "resonant_freq_shifted_up": ("resonant", "resonance", "freq", "shift", "high", "谐振", "频率", "偏高", "偏移"),
    "resonant_freq_shifted_down": ("resonant", "resonance", "freq", "shift", "low", "谐振", "频率", "偏低", "偏移"),
    "return_loss_degraded": ("return loss", "s11", "match", "mismatch", "reflection", "回波", "匹配", "失配"),
    "insertion_loss_degraded": ("insertion loss", "s21", "loss", "attenuation", "插损", "损耗", "衰减"),
    "imped_discontinuity_shifted": ("impedance", "discontinuity", "tdr", "via", "launch", "transition", "阻抗", "不连续", "反射"),
    "amplitude_imbalance_increased": ("amplitude imbalance", "amp imbalance", "imbalance", "power split", "幅度不平衡", "不平衡"),
    "phase_imbalance_increased": ("phase imbalance", "phase diff", "phase", "相位不平衡", "相位"),
    "group_delay_ripple_increased": ("group delay", "dispersion", "ripple", "群时延", "色散"),
    "poor_isolation": ("isolation", "crosstalk", "s41", "s14", "s32", "s23", "leakage", "隔离", "串扰", "泄漏"),
}


def _compute_feature_delta(
    fa: dict[str, Any] | None,
    fb: dict[str, Any] | None,
) -> dict[str, Any]:
    def _diff(key: str) -> float | None:
        if not fa or not fb:
            return None
        va, vb = fa.get(key), fb.get(key)
        if _is_num(va) and _is_num(vb):
            return round(float(vb) - float(va), 6)
        return None

    delta_f_res = _diff("f_res_ghz")
    delta_s11_min = _diff("s11_min_db")
    delta_s21_med = _diff("s21_median_db")
    delta_amp_imb = _diff("amp_imbalance_db")
    delta_ph_imb = _diff("phase_imbalance_deg")
    delta_gd_rip = _diff("gd_ripple_ns")
    delta_iso = _diff("isolation_min_db")

    tdr_peak_shift_ps: float | None = None
    peaks_a = (fa or {}).get("tdr_peaks") or []
    peaks_b = (fb or {}).get("tdr_peaks") or []
    if peaks_a and peaks_b:
        da = peaks_a[0].get("delay_ps")
        db = peaks_b[0].get("delay_ps")
        if _is_num(da) and _is_num(db):
            tdr_peak_shift_ps = round(float(db) - float(da), 3)

    symptoms: list[str] = []
    if delta_f_res is not None:
        ref_f = abs(float((fa or {}).get("f_res_ghz") or 0.0))
        rel_shift = abs(delta_f_res) / ref_f if ref_f > 0.0 else 0.0
        if abs(delta_f_res) >= 0.01 or rel_shift >= 0.005:
            symptoms.append(
                "resonant_freq_shifted_up" if delta_f_res > 0.0 else "resonant_freq_shifted_down"
            )
    if delta_s11_min is not None and delta_s11_min >= 2.0:
        symptoms.append("return_loss_degraded")
    if delta_s21_med is not None and delta_s21_med <= -1.0:
        symptoms.append("insertion_loss_degraded")
    if tdr_peak_shift_ps is not None and abs(tdr_peak_shift_ps) >= 10.0:
        symptoms.append("imped_discontinuity_shifted")
    if delta_amp_imb is not None and delta_amp_imb >= 0.5:
        symptoms.append("amplitude_imbalance_increased")
    if delta_ph_imb is not None and delta_ph_imb >= 5.0:
        symptoms.append("phase_imbalance_increased")
    if delta_gd_rip is not None and delta_gd_rip >= 0.1:
        symptoms.append("group_delay_ripple_increased")
    if delta_iso is not None and delta_iso >= 3.0:
        symptoms.append("poor_isolation")

    return {
        "convention": "b_minus_a",
        "delta_f_res_ghz": delta_f_res,
        "delta_s11_min_db": round(delta_s11_min, 4) if delta_s11_min is not None else None,
        "delta_s21_median_db": round(delta_s21_med, 4) if delta_s21_med is not None else None,
        "delta_isolation_min_db": round(delta_iso, 4) if delta_iso is not None else None,
        "tdr_peak_shift_ps": tdr_peak_shift_ps,
        "symptoms": symptoms,
    }


def _match_rules_for_symptoms(
    store: Store,
    symptoms: list[str],
    *,
    limit: int = 5,
    exclude_nda: bool = True,
) -> list[dict[str, Any]]:
    if not symptoms:
        return []
    blocked: set[str] = set()
    if exclude_nda:
        from .nda import nda_asset_ids

        blocked = nda_asset_ids(store)
    rows = store.conn.execute(
        "SELECT asset_id, title, locator, text FROM assets WHERE kind = 'rule'"
    ).fetchall()
    scored: list[tuple[int, str, dict[str, Any]]] = []
    for row in rows:
        if str(row["asset_id"]) in blocked:
            continue
        haystack = f"{row['title'] or ''} {row['text'] or ''}".lower()
        matched_symptoms: list[str] = []
        hit_count = 0
        for sym in symptoms:
            kws = _SYMPTOM_KEYWORDS.get(sym, ())
            kw_hits = sum(1 for kw in kws if kw in haystack)
            if kw_hits > 0:
                matched_symptoms.append(sym)
                hit_count += kw_hits
        if hit_count > 0:
            scored.append(
                (
                    -hit_count,
                    str(row["asset_id"]),
                    {
                        "asset_id": str(row["asset_id"]),
                        "title": str(row["title"] or ""),
                        "locator": str(row["locator"] or ""),
                        "matched_symptoms": matched_symptoms,
                        "score": hit_count,
                    },
                )
            )
    scored.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in scored[: max(limit, 1)]]


def _extract_curve_features_safe(
    path: Path,
    target_band_ghz: list[float] | None,
    port_map: tuple[int, int, int, int] | dict[str, Any] | str | None = None,
    *,
    mp: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from .waveform_features import extract_waveform_features, load_multiport_curves

        loaded = mp if mp is not None else load_multiport_curves(path)
        return extract_waveform_features(
            loaded["freqs_hz"],
            loaded["s_params_complex"],
            s_params_db=loaded.get("s_params_db"),
            n_ports=loaded["n_ports"],
            target_band_ghz=target_band_ghz,
            port_map=port_map,
            port_names=loaded.get("port_names"),
        )
    except (ValueError, OSError):
        return None


def _mp_trace_to_db(mp: dict[str, Any], ch_key: str) -> tuple[list[float], list[float]] | None:
    freqs = [f * 1e-9 for f in (mp.get("freqs_hz") or [])]
    s_comp = mp.get("s_params_complex") or {}
    if ch_key in s_comp:
        vals = s_comp[ch_key]
        dbs: list[float] = []
        for v in vals:
            if isinstance(v, complex) and math.isfinite(v.real) and math.isfinite(v.imag):
                dbs.append(20.0 * math.log10(max(abs(v), 1e-12)))
            elif isinstance(v, (tuple, list)) and len(v) == 2:
                try:
                    rv, iv = float(v[0]), float(v[1])
                except (TypeError, ValueError):
                    dbs.append(math.nan)
                else:
                    if math.isfinite(rv) and math.isfinite(iv):
                        dbs.append(20.0 * math.log10(max(math.hypot(rv, iv), 1e-12)))
                    else:
                        dbs.append(math.nan)
            else:
                dbs.append(math.nan)
        return freqs, dbs
    s_db = mp.get("s_params_db") or {}
    if ch_key in s_db:
        dbs = [float(v) if v is not None else math.nan for v in s_db[ch_key]]
        return freqs, dbs
    return None


def compare_s_param_curves(
    path_a: Path,
    path_b: Path,
    *,
    band_ghz: list[float] | None = None,
    port_map: tuple[int, int, int, int] | dict[str, Any] | str | None = None,
    store: Store | None = None,
) -> dict[str, Any]:
    """Compare two Touchstone (.sNp/.ts), CITIfile/MDIF, or S-parameter CSV curves."""
    from .waveform_features import (
        _s_key,
        align_port_channels,
        detect_port_roles,
        load_multiport_curves,
    )

    pa, pb = Path(path_a), Path(path_b)
    mp_a: dict[str, Any] | None = None
    mp_b: dict[str, Any] | None = None
    try:
        mp_a = load_multiport_curves(pa)
        mp_b = load_multiport_curves(pb)
    except (ValueError, OSError):
        mp_a = None
        mp_b = None

    alignment_info: dict[str, Any] | None = None
    fa: list[float]
    s11_a: list[float]
    s21_a: list[float] | None
    fb: list[float]
    s11_b: list[float]
    s21_b: list[float] | None

    if mp_a is not None and mp_b is not None:
        ch_map, alignment_info = align_port_channels(mp_a, mp_b)
        roles_a = detect_port_roles(
            int(mp_a["n_ports"]),
            mp_a.get("s_params_complex"),
            port_names=mp_a.get("port_names"),
            s_params_db=mp_a.get("s_params_db"),
        )
        in_a = int(roles_a["input_port"])
        outs_a = [int(p) for p in roles_a["output_ports"]]
        main_out_a = outs_a[0] if outs_a else (2 if int(mp_a["n_ports"]) >= 2 and in_a != 2 else None)
        s11_key_a = _s_key(in_a, in_a)
        s21_key_a = _s_key(main_out_a, in_a) if main_out_a is not None else None
        s11_key_b = ch_map.get(s11_key_a, s11_key_a)
        s21_key_b = ch_map.get(s21_key_a, s21_key_a) if s21_key_a is not None else None

        tr11_a = _mp_trace_to_db(mp_a, s11_key_a)
        tr11_b = _mp_trace_to_db(mp_b, s11_key_b)
        if tr11_a is not None and tr11_b is not None:
            tr21_a = _mp_trace_to_db(mp_a, s21_key_a) if s21_key_a is not None else None
            tr21_b = _mp_trace_to_db(mp_b, s21_key_b) if s21_key_b is not None else None
            fa, s11_a, s21_a = _sort_curve(tr11_a[0], tr11_a[1], tr21_a[1] if tr21_a is not None else None)
            fb, s11_b, s21_b = _sort_curve(tr11_b[0], tr11_b[1], tr21_b[1] if tr21_b is not None else None)
            if alignment_info is not None:
                alignment_info["s11_channels"] = [s11_key_a, s11_key_b]
                if s21_key_a is not None and s21_key_b is not None:
                    alignment_info["s21_channels"] = [s21_key_a, s21_key_b]
        else:
            fa, s11_a, s21_a = _sort_curve(*_load_curve(pa))
            fb, s11_b, s21_b = _sort_curve(*_load_curve(pb))
    else:
        fa, s11_a, s21_a = _sort_curve(*_load_curve(pa))
        fb, s11_b, s21_b = _sort_curve(*_load_curve(pb))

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

    features_a = _extract_curve_features_safe(pa, band_ghz, port_map=port_map, mp=mp_a)
    features_b = _extract_curve_features_safe(pb, band_ghz, port_map=port_map, mp=mp_b)
    delta = _compute_feature_delta(features_a, features_b)

    out: dict[str, Any] = {
        "derived": True,
        "not_a_solver_result": True,
        "derived_method": "interpolated_s_param_curve_comparison",
        "overlap_band_ghz": [round(lo, 6), round(hi, 6)],
        "grid_points": n_grid,
        "s11_db_rmse": round(rmse, 4),
        "s11_db_mae": round(mae, 4),
        "s11_db_corr": round(corr, 4) if corr is not None else None,
        "s11_min_a_db": round(min(ia_f), 4),
        "s11_min_b_db": round(min(ib_f), 4),
        "features_a": features_a,
        "features_b": features_b,
        "delta": delta,
    }
    if alignment_info is not None:
        out["port_alignment"] = alignment_info
    if s21_a is not None and s21_b is not None:
        i21_a = _linear_resample(fa, s21_a, grid)
        i21_b = _linear_resample(fb, s21_b, grid)
        finite_s21 = [(x, y) for x, y in zip(i21_a, i21_b, strict=True) if math.isfinite(x) and math.isfinite(y)]
        if finite_s21:
            rmse21, mae21 = _curve_error_metrics(
                [x for x, _ in finite_s21],
                [y for _, y in finite_s21],
            )
            out["s21_db_rmse"] = round(rmse21, 4)
            out["s21_db_mae"] = round(mae21, 4)
    if store is not None:
        out["suggested_rules"] = _match_rules_for_symptoms(store, delta["symptoms"])
    return out
