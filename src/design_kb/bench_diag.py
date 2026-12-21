"""Multimodal bench co-diagnosis combining photos, VNA plots, and Touchstone sweeps.

Strictly read-only with respect to user files. Zero top-level optional imports:
Pillow and sibling modules such as ``failure_radar`` are lazy-imported only when
invoked. Every result carries ``derived=True`` and ``not_a_solver_result=True``.
"""

from __future__ import annotations

import inspect
import math
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from .plot_digitizer import digitize_image_plot, digitize_svg_plot
from .service import diagnose_design_issue
from .store import Store
from .waveform_features import extract_waveform_features, load_multiport_curves

_FILENAME_KEYWORDS: tuple[tuple[str, str], ...] = (
    ("sma", "SMA connector launch"),
    ("solder", "solder fillet / joint"),
    ("calibration", "calibration plane"),
    ("cal", "calibration plane"),
    ("warp", "substrate warp / bow"),
    ("vna", "VNA measurement screen"),
    ("connector", "connector interface"),
    ("cable", "coaxial cable / bend"),
    ("via", "ground / signal via"),
    ("crack", "trace or solder crack"),
    ("delam", "substrate delamination"),
    ("ripple", "passband ripple"),
    ("shift", "frequency shift"),
    ("open", "open-circuit discontinuity"),
    ("short", "short-circuit / bridge"),
)

_VISUAL_CUE_PATTERNS: tuple[tuple[str, str], ...] = (
    ("solder", "solder fillet inspection"),
    ("fillet", "solder fillet inspection"),
    ("cold joint", "cold solder joint"),
    ("sma", "SMA connector seating"),
    ("connector", "connector interface"),
    ("calibration", "calibration plane check"),
    ("cal plane", "calibration plane check"),
    ("warp", "substrate warpage"),
    ("bow", "substrate warpage"),
    ("delam", "substrate delamination"),
    ("scratch", "trace damage / scratch"),
    ("bridge", "solder bridge / short"),
    ("cable", "cable bend / strain"),
    ("torque", "connector torque"),
    ("ripple", "standing-wave ripple"),
    ("shift", "resonance frequency shift"),
)

_PRIORITY_ORDER = {"high": 0, "medium": 1, "low": 2}
_SVG_VIEWBOX_RE = re.compile(r"viewBox\s*=\s*[\"']([^\"']+)[\"']", re.IGNORECASE)
_SVG_DIM_RE = re.compile(r"\b(width|height)\s*=\s*[\"']([0-9.]+)", re.IGNORECASE)


def _validate_regular_file(path: str | Path, label: str) -> Path:
    resolved = Path(path)
    if not resolved.exists() or not resolved.is_file():
        raise FileNotFoundError(f"{label} file not found: {resolved}")
    return resolved


def _extract_filename_cues(path: Path) -> list[str]:
    stem_tokens = re.split(r"[^a-z0-9]+", path.stem.lower())
    stem_low = path.stem.lower()
    cues: list[str] = []
    seen: set[str] = set()
    for kw, desc in _FILENAME_KEYWORDS:
        matched = (kw in stem_tokens) if len(kw) <= 3 else (kw in stem_low)
        if matched and desc not in seen:
            seen.add(desc)
            cues.append(desc)
    return cues


def _inspect_image_metadata(path: Path) -> dict[str, Any]:
    """Read safe offline image metadata without modifying the file (lazy Pillow)."""
    stat = path.stat()
    ext = path.suffix.lower().lstrip(".")
    width: int | None = None
    height: int | None = None
    img_format = ext.upper() if ext else "UNKNOWN"

    if ext == "svg":
        try:
            text = path.read_text(encoding="utf-8", errors="replace")[:16384]
            vb = _SVG_VIEWBOX_RE.search(text)
            if vb:
                parts = [float(p) for p in re.findall(r"[-+]?(?:\d+\.?\d*|\.\d+)", vb.group(1))]
                if len(parts) == 4:
                    width, height = int(round(parts[2])), int(round(parts[3]))
            if width is None or height is None:
                dims = {m.group(1).lower(): int(round(float(m.group(2)))) for m in _SVG_DIM_RE.finditer(text)}
                width = width or dims.get("width")
                height = height or dims.get("height")
        except (OSError, ValueError):
            pass
    else:
        try:
            from PIL import Image

            with Image.open(path) as img:
                width, height = int(img.size[0]), int(img.size[1])
                img_format = str(img.format or img_format).upper()
        except Exception:
            pass

    keywords = _extract_filename_cues(path)
    return {
        "file_name": path.name,
        "format": img_format,
        "size_bytes": int(stat.st_size),
        "width": width,
        "height": height,
        "filename_cues": keywords,
        "source": "offline_metadata",
    }


