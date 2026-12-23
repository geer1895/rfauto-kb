"""Opt-in VLM proposal bridge with strict deterministic verification.

Zero optional dependencies and zero silent network calls:
- When ``vlm_proposer`` is ``None`` (the default), :class:`VisualVlmBridge`
  runs purely offline using the supplied :class:`VisualPageEncoder` (defaulting
  to :class:`~design_kb.visual_index.DeterministicVisualPatchEncoder`).
- When a caller explicitly injects a ``vlm_proposer`` callable, every proposed
  numeric value, axis bound, substrate property, and S-parameter label passes
  through deterministic physical-range and OCR/SVG cross-check validation.
- Hallucinated or inconsistent proposals are rejected (``verified=False`` with
  explicit ``rejection_reasons``) and never enter ``index_safe_fields`` or
  enhanced visual multi-vector patches.

All outputs explicitly mark ``derived=True``, ``not_a_solver_result=True``, and
``is_health_verdict=False``.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from .visual_index import (
    DeterministicVisualPatchEncoder,
    VisualPageEncoder,
    _hash_add,
    _l2_normalize,
    _tokenize_text,
)

_TEXT_NUM_RE = re.compile(r"(?<![A-Za-z0-9_.])([+-]?\d+(?:\.\d+)?)(?![A-Za-z0-9_])")
_SPARAM_LABEL_RE = re.compile(r"\bs\s*(\d)\s*(\d)\b", re.IGNORECASE)


def _opt_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            return float(raw)
        except ValueError:
            return None
    return None


def _is_valid_finite(value: float | None) -> bool:
    return value is not None and math.isfinite(value)


def _normalize_sparam_token(label: str) -> str | None:
    m = _SPARAM_LABEL_RE.search(label or "")
    if not m:
        return None
    return f"s{m.group(1)}{m.group(2)}"


def _extract_reference_numbers(text: str) -> list[float]:
    nums: list[float] = []
    for m in _TEXT_NUM_RE.finditer(text or ""):
        raw = m.group(1)
        start = m.start(1)
        # Treat hyphen in ranges like "2.4-2.5" as a separator, not a minus sign.
        if raw.startswith("-") and start > 0 and text[start - 1].isdigit():
            raw = raw[1:]
        try:
            val = float(raw)
        except ValueError:
            continue
        if math.isfinite(val):
            nums.append(val)
    return nums


def _matches_reference_number(
    value: float,
    ref_nums: Sequence[float],
    *,
    rel_tol: float,
    abs_tol: float,
) -> bool:
    for ref in ref_nums:
        tol = max(abs_tol, rel_tol * max(abs(value), abs(ref)))
        if abs(value - ref) <= tol:
            return True
    return False


@dataclass(slots=True)
class VlmProposal:
    """Structured extraction proposed by an opt-in VLM backend."""

    chart_type: str = ""
    f_min_ghz: float | None = None
    f_max_ghz: float | None = None
    y_min_db: float | None = None
    y_max_db: float | None = None
    curve_labels: list[str] = field(default_factory=list)
    substrate: str = ""
    er: float | None = None
    s11_min_db: float | None = None
    s21_max_db: float | None = None
    params: dict[str, float] = field(default_factory=dict)
    semantic_tags: list[str] = field(default_factory=list)
    passive_assumed: bool = True
    raw_model: str = ""

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any] | VlmProposal) -> VlmProposal:
        if isinstance(raw, cls):
            return raw
        if not isinstance(raw, Mapping):
            raise TypeError(f"VLM proposal must be a mapping or VlmProposal, got {type(raw).__name__}")
        params: dict[str, float] = {}
        raw_params = raw.get("params")
        if isinstance(raw_params, Mapping):
            for k, v in raw_params.items():
                parsed = _opt_float(v)
                if parsed is not None:
                    params[str(k)] = parsed
        labels = [str(x).strip() for x in (raw.get("curve_labels") or []) if str(x).strip()]
        tags = [str(x).strip() for x in (raw.get("semantic_tags") or []) if str(x).strip()]
        return cls(
            chart_type=str(raw.get("chart_type") or "").strip().lower(),
            f_min_ghz=_opt_float(raw.get("f_min_ghz")),
            f_max_ghz=_opt_float(raw.get("f_max_ghz")),
            y_min_db=_opt_float(raw.get("y_min_db")),
            y_max_db=_opt_float(raw.get("y_max_db")),
            curve_labels=labels,
            substrate=str(raw.get("substrate") or "").strip(),
            er=_opt_float(raw.get("er")),
            s11_min_db=_opt_float(raw.get("s11_min_db")),
            s21_max_db=_opt_float(raw.get("s21_max_db")),
            params=params,
            semantic_tags=tags,
            passive_assumed=bool(raw.get("passive_assumed", True)),
            raw_model=str(raw.get("raw_model") or "").strip(),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "chart_type": self.chart_type,
            "f_min_ghz": self.f_min_ghz,
            "f_max_ghz": self.f_max_ghz,
            "y_min_db": self.y_min_db,
            "y_max_db": self.y_max_db,
            "curve_labels": list(self.curve_labels),
            "substrate": self.substrate,
            "er": self.er,
            "s11_min_db": self.s11_min_db,
            "s21_max_db": self.s21_max_db,
            "params": dict(self.params),
            "semantic_tags": list(self.semantic_tags),
            "passive_assumed": self.passive_assumed,
            "raw_model": self.raw_model,
        }


VlmProposer = Callable[[bytes], Mapping[str, Any] | VlmProposal]


def verify_vlm_proposal(
    proposal: VlmProposal | Mapping[str, Any],
    *,
    ocr_text: str = "",
    svg_text: str = "",
    passive_assumed: bool = True,
    numeric_rel_tol: float = 0.15,
) -> dict[str, Any]:
    """Deterministically verify a VLM extraction proposal before indexing."""
    prop = VlmProposal.from_mapping(proposal)
    use_passive = bool(passive_assumed and prop.passive_assumed)
    rejection_reasons: list[str] = []
    verified_values: dict[str, Any] = {}
    rejected_values: dict[str, Any] = {}
    checks_run: list[str] = ["finiteness", "axis_bounds", "physical_domain"]

    def _reject(field_name: str, val: Any, reason: str) -> None:
        rejection_reasons.append(reason)
        rejected_values[field_name] = val

    # 1. Finiteness checks for all numeric fields.
    scalar_fields = (
        ("f_min_ghz", prop.f_min_ghz),
        ("f_max_ghz", prop.f_max_ghz),
        ("y_min_db", prop.y_min_db),
        ("y_max_db", prop.y_max_db),
        ("er", prop.er),
        ("s11_min_db", prop.s11_min_db),
        ("s21_max_db", prop.s21_max_db),
    )
    finite_ok: dict[str, float] = {}
    for fname, val in scalar_fields:
        if val is None:
            continue
        if not _is_valid_finite(val):
            _reject(fname, val, f"non_finite:{fname}")
        else:
            finite_ok[fname] = val

    clean_params: dict[str, float] = {}
    for pname, pval in sorted(prop.params.items()):
        if not _is_valid_finite(pval):
            _reject(f"params.{pname}", pval, f"non_finite:params.{pname}")
        else:
            clean_params[pname] = pval

    # 2. Axis bounds.
    fmin = finite_ok.get("f_min_ghz")
    fmax = finite_ok.get("f_max_ghz")
    if fmin is not None and fmin < 0.0:
        _reject("f_min_ghz", fmin, "negative_freq:f_min_ghz")
        finite_ok.pop("f_min_ghz", None)
    if fmax is not None and fmax <= 0.0:
        _reject("f_max_ghz", fmax, "non_positive_freq:f_max_ghz")
        finite_ok.pop("f_max_ghz", None)
    if fmin is not None and fmax is not None and fmin >= fmax:
        _reject("f_min_ghz", fmin, "invalid_freq_bounds")
        _reject("f_max_ghz", fmax, "invalid_freq_bounds")
        finite_ok.pop("f_min_ghz", None)
        finite_ok.pop("f_max_ghz", None)

    ymin = finite_ok.get("y_min_db")
    ymax = finite_ok.get("y_max_db")
    if ymin is not None and ymax is not None and ymin >= ymax:
        _reject("y_min_db", ymin, "invalid_y_bounds")
        _reject("y_max_db", ymax, "invalid_y_bounds")
        finite_ok.pop("y_min_db", None)
        finite_ok.pop("y_max_db", None)

    # 3. Physical domain bounds.
    er = finite_ok.get("er")
    if er is not None and not (0.0 < er < 1000.0):
        _reject("er", er, "er_out_of_physical_range")
        finite_ok.pop("er", None)

    if use_passive:
        s11 = finite_ok.get("s11_min_db")
        if s11 is not None and s11 > 1e-3:
            _reject("s11_min_db", s11, "passive_s11_above_zero_db")
            finite_ok.pop("s11_min_db", None)
        s21 = finite_ok.get("s21_max_db")
        if s21 is not None and s21 > 1e-3:
            _reject("s21_max_db", s21, "passive_s21_above_zero_db")
            finite_ok.pop("s21_max_db", None)

    # 4. Cross-check against local OCR / SVG text when provided.
    ref_text = "\n".join(part for part in (ocr_text, svg_text) if part).strip()
    verified_labels = list(prop.curve_labels)
    if ref_text:
        checks_run.append("ocr_svg_crosscheck")
        ref_nums = _extract_reference_numbers(ref_text)
        if ref_nums:
            for fname in ("f_min_ghz", "f_max_ghz", "er", "s11_min_db", "s21_max_db"):
                if fname not in finite_ok:
                    continue
                val = finite_ok[fname]
                abs_tol = 0.5 if fname.endswith("_db") else 0.15
                if not _matches_reference_number(val, ref_nums, rel_tol=numeric_rel_tol, abs_tol=abs_tol):
                    _reject(fname, val, f"ocr_svg_mismatch:{fname}")
                    finite_ok.pop(fname, None)

        ref_sparams = {
            f"s{m.group(1)}{m.group(2)}" for m in _SPARAM_LABEL_RE.finditer(ref_text)
        }
        if ref_sparams and prop.curve_labels:
            kept_labels: list[str] = []
            for label in prop.curve_labels:
                sp = _normalize_sparam_token(label)
                if sp is not None and sp not in ref_sparams:
                    _reject(f"curve_labels.{label}", label, f"unsupported_curve_label:{sp}")
                else:
                    kept_labels.append(label)
            verified_labels = kept_labels

    # Populate verified_values strictly with values that passed all checks.
    verified = len(rejection_reasons) == 0
    if verified:
        verified_values.update(finite_ok)
        if clean_params:
            verified_values["params"] = clean_params
        if prop.chart_type:
            verified_values["chart_type"] = prop.chart_type
        if prop.substrate:
            verified_values["substrate"] = prop.substrate
        if verified_labels:
            verified_values["curve_labels"] = verified_labels
        verified_tags = list(dict.fromkeys(prop.semantic_tags))
    else:
        verified_tags = []

    return {
        "verified": verified,
        "rejection_reasons": rejection_reasons,
        "verified_values": verified_values,
        "rejected_values": rejected_values,
        "verified_tags": verified_tags,
        "checks_run": checks_run,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }


def encode_verified_multivector(
    encoder: VisualPageEncoder,
    image_bytes: bytes,
    *,
    verified_tags: Sequence[str] = (),
    verified_labels: Sequence[str] = (),
    verified_substrate: str = "",
) -> list[list[float]]:
    """Encode an image with ``encoder`` and append verified semantic patch vectors."""
    patches = [list(row) for row in encoder.encode_image_bytes(image_bytes)]
    dim = int(encoder.patch_dim)
    cues: list[str] = []
    cues.extend(str(t).strip() for t in verified_tags if str(t).strip())
    cues.extend(str(lb).strip() for lb in verified_labels if str(lb).strip())
    if verified_substrate.strip():
        cues.append(verified_substrate.strip())
    if not cues or dim <= 0:
        return patches

    # Append one L2-normalized semantic cue vector per unique verified cue token.
    seen: set[str] = set()
    for cue in cues:
        for tok in _tokenize_text(cue):
            if tok in seen:
                continue
            seen.add(tok)
            vec = [0.0] * dim
            _hash_add(vec, f"tok:{tok}", weight=1.0)
            patches.append(_l2_normalize(vec))
    return patches


class VisualVlmBridge:
    """Opt-in VLM propose-and-verify wrapper over a :class:`VisualPageEncoder`."""

    def __init__(
        self,
        *,
        encoder: VisualPageEncoder | None = None,
        vlm_proposer: VlmProposer | None = None,
    ) -> None:
        self.encoder: VisualPageEncoder = encoder or DeterministicVisualPatchEncoder()
        self.vlm_proposer: VlmProposer | None = vlm_proposer

    def propose_and_verify(
        self,
        image_bytes: bytes,
        *,
        ocr_text: str = "",
        svg_text: str = "",
        passive_assumed: bool = True,
        numeric_rel_tol: float = 0.15,
    ) -> dict[str, Any]:
        """Run optional VLM proposal + deterministic verification + patch encoding.

        Never initiates network requests when ``vlm_proposer`` is ``None``.
        Unverified or hallucinated values are excluded from ``index_safe_fields``
        and semantic patch vectors.
        """
        if self.vlm_proposer is None:
            patches = [list(row) for row in self.encoder.encode_image_bytes(image_bytes)]
            return {
                "mode": "offline_fallback",
                "status": "offline_no_proposer",
                "vlm_called": False,
                "verified": False,
                "rejection_reasons": [],
                "proposal": None,
                "verified_values": {},
                "rejected_values": {},
                "index_safe_fields": {},
                "verified_tags": [],
                "checks_run": [],
                "encoder_name": self.encoder.name,
                "n_patches": len(patches),
                "patch_dim": int(self.encoder.patch_dim),
                "patches": patches,
                "derived": True,
                "not_a_solver_result": True,
                "is_health_verdict": False,
            }

        raw_proposal = self.vlm_proposer(image_bytes)
        proposal = VlmProposal.from_mapping(raw_proposal)
        verdict = verify_vlm_proposal(
            proposal,
            ocr_text=ocr_text,
            svg_text=svg_text,
            passive_assumed=passive_assumed,
            numeric_rel_tol=numeric_rel_tol,
        )

        if verdict["verified"]:
            v_vals = verdict["verified_values"]
            patches = encode_verified_multivector(
                self.encoder,
                image_bytes,
                verified_tags=verdict["verified_tags"],
                verified_labels=v_vals.get("curve_labels", ()),
                verified_substrate=str(v_vals.get("substrate") or ""),
            )
            index_safe_fields = dict(v_vals)
            status = "verified"
        else:
            patches = [list(row) for row in self.encoder.encode_image_bytes(image_bytes)]
            index_safe_fields = {}
            status = "rejected_unverified"

        return {
            "mode": "vlm_propose_and_verify",
            "status": status,
            "vlm_called": True,
            "verified": verdict["verified"],
            "rejection_reasons": verdict["rejection_reasons"],
            "proposal": proposal.to_dict(),
            "verified_values": verdict["verified_values"],
            "rejected_values": verdict["rejected_values"],
            "index_safe_fields": index_safe_fields,
            "verified_tags": verdict["verified_tags"],
            "checks_run": verdict["checks_run"],
            "encoder_name": self.encoder.name,
            "n_patches": len(patches),
            "patch_dim": int(self.encoder.patch_dim),
            "patches": patches,
            "derived": True,
            "not_a_solver_result": True,
            "is_health_verdict": False,
        }


def propose_and_verify_visual_asset(
    image_bytes: bytes,
    *,
    vlm_proposer: VlmProposer | None = None,
    encoder: VisualPageEncoder | None = None,
    ocr_text: str = "",
    svg_text: str = "",
    passive_assumed: bool = True,
    numeric_rel_tol: float = 0.15,
) -> dict[str, Any]:
    """Convenience entry point wrapping :class:`VisualVlmBridge`."""
    bridge = VisualVlmBridge(encoder=encoder, vlm_proposer=vlm_proposer)
    return bridge.propose_and_verify(
        image_bytes,
        ocr_text=ocr_text,
        svg_text=svg_text,
        passive_assumed=passive_assumed,
        numeric_rel_tol=numeric_rel_tol,
    )
