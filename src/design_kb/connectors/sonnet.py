"""Sonnet EM project files (``.son``): zero-license pure-text deterministic parser.

Sonnet planar EM project files are ASCII/UTF-8 keyword texts describing the
simulation box, dielectric and metalization stackup, frequency sweeps, and
ports. Nothing here launches Sonnet or computes physics. Binary or
unrecognized/corrupt files raise ``ValueError`` cleanly so the pipeline records
the failure honestly.
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Iterable
from typing import Any

from ..contracts import AssetDraft, ExtractContext, Level
from ..textutil import text_hash
from .catalog import catalog_fields

MAX_FILE_MB = 32
MAX_ITEMS = 500
_MAX_TEXT = 40_000

_SONNET_HEADER_KEYWORDS = frozenset({
    "FTYP", "VER", "BOX", "DIM", "DIE", "DIEL", "MET", "TECHLAY",
    "FREQ", "ABS", "SWEEP", "POR", "NUM", "GEO", "HDR", "VAR",
})
_TOKEN_NUM_RE = re.compile(r"^[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?$")


def _maybe_num(token: str) -> int | float | str:
    if not _TOKEN_NUM_RE.match(token):
        return token
    if not any(ch in token for ch in ".eE"):
        return int(token)
    return float(token)


def _split_tokens(line: str) -> list[str]:
    try:
        return shlex.split(line, posix=True)
    except ValueError:
        return line.split()


def parse_sonnet_text(text: str) -> dict[str, Any]:
    """Deterministically parse key sections of a Sonnet ``.son`` EM project text.

    Extracts:
    - ``header``: ``FTYP`` / ``VER`` / ``DIM`` metadata
    - ``box``: ``BOX`` dimensions / layer count / cell counts
    - ``dielectrics``: ``DIE`` / ``DIEL`` layer records
    - ``metals``: ``MET`` / ``TECHLAY`` metalization records
    - ``sweeps``: ``FREQ`` / ``ABS`` / ``SWEEP`` frequency sweep records
    - ``ports``: ``POR`` / ``NUM`` port definitions

    Raises ``ValueError`` if the text does not contain recognizable Sonnet
    project keywords.
    """
    if "\x00" in text[:4096]:
        raise ValueError("Sonnet file could not be read: contains binary data")

    header: dict[str, Any] = {}
    box: dict[str, Any] | None = None
    dielectrics: list[dict[str, Any]] = []
    metals: list[dict[str, Any]] = []
    sweeps: list[dict[str, Any]] = []
    ports: list[dict[str, Any]] = []
    saw_keyword = False

    pending_port: dict[str, Any] | None = None

    def _flush_port() -> None:
        nonlocal pending_port
        if pending_port is not None and len(ports) < MAX_ITEMS:
            ports.append(pending_port)
        pending_port = None

    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(("!", "#", "//")):
            continue
        tokens = _split_tokens(line)
        if not tokens:
            continue
        kw = tokens[0].upper()
        args = tokens[1:]
        if kw in _SONNET_HEADER_KEYWORDS:
            saw_keyword = True

        if kw == "FTYP" and args:
            header["file_type"] = " ".join(args)[:120]
        elif kw == "VER" and args:
            header["version"] = args[0][:60]
        elif kw == "DIM" and args:
            header["dim"] = " ".join(args)[:120]
            it = iter(args)
            for k in it:
                ku = k.upper()
                if ku in ("FREQ", "LNG", "IND", "CAP", "RES", "COND", "ANG"):
                    nxt = next(it, None)
                    if nxt:
                        header[f"unit_{ku.lower()}"] = nxt
        elif kw == "BOX" and args:
            nums = [_maybe_num(tok) for tok in args]
            entry: dict[str, Any] = {"raw": " ".join(args)[:200]}
            if len(nums) >= 1:
                entry["n_dielectric_layers"] = nums[0]
            if len(nums) >= 3:
                entry["width"] = nums[1]
                entry["length"] = nums[2]
            if len(nums) >= 5:
                entry["cells_x"] = nums[3]
                entry["cells_y"] = nums[4]
            box = entry
        elif kw in ("DIE", "DIEL") and args and len(dielectrics) < MAX_ITEMS:
            name = args[0][:120]
            rest = [_maybe_num(tok) for tok in args[1:]]
            die: dict[str, Any] = {"name": name}
            if len(rest) >= 1:
                die["thickness"] = rest[0]
            if len(rest) >= 2:
                die["er"] = rest[1]
            if len(rest) >= 3:
                die["mur"] = rest[2]
            if len(rest) >= 4:
                die["tand"] = rest[3]
            if len(rest) >= 5:
                die["sigma"] = rest[4]
            dielectrics.append(die)
        elif kw == "MET" and args and len(metals) < MAX_ITEMS:
            name = args[0][:120]
            rest = [_maybe_num(tok) for tok in args[1:]]
            met: dict[str, Any] = {"name": name, "kind": "metal"}
            if len(rest) >= 1:
                met["level_or_type"] = rest[0]
            if len(rest) >= 2:
                met["sheet_res_or_param"] = rest[1]
            if len(rest) >= 3:
                met["thickness"] = rest[2]
            metals.append(met)
        elif kw == "TECHLAY" and args and len(metals) < MAX_ITEMS:
            met = {"name": args[0][:120], "kind": "techlay", "raw": " ".join(args[1:])[:200]}
            metals.append(met)
        elif kw in ("FREQ", "ABS", "SWEEP") and len(sweeps) < MAX_ITEMS:
            sw: dict[str, Any] = {"type": kw}
            if args:
                parsed = [_maybe_num(tok) for tok in args]
                sw["raw"] = " ".join(args)[:200]
                if len(parsed) >= 1 and isinstance(parsed[0], (int, float)):
                    sw["start"] = parsed[0]
                    if len(parsed) >= 2 and isinstance(parsed[1], (int, float)):
                        sw["stop"] = parsed[1]
                    if len(parsed) >= 3 and isinstance(parsed[2], (int, float)):
                        sw["step_or_points"] = parsed[2]
                elif len(parsed) >= 2 and isinstance(parsed[1], (int, float)):
                    sw["subtype"] = str(parsed[0])
                    sw["start"] = parsed[1]
                    if len(parsed) >= 3 and isinstance(parsed[2], (int, float)):
                        sw["stop"] = parsed[2]
                    if len(parsed) >= 4 and isinstance(parsed[3], (int, float)):
                        sw["step_or_points"] = parsed[3]
            sweeps.append(sw)
        elif kw == "POR":
            _flush_port()
            pending_port = {"type": args[0][:40] if args else "STD"}
            if len(args) >= 2:
                pending_port["raw"] = " ".join(args[1:])[:160]
        elif kw == "NUM" and args:
            port_num = _maybe_num(args[0])
            if pending_port is not None:
                pending_port["number"] = port_num
                if len(args) >= 2:
                    pending_port["params"] = " ".join(args[1:])[:160]
                _flush_port()
            elif len(ports) < MAX_ITEMS:
                ports.append({"number": port_num, "raw": " ".join(args[1:])[:160]})

    _flush_port()

    if not saw_keyword:
        raise ValueError("Sonnet file could not be read: no recognizable Sonnet keywords found")

    return {
        "header": header,
        "box": box,
        "dielectrics": dielectrics,
        "metals": metals,
        "sweeps": sweeps,
        "ports": ports,
    }


class SonnetConnector:
    id = "sonnet"
    version = "1"
    extensions = ("son",)

    def extract(self, ctx: ExtractContext) -> Iterable[AssetDraft]:
        rec = ctx.file
        if rec.size > MAX_FILE_MB << 20:
            raise ValueError(f"Sonnet file exceeds {MAX_FILE_MB} MB static parse limit")
        raw = ctx.read_bytes(limit=(MAX_FILE_MB << 20))
        from ..textutil import decode_touchstone_bytes, has_binary_nul

        if has_binary_nul(raw[:4096]):
            raise ValueError("Sonnet file could not be read: binary or corrupt content")
        text = decode_touchstone_bytes(raw)
        parsed = parse_sonnet_text(text)

        base = catalog_fields(rec)
        header = parsed["header"]
        box = parsed["box"]
        dielectrics = parsed["dielectrics"]
        metals = parsed["metals"]
        sweeps = parsed["sweeps"]
        ports = parsed["ports"]

        parts: list[str] = [rec.name]
        if header.get("file_type"):
            parts.append(str(header["file_type"]))
        if header.get("version"):
            parts.append(f"Sonnet {header['version']}")
        if box:
            parts.append(f"BOX {box.get('width', '')} x {box.get('length', '')}".strip())
        parts.extend(d["name"] for d in dielectrics if d.get("name"))
        parts.extend(m["name"] for m in metals if m.get("name"))
        parts.extend(f"sweep {s.get('type')} {s.get('raw', '')}".strip() for s in sweeps)
        parts.extend(f"port {p.get('number', '')}".strip() for p in ports)
        search_text = "\n".join(dict.fromkeys(p for p in parts if p))[:_MAX_TEXT]

        fields: dict[str, Any] = {
            **base,
            "format": "Sonnet EM project",
            **({"sonnet_version": header["version"]} if header.get("version") else {}),
            **({"header": header} if header else {}),
            **({"box": box} if box else {}),
            "dielectrics": dielectrics,
            "metals": metals,
            "sweeps": sweeps,
            "ports": ports,
            "n_dielectrics": len(dielectrics),
            "n_metals": len(metals),
            "n_sweeps": len(sweeps),
            "n_ports": len(ports),
            "read_from": "static text parse (no Sonnet license required)",
        }

        yield AssetDraft(
            kind="em_project",
            title=rec.name,
            locator="root",
            text=search_text,
            fields=fields,
            tags=["em_project", "sonnet", "static"],
            level=Level.PARSED,
            method="deterministic",
            evidence={"text_sha256": text_hash(search_text), "parser": "sonnet_static"},
        )
