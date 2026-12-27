"""Neutral RFAuto family interchange contracts (v1.0) and hygiene/diagnosis helpers.

Pure standard library at import time: zero hard dependencies on ``rfauto``,
``rfauto-contract``, or ``rfauto-helm``. All derived outputs explicitly carry
``derived=True`` and ``not_a_solver_result=True`` and never fabricate physics
values or solver verdicts.
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import statistics
import zipfile
from collections import Counter
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .connectors.rfauto_helm import (
    _RFPACK_RECEIPT_OPTIONAL_KEYS,
    _RFPACK_V2_OPTIONAL_KEYS,
    _parse_rfpack_archive,
    is_safe_rfpack_path,
)
from .failure_radar import build_failure_radar
from .store import Store

SCHEMA_VERSION = "1.0"
_MAX_RFPACK_BYTES = 16 * 1024 * 1024
_DEFAULT_HELM_PLUGINS = ("fast_sparse_waveport",)


def _finite_float(value: Any) -> float | None:
    if isinstance(value, (bool, str, bytes)) or value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _norm_template(value: Any) -> str:
    return str(value or "").strip().lower()


def _matches_template(fields: Mapping[str, Any], wanted_norm: str) -> bool:
    if not wanted_norm:
        return True
    for key in ("template_family", "template", "case", "model", "model_type"):
        cand = _norm_template(fields.get(key))
        if cand and (cand == wanted_norm or wanted_norm in cand or cand in wanted_norm):
            return True
    return False


def _extract_s11_s21_from_fields(fields: Mapping[str, Any]) -> tuple[float | None, float | None]:
    outcome = fields.get("outcome") if isinstance(fields.get("outcome"), Mapping) else {}
    metrics = fields.get("metrics_recorded") if isinstance(fields.get("metrics_recorded"), Mapping) else {}
    s11: float | None = None
    s21: float | None = None
    for source in (fields, outcome, metrics):
        for key, raw in source.items():
            low = str(key).lower()
            if s11 is None and ("s11_max_db" in low or "s11_db_max" in low):
                s11 = _finite_float(raw)
            if s21 is None and ("s21_min_db" in low or "s21_db_min" in low):
                s21 = _finite_float(raw)
    return s11, s21


def _extract_band_ghz(fields: Mapping[str, Any]) -> list[float] | None:
    raw = fields.get("band_ghz") or fields.get("freq_range_ghz")
    if isinstance(raw, (list, tuple)) and len(raw) == 2:
        lo, hi = _finite_float(raw[0]), _finite_float(raw[1])
        if lo is not None and hi is not None and lo <= hi:
            return [lo, hi]
    return None


def _extract_anchors_hz(fields: Mapping[str, Any]) -> list[float]:
    out: list[float] = []
    for source in (fields, fields.get("accuracy_certificate")):
        if not isinstance(source, Mapping):
            continue
        for key in ("seed_anchors_hz", "anchor_freqs_hz", "anchors_hz"):
            raw = source.get(key)
            if isinstance(raw, (list, tuple)):
                for item in raw:
                    val = _finite_float(item)
                    if val is not None and val > 0:
                        out.append(val)
    if not out:
        band = _extract_band_ghz(fields)
        if band is not None:
            mid_hz = 0.5 * (band[0] + band[1]) * 1e9
            if mid_hz > 0:
                out.append(mid_hz)
    return out


def build_solver_hints(
    store: Store,
    template: str,
    *,
    limit: int = 10,
) -> dict[str, Any]:
    """Build neutral ``solver_hints.json`` v1.0 strictly from recorded assets (read-only safe)."""
    tpl = str(template or "").strip()
    tpl_norm = tpl.lower()
    cap = max(1, min(int(limit), 100))

    plugin_counts: Counter[str] = Counter()
    anchors_hz: list[float] = []
    source_asset_ids: list[str] = []

    from .causal_graph import nda_asset_ids

    nda_blocked = nda_asset_ids(store)
    rows = store.conn.execute(
        "SELECT asset_id, fields_json FROM assets WHERE kind IN ('design_run', 'design_point', 's_param') ORDER BY created_at DESC"
    )
    for row in rows:
        aid = str(row["asset_id"])
        if aid in nda_blocked:
            continue
        fields = json.loads(row["fields_json"] or "{}")
        if not isinstance(fields, Mapping) or not _matches_template(fields, tpl_norm):
            continue
        audit = fields.get("contract_audit")
        if isinstance(audit, Mapping) and audit.get("physics_verified") is False:
            continue
        plugins_raw = fields.get("active_plugins")
        if plugins_raw is None and isinstance(fields.get("accuracy_certificate"), Mapping):
            plugins_raw = fields["accuracy_certificate"].get("active_plugins")
        if isinstance(plugins_raw, (list, tuple)):
            for p in plugins_raw:
                if isinstance(p, str) and p.strip():
                    plugin_counts[p.strip()] += 1
        found_anchors = _extract_anchors_hz(fields)
        for freq in found_anchors:
            if len(anchors_hz) < 64:
                anchors_hz.append(freq)
        if (plugins_raw or found_anchors) and len(source_asset_ids) < cap:
            source_asset_ids.append(aid)

    recommended_plugins = (
        [name for name, _cnt in plugin_counts.most_common(8)]
        if plugin_counts
        else list(_DEFAULT_HELM_PLUGINS)
    )
    # Deduplicate anchors while keeping deterministic sorted order.
    dedup_anchors = sorted({round(val, 3) for val in anchors_hz if math.isfinite(val) and val > 0})[:16]

    return {
        "schema_version": SCHEMA_VERSION,
        "derived": True,
        "not_a_solver_result": True,
        "template": tpl,
        "recommended_plugins": recommended_plugins,
        "seed_anchors_hz": dedup_anchors,
        "source_asset_ids": source_asset_ids,
    }


def build_spec_targets(
    store: Store,
    template: str,
    *,
    limit: int = 50,
) -> dict[str, Any]:
    """Build neutral ``spec_targets.json`` v1.0 strictly from recorded assets (read-only safe)."""
    tpl = str(template or "").strip()
    tpl_norm = tpl.lower()
    cap = max(1, min(int(limit), 200))

    s11_vals: list[float] = []
    s21_vals: list[float] = []
    band_lows: list[float] = []
    band_highs: list[float] = []
    prior_points: list[dict[str, Any]] = []

    from .causal_graph import nda_asset_ids

    nda_blocked = nda_asset_ids(store)
    rows = store.conn.execute(
        "SELECT asset_id, title, fields_json FROM assets WHERE kind IN ('design_run', 'design_point', 'verified_design') ORDER BY created_at DESC"
    )
    for row in rows:
        if str(row["asset_id"]) in nda_blocked:
            continue
        fields = json.loads(row["fields_json"] or "{}")
        if not isinstance(fields, Mapping) or not _matches_template(fields, tpl_norm):
            continue
        audit = fields.get("contract_audit")
        pv: bool | None = None
        if isinstance(audit, Mapping) and isinstance(audit.get("physics_verified"), bool):
            pv = audit["physics_verified"]
        elif isinstance(fields.get("physics_verified"), bool):
            pv = fields["physics_verified"]
        if pv is False:
            continue

        s11, s21 = _extract_s11_s21_from_fields(fields)
        if s11 is not None:
            s11_vals.append(s11)
        if s21 is not None:
            s21_vals.append(s21)

        band = _extract_band_ghz(fields)
        if band is not None:
            band_lows.append(band[0])
            band_highs.append(band[1])

        if len(prior_points) < cap:
            f_ghz: float | None = None
            bw_frac: float | None = None
            if band is not None:
                f_mid = 0.5 * (band[0] + band[1])
                f_ghz = round(f_mid, 6)
                if f_mid > 0 and band[1] > band[0]:
                    bw_frac = round((band[1] - band[0]) / f_mid, 6)
            else:
                params = fields.get("params")
                if isinstance(params, Mapping):
                    f_ghz = _finite_float(params.get("f0_ghz"))
            q_loaded = _finite_float(fields.get("q_loaded"))
            if f_ghz is not None or s11 is not None or s21 is not None:
                prior_points.append(
                    {
                        "label": str(fields.get("run_id") or row["asset_id"]),
                        "f_ghz": f_ghz,
                        "bw_frac": bw_frac,
                        "il_db": round(-s21, 4) if s21 is not None else None,
                        "rl_db": round(-s11, 4) if s11 is not None else None,
                        "q_loaded": q_loaded,
                        "physics_verified": pv,
                    }
                )

    band_out: list[float] | None = None
    if band_lows and band_highs:
        band_out = [round(statistics.median(band_lows), 6), round(statistics.median(band_highs), 6)]

    return {
        "schema_version": SCHEMA_VERSION,
        "derived": True,
        "not_a_solver_result": True,
        "template": tpl,
        "band_ghz": band_out,
        "s11_max_db_p50": round(statistics.median(s11_vals), 4) if s11_vals else None,
        "s21_min_db_p50": round(statistics.median(s21_vals), 4) if s21_vals else None,
        "prior_points": prior_points,
    }


def inspect_rfpack_bytes(data: bytes, *, source_name: str = "bundle.rfpack.zip") -> dict[str, Any]:
    """Validate and inspect an ``.rfpack.zip`` bundle entirely in memory."""
    if len(data) > _MAX_RFPACK_BYTES:
        raise ValueError(f"rfpack exceeds limit ({_MAX_RFPACK_BYTES} bytes)")
    try:
        with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
            summary, _drafts = _parse_rfpack_archive(zf, source_name)
    except (zipfile.BadZipFile, OSError, RuntimeError) as exc:
        raise ValueError(f"invalid rfpack zip archive: {exc}") from exc
    return {
        "ok": True,
        "source": source_name,
        **summary,
    }


def inspect_rfpack(zip_path: str | Path) -> dict[str, Any]:
    """Validate and inspect an ``.rfpack.zip`` file on disk without extracting it."""
    target = Path(zip_path)
    if not target.is_file():
        raise FileNotFoundError(f"rfpack file not found: {target}")
    size = target.stat().st_size
    if size > _MAX_RFPACK_BYTES:
        raise ValueError(f"rfpack exceeds limit ({_MAX_RFPACK_BYTES} bytes)")
    try:
        with zipfile.ZipFile(target, "r") as zf:
            summary, _drafts = _parse_rfpack_archive(zf, target.name)
    except (zipfile.BadZipFile, OSError, RuntimeError) as exc:
        raise ValueError(f"invalid rfpack zip archive: {exc}") from exc
    return {
        "ok": True,
        "source": target.name,
        **summary,
    }


def _parse_embedded_touchstone_bytes(
    raw_ts: bytes,
    filename: str,
) -> dict[str, Any] | None:
    """Parse embedded Touchstone 1.0/2.0 bytes purely in memory (stdlib only)."""
    from .connectors.sparam_file import _complex, _parse_s_name
    from .readers.touchstone import (
        info_from_parsed,
        iter_points_1x,
        iter_points_2x,
        parse_touchstone_stream,
        ports_from_name,
    )
    from .textutil import decode_touchstone_bytes
    from .waveforms import _pair_to_db_phase

    text = decode_touchstone_bytes(raw_ts)
    hint = ports_from_name(filename)
    parsed = parse_touchstone_stream(text, n_ports_hint=hint)
    info = info_from_parsed(parsed, name=filename)
    option = parsed.get("option") or {}
    parameter = str(option.get("parameter") or info.parameter or "S").upper()
    data_format = str(option.get("format") or info.data_format or "MA").upper()
    if parameter != "S" or data_format not in ("DB", "MA", "RI"):
        return None

    if info.version_2:
        points_iter, meta2 = iter_points_2x(parsed)
        if not meta2.get("assembled") or not meta2.get("n_ports"):
            return None
        n_ports = int(meta2["n_ports"])
    else:
        if info.n_ports is None:
            return None
        points_iter, _ = iter_points_1x(parsed, info)
        n_ports = int(info.n_ports)

    freqs_hz: list[float] = []
    s11_db: list[float] = []
    s11_phase_rad: list[float] = []
    s21_db: list[float] = []
    s_complex: dict[str, list[complex]] = {}
    saw_s11 = False
    saw_s21 = False

    for freq_hz, names, pairs in points_iter:
        if not math.isfinite(freq_hz):
            continue
        freqs_hz.append(float(freq_hz))
        by_ij: dict[tuple[int, int], tuple[float, float]] = {}
        for name, pair in zip(names, pairs, strict=False):
            ij = _parse_s_name(name, n_ports_hint=n_ports)
            if ij is not None:
                by_ij[ij] = pair
                key = f"s{ij[0]}{ij[1]}" if (ij[0] < 10 and ij[1] < 10) else f"s{ij[0]}_{ij[1]}"
                s_complex.setdefault(key, []).append(_complex(pair[0], pair[1], data_format))

        p11 = by_ij.get((1, 1))
        if p11 is not None:
            db11, ph11 = _pair_to_db_phase(p11[0], p11[1], data_format)
            s11_db.append(db11)
            s11_phase_rad.append(ph11)
            saw_s11 = True
        else:
            s11_db.append(math.nan)
            s11_phase_rad.append(math.nan)

        if n_ports >= 2:
            p21 = by_ij.get((2, 1))
            if p21 is not None:
                db21, _ph21 = _pair_to_db_phase(p21[0], p21[1], data_format)
                s21_db.append(db21)
                saw_s21 = True
            else:
                s21_db.append(math.nan)

    if len(freqs_hz) < 2 or not (saw_s11 or saw_s21):
        return None
    # Keep only complex series matching freqs_hz length.
    aligned_complex = {k: v for k, v in s_complex.items() if len(v) == len(freqs_hz)}
    return {
        "n_ports": n_ports,
        "freqs_hz": freqs_hz,
        "s11_db": s11_db if saw_s11 else None,
        "s11_phase_rad": s11_phase_rad if saw_s11 else None,
        "s21_db": s21_db if saw_s21 else None,
        "s_params_complex": aligned_complex,
    }


def import_rfpack(store: Store, zip_path: str | Path) -> dict[str, Any]:
    """Inspect, auto-materialize waveforms/features/facets, and persist an ``.rfpack.zip`` bundle."""
    target = Path(zip_path)
    if not target.is_file():
        raise FileNotFoundError(f"rfpack file not found: {target}")
    raw = target.read_bytes()
    if len(raw) > _MAX_RFPACK_BYTES:
        raise ValueError(f"rfpack exceeds limit ({_MAX_RFPACK_BYTES} bytes)")
    sha = hashlib.sha256(raw).hexdigest()
    ts_parsed: dict[str, Any] | None = None
    touchstone_parse_error: str | None = None
    warnings: list[str] = []
    try:
        with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
            summary, drafts = _parse_rfpack_archive(zf, target.name)
            if summary.get("integrity_status") == "mismatch":
                raise ValueError(f"touchstone sha256 mismatch in rfpack archive: {target.name}")
            ts_rel = summary.get("touchstone")
            if isinstance(ts_rel, str) and ts_rel:
                try:
                    ts_info = zf.getinfo(ts_rel)
                    if ts_info.file_size <= _MAX_RFPACK_BYTES:
                        ts_parsed = _parse_embedded_touchstone_bytes(zf.read(ts_info), ts_rel)
                        if ts_parsed is None:
                            touchstone_parse_error = f"embedded Touchstone {ts_rel!r} could not be parsed as S-parameter data"
                            warnings.append(touchstone_parse_error)
                except (KeyError, ValueError, OSError) as exc:
                    ts_parsed = None
                    touchstone_parse_error = f"{type(exc).__name__}: {exc}"
                    warnings.append(f"touchstone parse failed for {ts_rel!r}: {touchstone_parse_error}")
    except (zipfile.BadZipFile, OSError, RuntimeError) as exc:
        raise ValueError(f"invalid rfpack zip archive: {exc}") from exc

    sig: dict[str, Any] | None = None
    feats: dict[str, Any] | None = None
    rfp: dict[str, Any] | None = None
    if ts_parsed is not None:
        from .rational_fingerprint import extract_rational_fingerprint
        from .waveform_features import extract_waveform_features
        from .waveforms import extract_waveform_signature

        sig = extract_waveform_signature(
            ts_parsed["freqs_hz"],
            s11_db=ts_parsed["s11_db"],
            s21_db=ts_parsed["s21_db"],
            s11_phase_rad=ts_parsed["s11_phase_rad"],
            n_ports=ts_parsed["n_ports"],
        )
        feats = extract_waveform_features(
            ts_parsed["freqs_hz"],
            ts_parsed["s_params_complex"],
            n_ports=ts_parsed["n_ports"],
        )
        s_comp = ts_parsed["s_params_complex"]
        if "s21" in s_comp and len(s_comp["s21"]) >= 5:
            rfp = extract_rational_fingerprint(ts_parsed["freqs_hz"], s_comp["s21"], mode="s21")
        elif "s11" in s_comp and len(s_comp["s11"]) >= 5:
            rfp = extract_rational_fingerprint(ts_parsed["freqs_hz"], s_comp["s11"], mode="s11")
        if rfp is not None and feats is not None:
            feats["rational_fingerprint"] = rfp
        if drafts:
            df = drafts[0].fields
            df["n_ports"] = ts_parsed["n_ports"]
            df["f_min_hz"] = min(ts_parsed["freqs_hz"])
            df["f_max_hz"] = max(ts_parsed["freqs_hz"])
            if sig is not None and isinstance(sig.get("meta"), Mapping):
                sm = sig["meta"]
                if sm.get("s11_min_db") is not None:
                    df.setdefault("s11_min_db", sm["s11_min_db"])
                if sm.get("s21_max_db") is not None:
                    df.setdefault("s21_max_db", sm["s21_max_db"])
                if sm.get("s21_min_db") is not None:
                    df.setdefault("s21_min_db", sm["s21_min_db"])
            if ts_parsed["s11_db"]:
                fin11 = [v for v in ts_parsed["s11_db"] if math.isfinite(v)]
                if fin11:
                    df.setdefault("s11_max_db", round(max(fin11), 4))
            if rfp is not None:
                df["rational_fingerprint"] = rfp

    file_key = f"rfpack:{sha[:16]}"
    now = datetime.now(UTC).isoformat()
    store.conn.execute(
        "INSERT OR IGNORE INTO roots (id, name, path, nda, options_json, added_at) VALUES (?, ?, ?, 0, '{}', ?)",
        ("__rfpack__", "__rfpack__", "virtual://rfpack", now),
    )
    existing_row = store.conn.execute(
        "SELECT file_id FROM files WHERE root_id = '__rfpack__' AND rel_path = ?",
        (target.name,),
    ).fetchone()
    if existing_row is not None and str(existing_row[0]) != file_key:
        store.forget_file(str(existing_row[0]))
    store.conn.execute(
        """
        INSERT INTO files (
            file_id, root_id, rel_path, name, ext, size, mtime_ns, content_sha256,
            container, depth, connector_id, connector_version, level, status, n_assets,
            scanned_at, extracted_at
        ) VALUES (?, '__rfpack__', ?, ?, 'zip', ?, 0, ?, NULL, 0, 'rfauto_helm', '1', 1, 'ok', ?, ?, ?)
        ON CONFLICT(root_id, rel_path) DO UPDATE SET
            content_sha256 = excluded.content_sha256,
            size = excluded.size,
            n_assets = excluded.n_assets,
            extracted_at = excluded.extracted_at
        """,
        (file_key, target.name, target.name, len(raw), sha, len(drafts), now, now),
    )
    asset_ids = store.replace_assets(
        file_key,
        drafts,
        content_sha256=sha,
        connector_id="rfauto_helm",
        connector_version="1",
    )

    waveform_materialized = False
    features_materialized = False
    design_facet_populated = False
    if asset_ids:
        primary_id = asset_ids[0]
        if sig is not None:
            from .waveforms import store_signature

            store_signature(store, primary_id, sig, kind="s_param")
            waveform_materialized = True
        if feats is not None:
            from .waveform_features import upsert_waveform_features

            upsert_waveform_features(store, primary_id, feats)
            if ts_parsed is not None:
                store.conn.execute(
                    "UPDATE waveform_features SET n_ports = ? WHERE asset_id = ?",
                    (int(ts_parsed["n_ports"]), primary_id),
                )
            features_materialized = True
        row_f = store.conn.execute(
            "SELECT 1 FROM design_facets WHERE asset_id = ?",
            (primary_id,),
        ).fetchone()
        design_facet_populated = row_f is not None

    store.commit()
    return {
        "ok": True,
        "source": target.name,
        "bundle_sha256": sha,
        "integrity_status": summary["integrity_status"],
        "asset_ids": asset_ids,
        "present_files": summary["present_files"],
        "v2_keys_present": summary.get("v2_keys_present") or [],
        "optional_file_sha256": summary.get("optional_file_sha256") or {},
        "hb_receipt_present": summary.get("hb_receipt") is not None,
        "load_pull_receipt_present": summary.get("load_pull_receipt") is not None,
        "layout_ports_present": summary.get("layout_ports") is not None,
        "calibration_profile_present": summary.get("calibration_profile") is not None,
        "poynting_audit_present": summary.get("poynting_audit") is not None,
        "template_family": summary["template_family"],
        "waveform_materialized": waveform_materialized,
        "features_materialized": features_materialized,
        "design_facet_populated": design_facet_populated,
        "rational_fingerprint_summary": rfp.get("fingerprint_summary") if isinstance(rfp, Mapping) else None,
        "touchstone_parse_error": touchstone_parse_error,
        "warnings": warnings,
    }


def _resolve_asset_touchstone(store: Store, asset: Mapping[str, Any]) -> Path | None:
    from .waveforms import is_touchstone_ext

    for entry in asset.get("files") or ():
        root_name = entry.get("root")
        rel_path = entry.get("rel_path")
        if not isinstance(root_name, str) or not isinstance(rel_path, str):
            continue
        if not is_touchstone_ext(Path(rel_path).suffix):
            continue
        row = store.conn.execute("SELECT path FROM roots WHERE name = ?", (root_name,)).fetchone()
        if row is None:
            continue
        candidate = (Path(row["path"]) / rel_path).resolve()
        root_dir = Path(row["path"]).resolve()
        if (root_dir in candidate.parents or candidate == root_dir) and candidate.is_file():
            return candidate
    return None


def export_rfpack(
    store: Store,
    asset_id: str,
    out_zip: str | Path,
    *,
    kb_provenance: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Export a library asset as a neutral ``.rfpack.zip`` v1.0 bundle."""
    from .causal_graph import nda_asset_ids

    if asset_id in nda_asset_ids(store):
        raise FileNotFoundError(f"asset not found: {asset_id}")
    asset = store.get_asset(asset_id)
    if asset is None:
        raise FileNotFoundError(f"asset not found: {asset_id}")
    fields = asset.get("fields") if isinstance(asset.get("fields"), Mapping) else {}
    dest = Path(out_zip)
    dest.parent.mkdir(parents=True, exist_ok=True)

    touchstone_path = _resolve_asset_touchstone(store, asset)
    ts_arcname: str | None = None
    ts_sha: str | None = None
    files_map: dict[str, str] = {}
    payloads: dict[str, bytes] = {}

    if touchstone_path is not None:
        safe_ts = is_safe_rfpack_path(touchstone_path.name) or "nominal.s2p"
        ts_bytes = touchstone_path.read_bytes()
        ts_arcname = safe_ts
        ts_sha = hashlib.sha256(ts_bytes).hexdigest()
        payloads[safe_ts] = ts_bytes

    def _attach_json(key: str, arcname: str, obj: Any) -> None:
        if obj is None:
            return
        safe_name = is_safe_rfpack_path(arcname)
        if safe_name is None:
            raise ValueError(f"unsafe rfpack export path: {arcname!r}")
        files_map[key] = safe_name
        payloads[safe_name] = json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False).encode("utf-8")

    _attach_json("accuracy_certificate", "accuracy_certificate.json", fields.get("accuracy_certificate"))
    _attach_json("contract_report", "contract_report.json", fields.get("contract_report") or fields.get("contract_audit"))
    _attach_json("gradients", "gradients.json", fields.get("gradients"))
    _attach_json("contract_mask", "contract_mask.json", fields.get("contract_mask"))
    _attach_json("corner_manifest", "corner_manifest.json", fields.get("corner_manifest"))
    _attach_json("solver_hints", "solver_hints.json", fields.get("solver_hints"))
    _attach_json("mesh_quality", "mesh_quality.json", fields.get("mesh_quality"))
    _attach_json("geometry_spec", "geometry_spec.json", fields.get("geometry_spec"))
    for v2_key in _RFPACK_V2_OPTIONAL_KEYS:
        _attach_json(v2_key, f"{v2_key}.json", fields.get(v2_key))
    for r_key in _RFPACK_RECEIPT_OPTIONAL_KEYS:
        _attach_json(r_key, f"{r_key}.json", fields.get(r_key))

    prov: dict[str, Any] = {
        "asset_id": asset_id,
        "kind": asset.get("kind"),
        "title": asset.get("title"),
        "template": fields.get("template_family") or fields.get("template"),
        "fidelity_tier": fields.get("fidelity_tier"),
        "exported_at": datetime.now(UTC).isoformat(),
    }
    if isinstance(kb_provenance, Mapping):
        prov.update(dict(kb_provenance))
    _attach_json("kb_provenance", "kb_provenance.json", prov)

    manifest: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "bundle_type": "rfauto_rfpack",
        "created_by": "rfauto-kb",
        "created_at": datetime.now(UTC).isoformat(),
        "files": files_map,
    }
    if ts_arcname is not None:
        manifest["touchstone"] = ts_arcname
        manifest["touchstone_sha256"] = ts_sha
    payloads["manifest.json"] = json.dumps(manifest, ensure_ascii=False, indent=2, allow_nan=False).encode("utf-8")

    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for arcname in sorted(payloads):
            zf.writestr(arcname, payloads[arcname])

    return {
        "ok": True,
        "asset_id": asset_id,
        "out_path": str(dest),
        "touchstone": ts_arcname,
        "touchstone_sha256": ts_sha,
        "files": files_map,
        "schema_version": SCHEMA_VERSION,
    }


