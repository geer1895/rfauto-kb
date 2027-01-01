"""IBIS behavioral I/O buffer specification files (``.ibs``): pure-stdlib parser.

Parses top-level metadata, ``[Package]``, ``[Pin]``, ``[Diff Pin]``, and
``[Model]`` headers deterministically without requiring any EDA tool. Binary
or non-IBIS files raise ``ValueError`` cleanly.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

from ..contracts import AssetDraft, ExtractContext, Level
from ..textutil import text_hash
from .catalog import catalog_fields

MAX_FILE_MB = 32
MAX_PIN_SAMPLES = 100
MAX_MODELS = 200
_MAX_TEXT = 40_000

_SECTION_RE = re.compile(r"^\[([^\]]+)\]\s*(.*)$")
_IBIS_HEADER_KEYS = frozenset({
    "ibis ver", "file name", "component", "manufacturer", "pin", "model",
})
_SI_SCALE = {
    "T": 1e12,
    "G": 1e9,
    "M": 1e6,
    "k": 1e3,
    "m": 1e-3,
    "u": 1e-6,
    "n": 1e-9,
    "p": 1e-12,
    "f": 1e-15,
}
_VAL_SI_RE = re.compile(r"^([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)([TGMkmunpf])?")


def _parse_ibis_number(token: str) -> float | None:
    tok = token.strip()
    if not tok or tok.upper() in ("NA", "NC", "GND", "POWER"):
        return None
    m = _VAL_SI_RE.match(tok)
    if not m:
        return None
    try:
        val = float(m.group(1))
    except ValueError:
        return None
    suffix = m.group(2)
    return val * _SI_SCALE[suffix] if suffix else val


def _strip_comment(line: str, comment_char: str) -> str:
    idx = line.find(comment_char)
    return line if idx < 0 else line[:idx]


def parse_ibis_text(text: str) -> dict[str, Any]:
    """Deterministically parse an IBIS ``.ibs`` file."""
    if "\x00" in text[:4096]:
        raise ValueError("IBIS file could not be read: contains binary data")

    comment_char = "|"
    header: dict[str, Any] = {}
    notes_lines: list[str] = []
    package: dict[str, dict[str, Any]] = {}
    pins_sample: list[dict[str, Any]] = []
    pin_count = 0
    diff_pins_sample: list[dict[str, Any]] = []
    diff_pin_count = 0
    models: list[dict[str, Any]] = []
    saw_ibis = False

    section = ""
    current_model: dict[str, Any] | None = None

    def _flush_model() -> None:
        nonlocal current_model
        if current_model is not None and len(models) < MAX_MODELS:
            models.append(current_model)
        current_model = None

    for raw in text.splitlines():
        if raw.lstrip().lower().startswith("[comment char]"):
            rest = raw.lstrip()[len("[comment char]"):].strip()
            if rest:
                comment_char = rest[0]
            continue

        clean = _strip_comment(raw, comment_char).strip()
        if not clean:
            continue

        sec_match = _SECTION_RE.match(clean)
        if sec_match:
            sec_name = sec_match.group(1).strip()
            sec_arg = sec_match.group(2).strip()
            sec_low = sec_name.lower()

            if sec_low in _IBIS_HEADER_KEYS:
                saw_ibis = True

            # Sub-sections inside [Model] stay attached to current_model
            if sec_low in (
                "rising waveform", "falling waveform",
                "pulldown", "pullup", "gnd clamp", "power clamp",
                "ramp", "voltage range", "temperature range",
                "model spec", "receiver thresholds", "external model",
            ) and current_model is not None:
                section = f"model:{sec_low}"
                continue

            if sec_low == "model":
                _flush_model()
                current_model = {"name": sec_arg[:120]}
                section = "model"
                continue

            if sec_low == "ibis ver":
                header["ibis_ver"] = sec_arg[:40]
                section = ""
            elif sec_low == "file name":
                header["file_name"] = sec_arg[:160]
                section = ""
            elif sec_low == "component":
                header["component"] = sec_arg[:160]
                section = ""
            elif sec_low == "manufacturer":
                header["manufacturer"] = sec_arg[:160]
                section = ""
            elif sec_low == "date":
                header["date"] = sec_arg[:80]
                section = ""
            elif sec_low == "notes":
                section = "notes"
                if sec_arg:
                    notes_lines.append(sec_arg)
            elif sec_low == "package":
                section = "package"
            elif sec_low == "pin":
                section = "pin"
            elif sec_low == "diff pin":
                section = "diff_pin"
            else:
                if sec_low == "end":
                    _flush_model()
                section = sec_low
            continue

        if section == "notes":
            if len(notes_lines) < 100:
                notes_lines.append(clean)
        elif section == "package":
            toks = clean.split()
            if len(toks) >= 2 and toks[0].lower() in ("r_pkg", "l_pkg", "c_pkg"):
                key = toks[0]
                entry: dict[str, Any] = {"raw": " ".join(toks[1:4])}
                for label, tok in zip(("typ", "min", "max"), toks[1:4], strict=False):
                    num = _parse_ibis_number(tok)
                    entry[label] = num if num is not None else tok
                package[key] = entry
        elif section == "pin":
            toks = clean.split()
            if len(toks) >= 3:
                # Skip column header row if encountered
                if toks[0].lower() == "signal_name":
                    continue
                pin_count += 1
                if len(pins_sample) < MAX_PIN_SAMPLES:
                    item: dict[str, Any] = {
                        "pin": toks[0][:40],
                        "signal_name": toks[1][:80],
                        "model_name": toks[2][:80],
                    }
                    if len(toks) >= 6:
                        item["R_pin"] = toks[3][:24]
                        item["L_pin"] = toks[4][:24]
                        item["C_pin"] = toks[5][:24]
                    pins_sample.append(item)
        elif section == "diff_pin":
            toks = clean.split()
            if len(toks) >= 2:
                if toks[0].lower() == "inv_pin":
                    continue
                diff_pin_count += 1
                if len(diff_pins_sample) < MAX_PIN_SAMPLES:
                    item = {
                        "pin": toks[0][:40],
                        "inv_pin": toks[1][:40],
                    }
                    if len(toks) >= 3:
                        item["vdiff"] = toks[2][:24]
                    if len(toks) >= 4:
                        item["tdelay_typ"] = toks[3][:24]
                    diff_pins_sample.append(item)
        elif section == "model" and current_model is not None:
            toks = clean.replace("=", " ").split()
            if len(toks) >= 2:
                kl = toks[0].lower()
                if kl == "model_type":
                    current_model["Model_type"] = toks[1][:60]
                elif kl == "c_comp":
                    c_entry: dict[str, Any] = {}
                    for label, tok in zip(("typ", "min", "max"), toks[1:4], strict=False):
                        num = _parse_ibis_number(tok)
                        c_entry[label] = num if num is not None else tok
                    current_model["C_comp"] = c_entry
                elif kl == "rref":
                    num = _parse_ibis_number(toks[1])
                    current_model["Rref"] = num if num is not None else toks[1]
                elif kl == "vref":
                    num = _parse_ibis_number(toks[1])
                    current_model["Vref"] = num if num is not None else toks[1]
                elif kl == "r_fixture":
                    num = _parse_ibis_number(toks[1])
                    current_model["R_fixture"] = num if num is not None else toks[1]
                elif kl == "v_fixture":
                    num = _parse_ibis_number(toks[1])
                    current_model["V_fixture"] = num if num is not None else toks[1]
        elif section in ("model:rising waveform", "model:falling waveform") and current_model is not None:
            toks = clean.replace("=", " ").split()
            if len(toks) >= 2:
                kl = toks[0].lower()
                if kl == "r_fixture":
                    num = _parse_ibis_number(toks[1])
                    current_model.setdefault("R_fixture", num if num is not None else toks[1])
                elif kl == "v_fixture":
                    num = _parse_ibis_number(toks[1])
                    current_model.setdefault("V_fixture", num if num is not None else toks[1])

    _flush_model()

    if not saw_ibis:
        raise ValueError("IBIS file could not be read: no recognizable IBIS keywords found")

    if notes_lines:
        header["notes"] = "\n".join(notes_lines)[:2000]

    return {
        "header": header,
        "package": package,
        "pin_count": pin_count,
        "pins_sample": pins_sample,
        "diff_pin_count": diff_pin_count,
        "diff_pins_sample": diff_pins_sample,
        "models": models,
    }


class IbisConnector:
    id = "ibis"
    version = "1"
    extensions = ("ibs",)

    def extract(self, ctx: ExtractContext) -> Iterable[AssetDraft]:
        rec = ctx.file
        if rec.size > MAX_FILE_MB << 20:
            raise ValueError(f"IBIS file exceeds {MAX_FILE_MB} MB parse limit")
        raw = ctx.read_bytes(limit=(MAX_FILE_MB << 20))
        from ..textutil import decode_touchstone_bytes, has_binary_nul

        if has_binary_nul(raw[:4096]):
            raise ValueError("IBIS file could not be read: binary or corrupt content")
        text = decode_touchstone_bytes(raw)
        parsed = parse_ibis_text(text)

        base = catalog_fields(rec)
        header = parsed["header"]
        models = parsed["models"]

        parts: list[str] = [rec.name, "IBIS model"]
        for key in ("ibis_ver", "component", "manufacturer", "file_name", "date", "notes"):
            if header.get(key):
                parts.append(str(header[key]))
        parts.extend(
            f"Model {m['name']} {m.get('Model_type', '')}".strip()
            for m in models
            if m.get("name")
        )
        parts.extend(
            p["signal_name"] for p in parsed["pins_sample"][:40] if p.get("signal_name")
        )
        search_text = "\n".join(dict.fromkeys(p for p in parts if p))[:_MAX_TEXT]

        fields: dict[str, Any] = {
            **base,
            "format": "IBIS (.ibs)",
            **({"ibis_ver": header["ibis_ver"]} if header.get("ibis_ver") else {}),
            **({"component": header["component"]} if header.get("component") else {}),
            **({"manufacturer": header["manufacturer"]} if header.get("manufacturer") else {}),
            **({"file_name": header["file_name"]} if header.get("file_name") else {}),
            **({"date": header["date"]} if header.get("date") else {}),
            **({"notes": header["notes"]} if header.get("notes") else {}),
            "package": parsed["package"],
            "pin_count": parsed["pin_count"],
            "pins_sample": parsed["pins_sample"],
            "diff_pin_count": parsed["diff_pin_count"],
            "diff_pins_sample": parsed["diff_pins_sample"],
            "models": models,
            "n_models": len(models),
        }

        yield AssetDraft(
            kind="ibis_model",
            title=rec.name,
            locator="root",
            text=search_text,
            fields=fields,
            tags=["ibis", "ibis_model", "signal_integrity"],
            level=Level.PARSED,
            method="deterministic",
            evidence={"text_sha256": text_hash(search_text), "parser": "ibis_static"},
        )