def _extract_visual_cues_with_vlm(
    path: Path,
    role: str,
    vision_fn: Callable[[bytes, str], str],
    warnings: list[str],
) -> dict[str, Any]:
    prompt = (
        f"Inspect this RF bench {role} image strictly for physical/measurement issues: "
        "solder fillet quality, SMA connector seating, calibration plane location, "
        "substrate warp or delamination, cable bends, and visible trace anomalies. "
        "Report concise factual observations only."
    )
    raw_bytes = path.read_bytes()
    try:
        response = str(vision_fn(raw_bytes, prompt) or "").strip()
    except Exception as exc:
        warnings.append(f"vision_fn_failed_{role}: {exc}")
        return {"source": "vision_failed", "summary": "", "cues": []}

    resp_low = response.lower()
    cues: list[str] = []
    seen: set[str] = set()
    for token, cue in _VISUAL_CUE_PATTERNS:
        if token in resp_low and cue not in seen:
            seen.add(cue)
            cues.append(cue)
    return {
        "source": "vision_fn",
        "summary": response[:800],
        "cues": cues,
    }


def _extract_touchstone_evidence(
    path: Path,
    warnings: list[str],
) -> tuple[dict[str, Any], list[str]]:
    curves = load_multiport_curves(path)
    feats = extract_waveform_features(
        curves["freqs_hz"],
        curves.get("s_params_complex") or {},
        s_params_db=curves.get("s_params_db") or None,
        n_ports=curves.get("n_ports"),
    )
    cues: list[str] = []
    s11_min = feats.get("s11_min_db")
    f_res = feats.get("f_res_ghz")
    fbw = feats.get("fbw_10db_pct")
    s21_ripple = feats.get("s21_ripple_db")
    tdr_peaks = feats.get("tdr_peaks") or []

    if isinstance(s11_min, (int, float)) and s11_min > -10.0:
        cues.append(f"poor return loss S11 min {s11_min:.2f} dB")
    if isinstance(s11_min, (int, float)) and isinstance(f_res, (int, float)):
        cues.append(f"measured resonance dip near {f_res:.3f} GHz")
    if isinstance(fbw, (int, float)) and fbw < 2.0:
        cues.append(f"narrow -10 dB fractional bandwidth {fbw:.2f}%")
    if isinstance(s21_ripple, (int, float)) and s21_ripple > 1.5:
        cues.append(f"high passband ripple {s21_ripple:.2f} dB")
    sig_tdr = [
        pk for pk in tdr_peaks
        if isinstance(pk, Mapping) and isinstance(pk.get("amplitude"), (int, float)) and pk["amplitude"] >= 0.1
    ]
    if sig_tdr:
        top_pk = sig_tdr[0]
        cues.append(
            f"TDR discontinuity peak at {float(top_pk.get('delay_ps') or 0.0):.1f} ps "
            f"(|Gamma| ~ {float(top_pk['amplitude']):.2f})"
        )

    for w in feats.get("warnings") or []:
        warnings.append(f"touchstone:{w}")

    evidence = {
        "file_name": path.name,
        "n_ports": feats.get("n_ports"),
        "f_res_ghz": f_res,
        "s11_min_db": s11_min,
        "fbw_10db_pct": fbw,
        "q_loaded": feats.get("q_loaded"),
        "s21_min_db": feats.get("s21_min_db"),
        "s21_ripple_db": s21_ripple,
        "tdr_peaks": tdr_peaks,
        "tdr_res_ps": feats.get("tdr_res_ps"),
        "source": "touchstone_measured",
        "derived": True,
        "not_a_solver_result": True,
    }
    return evidence, cues


