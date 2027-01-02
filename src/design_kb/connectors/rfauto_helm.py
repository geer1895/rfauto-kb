"""First-class connector for ``rfauto-helm`` outputs and portable ``.rfpack.zip`` bundles.

Recognizes three neutral artifacts without importing ``rfauto`` or ``rfauto-helm``:

1. ``run.json`` — ``rfauto-helm`` run manifest (``schema_version == "3.0"`` or
   ``accuracy_certificate`` / ``active_plugins`` / ``max_var_bound_db`` / ``amr_passes``).
2. ``gradients.json`` — exact adjoint sensitivity export (``provenance == "exact_adjoint_helm"``).
3. ``*.rfpack.zip`` — RFAuto Portable Bundle v1 (``manifest.json`` with
   ``bundle_type == "rfauto_rfpack"``). All ZIP entry paths are strictly validated
   to reject traversal (``..``), absolute paths, and Windows drive prefixes.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import zipfile
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from typing import Any

from ..contracts import AssetDraft, ExtractContext, Level
from .rfauto_common import fidelity_tier, load_json, redact

_MAX_JSON_BYTES = 8 * 1024 * 1024
_MAX_MEMBER_BYTES = 64 * 1024 * 1024
_MAX_ZIP_MEMBERS = 256
_HELM_RUN_MARKERS = ("accuracy_certificate", "active_plugins", "max_var_bound_db", "amr_passes")
_RFPACK_V2_OPTIONAL_KEYS = (
    "farfield",
    "budget_context",
    "thermal_drift",
    "calibration_profile",
    "causal_receipt",
)
_RFPACK_RECEIPT_OPTIONAL_KEYS = (
    "hb_receipt",
    "load_pull_receipt",
    "layout_ports",
    "poynting_audit",
)
_STRICT_RECEIPT_KEYS = frozenset(
    {"hb_receipt", "load_pull_receipt", "calibration_profile", "poynting_audit"}
)
_OPTIONAL_RFPACK_FILES = (
    "accuracy_certificate",
    "contract_report",
    "gradients",
    "kb_provenance",
    "contract_mask",
    "corner_manifest",
    "solver_hints",
    "mesh_quality",
    "geometry_spec",
    *_RFPACK_V2_OPTIONAL_KEYS,
    *_RFPACK_RECEIPT_OPTIONAL_KEYS,
)


def is_safe_rfpack_path(raw_name: str) -> str | None:
    """Normalize a ZIP member name to POSIX and reject ``..`` or absolute/drive paths."""
    if not isinstance(raw_name, str) or not raw_name or "\x00" in raw_name:
        return None
    normalized = raw_name.replace("\\", "/")
    if not normalized.strip("/"):
        return None
    if normalized.startswith("/") or (len(normalized) >= 2 and normalized[1] == ":"):
        return None
    pure = PurePosixPath(normalized)
    if pure.is_absolute() or ".." in pure.parts:
        return None
    parts = [part for part in pure.parts if part not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        return None
    return "/".join(parts)


def _is_rfpack_name(path: Path) -> bool:
    return path.name.lower().endswith(".rfpack.zip")


def _finite_float(value: Any) -> float | None:
    if isinstance(value, (bool, str, bytes)) or value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _read_bounded_json(zf: zipfile.ZipFile, info: zipfile.ZipInfo) -> tuple[Any, str | None]:
    if info.file_size > _MAX_JSON_BYTES:
        return None, f"member {info.filename!r} exceeds {_MAX_JSON_BYTES} bytes"
    try:
        raw = zf.read(info)
    except (OSError, ValueError, RuntimeError, zipfile.BadZipFile) as exc:
        return None, f"{type(exc).__name__}: {exc}"
    if len(raw) > _MAX_JSON_BYTES:
        return None, f"member {info.filename!r} exceeds {_MAX_JSON_BYTES} bytes"
    try:
        from ..textutil import decode_text_bytes

        return json.loads(decode_text_bytes(raw)), None
    except (UnicodeDecodeError, ValueError) as exc:
        return None, f"{type(exc).__name__}: {exc}"


def _sha256_zip_member(zf: zipfile.ZipFile, info: zipfile.ZipInfo) -> str | None:
    if info.file_size > _MAX_MEMBER_BYTES:
        return None
    digest = hashlib.sha256()
    read_total = 0
    with zf.open(info, "r") as stream:
        while True:
            chunk = stream.read(1 << 20)
            if not chunk:
                break
            read_total += len(chunk)
            if read_total > _MAX_MEMBER_BYTES:
                return None
            digest.update(chunk)
    return digest.hexdigest()


def _extract_seed_anchors(payload: Mapping[str, Any]) -> list[float]:
    anchors: list[float] = []
    for source in (payload, payload.get("accuracy_certificate")):
        if not isinstance(source, Mapping):
            continue
        for key in ("seed_anchors_hz", "anchor_freqs_hz", "anchors_hz"):
            raw = source.get(key)
            if isinstance(raw, (list, tuple)):
                for item in raw:
                    val = _finite_float(item)
                    if val is not None and val > 0:
                        anchors.append(val)
    return sorted(set(anchors))


_SPEC_BAND_RANGE_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(?:[-–~]+|\.{2,}|\bto\b)\s*(\d+(?:\.\d+)?)\s*(ghz|mhz|khz|hz)?",
    re.I,
)
_SPEC_FREQ_TOKEN_RE = re.compile(r"^\s*(\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)\s*(ghz|mhz|khz|hz)?\s*$", re.I)


def _scale_freq_to_ghz(val: float, unit: str | None) -> float:
    u = (unit or "ghz").strip().lower()
    if u == "mhz":
        return val / 1e3
    if u == "khz":
        return val / 1e6
    if u == "hz":
        return val / 1e9
    return val


def _parse_spec_freq_ghz(val: Any, *, default_hz: bool) -> float | None:
    if isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        fv = _finite_float(val)
        if fv is None or fv < 0.0:
            return None
        return fv / 1e9 if default_hz else fv
    if isinstance(val, str):
        m = _SPEC_FREQ_TOKEN_RE.match(val)
        if not m:
            return None
        fv = _finite_float(float(m.group(1)))
        if fv is None or fv < 0.0:
            return None
        unit = m.group(2)
        if unit:
            return _scale_freq_to_ghz(fv, unit)
        return fv / 1e9 if default_hz else fv
    return None


def _parse_spec_band_pair(raw: Any, *, default_hz: bool) -> tuple[float, float] | None:
    if not isinstance(raw, (list, tuple)) or len(raw) != 2:
        return None
    lo = _parse_spec_freq_ghz(raw[0], default_hz=default_hz)
    hi = _parse_spec_freq_ghz(raw[1], default_hz=default_hz)
    if lo is None or hi is None or hi < lo:
        return None
    return (lo, hi)


def _parse_spec_band_str(raw: Any) -> tuple[float, float] | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    m = _SPEC_BAND_RANGE_RE.search(raw)
    if not m:
        return None
    lo = _finite_float(float(m.group(1)))
    hi = _finite_float(float(m.group(2)))
    if lo is None or hi is None or lo < 0.0 or hi < lo:
        return None
    unit = m.group(3)
    return (_scale_freq_to_ghz(lo, unit), _scale_freq_to_ghz(hi, unit))


def _extract_explicit_rfpack_spec_band(
    manifest: Mapping[str, Any],
    contract_rep: Any,
    cert: Any,
    kb_prov: Any,
    geom_spec: Any,
) -> tuple[str | None, list[float] | None]:
    """Extract an explicitly declared spec passband from rfpack metadata (never from sweep span)."""
    sources: list[Mapping[str, Any]] = [manifest]
    if isinstance(contract_rep, Mapping):
        sources.append(contract_rep)
        meta = contract_rep.get("metadata")
        if isinstance(meta, Mapping):
            sources.append(meta)
    for extra in (kb_prov, cert, geom_spec):
        if isinstance(extra, Mapping):
            sources.append(extra)

    for src in sources:
        for key in ("spec_band_ghz", "passband_ghz", "target_band_ghz"):
            parsed = _parse_spec_band_pair(src.get(key), default_hz=False)
            if parsed is not None:
                lo, hi = round(parsed[0], 6), round(parsed[1], 6)
                return (f"{lo:g}-{hi:g} GHz", [lo, hi])
        for key in ("spec_band_hz", "passband_hz", "target_band_hz"):
            parsed = _parse_spec_band_pair(src.get(key), default_hz=True)
            if parsed is not None:
                lo, hi = round(parsed[0], 6), round(parsed[1], 6)
                return (f"{lo:g}-{hi:g} GHz", [lo, hi])
        band_val = src.get("band")
        if isinstance(band_val, str):
            parsed = _parse_spec_band_str(band_val)
            if parsed is not None:
                lo, hi = round(parsed[0], 6), round(parsed[1], 6)
                return (f"{lo:g}-{hi:g} GHz", [lo, hi])
        elif isinstance(band_val, (list, tuple)):
            parsed = _parse_spec_band_pair(band_val, default_hz=False)
            if parsed is not None:
                lo, hi = round(parsed[0], 6), round(parsed[1], 6)
                return (f"{lo:g}-{hi:g} GHz", [lo, hi])

    # Fall back to explicit spec-rule bands inside contract_report.results[]
    if isinstance(contract_rep, Mapping) and isinstance(contract_rep.get("results"), list):
        rule_spans: list[tuple[float, float]] = []
        for item in contract_rep["results"]:
            if not isinstance(item, Mapping):
                continue
            cat = str(item.get("category") or "").strip().lower()
            rid = str(item.get("rule_id") or item.get("rule") or "").strip().lower()
            if cat != "spec" and not rid.startswith("spec."):
                continue
            containers: list[Mapping[str, Any]] = [item]
            det = item.get("details")
            if isinstance(det, Mapping):
                containers.append(det)
            found_span: tuple[float, float] | None = None
            for box in containers:
                for key in ("band_ghz", "spec_band_ghz", "passband_ghz"):
                    found_span = _parse_spec_band_pair(box.get(key), default_hz=False)
                    if found_span is not None:
                        break
                if found_span is not None:
                    break
                for key in ("band_hz", "freq_range_hz", "spec_band_hz", "passband_hz"):
                    found_span = _parse_spec_band_pair(box.get(key), default_hz=True)
                    if found_span is not None:
                        break
                if found_span is not None:
                    break
                raw_band = box.get("band")
                if isinstance(raw_band, str):
                    found_span = _parse_spec_band_str(raw_band)
                elif isinstance(raw_band, (list, tuple)):
                    # Treat numeric values >= 1e6 as Hz (rfauto-contract SpecRuleConfig convention).
                    if len(raw_band) == 2 and all(
                        isinstance(x, (int, float)) and not isinstance(x, bool) for x in raw_band
                    ):
                        is_hz = max(float(raw_band[0]), float(raw_band[1])) >= 1e6
                        found_span = _parse_spec_band_pair(raw_band, default_hz=is_hz)
                    else:
                        found_span = _parse_spec_band_pair(raw_band, default_hz=False)
                if found_span is not None:
                    break
                f_lo = _parse_spec_freq_ghz(box.get("f_low_hz"), default_hz=True)
                f_hi = _parse_spec_freq_ghz(box.get("f_high_hz"), default_hz=True)
                if f_lo is not None and f_hi is not None and f_hi >= f_lo:
                    found_span = (f_lo, f_hi)
                    break
                f_lo = _parse_spec_freq_ghz(box.get("f_low"), default_hz=False)
                f_hi = _parse_spec_freq_ghz(box.get("f_high"), default_hz=False)
                if f_lo is not None and f_hi is not None and f_hi >= f_lo:
                    found_span = (f_lo, f_hi)
                    break
            if found_span is not None:
                rule_spans.append(found_span)
        if rule_spans:
            lo = round(min(s[0] for s in rule_spans), 6)
            hi = round(max(s[1] for s in rule_spans), 6)
            return (f"{lo:g}-{hi:g} GHz", [lo, hi])

    return (None, None)


def _band_ghz_from_freqs(freqs_hz: Any) -> list[float] | None:
    if not isinstance(freqs_hz, (list, tuple)):
        return None
    vals = [f for item in freqs_hz if (f := _finite_float(item)) is not None and f > 0]
    if not vals:
        return None
    return [round(min(vals) / 1e9, 6), round(max(vals) / 1e9, 6)]


def _extract_ranking(params_block: Any) -> list[dict[str, Any]]:
    if not isinstance(params_block, Mapping):
        return []
    ranked: list[dict[str, Any]] = []
    for name, entry in params_block.items():
        if not isinstance(entry, Mapping):
            continue
        max_ds = _finite_float(entry.get("max_abs_dS"))
        mean_s21 = _finite_float(entry.get("mean_abs_dS21"))
        mean_s11 = _finite_float(entry.get("mean_abs_dS11"))
        ranked.append(
            {
                "param": str(name),
                "max_abs_dS": max_ds,
                "mean_abs_dS21": mean_s21,
                "mean_abs_dS11": mean_s11,
            }
        )
    ranked.sort(key=lambda item: (-(item["max_abs_dS"] if item["max_abs_dS"] is not None else -1.0), item["param"]))
    return ranked


def _is_metric_deriv_key(key: str) -> bool:
    low = key.lower()
    return (low.startswith("d_") or low.startswith("d")) and low.endswith("_dp")


def _extract_hb_adjoint_ranking(grad_block: Any) -> list[dict[str, Any]]:
    if not isinstance(grad_block, Mapping):
        return []
    ranked: list[dict[str, Any]] = []
    metric_entries = [
        (str(k), v)
        for k, v in grad_block.items()
        if isinstance(v, Mapping) and _is_metric_deriv_key(str(k))
    ]
    if metric_entries:
        # Canonical CONTRACT_MATRIX.md §34.1 shape: {d_<metric>_dp: {param: float}}.
        by_param: dict[str, dict[str, float]] = {}
        for metric_name, param_map in metric_entries:
            for p_name, p_val in param_map.items():
                fv = _finite_float(p_val)
                if fv is not None:
                    by_param.setdefault(str(p_name), {})[metric_name] = fv
        for p_name, sensitivities in by_param.items():
            max_abs = max(abs(v) for v in sensitivities.values())
            ranked.append(
                {
                    "param": p_name,
                    "max_abs_grad": max_abs,
                    **sensitivities,
                }
            )
        ranked.sort(key=lambda item: (-float(item["max_abs_grad"]), item["param"]))
        return ranked

    for name, entry in grad_block.items():
        if isinstance(entry, Mapping):
            sensitivities = {}
            max_abs = -1.0
            for k, v in entry.items():
                fv = _finite_float(v)
                if fv is not None:
                    sensitivities[str(k)] = fv
                    if abs(fv) > max_abs:
                        max_abs = abs(fv)
            if not sensitivities:
                continue
            ranked.append(
                {
                    "param": str(name),
                    "max_abs_grad": max_abs,
                    **sensitivities,
                }
            )
        else:
            fv = _finite_float(entry)
            if fv is not None:
                ranked.append(
                    {
                        "param": str(name),
                        "grad": fv,
                        "max_abs_grad": abs(fv),
                    }
                )
    ranked.sort(key=lambda item: (-float(item["max_abs_grad"]), item["param"]))
    return ranked


def _build_hb_adjoint_gradients_draft(
    hb_receipt: Mapping[str, Any],
    *,
    template: str,
    tier: str,
    title: str,
    locator: str,
    source_name: str,
) -> AssetDraft | None:
    grad_block = hb_receipt.get("layout_adjoint_gradients")
    ranking = _extract_hb_adjoint_ranking(grad_block)
    if not ranking:
        return None
    f0_ghz = _finite_float(hb_receipt.get("f0_ghz"))
    if f0_ghz is None:
        fund_hz = _finite_float(hb_receipt.get("fund_freq_hz") or hb_receipt.get("f0_hz"))
        if fund_hz is not None and fund_hz > 0:
            f0_ghz = round(fund_hz / 1e9, 6)
    top_names = [item["param"] for item in ranking[:10]]
    fields: dict[str, Any] = {
        "template_family": template or None,
        "schema_version": str(hb_receipt.get("schema_version") or "1.0"),
        "provenance": "hb_layout_adjoint_helm",
        "derived": False,
        "not_a_solver_result": False,
        "f0_ghz": f0_ghz,
        "params": redact(dict(grad_block)) if isinstance(grad_block, Mapping) else {},
        "ranking": ranking,
        "fidelity_tier": tier,
        "real_solver": tier != "fake",
    }
    text = " ".join(
        part
        for part in (
            title,
            template,
            "hb_receipt",
            "layout_adjoint_gradients",
            "hb_layout_adjoint_helm",
            *top_names,
        )
        if part
    )
    return AssetDraft(
        kind="sensitivity_ranking",
        title=title,
        locator=locator,
        text=text,
        fields=fields,
        tags=["rfauto", "rfauto_helm", "hb_receipt", "layout_adjoint_gradients", "sensitivity_ranking"],
        level=Level.PARSED,
        evidence={"file": source_name},
    )


_COST_BLOCKING_REASONS = frozenset({
    "malformed_results",
    "malformed_credibility_states",
    "invalid_exit_code",
    "hard_violation",
    "result_error",
    "passivity_failed",
    "reciprocity_failed",
    "forensics_failed",
    "physical_bound_failed",
    "forensics_not_clean",
    "overall_out_of_scope",
    "core_forensics_out_of_scope",
    "incomplete_forensics_evidence",
    "incomplete_evidence_blocks_signoff",
    "partial_measured_mask",
    "missing_evidence",
    "missing_physics_verified",
})


def _extract_explicit_rfpack_cost(
    fields: Mapping[str, Any],
    manifest: Mapping[str, Any],
    cert: Mapping[str, Any] | None,
    kb_prov: Mapping[str, Any] | None,
) -> float | None:
    """Return the first finite explicit scalar ``cost`` (preserving ``0.0``), else None."""
    sources: list[Mapping[str, Any]] = [fields, manifest]
    if isinstance(cert, Mapping):
        sources.append(cert)
    if isinstance(kb_prov, Mapping):
        sources.append(kb_prov)
    for src in sources:
        num = _finite_float(src.get("cost"))
        if num is not None:
            return 0.0 if num == 0.0 else float(num)
    for src in sources:
        m_blk = src.get("metrics")
        if isinstance(m_blk, Mapping):
            num = _finite_float(m_blk.get("cost"))
            if num is not None:
                return 0.0 if num == 0.0 else float(num)
    return None


def _derive_cost_from_contract_specs(contract_rep: Mapping[str, Any]) -> float | None:
    """Derive deterministic scalar cost ``-worst_margin`` from verified spec assertions.

    Returns ``None`` (fail-closed) when no spec results exist, any spec is
    ``OUT_OF_SCOPE`` or ``ERROR``, or any spec lacks a finite numeric margin.
    """
    raw_results = contract_rep.get("results")
    if not isinstance(raw_results, (list, tuple)) or not raw_results:
        return None
    margins: list[float] = []
    for item in raw_results:
        if not isinstance(item, Mapping):
            return None
        cat = str(item.get("category") or "").strip().lower()
        tier = str(item.get("tier") or "").strip().upper()
        rid = str(item.get("rule_id") or item.get("check_id") or "").strip().lower()
        if not (cat == "spec" or tier == "SPEC_ASSERTION" or rid.startswith("spec.")):
            continue
        status_up = str(item.get("status") or "").strip().upper()
        if status_up not in ("PASS", "FAIL", "WARN"):
            return None
        raw_m = item.get("margin") if "margin" in item else item.get("margin_db")
        mv = _finite_float(raw_m)
        if mv is None:
            return None
        if status_up == "FAIL" and mv >= 0.0:
            return None
        if status_up == "PASS" and mv < 0.0:
            return None
        margins.append(mv)
    if not margins:
        return None
    return min(margins)


def _promote_rfpack_metrics(
    extracted_files: Mapping[str, Any],
    fields: dict[str, Any],
    text_parts: list[str],
) -> None:
    """Promote scalar metrics and ``f0_ghz`` from receipts into ``fields['metrics']`` and FTS text."""
    metrics: dict[str, Any] = (
        dict(fields["metrics"]) if isinstance(fields.get("metrics"), Mapping) else {}
    )
    promoted_keys = ("hb_receipt", "load_pull_receipt", "farfield", "thermal_drift")
    f0_candidates: list[float] = []
    skip_keys = frozenset({"schema_version", "layout_adjoint_gradients", "harmonics", "spectrum", "schema"})

    def _absorb(section: str, payload: Mapping[str, Any]) -> None:
        text_parts.append(section)
        for key, val in payload.items():
            key_s = str(key)
            if key_s in skip_keys:
                continue
            key_low = key_s.lower()
            if isinstance(val, bool):
                metrics.setdefault(key_s, val)
                continue
            fv = _finite_float(val)
            if fv is not None:
                metrics.setdefault(key_s, fv)
                if key_low in ("f0_ghz", "freq_ghz", "f0_nominal_ghz", "center_ghz") and fv > 0:
                    f0_candidates.append(fv)
                elif key_low in ("f0_hz", "fund_freq_hz", "freq_hz") and fv > 0:
                    f0_candidates.append(round(fv / 1e9, 6))
                if len(text_parts) < 96:
                    text_parts.append(f"{key_s} {fv:g}")
            elif isinstance(val, Mapping) and section == "hb_receipt" and key_low == "metrics":
                for sk, sv in val.items():
                    sk_s = str(sk)
                    sk_low = sk_s.lower()
                    if isinstance(sv, bool):
                        metrics.setdefault(sk_s, sv)
                        continue
                    sfv = _finite_float(sv)
                    if sfv is not None:
                        metrics.setdefault(sk_s, sfv)
                        if sk_low in ("f0_ghz", "freq_ghz", "f0_nominal_ghz", "center_ghz") and sfv > 0:
                            f0_candidates.append(sfv)
                        elif sk_low in ("f0_hz", "fund_freq_hz", "freq_hz") and sfv > 0:
                            f0_candidates.append(round(sfv / 1e9, 6))
                        if len(text_parts) < 96:
                            text_parts.append(f"{sk_s} {sfv:g}")
            elif isinstance(val, Mapping) and section == "load_pull_receipt" and key_low in (
                "opt_pae", "opt_pout", "best_pae", "best_pout", "optimal_load", "thermal_summary",
            ):
                for sk, sv in val.items():
                    sfv = _finite_float(sv)
                    if sfv is not None:
                        flat_k = f"{key_s}_{sk}"
                        metrics.setdefault(flat_k, sfv)
                        if len(text_parts) < 96:
                            text_parts.append(f"{flat_k} {sfv:g}")

    for sec in promoted_keys:
        payload = extracted_files.get(sec)
        if isinstance(payload, Mapping):
            _absorb(sec, payload)

    lp = extracted_files.get("layout_ports")
    if isinstance(lp, Mapping):
        text_parts.append("layout_ports")
        ports_raw = lp.get("ports")
        if isinstance(ports_raw, (list, tuple)):
            fields.setdefault("n_ports", len(ports_raw))
            for p_item in ports_raw[:16]:
                if isinstance(p_item, Mapping) and p_item.get("name"):
                    text_parts.append(str(p_item["name"]))
                elif isinstance(p_item, str) and p_item.strip():
                    text_parts.append(p_item.strip())
        elif lp.get("n_ports") is not None:
            n_p = _finite_float(lp.get("n_ports"))
            if n_p is not None and n_p > 0:
                fields.setdefault("n_ports", int(n_p))

    if metrics:
        fields["metrics"] = metrics
    if fields.get("f0_ghz") is None and f0_candidates:
        fields["f0_ghz"] = f0_candidates[0]


def _is_helm_run_json(data: Any) -> bool:
    if not isinstance(data, Mapping):
        return False
    schema = str(data.get("schema_version") or "").strip()
    if schema == "3.0":
        return True
    return any(key in data for key in _HELM_RUN_MARKERS)


def _is_helm_gradients_json(data: Any) -> bool:
    return isinstance(data, Mapping) and str(data.get("provenance") or "").strip() == "exact_adjoint_helm"


def _build_run_draft(
    data: Mapping[str, Any],
    *,
    title: str,
    locator: str,
    source_name: str,
) -> AssetDraft:
    cert = data.get("accuracy_certificate") if isinstance(data.get("accuracy_certificate"), Mapping) else None
    template = str(
        data.get("case")
        or data.get("template_family")
        or data.get("template")
        or data.get("model")
        or (cert.get("case") if cert else "")
        or ""
    ).strip()
    plugins_raw = data.get("active_plugins")
    if plugins_raw is None and cert is not None:
        plugins_raw = cert.get("active_plugins")
    active_plugins = [str(p) for p in plugins_raw if isinstance(p, str) and p.strip()] if isinstance(plugins_raw, (list, tuple)) else []
    backend = str(data.get("backend") or (cert.get("backend") if cert else "") or "").strip() or None
    max_var_bound_db = _finite_float(
        data.get("max_var_bound_db") if data.get("max_var_bound_db") is not None else (cert.get("max_var_bound_db") if cert else None)
    )
    amr_passes = data.get("amr_passes")
    if amr_passes is None and cert is not None:
        amr_passes = cert.get("amr_passes")
    seed_anchors = _extract_seed_anchors(data)
    band_ghz = data.get("band_ghz") or _band_ghz_from_freqs(data.get("freqs_hz"))
    adapter = str(data.get("adapter") or data.get("engine") or "rfauto-helm")
    tier = fidelity_tier(adapter)
    if tier == "unknown":
        tier = "helm"
    run_id = str(data.get("run_id") or data.get("ir_hash") or source_name)
    fields: dict[str, Any] = {
        "run_id": run_id,
        "run_shape": "rfauto_helm_run",
        "template_family": template or None,
        "channel": adapter,
        "fidelity_tier": tier,
        "real_solver": tier != "fake",
        "schema_version": str(data.get("schema_version") or (cert.get("schema_version") if cert else "") or ""),
        "backend": backend,
        "active_plugins": active_plugins,
        "max_var_bound_db": max_var_bound_db,
        "amr_passes": redact(amr_passes) if amr_passes is not None else None,
        "accuracy_certificate": redact(dict(cert)) if cert is not None else None,
        "seed_anchors_hz": seed_anchors,
        "band_ghz": redact(band_ghz) if band_ghz is not None else None,
        "params": redact(data.get("params")) if isinstance(data.get("params"), Mapping) else None,
        "outcome": redact(data.get("metrics")) if isinstance(data.get("metrics"), Mapping) else None,
        "cost": _finite_float(data.get("cost")),
        "status": str(data.get("status") or "done"),
        "verdict": str(data.get("verdict") or "not_recorded"),
    }
    text_parts = [title, template, backend or "", "rfauto-helm", *active_plugins]
    if max_var_bound_db is not None:
        text_parts.append(f"max_var_bound_db {max_var_bound_db:g}")
    if seed_anchors:
        text_parts.append("anchors " + " ".join(f"{a:g}" for a in seed_anchors[:10]))
    return AssetDraft(
        kind="design_run",
        title=title,
        locator=locator,
        text=" ".join(part for part in text_parts if part),
        fields=fields,
        tags=["rfauto", "rfauto_helm", tier, "run_json", *([template] if template else [])],
        level=Level.PARSED,
        evidence={"file": source_name},
    )


def _build_gradients_draft(
    data: Mapping[str, Any],
    *,
    title: str,
    locator: str,
    source_name: str,
) -> AssetDraft:
    template = str(
        data.get("case") or data.get("template_family") or data.get("template") or ""
    ).strip()
    ranking = _extract_ranking(data.get("params"))
    freqs_hz = [
        val for item in (data.get("freqs_hz") or ()) if (val := _finite_float(item)) is not None
    ]
    top_names = [item["param"] for item in ranking[:10]]
    fields: dict[str, Any] = {
        "template_family": template or None,
        "schema_version": str(data.get("schema_version") or "1.0"),
        "provenance": "exact_adjoint_helm",
        "derived": False,
        "not_a_solver_result": False,
        "mode": str(data.get("mode") or ""),
        "freqs_hz": freqs_hz,
        "params": redact(dict(data.get("params") or {})) if isinstance(data.get("params"), Mapping) else {},
        "ranking": ranking,
        "fidelity_tier": "helm",
        "real_solver": True,
    }
    text = " ".join(
        part
        for part in (
            title,
            template,
            "exact_adjoint_helm",
            str(data.get("mode") or ""),
            *top_names,
        )
        if part
    )
    return AssetDraft(
        kind="sensitivity_ranking",
        title=title,
        locator=locator,
        text=text,
        fields=fields,
        tags=["rfauto", "rfauto_helm", "exact_adjoint_helm", "sensitivity_ranking"],
        level=Level.PARSED,
        evidence={"file": source_name},
    )


def _parse_rfpack_archive(zf: zipfile.ZipFile, source_name: str) -> tuple[dict[str, Any], list[AssetDraft]]:
    infos = zf.infolist()
    if len(infos) > _MAX_ZIP_MEMBERS:
        raise ValueError(f"rfpack contains too many members ({len(infos)} > {_MAX_ZIP_MEMBERS})")
    member_map: dict[str, zipfile.ZipInfo] = {}
    for info in infos:
        if info.is_dir():
            continue
        safe = is_safe_rfpack_path(info.filename)
        if safe is None:
            raise ValueError(f"unsafe path in rfpack archive: {info.filename!r}")
        if info.flag_bits & 0x1:
            raise ValueError(f"encrypted member in rfpack archive: {safe!r}")
        if safe in member_map:
            raise ValueError(f"duplicate normalized member in rfpack archive: {safe!r}")
        member_map[safe] = info

    manifest_info = member_map.get("manifest.json")
    if manifest_info is None:
        raise ValueError("rfpack archive missing root manifest.json")
    manifest, err = _read_bounded_json(zf, manifest_info)
    if err or not isinstance(manifest, Mapping):
        raise ValueError(f"invalid manifest.json in rfpack: {err or 'not an object'}")
    if str(manifest.get("bundle_type") or "") != "rfauto_rfpack":
        raise ValueError(
            f"unexpected bundle_type in manifest.json: {manifest.get('bundle_type')!r}"
        )

    touchstone_rel_raw = manifest.get("touchstone")
    touchstone_rel = is_safe_rfpack_path(touchstone_rel_raw) if isinstance(touchstone_rel_raw, str) and touchstone_rel_raw else None
    if touchstone_rel_raw and touchstone_rel is None:
        raise ValueError(f"unsafe touchstone path in manifest.json: {touchstone_rel_raw!r}")
    expected_sha = str(manifest.get("touchstone_sha256") or "").strip().lower()
    actual_sha: str | None = None
    integrity_status = "not_recorded"
    if touchstone_rel is not None:
        ts_info = member_map.get(touchstone_rel)
        if ts_info is None:
            integrity_status = "missing"
        else:
            actual_sha = _sha256_zip_member(zf, ts_info)
            if actual_sha is None:
                integrity_status = "unreadable"
            elif expected_sha:
                integrity_status = "verified" if actual_sha == expected_sha else "mismatch"
            else:
                integrity_status = "unverified"

    extracted_files: dict[str, Any] = {}
    optional_file_sha256: dict[str, str] = {}
    raw_files = manifest.get("files") if isinstance(manifest.get("files"), Mapping) else {}
    has_sha_map = isinstance(manifest.get("files_sha256"), Mapping)
    raw_sha_map = manifest["files_sha256"] if has_sha_map else {}
    for key in _OPTIONAL_RFPACK_FILES:
        rel_raw = raw_files.get(key)
        if not isinstance(rel_raw, str) or not rel_raw.strip():
            continue
        safe_rel = is_safe_rfpack_path(rel_raw)
        if safe_rel is None:
            raise ValueError(f"unsafe file path for {key!r} in manifest.json: {rel_raw!r}")
        info = member_map.get(safe_rel)
        if info is None:
            if key in _STRICT_RECEIPT_KEYS and has_sha_map:
                raise ValueError(f"missing rfpack member for declared receipt {key!r}: {safe_rel}")
            continue
        member_sha = _sha256_zip_member(zf, info)
        expected_opt_sha = str(raw_sha_map.get(key) or raw_sha_map.get(safe_rel) or "").strip().lower()
        if key in _STRICT_RECEIPT_KEYS and has_sha_map and not expected_opt_sha:
            raise ValueError(f"missing files_sha256 entry for rfpack member {key!r} ({safe_rel})")
        if expected_opt_sha and (member_sha is None or member_sha != expected_opt_sha):
            raise ValueError(f"sha256 mismatch for rfpack member {key!r} ({safe_rel})")
        payload, jerr = _read_bounded_json(zf, info)
        if jerr or not isinstance(payload, Mapping):
            if key in _STRICT_RECEIPT_KEYS or expected_opt_sha:
                raise ValueError(
                    f"invalid JSON payload for rfpack member {key!r} ({safe_rel}): {jerr or 'not an object'}"
                )
            continue
        extracted_files[key] = payload
        if member_sha is not None:
            optional_file_sha256[key] = member_sha

    cert = extracted_files.get("accuracy_certificate")
    contract_rep = extracted_files.get("contract_report")
    gradients = extracted_files.get("gradients")
    kb_prov = extracted_files.get("kb_provenance")

    physics_verified: bool | None = None
    spec_satisfied: bool | None = None
    evidence_complete: bool | None = None
    signoff_eligible: bool | None = None
    overall_status: Any = None
    blocking_reasons: list[str] = []
    contract_audit: dict[str, Any] | None = None
    if isinstance(contract_rep, Mapping):
        from ..contract_bridge import resolve_contract_credibility

        cred_info = resolve_contract_credibility(contract_rep)
        physics_verified = cred_info["physics_verified"]
        spec_satisfied = cred_info["spec_satisfied"]
        evidence_complete = cred_info["evidence_complete"]
        signoff_eligible = cred_info["signoff_eligible"]
        overall_status = cred_info["overall_status"]
        blocking_reasons = list(cred_info["blocking_reasons"])
        contract_audit = {
            "physics_verified": physics_verified,
            "spec_satisfied": spec_satisfied,
            "evidence_complete": evidence_complete,
            "signoff_eligible": signoff_eligible,
            "overall_status": overall_status,
            "blocking_reasons": list(blocking_reasons),
            "root_causes": list(contract_rep.get("root_causes") or [])
            if isinstance(contract_rep.get("root_causes"), list)
            else [],
            "source": "rfpack",
        }
    elif isinstance(cert, Mapping) and isinstance(cert.get("error_bars"), Mapping):
        eb = cert["error_bars"]
        unest = bool(eb.get("unestimated_discretization"))
        partial = bool(eb.get("partial_error_bar"))
        bars_missing = eb.get("s_param_error_bar_abs") is None
        if unest or partial or bars_missing:
            evidence_complete = False
            blocking_reasons = ["error_bar:unestimated"]
        else:
            evidence_complete = True
        contract_audit = {
            "physics_verified": None,
            "spec_satisfied": None,
            "evidence_complete": evidence_complete,
            "signoff_eligible": False,
            "overall_status": None,
            "blocking_reasons": list(blocking_reasons),
            "root_causes": [],
            "source": "rfpack_error_bars",
        }

    template = str(
        (cert.get("case") if isinstance(cert, Mapping) else "")
        or (gradients.get("case") if isinstance(gradients, Mapping) else "")
        or (kb_prov.get("template") if isinstance(kb_prov, Mapping) else "")
        or manifest.get("template")
        or manifest.get("case")
        or ""
    ).strip()

    seed_anchors = _extract_seed_anchors(cert or {}) if isinstance(cert, Mapping) else []
    plugins_raw = cert.get("active_plugins") if isinstance(cert, Mapping) else None
    active_plugins = (
        [str(p) for p in plugins_raw if isinstance(p, str) and p.strip()]
        if isinstance(plugins_raw, (list, tuple))
        else []
    )
    created_by = str(manifest.get("created_by") or "rfauto-helm")
    tier = fidelity_tier(created_by)
    if tier == "unknown":
        tier = "helm" if "helm" in created_by.lower() else "unknown"
    from ..store import _REAL_SOLVERS

    tier_low = tier.lower()
    if tier_low in _REAL_SOLVERS:
        is_real_solver: bool | None = True
    elif tier_low == "fake":
        is_real_solver = False
    else:
        is_real_solver = None

    summary: dict[str, Any] = {
        "schema_version": str(manifest.get("schema_version") or "1.0"),
        "bundle_type": "rfauto_rfpack",
        "created_by": created_by,
        "created_at": manifest.get("created_at"),
        "touchstone": touchstone_rel,
        "touchstone_sha256": expected_sha or None,
        "actual_touchstone_sha256": actual_sha,
        "integrity_status": integrity_status,
        "members": sorted(member_map),
        "present_files": sorted(extracted_files),
        "template_family": template or None,
        "active_plugins": active_plugins,
        "seed_anchors_hz": seed_anchors,
        "physics_verified": physics_verified,
        "spec_satisfied": spec_satisfied,
        "evidence_complete": evidence_complete,
        "signoff_eligible": signoff_eligible,
        "overall_status": overall_status,
        "blocking_reasons": list(blocking_reasons),
        "manifest": redact(dict(manifest)),
        "accuracy_certificate": redact(dict(cert)) if isinstance(cert, Mapping) else None,
        "contract_report": redact(dict(contract_rep)) if isinstance(contract_rep, Mapping) else None,
        "gradients": redact(dict(gradients)) if isinstance(gradients, Mapping) else None,
        "kb_provenance": redact(dict(kb_prov)) if isinstance(kb_prov, Mapping) else None,
        "contract_mask": redact(dict(extracted_files["contract_mask"])) if "contract_mask" in extracted_files else None,
        "corner_manifest": redact(dict(extracted_files["corner_manifest"])) if "corner_manifest" in extracted_files else None,
        "solver_hints": redact(dict(extracted_files["solver_hints"])) if "solver_hints" in extracted_files else None,
        "mesh_quality": redact(dict(extracted_files["mesh_quality"])) if "mesh_quality" in extracted_files else None,
        "geometry_spec": redact(dict(extracted_files["geometry_spec"])) if "geometry_spec" in extracted_files else None,
        "farfield": redact(dict(extracted_files["farfield"])) if "farfield" in extracted_files else None,
        "budget_context": redact(dict(extracted_files["budget_context"])) if "budget_context" in extracted_files else None,
        "thermal_drift": redact(dict(extracted_files["thermal_drift"])) if "thermal_drift" in extracted_files else None,
        "calibration_profile": redact(dict(extracted_files["calibration_profile"])) if "calibration_profile" in extracted_files else None,
        "hb_receipt": redact(dict(extracted_files["hb_receipt"])) if "hb_receipt" in extracted_files else None,
        "load_pull_receipt": redact(dict(extracted_files["load_pull_receipt"])) if "load_pull_receipt" in extracted_files else None,
        "layout_ports": redact(dict(extracted_files["layout_ports"])) if "layout_ports" in extracted_files else None,
        "poynting_audit": redact(dict(extracted_files["poynting_audit"])) if "poynting_audit" in extracted_files else None,
        "causal_receipt": redact(dict(extracted_files["causal_receipt"])) if "causal_receipt" in extracted_files else None,
        "optional_file_sha256": optional_file_sha256,
        "v2_keys_present": [k for k in _RFPACK_V2_OPTIONAL_KEYS if k in extracted_files],
    }

    prov_src: Mapping[str, Any] = kb_prov if isinstance(kb_prov, Mapping) else {}
    cert_src: Mapping[str, Any] = cert if isinstance(cert, Mapping) else {}
    man_prov = manifest.get("provenance_chain") if isinstance(manifest.get("provenance_chain"), Mapping) else {}

    def _pick_prov(key: str) -> Any:
        for src in (prov_src, man_prov, manifest, cert_src):
            val = src.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        return None

    prov_design_id = _pick_prov("design_id")
    prov_geom_rev = _pick_prov("geometry_revision")
    prov_solve_req = _pick_prov("solve_request_id")
    prov_solve_rcpt = _pick_prov("solve_receipt_id")
    prov_contract_rep = _pick_prov("contract_report_id")
    prov_obs_id = _pick_prov("observation_id") or prov_solve_rcpt or (
        f"obs_sha256_{actual_sha}" if actual_sha else None
    )
    prov_art_id = _pick_prov("artifact_id")
    prov_derived_from = _pick_prov("derived_from")
    prov_reexport_of = _pick_prov("reexport_of")
    provenance_chain: dict[str, Any] = {
        "schema_version": "1.0",
        "design_id": prov_design_id,
        "geometry_revision": prov_geom_rev,
        "solve_request_id": prov_solve_req,
        "solve_receipt_id": prov_solve_rcpt,
        "contract_report_id": prov_contract_rep,
        "observation_id": prov_obs_id,
        "artifact_id": prov_art_id,
        "touchstone_sha256": actual_sha or expected_sha or None,
        "derived_from": prov_derived_from,
        "reexport_of": prov_reexport_of,
    }
    measured_mask = manifest.get("measured_mask")
    if measured_mask is None and isinstance(cert_src.get("measured_mask"), list):
        measured_mask = cert_src.get("measured_mask")

    rfpack_run_id = (
        f"rfpack:{prov_obs_id}"
        if prov_obs_id
        else (f"rfpack:sha256_{actual_sha[:16]}" if actual_sha else f"rfpack:{Path(source_name).stem}")
    )
    fields: dict[str, Any] = {
        "run_id": rfpack_run_id,
        "run_shape": "rfpack_bundle",
        "template_family": template or None,
        "channel": created_by,
        "fidelity_tier": tier,
        "real_solver": is_real_solver,
        "touchstone": touchstone_rel,
        "touchstone_sha256": expected_sha or None,
        "actual_touchstone_sha256": actual_sha,
        "integrity": {"status": integrity_status},
        "design_id": prov_design_id,
        "observation_id": prov_obs_id,
        "artifact_id": prov_art_id,
        "solve_receipt_id": prov_solve_rcpt,
        "derived_from": prov_derived_from,
        "reexport_of": prov_reexport_of,
        "provenance_chain": provenance_chain,
        "active_plugins": active_plugins,
        "seed_anchors_hz": seed_anchors,
        "accuracy_certificate": summary["accuracy_certificate"],
        "contract_report": summary["contract_report"],
        "contract_audit": contract_audit,
        **({"evidence_complete": evidence_complete} if evidence_complete is not None else {}),
        "kb_provenance": summary["kb_provenance"],
        "rfpack_manifest": summary["manifest"],
        "present_files": summary["present_files"],
        "status": "done",
        "verdict": "not_recorded",
    }
    if measured_mask is not None:
        fields["measured_mask"] = measured_mask
    for extra_key in (
        "contract_mask",
        "corner_manifest",
        "solver_hints",
        "mesh_quality",
        "geometry_spec",
        *_RFPACK_V2_OPTIONAL_KEYS,
        *_RFPACK_RECEIPT_OPTIONAL_KEYS,
    ):
        if summary.get(extra_key) is not None:
            fields[extra_key] = summary[extra_key]
    geom_spec = extracted_files.get("geometry_spec")
    if isinstance(geom_spec, Mapping):
        if not fields.get("substrate") and isinstance(geom_spec.get("substrate"), (str, Mapping)):
            fields["substrate"] = redact(geom_spec.get("substrate"))
        if isinstance(geom_spec.get("params"), Mapping):
            fields.setdefault("params", redact(dict(geom_spec["params"])))
    if isinstance(extracted_files.get("corner_manifest"), Mapping):
        cm = extracted_files["corner_manifest"]
        if cm.get("n_corners") is not None:
            fields["n_corners"] = cm.get("n_corners")
        if cm.get("yield_frac") is not None:
            fields["yield_frac"] = _finite_float(cm.get("yield_frac"))
    if isinstance(extracted_files.get("calibration_profile"), Mapping):
        cp = extracted_files["calibration_profile"]
        if not fields.get("substrate") and cp.get("substrate_name"):
            fields["substrate"] = {
                "name": str(cp["substrate_name"]),
                "er": _finite_float(cp.get("er_nominal")),
            }
    if isinstance(contract_rep, Mapping):
        overall_up = str(overall_status or contract_rep.get("overall_status") or "").strip().upper()
        if physics_verified is False:
            fields["verdict"] = "FAIL"
            fields["feasible"] = False
        elif overall_up in ("FAIL", "HARD_VIOLATION", "ERROR"):
            fields["verdict"] = overall_up
            fields["feasible"] = False
        elif (
            overall_up == "PASS"
            and physics_verified is True
            and evidence_complete is not False
            and not blocking_reasons
        ):
            fields["verdict"] = "PASS"
            fields["feasible"] = True
        elif overall_up == "OUT_OF_SCOPE":
            fields["verdict"] = "OUT_OF_SCOPE"
            fields["feasible"] = None
        else:
            fields["verdict"] = "UNVERIFIED"
            fields["feasible"] = None
    for z0_src in (manifest, cert if isinstance(cert, Mapping) else {}):
        z0_hz = z0_src.get("z0_ref_per_port_hz")
        if z0_hz is not None and "z0_ref_per_port_hz" not in fields:
            fields["z0_ref_per_port_hz"] = redact(z0_hz)
    if isinstance(cert, Mapping):
        if cert.get("max_var_bound_db") is not None:
            fields["max_var_bound_db"] = _finite_float(cert.get("max_var_bound_db"))
    spec_band_str, spec_band_ghz = _extract_explicit_rfpack_spec_band(
        manifest,
        contract_rep,
        cert,
        kb_prov,
        geom_spec,
    )
    if spec_band_str is not None and spec_band_ghz is not None:
        fields["band"] = spec_band_str
        fields["spec_band_ghz"] = spec_band_ghz
    text_parts = [
        source_name,
        "rfauto_rfpack",
        created_by,
        template,
        touchstone_rel or "",
        integrity_status,
        *active_plugins,
        *summary["present_files"],
    ]
    _promote_rfpack_metrics(extracted_files, fields, text_parts)
    # Wave 0: populate cost ONLY when contract credibility is genuinely verified
    # (physics_verified is True and evidence_complete is True, no hard/malformed blockers).
    cost_eligible = (
        isinstance(contract_rep, Mapping)
        and physics_verified is True
        and evidence_complete is True
        and str(overall_status or contract_rep.get("overall_status") or "").strip().upper()
        not in ("OUT_OF_SCOPE", "HARD_VIOLATION", "ERROR")
        and not any(r in _COST_BLOCKING_REASONS for r in blocking_reasons)
    )
    if cost_eligible and isinstance(contract_rep, Mapping):
        explicit_cost = _extract_explicit_rfpack_cost(
            fields,
            manifest,
            cert if isinstance(cert, Mapping) else None,
            kb_prov if isinstance(kb_prov, Mapping) else None,
        )
        if explicit_cost is not None:
            fields["cost"] = explicit_cost
            fields["cost_derived"] = False
            fields["cost_source"] = "explicit"
        else:
            worst_margin = _derive_cost_from_contract_specs(contract_rep)
            if worst_margin is not None:
                derived_cost = -float(worst_margin)
                fields["cost"] = 0.0 if derived_cost == 0.0 else round(derived_cost, 6)
                fields["cost_derived"] = True
                fields["derived"] = True
                fields["cost_source"] = "derived_from_contract_worst_margin"
                fields["worst_spec_margin_db"] = 0.0 if worst_margin == 0.0 else round(float(worst_margin), 6)
    else:
        # Never leak an unverified cost (incl. promoted receipt metrics) into design_facets / prior_pack.
        fields.pop("cost", None)
        if isinstance(fields.get("metrics"), dict):
            fields["metrics"].pop("cost", None)
    if touchstone_rel and integrity_status != "mismatch":
        try:
            ts_info = member_map[touchstone_rel]
            if ts_info.file_size <= 64 * 1024 * 1024:
                from ..family_exchange import _parse_embedded_touchstone_bytes

                ts_parsed = _parse_embedded_touchstone_bytes(zf.read(ts_info), touchstone_rel)
                if ts_parsed is not None:
                    fields["n_ports"] = ts_parsed["n_ports"]
                    fields["f_min_hz"] = min(ts_parsed["freqs_hz"])
                    fields["f_max_hz"] = max(ts_parsed["freqs_hz"])
                    if ts_parsed.get("port_reference_ohms") is not None:
                        fields["port_reference_ohms"] = list(ts_parsed["port_reference_ohms"])
                    if ts_parsed.get("reference_impedance_comment") is not None:
                        fields.setdefault("reference_impedance_comment", ts_parsed["reference_impedance_comment"])
                    if ts_parsed.get("comments"):
                        safe_comments = [str(redact(str(c))) for c in ts_parsed["comments"] if str(c).strip()]
                        if safe_comments:
                            fields.setdefault("comments", safe_comments)
                            for cm in safe_comments[:12]:
                                if cm.strip():
                                    text_parts.append(cm.strip())
                    if ts_parsed.get("port_names"):
                        safe_ports = {
                            str(k): str(redact(str(v)))
                            for k, v in ts_parsed["port_names"].items()
                            if str(v).strip()
                        }
                        if safe_ports:
                            fields.setdefault("port_names", safe_ports)
                            for pn in safe_ports.values():
                                if pn.strip():
                                    text_parts.append(pn.strip())
                    if ts_parsed.get("s11_db"):
                        fin11 = [v for v in ts_parsed["s11_db"] if math.isfinite(v)]
                        if fin11:
                            fields.setdefault("s11_min_db", round(min(fin11), 4))
                            fields.setdefault("s11_max_db", round(max(fin11), 4))
                    if ts_parsed.get("s21_db"):
                        fin21 = [v for v in ts_parsed["s21_db"] if math.isfinite(v)]
                        if fin21:
                            fields.setdefault("s21_max_db", round(max(fin21), 4))
                            fields.setdefault("s21_min_db", round(min(fin21), 4))
        except (KeyError, ValueError, OSError):
            pass
    # Index template_family aliases and redacted descriptive text from manifest/cert/contract_report.
    if template:
        for sep in ("_", "-"):
            if sep in template:
                spaced = template.replace(sep, " ").strip()
                if spaced and spaced not in text_parts:
                    text_parts.append(spaced)
        hyphened = template.replace("_", "-").strip()
        if hyphened != template and hyphened not in text_parts:
            text_parts.append(hyphened)
    red_manifest = summary["manifest"] if isinstance(summary.get("manifest"), Mapping) else {}
    red_cert = summary["accuracy_certificate"] if isinstance(summary.get("accuracy_certificate"), Mapping) else {}
    red_contract = summary["contract_report"] if isinstance(summary.get("contract_report"), Mapping) else {}
    for meta_obj, meta_keys in (
        (red_manifest, ("description", "notes", "title", "name", "case", "template")),
        (red_cert, ("description", "notes", "case", "solver", "backend")),
        (red_contract, ("overall_status", "name", "description")),
    ):
        for mk in meta_keys:
            mv = meta_obj.get(mk)
            if isinstance(mv, str) and mv.strip():
                text_parts.append(str(redact(mv.strip()))[:240])
    man_tags = red_manifest.get("tags")
    if isinstance(man_tags, (list, tuple)):
        for mt in man_tags[:16]:
            if isinstance(mt, str) and mt.strip():
                text_parts.append(str(redact(mt.strip())))
    if red_contract:
        for rc in (red_contract.get("root_causes") or [])[:8]:
            if isinstance(rc, str) and rc.strip():
                text_parts.append(str(redact(rc.strip()))[:200])
        raw_cr_res = red_contract.get("results")
        if isinstance(raw_cr_res, (list, tuple)):
            for item in raw_cr_res[:16]:
                if isinstance(item, Mapping):
                    rid = item.get("rule_id") or item.get("check_id")
                    if isinstance(rid, str) and rid.strip():
                        text_parts.append(str(redact(rid.strip())))
    if fields.get("f0_ghz") is not None:
        text_parts.append(f"f0_ghz {fields['f0_ghz']:g}")
    dedup_text = " ".join(dict.fromkeys(part for part in text_parts if part))
    bundle_draft = AssetDraft(
        kind="design_run",
        title=f"{Path(source_name).name} · rfpack",
        locator="rfpack",
        text=dedup_text,
        fields=fields,
        tags=["rfauto", "rfauto_helm", "rfpack", "rfpack_bundle", *([template] if template else [])],
        level=Level.PARSED,
        evidence={"file": "manifest.json"},
    )
    drafts = [bundle_draft]
    if isinstance(gradients, Mapping) and _is_helm_gradients_json(gradients):
        drafts.append(
            _build_gradients_draft(
                gradients,
                title=f"{Path(source_name).name} · gradients",
                locator="rfpack:gradients",
                source_name=str(raw_files.get("gradients") or "gradients.json"),
            )
        )
    hb_receipt = extracted_files.get("hb_receipt")
    if isinstance(hb_receipt, Mapping) and hb_receipt.get("layout_adjoint_gradients"):
        hb_grad_draft = _build_hb_adjoint_gradients_draft(
            hb_receipt,
            template=template,
            tier=tier,
            title=f"{Path(source_name).name} · hb layout adjoint gradients",
            locator="rfpack:hb_layout_adjoint_gradients",
            source_name=str(raw_files.get("hb_receipt") or "hb_receipt.json"),
        )
        if hb_grad_draft is not None:
            drafts.append(hb_grad_draft)
    return summary, drafts


def _build_sidecar_receipt_draft(
    receipt_key: str,
    data: Mapping[str, Any],
    *,
    title: str,
    locator: str,
    source_name: str,
) -> AssetDraft:
    template = str(data.get("case") or data.get("template_family") or data.get("template") or "").strip()
    fields: dict[str, Any] = {
        "run_shape": f"rfauto_helm_{receipt_key}",
        "template_family": template or None,
        "channel": "rfauto-helm",
        "fidelity_tier": "helm",
        "real_solver": True,
        receipt_key: redact(dict(data)),
    }
    text_parts = [title, template, "rfauto-helm", receipt_key]
    _promote_rfpack_metrics({receipt_key: data}, fields, text_parts)
    return AssetDraft(
        kind="design_run",
        title=title,
        locator=locator,
        text=" ".join(part for part in text_parts if part),
        fields=fields,
        tags=["rfauto", "rfauto_helm", receipt_key, *([template] if template else [])],
        level=Level.PARSED,
        evidence={"file": source_name},
    )


class RfautoHelmConnector:
    """Connector for ``rfauto-helm`` ``run.json``, ``gradients.json``, receipts, and ``.rfpack.zip``."""

    id = "rfauto_helm"
    version = "1"
    extensions = ("zip",)
    triggers = ("run.json", "gradients.json", "load_pull_receipt.json", "layout_ports.json")

    def accepts(self, path: Path) -> bool:
        target = Path(path)
        name = target.name.lower()
        if _is_rfpack_name(target):
            return True
        if name == "run.json":
            data, err = load_json(target)
            return not err and _is_helm_run_json(data)
        if name == "gradients.json":
            data, err = load_json(target)
            return not err and _is_helm_gradients_json(data)
        if name in ("load_pull_receipt.json", "layout_ports.json"):
            data, err = load_json(target)
            return not err and isinstance(data, Mapping)
        return False

    def extract(self, ctx: ExtractContext) -> list[AssetDraft]:
        target = ctx.file.path
        name = target.name.lower()
        if _is_rfpack_name(target):
            try:
                with zipfile.ZipFile(target, "r") as zf:
                    _summary, drafts = _parse_rfpack_archive(zf, ctx.file.rel_path or target.name)
            except (OSError, zipfile.BadZipFile, RuntimeError) as exc:
                raise ValueError(f"invalid rfpack archive {target.name}: {exc}") from exc
            return drafts

        data, err = load_json(target)
        if err or not isinstance(data, Mapping):
            raise ValueError(f"cannot read {target.name}: {err or 'not an object'}")
        if name == "run.json":
            if not _is_helm_run_json(data):
                raise ValueError(f"{target.name} is not an rfauto-helm run.json")
            folder_label = target.parent.name or target.name
            return [
                _build_run_draft(
                    data,
                    title=f"{folder_label} · rfauto-helm run",
                    locator="helm_run",
                    source_name=target.name,
                )
            ]
        if name == "gradients.json":
            if not _is_helm_gradients_json(data):
                raise ValueError(f"{target.name} is not an exact_adjoint_helm gradients.json")
            folder_label = target.parent.name or target.name
            return [
                _build_gradients_draft(
                    data,
                    title=f"{folder_label} · exact adjoint gradients",
                    locator="helm_gradients",
                    source_name=target.name,
                )
            ]
        if name in ("load_pull_receipt.json", "layout_ports.json"):
            receipt_key = name[:-5]
            folder_label = target.parent.name or target.name
            return [
                _build_sidecar_receipt_draft(
                    receipt_key,
                    data,
                    title=f"{folder_label} · {receipt_key}",
                    locator=f"helm_{receipt_key}",
                    source_name=target.name,
                )
            ]
        raise ValueError(f"unsupported file for rfauto_helm connector: {target.name}")
