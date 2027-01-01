"""Instrument trace and waveform files: pure-stdlib deterministic parsers.

Supports:
- Tektronix ``.isf`` (ASCII header + IEEE 488.2 ``#<n><len>`` binary curve marker)
- LeCroy / Teledyne ``.trc`` (binary ``WAVEDESC`` header via ``struct``)
- Rohde & Schwarz ``.trc`` (ASCII frequency/value trace)
- Tektronix / Rigol ``.wfm`` (header signature detection; honest ``Level.CATALOG``)
- Spectrum Analyzer ASCII ``.spa`` (key-value header + frequency/power rows)

Raw binary waveform payloads are never dumped into searchable text. Derived
summary statistics always carry ``derived: True``, ``not_a_solver_result: True``,
and ``derived_method``.
"""

from __future__ import annotations

import math
import re
import statistics
import struct
from collections.abc import Iterable
from typing import Any

from ..contracts import AssetDraft, ExtractContext, Level
from ..textutil import text_hash
from .catalog import catalog_fields

MAX_FILE_MB = 64
_MAX_TEXT = 40_000

_FREQ_UNITS = {
    "hz": 1.0,
    "khz": 1e3,
    "mhz": 1e6,
    "ghz": 1e9,
    "thz": 1e12,
}
_FREQ_VAL_UNIT_RE = re.compile(
    r"([-+]?(?:\d+\.?\d*|\.\d+)(?:[eEdD][-+]?\d+)?)\s*(hz|khz|mhz|ghz|thz)?",
    re.IGNORECASE,
)
_ISF_MARKER_RE = re.compile(rb"#([1-9])(\d+)")
_ISF_KV_RE = re.compile(r'([A-Za-z0-9_]+)\s+(?:"([^"]*)"|([^;\r\n]+))')
_TEK_WFM_MAGIC_RE = re.compile(rb"WFM#00[123]")


def _to_float(token: str) -> float:
    return float(token.replace("D", "E").replace("d", "e"))


def _parse_freq_hz(raw: str, default_unit: str = "hz") -> float | None:
    m = _FREQ_VAL_UNIT_RE.search(raw.strip())
    if not m:
        return None
    try:
        val = _to_float(m.group(1))
    except ValueError:
        return None
    unit = (m.group(2) or default_unit).lower()
    out = val * _FREQ_UNITS.get(unit, 1.0)
    return out if math.isfinite(out) else None


def _clean_cstr(data: bytes) -> str:
    return data.split(b"\x00", 1)[0].decode("ascii", errors="replace").strip()


def _parse_isf(raw: bytes) -> dict[str, Any]:
    """Parse Tektronix ``.isf`` ASCII header preceding ``#<n><len>`` binary block."""
    # Locate CURVE #<n><len> or bare #<n><len> marker
    curve_pos = raw.find(b":CURVE ")
    if curve_pos < 0:
        curve_pos = raw.find(b"CURVE ")
    if curve_pos >= 0:
        header_bytes = raw[:curve_pos]
        tail = raw[curve_pos:]
    else:
        marker = _ISF_MARKER_RE.search(raw[:8192])
        if not marker:
            raise ValueError("Tektronix .isf file missing #<n><len> binary curve marker")
        header_bytes = raw[:marker.start()]
        tail = raw[marker.start():]

    header_text = header_bytes.decode("ascii", errors="replace")
    if not any(k in header_text.upper() for k in ("WFMPRE", "WFMOUTPRE", "NR_PT", "XINCR", "YMULT")):
        raise ValueError("Tektronix .isf file missing recognizable waveform preamble keywords")

    # Strip leading :WFMPRE: / :WFMOUTPRE: prefixes
    cleaned = re.sub(r":?WFM(?:OUT)?PRE:", ";", header_text, flags=re.IGNORECASE)
    meta: dict[str, Any] = {}
    wanted = {
        "NR_PT": int,
        "XINCR": float,
        "XZERO": float,
        "XUNIT": str,
        "YMULT": float,
        "YOFF": float,
        "YZERO": float,
        "YUNIT": str,
        "WFID": str,
        "PT_FMT": str,
        "BYT_NR": int,
        "BIT_NR": int,
        "ENC": str,
        "BN_FMT": str,
        "BYT_OR": str,
    }
    for segment in cleaned.split(";"):
        seg = segment.strip()
        if not seg:
            continue
        m = _ISF_KV_RE.match(seg)
        if not m:
            continue
        key = m.group(1).upper()
        if key not in wanted:
            continue
        val_str = (m.group(2) if m.group(2) is not None else m.group(3)).strip()
        caster = wanted[key]
        try:
            meta[key] = caster(_to_float(val_str)) if caster is int else (
                _to_float(val_str) if caster is float else val_str
            )
        except ValueError:
            meta[key] = val_str

    marker = _ISF_MARKER_RE.search(tail[:128])
    payload_bytes = 0
    if marker:
        ndigits = int(marker.group(1))
        count_bytes = marker.group(2)[:ndigits]
        if len(count_bytes) == ndigits and count_bytes.isdigit():
            payload_bytes = int(count_bytes)

    return {
        "format": "Tektronix ISF (.isf)",
        "level": Level.PARSED,
        "parse_depth": "header_parsed",
        "header": meta,
        "payload_bytes": payload_bytes,
    }


