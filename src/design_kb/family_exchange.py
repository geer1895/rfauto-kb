"""Neutral RFAuto family interchange contracts (v1.0) and hygiene/diagnosis helpers.

Pure standard library at import time: zero hard dependencies on ``rfauto``,
``rfauto-contract``, or ``rfauto-helm``. All derived outputs explicitly carry
``derived=True`` and ``not_a_solver_result=True`` and never fabricate physics
values or solver verdicts.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import math
import statistics
import zipfile
import zlib
from collections import Counter
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .connectors.rfauto_common import redact
from .connectors.rfauto_helm import (
    _RFPACK_RECEIPT_OPTIONAL_KEYS,
    _RFPACK_V2_OPTIONAL_KEYS,
    _parse_rfpack_archive,
    is_safe_rfpack_path,
)
from .contracts import AssetDraft
from .priors import _observation_key
from .store import Store

SCHEMA_VERSION = "1.0"
_MAX_RFPACK_BYTES = 16 * 1024 * 1024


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
    raw = fields.get("target_passband_ghz") or fields.get("band_ghz") or fields.get("freq_range_ghz")
    if isinstance(raw, (list, tuple)) and len(raw) == 2:
        lo, hi = _finite_float(raw[0]), _finite_float(raw[1])
        if lo is not None and hi is not None and lo <= hi:
            return [lo, hi]
    return None


def _extract_passband_and_sweep(fields: Mapping[str, Any]) -> tuple[list[float] | None, list[float] | None]:
    """Return ``(target_passband_ghz, sweep_band_ghz)`` without conflating measured sweep with passband."""
    passband: list[float] | None = None
    for pk in ("target_passband_ghz", "passband_ghz", "band_ghz"):
        raw = fields.get(pk)
        if isinstance(raw, (list, tuple)) and len(raw) == 2:
            lo, hi = _finite_float(raw[0]), _finite_float(raw[1])
            if lo is not None and hi is not None and lo <= hi:
                passband = [lo, hi]
                break
    sweep: list[float] | None = None
    for sk in ("sweep_band_ghz", "freq_range_ghz"):
        raw = fields.get(sk)
        if isinstance(raw, (list, tuple)) and len(raw) == 2:
            lo, hi = _finite_float(raw[0]), _finite_float(raw[1])
            if lo is not None and hi is not None and lo <= hi:
                sweep = [lo, hi]
                break
    if sweep is None:
        f_lo = _finite_float(fields.get("f_min_hz"))
        f_hi = _finite_float(fields.get("f_max_hz"))
        if f_lo is not None and f_hi is not None and f_lo <= f_hi:
            sweep = [round(f_lo * 1e-9, 6), round(f_hi * 1e-9, 6)]
    return passband, sweep


def _extract_observation_identity(
    fields: Mapping[str, Any],
    *,
    asset_id: str,
) -> tuple[str, str, str | None]:
    """Extract ``(observation_id_key, artifact_id, reexport_of)`` per CONTRACT_MATRIX §65.4.

    Never derives ``observation_id`` from a zip filename alone.
    """
    prov_sources = (
        fields,
        fields.get("provenance_chain") if isinstance(fields.get("provenance_chain"), Mapping) else {},
        fields.get("kb_provenance") if isinstance(fields.get("kb_provenance"), Mapping) else {},
    )

    def _pick(key: str) -> str | None:
        for src in prov_sources:
            val = src.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        return None

    artifact_id = _pick("artifact_id") or asset_id
    reexport_of = _pick("reexport_of") or _pick("derived_from")
    obs_key = _observation_key(fields, fallback_id=asset_id)
    return obs_key, artifact_id, reexport_of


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

    from .contract_bridge import is_contract_untrusted_for_prior
    from .nda import nda_asset_ids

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
        if is_contract_untrusted_for_prior(fields):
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

    has_evidence = bool(plugin_counts) and bool(source_asset_ids)
    fallback_default = not has_evidence
    recommended_plugins = (
        [name for name, _cnt in plugin_counts.most_common(8)]
        if has_evidence
        else []
    )
    # Deduplicate anchors while keeping deterministic sorted order.
    dedup_anchors = sorted({round(val, 3) for val in anchors_hz if math.isfinite(val) and val > 0})[:16]

    return {
        "schema_version": SCHEMA_VERSION,
        "derived": True,
        "not_a_solver_result": True,
        "fallback_default": fallback_default,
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
    include_unverified: bool = False,
) -> dict[str, Any]:
    """Build neutral ``spec_targets.json`` v1.0 strictly from recorded assets (read-only safe)."""
    tpl = str(template or "").strip()
    tpl_norm = tpl.lower()
    cap = max(1, min(int(limit), 200))

    s11_vals: list[float] = []
    s21_vals: list[float] = []
    passband_lows: list[float] = []
    passband_highs: list[float] = []
    sweep_lows: list[float] = []
    sweep_highs: list[float] = []
    prior_points: list[dict[str, Any]] = []
    warnings: list[str] = []
    n_artifacts = 0
    obs_groups: dict[str, tuple[tuple[int, int, str], str, Any, Mapping[str, Any], bool | None, str, str | None]] = {}

    from .contract_bridge import is_contract_untrusted_for_prior, is_contract_verified
    from .nda import nda_asset_ids

    nda_blocked = nda_asset_ids(store)
    rows = store.conn.execute(
        "SELECT asset_id, title, fields_json FROM assets WHERE kind IN ('design_run', 'design_point', 'verified_design') ORDER BY created_at DESC"
    )
    for row in rows:
        aid = str(row["asset_id"])
        if aid in nda_blocked:
            continue
        fields = json.loads(row["fields_json"] or "{}")
        if not isinstance(fields, Mapping) or not _matches_template(fields, tpl_norm):
            continue
        if not include_unverified and is_contract_untrusted_for_prior(fields):
            continue
        pv = is_contract_verified(fields)
        n_artifacts += 1
        obs_key, art_id, reexport_of = _extract_observation_identity(fields, asset_id=aid)
        # Prefer original (non-reexport), then physics_verified=True, then deterministic asset_id.
        pref = (0 if reexport_of is None else 1, 0 if pv is True else 1, aid)
        existing = obs_groups.get(obs_key)
        if existing is None or pref < existing[0]:
            obs_groups[obs_key] = (pref, aid, row, fields, pv, art_id, reexport_of)

    for obs_key in sorted(obs_groups):
        _pref, aid, row, fields, pv, art_id, reexport_of = obs_groups[obs_key]
        audit = fields.get("contract_audit") if isinstance(fields.get("contract_audit"), Mapping) else {}
        ev_raw = audit.get("evidence_complete") if "evidence_complete" in audit else fields.get("evidence_complete")
        ev_out: bool | None = ev_raw if isinstance(ev_raw, bool) else None
        if pv is not True and "unverified record included" not in warnings:
            warnings.append("unverified record included")
        s11, s21 = _extract_s11_s21_from_fields(fields)
        if s11 is not None:
            s11_vals.append(s11)
        if s21 is not None:
            s21_vals.append(s21)

        passband, sweep = _extract_passband_and_sweep(fields)
        if passband is not None:
            passband_lows.append(passband[0])
            passband_highs.append(passband[1])
        if sweep is not None:
            sweep_lows.append(sweep[0])
            sweep_highs.append(sweep[1])
        band = passband if passband is not None else sweep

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
                        "observation_id": obs_key,
                        "artifact_id": art_id,
                        "reexport_of": reexport_of,
                        "f_ghz": f_ghz,
                        "bw_frac": bw_frac,
                        "il_db": round(-s21, 4) if s21 is not None else None,
                        "rl_db": round(-s11, 4) if s11 is not None else None,
                        "q_loaded": q_loaded,
                        "physics_verified": pv,
                        "evidence_complete": ev_out,
                        "contract_verified": pv,
                    }
                )

    passband_out: list[float] | None = None
    if passband_lows and passband_highs:
        passband_out = [round(statistics.median(passband_lows), 6), round(statistics.median(passband_highs), 6)]
    sweep_out: list[float] | None = None
    if sweep_lows and sweep_highs:
        sweep_out = [round(statistics.median(sweep_lows), 6), round(statistics.median(sweep_highs), 6)]
    band_out = passband_out if passband_out is not None else sweep_out

    return {
        "schema_version": SCHEMA_VERSION,
        "derived": True,
        "not_a_solver_result": True,
        "template": tpl,
        "band_ghz": band_out,
        "target_passband_ghz": passband_out,
        "sweep_band_ghz": sweep_out,
        "s11_max_db_p50": round(statistics.median(s11_vals), 4) if s11_vals else None,
        "s21_min_db_p50": round(statistics.median(s21_vals), 4) if s21_vals else None,
        "n_artifacts": n_artifacts,
        "n_independent_observations": len(obs_groups),
        "prior_points": prior_points,
        **({"warnings": warnings} if warnings else {}),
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
    out: dict[str, Any] = {
        "n_ports": n_ports,
        "freqs_hz": freqs_hz,
        "s11_db": s11_db if saw_s11 else None,
        "s11_phase_rad": s11_phase_rad if saw_s11 else None,
        "s21_db": s21_db if saw_s21 else None,
        "s_params_complex": aligned_complex,
    }
    if info.port_reference_ohms:
        out["port_reference_ohms"] = [float(v) for v in info.port_reference_ohms]
    if info.reference_text is not None:
        out["reference_impedance_comment"] = info.reference_text
    if parsed.get("comments"):
        out["comments"] = [str(c)[:240] for c in parsed["comments"][:30] if str(c).strip()]
    if parsed.get("port_names"):
        out["port_names"] = {str(k): str(v) for k, v in parsed["port_names"].items() if str(v).strip()}
    return out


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
    raw_ts_bytes: bytes | None = None
    raw_ts_name: str | None = None
    raw_ts_sha: str | None = None
    try:
        with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
            summary, drafts = _parse_rfpack_archive(zf, target.name)
            expected_ts_sha = str(summary.get("touchstone_sha256") or "").strip().lower()
            integrity_status = summary.get("integrity_status")
            if integrity_status == "mismatch":
                raise ValueError(f"touchstone sha256 mismatch in rfpack archive: {target.name}")
            if expected_ts_sha and integrity_status in ("missing", "unreadable"):
                raise ValueError(
                    f"touchstone {integrity_status} in rfpack archive declaring sha256: {target.name}"
                )
            ts_rel = summary.get("touchstone")
            if isinstance(ts_rel, str) and ts_rel:
                try:
                    matched_infos = [
                        info
                        for info in zf.infolist()
                        if not info.is_dir() and is_safe_rfpack_path(info.filename) == ts_rel
                    ]
                    if len(matched_infos) != 1:
                        raise ValueError(
                            f"expected exactly 1 member for {ts_rel!r}, found {len(matched_infos)}"
                        )
                    ts_info = matched_infos[0]
                    if ts_info.file_size <= _MAX_RFPACK_BYTES:
                        raw_ts_bytes = zf.read(ts_info)
                        raw_ts_name = ts_rel
                        raw_ts_sha = hashlib.sha256(raw_ts_bytes).hexdigest()
                        if expected_ts_sha and raw_ts_sha != expected_ts_sha:
                            raise ValueError(
                                f"touchstone sha256 mismatch in rfpack archive: {target.name}"
                            )
                        ts_parsed = _parse_embedded_touchstone_bytes(raw_ts_bytes, ts_rel)
                        if ts_parsed is None:
                            touchstone_parse_error = f"embedded Touchstone {ts_rel!r} could not be parsed as S-parameter data"
                            warnings.append(touchstone_parse_error)
                except ValueError:
                    if expected_ts_sha:
                        raise
                    ts_parsed = None
                except (KeyError, OSError) as exc:
                    if expected_ts_sha:
                        raise ValueError(
                            f"touchstone unreadable for {ts_rel!r}: {type(exc).__name__}: {exc}"
                        ) from exc
                    ts_parsed = None
                    touchstone_parse_error = f"{type(exc).__name__}: {exc}"
                    warnings.append(f"touchstone parse failed for {ts_rel!r}: {touchstone_parse_error}")
    except (zipfile.BadZipFile, OSError, RuntimeError) as exc:
        raise ValueError(f"invalid rfpack zip archive: {exc}") from exc

    # Persist exact Touchstone bytes for lossless re-export (content-addressed on disk + zlib+b64 fallback).
    if drafts and raw_ts_bytes is not None and raw_ts_name is not None and raw_ts_sha is not None:
        df0 = drafts[0].fields
        df0["embedded_touchstone_name"] = raw_ts_name
        df0["embedded_touchstone_sha256"] = raw_ts_sha
        db_p = _on_disk_db_path(store, require_writable=True)
        on_disk_db = db_p is not None
        if on_disk_db:
            assert db_p is not None
            blob_rel = f".rfpack_blobs/{raw_ts_sha[:2]}/{raw_ts_sha}.bin"
            blob_path = db_p.parent / blob_rel
            blob_path.parent.mkdir(parents=True, exist_ok=True)
            if not blob_path.exists():
                blob_path.write_bytes(raw_ts_bytes)
            df0["embedded_touchstone_blob_rel"] = blob_rel
        # Always embed compact zlib+base64 in SQLite for :memory: DBs or small Touchstone payloads (<= 512 KB).
        if (not on_disk_db) or len(raw_ts_bytes) <= 512 * 1024:
            df0["embedded_touchstone_zlib_b64"] = base64.b64encode(
                zlib.compress(raw_ts_bytes, level=6)
            ).decode("ascii")
        if not df0.get("observation_id"):
            df0["observation_id"] = f"obs_sha256_{raw_ts_sha}"
        if not df0.get("artifact_id"):
            df0["artifact_id"] = f"art_rfpack_{sha[:16]}"
        prov_chain = df0.get("provenance_chain")
        if isinstance(prov_chain, dict):
            prov_chain["artifact_id"] = df0["artifact_id"]
            prov_chain["observation_id"] = df0["observation_id"]
            prov_chain["touchstone_sha256"] = raw_ts_sha

    sig: dict[str, Any] | None = None
    feats: dict[str, Any] | None = None
    if ts_parsed is not None:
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
        if drafts:
            df = drafts[0].fields
            df["n_ports"] = ts_parsed["n_ports"]
            df["f_min_hz"] = min(ts_parsed["freqs_hz"])
            df["f_max_hz"] = max(ts_parsed["freqs_hz"])
            if ts_parsed.get("port_reference_ohms") is not None:
                df["port_reference_ohms"] = list(ts_parsed["port_reference_ohms"])
            if ts_parsed.get("reference_impedance_comment") is not None:
                df.setdefault("reference_impedance_comment", ts_parsed["reference_impedance_comment"])
            safe_comments = [
                str(redact(str(cm))).strip()
                for cm in (ts_parsed.get("comments") or [])
                if str(cm).strip()
            ]
            safe_port_names = {
                str(k): str(redact(str(v))).strip()
                for k, v in (ts_parsed.get("port_names") or {}).items()
                if str(v).strip()
            }
            if safe_comments:
                df.setdefault("comments", safe_comments)
            if safe_port_names:
                df.setdefault("port_names", safe_port_names)
            extra_ts_tokens: list[str] = [cm for cm in safe_comments[:12] if cm]
            extra_ts_tokens.extend(pv for pv in safe_port_names.values() if pv)
            if extra_ts_tokens:
                joined_extra = " ".join(extra_ts_tokens)
                if joined_extra not in drafts[0].text:
                    drafts[0] = AssetDraft(
                        kind=drafts[0].kind,
                        title=drafts[0].title,
                        locator=drafts[0].locator,
                        text=f"{drafts[0].text} {joined_extra}".strip(),
                        fields=drafts[0].fields,
                        tags=drafts[0].tags,
                        level=drafts[0].level,
                        method=drafts[0].method,
                        evidence=drafts[0].evidence,
                        parent=drafts[0].parent,
                        asset_id=drafts[0].asset_id,
                    )
            if sig is not None and isinstance(sig.get("meta"), Mapping):
                sm = sig["meta"]
                if ts_parsed.get("port_reference_ohms") is not None:
                    sig["meta"]["port_reference_ohms"] = list(ts_parsed["port_reference_ohms"])
                if df.get("z0_ref_per_port_hz") is not None:
                    sig["meta"]["z0_ref_per_port_hz"] = df["z0_ref_per_port_hz"]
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

    file_key = f"rfpack:{sha[:16]}"
    rel_key = f"{sha[:12]}/{target.name}"
    now = datetime.now(UTC).isoformat()
    store.conn.execute(
        "INSERT OR IGNORE INTO roots (id, name, path, nda, options_json, added_at) VALUES (?, ?, ?, 0, '{}', ?)",
        ("__rfpack__", "__rfpack__", "virtual://rfpack", now),
    )
    existing_row = store.conn.execute(
        "SELECT file_id FROM files WHERE file_id = ?",
        (file_key,),
    ).fetchone()
    if existing_row is None:
        store.conn.execute(
            """
            INSERT INTO files (
                file_id, root_id, rel_path, name, ext, size, mtime_ns, content_sha256,
                container, depth, connector_id, connector_version, level, status, n_assets,
                scanned_at, extracted_at
            ) VALUES (?, '__rfpack__', ?, ?, 'zip', ?, 0, ?, NULL, 0, 'rfauto_helm', '1', 1, 'ok', ?, ?, ?)
            """,
            (file_key, rel_key, target.name, len(raw), sha, len(drafts), now, now),
        )
    else:
        store.conn.execute(
            """
            UPDATE files SET
                rel_path = ?,
                name = ?,
                content_sha256 = ?,
                size = ?,
                n_assets = ?,
                extracted_at = ?
            WHERE file_id = ?
            """,
            (rel_key, target.name, sha, len(raw), len(drafts), now, file_key),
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
        "asset_id": asset_ids[0] if asset_ids else None,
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
        "touchstone_persisted": raw_ts_bytes is not None,
        "touchstone_sha256": raw_ts_sha,
        "waveform_materialized": waveform_materialized,
        "features_materialized": features_materialized,
        "design_facet_populated": design_facet_populated,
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


def _on_disk_db_path(store: Store, *, require_writable: bool = False) -> Path | None:
    """Return the SQLite file path when ``store`` is disk-backed (not ``:memory:``)."""
    db_p = getattr(store, "db_path", None)
    if db_p is None:
        return None
    if require_writable and getattr(store, "readonly", False):
        return None
    path_obj = Path(db_p)
    raw = str(path_obj)
    if raw == ":memory:" or path_obj.name == ":memory:" or raw.startswith("file:"):
        return None
    if not path_obj.parent.is_dir():
        return None
    return path_obj


def _restore_persisted_touchstone(
    store: Store,
    fields: Mapping[str, Any],
) -> tuple[str, bytes, str] | None:
    """Restore persisted Touchstone bytes from SQLite zlib+b64 or content-addressed blob store."""
    expected_sha = str(
        fields.get("embedded_touchstone_sha256")
        or fields.get("actual_touchstone_sha256")
        or fields.get("touchstone_sha256")
        or ""
    ).strip().lower()
    raw_name = str(
        fields.get("embedded_touchstone_name")
        or fields.get("touchstone")
        or "nominal.s2p"
    )
    safe_ts = is_safe_rfpack_path(raw_name) or "nominal.s2p"

    restored: bytes | None = None
    zb64 = fields.get("embedded_touchstone_zlib_b64")
    if isinstance(zb64, str) and zb64:
        try:
            restored = zlib.decompress(base64.b64decode(zb64.encode("ascii")))
        except Exception as exc:
            raise ValueError(f"failed to decode embedded touchstone payload: {exc}") from exc
    if restored is None:
        raw_b64 = fields.get("embedded_touchstone_b64")
        if isinstance(raw_b64, str) and raw_b64:
            try:
                restored = base64.b64decode(raw_b64.encode("ascii"))
            except Exception as exc:
                raise ValueError(f"failed to decode embedded touchstone base64: {exc}") from exc
    if restored is None:
        blob_rel = fields.get("embedded_touchstone_blob_rel")
        db_p = _on_disk_db_path(store, require_writable=False)
        if isinstance(blob_rel, str) and blob_rel and db_p is not None:
            safe_blob = is_safe_rfpack_path(blob_rel)
            if safe_blob is not None:
                root_dir = db_p.parent.resolve()
                cand = (root_dir / safe_blob).resolve()
                if root_dir in cand.parents and cand.is_file():
                    restored = cand.read_bytes()
    if restored is None:
        return None
    actual_sha = hashlib.sha256(restored).hexdigest()
    if expected_sha and actual_sha != expected_sha:
        raise ValueError(
            f"persisted touchstone sha256 mismatch: expected {expected_sha}, got {actual_sha}"
        )
    return safe_ts, restored, actual_sha


def export_rfpack(
    store: Store,
    asset_id: str,
    out_zip: str | Path,
    *,
    kb_provenance: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Export a library asset as a neutral ``.rfpack.zip`` v1.0 bundle."""
    from .nda import nda_asset_ids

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
    else:
        persisted = _restore_persisted_touchstone(store, fields)
        if persisted is not None:
            ts_arcname, ts_bytes, ts_sha = persisted
            payloads[ts_arcname] = ts_bytes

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

    orig_prov = fields.get("provenance_chain") if isinstance(fields.get("provenance_chain"), Mapping) else {}
    obs_id = fields.get("observation_id") or orig_prov.get("observation_id") or (
        f"obs_sha256_{ts_sha}" if ts_sha else None
    )
    prov: dict[str, Any] = {
        "asset_id": asset_id,
        "kind": asset.get("kind"),
        "title": asset.get("title"),
        "template": fields.get("template_family") or fields.get("template"),
        "fidelity_tier": fields.get("fidelity_tier"),
        "design_id": fields.get("design_id") or orig_prov.get("design_id"),
        "geometry_revision": orig_prov.get("geometry_revision"),
        "solve_request_id": orig_prov.get("solve_request_id"),
        "solve_receipt_id": fields.get("solve_receipt_id") or orig_prov.get("solve_receipt_id"),
        "contract_report_id": orig_prov.get("contract_report_id"),
        "observation_id": obs_id,
        "artifact_id": f"art_export_{asset_id[:12]}",
        "touchstone_sha256": ts_sha,
        "derived_from": fields.get("artifact_id") or orig_prov.get("artifact_id"),
        "reexport_of": fields.get("artifact_id") or orig_prov.get("artifact_id"),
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
    if fields.get("measured_mask") is not None:
        manifest["measured_mask"] = fields["measured_mask"]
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


def run_hygiene_audit(
    store: Store,
    *,
    check_physics: bool = False,
    quarantine: bool = False,
    contract_exe: str | Path | None = None,
    limit: int = 200,
    offset: int = 0,
    include_nda: bool = False,
) -> dict[str, Any]:
    """Audit library files, convergence failures, coverage gaps, and optional physics checks."""
    from .nda import nda_asset_ids, nda_file_ids

    nda_blocked = set() if include_nda else nda_asset_ids(store)
    blocked_files = set() if include_nda else nda_file_ids(store)
    raw_limit = int(limit)
    eff_offset = max(0, int(offset))
    total_assets = int(store.conn.execute("SELECT COUNT(*) FROM assets").fetchone()[0]) - len(nda_blocked)
    total_assets = max(0, total_assets)
    if raw_limit <= 0:
        cap = max(total_assets, 1)
    else:
        cap = max(1, min(raw_limit, 200_000))
    missing_or_corrupt: list[dict[str, Any]] = []
    convergence_failures: list[dict[str, Any]] = []
    poison_samples: list[dict[str, Any]] = []
    physics_audit_errors: list[dict[str, Any]] = []
    quarantined_ids: list[str] = []

    def _is_exempt_non_poison(verdict_dict: Mapping[str, Any], status_up: str) -> bool:
        if status_up == "OUT_OF_SCOPE":
            return True
        return status_up == "WARN" and verdict_dict.get("detected_active") is True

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

    asset_rows = store.conn.execute(
        "SELECT asset_id, kind, title, fields_json, tags_json FROM assets "
        "ORDER BY created_at DESC, asset_id ASC LIMIT ? OFFSET ?",
        (cap + len(nda_blocked), eff_offset),
    ).fetchall()
    visible_rows = [r for r in asset_rows if str(r["asset_id"]) not in nda_blocked][:cap]
    assets_scanned = len(visible_rows)
    truncated = (eff_offset + assets_scanned) < total_assets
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
        audit_status = str(audit.get("overall_status") or "").strip().upper()
        if audit.get("physics_verified") is False and not _is_exempt_non_poison(audit, audit_status):
            poison_samples.append(
                {
                    "asset_id": aid,
                    "title": row["title"],
                    "source": "stored_audit",
                    "overall_status": audit_status or None,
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
                fields_a = asset.get("fields") if isinstance(asset.get("fields"), Mapping) else {}
                tier = str(fields_a.get("fidelity_tier") or "").strip().lower()
                if tier == "vna_measurement":
                    origin = "vna_measurement"
                elif tier in ("em_3d", "em_simulation"):
                    origin = "em_simulation"
                else:
                    origin = "auto"
                verdict = audit_touchstone(
                    ts_path,
                    origin=origin,
                    allow_cli_fallback=True,
                    contract_exe=contract_exe,
                )
                verdict_source = str(verdict.get("source") or "")
                if verdict_source.endswith(("_error", "_empty", "_bad_json")):
                    physics_audit_errors.append(
                        {
                            "asset_id": aid,
                            "title": row["title"],
                            "source": verdict_source,
                            "origin": origin,
                            "reason": verdict.get("reason"),
                        }
                    )
                    continue
                verdict_status = str(verdict.get("overall_status") or "").strip().upper()
                if verdict.get("physics_verified") is False and not _is_exempt_non_poison(verdict, verdict_status):
                    poison_samples.append(
                        {
                            "asset_id": aid,
                            "title": row["title"],
                            "source": "rfauto_contract",
                            "origin": origin,
                            "overall_status": verdict_status or None,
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
        "limit_applied": cap,
        "offset": eff_offset,
        "truncated": truncated,
        "missing_or_corrupt": missing_or_corrupt,
        "convergence_failures": convergence_failures,
        "coverage_gaps": coverage_gaps,
        "poison_samples": poison_samples,
        "physics_audit_errors": physics_audit_errors,
        "quarantined_asset_ids": quarantined_ids,
        "source_files_deleted": False,
    }


__all__ = [
    "SCHEMA_VERSION",
    "build_solver_hints",
    "build_spec_targets",
    "export_rfpack",
    "import_rfpack",
    "inspect_rfpack",
    "inspect_rfpack_bytes",
    "run_hygiene_audit",
]