def diagnose_symptom(
    store: Store,
    *,
    sparam_path: str | Path | None = None,
    symptom: str | None = None,
    root_cause: str | None = None,
    template: str | None = None,
    adjoint_gradients: Mapping[str, Any] | None = None,
    target_features: Mapping[str, float] | None = None,
    limit: int = 10,
) -> dict[str, Any]:
    """Match symptoms via PPR + EM manifold + Causal Remediation Graph (Wilson LCB) + adjoint sign.

    Replaces the legacy ``LIMIT 300`` substring scan with NDA-safe full-table
    indexed retrieval, graph Personalized PageRank expansion, dimensionless
    manifold similarity, exact 95% Wilson LCB causal ranking, and optional
    adjoint-calibrated Jacobian direction alignment. Preserves all legacy keys
    for backward compatibility.
    """
    from .causal_graph import nda_asset_ids, rank_remediations_for_symptom
    from .graph import ppr_expand

    cap = max(1, min(int(limit), 50))
    radar = build_failure_radar(store, max_clusters=cap)
    blocked_ids = nda_asset_ids(store)
    terms: list[str] = []
    for raw in (symptom, root_cause):
        if isinstance(raw, str) and raw.strip():
            terms.extend(t.strip().lower() for t in raw.replace(",", " ").split() if t.strip())

    sparam_cues: dict[str, Any] | None = None
    if sparam_path is not None:
        target = Path(sparam_path)
        if not target.is_file():
            raise FileNotFoundError(f"S-parameter file not found: {target}")
        from .sparam_hygiene import inspect_sparam_file

        hygiene = inspect_sparam_file(target)
        raw_flags = hygiene.get("flags")
        flag_list: list[str] = []
        if isinstance(raw_flags, Mapping):
            flag_list = [str(k) for k, v in raw_flags.items() if v]
        elif isinstance(raw_flags, (list, tuple)):
            flag_list = [str(x) for x in raw_flags if x]
        sparam_cues = {
            "file": target.name,
            "n_ports": hygiene.get("n_ports"),
            "n_points": hygiene.get("n_points"),
            "flags": flag_list,
            "is_health_verdict": False,
        }
        for flag in flag_list:
            if flag.strip():
                terms.append(flag.strip().lower())

    uniq_terms = list(dict.fromkeys(terms))
    tpl_clean = str(template or "").strip()
    tpl_norm = tpl_clean.lower()

    matched_archetypes: list[dict[str, Any]] = []
    for arch in radar.get("archetypes") or ():
        blob = json.dumps(arch, ensure_ascii=False).lower()
        if not uniq_terms or any(term in blob for term in uniq_terms):
            matched_archetypes.append(arch)

    refuted_edges: list[dict[str, Any]] = []
    try:
        edge_rows = store.conn.execute(
            "SELECT src_id, dst_id, rel, weight, source_method FROM asset_edges WHERE rel = 'refuted_by' LIMIT ?",
            (cap * 3,),
        ).fetchall()
        for row in edge_rows:
            if str(row["src_id"]) in blocked_ids or str(row["dst_id"]) in blocked_ids:
                continue
            refuted_edges.append(
                {
                    "src_id": row["src_id"],
                    "dst_id": row["dst_id"],
                    "rel": row["rel"],
                    "weight": row["weight"],
                    "method": row["source_method"],
                }
            )
            if len(refuted_edges) >= cap:
                break
    except Exception:
        refuted_edges = []

    # Full NDA-safe scan (no artificial LIMIT 300 truncation!).
    matching_assets: list[dict[str, Any]] = []
    seed_ids: list[str] = []
    inferred_tpl = tpl_clean
    auto_adjoint: Mapping[str, Any] | None = adjoint_gradients
    rows = store.conn.execute(
        "SELECT asset_id, kind, title, text, fields_json FROM assets ORDER BY created_at DESC"
    )
    for row in rows:
        aid = str(row["asset_id"])
        if aid in blocked_ids:
            continue
        try:
            fields = json.loads(row["fields_json"] or "{}")
        except (ValueError, TypeError):
            continue
        if not isinstance(fields, Mapping):
            continue
        if tpl_norm and not _matches_template(fields, tpl_norm):
            continue
        audit = fields.get("contract_audit") if isinstance(fields.get("contract_audit"), Mapping) else {}
        rc_list = audit.get("root_causes") if isinstance(audit.get("root_causes"), list) else []
        failed_checks = audit.get("failed_checks") if isinstance(audit.get("failed_checks"), list) else []
        cr_raw = fields.get("causal_receipt")
        has_cr = isinstance(cr_raw, (Mapping, list)) and bool(cr_raw)
        if not rc_list and not failed_checks and audit.get("physics_verified") is not False and not has_cr:
            continue
        cr_blob = json.dumps(cr_raw, ensure_ascii=False) if has_cr else ""
        blob = " ".join(
            [str(row["title"]), str(row["text"]), " ".join(map(str, rc_list)), " ".join(map(str, failed_checks)), cr_blob]
        ).lower()
        if not uniq_terms or any(term in blob for term in uniq_terms):
            seed_ids.append(aid)
            if not inferred_tpl:
                cand_tpl = str(fields.get("template_family") or fields.get("template") or "").strip()
                if cand_tpl:
                    inferred_tpl = cand_tpl
            if auto_adjoint is None and isinstance(fields.get("gradients"), Mapping):
                auto_adjoint = fields["gradients"]
            if len(matching_assets) < cap:
                matching_assets.append(
                    {
                        "asset_id": aid,
                        "kind": row["kind"],
                        "title": row["title"],
                        "root_causes": rc_list,
                        "failed_checks": failed_checks,
                    }
                )

    # 1) PPR expansion from matched failure seeds (excluding NDA nodes).
    ppr_scores: dict[str, float] = {}
    if seed_ids:
        try:
            for hit in ppr_expand(store, seed_ids[:32], alpha=0.5, steps=10, top_k=max(20, cap * 4)):
                nid = str(hit.get("id") or hit.get("asset_id") or "")
                if nid and nid not in blocked_ids:
                    ppr_scores[nid] = float(hit.get("score") or 0.0)
        except Exception:
            ppr_scores = {}

    # 2) Optional EM manifold similarity for cross-topology analogs.
    manifold_scores: dict[str, float] = {}
    if target_features:
        try:
            from .em_manifold import search_em_manifold

            mf = search_em_manifold(store, target_features=target_features, top_k=max(20, cap * 3))
            for item in mf.get("analogs") or ():
                aid = str(item.get("asset_id") or "")
                sim = _finite_float(item.get("similarity"))
                if aid and aid not in blocked_ids and sim is not None:
                    manifold_scores[aid] = max(0.0, min(1.0, sim))
        except Exception:
            manifold_scores = {}

    # 3) Optional adjoint-calibrated Jacobian direction alignment.
    calibrated_jac: Mapping[str, Any] | None = None
    if auto_adjoint is not None and inferred_tpl:
        try:
            from .jacobian import build_empirical_jacobian, calibrate_jacobian_with_adjoint

            emp_jac = build_empirical_jacobian(store, inferred_tpl)
            calibrated_jac = calibrate_jacobian_with_adjoint(emp_jac, auto_adjoint)
        except Exception:
            calibrated_jac = None

    # 4) Causal Remediation Graph ranked by exact 95% Wilson LCB + PPR + manifold + adjoint sign.
    recommended_remediations = rank_remediations_for_symptom(
        store,
        symptoms=uniq_terms,
        template=tpl_clean or None,
        ppr_scores=ppr_scores,
        manifold_scores=manifold_scores,
        calibrated_jacobian=calibrated_jac,
        limit=cap,
    )

    return {
        "schema_version": SCHEMA_VERSION,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
        "terms": uniq_terms,
        "template": inferred_tpl or None,
        "sparam_cues": sparam_cues,
        "matched_archetypes": matched_archetypes[:cap],
        "matching_assets": matching_assets,
        "refuted_edges": refuted_edges,
        "recommended_remediations": recommended_remediations,
        "n_ppr_expanded": len(ppr_scores),
        "n_manifold_scored": len(manifold_scores),
        "adjoint_calibrated": calibrated_jac is not None,
        "n_failures_scanned": radar.get("n_failures_scanned", 0),
    }