def _parse_lecroy_wavedesc(raw: bytes) -> dict[str, Any]:
    """Safely unpack a LeCroy / Teledyne binary ``WAVEDESC`` header."""
    pos = raw[:256].find(b"WAVEDESC")
    if pos < 0:
        raise ValueError("Not a LeCroy WAVEDESC .trc file")
    if len(raw) < pos + 188:
        raise ValueError("LeCroy WAVEDESC header is truncated")

    # COMM_ORDER at offset 34 (2 bytes): 0 = HIFIRST (big-endian), 1 = LOFIRST (little-endian).
    # Accept both little-endian 1 (\x01\x00) and big-endian 1 (\x00\x01) as LOFIRST; 0 (\x00\x00) is HIFIRST.
    order_bytes = raw[pos + 34:pos + 36]
    endian = "<" if order_bytes in (b"\x01\x00", b"\x00\x01") else ">"

    header: dict[str, Any] = {
        "template_name": _clean_cstr(raw[pos:pos + 16]),
        "comm_order": "LOFIRST" if endian == "<" else "HIFIRST",
    }
    comm_type = struct.unpack_from(f"{endian}H", raw, pos + 32)[0]
    header["comm_type"] = "word" if comm_type == 1 else "byte"

    if len(raw) >= pos + 92:
        header["INSTRUMENT_NAME"] = _clean_cstr(raw[pos + 76:pos + 92])
    if len(raw) >= pos + 112:
        trace_label = _clean_cstr(raw[pos + 96:pos + 112])
        if trace_label:
            header["TRACE_LABEL"] = trace_label
    if len(raw) >= pos + 120:
        header["WAVE_ARRAY_COUNT"] = struct.unpack_from(f"{endian}I", raw, pos + 116)[0]
    if len(raw) >= pos + 164:
        vg, vo = struct.unpack_from(f"{endian}ff", raw, pos + 156)
        if math.isfinite(vg):
            header["VERTICAL_GAIN"] = vg
        if math.isfinite(vo):
            header["VERTICAL_OFFSET"] = vo
    if len(raw) >= pos + 188:
        hi = struct.unpack_from(f"{endian}f", raw, pos + 176)[0]
        ho = struct.unpack_from(f"{endian}d", raw, pos + 180)[0]
        if math.isfinite(hi):
            header["HORIZ_INTERVAL"] = hi
        if math.isfinite(ho):
            header["HORIZ_OFFSET"] = ho
    if len(raw) >= pos + 244:
        vertunit = _clean_cstr(raw[pos + 196:pos + 244])
        if vertunit:
            header["VERTUNIT"] = vertunit
    if len(raw) >= pos + 292:
        horunit = _clean_cstr(raw[pos + 244:pos + 292])
        if horunit:
            header["HORUNIT"] = horunit

    return {
        "format": "LeCroy WAVEDESC (.trc)",
        "level": Level.PARSED,
        "parse_depth": "header_parsed",
        "header": header,
    }


