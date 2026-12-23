"""Read-only local loopback HTTP server for the Loop Bench v7.0 web workbench."""

from __future__ import annotations

import importlib.util
import json
import math
import re
import shutil
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from .. import consolidate as consolidate_mod
from .. import dimensionless as dimensionless_mod
from .. import fidelity_bias as fidelity_bias_mod
from .. import finder as finder_mod
from .. import graph as graph_mod
from .. import hypergraph as hypergraph_mod
from .. import jacobian as jacobian_mod
from .. import waveform_features as wf_mod
from ..acceleration import build_acceleration_plan, nearest_eval_lookup
from ..bitemporal import detect_note_conflicts
from ..config import LibraryConfig
from ..connectors.sparam_file import read_curve
from ..context import context_pack
from ..dossier import build_auto_dossier
from ..em_manifold import search_em_manifold
from ..failure_radar import build_failure_radar
from ..features import list_features
from ..knowledge_gap import analyze_knowledge_gaps
from ..lineage import build_design_lineage, what_if_preview
from ..pareto import _drop_unrecorded_cost, _gather_points, compute_pareto_front
from ..prior_export import parse_bound_flag
from ..search import SearchQuery, explain_search
from ..service import (
    compare_design_assets,
    diagnose_design_issue,
    export_prior_spec,
    find_designs_by_spec,
    get_asset_or_note,
    prior_bounds,
    search_assets,
    verify_answer_citations,
)
from ..store import Store
from ..synonyms import load_library_synonyms
from ..tree_index import browse_tree
from ..vectors import encoder_cached, reranker_cached
from ..waveforms import search_by_curve, search_by_mask
from ..worked_case import build_worked_case
from . import demo_fallback

MAX_POST_BYTES = 16 * 1024 * 1024  # 16 MiB hard cap on POST bodies
MAX_SKETCH_POST_BYTES = 64 * 1024  # 64 KiB cap on sketch-search POST bodies
_MAX_CURVE_POINTS = 500
_SAFE_METRIC_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_STATIC_DIR = (Path(__file__).resolve().parent.parent / "web_static").resolve()

_CSP = "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'"

_STATIC_MIME: dict[str, str] = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".json": "application/json; charset=utf-8",
}

_STATIC_ALLOWLIST: frozenset[str] = frozenset({
    "index.html",
    "tokens.css",
    "app.css",
    "state.js",
    "api.js",
    "i18n.js",
    "guide.js",
    "viz.js",
    "view_search.js",
    "view_case.js",
    "view_design.js",
    "view_charts.js",
    "view_graph.js",
    "view_antenna.js",
    "view_lab.js",
    "view_verify.js",
    "app.js",
})


