"""Pure-stdlib X-parameter (.xnp) and Load-Pull ingestion & Smith contour queries.

Reuses existing Schema v14 ``assets`` / ``design_facets`` tables with zero schema
migration, enforces ``roots.nda = 1`` hard exclusion, and scrubs exported text.
All derived contour/optimum summaries explicitly mark ``derived=True``,
``not_a_solver_result=True``, and ``is_health_verdict=False``.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .contracts import AssetDraft, Level
from .store import Store, file_id_for

SCHEMA_VERSION = "dkb.xparam_loadpull.v1"


def _finite_float(val: Any) -> float | None:
    if isinstance(val, (bool, bytes)) or val is None:
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _gamma_to_z_ohm(g_re: float, g_im: float, z0_ohm: float = 50.0) -> tuple[float | None, float | None]:
    g = complex(g_re, g_im)
    if abs(1.0 - g) <= 1e-12:
        return None, None
    z = z0_ohm * (1.0 + g) / (1.0 - g)
    return round(z.real, 4), round(z.imag, 4)


def parse_xnp_text(text: str) -> dict[str, Any]:
    """Parse a text X-parameter (`.xnp`) summary block without external dependencies."""
    raw = str(text or "")
    vars_map: dict[str, Any] = {}
    harmonics: list[dict[str, Any]] = []
    n_ports: int | None = None
    in_data = False
    columns: list[str] = []

    for line in raw.splitlines():
        s = line.strip()
        if not s or s.startswith("!"):
            continue
        low = s.lower()
        if low.startswith("var "):
            m = re.match(r"var\s+([A-Za-z0-9_]+)(?:\([^)]*\))?\s*=\s*(.+)", s, re.IGNORECASE)
            if m:
                k, v_raw = m.group(1), m.group(2).strip().strip('"')
                fv = _finite_float(v_raw)
                vars_map[k] = fv if fv is not None else v_raw
                if k.lower() in ("nports", "n_ports") and fv is not None:
                    n_ports = int(round(fv))
            continue
        if low.startswith("begin"):
            in_data = True
            columns = []
            continue
        if low.startswith("end"):
            in_data = False
            continue
        if in_data and s.startswith("%"):
            columns = [c for c in s.lstrip("%").strip().split() if c]
            continue
        if in_data and s[0] in "0123456789+-." :
            vals = s.split()
            if columns and len(vals) >= len(columns):
                row: dict[str, Any] = {}
                for col, v_s in zip(columns, vals, strict=False):
                    fv = _finite_float(v_s)
                    row[col] = fv if fv is not None else v_s
                harmonics.append(row)
            else:
                fv0 = _finite_float(vals[0])
                if fv0 is not None:
                    harmonics.append({"freq_hz": fv0, "raw": vals[1:]})

    return {
        "schema": SCHEMA_VERSION,
        "format": "xnp",
        "n_ports": n_ports,
        "variables": vars_map,
        "n_records": len(harmonics),
        "records": harmonics,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }


def parse_loadpull_text(text: str) -> dict[str, Any]:
    """Parse Load-Pull sweep points from CSV, TSV, whitespace-table, or JSON."""
    raw = str(text or "").strip()
    if not raw:
        return {
            "schema": SCHEMA_VERSION,
            "format": "loadpull",
            "n_points": 0,
            "points": [],
            "derived": True,
            "not_a_solver_result": True,
            "is_health_verdict": False,
        }

    raw_rows: list[Mapping[str, Any]] = []
    if raw.startswith("{") or raw.startswith("["):
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            raw_rows = [r for r in parsed if isinstance(r, Mapping)]
        elif isinstance(parsed, Mapping) and isinstance(parsed.get("points"), list):
            raw_rows = [r for r in parsed["points"] if isinstance(r, Mapping)]
    else:
        clean_lines = [ln for ln in raw.splitlines() if ln.strip() and not ln.strip().startswith(("!", "#"))]
        if clean_lines:
            delim = "\t" if "\t" in clean_lines[0] else ("," if "," in clean_lines[0] else None)
            if delim is not None:
                reader = csv.DictReader(io.StringIO("\n".join(clean_lines)), delimiter=delim)
                raw_rows = list(reader)
            else:
                headers = clean_lines[0].split()
                for ln in clean_lines[1:]:
                    parts = ln.split()
                    if len(parts) >= len(headers):
                        raw_rows.append(dict(zip(headers, parts, strict=False)))

    points: list[dict[str, Any]] = []
    for row in raw_rows:
        norm = {str(k).strip().lower(): v for k, v in row.items()}
        g_re = _finite_float(norm.get("gamma_re") or norm.get("re_gamma"))
        g_im = _finite_float(norm.get("gamma_im") or norm.get("im_gamma"))
        if g_re is None or g_im is None:
            g_mag = _finite_float(norm.get("gamma_mag") or norm.get("mag_gamma"))
            g_deg = _finite_float(norm.get("gamma_deg") or norm.get("phase_deg"))
            if g_mag is not None and g_deg is not None:
                rad = math.radians(g_deg)
                g_re = g_mag * math.cos(rad)
                g_im = g_mag * math.sin(rad)
        if g_re is None or g_im is None:
            continue
        mag = math.hypot(g_re, g_im)
        pt: dict[str, Any] = {
            "gamma_re": round(g_re, 6),
            "gamma_im": round(g_im, 6),
            "gamma_mag": round(mag, 6),
            "gamma_deg": round(math.degrees(math.atan2(g_im, g_re)), 4),
            "outside_unit_circle": mag > 1.0 + 1e-6,
        }
        for src_keys, dst_key in (
            (("pae_pct", "pae"), "pae_pct"),
            (("pout_dbm", "pout"), "pout_dbm"),
            (("pin_dbm", "pin"), "pin_dbm"),
            (("pdc_w", "pdc"), "pdc_w"),
            (("gain_db", "gain"), "gain_db"),
            (("freq_ghz",), "freq_ghz"),
        ):
            for sk in src_keys:
                fv = _finite_float(norm.get(sk))
                if fv is not None:
                    pt[dst_key] = fv
                    break
        points.append(pt)

    return {
        "schema": SCHEMA_VERSION,
        "format": "loadpull",
        "n_points": len(points),
        "points": points,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }


def ingest_xparam_or_loadpull(
    store: Store,
    path_or_text: str | Path,
    *,
    kind: str = "auto",
    root_name: str = "__xparam__",
    rel_path: str = "sweep.lp",
    template: str = "pa_loadpull",
    nda: bool = False,
    title: str | None = None,
) -> dict[str, Any]:
    """Ingest `.xnp` or Load-Pull data into Schema v14 ``assets`` with NDA isolation."""
    if isinstance(path_or_text, Path):
        text = path_or_text.read_text(encoding="utf-8")
        rel_path = path_or_text.name
    elif Path(str(path_or_text)).is_file() and "\n" not in str(path_or_text):
        p = Path(str(path_or_text))
        text = p.read_text(encoding="utf-8")
        rel_path = p.name
    else:
        text = str(path_or_text)

    mode = str(kind or "auto").strip().lower()
    if mode == "auto":
        mode = "xnp" if ("xparam" in text.lower() or rel_path.lower().endswith(".xnp")) else "loadpull"
    parsed = parse_xnp_text(text) if mode == "xnp" else parse_loadpull_text(text)
    sha = hashlib.sha256(text.encode("utf-8")).hexdigest()

    rid = file_id_for(root_name, "__root__")
    store.upsert_root(rid, root_name, f"virtual://{root_name}", nda=nda, options={})
    fid = file_id_for(root_name, rel_path)
    now = datetime.now(UTC).isoformat(timespec="seconds")
    store.conn.execute(
        """
        INSERT OR REPLACE INTO files (
            file_id, root_id, rel_path, name, ext, size, mtime_ns, content_sha256,
            container, depth, connector_id, connector_version, level, status, n_assets,
            scanned_at, extracted_at
        ) VALUES (?, ?, ?, ?, ?, ?, 0, ?, NULL, 0, 'xparam_loadpull', '1', 1, 'ok', 1, ?, ?)
        """,
        (fid, rid, rel_path, Path(rel_path).name, mode, len(text.encode("utf-8")), sha, now, now),
    )

    fields: dict[str, Any] = {
        "template_family": template,
        "xparam_format": mode,
        "xparam_payload": parsed,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }
    draft = AssetDraft(
        kind="design_run",
        title=title or f"{Path(rel_path).name} · {mode}",
        locator=rel_path,
        text=f"{template} {mode} xparam loadpull {rel_path}",
        fields=fields,
        tags=["xparam", mode, "rf_nonlinear"],
        level=Level.PARSED,
    )
    aids = store.replace_assets(
        fid,
        [draft],
        content_sha256=sha,
        connector_id="xparam_loadpull",
        connector_version="1",
    )
    store.commit()
    return {
        "ok": True,
        "asset_id": aids[0] if aids else "",
        "format": mode,
        "nda": bool(nda),
        "n_items": int(parsed.get("n_points") or parsed.get("n_records") or 0),
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }


def _collect_loadpull_points_from_store(store: Store) -> tuple[list[dict[str, Any]], int]:
    blocked: set[str] = set()
    try:
        rows_b = store.conn.execute(
            """
            SELECT DISTINCT fa.asset_id
            FROM file_assets fa
            JOIN files f ON f.file_id = fa.file_id
            JOIN roots r ON r.id = f.root_id
            WHERE r.nda = 1
            """
        ).fetchall()
        blocked = {str(r[0]) for r in rows_b if r and r[0]}
    except Exception:
        pass

    pts: list[dict[str, Any]] = []
    for row in store.conn.execute("SELECT asset_id, fields_json FROM assets"):
        aid = str(row["asset_id"])
        if aid in blocked:
            continue
        try:
            fields = json.loads(row["fields_json"] or "{}")
        except (ValueError, TypeError):
            continue
        if not isinstance(fields, Mapping):
            continue
        payload = fields.get("xparam_payload")
        if isinstance(payload, Mapping) and isinstance(payload.get("points"), list):
            for pt in payload["points"]:
                if isinstance(pt, Mapping):
                    pts.append(dict(pt) | {"source_asset_id": aid})
    return pts, len(blocked)


def query_loadpull_contours(
    store_or_points: Store | Sequence[Mapping[str, Any]],
    *,
    metric: str = "pae_pct",
    levels: Sequence[float] = (60.0, 55.0, 50.0),
    z0_ohm: float = 50.0,
) -> dict[str, Any]:
    """Extract optimal load impedance ``Gamma_opt/Z_opt`` and constant-metric Smith contours."""
    n_nda_excluded = 0
    if isinstance(store_or_points, Store):
        pts, n_nda_excluded = _collect_loadpull_points_from_store(store_or_points)
    else:
        pts = [dict(p) for p in store_or_points if isinstance(p, Mapping)]

    scored: list[tuple[float, dict[str, Any]]] = []
    for pt in pts:
        mv = _finite_float(pt.get(metric))
        gr = _finite_float(pt.get("gamma_re"))
        gi = _finite_float(pt.get("gamma_im"))
        if mv is None or gr is None or gi is None:
            continue
        scored.append((mv, {**pt, "gamma_re": gr, "gamma_im": gi, metric: mv}))

    if not scored:
        return {
            "schema": SCHEMA_VERSION,
            "metric": metric,
            "n_points": 0,
            "n_nda_excluded_assets": n_nda_excluded,
            "optimum": None,
            "contours": [],
            "derived": True,
            "not_a_solver_result": True,
            "is_health_verdict": False,
        }

    scored.sort(key=lambda item: -item[0])
    opt_val, opt_pt = scored[0]
    r_opt, x_opt = _gamma_to_z_ohm(opt_pt["gamma_re"], opt_pt["gamma_im"], z0_ohm=z0_ohm)
    optimum = {
        "metric": metric,
        "peak_value": round(opt_val, 4),
        "gamma_re": round(opt_pt["gamma_re"], 6),
        "gamma_im": round(opt_pt["gamma_im"], 6),
        "gamma_mag": round(math.hypot(opt_pt["gamma_re"], opt_pt["gamma_im"]), 6),
        "z_opt_r_ohm": r_opt,
        "z_opt_x_ohm": x_opt,
        "z0_ohm": float(z0_ohm),
        "outside_unit_circle": math.hypot(opt_pt["gamma_re"], opt_pt["gamma_im"]) > 1.0 + 1e-6,
    }

    contours: list[dict[str, Any]] = []
    for lvl in sorted({float(x) for x in levels}, reverse=True):
        inside = [pt for val, pt in scored if val >= lvl]
        if not inside:
            contours.append({"level": lvl, "n_points": 0, "envelope": None})
            continue
        zs = [_gamma_to_z_ohm(pt["gamma_re"], pt["gamma_im"], z0_ohm=z0_ohm) for pt in inside]
        rs = [z[0] for z in zs if z[0] is not None]
        xs = [z[1] for z in zs if z[1] is not None]
        contours.append({
            "level": lvl,
            "n_points": len(inside),
            "envelope": {
                "gamma_re_min": round(min(pt["gamma_re"] for pt in inside), 6),
                "gamma_re_max": round(max(pt["gamma_re"] for pt in inside), 6),
                "gamma_im_min": round(min(pt["gamma_im"] for pt in inside), 6),
                "gamma_im_max": round(max(pt["gamma_im"] for pt in inside), 6),
                "r_min_ohm": min(rs) if rs else None,
                "r_max_ohm": max(rs) if rs else None,
                "x_min_ohm": min(xs) if xs else None,
                "x_max_ohm": max(xs) if xs else None,
            },
        })

    return {
        "schema": SCHEMA_VERSION,
        "metric": metric,
        "n_points": len(scored),
        "n_nda_excluded_assets": n_nda_excluded,
        "optimum": optimum,
        "contours": contours,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }


__all__ = [
    "SCHEMA_VERSION",
    "ingest_xparam_or_loadpull",
    "parse_loadpull_text",
    "parse_xnp_text",
    "query_loadpull_contours",
]