def _parse_ascii_trace(text: str, format_name: str, require_sa_header: bool = False) -> dict[str, Any]:
    """Parse R&S ASCII ``.trc`` or Spectrum Analyzer ASCII ``.spa``."""
    header: dict[str, Any] = {}
    rows: list[tuple[float, float]] = []
    freq_unit_hint = "hz"
    saw_header = False

    sa_keys = {
        "center": "center_hz",
        "cf": "center_hz",
        "center freq": "center_hz",
        "span": "span_hz",
        "start": "start_hz",
        "start freq": "start_hz",
        "stop": "stop_hz",
        "stop freq": "stop_hz",
        "rbw": "rbw_hz",
        "vbw": "vbw_hz",
        "ref": "ref_level",
        "reflvl": "ref_level",
        "ref level": "ref_level",
        "reference": "ref_level",
        "unit": "unit",
        "yunit": "unit",
        "y-unit": "unit",
        "xunit": "x_unit",
        "x-unit": "x_unit",
        "sweep": "sweep",
        "swt": "sweep",
        "type": "type",
        "version": "version",
        "date": "date",
        "instrument": "instrument",
        "atten": "atten",
        "points": "points",
    }

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith(("#", "!")):
            line = line.lstrip("#! ").strip()
            if not line:
                continue

        # Try numeric data row first (2+ numeric columns separated by whitespace, ;, or ,)
        toks = [t for t in re.split(r"[\s,;]+", line) if t]
        if len(toks) >= 2:
            try:
                f_val = _to_float(toks[0])
                p_val = _to_float(toks[1])
                if math.isfinite(f_val) and math.isfinite(p_val):
                    rows.append((f_val, p_val))
                    continue
            except ValueError:
                pass

        # Key-value header line
        kv_match = None
        for sep in (":", "=", ";"):
            if sep in line:
                k, v = line.split(sep, 1)
                if k.strip():
                    kv_match = (k.strip(), v.strip())
                    break
        if kv_match is None and len(toks) >= 2:
            kv_match = (toks[0], " ".join(toks[1:]))
        if kv_match is None:
            continue

        k_raw, v_raw = kv_match
        k_norm = re.sub(r"\s+", " ", k_raw.strip().lower())
        if k_norm in sa_keys:
            saw_header = True
            dest = sa_keys[k_norm]
            if dest.endswith("_hz"):
                hz = _parse_freq_hz(v_raw)
                if hz is not None:
                    header[dest] = hz
            elif dest == "x_unit":
                header[dest] = v_raw[:32]
                if v_raw.strip().lower() in _FREQ_UNITS:
                    freq_unit_hint = v_raw.strip().lower()
            elif dest == "ref_level":
                m = _FREQ_VAL_UNIT_RE.search(v_raw)
                header[dest] = _to_float(m.group(1)) if m else v_raw[:60]
            else:
                header[dest] = v_raw[:120]

    if not rows and not (saw_header and not require_sa_header):
        raise ValueError(f"{format_name} contains no recognizable trace rows")
    if require_sa_header and not saw_header and len(rows) < 2:
        raise ValueError(f"{format_name} contains no recognizable SA header or trace rows")

    mult = _FREQ_UNITS.get(freq_unit_hint, 1.0)
    freqs_hz = [f * mult for f, _ in rows]
    powers = [p for _, p in rows]

    result: dict[str, Any] = {
        "format": format_name,
        "level": Level.PARSED,
        "parse_depth": "header_parsed",
        "header": header,
        "n_points": len(rows),
    }

    if rows:
        peak_idx = max(range(len(powers)), key=lambda i: powers[i])
        result["metrics"] = {
            "derived": True,
            "not_a_solver_result": True,
            "derived_method": "peak argmax and median power across recorded ASCII trace rows",
            "peak_freq_hz": round(freqs_hz[peak_idx], 4),
            "peak_power": round(powers[peak_idx], 4),
            "noise_floor_median": round(statistics.median(powers), 4),
        }
    return result


def _inspect_wfm(raw: bytes) -> dict[str, Any]:
    """Detect Tektronix / Rigol binary ``.wfm`` signature without guessing floats."""
    if not raw:
        raise ValueError("Empty .wfm file")
    head = raw[:64]
    tek_match = _TEK_WFM_MAGIC_RE.search(head)
    if tek_match:
        sig = tek_match.group(0).decode("ascii")
        return {
            "format": f"Tektronix WFM ({sig})",
            "level": Level.CATALOG,
            "parse_depth": "header_catalog",
            "header": {
                "vendor": "Tektronix",
                "signature": sig,
                "recognized": True,
                "note": "proprietary binary waveform format; header signature detected, samples not decoded",
            },
        }
    if b"TEK" in head[:16].upper():
        return {
            "format": "Tektronix WFM",
            "level": Level.CATALOG,
            "parse_depth": "header_catalog",
            "header": {
                "vendor": "Tektronix",
                "signature": "TEK",
                "recognized": True,
                "note": "proprietary binary waveform format; header signature detected, samples not decoded",
            },
        }
    if head.startswith(b"\x01\x00") or b"RIGOL" in head.upper():
        sig = "RIGOL" if b"RIGOL" in head.upper() else "0100"
        return {
            "format": "Rigol WFM",
            "level": Level.CATALOG,
            "parse_depth": "header_catalog",
            "header": {
                "vendor": "Rigol",
                "signature": sig,
                "recognized": True,
                "note": "proprietary binary waveform format; header signature detected, samples not decoded",
            },
        }
    return {
        "format": "Unknown binary waveform (.wfm)",
        "level": Level.CATALOG,
        "parse_depth": "header_catalog",
        "header": {
            "vendor": "unknown",
            "signature": "",
            "recognized": False,
            "note": "unrecognized .wfm header signature; cataloged without decoding",
        },
    }


