"""IPC-2581 PCB exchange files (``.cvg`` and IPC-2581 ``.xml``).

Pure-stdlib deterministic XML reader with XXE rejection (``<!ENTITY``). Extracts:

- board name and revision;
- stackup layers (``name``, ``type``, ``material``, ``thickness``, ``er``, ``tan_delta``);
- impedance constraints;
- components (capped);
- nets (capped).

For ``.xml`` files, :meth:`Ipc2581Connector.accepts` peeks at most the first 4 KB
and returns ``True`` only when ``IPC-2581`` (case-insensitive) appears, so
generic XML files pass cleanly to other connectors.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ElementTree
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from ..contracts import AssetDraft, ExtractContext, Level
from ..textutil import text_hash
from .catalog import catalog_fields

MAX_FILE_MB = 48
MAX_COMPONENTS = 500
MAX_NETS = 500
MAX_LAYERS = 200
MAX_IMPEDANCE = 200
_PEEK_BYTES = 4096
_ENTITY_RE = re.compile(rb"<!ENTITY", re.IGNORECASE)


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _attrs_ci(elem: ElementTree.Element) -> dict[str, str]:
    return {k.lower(): v.strip() for k, v in elem.attrib.items() if v is not None and v.strip()}


def _as_number_or_str(raw: str | None) -> float | int | str | None:
    if raw is None:
        return None
    val = raw.strip()
    if not val:
        return None
    try:
        num = float(val)
        return int(num) if num.is_integer() and "." not in val and "e" not in val.lower() else num
    except ValueError:
        return val[:120]


def _parse_spec_map(root: ElementTree.Element) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """Collect ``<Spec>`` material/dielectric properties and impedance constraints."""
    specs: dict[str, dict[str, Any]] = {}
    impedances: list[dict[str, Any]] = []

    for elem in root.iter():
        tag = _local(elem.tag).lower()
        if tag == "spec":
            attrs = _attrs_ci(elem)
            spec_name = attrs.get("name") or ""
            info: dict[str, Any] = {}
            for child in elem.iter():
                ctag = _local(child.tag).lower()
                cattrs = _attrs_ci(child)
                if ctag == "dielectric":
                    for k in ("material", "dielectricmaterial"):
                        if cattrs.get(k):
                            info["material"] = cattrs[k]
                    for k in ("er", "dk", "dielectricconstant", "permittivity"):
                        if cattrs.get(k):
                            info["er"] = _as_number_or_str(cattrs[k])
                    for k in ("tan_delta", "tandelta", "df", "losstangent", "dissipationfactor"):
                        if cattrs.get(k):
                            info["tan_delta"] = _as_number_or_str(cattrs[k])
                    if cattrs.get("thickness"):
                        info["thickness"] = _as_number_or_str(cattrs["thickness"])
                elif ctag == "general":
                    if cattrs.get("type") == "MATERIAL" and cattrs.get("comment"):
                        info.setdefault("material", cattrs["comment"])
                elif ctag == "property":
                    ptxt = (cattrs.get("text") or cattrs.get("name") or "").lower()
                    pval = cattrs.get("value") or cattrs.get("comment") or ""
                    punit = cattrs.get("propertyunit") or cattrs.get("unit") or ""
                    if not pval:
                        continue
                    if ptxt in ("er", "dk", "dielectricconstant", "permittivity"):
                        info["er"] = _as_number_or_str(pval)
                    elif ptxt in ("df", "tandelta", "tan_delta", "losstangent", "dissipationfactor"):
                        info["tan_delta"] = _as_number_or_str(pval)
                    elif ptxt in ("material", "dielectricmaterial"):
                        info["material"] = pval[:120]
                    elif ptxt == "thickness":
                        info["thickness"] = f"{pval} {punit}".strip() if punit else _as_number_or_str(pval)
                    elif "impedance" in ptxt:
                        entry: dict[str, Any] = {
                            "spec": spec_name or None,
                            "property": (cattrs.get("text") or cattrs.get("name") or "impedance")[:120],
                            "value": _as_number_or_str(pval),
                        }
                        if punit:
                            entry["unit"] = punit[:40]
                        if len(impedances) < MAX_IMPEDANCE:
                            impedances.append({k: v for k, v in entry.items() if v is not None})
                elif ctag == "impedance":
                    entry = {
                        "spec": spec_name or None,
                        "type": cattrs.get("type") or cattrs.get("impedancetype"),
                        "value": _as_number_or_str(
                            cattrs.get("value") or cattrs.get("target") or cattrs.get("ohms") or cattrs.get("singleended")
                        ),
                        "tolerance": _as_number_or_str(cattrs.get("tolerance") or cattrs.get("tol")),
                        "layer": cattrs.get("layerref") or cattrs.get("layer"),
                        "unit": cattrs.get("unit") or "ohm",
                    }
                    if len(impedances) < MAX_IMPEDANCE:
                        impedances.append({k: v for k, v in entry.items() if v is not None})
            # Check attribute-level impedance directly on <Spec>
            if attrs.get("impedance"):
                entry = {
                    "spec": spec_name or None,
                    "value": _as_number_or_str(attrs["impedance"]),
                    "unit": attrs.get("unit") or "ohm",
                }
                if len(impedances) < MAX_IMPEDANCE:
                    impedances.append({k: v for k, v in entry.items() if v is not None})
            if spec_name and info:
                specs[spec_name] = info
        elif tag in ("impedance", "impedanceconstraint"):
            # Handle standalone impedance elements outside <Spec>
            attrs = _attrs_ci(elem)
            entry = {
                "name": attrs.get("name"),
                "type": attrs.get("type") or attrs.get("impedancetype"),
                "value": _as_number_or_str(
                    attrs.get("value") or attrs.get("target") or attrs.get("ohms") or attrs.get("singleended")
                ),
                "tolerance": _as_number_or_str(attrs.get("tolerance") or attrs.get("tol")),
                "layer": attrs.get("layerref") or attrs.get("layer"),
                "net": attrs.get("netref") or attrs.get("net"),
                "unit": attrs.get("unit") or "ohm",
            }
            if any(entry.get(k) is not None for k in ("value", "type", "name")) and len(impedances) < MAX_IMPEDANCE:
                cleaned = {k: v for k, v in entry.items() if v is not None}
                if cleaned not in impedances:
                    impedances.append(cleaned)

    return specs, impedances


def _parse_ipc2581(data: bytes) -> dict[str, Any]:
    root = ElementTree.fromstring(data)
    root_tag = _local(root.tag)
    if root_tag.lower() != "ipc-2581":
        raise ValueError(f"IPC-2581 file could not be read: unexpected root element <{root_tag}>")

    root_attrs = _attrs_ci(root)
    revision = root_attrs.get("revision") or ""
    board_name = ""

    layer_types: dict[str, str] = {}
    layer_materials: dict[str, str] = {}
    for elem in root.iter():
        tag = _local(elem.tag).lower()
        attrs = _attrs_ci(elem)
        if tag in ("ecad", "step", "board", "design") and not board_name:
            board_name = attrs.get("name") or attrs.get("stepname") or ""
        elif tag == "layer":
            lname = attrs.get("name") or ""
            lfunc = attrs.get("layerfunction") or attrs.get("type") or ""
            if lname:
                if lfunc:
                    layer_types[lname] = lfunc
                if attrs.get("material"):
                    layer_materials[lname] = attrs["material"]

    specs, impedances = _parse_spec_map(root)

    stackup_layers: list[dict[str, Any]] = []
    for elem in root.iter():
        if _local(elem.tag).lower() != "stackuplayer":
            continue
        if len(stackup_layers) >= MAX_LAYERS:
            break
        attrs = _attrs_ci(elem)
        lname = attrs.get("layerorgroupref") or attrs.get("name") or attrs.get("layerref") or ""
        ltype = attrs.get("type") or attrs.get("layerfunction") or layer_types.get(lname) or ""
        material = attrs.get("material") or layer_materials.get(lname) or ""
        thickness = _as_number_or_str(attrs.get("thickness"))
        tol_plus = _as_number_or_str(attrs.get("tolplus"))
        tol_minus = _as_number_or_str(attrs.get("tolminus"))
        er = _as_number_or_str(
            attrs.get("er") or attrs.get("dk") or attrs.get("dielectricconstant") or attrs.get("permittivity")
        )
        tan_delta = _as_number_or_str(
            attrs.get("tan_delta") or attrs.get("tandelta") or attrs.get("df") or attrs.get("losstangent")
        )

        # Merge linked <SpecRef id="..."/> entries
        for child in elem.iter():
            ctag = _local(child.tag).lower()
            cattrs = _attrs_ci(child)
            if ctag in ("specref", "spec"):
                ref = cattrs.get("id") or cattrs.get("ref") or cattrs.get("name") or ""
                spec_info = specs.get(ref)
                if spec_info:
                    material = material or str(spec_info.get("material") or "")
                    if thickness is None and spec_info.get("thickness") is not None:
                        thickness = spec_info["thickness"]
                    if er is None and spec_info.get("er") is not None:
                        er = spec_info["er"]
                    if tan_delta is None and spec_info.get("tan_delta") is not None:
                        tan_delta = spec_info["tan_delta"]

        layer_entry: dict[str, Any] = {"name": lname}
        if ltype:
            layer_entry["type"] = ltype
        if material:
            layer_entry["material"] = material
        if thickness is not None:
            layer_entry["thickness"] = thickness
        if tol_plus is not None:
            layer_entry["tol_plus"] = tol_plus
        if tol_minus is not None:
            layer_entry["tol_minus"] = tol_minus
        if er is not None:
            layer_entry["er"] = er
        if tan_delta is not None:
            layer_entry["tan_delta"] = tan_delta
        stackup_layers.append(layer_entry)

    # Components (capped)
    components: list[dict[str, Any]] = []
    comp_seen: set[str] = set()
    n_components = 0
    for elem in root.iter():
        if _local(elem.tag).lower() != "component":
            continue
        attrs = _attrs_ci(elem)
        ref = attrs.get("refdes") or attrs.get("name") or ""
        if not ref or ref in comp_seen:
            continue
        comp_seen.add(ref)
        n_components += 1
        if len(components) < MAX_COMPONENTS:
            comp: dict[str, Any] = {"ref": ref[:80]}
            if attrs.get("part"):
                comp["part"] = attrs["part"][:120]
            if attrs.get("packageref"):
                comp["package"] = attrs["packageref"][:120]
            if attrs.get("layerref"):
                comp["layer"] = attrs["layerref"][:80]
            components.append(comp)

    # Nets (capped)
    nets: list[str] = []
    net_seen: set[str] = set()
    n_nets = 0
    for elem in root.iter():
        if _local(elem.tag).lower() in ("logicalnet", "phynet", "net"):
            attrs = _attrs_ci(elem)
            nname = attrs.get("name") or ""
            if not nname or nname in net_seen:
                continue
            net_seen.add(nname)
            n_nets += 1
            if len(nets) < MAX_NETS:
                nets.append(nname[:120])

    # Fallback: check <Step name="..."> / <Header> for board name if still empty
    if not board_name:
        for elem in root.iter():
            tag = _local(elem.tag).lower()
            if tag in ("step", "content", "header"):
                attrs = _attrs_ci(elem)
                if attrs.get("name"):
                    board_name = attrs["name"]
                    break

    return {
        "format": "IPC-2581",
        "revision": revision or None,
        "board_name": board_name or None,
        "stackup": stackup_layers,
        "impedance_constraints": impedances,
        "components": components,
        "nets": nets,
        "derived": {
            "method": "counts of stackup layers, impedance constraints, unique components and nets in the parsed IPC-2581 XML",
            "n_layers": len(stackup_layers),
            "n_impedance_constraints": len(impedances),
            "n_components": n_components,
            "n_nets": n_nets,
            "components_capped": n_components > len(components),
            "nets_capped": n_nets > len(nets),
        },
    }


def _compact(data: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in data.items() if v not in (None, "", [], {})}


class Ipc2581Connector:
    id = "ipc2581"
    version = "1"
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
            parsed = _parse_ipc2581(data)
            from .pcb import parse_ipc2581_pcb

            pcb_parsed = parse_ipc2581_pcb(data)
        except ElementTree.ParseError as exc:
            raise ValueError(f"IPC-2581 file could not be read: {str(exc)[:160]}") from exc
        except ValueError as exc:
            raise ValueError(f"IPC-2581 file could not be read: {str(exc)[:160]}") from exc

        for key in ("units", "substrate", "pad_to_net", "traces", "vias"):
            if pcb_parsed.get(key) is not None and key not in parsed:
                parsed[key] = pcb_parsed[key]
        pcb_stackup = pcb_parsed.get("stackup") or []
        for idx, layer in enumerate(parsed.get("stackup") or []):
            if idx < len(pcb_stackup) and "thickness_mm" in pcb_stackup[idx]:
                layer.setdefault("thickness_mm", pcb_stackup[idx]["thickness_mm"])
        pcb_derived = pcb_parsed.get("derived") or {}
        if isinstance(parsed.get("derived"), dict) and isinstance(pcb_derived, dict):
            for dkey in ("n_pad_to_net", "n_segments", "n_vias", "trace_widths_mm", "via_drill_sizes_mm"):
                if dkey in pcb_derived:
                    parsed["derived"][dkey] = pcb_derived[dkey]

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