def _digitize_vna_plot(
    path: Path,
    plot_bounds: Mapping[str, float] | None,
    warnings: list[str],
) -> tuple[dict[str, Any] | None, list[str]]:
    if not plot_bounds:
        warnings.append("vna_plot_bounds_missing_digitization_skipped")
        return None, []
    required = ("f_min_ghz", "f_max_ghz", "y_min_db", "y_max_db")
    missing = [k for k in required if k not in plot_bounds or plot_bounds[k] is None]
    if missing:
        warnings.append(f"vna_plot_bounds_incomplete: missing {', '.join(missing)}")
        return None, []

    try:
        f_min = float(plot_bounds["f_min_ghz"])
        f_max = float(plot_bounds["f_max_ghz"])
        y_min = float(plot_bounds["y_min_db"])
        y_max = float(plot_bounds["y_max_db"])
        if path.suffix.lower() == ".svg":
            dig = digitize_svg_plot(
                path,
                f_min_ghz=f_min,
                f_max_ghz=f_max,
                y_min_db=y_min,
                y_max_db=y_max,
                param="S11",
            )
        else:
            dig = digitize_image_plot(
                path,
                f_min_ghz=f_min,
                f_max_ghz=f_max,
                y_min_db=y_min,
                y_max_db=y_max,
                param="S11",
            )
    except Exception as exc:
        warnings.append(f"vna_digitize_failed: {exc}")
        return None, []

    freqs_ghz = dig.get("freqs_ghz") or []
    vals_db = dig.get("values_db") or []
    f_res: float | None = None
    s11_min: float | None = None
    cues: list[str] = []
    if freqs_ghz and vals_db and len(freqs_ghz) == len(vals_db):
        finite_pairs = [
            (float(f), float(v))
            for f, v in zip(freqs_ghz, vals_db, strict=True)
            if math.isfinite(float(f)) and math.isfinite(float(v))
        ]
        if finite_pairs:
            best_f, best_v = min(finite_pairs, key=lambda pair: pair[1])
            f_res = round(best_f, 6)
            s11_min = round(best_v, 4)
            cues.append(f"digitized VNA dip near {f_res:.3f} GHz ({s11_min:.2f} dB)")
            if s11_min > -10.0:
                cues.append(f"poor digitized return loss S11 min {s11_min:.2f} dB")

    return {
        "file_name": path.name,
        "f_res_ghz": f_res,
        "s11_min_db": s11_min,
        "n_points": dig.get("n_points"),
        "f_min_ghz": dig.get("f_min_ghz"),
        "f_max_ghz": dig.get("f_max_ghz"),
        "y_min_db": dig.get("y_min_db"),
        "y_max_db": dig.get("y_max_db"),
        "source": "plot_digitized",
        "digitizer_source": dig.get("source"),
        "derived": True,
        "not_a_solver_result": True,
    }, cues


def _optional_failure_radar(
    store: Store,
    template: str,
    *,
    f_res_ghz: float | None,
    allow_fake: bool,
) -> dict[str, Any] | None:
    """Gracefully call sibling ``failure_radar.check_candidate_risk`` when available."""
    if not template:
        return None
    try:
        from .failure_radar import check_candidate_risk  # type: ignore[import-not-found]
    except ImportError:
        return None
    try:
        sig = inspect.signature(check_candidate_risk)
        kwargs: dict[str, Any] = {}
        if "template" in sig.parameters:
            kwargs["template"] = template
        if "template_family" in sig.parameters:
            kwargs["template_family"] = template
        if "params" in sig.parameters:
            kwargs["params"] = {}
        if "band_ghz" in sig.parameters and f_res_ghz is not None:
            kwargs["band_ghz"] = [f_res_ghz, f_res_ghz]
        if "allow_fake" in sig.parameters:
            kwargs["allow_fake"] = allow_fake
        res = check_candidate_risk(store, **kwargs)
        return res if isinstance(res, dict) else None
    except Exception:
        return None