def _sanitize_json(value: Any) -> Any:
    """Recursively replace non-finite floats (NaN/Inf/-Inf) with None for strict JSON."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: _sanitize_json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize_json(item) for item in value]
    return value


def _known_templates(store: Store) -> list[str]:
    names: set[str] = set()
    for row in store.conn.execute(
        "SELECT fields_json FROM assets WHERE kind IN ('design_run', 'sensitivity_ranking')"
    ):
        fields = json.loads(row["fields_json"] or "{}")
        for key in ("template_family", "template"):
            val = fields.get(key)
            if isinstance(val, str) and val.strip():
                names.add(val.strip())
    return sorted(names)


def _parse_float(raw: str | None) -> float | None:
    if raw is None or not raw.strip():
        return None
    val = float(raw.strip())
    if not math.isfinite(val):
        raise ValueError(f"expected finite number, got {raw!r}")
    return val


def _parse_bool(raw: str | None) -> bool:
    return bool(raw and raw.strip().lower() in ("1", "true", "yes", "on"))


def _parse_band(raw: str | None) -> list[float] | None:
    if raw is None or not raw.strip():
        return None
    parts = [x.strip() for x in raw.split(",") if x.strip()]
    if len(parts) != 2:
        raise ValueError(f"band must contain exactly two finite numbers (low,high), got {raw!r}")
    lo = float(parts[0])
    hi = float(parts[1])
    if not (math.isfinite(lo) and math.isfinite(hi)):
        raise ValueError(f"band values must be finite numbers, got {raw!r}")
    return [lo, hi]


def _band_of(fields: dict[str, Any]) -> list[float] | None:
    for key in ("band_ghz", "freq_range_ghz"):
        value = fields.get(key)
        if isinstance(value, (list, tuple)) and len(value) == 2:
            try:
                low, high = float(value[0]), float(value[1])
            except (TypeError, ValueError):
                continue
            if math.isfinite(low) and math.isfinite(high):
                return [min(low, high), max(low, high)]
    return None


def _locate_curve_file(config: LibraryConfig, asset: dict[str, Any]) -> tuple[Path | None, str, str]:
    fields = asset.get("fields") or {}
    rel_file = str(fields.get("file") or "").strip()
    named = Path(rel_file) if rel_file else None
    if named is not None and (named.is_absolute() or ".." in named.parts):
        named = None
    first_label = ""
    archive = False
    for entry in asset.get("files") or []:
        root_name = str(entry.get("root") or "")
        rel_path = str(entry.get("rel_path") or "")
        if not first_label:
            first_label = f"{root_name}:{rel_path}"
        root = config.root(root_name)
        if root is None or not rel_path:
            continue
        if "#" in rel_path:
            archive = True
            continue
        base = Path(root.path) / rel_path
        candidates = []
        if named is not None:
            candidates.append(base.parent / named)
            if base.name == named.name:
                candidates.append(base)
        else:
            candidates.append(base)
        for candidate in candidates:
            if candidate.is_file():
                shown = candidate.relative_to(Path(root.path)).as_posix()
                return candidate, f"{root_name}:{shown}", ""
    if archive:
        return None, first_label, "the source file is a member of an archive and cannot be read from the web page"
    return None, first_label, "the source file was not found on disk under the recorded root"


def _curve_payload(
    store: Store,
    lock: threading.RLock,
    config: LibraryConfig,
    asset_id: str,
) -> tuple[int, dict[str, Any]]:
    """Build ``/api/curve`` response, keeping disk reads strictly outside SQLite lock."""
    with lock:
        asset = store.get_asset(asset_id)
        if asset is None:
            return HTTPStatus.NOT_FOUND, {"error": f"no such asset: {asset_id}"}
        if asset.get("kind") != "s_param":
            return HTTPStatus.NOT_FOUND, {
                "error": f"asset {asset_id} is a {asset.get('kind')!r} record, not an S-parameter curve"
            }
        fields = asset.get("fields") or {}
        band = _band_of(fields)
        if band is None and fields.get("run_id"):
            row = store.conn.execute(
                "SELECT fields_json FROM assets WHERE kind = 'design_run' "
                "AND json_extract(fields_json, '$.run_id') = ? LIMIT 1",
                (str(fields["run_id"]),),
            ).fetchone()
            if row is not None:
                band = _band_of(json.loads(row[0] or "{}"))

    # File location and Touchstone/CSV parsing happen outside the DB lock.
    path, file_label, why = _locate_curve_file(config, asset)
    out: dict[str, Any] = {
        "asset_id": asset_id,
        "title": asset.get("title"),
        "file": file_label,
        "format": None,
        "freq_hz": [],
        "db": {},
        "s11": None,
        "band_ghz": band,
        "note": why,
    }
    if path is None:
        return HTTPStatus.OK, out
    try:
        curve = read_curve(path, max_points=_MAX_CURVE_POINTS)
    except (OSError, ValueError) as exc:
        out["note"] = f"the curve file could not be read as S-parameters: {exc}"
        return HTTPStatus.OK, out

    data_format = curve["format"]
    names = sorted(curve["s"])
    axis = curve["freq_hz"]
    points: list[tuple[float, dict[str, float | None], list[float] | None]] = []
    skipped = 0
    skipped_channel_pts = 0
    has_zero_mag = False
    for index, frequency in enumerate(axis):
        try:
            frequency = float(frequency)
        except (TypeError, ValueError):
            skipped += 1
            continue
        if not math.isfinite(frequency):
            skipped += 1
            continue
        row_db: dict[str, float | None] = {}
        s11_pair: list[float] | None = None
        any_usable = False
        for name in names:
            pair = curve["s"][name][index]
            try:
                re_part, im_part = float(pair[0]), float(pair[1])
            except (TypeError, ValueError, IndexError):
                row_db[name] = None
                skipped_channel_pts += 1
                continue
            if not (math.isfinite(re_part) and math.isfinite(im_part)):
                row_db[name] = None
                skipped_channel_pts += 1
                continue
            any_usable = True
            square = re_part * re_part + im_part * im_part
            if square > 0.0:
                row_db[name] = 10.0 * math.log10(square)
            else:
                row_db[name] = None
                has_zero_mag = True
            if name == "11":
                s11_pair = [re_part, im_part]
        if not any_usable:
            skipped += 1
            continue
        points.append((frequency, row_db, s11_pair))

    notes: list[str] = []
    if why:
        notes.append(why)
    read_total = int(curve.get("n_points_file") or 0)
    if points and read_total > len(points):
        notes.append(
            f"the sweep holds {read_total} points; {len(points)} are drawn, evenly spaced with the ends kept"
        )
    if skipped:
        notes.append(f"{skipped} point(s) were skipped: a non-finite frequency or all channels invalid")
    if skipped_channel_pts:
        notes.append(f"{skipped_channel_pts} channel value(s) were null or non-finite and left as gaps")
    if has_zero_mag:
        notes.append(
            "a magnitude recorded as exactly 0 has no finite dB: it is drawn as null, not a clamped number"
        )
    # Wave 1B read_curve returns complex [re, im] for RI, MA, and DB (dB-angle).
    has_phase = data_format in ("RI", "MA", "DB")
    if not any(triple[2] is not None for triple in points):
        notes.append("no S11 pair is recorded in this file, so there is nothing to draw on a Smith chart")
    out.update({
        "format": data_format,
        "freq_hz": [triple[0] for triple in points],
        "db": {f"S{name}": [triple[1][name] for triple in points] for name in names},
        "s11": (
            [triple[2] for triple in points]
            if has_phase and any(triple[2] is not None for triple in points)
            else None
        ),
        "note": "; ".join(notes),
    })
    return HTTPStatus.OK, out


def _parse_objective(raw: str) -> tuple[str, str]:
    name, separator, direction = raw.strip().rpartition(":")
    if not separator:
        name, direction = raw.strip(), "min"
    else:
        name, direction = name.strip(), direction.strip().lower()
    if not name:
        raise ValueError(f"an objective needs a metric name, got {raw!r}")
    if direction not in ("min", "max"):
        raise ValueError(f"the objective direction must be min or max, got {direction!r}")
    return name, direction


def _recorded_metric(record: dict[str, Any], name: str) -> float | None:
    for container in (record.get("metrics"), record.get("outcome")):
        if isinstance(container, dict):
            value = container.get(name)
            if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
                return float(value)
    if name == "cost":
        value = record.get("cost")
        if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
            return float(value)
    return None


def _pareto_plot_points(
    store: Store,
    ranked: list[dict[str, Any]],
    objectives: list[tuple[str, str]],
) -> list[dict[str, Any]]:
    ids = [pt["asset_id"] for pt in ranked if pt.get("asset_id")]
    recorded: dict[str, dict[str, Any]] = {}
    for start in range(0, len(ids), 400):
        chunk = ids[start : start + 400]
        marks = ",".join("?" * len(chunk))
        for row in store.conn.execute(
            "SELECT asset_id, "
            "json_extract(fields_json, '$.params'), json_extract(fields_json, '$.metrics'), "
            "json_extract(fields_json, '$.outcome'), json_extract(fields_json, '$.cost') "
            f"FROM assets WHERE asset_id IN ({marks})",
            chunk,
        ):
            recorded[row[0]] = {
                "params": json.loads(row[1]) if row[1] else None,
                "metrics": json.loads(row[2]) if row[2] else None,
                "outcome": json.loads(row[3]) if row[3] else None,
                "cost": row[4],
            }
    third_metric = objectives[2][0] if len(objectives) >= 3 else None
    plot: list[dict[str, Any]] = []
    for pt in ranked:
        record = recorded.get(pt.get("asset_id"))
        if record is None:
            continue
        metrics = record["metrics"] if isinstance(record["metrics"], dict) else record["outcome"]
        plot.append({
            "asset_id": pt.get("asset_id"),
            "run_id": pt.get("run_id"),
            "rank": pt.get("rank"),
            "on_front": pt.get("on_front"),
            "params": record["params"],
            "metrics": metrics,
            "cost": record["cost"],
            "x": _recorded_metric(record, objectives[0][0]),
            "y": _recorded_metric(record, objectives[1][0]),
            "z": _recorded_metric(record, third_metric) if third_metric else None,
        })
    return plot


def _pareto_metrics(store: Store, template: str, *, allow_fake: bool) -> dict[str, Any]:
    points, _fake_excluded = _gather_points(store, template, real_only=not allow_fake, limit=None)
    _drop_unrecorded_cost(store, points)
    counts: dict[str, int] = {}
    for pt in points:
        names: set[str] = set()
        metrics = pt.get("metrics")
        if isinstance(metrics, dict):
            names.update(str(key) for key, value in metrics.items() if isinstance(value, (int, float)))
        if isinstance(pt.get("cost"), (int, float)) and not isinstance(pt.get("cost"), bool):
            names.add("cost")
        for name in names:
            counts[name] = counts.get(name, 0) + 1
    return {
        "template": template,
        "n_points": len(points),
        "metrics": [
            {"metric": name, "n_points": counts[name]}
            for name in sorted(counts, key=lambda item: (-counts[item], item))
        ],
    }


def _resolve_static(name: str) -> tuple[Path | None, str]:
    """Validate and resolve a static filename strictly under ``_STATIC_DIR``."""
    if not name or "/" in name or "\\" in name or "\x00" in name or ".." in name:
        return None, ""
    if name not in _STATIC_ALLOWLIST:
        return None, ""
    candidate = (_STATIC_DIR / name).resolve()
    try:
        candidate.relative_to(_STATIC_DIR)
    except ValueError:
        return None, ""
    if not candidate.is_file():
        return None, ""
    mime = _STATIC_MIME.get(candidate.suffix.lower(), "application/octet-stream")
    return candidate, mime


def _curve_band_for_asset(store: Store, asset: dict[str, Any]) -> list[float] | None:
    fields = asset.get("fields") or {}
    band = _band_of(fields)
    if band is None and fields.get("run_id"):
        row = store.conn.execute(
            "SELECT fields_json FROM assets WHERE kind = 'design_run' "
            "AND json_extract(fields_json, '$.run_id') = ? LIMIT 1",
            (str(fields["run_id"]),),
        ).fetchone()
        if row is not None:
            band = _band_of(json.loads(row[0] or "{}"))
    return band


def _waveform_features_payload(
    store: Store,
    lock: threading.RLock,
    config: LibraryConfig,
    asset_id: str,
    *,
    band: list[float] | None = None,
) -> tuple[int, dict[str, Any]]:
    """Return persisted ``waveform_features`` or compute live from the curve file outside DB lock."""
    with lock:
        asset = store.get_asset(asset_id)
        if asset is None:
            return HTTPStatus.NOT_FOUND, {"error": f"no such asset: {asset_id}"}
        stored = wf_mod.get_waveform_features(store, asset_id)
        if stored is not None:
            inner = stored.get("features") if isinstance(stored.get("features"), dict) else {}
            out = {
                **inner,
                **{k: v for k, v in stored.items() if k != "features"},
                "persisted": True,
                "derived": True,
                "not_a_solver_result": True,
            }
            return HTTPStatus.OK, out
        target_band = band if band is not None else _curve_band_for_asset(store, asset)

    path, file_label, why = _locate_curve_file(config, asset)
    if path is None:
        return HTTPStatus.OK, {
            "asset_id": asset_id,
            "file": file_label,
            "persisted": False,
            "available": False,
            "note": why,
            "tdr_peaks": [],
            "gd_freqs_ghz": [],
            "gd_ns": [],
            "warnings": [why] if why else [],
            "derived": True,
            "not_a_solver_result": True,
        }
    try:
        mp = wf_mod.load_multiport_curves(path)
        feats = wf_mod.extract_waveform_features(
            mp["freqs_hz"],
            mp["s_params_complex"],
            s_params_db=mp.get("s_params_db") or None,
            n_ports=mp.get("n_ports"),
            target_band_ghz=target_band,
        )
    except (OSError, ValueError, KeyError) as exc:
        return HTTPStatus.OK, {
            "asset_id": asset_id,
            "file": file_label,
            "persisted": False,
            "available": False,
            "note": f"waveform features could not be computed: {exc}",
            "tdr_peaks": [],
            "gd_freqs_ghz": [],
            "gd_ns": [],
            "warnings": [str(exc)],
            "derived": True,
            "not_a_solver_result": True,
        }
    feats.update({
        "asset_id": asset_id,
        "file": file_label,
        "persisted": False,
        "available": True,
        "derived": True,
        "not_a_solver_result": True,
    })
    return HTTPStatus.OK, feats


def _compute_s11_delta_trace(
    path_a: Path,
    path_b: Path,
    band_ghz: list[float] | None,
) -> dict[str, Any] | None:
    """Compute interpolated S11(B) - S11(A) trace in dB for differential plotting."""
    try:
        fa, s11_a, _ = finder_mod._sort_curve(*finder_mod._load_curve(path_a))
        fb, s11_b, _ = finder_mod._sort_curve(*finder_mod._load_curve(path_b))
        lo = max(fa[0], fb[0])
        hi = min(fa[-1], fb[-1])
        if band_ghz and len(band_ghz) == 2:
            lo = max(lo, min(float(band_ghz[0]), float(band_ghz[1])))
            hi = min(hi, max(float(band_ghz[0]), float(band_ghz[1])))
        if hi <= lo:
            return None
        n_a = sum(1 for f in fa if lo <= f <= hi)
        n_b = sum(1 for f in fb if lo <= f <= hi)
        n_grid = max(2, min(max(n_a, n_b, 2), 201))
        grid = finder_mod._linspace(lo, hi, n_grid)
        ia = finder_mod._linear_resample(fa, s11_a, grid)
        ib = finder_mod._linear_resample(fb, s11_b, grid)
        diff: list[float | None] = []
        for va, vb in zip(ia, ib, strict=True):
            if math.isfinite(va) and math.isfinite(vb):
                diff.append(round(vb - va, 4))
            else:
                diff.append(None)
        return {
            "convention": "b_minus_a",
            "freq_ghz": [round(f, 6) for f in grid],
            "delta_s11_db": diff,
        }
    except (OSError, ValueError):
        return None


def _compare_curves_payload(
    store: Store,
    lock: threading.RLock,
    config: LibraryConfig,
    id_a: str,
    id_b: str,
    *,
    band_ghz: list[float] | None = None,
) -> tuple[int, dict[str, Any]]:
    with lock:
        asset_a = store.get_asset(id_a)
        asset_b = store.get_asset(id_b)
    if asset_a is None:
        return HTTPStatus.NOT_FOUND, {"error": f"no such asset: {id_a}"}
    if asset_b is None:
        return HTTPStatus.NOT_FOUND, {"error": f"no such asset: {id_b}"}
    path_a, label_a, why_a = _locate_curve_file(config, asset_a)
    if path_a is None:
        return HTTPStatus.BAD_REQUEST, {"error": f"curve a unavailable ({label_a}): {why_a}"}
    path_b, label_b, why_b = _locate_curve_file(config, asset_b)
    if path_b is None:
        return HTTPStatus.BAD_REQUEST, {"error": f"curve b unavailable ({label_b}): {why_b}"}

    # Verify both resolved files stay strictly inside their registered roots.
    for p, asset in ((path_a, asset_a), (path_b, asset_b)):
        resolved = p.resolve()
        inside = False
        for entry in asset.get("files") or []:
            root = config.root(str(entry.get("root") or ""))
            if root is None:
                continue
            try:
                resolved.relative_to(Path(root.path).resolve())
                inside = True
                break
            except ValueError:
                continue
        if not inside:
            return HTTPStatus.BAD_REQUEST, {"error": "curve file path escapes registered root"}

    with lock:
        try:
            res = finder_mod.compare_s_param_curves(
                path_a, path_b, band_ghz=band_ghz, store=store
            )
        except (OSError, ValueError) as exc:
            return HTTPStatus.BAD_REQUEST, {"error": str(exc)}

    delta_trace = _compute_s11_delta_trace(path_a, path_b, band_ghz)
    res.update({
        "a": {"asset_id": id_a, "title": asset_a.get("title"), "file": label_a},
        "b": {"asset_id": id_b, "title": asset_b.get("title"), "file": label_b},
        "delta_trace": delta_trace,
    })
    return HTTPStatus.OK, res


def _parse_nearest_params(qs: dict[str, list[str]]) -> dict[str, float]:
    params: dict[str, float] = {}
    raw_json = (qs.get("params") or [""])[0].strip()
    if raw_json:
        parsed = json.loads(raw_json)
        if not isinstance(parsed, dict):
            raise ValueError("params JSON must be an object mapping parameter names to numbers")
        for k, v in parsed.items():
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)):
                raise ValueError(f"parameter {k!r} must be a finite number")
            params[str(k)] = float(v)
    reserved = {"template", "band", "substrate", "k", "params", "limit"}
    for key, vals in qs.items():
        if key in reserved or not vals:
            continue
        if key.startswith("param."):
            pname = key[len("param.") :].strip()
            if pname:
                val = _parse_float(vals[0])
                if val is not None:
                    params[pname] = val
        elif key.strip():
            val = _parse_float(vals[0])
            if val is not None:
                params[key.strip()] = val
    return params


def _table_count(store: Store, table: str) -> int:
    exists = store.conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    ).fetchone()
    if exists is None:
        return 0
    row = store.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
    return int(row[0]) if row else 0


def _antenna_detail(asset: dict[str, Any]) -> dict[str, Any]:
    fields = asset.get("fields") or {}
    metrics = fields.get("metrics") if isinstance(fields.get("metrics"), dict) else {}

    def _pick(key: str) -> Any:
        val = fields.get(key)
        return val if val is not None else metrics.get(key)

    return {
        "asset_id": asset.get("asset_id"),
        "title": asset.get("title"),
        "format": fields.get("format"),
        "frequency_hz": fields.get("frequency_hz"),
        "n_points": fields.get("n_points"),
        "gain_unit": _pick("gain_unit"),
        "is_absolute_gain": _pick("is_absolute_gain"),
        "peak_gain_dbi": _pick("peak_gain_dbi"),
        "peak_relative_db": _pick("peak_relative_db"),
        "main_lobe_theta_deg": _pick("main_lobe_theta_deg"),
        "main_lobe_phi_deg": _pick("main_lobe_phi_deg"),
        "hpbw_e_deg": _pick("hpbw_e_deg"),
        "hpbw_h_deg": _pick("hpbw_h_deg"),
        "front_to_back_db": _pick("front_to_back_db"),
        "sll_db": _pick("sll_db"),
        "xpd_db": _pick("xpd_db"),
        "e_plane_cut": _pick("e_plane_cut") or [],
        "h_plane_cut": _pick("h_plane_cut") or [],
        "files": [
            {"root": f.get("root"), "path": f.get("rel_path") or f.get("path")}
            for f in (asset.get("files") or [])
        ],
        "derived": True,
        "not_a_solver_result": True,
        "derived_method": fields.get("derived_method") or metrics.get("derived_method"),
    }


def _antenna_patterns_payload(
    store: Store,
    lock: threading.RLock,
    asset_id: str | None = None,
) -> tuple[int, dict[str, Any]]:
    with lock:
        if asset_id:
            asset = store.get_asset(asset_id)
            if asset is None or asset.get("kind") != "antenna_pattern":
                return HTTPStatus.NOT_FOUND, {"error": f"no such antenna pattern asset: {asset_id}"}
            return HTTPStatus.OK, _antenna_detail(asset)
        rows = store.conn.execute(
            "SELECT asset_id FROM assets WHERE kind = 'antenna_pattern' ORDER BY created_at DESC, asset_id"
        ).fetchall()
        patterns: list[dict[str, Any]] = []
        for row in rows:
            asset = store.get_asset(str(row[0]))
            if asset is None:
                continue
            detail = _antenna_detail(asset)
            patterns.append({k: v for k, v in detail.items() if k not in ("e_plane_cut", "h_plane_cut")})
    return HTTPStatus.OK, {
        "patterns": patterns,
        "count": len(patterns),
        "derived": True,
        "not_a_solver_result": True,
    }


def _probe_duckdb() -> tuple[bool, str | None]:
    """Lazily probe DuckDB availability and version without failing when absent."""
    try:
        spec = importlib.util.find_spec("duckdb")
    except (ImportError, ValueError):
        return False, None
    if spec is None:
        return False, None
    try:
        import duckdb as _duckdb

        ver = getattr(_duckdb, "__version__", None)
        return True, str(ver) if ver is not None else None
    except Exception:
        return True, None


class _ReaderWriterLock:
    """Writer-preference, reader-reentrant lock enabling true parallel HTTP GET reads."""

    def __init__(self) -> None:
        self._cond = threading.Condition(threading.Lock())
        self._readers = 0
        self._writer = False
        self._waiting_writers = 0
        self._active_readers_peak = 0
        self._local = threading.local()

    @property
    def active_readers_peak(self) -> int:
        with self._cond:
            return self._active_readers_peak

    def acquire_read(self) -> None:
        depth = int(getattr(self._local, "read_depth", 0))
        if depth > 0:
            self._local.read_depth = depth + 1
            return
        with self._cond:
            while self._writer or self._waiting_writers > 0:
                self._cond.wait()
            self._readers += 1
            if self._readers > self._active_readers_peak:
                self._active_readers_peak = self._readers
        self._local.read_depth = 1

    def release_read(self) -> None:
        depth = int(getattr(self._local, "read_depth", 0))
        if depth > 1:
            self._local.read_depth = depth - 1
            return
        self._local.read_depth = 0
        with self._cond:
            self._readers -= 1
            if self._readers == 0:
                self._cond.notify_all()

    def acquire_write(self) -> None:
        with self._cond:
            self._waiting_writers += 1
            try:
                while self._writer or self._readers > 0:
                    self._cond.wait()
                self._writer = True
            finally:
                self._waiting_writers -= 1

    def release_write(self) -> None:
        with self._cond:
            self._writer = False
            self._cond.notify_all()

    def read_lock(self) -> _ReadLockGuard:
        return _ReadLockGuard(self)

    def write_lock(self) -> _WriteLockGuard:
        return _WriteLockGuard(self)


class _ReadLockGuard:
    """Context manager / lock-protocol adapter for shared concurrent read access."""

    def __init__(self, rwlock: _ReaderWriterLock) -> None:
        self._rwlock = rwlock

    def __enter__(self) -> _ReadLockGuard:
        self._rwlock.acquire_read()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._rwlock.release_read()

    def acquire(self) -> None:
        self._rwlock.acquire_read()

    def release(self) -> None:
        self._rwlock.release_read()


class _WriteLockGuard:
    """Context manager / lock-protocol adapter for exclusive write access."""

    def __init__(self, rwlock: _ReaderWriterLock) -> None:
        self._rwlock = rwlock

    def __enter__(self) -> _WriteLockGuard:
        self._rwlock.acquire_write()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._rwlock.release_write()


class _ReaderStorePool:
    """Thread-local pool of read-only WAL SQLite ``Store`` connections."""

    def __init__(self, main_store: Store) -> None:
        self._main = main_store
        self._db_path = getattr(main_store, "db_path", None)
        self._use_pool = bool(self._db_path is not None and Path(self._db_path).is_file())
        self._local = threading.local()
        self._lock = threading.Lock()
        self._opened: list[Store] = []
        self._closed = False
        self._close_errors: list[str] = []
        self._fallback_lock = threading.RLock()

    @property
    def pooled(self) -> bool:
        return self._use_pool

    @property
    def open_connections(self) -> int:
        with self._lock:
            return len(self._opened)

    @property
    def close_errors(self) -> list[str]:
        with self._lock:
            return list(self._close_errors)

    def get_reader(self) -> Store:
        if not self._use_pool or self._db_path is None:
            return self._main
        existing = getattr(self._local, "store", None)
        if existing is not None:
            return existing
        with self._lock:
            if self._closed:
                return self._main
            # Allow close_all() on the shutdown thread after shutdown_pool(wait=True)
            # drains workers; during serving each handle stays strictly thread-local.
            reader = Store.open(self._db_path, threaded=True, readonly=True)
            self._opened.append(reader)
            self._local.store = reader
            return reader

    def close_all(self) -> None:
        with self._lock:
            self._closed = True
            opened = list(self._opened)
            self._opened.clear()
        errs: list[str] = []
        for reader in opened:
            try:
                reader.close()
            except Exception as exc:
                errs.append(f"{type(exc).__name__}: {exc}")
        if errs:
            with self._lock:
                self._close_errors.extend(errs)


class _PooledStoreProxy:
    """Delegates every read attribute access to the calling thread's read-only ``Store``."""

    def __init__(self, pool: _ReaderStorePool) -> None:
        self._pool = pool

    def __getattr__(self, name: str) -> Any:
        return getattr(self._pool.get_reader(), name)


