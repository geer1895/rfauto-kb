"""CST Studio Suite files: static text parsing and honest registration without a CST runtime.

What is parsed deterministically without running CST:

- ``.par``: parameter name/value tables.
- ``.mcs`` and text ``.mod``: CST VBA history/macro scripts (materials, components,
  ports, frequency range, parameter calls).
- ``.cst``, ``.mws``, ``.sig`` and binary ``.mod``: registered as ``em_project``
  at level 0/1 with any sibling folder hints (``Model/``, ``Result/``, ``Export/``)
  and an explicit note that reading live geometry/results requires CST Studio Suite.
  Exported Touchstone, CSV and ASCII tables are handled by their own connectors.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from ..contracts import AssetDraft, ExtractContext, Level
from ..textutil import text_hash
from .catalog import catalog_fields

_MAX_TEXT_BYTES = 16 << 20
_PAR_LINE = re.compile(r"^\s*([A-Za-z_][\w.]*)\s*=\s*(.+?)\s*(?:'(.*))?$")
_WITH_BLOCK = re.compile(r"(?im)^\s*With\s+([A-Za-z_][\w.]*)")
_NAME_PROP = re.compile(r'(?im)^\s*\.Name\s+"([^"]+)"')
_COMP_PROP = re.compile(r'(?im)^\s*\.Component\s+"([^"]+)"')
_FREQ_RANGE = re.compile(r"(?im)FrequencyRange\s+\"?([^\s,\"]+)\"?\s*,\s*\"?([^\s,\"]+)\"?")
_STORE_PARAM = re.compile(r'(?im)(?:StoreParameter|MakeSureParameterExists)\s*\(?\s*"([^"]+)"\s*,\s*"?([^",\)]+)"?')


def _looks_binary(data: bytes) -> bool:
    return b"\x00" in data[:4096]


def _parse_par(text: str) -> dict[str, Any]:
    params: dict[str, str] = {}
    comments: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith(("'", "//", "#")):
            comments.append(line.lstrip("'/# ").strip())
            continue
        match = _PAR_LINE.match(line)
        if match:
            name, value, note = match.groups()
            params[name] = value.strip()
            if note:
                comments.append(f"{name}: {note.strip()}")
    return {"params": params, "comments": comments[:40]}


def _parse_vba_script(text: str) -> dict[str, Any]:
    materials: list[str] = []
    components: list[str] = []
    ports: list[str] = []
    params: dict[str, str] = {}
    freq_range: list[str] | None = None

    block = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        wb = _WITH_BLOCK.match(line)
        if wb:
            block = wb.group(1).lower()
            continue
        if line.lower().startswith("end with"):
            block = ""
            continue
        if line.startswith("'"):
            continue
        name_m = _NAME_PROP.match(line)
        if name_m:
            val = name_m.group(1)
            if block == "material" and val not in materials:
                materials.append(val)
            elif block in ("port", "discreteport", "waveguideport") and val not in ports:
                ports.append(val)
        comp_m = _COMP_PROP.match(line)
        if comp_m and comp_m.group(1) not in components:
            components.append(comp_m.group(1))
        sp = _STORE_PARAM.search(line)
        if sp:
            params[sp.group(1)] = sp.group(2).strip()
        fr = _FREQ_RANGE.search(line)
        if fr and freq_range is None:
            freq_range = [fr.group(1), fr.group(2)]
    return {
        "materials": materials[:100],
        "components": components[:100],
        "ports": ports[:50],
        "params": dict(list(params.items())[:200]),
        **({"freq_range": freq_range} if freq_range else {}),
    }


def _sibling_folders(path: Path) -> list[str]:
    parent = path.parent
    stem = path.stem
    hints: list[str] = []
    for candidate in (parent, parent / stem):
        if not candidate.is_dir():
            continue
        for sub in ("Model", "Result", "Export"):
            if (candidate / sub).is_dir() and sub not in hints:
                hints.append(sub)
    return hints


class CstConnector:
    id = "cst"
    version = "1"
    extensions = ("cst", "mws", "par", "sig", "mod", "mcs")

    def accepts(self, path: Path) -> bool:
        """Accept CST files; for ``.mod`` only when NetlistConnector stepped aside."""
        return Path(path).suffix.lstrip(".").lower() in self.extensions

    def extract(self, ctx: ExtractContext) -> Iterable[AssetDraft]:
        rec = ctx.file
        ext = rec.ext
        raw = ctx.read_bytes() if rec.size <= _MAX_TEXT_BYTES else b""

        if ext == "par" and raw and not _looks_binary(raw):
            from ..textutil import decode_touchstone_bytes

            text = decode_touchstone_bytes(raw)
            parsed = _parse_par(text)
            body = " ".join(
                [rec.name, *[f"{k}={v}" for k, v in parsed["params"].items()], *parsed["comments"]]
            )
            yield AssetDraft(
                kind="cst_model",
                title=rec.name,
                locator="root",
                text=body,
                fields={
                    **catalog_fields(rec),
                    "tool": "cst",
                    "format": "cst_par",
                    "runtime_required": False,
                    **parsed,
                },
                tags=["cst", "cst_model", "par"],
                level=Level.PARSED,
                method="deterministic",
                evidence={"text_sha256": text_hash(body)},
            )
            return

        if ext in ("mcs", "mod") and raw and not _looks_binary(raw):
            from ..textutil import decode_touchstone_bytes

            text = decode_touchstone_bytes(raw)
            parsed = _parse_vba_script(text)
            body = " ".join(
                [
                    rec.name,
                    *parsed.get("materials", []),
                    *parsed.get("components", []),
                    *parsed.get("ports", []),
                    *[f"{k}={v}" for k, v in parsed.get("params", {}).items()],
                ]
            )
            yield AssetDraft(
                kind="cst_model",
                title=rec.name,
                locator="root",
                text=body,
                fields={
                    **catalog_fields(rec),
                    "tool": "cst",
                    "format": f"cst_{ext}",
                    "runtime_required": False,
                    **parsed,
                },
                tags=["cst", "cst_model", ext],
                level=Level.PARSED,
                method="deterministic",
                evidence={"text_sha256": text_hash(body)},
            )
            return

        folders = _sibling_folders(rec.path) if rec.path is not None else []
        if ext in ("par", "mcs", "mod") and rec.size > _MAX_TEXT_BYTES:
            note = (
                f"CST {ext} file exceeds static text limit ({_MAX_TEXT_BYTES >> 20} MB): "
                "registered without full text parsing."
            )
        else:
            note = (
                "CST binary project/model registered without CST Studio Suite runtime; "
                "exported Touchstone/CSV/ASCII and text .par/.mcs/.mod files are parsed directly."
            )
        body = f"{rec.name} cst {ext} {' '.join(folders)}".strip()
        yield AssetDraft(
            kind="em_project",
            title=rec.name,
            locator="root",
            text=body,
            fields={
                **catalog_fields(rec),
                "tool": "cst",
                "format": f"cst_{ext}",
                "runtime_required": True,
                "sibling_folders": folders,
                "note": note,
            },
            tags=["cst", "em_project", ext],
            level=Level.CATALOG,
            method="deterministic",
        )