def run_hygiene_audit(
    store: Store,
    *,
    check_physics: bool = False,
    quarantine: bool = False,
    contract_exe: str | Path | None = None,
    limit: int = 200,
    include_nda: bool = False,
) -> dict[str, Any]:
    """Audit library files, convergence failures, coverage gaps, and optional physics checks."""
    from .causal_graph import nda_asset_ids, nda_file_ids

    nda_blocked = set() if include_nda else nda_asset_ids(store)
    blocked_files = set() if include_nda else nda_file_ids(store)
    cap = max(1, min(int(limit), 1000))
    missing_or_corrupt: list[dict[str, Any]] = []
    convergence_failures: list[dict[str, Any]] = []
    poison_samples: list[dict[str, Any]] = []
    quarantined_ids: list[str] = []

    file_rows = store.conn.execute(
        "SELECT file_id, rel_path, status, error FROM files WHERE status IN ('missing', 'failed') LIMIT ?",
        (cap,),
    ).fetchall()
    for row in file_rows:
        if str(row["file_id"]) in blocked_files:
            continue
        missing_or_corrupt.append(
            {
                "file_id": row["file_id"],
                "rel_path": row["rel_path"],
                "status": row["status"],
                "error": row["error"],
            }
        )

    total_assets = int(store.conn.execute("SELECT COUNT(*) FROM assets").fetchone()[0]) - len(nda_blocked)
    total_assets = max(0, total_assets)
    asset_rows = store.conn.execute(
        "SELECT asset_id, kind, title, fields_json, tags_json FROM assets ORDER BY created_at DESC LIMIT ?",
        (cap + len(nda_blocked),),
    ).fetchall()
    visible_rows = [r for r in asset_rows if str(r["asset_id"]) not in nda_blocked][:cap]
    assets_scanned = len(visible_rows)
    truncated = total_assets > assets_scanned
    templates_seen: Counter[str] = Counter()
    for row in visible_rows:
        aid = str(row["asset_id"])
        fields = json.loads(row["fields_json"] or "{}")
        if not isinstance(fields, Mapping):
            continue
        tpl = str(fields.get("template_family") or fields.get("template") or "").strip()
        if tpl:
            templates_seen[tpl] += 1
        status = str(fields.get("status") or "").lower()
        if status in ("diverged", "crash", "timeout", "error", "failed"):
            convergence_failures.append(
                {
                    "asset_id": aid,
                    "title": row["title"],
                    "status": status,
                    "template": tpl or None,
                }
            )
        audit = fields.get("contract_audit") if isinstance(fields.get("contract_audit"), Mapping) else {}
        if audit.get("physics_verified") is False:
            poison_samples.append(
                {
                    "asset_id": aid,
                    "title": row["title"],
                    "source": "stored_audit",
                    "failed_checks": list(audit.get("failed_checks") or []),
                    "root_causes": list(audit.get("root_causes") or []),
                }
            )

    physics_audit_status = "skipped"
    if check_physics:
        import importlib.util

        from .contract_bridge import _resolve_contract_exe, audit_touchstone

        if importlib.util.find_spec("rfauto_contract") is None and _resolve_contract_exe(contract_exe) is None:
            physics_audit_status = "rfauto_contract_unavailable"
        else:
            physics_audit_status = "ran"
            seen_poison = {item["asset_id"] for item in poison_samples}
            for row in visible_rows:
                aid = str(row["asset_id"])
                if aid in seen_poison or row["kind"] not in ("s_param", "design_run"):
                    continue
                asset = store.get_asset(aid)
                if asset is None:
                    continue
                ts_path = _resolve_asset_touchstone(store, asset)
                if ts_path is None:
                    continue
                verdict = audit_touchstone(ts_path, allow_cli_fallback=True, contract_exe=contract_exe)
                if verdict.get("physics_verified") is False:
                    poison_samples.append(
                        {
                            "asset_id": aid,
                            "title": row["title"],
                            "source": "rfauto_contract",
                            "failed_checks": list(verdict.get("failed_checks") or []),
                            "root_causes": list(verdict.get("root_causes") or []),
                        }
                    )
                    seen_poison.add(aid)

    if quarantine and poison_samples:
        now = datetime.now(UTC).isoformat()
        for sample in poison_samples:
            aid = sample["asset_id"]
            row = store.conn.execute(
                "SELECT fields_json, tags_json FROM assets WHERE asset_id = ?", (aid,)
            ).fetchone()
            if row is None:
                continue
            fields = json.loads(row["fields_json"] or "{}")
            tags = json.loads(row["tags_json"] or "[]")
            if not isinstance(fields, dict):
                fields = {}
            if not isinstance(tags, list):
                tags = []
            fields["quarantine"] = {
                "quarantined": True,
                "reason": sample.get("failed_checks") or sample.get("root_causes") or ["physics_verified_false"],
                "source": sample.get("source"),
                "recorded_at": now,
            }
            if "quarantined" not in tags:
                tags.append("quarantined")
            store.conn.execute(
                "UPDATE assets SET fields_json = ?, tags_json = ? WHERE asset_id = ?",
                (
                    json.dumps(fields, ensure_ascii=False),
                    json.dumps(tags, ensure_ascii=False),
                    aid,
                ),
            )
            quarantined_ids.append(aid)
        store.commit()

    coverage_gaps = [
        {"template": tpl, "count": cnt, "gap": "sparse_samples"}
        for tpl, cnt in sorted(templates_seen.items())
        if cnt < 3
    ]

    return {
        "schema_version": SCHEMA_VERSION,
        "derived": True,
        "not_a_solver_result": True,
        "physics_audit_status": physics_audit_status,
        "assets_scanned": assets_scanned,
        "total_assets": total_assets,
        "truncated": truncated,
        "missing_or_corrupt": missing_or_corrupt,
        "convergence_failures": convergence_failures,
        "coverage_gaps": coverage_gaps,
        "poison_samples": poison_samples,
        "quarantined_asset_ids": quarantined_ids,
        "source_files_deleted": False,
    }


__all__ = [
    "SCHEMA_VERSION",
    "build_solver_hints",
    "build_spec_targets",
    "diagnose_symptom",
    "export_rfpack",
    "import_rfpack",
    "inspect_rfpack",
    "inspect_rfpack_bytes",
    "run_hygiene_audit",
]