def bench_diagnose(
    store: Store,
    *,
    template: str = "",
    symptom: str = "",
    photo_path: str | Path | None = None,
    vna_image_path: str | Path | None = None,
    touchstone_path: str | Path | None = None,
    plot_bounds: Mapping[str, float] | None = None,
    vision_fn: Callable[[bytes, str], str] | None = None,
    allow_fake: bool = False,
) -> dict[str, Any]:
    """Co-diagnose RF bench measurements from photo, VNA plot, and Touchstone files.

    All input files are accessed strictly read-only. Raises ``FileNotFoundError``
    if any provided path does not exist or is not a regular file.
    """
    photo_file = _validate_regular_file(photo_path, "photo") if photo_path is not None else None
    vna_file = _validate_regular_file(vna_image_path, "vna_image") if vna_image_path is not None else None
    ts_file = _validate_regular_file(touchstone_path, "touchstone") if touchstone_path is not None else None

    warnings: list[str] = []
    evidence: dict[str, Any] = {
        "touchstone": None,
        "vna_plot": None,
        "photo": None,
        "vna_image": None,
        "symptom_cues": [],
        "diagnosis_summary": {},
        "failure_radar": None,
    }
    symptom_cues: list[str] = []
    checklist: list[dict[str, Any]] = []

    if symptom.strip():
        symptom_cues.append(symptom.strip())

    # 1. Touchstone S-parameter extraction
    f_res_hint: float | None = None
    if ts_file is not None:
        ts_ev, ts_cues = _extract_touchstone_evidence(ts_file, warnings)
        evidence["touchstone"] = ts_ev
        symptom_cues.extend(ts_cues)
        if isinstance(ts_ev.get("f_res_ghz"), (int, float)):
            f_res_hint = float(ts_ev["f_res_ghz"])
        s11_min = ts_ev.get("s11_min_db")
        if isinstance(s11_min, (int, float)) and s11_min > -10.0:
            checklist.append(
                {
                    "priority": "high",
                    "source": "touchstone",
                    "action": (
                        f"Return loss is shallow (S11 min = {s11_min:.2f} dB); verify port impedance "
                        "matching, SMA launch transitions, and VNA calibration plane."
                    ),
                    "citations": [],
                }
            )
        if isinstance(ts_ev.get("s21_ripple_db"), (int, float)) and ts_ev["s21_ripple_db"] > 1.5:
            checklist.append(
                {
                    "priority": "medium",
                    "source": "touchstone",
                    "action": (
                        f"High transmission ripple ({ts_ev['s21_ripple_db']:.2f} dB); check for "
                        "standing waves from connector mismatches or ground-plane discontinuities."
                    ),
                    "citations": [],
                }
            )
        tdr_peaks = ts_ev.get("tdr_peaks") or []
        if tdr_peaks:
            pk = tdr_peaks[0]
            if isinstance(pk, Mapping) and float(pk.get("amplitude") or 0.0) >= 0.1:
                checklist.append(
                    {
                        "priority": "high",
                        "source": "touchstone",
                        "action": (
                            f"Inspect physical discontinuity corresponding to TDR reflection peak at "
                            f"{float(pk.get('delay_ps') or 0.0):.1f} ps (|Gamma| ~ {float(pk['amplitude']):.2f})."
                        ),
                        "citations": [],
                    }
                )

    # 2. VNA plot digitization + image metadata / VLM
    if vna_file is not None:
        vna_meta = _inspect_image_metadata(vna_file)
        if vision_fn is not None:
            vna_vis = _extract_visual_cues_with_vlm(vna_file, "VNA screen", vision_fn, warnings)
            vna_meta["vision"] = vna_vis
            symptom_cues.extend(vna_vis["cues"])
            if vna_vis["cues"]:
                checklist.append(
                    {
                        "priority": "medium",
                        "source": "vna_vision",
                        "action": f"Verify VLM-flagged VNA observations: {', '.join(vna_vis['cues'])}.",
                        "citations": [],
                    }
                )
        else:
            symptom_cues.extend(vna_meta["filename_cues"])
        evidence["vna_image"] = vna_meta

        dig_ev, dig_cues = _digitize_vna_plot(vna_file, plot_bounds, warnings)
        evidence["vna_plot"] = dig_ev
        symptom_cues.extend(dig_cues)
        if dig_ev is not None:
            if f_res_hint is None and isinstance(dig_ev.get("f_res_ghz"), (int, float)):
                f_res_hint = float(dig_ev["f_res_ghz"])
            if isinstance(dig_ev.get("s11_min_db"), (int, float)) and dig_ev["s11_min_db"] > -10.0:
                checklist.append(
                    {
                        "priority": "high",
                        "source": "vna_plot",
                        "action": (
                            f"Digitized VNA plot shows shallow return loss ({dig_ev['s11_min_db']:.2f} dB) "
                            "around f_res; re-check calibration and fixture de-embedding."
                        ),
                        "citations": [],
                    }
                )

    # 3. Bench hardware photo metadata / VLM
    if photo_file is not None:
        photo_meta = _inspect_image_metadata(photo_file)
        if vision_fn is not None:
            photo_vis = _extract_visual_cues_with_vlm(photo_file, "bench hardware photo", vision_fn, warnings)
            photo_meta["vision"] = photo_vis
            symptom_cues.extend(photo_vis["cues"])
            if photo_vis["cues"]:
                checklist.append(
                    {
                        "priority": "high",
                        "source": "photo_vision",
                        "action": f"Inspect hardware items flagged in photo: {', '.join(photo_vis['cues'])}.",
                        "citations": [],
                    }
                )
        else:
            symptom_cues.extend(photo_meta["filename_cues"])
            if photo_meta["filename_cues"]:
                checklist.append(
                    {
                        "priority": "medium",
                        "source": "photo_metadata",
                        "action": (
                            f"Filename indicates hardware context ({', '.join(photo_meta['filename_cues'])}); "
                            "inspect physically or re-run with a VLM vision_fn."
                        ),
                        "citations": [],
                    }
                )
        evidence["photo"] = photo_meta

    # Deduplicate symptom cues while preserving order
    dedup_cues: list[str] = []
    seen_cues: set[str] = set()
    for cue in symptom_cues:
        norm = cue.strip()
        if norm and norm.lower() not in seen_cues:
            seen_cues.add(norm.lower())
            dedup_cues.append(norm)
    evidence["symptom_cues"] = dedup_cues

    combined_query = " ; ".join(dedup_cues)
    tpl_clean = template.strip()

    # 4. Cross-reference with knowledge base diagnosis
    diag = diagnose_design_issue(
        store,
        query=combined_query,
        template_family=tpl_clean or None,
        symptom=combined_query,
        f0_ghz=f_res_hint,
        allow_fake=allow_fake,
    )
    evidence["diagnosis_summary"] = {
        "n_rules": len(diag.get("rules") or []),
        "n_sensitivities": len(diag.get("sensitivities") or []),
        "n_design_notes": len(diag.get("design_notes") or []),
        "n_citations": len(diag.get("citations") or []),
        "resolved_template": (diag.get("facets") or {}).get("template_family"),
    }

    for rule in (diag.get("rules") or [])[:5]:
        cite = (
            [{"asset_id": rule["asset_id"], "quote": rule.get("quote") or ""}]
            if rule.get("asset_id")
            else []
        )
        checklist.append(
            {
                "priority": "high",
                "source": "kb_rule",
                "action": f"Apply rule {rule.get('id') or rule.get('asset_id')}: {rule.get('description')}",
                "citations": cite,
            }
        )

    for sens in (diag.get("sensitivities") or [])[:3]:
        ranking = sens.get("ranking") or []
        top_params = ", ".join(str(item.get("param") or "") for item in ranking[:3] if isinstance(item, Mapping))
        if top_params:
            cite = (
                [{"asset_id": sens["asset_id"], "quote": sens.get("quote") or ""}]
                if sens.get("asset_id")
                else []
            )
            checklist.append(
                {
                    "priority": "medium",
                    "source": "kb_sensitivity",
                    "action": f"Check tolerance/tuning of high-sensitivity parameters: {top_params}.",
                    "citations": cite,
                }
            )

    for note in (diag.get("design_notes") or [])[:3]:
        cites = [
            {"asset_id": ev["asset_id"], "quote": ev.get("quote") or ""}
            for ev in (note.get("evidence") or [])
            if ev.get("asset_id")
        ]
        checklist.append(
            {
                "priority": "medium",
                "source": "kb_design_note",
                "action": f"Review prior design note: {note['claim']}",
                "citations": cites,
            }
        )

    # 5. Optional sibling failure_radar integration
    radar = _optional_failure_radar(store, tpl_clean, f_res_ghz=f_res_hint, allow_fake=allow_fake)
    if radar is not None:
        evidence["failure_radar"] = radar
        risk_warnings = radar.get("warnings") or radar.get("risks") or []
        if isinstance(risk_warnings, list) and risk_warnings:
            checklist.append(
                {
                    "priority": "high",
                    "source": "failure_radar",
                    "action": f"Review failure_radar alerts: {'; '.join(str(x) for x in risk_warnings[:3])}.",
                    "citations": [],
                }
            )

    checklist.sort(key=lambda item: _PRIORITY_ORDER.get(str(item.get("priority")), 99))

    return {
        "template": tpl_clean,
        "symptom": symptom,
        "combined_query": combined_query,
        "checklist": checklist,
        "evidence": evidence,
        "warnings": warnings,
        "derived": True,
        "not_a_solver_result": True,
    }