class _WebTelemetry:
    """Thread-safe request concurrency and latency counters for `/api/perf-stats`."""

    def __init__(self, *, max_workers: int) -> None:
        self._lock = threading.Lock()
        self.max_workers = int(max_workers)
        self.requests_total = 0
        self.in_flight_current = 0
        self.in_flight_peak = 0
        self.total_latency_ms = 0.0

    def enter(self) -> float:
        with self._lock:
            self.requests_total += 1
            self.in_flight_current += 1
            if self.in_flight_current > self.in_flight_peak:
                self.in_flight_peak = self.in_flight_current
        return time.perf_counter()

    def leave(self, t0: float) -> None:
        elapsed_ms = max(0.0, (time.perf_counter() - t0) * 1000.0)
        with self._lock:
            self.in_flight_current = max(0, self.in_flight_current - 1)
            self.total_latency_ms += elapsed_ms

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            avg_ms = (self.total_latency_ms / self.requests_total) if self.requests_total > 0 else 0.0
            return {
                "executor_max_workers": self.max_workers,
                "requests_total": self.requests_total,
                "in_flight_current": self.in_flight_current,
                "in_flight_peak": self.in_flight_peak,
                "avg_latency_ms": round(avg_ms, 3),
            }


class BoundedConcurrentHTTPServer(HTTPServer):
    """Pure-stdlib HTTP server backed by a bounded ThreadPoolExecutor and backpressure."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        request_handler_class: type[BaseHTTPRequestHandler],
        *,
        max_workers: int = 24,
        max_queue: int = 128,
        telemetry: _WebTelemetry | None = None,
    ) -> None:
        super().__init__(server_address, request_handler_class)
        self.max_workers = max(2, int(max_workers))
        self.max_queue = max(self.max_workers, int(max_queue))
        self._queue_sem = threading.BoundedSemaphore(self.max_queue)
        self._executor = ThreadPoolExecutor(
            max_workers=self.max_workers,
            thread_name_prefix="dkb-web",
        )
        self._telemetry = telemetry or _WebTelemetry(max_workers=self.max_workers)
        self._pool_closed = False
        self._pool_lock = threading.Lock()

    def _run_request(self, request: Any, client_address: Any) -> None:
        t0 = self._telemetry.enter()
        try:
            self.finish_request(request, client_address)
        except Exception:
            self.handle_error(request, client_address)
        finally:
            self._telemetry.leave(t0)
            self.shutdown_request(request)
            self._queue_sem.release()

    def process_request(self, request: Any, client_address: Any) -> None:
        with self._pool_lock:
            if self._pool_closed:
                self.shutdown_request(request)
                return
            acquired = self._queue_sem.acquire(timeout=5.0)
            if not acquired:
                self.shutdown_request(request)
                return
            try:
                self._executor.submit(self._run_request, request, client_address)
            except RuntimeError:
                self._queue_sem.release()
                self.shutdown_request(request)

    def shutdown_pool(self, *, wait: bool = True) -> None:
        with self._pool_lock:
            if self._pool_closed:
                return
            self._pool_closed = True
        self._executor.shutdown(wait=wait)

    def server_close(self) -> None:
        self.shutdown_pool(wait=True)
        super().server_close()


def _bounds_coverage_payload(store: Any, lock: Any) -> dict[str, Any]:
    """Aggregate non-NDA library asset/verification coverage across B1-B62."""
    from ..causal_graph import nda_asset_ids

    catalog = demo_fallback._canonical_b1_b62_rules()
    counts_asset = {item["b_code"]: 0 for item in catalog}
    counts_verified = {item["b_code"]: 0 for item in catalog}
    b_re = re.compile(r"\bB([1-9]|[1-5][0-9]|6[0-2])\b", re.IGNORECASE)

    with lock:
        nda_set = nda_asset_ids(store)
        rows = store.conn.execute(
            "SELECT asset_id, fields_json, tags_json FROM assets ORDER BY asset_id"
        ).fetchall()

    n_nda_excluded = 0
    for row in rows:
        aid = str(row[0])
        if aid in nda_set:
            n_nda_excluded += 1
            continue
        raw_fields = str(row[1] or "{}")
        raw_tags = str(row[2] or "[]")
        try:
            fields = json.loads(raw_fields)
        except ValueError:
            fields = {}
        is_verified = False
        if isinstance(fields, dict):
            audit = fields.get("contract_audit")
            if isinstance(audit, dict) and audit.get("verified") is True:
                is_verified = True
            elif fields.get("contract_verified") is True:
                is_verified = True
        hay = f"{raw_fields} {raw_tags}"
        matched = {f"B{int(m.group(1))}" for m in b_re.finditer(hay)}
        for code in matched:
            if code in counts_asset:
                counts_asset[code] += 1
                if is_verified:
                    counts_verified[code] += 1

    rules_out: list[dict[str, Any]] = []
    covered = 0
    for item in catalog:
        bc = item["b_code"]
        ac = counts_asset[bc]
        vc = counts_verified[bc]
        if ac > 0:
            covered += 1
        status = "covered_verified" if vc > 0 else ("covered_unverified" if ac > 0 else "uncovered")
        rules_out.append({
            **item,
            "asset_count": ac,
            "verified_count": vc,
            "status": status,
        })

    return {
        "total_rules": 62,
        "core_rf": 52,
        "rf_system": 10,
        "covered_count": covered,
        "coverage_ratio": round(covered / 62.0, 4),
        "n_nda_excluded_assets": n_nda_excluded,
        "rules": rules_out,
        "demo": False,
        "demo_fallback": False,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }


def _privacy_ledger_payload(config: LibraryConfig) -> dict[str, Any]:
    """Read `.rfkb-pack v4` DP PrivacyBudgetLedger JSON if configured, else demo fallback."""
    for name in ("dp_ledger.json", "privacy_ledger.json"):
        p = config.home / name
        if p.is_file():
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                break
            if not isinstance(raw, dict):
                break
            eps_max = float(raw.get("epsilon_max") or raw.get("epsilon_budget") or 1.0)
            eps_used = float(raw.get("epsilon_used") or raw.get("epsilon_spent") or 0.0)
            dlt_max = float(raw.get("delta_max") or raw.get("delta_budget") or 1.0e-4)
            dlt_used = float(raw.get("delta_used") or raw.get("delta_spent") or 0.0)
            entries_raw = raw.get("entries") if isinstance(raw.get("entries"), list) else []
            safe_hist: list[dict[str, Any]] = []
            for ent in entries_raw[-20:]:
                if not isinstance(ent, dict):
                    continue
                safe_hist.append({
                    "at": str(ent.get("at") or ""),
                    "purpose": str(ent.get("purpose") or "rfkb_pack_v4_export"),
                    "epsilon": float(ent.get("epsilon") or 0.0),
                    "delta": float(ent.get("delta") or 0.0),
                    "pack_sha256": str(ent.get("pack_sha256") or "")[:64],
                })
            return {
                "schema": str(raw.get("schema") or "rfkb.dp_ledger.v1"),
                "epsilon_budget": round(eps_max, 6),
                "epsilon_spent": round(eps_used, 6),
                "epsilon_remaining": round(max(0.0, eps_max - eps_used), 6),
                "delta_budget": dlt_max,
                "delta_spent": dlt_used,
                "delta_remaining": max(0.0, dlt_max - dlt_used),
                "k_min_policy": max(5, int(raw.get("k_min_policy") or 5)),
                "exhausted": (eps_used >= eps_max - 1e-12) or (dlt_used >= dlt_max - 1e-12),
                "n_exports": len(entries_raw),
                "history": safe_hist,
                "demo": False,
                "demo_fallback": False,
                "derived": True,
                "not_a_solver_result": True,
                "is_health_verdict": False,
            }
    return demo_fallback.demo_privacy_ledger()


def _scm_counterfactual_payload(
    store: Any,
    lock: Any,
    *,
    do_var: str = "arm_len_mm",
    do_value: float | None = None,
    target: str = "margin_db",
    template: str | None = None,
) -> dict[str, Any]:
    """Compute causal SCM do-calculus counterfactuals strictly on non-NDA records."""
    from ..causal_scm import StructuralCausalModel

    scm = StructuralCausalModel()
    scm.set_intercept("arm_len_mm", 19.8)
    scm.set_intercept("w_arm_mm", 1.18)
    scm.set_intercept("er_eff", 3.48)
    scm.add_edge("arm_len_mm", "s11_db", coef=-3.5)
    scm.add_edge("w_arm_mm", "s11_db", coef=-4.2)
    scm.add_edge("er_eff", "s11_db", coef=2.0)
    scm.set_intercept("s11_db", 43.2)
    scm.add_edge("w_arm_mm", "il_db", coef=-0.12)
    scm.add_edge("er_eff", "il_db", coef=0.08)
    scm.set_intercept("il_db", 0.34)
    scm.add_edge("s11_db", "margin_db", coef=-0.65)
    scm.add_edge("il_db", "margin_db", coef=-4.5)
    scm.set_intercept("margin_db", -5.2)

    valid_vars = tuple(scm.topological_order())
    if do_var not in valid_vars:
        raise ValueError(f"unknown do_var {do_var!r}; valid: {list(valid_vars)}")
    if target not in valid_vars:
        raise ValueError(f"unknown target {target!r}; valid: {list(valid_vars)}")
    if do_value is not None and not math.isfinite(do_value):
        raise ValueError("do_value must be finite")

    with lock:
        fit_rep = scm.fit_from_store(store, template=template)

    factual = {
        "arm_len_mm": round(scm._intercepts.get("arm_len_mm", 19.8), 6),
        "w_arm_mm": round(scm._intercepts.get("w_arm_mm", 1.18), 6),
        "er_eff": round(scm._intercepts.get("er_eff", 3.48), 6),
    }
    prop = scm._propagate(exogenous_u={}, interventions=None)
    for k in valid_vars:
        factual[k] = round(float(prop.get(k, factual.get(k, 0.0))), 6)

    chosen_val = float(do_value) if do_value is not None else round(factual[do_var] + 0.6, 6)
    do_res = scm.do_intervene({do_var: chosen_val}, baseline_obs=factual)
    cf_res = scm.counterfactual_attribute(factual, {do_var: chosen_val}, target=target)
    edges = [
        {"src": e.src, "dst": e.dst, "coef": round(e.coef, 6), "lag": e.lag}
        for e in scm._edges
    ]
    nodes = [
        {"id": n, "tier": scm.tier_of(n), "tier_name": scm.tier_name_of(n)}
        for n in valid_vars
    ]
    return {
        "nodes": nodes,
        "edges": edges,
        "topological_order": list(valid_vars),
        "dag_valid": True,
        "do_var": do_var,
        "do_value": round(chosen_val, 6),
        "target": target,
        "factual": factual,
        "intervened": do_res["intervened_values"],
        "ate": do_res["ate"],
        "counterfactual_delta": cf_res["delta_target"],
        "exogenous_u": cf_res["exogenous_u"],
        "fitted_from_store": int(fit_rep.get("n_equations_fitted") or 0) > 0,
        "n_records_used": int(fit_rep.get("n_records") or 0),
        "n_nda_excluded_assets": int(fit_rep.get("n_nda_excluded_assets") or 0),
        "demo": False,
        "demo_fallback": False,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }


def _paper_graph_payload(store: Any, lock: Any) -> dict[str, Any]:
    """Build non-NDA 4-stage Paper -> Equation -> Curve -> Reproduction graph."""
    from ..causal_graph import nda_asset_ids
    from ..citations import extract_and_link_paper_graph, parse_bibtex_entries

    papers: list[dict[str, Any]] = []
    equations: list[str] = []
    curve_ids: list[str] = []
    run_ids: list[str] = []
    with lock:
        blocked = nda_asset_ids(store)
        rows = store.conn.execute(
            "SELECT asset_id, kind, title, text, fields_json FROM assets ORDER BY asset_id"
        ).fetchall()
    for row in rows:
        aid = str(row["asset_id"])
        if aid in blocked:
            continue
        kind = str(row["kind"] or "").strip().lower()
        title = str(row["title"] or aid)
        text = str(row["text"] or "")
        try:
            fields = json.loads(row["fields_json"] or "{}")
        except ValueError:
            fields = {}
        if not isinstance(fields, dict):
            fields = {}

        if kind in {"paper", "citation", "document"} or fields.get("cite_key") or fields.get("arxiv_id") or fields.get("doi"):
            parsed_bib = parse_bibtex_entries(text) if ("@" in text and "{" in text) else []
            if parsed_bib:
                papers.extend(parsed_bib)
            else:
                papers.append({
                    "cite_key": str(fields.get("cite_key") or aid),
                    "title": str(fields.get("title") or title),
                    "year": str(fields.get("year") or ""),
                    "doi": str(fields.get("doi") or ""),
                    "arxiv_id": str(fields.get("arxiv_id") or ""),
                })
        elif kind in {"equation", "formula"}:
            eq_str = str(fields.get("equation") or fields.get("formula") or title).strip()
            if eq_str:
                equations.append(eq_str)
        elif kind in {"s_param", "curve", "digitized_curve"}:
            curve_ids.append(aid)
        elif kind in {"design_run", "verified_design"}:
            run_ids.append(aid)

        for key in ("equation", "formula"):
            eq_val = fields.get(key)
            if isinstance(eq_val, str) and eq_val.strip() and eq_val.strip() not in equations:
                equations.append(eq_val.strip())

    graph = extract_and_link_paper_graph(
        papers,
        equations=equations[:24],
        digitized_curve_ids=curve_ids[:24],
        repro_run_ids=run_ids[:24],
    )
    return {
        **graph,
        "papers": [n for n in graph["nodes"] if n["kind"] == "paper"],
        "equations": [n for n in graph["nodes"] if n["kind"] == "equation"],
        "curves": [n for n in graph["nodes"] if n["kind"] == "digitized_curve"],
        "reproductions": [n for n in graph["nodes"] if n["kind"] == "repro_run"],
        "links": graph["edges"],
        "n_nda_excluded_assets": len(blocked),
        "demo": False,
        "demo_fallback": False,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }


def _selfplay_review_payload(
    store: Any,
    lock: Any,
    *,
    batch_size: int = 12,
    seed: int = 20261223,
) -> dict[str, Any]:
    """Read-only SvS self-play curriculum quality review (zero disk/DB writes)."""
    from ..rf_selfplay_factory import DIFFICULTY_TIERS, SelfPlayCurriculumEngine

    clamped_batch = max(1, min(int(batch_size), 32))
    engine = SelfPlayCurriculumEngine(seed=int(seed))
    tier_counts: dict[str, int] = {t: 0 for t in DIFFICULTY_TIERS}
    problems: list[dict[str, Any]] = []
    n_deduped = 0
    n_nda_excluded = 0
    # Sample across all 4 tiers in strictly read-only mode so review covers traps too.
    per_tier = max(1, math.ceil(clamped_batch / len(DIFFICULTY_TIERS)))
    with lock:
        for tier in DIFFICULTY_TIERS:
            batch = engine.generate_batch(
                store,
                batch_size=per_tier,
                difficulty_tier=tier,
                include_templates=True,
                dedupe=True,
            )
            n_deduped += int(batch.get("n_deduped") or 0)
            n_nda_excluded = max(n_nda_excluded, int(batch.get("n_nda_excluded") or 0))
            for prob in batch.get("problems") or ():
                if len(problems) >= clamped_batch:
                    break
                tier_counts[tier] = tier_counts.get(tier, 0) + 1
                problems.append(prob)
            if len(problems) >= clamped_batch:
                break

    exit2_traps = sum(
        1
        for p in problems
        if p.get("expected_gate_class") == "hard_violation"
        or "adversarial" in str(p.get("mutation_operator") or "")
    )
    sample_problems = [
        {
            "problem_sha256": str(p.get("problem_sha256") or "")[:16],
            "seed_ref": str(p.get("seed_ref") or ""),
            "mutation_operator": str(p.get("mutation_operator") or ""),
            "physics_family": str(p.get("physics_family") or ""),
            "difficulty_tier": str(p.get("difficulty_tier") or ""),
            "expected_gate_class": str(p.get("expected_gate_class") or ""),
        }
        for p in problems[:8]
    ]
    return {
        "tier_distribution": tier_counts,
        "sweet_spot_band": [0.25, 0.75],
        "exit2_trap_count": exit2_traps,
        "hard_veto_policy": -1.0,
        "n_generated": len(problems),
        "n_deduped": n_deduped,
        "n_nda_excluded": n_nda_excluded,
        "read_only_audit": True,
        "sample_problems": sample_problems,
        "demo": False,
        "demo_fallback": False,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }


def _perf_stats_payload(
    store: Any,
    lock: Any,
    config: LibraryConfig,
    *,
    telemetry: _WebTelemetry | None = None,
    reader_pool: _ReaderStorePool | None = None,
) -> dict[str, Any]:
    db_path = config.home / "dkb.sqlite3"
    db_bytes = 0
    for candidate in (db_path, Path(f"{db_path}-wal")):
        try:
            if candidate.is_file():
                db_bytes += candidate.stat().st_size
        except OSError:
            continue
    tables = (
        "files",
        "assets",
        "asset_vectors",
        "design_facets",
        "waveform_signatures",
        "waveform_features",
        "hyperedges",
        "inference_cache",
        "asset_edges",
        "asset_duplicates",
    )
    with lock:
        counts = {tbl: _table_count(store, tbl) for tbl in tables}
        ant_row = store.conn.execute(
            "SELECT COUNT(*) FROM assets WHERE kind = 'antenna_pattern'"
        ).fetchone()
        counts["antenna_patterns"] = int(ant_row[0]) if ant_row else 0
        meta_row = store.conn.execute("PRAGMA user_version").fetchone()
        schema_version = int(meta_row[0]) if meta_row and meta_row[0] is not None else 0
        jmode_row = store.conn.execute("PRAGMA journal_mode").fetchone()
        wal_enabled = str(jmode_row[0] or "").lower() == "wal" if jmode_row else False
    tel = telemetry.snapshot() if telemetry is not None else {
        "executor_max_workers": 24,
        "requests_total": 0,
        "in_flight_current": 0,
        "in_flight_peak": 0,
        "avg_latency_ms": 0.0,
    }
    return {
        "db_bytes": db_bytes,
        "counts": counts,
        "vector_index": config.models.vector_index or "auto",
        "schema_version": schema_version,
        "ui_version": "8.0",
        "demo_fallback": False,
        "wal_enabled": wal_enabled,
        "read_only_mode": True,
        "pool_connections_active": reader_pool.open_connections if reader_pool is not None else 0,
        **tel,
    }


def build_app(
    home: str | Path | None = None,
    *,
    host: str = "127.0.0.1",
    port: int = 8780,
    max_workers: int = 24,
) -> tuple[BoundedConcurrentHTTPServer, Store]:
    """Create the bounded concurrent local HTTP web UI server and return ``(server, store)``.

    Uses SQLite WAL mode with a writer-preference reader-writer lock, a
    thread-local read-only connection pool, and a bounded ``ThreadPoolExecutor``
    so concurrent GET requests execute in parallel without blocking on a single
    global ``RLock`` or spawning unbounded threads.
    """
    config = LibraryConfig.load(home)
    main_store = Store.open(config.home / "dkb.sqlite3", threaded=True)
    rwlock = _ReaderWriterLock()
    reader_pool = _ReaderStorePool(main_store)
    telemetry = _WebTelemetry(max_workers=max(2, int(max_workers)))
    store: Any = _PooledStoreProxy(reader_pool) if reader_pool.pooled else main_store
    # For file-backed WAL databases, concurrent reads execute truly in parallel under rwlock.read_lock().
    # For :memory: / non-file fallback, preserve strict serialization via RLock on the single connection.
    lock: Any = rwlock.read_lock() if reader_pool.pooled else reader_pool._fallback_lock

    def _encoder() -> Any:
        spec = config.models.vector_encoder
        if not spec:
            return None
        prov = config.models.onnx_provider
        return encoder_cached(spec, provider=prov) if prov else encoder_cached(spec)

    def _reranker() -> Any:
        spec = config.models.reranker
        if not spec:
            return None
        prov = config.models.onnx_provider
        return reranker_cached(spec, provider=prov) if prov else reranker_cached(spec)

    def _synonyms() -> tuple[tuple[str, ...], ...]:
        return load_library_synonyms(config) if config.search.query_expansion else ()

    def _is_empty() -> bool:
        with lock:
            row = store.conn.execute("SELECT COUNT(*) FROM assets").fetchone()
            return int(row[0]) == 0 if row else True

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _security_headers(self) -> None:
            self.send_header("Content-Security-Policy", _CSP)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Cache-Control", "no-store")

        def _send_bytes(self, status: int, content_type: str, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self._security_headers()
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, status: int, payload: Any) -> None:
            clean = _sanitize_json(payload)
            body = json.dumps(clean, allow_nan=False, ensure_ascii=False, default=str).encode("utf-8")
            self._send_bytes(status, "application/json; charset=utf-8", body)

        def _serve_static(self, name: str) -> None:
            target, mime = _resolve_static(name)
            if target is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": f"static file not found: {name}"})
                return
            try:
                body = target.read_bytes()
            except OSError:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": f"static file unreadable: {name}"})
                return
            self._send_bytes(HTTPStatus.OK, mime, body)

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            if path in ("/", "/index.html"):
                self._serve_static("index.html")
                return

            if path.startswith("/static/"):
                name = unquote(path[len("/static/") :])
                self._serve_static(name)
                return

            if path == "/api/demo-status":
                with lock:
                    row = store.conn.execute("SELECT COUNT(*) FROM assets").fetchone()
                    n_assets = int(row[0]) if row else 0
                    tpls = _known_templates(store)
                is_demo = n_assets == 0
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "demo_fallback": is_demo,
                        "assets": n_assets,
                        "templates": [demo_fallback.DEMO_TEMPLATE] if is_demo else tpls,
                        "note": demo_fallback.DEMO_NOTE if is_demo else "",
                    },
                )
                return

            if path == "/api/status":
                with lock:
                    data = store.status()
                    data["templates"] = _known_templates(store)
                is_demo = int(data.get("assets") or 0) == 0
                data["demo_fallback"] = is_demo
                data["ui_version"] = "8.0"
                data["workbench"] = "Loop Bench v8.0"
                data["models"] = {
                    "vector_encoder": config.models.vector_encoder,
                    "reranker": config.models.reranker,
                }
                data["search"] = {
                    "query_expansion": config.search.query_expansion,
                    "synonyms_file": bool(config.search.synonyms_file),
                }
                if is_demo:
                    data = demo_fallback.demo_status(data)
                self._send_json(HTTPStatus.OK, data)
                return

            if path == "/api/search":
                q = (qs.get("q") or [""])[0].strip() or None
                mode = (qs.get("mode") or ["auto"])[0]
                kinds = [v.strip() for v in qs.get("kind", []) if v.strip()]
                roots = [v.strip() for v in qs.get("root", []) if v.strip()]
                expand_param = (qs.get("expand") or [""])[0].strip().lower()
                use_expand = (
                    expand_param in ("1", "true", "yes")
                    if expand_param
                    else config.search.query_expansion
                )
                want_federated = _parse_bool((qs.get("federated") or [""])[0])
                try:
                    limit = max(1, min(int((qs.get("limit") or ["20"])[0]), 100))
                    offset = max(0, int((qs.get("offset") or ["0"])[0]))
                except ValueError:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "limit and offset must be integers"})
                    return
                use_federated = (
                    want_federated
                    and config.feature_enabled("multi_lib_federation")
                    and bool(config.attached_libraries)
                )
                if _is_empty() and not use_federated:
                    self._send_json(
                        HTTPStatus.OK,
                        demo_fallback.demo_search(q=q, kinds=kinds or None, limit=limit, offset=offset),
                    )
                    return
                # Initialize ONNX encoder/reranker and load synonyms OUTSIDE the SQLite lock.
                try:
                    enc = _encoder() if mode != "word" else None
                    rr = _reranker() if mode not in ("word", "vector") else None
                    extra = _synonyms() if use_expand else ()
                except (ValueError, RuntimeError, OSError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc), "total": 0, "hits": []})
                    return
                with lock:
                    try:
                        if use_federated:
                            from ..federation import federated_search

                            res = federated_search(
                                store,
                                SearchQuery(
                                    text=q,
                                    kinds=kinds or None,
                                    roots=roots or None,
                                    limit=limit,
                                    offset=offset,
                                ),
                                config.attached_libraries,
                                mode=mode,
                                limit=limit,
                                encoder=enc,
                                reranker=rr,
                                expand=use_expand,
                            )
                            norm_hits: list[dict[str, Any]] = []
                            for raw_hit in res.get("hits") or []:
                                item = dict(raw_hit)
                                norm_files: list[dict[str, Any]] = []
                                for f_entry in item.get("files") or []:
                                    if isinstance(f_entry, dict) and (
                                        "root" in f_entry or "path" in f_entry or "rel_path" in f_entry
                                    ):
                                        p_val = (
                                            f_entry.get("path")
                                            if f_entry.get("path") is not None
                                            else f_entry.get("rel_path")
                                        )
                                        rp_val = (
                                            f_entry.get("rel_path")
                                            if f_entry.get("rel_path") is not None
                                            else f_entry.get("path")
                                        )
                                        norm_files.append({
                                            "root": f_entry.get("root"),
                                            "path": p_val,
                                            "rel_path": rp_val,
                                        })
                                    else:
                                        norm_files.append(f_entry)
                                item["files"] = norm_files
                                norm_hits.append(item)
                            res = dict(res)
                            res["hits"] = norm_hits
                        else:
                            res = search_assets(
                                store,
                                text=q,
                                kinds=kinds or None,
                                roots=roots or None,
                                limit=limit,
                                offset=offset,
                                encoder=enc,
                                reranker=rr,
                                mode=mode,
                                expand=use_expand,
                                extra_synonyms=extra,
                            )
                    except (ValueError, RuntimeError, OSError) as exc:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc), "total": 0, "hits": []})
                        return
                self._send_json(HTTPStatus.OK, res)
                return

            if path.startswith("/api/asset/"):
                aid = unquote(path[len("/api/asset/") :]).strip()
                lib_alias = (qs.get("library") or [""])[0].strip()
                if lib_alias and lib_alias != "primary":
                    spec = next(
                        (s for s in config.attached_libraries if s.name == lib_alias and s.enabled),
                        None,
                    )
                    if spec is None:
                        self._send_json(
                            HTTPStatus.NOT_FOUND,
                            {"error": f"unknown attached library: {lib_alias}"},
                        )
                        return
                    from ..federation import (
                        _open_readonly_store,
                        _resolve_db_path,
                        _validate_library_schema,
                    )

                    db_path = _resolve_db_path(spec.path)
                    if not db_path.is_file():
                        self._send_json(
                            HTTPStatus.NOT_FOUND,
                            {"error": f"attached library database not found: {lib_alias}"},
                        )
                        return
                    att_store: Store | None = None
                    try:
                        att_store = _open_readonly_store(db_path)
                        _validate_library_schema(att_store)
                        asset = get_asset_or_note(att_store, aid)
                        if asset is not None and not spec.allow_nda:
                            nda_roots = {
                                str(r[0])
                                for r in att_store.conn.execute(
                                    "SELECT name FROM roots WHERE nda != 0"
                                ).fetchall()
                            }
                            if nda_roots and asset.get("kind") != "design_note":
                                files = asset.get("files") or []
                                non_nda = [
                                    f for f in files if str(f.get("root") or "") not in nda_roots
                                ]
                                if not non_nda:
                                    asset = None
                                else:
                                    asset = dict(asset)
                                    asset["files"] = non_nda
                    except (ValueError, OSError, sqlite3.Error) as exc:
                        self._send_json(
                            HTTPStatus.BAD_REQUEST,
                            {"error": f"failed to read attached library {lib_alias}: {exc}"},
                        )
                        return
                    finally:
                        if att_store is not None:
                            att_store.close()
                    if asset is None:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": f"no such asset: {aid}"})
                        return
                    asset = dict(asset)
                    asset.setdefault("library_alias", lib_alias)
                    asset.setdefault("library_role", "attached")
                    self._send_json(HTTPStatus.OK, asset)
                    return
                if _is_empty():
                    asset = demo_fallback.demo_get_asset(aid)
                else:
                    with lock:
                        asset = get_asset_or_note(store, aid)
                if asset is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": f"no such asset: {aid}"})
                    return
                self._send_json(HTTPStatus.OK, asset)
                return

            if path == "/api/context":
                q = (qs.get("q") or [""])[0].strip()
                if not q:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "query parameter q is required"})
                    return
                allow_fake = _parse_bool((qs.get("allow_fake") or [""])[0])
                try:
                    budget = max(200, min(int((qs.get("budget") or ["6000"])[0]), 50000))
                except ValueError:
                    budget = 6000
                if _is_empty():
                    self._send_json(HTTPStatus.OK, demo_fallback.demo_context(q))
                    return
                try:
                    enc = _encoder()
                    rr = _reranker()
                except (ValueError, RuntimeError, OSError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                with lock:
                    pack = context_pack(
                        store,
                        q,
                        budget_chars=budget,
                        allow_fake=allow_fake,
                        encoder=enc,
                        reranker=rr,
                    )
                self._send_json(HTTPStatus.OK, pack)
                return

            if path == "/api/prior":
                template = (qs.get("template") or [""])[0].strip()
                if not template:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "template parameter is required"})
                    return
                allow_fake = _parse_bool((qs.get("allow_fake") or [""])[0])
                method = (qs.get("method") or ["iqr"])[0].strip() or "iqr"
                substrate = (qs.get("substrate") or [""])[0].strip() or None
                fidelity = (qs.get("fidelity") or [""])[0].strip() or None
                if _is_empty():
                    self._send_json(HTTPStatus.OK, demo_fallback.demo_prior(template, method=method))
                    return
                try:
                    f0 = _parse_float((qs.get("f0") or [""])[0])
                    top = max(1, min(int((qs.get("top") or ["5"])[0]), 50))
                    band = _parse_band((qs.get("band") or [""])[0])
                    with lock:
                        res = prior_bounds(
                            store,
                            template,
                            band_ghz=band,
                            f0_ghz=f0,
                            substrate=substrate,
                            top_k=top,
                            fidelity=fidelity,
                            allow_fake=allow_fake,
                            method=method,
                        )
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/diagnose":
                q = (qs.get("q") or [""])[0].strip()
                template = (qs.get("template") or [""])[0].strip() or None
                symptom = (qs.get("symptom") or [""])[0].strip()
                if not (q or template or symptom):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "provide q, template, or symptom"})
                    return
                allow_fake = _parse_bool((qs.get("allow_fake") or [""])[0])
                method = (qs.get("method") or ["iqr"])[0].strip() or "iqr"
                substrate = (qs.get("substrate") or [""])[0].strip() or None
                fidelity = (qs.get("fidelity") or [""])[0].strip() or None
                try:
                    f0 = _parse_float((qs.get("f0") or [""])[0])
                    top = max(1, min(int((qs.get("top") or ["5"])[0]), 25))
                    band = _parse_band((qs.get("band") or [""])[0])
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                if _is_empty():
                    self._send_json(HTTPStatus.OK, demo_fallback.demo_diagnose(q, template))
                    return
                # ONNX init and synonym loading outside SQLite lock.
                try:
                    enc = _encoder()
                    rr = _reranker()
                    extra = _synonyms()
                except (ValueError, RuntimeError, OSError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                with lock:
                    try:
                        res = diagnose_design_issue(
                            store,
                            query=q,
                            template_family=template,
                            symptom=symptom,
                            f0_ghz=f0,
                            band_ghz=band,
                            substrate=substrate,
                            top_k=top,
                            fidelity=fidelity,
                            allow_fake=allow_fake,
                            bounds_method=method,
                            encoder=enc,
                            reranker=rr,
                            expand=config.search.query_expansion,
                            extra_synonyms=extra,
                        )
                    except ValueError as exc:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                        return
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/prior-spec":
                template = (qs.get("template") or [""])[0].strip()
                if not template:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "template parameter is required"})
                    return
                allow_fake = _parse_bool((qs.get("allow_fake") or [""])[0])
                method = (qs.get("method") or ["iqr"])[0].strip() or "iqr"
                substrate = (qs.get("substrate") or [""])[0].strip() or None
                fidelity = (qs.get("fidelity") or [""])[0].strip() or None
                if _is_empty():
                    self._send_json(HTTPStatus.OK, demo_fallback.demo_prior_spec(template, method=method))
                    return
                try:
                    f0 = _parse_float((qs.get("f0") or [""])[0])
                    seeds = max(0, min(int((qs.get("seeds") or ["3"])[0]), 20))
                    band = _parse_band((qs.get("band") or [""])[0])
                    t_bounds = dict(parse_bound_flag(item) for item in qs.get("target_bound", []) if item.strip())
                    with lock:
                        res = export_prior_spec(
                            store,
                            template,
                            target_bounds=t_bounds or None,
                            band_ghz=band,
                            f0_ghz=f0,
                            substrate=substrate,
                            fidelity=fidelity,
                            allow_fake=allow_fake,
                            method=method,
                            n_diverse_seeds=seeds,
                        )
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/compare":
                raw_ids = list(qs.get("id", []))
                for csv_ids in qs.get("ids", []):
                    raw_ids.extend(part.strip() for part in csv_ids.split(",") if part.strip())
                if _is_empty():
                    self._send_json(HTTPStatus.OK, demo_fallback.demo_compare(raw_ids))
                    return
                try:
                    with lock:
                        res = compare_design_assets(store, raw_ids)
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/find":
                allow_fake = _parse_bool((qs.get("allow_fake") or [""])[0])
                substrate = (qs.get("substrate") or [""])[0].strip() or None
                template = (qs.get("template") or [""])[0].strip() or None
                fidelity = (qs.get("fidelity") or [""])[0].strip() or None
                if _is_empty():
                    self._send_json(HTTPStatus.OK, demo_fallback.demo_find())
                    return
                try:
                    f0 = _parse_float((qs.get("f0") or [""])[0])
                    s11_max = _parse_float((qs.get("s11_max") or [""])[0])
                    s21_min = _parse_float((qs.get("s21_min") or [""])[0])
                    ports_raw = (qs.get("ports") or [""])[0].strip()
                    ports = int(ports_raw) if ports_raw else None
                    limit = max(1, min(int((qs.get("limit") or ["20"])[0]), 100))
                    band = _parse_band((qs.get("band") or [""])[0])
                    with lock:
                        res = find_designs_by_spec(
                            store,
                            f0_ghz=f0,
                            band_ghz=band,
                            s11_max_db=s11_max,
                            s21_min_db=s21_min,
                            n_ports=ports,
                            substrate=substrate,
                            template_family=template,
                            fidelity=fidelity,
                            allow_fake=allow_fake,
                            limit=limit,
                        )
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/curve":
                asset_id = (qs.get("id") or [""])[0].strip()
                if not asset_id:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "id parameter is required"})
                    return
                if _is_empty():
                    status, payload = demo_fallback.demo_curve_payload(asset_id)
                    self._send_json(status, payload)
                    return
                try:
                    status, payload = _curve_payload(store, lock, config, asset_id)
                except Exception as exc:  # noqa: BLE001 a drawing aid must answer, never 500
                    status = HTTPStatus.OK
                    payload = {
                        "asset_id": asset_id,
                        "title": None,
                        "file": None,
                        "format": None,
                        "freq_hz": [],
                        "db": {},
                        "s11": None,
                        "band_ghz": None,
                        "note": f"the curve could not be prepared: {exc}",
                    }
                self._send_json(status, payload)
                return

            if path == "/api/pareto":
                template = (qs.get("template") or [""])[0].strip()
                if not template:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "template parameter is required"})
                    return
                try:
                    objectives = [_parse_objective(raw) for raw in qs.get("objective", []) if raw.strip()]
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                if len(objectives) < 2:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {
                            "error": "at least two objectives are needed, each given as objective=metric:min "
                            "or objective=metric:max",
                        },
                    )
                    return
                if len({name for name, _direction in objectives}) != len(objectives):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "the same metric was given twice"})
                    return
                if _is_empty():
                    self._send_json(HTTPStatus.OK, demo_fallback.demo_pareto(template, objectives))
                    return
                allow_fake = _parse_bool((qs.get("allow_fake") or [""])[0])
                raw_limit = (qs.get("limit") or [""])[0].strip()
                try:
                    limit = max(1, min(int(raw_limit), 20000)) if raw_limit else None
                except ValueError:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "limit must be an integer"})
                    return
                parsed_obj = [{"metric": name, "direction": direction} for name, direction in objectives]
                with lock:
                    try:
                        res = compute_pareto_front(
                            store, template, parsed_obj, real_only=not allow_fake, limit=limit
                        )
                        res["plot_points"] = _pareto_plot_points(store, res["ranks"], objectives)
                    except ValueError as exc:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                        return
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/pareto-metrics":
                template = (qs.get("template") or [""])[0].strip()
                if not template:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "template parameter is required"})
                    return
                if _is_empty():
                    self._send_json(HTTPStatus.OK, demo_fallback.demo_pareto_metrics(template))
                    return
                allow_fake = _parse_bool((qs.get("allow_fake") or [""])[0])
                with lock:
                    res = _pareto_metrics(store, template, allow_fake=allow_fake)
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/case":
                template = (qs.get("template") or [""])[0].strip()
                if not template:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "template parameter is required"})
                    return
                band = (qs.get("band") or [""])[0].strip() or None
                substrate = (qs.get("substrate") or [""])[0].strip() or None
                real_only = _parse_bool((qs.get("real_only") or [""])[0])
                try:
                    max_chars = max(500, min(int((qs.get("max_chars") or ["12000"])[0]), 60000))
                except ValueError:
                    max_chars = 12000
                if _is_empty():
                    self._send_json(HTTPStatus.OK, demo_fallback.demo_worked_case(template))
                    return
                try:
                    with lock:
                        card = build_worked_case(
                            store,
                            template,
                            band=band,
                            substrate=substrate,
                            real_solver_only=real_only,
                            max_chars=max_chars,
                        )
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                self._send_json(HTTPStatus.OK, card)
                return

            if path == "/api/accelerate":
                template = (qs.get("template") or [""])[0].strip()
                if not template:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "template parameter is required"})
                    return
                band = (qs.get("band") or [""])[0].strip() or None
                substrate = (qs.get("substrate") or [""])[0].strip() or None
                real_only = _parse_bool((qs.get("real_only") or [""])[0])
                if _is_empty():
                    self._send_json(HTTPStatus.OK, demo_fallback.demo_acceleration_plan(template))
                    return
                try:
                    with lock:
                        plan = build_acceleration_plan(
                            store,
                            template,
                            band=band,
                            substrate=substrate,
                            real_solver_only=real_only,
                        )
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                self._send_json(HTTPStatus.OK, plan)
                return

            if path == "/api/nearest-eval":
                template = (qs.get("template") or [""])[0].strip()
                if not template:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "template parameter is required"})
                    return
                band = (qs.get("band") or [""])[0].strip() or None
                substrate = (qs.get("substrate") or [""])[0].strip() or None
                try:
                    k = max(1, min(int((qs.get("k") or ["5"])[0]), 50))
                    params = _parse_nearest_params(qs)
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                if not params:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": "provide at least one numeric parameter via params={...} or query flags"},
                    )
                    return
                if _is_empty():
                    self._send_json(HTTPStatus.OK, demo_fallback.demo_nearest_eval(template, params, k=k))
                    return
                try:
                    with lock:
                        res = nearest_eval_lookup(
                            store,
                            template,
                            params,
                            band=band,
                            substrate=substrate,
                            k=k,
                        )
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/waveform-features":
                asset_id = (qs.get("asset_id") or qs.get("id") or [""])[0].strip()
                if not asset_id:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "asset_id parameter is required"})
                    return
                try:
                    band = _parse_band((qs.get("band") or [""])[0])
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                if _is_empty():
                    status, payload = demo_fallback.demo_waveform_features(asset_id)
                    self._send_json(status, payload)
                    return
                status, payload = _waveform_features_payload(store, lock, config, asset_id, band=band)
                self._send_json(status, payload)
                return

            if path == "/api/compare-curves":
                id_a = (qs.get("a") or [""])[0].strip()
                id_b = (qs.get("b") or [""])[0].strip()
                if not id_a or not id_b:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "both a and b asset_id parameters are required"})
                    return
                try:
                    band = _parse_band((qs.get("band") or [""])[0])
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                if _is_empty():
                    self._send_json(HTTPStatus.OK, demo_fallback.demo_compare_curves(id_a, id_b, band_ghz=band))
                    return
                status, payload = _compare_curves_payload(store, lock, config, id_a, id_b, band_ghz=band)
                self._send_json(status, payload)
                return

            if path == "/api/jacobian":
                template = (qs.get("template") or [""])[0].strip()
                if not template:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "template parameter is required"})
                    return
                band = (qs.get("band") or [""])[0].strip() or None
                substrate = (qs.get("substrate") or [""])[0].strip() or None
                real_only = _parse_bool((qs.get("real_only") or [""])[0])
                allow_fake = _parse_bool((qs.get("allow_fake") or [""])[0])
                if _is_empty():
                    self._send_json(HTTPStatus.OK, demo_fallback.demo_jacobian(template))
                    return
                try:
                    with lock:
                        res = jacobian_mod.build_empirical_jacobian(
                            store,
                            template,
                            band=band,
                            substrate=substrate,
                            real_solver_only=real_only,
                            allow_fake=allow_fake,
                        )
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/consolidate":
                template = (qs.get("template") or [""])[0].strip() or None
                allow_fake = (qs.get("allow_fake") or ["false"])[0].strip().lower() in (
                    "1", "true", "yes", "on"
                )
                if _is_empty():
                    self._send_json(HTTPStatus.OK, demo_fallback.demo_consolidate(template))
                    return
                with lock:
                    if template:
                        res = consolidate_mod.consolidate_template(
                            store, template, allow_fake=allow_fake
                        )
                    else:
                        res = consolidate_mod.consolidate_library(store, allow_fake=allow_fake)
                self._send_json(HTTPStatus.OK, res)
                return

            if path.startswith("/api/graph/"):
                aid = unquote(path[len("/api/graph/") :]).strip()
                if not aid:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "asset_id is required"})
                    return
                try:
                    hops = max(1, min(int((qs.get("hops") or ["2"])[0]), 2))
                    limit = max(1, min(int((qs.get("limit") or ["80"])[0]), 200))
                except ValueError:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "hops and limit must be integers"})
                    return
                if _is_empty():
                    status, payload = demo_fallback.demo_graph(aid, hops=hops)
                    self._send_json(status, payload)
                    return
                with lock:
                    exists = (
                        store.get_note(aid[len("note:") :]) is not None
                        if aid.startswith("note:")
                        else store.get_asset(aid) is not None
                    )
                    if not exists:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": f"no such asset: {aid}"})
                        return
                    sub = graph_mod.neighbors(store, [aid], hops=hops, limit=limit)
                sub.update({
                    "center": aid,
                    "hops": hops,
                    "derived": True,
                })
                self._send_json(HTTPStatus.OK, sub)
                return

            if path == "/api/dimensionless":
                template = (qs.get("template") or [""])[0].strip() or None
                allow_fake = _parse_bool((qs.get("allow_fake") or [""])[0])
                try:
                    f0_ghz = _parse_float((qs.get("f0_ghz") or [""])[0])
                    er = _parse_float((qs.get("er") or [""])[0])
                    h_mm = _parse_float((qs.get("h_mm") or [""])[0])
                    k = max(1, min(int((qs.get("k") or ["8"])[0]), 50))
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                if f0_ghz is None or f0_ghz <= 0:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "f0_ghz must be a positive finite number"})
                    return
                if er is None or er <= 0:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "er must be a positive finite number"})
                    return
                if h_mm is not None and h_mm <= 0:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "h_mm must be a positive finite number"})
                    return
                if _is_empty():
                    self._send_json(
                        HTTPStatus.OK,
                        demo_fallback.demo_dimensionless(
                            template=template,
                            f0_ghz=f0_ghz,
                            er=er,
                            h_mm=h_mm,
                        ),
                    )
                    return
                try:
                    with lock:
                        res = dimensionless_mod.search_dimensionless_analogs(
                            store,
                            template=template,
                            target_f0_ghz=f0_ghz,
                            target_er=er,
                            target_h_mm=h_mm,
                            top_k=k,
                            allow_fake=allow_fake,
                        )
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/fidelity-bias":
                template = (qs.get("template") or [""])[0].strip()
                if not template:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "template parameter is required"})
                    return
                allow_fake = _parse_bool((qs.get("allow_fake") or [""])[0])
                if _is_empty():
                    self._send_json(HTTPStatus.OK, demo_fallback.demo_fidelity_bias(template))
                    return
                try:
                    with lock:
                        res = fidelity_bias_mod.build_fidelity_bias_profile(
                            store,
                            template,
                            allow_fake=allow_fake,
                        )
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/hypergraph/impact":
                template = (qs.get("template") or [""])[0].strip()
                if not template:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "template parameter is required"})
                    return
                from_sub = (qs.get("from_substrate") or [""])[0].strip() or None
                to_sub = (qs.get("to_substrate") or [""])[0].strip() or None
                from_band = (qs.get("from_band") or [""])[0].strip() or None
                to_band = (qs.get("to_band") or [""])[0].strip() or None
                from_solver = (qs.get("from_solver") or [""])[0].strip() or None
                to_solver = (qs.get("to_solver") or [""])[0].strip() or None
                allow_fake = _parse_bool((qs.get("allow_fake") or [""])[0])
                if _is_empty():
                    self._send_json(
                        HTTPStatus.OK,
                        demo_fallback.demo_hypergraph_impact(
                            template,
                            from_substrate=from_sub,
                            to_substrate=to_sub,
                            from_band=from_band,
                            to_band=to_band,
                            from_solver=from_solver,
                            to_solver=to_solver,
                        ),
                    )
                    return
                try:
                    with lock:
                        res = hypergraph_mod.counterfactual_impact(
                            store,
                            template,
                            from_substrate=from_sub,
                            to_substrate=to_sub,
                            from_band=from_band,
                            to_band=to_band,
                            from_solver=from_solver,
                            to_solver=to_solver,
                            allow_fake=allow_fake,
                        )
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/antenna-patterns":
                asset_id = (qs.get("asset_id") or [""])[0].strip() or None
                if _is_empty():
                    status, payload = demo_fallback.demo_antenna_patterns(asset_id)
                    self._send_json(status, payload)
                    return
                status, payload = _antenna_patterns_payload(store, lock, asset_id)
                self._send_json(status, payload)
                return

            if path == "/api/perf-stats":
                stats = _perf_stats_payload(
                    store,
                    lock,
                    config,
                    telemetry=telemetry,
                    reader_pool=reader_pool,
                )
                if _is_empty():
                    stats = demo_fallback.demo_perf_stats(stats)
                self._send_json(HTTPStatus.OK, stats)
                return

            if path == "/api/bounds-coverage":
                if _is_empty():
                    self._send_json(HTTPStatus.OK, demo_fallback.demo_bounds_coverage())
                    return
                payload = _bounds_coverage_payload(store, lock)
                self._send_json(HTTPStatus.OK, _sanitize_json(payload))
                return

            if path == "/api/privacy-ledger":
                payload = _privacy_ledger_payload(config)
                self._send_json(HTTPStatus.OK, _sanitize_json(payload))
                return

            if path == "/api/causal/scm-counterfactual":
                do_var = (qs.get("do_var") or ["arm_len_mm"])[0].strip() or "arm_len_mm"
                target = (qs.get("target") or ["margin_db"])[0].strip() or "margin_db"
                tpl = (qs.get("template") or [""])[0].strip() or None
                raw_val = (qs.get("do_value") or [""])[0].strip()
                try:
                    do_val = float(raw_val) if raw_val else None
                except ValueError:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "do_value must be a number"})
                    return
                if _is_empty():
                    self._send_json(
                        HTTPStatus.OK,
                        demo_fallback.demo_scm_counterfactual(
                            do_var=do_var,
                            do_value=do_val,
                            target=target,
                        ),
                    )
                    return
                try:
                    payload = _scm_counterfactual_payload(
                        store,
                        lock,
                        do_var=do_var,
                        do_value=do_val,
                        target=target,
                        template=tpl,
                    )
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                self._send_json(HTTPStatus.OK, _sanitize_json(payload))
                return

            if path == "/api/papers/graph":
                if _is_empty():
                    self._send_json(HTTPStatus.OK, demo_fallback.demo_paper_graph())
                    return
                payload = _paper_graph_payload(store, lock)
                self._send_json(HTTPStatus.OK, _sanitize_json(payload))
                return

            if path == "/api/selfplay/review":
                try:
                    batch_size = max(1, min(int((qs.get("batch_size") or ["12"])[0]), 32))
                    seed = int((qs.get("seed") or ["20261223"])[0])
                except ValueError:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "batch_size and seed must be integers"})
                    return
                if _is_empty():
                    self._send_json(HTTPStatus.OK, demo_fallback.demo_selfplay_review())
                    return
                payload = _selfplay_review_payload(store, lock, batch_size=batch_size, seed=seed)
                self._send_json(HTTPStatus.OK, _sanitize_json(payload))
                return

            if path == "/api/wave-search":
                try:
                    f_min = _parse_float((qs.get("f_min") or [""])[0])
                    f_max = _parse_float((qs.get("f_max") or [""])[0])
                    s11_max = _parse_float((qs.get("s11_max") or [""])[0])
                    s21_min = _parse_float((qs.get("s21_min") or [""])[0])
                    s21_max = _parse_float((qs.get("s21_max") or [""])[0])
                    ports_raw = (qs.get("ports") or [""])[0].strip()
                    n_ports = int(ports_raw) if ports_raw else None
                    limit = max(1, min(int((qs.get("limit") or ["20"])[0]), 100))
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                if f_min is None or f_max is None:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": "f_min and f_max (in GHz) are required"},
                    )
                    return
                if f_max < f_min:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "f_max must be >= f_min"})
                    return
                if _is_empty():
                    self._send_json(
                        HTTPStatus.OK,
                        demo_fallback.demo_wave_search(
                            f_min_ghz=f_min,
                            f_max_ghz=f_max,
                            s11_max_db=s11_max,
                            s21_min_db=s21_min,
                        ),
                    )
                    return
                with lock:
                    rows = search_by_mask(
                        store,
                        f_min_ghz=f_min,
                        f_max_ghz=f_max,
                        s11_max_db=s11_max,
                        s21_min_db=s21_min,
                        s21_max_db=s21_max,
                        n_ports=n_ports,
                        limit=limit,
                    )
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "results": rows,
                        "query": {
                            "f_min_ghz": f_min,
                            "f_max_ghz": f_max,
                            "s11_max_db": s11_max,
                            "s21_min_db": s21_min,
                            "s21_max_db": s21_max,
                            "n_ports": n_ports,
                        },
                        "derived": True,
                    },
                )
                return

            # ---- Loop Bench v6.0 / v6.1 / v6.2 Endpoints ----

            if path == "/api/features":
                try:
                    items = list_features(config)
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                default_on = sum(1 for item in items if item.get("default_enabled"))
                default_off = sum(1 for item in items if not item.get("default_enabled"))
                enabled_count = sum(1 for item in items if item.get("enabled"))
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "features": items,
                        "count": len(items),
                        "default_on": default_on,
                        "default_off": default_off,
                        "enabled_count": enabled_count,
                        "demo_fallback": _is_empty(),
                    },
                )
                return

            if path == "/api/search/explain":
                q = (qs.get("q") or [""])[0].strip()
                if not q:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "query parameter q is required"})
                    return
                mode = (qs.get("mode") or ["auto"])[0].strip() or "auto"
                try:
                    limit = max(1, min(int((qs.get("limit") or ["12"])[0]), 50))
                except ValueError:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "limit must be an integer"})
                    return
                if _is_empty():
                    self._send_json(HTTPStatus.OK, demo_fallback.demo_search_explain(q))
                    return
                try:
                    enc = _encoder() if mode != "word" else None
                    rr = _reranker() if mode not in ("word", "vector") else None
                    extra = _synonyms() if config.search.query_expansion else ()
                    eff_mode = mode
                    if eff_mode in ("auto", "hybrid") and enc is None:
                        eff_mode = "word"
                except (ValueError, RuntimeError, OSError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                with lock:
                    try:
                        res = explain_search(
                            store,
                            SearchQuery(text=q, limit=limit),
                            encoder=enc,
                            reranker=rr,
                            mode=eff_mode,
                            expand=config.search.query_expansion,
                            extra_synonyms=extra,
                        )
                    except (ValueError, RuntimeError, OSError) as exc:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                        return
                res.setdefault("derived", True)
                res.setdefault("not_a_solver_result", True)
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/tree":
                q = (qs.get("q") or [""])[0].strip()
                try:
                    max_depth = max(1, min(int((qs.get("max_depth") or ["3"])[0]), 6))
                    limit_files = max(1, min(int((qs.get("limit_files") or ["12"])[0]), 50))
                except ValueError:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "max_depth and limit_files must be integers"})
                    return
                if _is_empty():
                    self._send_json(HTTPStatus.OK, demo_fallback.demo_tree(q, max_depth=max_depth))
                    return
                with lock:
                    res = browse_tree(
                        store,
                        path_query=q or None,
                        max_depth=max_depth,
                        limit_files=limit_files,
                    )
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/failure-radar":
                template = (qs.get("template") or [""])[0].strip() or None
                allow_fake = _parse_bool((qs.get("allow_fake") or [""])[0])
                try:
                    max_clusters = max(1, min(int((qs.get("max_clusters") or ["10"])[0]), 50))
                except ValueError:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "max_clusters must be an integer"})
                    return
                if _is_empty():
                    self._send_json(HTTPStatus.OK, demo_fallback.demo_failure_radar(template))
                    return
                with lock:
                    res = build_failure_radar(
                        store,
                        template=template,
                        max_clusters=max_clusters,
                        allow_fake=allow_fake,
                    )
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/em-manifold":
                exclude_template = (qs.get("exclude_template") or [""])[0].strip() or None
                allow_fake = _parse_bool((qs.get("allow_fake") or [""])[0])
                try:
                    fbw = _parse_float((qs.get("fbw") or [""])[0])
                    q_val = _parse_float((qs.get("q") or [""])[0])
                    er = _parse_float((qs.get("er") or [""])[0])
                    s11_min = _parse_float((qs.get("s11_min_db") or [""])[0])
                    s21_pass = _parse_float((qs.get("s21_pass_db") or [""])[0])
                    top_k = max(1, min(int((qs.get("top_k") or ["10"])[0]), 50))
                    min_dims = max(1, min(int((qs.get("min_shared_dims") or ["2"])[0]), 9))
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                target_features: dict[str, float] = {}
                if fbw is not None:
                    target_features["fbw_10db_pct"] = fbw
                if q_val is not None:
                    target_features["q_loaded"] = q_val
                if er is not None:
                    target_features["er"] = er
                if s11_min is not None:
                    target_features["s11_min_db"] = s11_min
                if s21_pass is not None:
                    target_features["s21_pass_db"] = s21_pass
                if not target_features:
                    target_features = {"fbw_10db_pct": 12.0, "q_loaded": 8.3, "er": 3.55}
                if _is_empty():
                    self._send_json(
                        HTTPStatus.OK,
                        demo_fallback.demo_em_manifold(
                            target_features=target_features,
                            exclude_template=exclude_template,
                        ),
                    )
                    return
                with lock:
                    res = search_em_manifold(
                        store,
                        target_features=target_features,
                        exclude_template=exclude_template,
                        top_k=top_k,
                        min_shared_dims=min_dims,
                        allow_fake=allow_fake,
                    )
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/knowledge-gap":
                template = (qs.get("template") or [""])[0].strip() or None
                allow_fake = _parse_bool((qs.get("allow_fake") or [""])[0])
                try:
                    top_rec = max(1, min(int((qs.get("top") or ["8"])[0]), 30))
                    sparse_th = max(1, min(int((qs.get("sparse_threshold") or ["5"])[0]), 100))
                except ValueError:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "top and sparse_threshold must be integers"})
                    return
                if _is_empty():
                    self._send_json(HTTPStatus.OK, demo_fallback.demo_knowledge_gap(template))
                    return
                with lock:
                    res = analyze_knowledge_gaps(
                        store,
                        template=template,
                        allow_fake=allow_fake,
                        top_recommendations=top_rec,
                        sparse_threshold=sparse_th,
                    )
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/lineage":
                template = (qs.get("template") or [""])[0].strip() or demo_fallback.DEMO_TEMPLATE
                run_id = (qs.get("run_id") or [""])[0].strip() or None
                delta_key = (qs.get("delta_key") or [""])[0].strip() or None
                allow_fake = _parse_bool((qs.get("allow_fake") or [""])[0])
                try:
                    delta_val = _parse_float((qs.get("delta_val") or [""])[0])
                    limit = max(1, min(int((qs.get("limit") or ["60"])[0]), 200))
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                if _is_empty():
                    self._send_json(
                        HTTPStatus.OK,
                        demo_fallback.demo_lineage(
                            template,
                            delta_key=delta_key,
                            delta_val=delta_val,
                        ),
                    )
                    return
                try:
                    with lock:
                        res = build_design_lineage(
                            store,
                            template,
                            run_id=run_id,
                            limit=limit,
                            allow_fake=allow_fake,
                        )
                        if delta_key and delta_val is not None:
                            base_params: dict[str, float] = {}
                            for ms in reversed(res.get("milestones") or []):
                                raw_p = ms.get("params")
                                if isinstance(raw_p, dict) and raw_p:
                                    for pk, pv in raw_p.items():
                                        if isinstance(pv, (int, float)) and not isinstance(pv, bool) and math.isfinite(float(pv)):
                                            base_params[str(pk)] = float(pv)
                                    if base_params:
                                        break
                            if base_params:
                                res["what_if"] = what_if_preview(
                                    store,
                                    template,
                                    base_params=base_params,
                                    deltas={delta_key: delta_val},
                                    allow_fake=allow_fake,
                                )
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/dossier":
                template = (qs.get("template") or [""])[0].strip() or demo_fallback.DEMO_TEMPLATE
                run_id = (qs.get("run_id") or [""])[0].strip() or None
                allow_fake = _parse_bool((qs.get("allow_fake") or [""])[0])
                if _is_empty():
                    self._send_json(HTTPStatus.OK, demo_fallback.demo_dossier(template))
                    return
                try:
                    with lock:
                        res = build_auto_dossier(
                            store,
                            template,
                            run_id=run_id,
                            include_latex=True,
                            include_svg=False,
                            allow_fake=allow_fake,
                        )
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/note-conflicts":
                template = (qs.get("template") or [""])[0].strip()
                band = (qs.get("band") or [""])[0].strip()
                include_resolved = _parse_bool((qs.get("include_resolved") or [""])[0])
                if _is_empty():
                    self._send_json(HTTPStatus.OK, demo_fallback.demo_note_conflicts(template or None))
                    return
                with lock:
                    res = detect_note_conflicts(
                        store,
                        template=template,
                        band=band,
                        include_resolved=include_resolved,
                    )
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/robustness":
                template = (qs.get("template") or [""])[0].strip()
                if not template:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "query parameter template is required"})
                    return
                metric = (qs.get("metric") or ["s11_max_db"])[0].strip() or "s11_max_db"
                if not _SAFE_METRIC_RE.match(metric):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"invalid metric identifier: {metric!r}"})
                    return
                allow_fake = _parse_bool((qs.get("allow_fake") or [""])[0])
                try:
                    raw_radius = _parse_float((qs.get("radius_pct") or [""])[0])
                    radius_pct = 0.08 if raw_radius is None else raw_radius
                    if radius_pct <= 0.0 or radius_pct > 5.0:
                        raise ValueError("radius_pct must be in (0, 5.0]")
                    top_k = max(1, min(int((qs.get("top_k") or ["10"])[0]), 50))
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                if _is_empty():
                    self._send_json(
                        HTTPStatus.OK,
                        demo_fallback.demo_robustness(
                            template,
                            metric=metric,
                            radius_pct=radius_pct,
                            top_k=top_k,
                        ),
                    )
                    return
                from ..robustness import compute_robustness_atlas

                with lock:
                    res = compute_robustness_atlas(
                        store,
                        template=template,
                        metric=metric,
                        radius_pct=radius_pct,
                        top_k=top_k,
                        allow_fake=allow_fake,
                    )
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/sparam-hygiene":
                if "path" in qs or "file" in qs:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": "arbitrary filesystem paths are not allowed; pass asset_id only"},
                    )
                    return
                asset_id = (qs.get("asset_id") or [""])[0].strip()
                if not asset_id:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "query parameter asset_id is required"})
                    return
                port_map = (qs.get("port_map") or ["12_34"])[0].strip() or "12_34"
                if port_map not in ("12_34", "13_24"):
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": f"invalid port_map: {port_map!r} (expected '12_34' or '13_24')"},
                    )
                    return
                if _is_empty():
                    code, payload = demo_fallback.demo_sparam_hygiene(asset_id)
                    self._send_json(code, payload)
                    return
                from ..sparam_hygiene import (
                    _is_touchstone_ext,
                    _telemetry_from_indexed_fields,
                    inspect_sparam_file,
                )
                from ..store import STATUS_MISSING

                try:
                    with lock:
                        asset = store.get_asset(asset_id)
                        if asset is None:
                            raise KeyError(f"asset not found: {asset_id}")
                        file_rows = [
                            (str(r["rel_path"] or ""), str(r["root_name"]), str(r["root_path"]))
                            for r in store.conn.execute(
                                "SELECT f.rel_path, r.name AS root_name, r.path AS root_path "
                                "FROM file_assets fa "
                                "JOIN files f ON f.file_id = fa.file_id "
                                "JOIN roots r ON r.id = f.root_id "
                                "WHERE fa.asset_id = ? AND f.status != ? "
                                "ORDER BY f.rel_path",
                                (asset_id, STATUS_MISSING),
                            ).fetchall()
                        ]
                    # Heavy Touchstone/CSV parsing, SVD, and FFT run outside the SQLite lock.
                    res = None
                    first_rel_path: str | None = None
                    for rel_path, root_name, root_path in file_rows:
                        if first_rel_path is None and rel_path:
                            first_rel_path = rel_path
                        if "\x00" in rel_path:
                            raise ValueError("invalid path containing null byte")
                        root_resolved = Path(root_path).resolve()
                        resolved = (root_resolved / rel_path).resolve()
                        if not resolved.is_relative_to(root_resolved):
                            raise ValueError(
                                f"path traversal rejected for asset {asset_id}: {rel_path!r}"
                            )
                        ext = resolved.suffix.lstrip(".").lower()
                        if resolved.is_file() and (_is_touchstone_ext(ext) or ext in ("ts", "csv")):
                            report = inspect_sparam_file(resolved, diff_port_map=port_map)
                            report["source"] = "file"
                            report["asset_id"] = asset_id
                            report["rel_path"] = rel_path
                            report["root"] = root_name
                            res = report
                            break
                    if res is None:
                        res = _telemetry_from_indexed_fields(asset, first_rel_path)
                except KeyError as exc:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
                    return
                except (ValueError, OSError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/manifest":
                raw_inc = (qs.get("include_tools") or [""])[0].strip().lower()
                include_tools = raw_inc not in ("0", "false", "no", "off") if raw_inc else True
                try:
                    from ..orchestrator import build_orchestrator_manifest

                    with lock:
                        res = build_orchestrator_manifest(store, config=config, include_tools=include_tools)
                except (ValueError, RuntimeError, OSError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                res.setdefault("derived", True)
                res.setdefault("not_a_solver_result", True)
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/compare-parts":
                raw_names: list[str] = []
                for chunk in qs.get("names", []):
                    raw_names.extend(part.strip() for part in chunk.split(",") if part.strip())
                if not raw_names:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": "query parameter names is required (comma-separated part names)"},
                    )
                    return
                raw_metrics: list[str] = []
                for chunk in qs.get("metrics", []):
                    raw_metrics.extend(part.strip() for part in chunk.split(",") if part.strip())
                metrics_arg = raw_metrics or None
                if _is_empty():
                    self._send_json(
                        HTTPStatus.OK,
                        demo_fallback.demo_compare_parts(raw_names, metrics=metrics_arg),
                    )
                    return
                try:
                    from ..datasheet_compare import compare_parts

                    with lock:
                        res = compare_parts(store, raw_names, metrics=metrics_arg)
                except (ValueError, RuntimeError, OSError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                res.setdefault("derived", True)
                res.setdefault("not_a_solver_result", True)
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/convergence":
                solver = (qs.get("solver") or ["auto"])[0].strip().lower() or "auto"
                if solver not in ("auto", "hfss", "openems"):
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": f"invalid solver: {solver!r} (expected 'auto', 'hfss', or 'openems')"},
                    )
                    return
                try:
                    limit = max(1, min(int((qs.get("limit") or ["100"])[0]), 500))
                except ValueError:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "limit must be an integer"})
                    return
                if _is_empty():
                    self._send_json(
                        HTTPStatus.OK,
                        demo_fallback.demo_convergence(solver=solver),
                    )
                    return
                try:
                    from ..solver_convergence import analyze_library_convergence

                    with lock:
                        res = analyze_library_convergence(store, limit=limit, solver=solver)
                except (ValueError, RuntimeError, OSError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                res.setdefault("derived", True)
                res.setdefault("not_a_solver_result", True)
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/trajectories/preview":
                fmt = (qs.get("format") or ["sft"])[0].strip().lower() or "sft"
                if fmt not in ("sft", "dpo", "grpo", "rlvr"):
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": f"invalid format: {fmt!r} (expected 'sft', 'dpo', 'grpo', or 'rlvr')"},
                    )
                    return
                verified_only = True
                if "verified_only" in qs:
                    verified_only = _parse_bool((qs.get("verified_only") or ["1"])[0])
                template = (qs.get("template") or [""])[0].strip() or None
                try:
                    limit = max(1, min(int((qs.get("limit") or ["10"])[0]), 50))
                except ValueError:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "limit must be an integer"})
                    return
                include_notes = True
                if "include_notes" in qs:
                    include_notes = _parse_bool((qs.get("include_notes") or ["1"])[0])
                dedupe = True
                if "dedupe" in qs:
                    dedupe = _parse_bool((qs.get("dedupe") or ["1"])[0])
                stratify_dpo = True
                if "stratify_dpo" in qs:
                    stratify_dpo = _parse_bool((qs.get("stratify_dpo") or ["1"])[0])
                if _is_empty():
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "format": fmt,
                            "verified_only": verified_only,
                            "template": template,
                            "dedupe": dedupe,
                            "stratify_dpo": stratify_dpo,
                            "emitted": 0,
                            "records": [],
                            "candidates_scanned": 0,
                            "excluded_nda": 0,
                            "excluded_unverified": 0,
                            "excluded_refuted": 0,
                            "deduped_count": 0,
                            "failure_mode_counts": {},
                            "derived": True,
                            "not_a_solver_result": True,
                        },
                    )
                    return
                try:
                    from ..trajectory_export import TrajectoryExportRefused, preview_trajectories

                    with lock:
                        res = preview_trajectories(
                            store,
                            format=fmt,
                            verified_only=verified_only,
                            template=template,
                            limit=limit,
                            include_notes=include_notes,
                            dedupe=dedupe,
                            stratify_dpo=stratify_dpo,
                        )
                except TrajectoryExportRefused as exc:
                    self._send_json(HTTPStatus.UNPROCESSABLE_ENTITY, {"error": str(exc)})
                    return
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                self._send_json(HTTPStatus.OK, _sanitize_json(res))
                return

            if path == "/api/causal/graph":
                tpl = (qs.get("template") or [""])[0].strip() or None
                sym = (qs.get("symptom") or [""])[0].strip() or None
                try:
                    limit = max(1, min(int((qs.get("limit") or ["20"])[0]), 50))
                except ValueError:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "limit must be an integer"})
                    return
                if _is_empty():
                    demo_edges = [
                        {
                            "symptom_code": "s11_high_freq_shift",
                            "template": tpl or "wilkinson_power_divider",
                            "action_key": "lengthen_arm",
                            "delta_params": {"arm_len_mm": 0.6},
                            "n_validated": 6,
                            "n_refuted": 0,
                            "n_total": 6,
                            "success_rate": 1.0,
                            "wilson_lcb": 0.6097,
                            "median_margin_gain_db": 4.8,
                            "source_asset_ids": ["demo-run-01"],
                            "receipt_ids": ["demo-cr-01"],
                            "edge_sources": ["causal_receipt"],
                        },
                        {
                            "symptom_code": "poor_isolation",
                            "template": tpl or "wilkinson_power_divider",
                            "action_key": "tune_r_iso",
                            "delta_params": {"r_iso_ohm": 10.0},
                            "n_validated": 4,
                            "n_refuted": 1,
                            "n_total": 5,
                            "success_rate": 0.8,
                            "wilson_lcb": 0.3755,
                            "median_margin_gain_db": 3.1,
                            "source_asset_ids": ["demo-run-02"],
                            "receipt_ids": ["demo-cr-02"],
                            "edge_sources": ["outcome_receipt"],
                        },
                        {
                            "symptom_code": "s11_high_freq_shift",
                            "template": tpl or "wilkinson_power_divider",
                            "action_key": "shorten_arm",
                            "delta_params": {"arm_len_mm": -0.5},
                            "n_validated": 1,
                            "n_refuted": 3,
                            "n_total": 4,
                            "success_rate": 0.25,
                            "wilson_lcb": 0.0456,
                            "median_margin_gain_db": -1.8,
                            "source_asset_ids": ["demo-run-03"],
                            "receipt_ids": ["demo-cr-03"],
                            "edge_sources": ["outcome_receipt"],
                        },
                    ]
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "schema": "dkb.causal_graph.v1",
                            "demo": True,
                            "n_edges": len(demo_edges),
                            "n_nda_excluded_assets": 0,
                            "edges": demo_edges[:limit],
                            "derived": True,
                            "not_a_solver_result": True,
                            "is_health_verdict": False,
                        },
                    )
                    return
                from ..causal_graph import build_causal_remediation_graph

                with lock:
                    res = build_causal_remediation_graph(store, template=tpl, symptom=sym)
                res["edges"] = res["edges"][:limit]
                res["demo"] = False
                self._send_json(HTTPStatus.OK, _sanitize_json(res))
                return

            if path == "/api/waveform/coupling-compare":
                try:
                    f0_ghz = float((qs.get("f0_ghz") or ["5.0"])[0])
                    bw_ghz = float((qs.get("bw_ghz") or ["0.5"])[0])
                    order = max(1, min(int((qs.get("order") or ["2"])[0]), 6))
                except ValueError:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid numeric parameter"})
                    return
                from ..rational_fingerprint import (
                    _eval_coupling_s_params,
                    compare_coupling_matrices,
                    extract_coupling_matrix_n2,
                    fit_complex_loewner_vf,
                )

                f0_hz = max(1e6, f0_ghz * 1e9)
                bw_hz = max(1e5, bw_ghz * 1e9)
                freqs_hz = [f0_hz - 2.0 * bw_hz + (4.0 * bw_hz) * i / 64 for i in range(65)]
                m_ref = (
                    [[0.0, 1.0, 0.0, 0.0], [1.0, 0.0, 1.15, 0.0], [0.0, 1.15, 0.0, 1.0], [0.0, 0.0, 1.0, 0.0]]
                    if order == 2
                    else [
                        [0.0, 1.03, 0.0, 0.0, 0.0, 0.0],
                        [1.03, 0.0, 0.85, 0.0, -0.15, 0.0],
                        [0.0, 0.85, 0.0, 0.72, 0.0, 0.0],
                        [0.0, 0.0, 0.72, 0.0, 0.85, 0.0],
                        [0.0, -0.15, 0.0, 0.85, 0.0, 1.03],
                        [0.0, 0.0, 0.0, 0.0, 1.03, 0.0],
                    ]
                )
                eff_order = len(m_ref) - 2
                s11_a, s21_a = zip(
                    *[_eval_coupling_s_params(m_ref, (f0_hz / bw_hz) * (f / f0_hz - f0_hz / f)) for f in freqs_hz],
                    strict=True,
                )
                cm_a = extract_coupling_matrix_n2(freqs_hz, list(s11_a), list(s21_a), f0_hz=f0_hz, bw_hz=bw_hz, order=eff_order)
                vf_a = fit_complex_loewner_vf(freqs_hz, list(s21_a), order=eff_order, num_order=max(0, eff_order - 1))
                m_peer = [list(row) for row in m_ref]
                m_peer[1][2] *= 1.04
                m_peer[2][1] *= 1.04
                s11_b, s21_b = zip(
                    *[_eval_coupling_s_params(m_peer, (f0_hz / bw_hz) * (f / f0_hz - f0_hz / f)) for f in freqs_hz],
                    strict=True,
                )
                cm_b = extract_coupling_matrix_n2(freqs_hz, list(s11_b), list(s21_b), f0_hz=f0_hz, bw_hz=bw_hz, order=eff_order)
                sim = compare_coupling_matrices(cm_a, cm_b)
                payload = {
                    "schema": "dkb.coupling_compare.v1",
                    "demo": True,
                    "derived": True,
                    "not_a_solver_result": True,
                    "is_health_verdict": False,
                    "matrix_a": cm_a,
                    "matrix_b": cm_b,
                    "loewner_vf": vf_a,
                    "comparison": sim,
                }
                self._send_json(HTTPStatus.OK, _sanitize_json(payload))
                return

            if path == "/api/models-doctor":
                duck_avail, duck_ver = _probe_duckdb()
                try:
                    from ..compat import models_doctor

                    payload = models_doctor(config)
                except ImportError:
                    providers: list[str] = []
                    ort_installed = importlib.util.find_spec("onnxruntime") is not None
                    if ort_installed:
                        try:
                            import onnxruntime as _ort

                            providers = list(_ort.get_available_providers())
                        except Exception:
                            providers = []
                    parsers = {
                        mod: {"available": importlib.util.find_spec(mod) is not None, "kind": "python"}
                        for mod in ("pypdf", "pdfplumber", "pypdfium2", "rapidocr_onnxruntime", "docling", "PIL", "duckdb", "watchdog")
                    }
                    parsers["mineru"] = {"available": bool(shutil.which("mineru") or shutil.which("magic-pdf")), "kind": "cli"}
                    parsers["marker_single"] = {"available": bool(shutil.which("marker_single")), "kind": "cli"}
                    payload = {
                        "fallback": True,
                        "onnxruntime": {
                            "installed": ort_installed,
                            "version": None,
                            "available_providers": providers,
                            "configured_provider": "",
                            "resolved_providers": [],
                            "error": None,
                        },
                        "vector_encoder": {"configured": bool(config.models.vector_encoder), "spec": config.models.vector_encoder or ""},
                        "reranker": {"configured": bool(config.models.reranker), "spec": config.models.reranker or ""},
                        "parsers": parsers,
                        "recommended_extras": [],
                        "notes": ["compat.models_doctor module not yet installed; showing runtime probe fallback"],
                    }
                except Exception as exc:
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
                    return
                payload["duckdb_available"] = duck_avail
                payload["duckdb_version"] = duck_ver
                self._send_json(HTTPStatus.OK, payload)
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"unknown endpoint: {path}"})

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path == "/api/waveforms/sketch-search":
                self._handle_sketch_search()
                return
            if parsed.path == "/api/rfpack/inspect":
                self._handle_rfpack_inspect()
                return
            if parsed.path == "/api/causal/scm-counterfactual":
                self._handle_scm_counterfactual()
                return
            if parsed.path != "/api/verify":
                self._send_json(HTTPStatus.NOT_FOUND, {"error": f"unknown endpoint: {parsed.path}"})
                return
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid Content-Length"})
                return
            if length > MAX_POST_BYTES:
                self._send_json(
                    HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                    {"error": f"request body exceeds limit ({MAX_POST_BYTES} bytes)"},
                )
                return
            if length <= 0:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"request body must be 1..{MAX_POST_BYTES} bytes"})
                return
            try:
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"invalid JSON: {exc}"})
                return
            claims = (
                payload
                if isinstance(payload, list)
                else payload.get("citations")
                if isinstance(payload, dict)
                else None
            )
            if not isinstance(claims, list):
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": "expected a JSON list or {'citations': [...]}"},
                )
                return
            if _is_empty():
                self._send_json(HTTPStatus.OK, demo_fallback.demo_verify(claims))
                return
            with lock:
                report = verify_answer_citations(store, claims)
            self._send_json(HTTPStatus.OK, report)

        def _handle_scm_counterfactual(self) -> None:
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid Content-Length"})
                return
            if length > MAX_POST_BYTES:
                self._send_json(
                    HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                    {"error": f"request body exceeds limit ({MAX_POST_BYTES} bytes)"},
                )
                return
            body: dict[str, Any] = {}
            if length > 0:
                try:
                    parsed_body = json.loads(self.rfile.read(length).decode("utf-8"))
                except (UnicodeDecodeError, ValueError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"invalid JSON: {exc}"})
                    return
                if not isinstance(parsed_body, dict):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "expected a JSON object"})
                    return
                body = parsed_body
            do_var = str(body.get("do_var") or "arm_len_mm").strip() or "arm_len_mm"
            target = str(body.get("target") or "margin_db").strip() or "margin_db"
            tpl = str(body.get("template") or "").strip() or None
            raw_val = body.get("do_value")
            do_val: float | None = None
            if raw_val is not None and str(raw_val).strip() != "":
                try:
                    do_val = float(raw_val)
                except (TypeError, ValueError):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "do_value must be a number"})
                    return
            if _is_empty():
                self._send_json(
                    HTTPStatus.OK,
                    demo_fallback.demo_scm_counterfactual(
                        do_var=do_var,
                        do_value=do_val,
                        target=target,
                    ),
                )
                return
            try:
                payload = _scm_counterfactual_payload(
                    store,
                    lock,
                    do_var=do_var,
                    do_value=do_val,
                    target=target,
                    template=tpl,
                )
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            self._send_json(HTTPStatus.OK, _sanitize_json(payload))

        def _handle_sketch_search(self) -> None:
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid Content-Length"})
                return
            if length > MAX_SKETCH_POST_BYTES:
                self._send_json(
                    HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                    {"error": f"sketch request body exceeds limit ({MAX_SKETCH_POST_BYTES} bytes)"},
                )
                return
            if length <= 0:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": f"request body must be 1..{MAX_SKETCH_POST_BYTES} bytes"},
                )
                return
            try:
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"invalid JSON: {exc}"})
                return
            if not isinstance(payload, dict):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "expected JSON object with points or masks"})
                return
            raw_points = payload.get("points")
            raw_masks = payload.get("masks")
            clean_points: list[list[float]] = []
            clean_masks: list[dict[str, float]] = []
            if raw_points is not None:
                if not isinstance(raw_points, list):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "points must be a list of [f_ghz, s11_db] pairs"})
                    return
                if len(raw_points) > 1024:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "too many sketch points (max 1024)"})
                    return
                for pair in raw_points:
                    if not isinstance(pair, (list, tuple)) or len(pair) < 2:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": "each point must be [f_ghz, s11_db]"})
                        return
                    try:
                        fx, sy = float(pair[0]), float(pair[1])
                    except (TypeError, ValueError):
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": "point coordinates must be numeric"})
                        return
                    if not (math.isfinite(fx) and math.isfinite(sy)) or fx < 0:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": "point coordinates must be finite with f_ghz >= 0"})
                        return
                    clean_points.append([fx, sy])
            if raw_masks is not None:
                if not isinstance(raw_masks, list):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "masks must be a list of {f_min, f_max, s11_max}"})
                    return
                if len(raw_masks) > 32:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "too many sketch masks (max 32)"})
                    return
                for m in raw_masks:
                    if not isinstance(m, dict):
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": "each mask must be an object"})
                        return
                    try:
                        f_min = float(m["f_min"])
                        f_max = float(m["f_max"])
                        s11_max = float(m["s11_max"]) if m.get("s11_max") is not None else -10.0
                    except (KeyError, TypeError, ValueError):
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": "mask requires numeric f_min, f_max, and optional s11_max"})
                        return
                    if not (math.isfinite(f_min) and math.isfinite(f_max) and math.isfinite(s11_max)) or f_max < f_min or f_min < 0:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": "mask bounds must be finite with 0 <= f_min <= f_max"})
                        return
                    clean_masks.append({"f_min": f_min, "f_max": f_max, "s11_max": s11_max})
            if not clean_points and not clean_masks:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "provide non-empty points or masks"})
                return
            if _is_empty():
                self._send_json(HTTPStatus.OK, demo_fallback.demo_sketch_search(clean_points, clean_masks))
                return
            limit = 20
            raw_limit = payload.get("limit")
            if raw_limit is not None:
                try:
                    limit = max(1, min(int(raw_limit), 100))
                except (TypeError, ValueError):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "limit must be an integer"})
                    return
            with lock:
                try:
                    if len(clean_points) >= 2:
                        ordered = sorted(clean_points, key=lambda p: p[0])
                        freqs_hz = [p[0] * 1e9 for p in ordered]
                        s11_vals = [p[1] for p in ordered]
                        results = search_by_curve(store, freqs_hz, s11_db=s11_vals, limit=limit)
                    elif clean_masks:
                        first = clean_masks[0]
                        results = search_by_mask(
                            store,
                            f_min_ghz=first["f_min"],
                            f_max_ghz=first["f_max"],
                            s11_max_db=first["s11_max"],
                            limit=limit,
                        )
                    else:
                        f0 = clean_points[0][0]
                        results = search_by_mask(
                            store,
                            f_min_ghz=max(0.0, f0 - 0.1),
                            f_max_ghz=f0 + 0.1,
                            s11_max_db=clean_points[0][1],
                            limit=limit,
                        )
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                if results:
                    aids = list(dict.fromkeys(str(r.get("asset_id") or "") for r in results if r.get("asset_id")))
                    titles: dict[str, str] = {}
                    wf_meta: dict[str, tuple[float | None, float | None]] = {}
                    if aids:
                        marks = ",".join("?" for _ in aids)
                        for row in store.conn.execute(
                            f"SELECT asset_id, title FROM assets WHERE asset_id IN ({marks})",
                            aids,
                        ).fetchall():
                            if row[1] is not None:
                                titles[str(row[0])] = str(row[1])
                        try:
                            for row in store.conn.execute(
                                f"SELECT asset_id, f_res_ghz, s11_min_db "
                                f"FROM waveform_features WHERE asset_id IN ({marks})",
                                aids,
                            ).fetchall():
                                wf_meta[str(row[0])] = (row[1], row[2])
                        except sqlite3.OperationalError:
                            pass
                    enriched: list[dict[str, Any]] = []
                    for raw_item in results:
                        item = dict(raw_item)
                        aid = str(item.get("asset_id") or "")
                        if not item.get("title") and aid in titles:
                            item["title"] = titles[aid]
                        if aid in wf_meta:
                            f_res, s11_min = wf_meta[aid]
                            if item.get("f_res_ghz") is None and f_res is not None:
                                item["f_res_ghz"] = f_res
                            if item.get("s11_min_db") is None and s11_min is not None:
                                item["s11_min_db"] = s11_min
                        if item.get("score") is None and item.get("coverage_ratio") is not None:
                            item["score"] = item["coverage_ratio"]
                        enriched.append(item)
                    results = enriched
            self._send_json(
                HTTPStatus.OK,
                {
                    "results": results,
                    "points_received": len(clean_points),
                    "masks_received": len(clean_masks),
                    "derived": True,
                    "not_a_solver_result": True,
                },
            )

        def _handle_rfpack_inspect(self) -> None:
            import base64

            from ..family_exchange import inspect_rfpack, inspect_rfpack_bytes

            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid Content-Length"})
                return
            if length > MAX_POST_BYTES:
                self._send_json(
                    HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                    {"error": f"rfpack request body exceeds limit ({MAX_POST_BYTES} bytes)"},
                )
                return
            if length <= 0:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": f"request body must be 1..{MAX_POST_BYTES} bytes"},
                )
                return
            raw = self.rfile.read(length)
            ctype = (self.headers.get("Content-Type") or "").lower()
            try:
                if "application/json" in ctype:
                    payload = json.loads(raw.decode("utf-8"))
                    if not isinstance(payload, dict):
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": "expected JSON object"})
                        return
                    if isinstance(payload.get("data_base64"), str):
                        blob = base64.b64decode(payload["data_base64"], validate=True)
                        name = str(payload.get("name") or "bundle.rfpack.zip")
                        report = inspect_rfpack_bytes(blob, source_name=name)
                    elif isinstance(payload.get("path"), str) and payload["path"].strip():
                        report = inspect_rfpack(payload["path"].strip())
                    else:
                        self._send_json(
                            HTTPStatus.BAD_REQUEST,
                            {"error": "expected 'data_base64' or 'path' in JSON body"},
                        )
                        return
                else:
                    report = inspect_rfpack_bytes(raw, source_name="upload.rfpack.zip")
            except FileNotFoundError as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
                return
            except (UnicodeDecodeError, ValueError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            self._send_json(HTTPStatus.OK, _sanitize_json(report))

    server = BoundedConcurrentHTTPServer(
        (host, int(port)),
        Handler,
        max_workers=max_workers,
        telemetry=telemetry,
    )
    orig_close = server.server_close

    def _close_with_pool() -> None:
        server.shutdown_pool(wait=True)
        reader_pool.close_all()
        orig_close()

    server.server_close = _close_with_pool  # type: ignore[method-assign]
    server._kb_rwlock = rwlock  # type: ignore[attr-defined]
    server._kb_reader_pool = reader_pool  # type: ignore[attr-defined]
    server._kb_telemetry = telemetry  # type: ignore[attr-defined]
    return server, main_store


def serve_http(
    home: str | Path | None = None,
    *,
    host: str = "127.0.0.1",
    port: int = 8780,
) -> None:
    """Serve the read-only local web UI until interrupted."""
    if host not in ("127.0.0.1", "localhost", "::1"):
        print(
            "warning: binding to a non-loopback address exposes every indexed file to the network.",
            flush=True,
        )
    server, store = build_app(home, host=host, port=port)
    actual_port = server.server_address[1]
    print(f"design-kb web UI listening on http://{host}:{actual_port}/", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        store.close()