def parse_instrument_bytes(raw: bytes, ext: str) -> dict[str, Any]:
    """Dispatch an instrument trace file by extension and content."""
    if not raw:
        raise ValueError(f"Empty .{ext.lower().lstrip('.')} instrument trace file")
    ext_l = ext.lower().lstrip(".")
    if ext_l == "isf":
        return _parse_isf(raw)
    if ext_l == "trc":
        if b"WAVEDESC" in raw[:256]:
            return _parse_lecroy_wavedesc(raw)
        from ..textutil import decode_touchstone_bytes, has_binary_nul

        if has_binary_nul(raw[:4096]):
            raise ValueError("Binary .trc file does not contain a LeCroy WAVEDESC header")
        return _parse_ascii_trace(decode_touchstone_bytes(raw), "R&S ASCII trace (.trc)")
    if ext_l == "wfm":
        return _inspect_wfm(raw)
    if ext_l == "spa":
        from ..textutil import decode_touchstone_bytes, has_binary_nul

        if has_binary_nul(raw[:4096]):
            raise ValueError("Spectrum analyzer .spa file contains binary data")
        return _parse_ascii_trace(
            decode_touchstone_bytes(raw),
            "Spectrum Analyzer ASCII (.spa)",
            require_sa_header=False,
        )
    raise ValueError(f"Unsupported instrument trace extension: .{ext_l}")


class InstrumentTraceConnector:
    id = "instrument_trace"
    version = "1"
    extensions = ("isf", "trc", "wfm", "spa")

    def extract(self, ctx: ExtractContext) -> Iterable[AssetDraft]:
        rec = ctx.file
        if rec.size > MAX_FILE_MB << 20:
            raise ValueError(f"Instrument trace file exceeds {MAX_FILE_MB} MB parse limit")
        raw = ctx.read_bytes(limit=(MAX_FILE_MB << 20))
        parsed = parse_instrument_bytes(raw, rec.ext)

        base = catalog_fields(rec)
        header = parsed.get("header") or {}
        metrics = parsed.get("metrics")
        level = parsed["level"]

        parts: list[str] = [rec.name, parsed["format"]]
        for key in ("WFID", "INSTRUMENT_NAME", "TRACE_LABEL", "vendor", "signature", "note", "instrument", "type"):
            if header.get(key):
                parts.append(str(header[key]))
        if metrics:
            parts.append(f"peak {metrics['peak_power']} at {metrics['peak_freq_hz']} Hz")
            parts.append(f"noise floor {metrics['noise_floor_median']}")
        search_text = "\n".join(dict.fromkeys(p for p in parts if p))[:_MAX_TEXT]

        fields: dict[str, Any] = {
            **base,
            "format": parsed["format"],
            "header": header,
        }
        if "parse_depth" in parsed:
            fields["parse_depth"] = parsed["parse_depth"]
        if "payload_bytes" in parsed:
            fields["payload_bytes"] = parsed["payload_bytes"]
        if "n_points" in parsed:
            fields["n_points"] = parsed["n_points"]
        if metrics:
            fields["derived"] = True
            fields["not_a_solver_result"] = True
            fields["derived_method"] = metrics["derived_method"]
            fields["metrics"] = metrics
            fields["peak_freq_hz"] = metrics["peak_freq_hz"]
            fields["peak_power"] = metrics["peak_power"]
            fields["noise_floor_median"] = metrics["noise_floor_median"]

        yield AssetDraft(
            kind="instrument_trace",
            title=rec.name,
            locator="root",
            text=search_text,
            fields=fields,
            tags=["instrument", "instrument_trace", rec.ext.lower()],
            level=level,
            method="deterministic",
            evidence={"text_sha256": text_hash(search_text), "parser": f"instrument_{rec.ext.lower()}"},
        )
