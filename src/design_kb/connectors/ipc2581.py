"""IPC-2581 PCB exchange files (``.cvg`` and IPC-2581 ``.xml``).

Thin connector delegating to the single-pass clean-room stdlib parser
:func:`design_kb.connectors.pcb.parse_ipc2581_pcb` (XXE-guarded via
``<!ENTITY`` rejection). Extracts:

- board name, revision, and declared units;
- numeric mm-normalized ``substrate`` (``er``, ``tan_delta``, ``h_mm``);
- stackup layers (preserving raw ``thickness``, explicit zero tolerances, and
  normalized ``thickness_mm``);
- controlled-impedance constraints (``z0_ohm``, ``zdiff_ohm``, ``layer``,
  ``width_mm``);
- pad-to-net SMD connectivity, trace widths, vias, components, and nets.

For ``.xml`` files, :meth:`Ipc2581Connector.accepts` peeks at most the first 4 KB
and returns ``True`` only when ``IPC-2581`` (case-insensitive) appears, so
generic XML files pass cleanly to other connectors.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ElementTree
from collections.abc import Iterable
from pathlib import Path

from ..contracts import AssetDraft, ExtractContext, Level
from ..textutil import text_hash
from .catalog import catalog_fields
from .pcb import MAX_FILE_MB, _compact, parse_ipc2581_pcb

_PEEK_BYTES = 4096
_ENTITY_RE = re.compile(rb"<!ENTITY", re.IGNORECASE)


class Ipc2581Connector:
    id = "ipc2581"
    version = "2"
    extensions = ("cvg", "xml")

    def accepts(self, path: Path) -> bool:
        p = Path(path)
        ext = p.suffix.lower().lstrip(".")
        if ext == "cvg":
            return True
        if ext != "xml":
            return False
        try:
            with open(p, "rb") as handle:
                head = handle.read(_PEEK_BYTES)
        except OSError:
            return False
        head_lower = head.lower()
        return b"ipc-2581" in head_lower or b"webstds.ipc.org/2581" in head_lower

    def extract(self, ctx: ExtractContext) -> Iterable[AssetDraft]:
        rec = ctx.file
        if rec.size > MAX_FILE_MB << 20:
            yield AssetDraft(
                kind="file",
                title=rec.name,
                locator="root",
                text=" ".join([rec.name, *rec.siblings]),
                fields={**catalog_fields(rec), "note": f"larger than {MAX_FILE_MB} MB: registered, not parsed"},
                tags=["pcb", "ipc2581"],
                level=Level.CATALOG,
            )
            return

        data = ctx.read_bytes()
        if not data.strip():
            raise ValueError(f"IPC-2581 file could not be read: {rec.name} is empty")
        if _ENTITY_RE.search(data):
            yield AssetDraft(
                kind="file",
                title=rec.name,
                locator="root",
                text=" ".join([rec.name, *rec.siblings]),
                fields={**catalog_fields(rec), "note": "declares XML entities: registered, not parsed"},
                tags=["pcb", "ipc2581"],
                level=Level.CATALOG,
            )
            return
        try:
            parsed = parse_ipc2581_pcb(data)
        except ElementTree.ParseError as exc:
            raise ValueError(f"IPC-2581 file could not be read: {str(exc)[:160]}") from exc
        except ValueError as exc:
            raise ValueError(f"IPC-2581 file could not be read: {str(exc)[:160]}") from exc

        fields = _compact({**catalog_fields(rec), **parsed})
        sub = parsed.get("substrate") if isinstance(parsed.get("substrate"), dict) else {}
        searchable = " ".join(
            [
                rec.name,
                parsed.get("board_name") or "",
                parsed.get("revision") or "",
                str(sub.get("name") or ""),
                *(str(layer.get("name", "")) for layer in parsed.get("stackup", [])),
                *(str(layer.get("material", "")) for layer in parsed.get("stackup", []) if layer.get("material")),
                *(str(c.get("ref", "")) for c in parsed.get("components", [])),
                *parsed.get("nets", []),
            ]
        )
        title = rec.name
        if parsed.get("board_name"):
            title = f"{rec.name} · {parsed['board_name']}"
        yield AssetDraft(
            kind="pcb_stackup",
            title=title[:300],
            locator="root",
            text=searchable,
            fields=fields,
            tags=["pcb", "ipc2581", "stackup"],
            level=Level.PARSED,
            method="deterministic",
            evidence={"text_sha256": text_hash(searchable), "derived": parsed["derived"]["method"]},
        )
