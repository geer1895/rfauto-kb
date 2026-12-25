"""Board files: KiCad's s-expressions and Eagle's XML.

A board, a schematic or a library is read for what it states: its title block,
its layers and stackup, the parts placed on it with their values, and the
nets that join them. Every placed part also becomes an asset of its own, so
that a search for ``R12`` finds the part, not only the file it sits in.

Nothing here is judged or recomputed. What the file writes is copied as
written. What is counted up here (parts, pads, the extent of the board
outline) sits under ``derived`` next to a sentence saying how it was found.

Altium writes its schematics and boards under the extensions claimed here.
Those files are binary OLE compound files: they are registered with a note
that says so, neither parsed nor reported as broken.
"""

from __future__ import annotations

import math
import re
import xml.etree.ElementTree as ElementTree
from collections import Counter
from collections.abc import Iterable
from itertools import islice
from typing import Any

from ..contracts import AssetDraft, ExtractContext, FileRecord, Level
from ..textutil import text_hash
from .catalog import catalog_draft, catalog_fields

MAX_FILE_MB = 48
MAX_COMPONENTS = 2000  # component assets per file; the rest are only counted
MAX_NAMES = 500  # nets, layers, symbols and footprints kept in one record
MAX_TEXT = 40_000
OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"  # Altium SchDoc and PcbDoc are OLE compound files

# One token of an s-expression: an opening or a closing bracket, a quoted string or a bare word.
_TOKEN = re.compile(r"""\s*(?:(\()|(\))|"((?:[^"\\]|\\.)*)"|([^\s()"]+))""", re.DOTALL)
_ESCAPE = re.compile(r"\\(U\+[0-9a-fA-F]{4,6}|.)", re.DOTALL)
_ESCAPES = {'"': '"', "\\": "\\", "n": "\n", "r": "\r", "t": "\t"}
_NUMBER = re.compile(r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?$")
_ENTITY = re.compile(br"<!ENTITY", re.IGNORECASE)

_FORMS = {  # the word a KiCad file starts with -> the kind of asset it is
    "kicad_pcb": ("pcb", "KiCad board"),
    "kicad_sch": ("schematic", "KiCad schematic"),
    "kicad_symbol_lib": ("symbol_library", "KiCad symbol library"),
    "footprint": ("symbol_library", "KiCad footprint"),
    "module": ("symbol_library", "KiCad footprint"),
    "kicad_wks": ("worksheet", "KiCad worksheet"),
}
_EDGE_POINTS = ("start", "end", "mid", "center", "xy")
_STACKUP_WORDS = ("type", "material", "thickness", "epsilon_r", "loss_tangent", "color")
_COUNTED = "counts of the items found in the parsed file"


# ----------------------------------------------------------------- s-expressions
def parse_sexpr(text: str) -> tuple[list, str | None]:
    """The top-level nodes of an s-expression text, and a note when the text is not well formed.

    A node is a plain list, ``[head, *children]``, and every atom stays the
    string it was written as. A file that was cut short is read up to where it
    stops rather than refused: what it says is reported, with the note.
    """
    tops: list = []
    stack: list[list] = [tops]
    note = None
    pos = 0
    while pos < len(text):
        match = _TOKEN.match(text, pos)
        if match is None:  # a quoted string that is never closed: read on behind the quote
            if not text[pos:].strip():
                break
            pos = text.index('"', pos) + 1
            note = note or "a quoted string is never closed: read to the end of the file"
            continue
        pos = match.end()
        if match[1]:
            node: list = []
            stack[-1].append(node)
            stack.append(node)
        elif match[2]:
            if len(stack) == 1:
                note = "a bracket closes that was never opened: the rest of the file was not read"
                break
            stack.pop()
        elif match[3] is not None:
            stack[-1].append(_unquote(match[3]))
        elif match[4] is not None:
            stack[-1].append(match[4])
    if note is None and len(stack) > 1:
        note = f"{len(stack) - 1} closing brackets are missing: read to the end of the file"
    # A word outside every node is left over from a bracket that closed too early: not a node.
    return [top for top in tops if type(top) is list], note


def _unquote(raw: str) -> str:
    """A quoted string as its writer meant it. Since KiCad 7 other scripts travel as ``\\U+XXXX``."""
    if "\\" not in raw:
        return raw

    def one(match: re.Match) -> str:
        escape = match[1]
        if escape[0] != "U":
            return _ESCAPES.get(escape, escape)
        try:
            return chr(int(escape[2:], 16))
        except ValueError:  # too large for a character
            return escape

    # Half of a broken surrogate pair cannot be stored: it becomes the replacement character.
    return _ESCAPE.sub(one, raw).encode("utf-8", "replace").decode("utf-8")


def _head(node: list) -> str:
    return node[0] if node and type(node[0]) is str else ""


def _kids(node: list, *heads: str) -> list[list]:
    """The direct child nodes of ``node`` whose head is one of ``heads``, in file order."""
    return [child for child in node[1:] if type(child) is list and _head(child) in heads]


def _args(node: list) -> list[str]:
    """The atoms of a node, in order."""
    return [child for child in node[1:] if type(child) is str]


def _value(node: list, head: str) -> str | None:
    """The first atom of the first child node with that head: ``(layer "F.Cu")`` gives ``F.Cu``."""
    for child in _kids(node, head):
        for atom in child[1:]:
            if type(atom) is str:
                return atom
    return None


def _number(text: str | None) -> Any:
    """A number as it was written; anything else stays the string it was."""
    if text is None or not _NUMBER.match(text):
        return text
    if not any(mark in text for mark in ".eE"):
        return int(text)
    value = float(text)
    return value if math.isfinite(value) else text


def _property(node: list, name: str, legacy: str) -> str | None:
    """``(property "Reference" "R1")`` in current files, ``(fp_text reference R1)`` in those before."""
    for prop in _kids(node, "property"):
        words = _args(prop)
        if len(words) > 1 and words[0] == name:
            return words[1]
    for text in _kids(node, "fp_text"):
        words = _args(text)
        if len(words) > 1 and words[0] == legacy:
            return words[1]
    return None


def _title_block(root: list) -> dict[str, str]:
    """Title, date, revision, company and the numbered comments, as written."""
    out: dict[str, str] = {}
    for block in _kids(root, "title_block"):
        for child in block[1:]:
            words = _args(child) if type(child) is list else []
            if words:
                out[" ".join([_head(child), *words[:-1]])] = words[-1][:300]
    return out


def _stated(root: list) -> dict[str, Any]:
    """What the file says about itself: the format version, the generator, the page size."""
    return {
        "version": _number(_value(root, "version")),
        "generator": _value(root, "generator"),
        "generator_version": _value(root, "generator_version"),
        "paper": _value(root, "paper"),
    }


# ------------------------------------------------------------------------ KiCad
def _kicad_root(text: str) -> tuple[list, str | None]:
    """The one form a KiCad file is, with all of its sections in it, and a note when it is not well formed."""
    body = text.strip()
    if not body:
        raise ValueError("KiCad file could not be read: the file is empty")
    # Before KiCad 6 a board's sections stood side by side instead of inside one pair of brackets.
    tops, note = parse_sexpr(body if body[0] == "(" else "(" + body + ")")
    # A word outside every node is left over from a bracket that closed too early: not a section.
    tops = [top for top in tops if type(top) is list]
    form = next((_head(top) for top in tops if _head(top) in _FORMS), None)
    if form is None:
        raise ValueError("KiCad file could not be read: no board, schematic, symbol library, footprint "
                         "or worksheet form was found")
    return [form, *(child for top in tops for child in top[1:])], note


def _layers(root: list) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for layers in _kids(root, "layers"):
        for entry in layers[1:]:
            words = [word for word in entry if type(word) is str] if type(entry) is list else []
            if len(words) >= 3:  # a layer is three bare words: its number, its name and its kind
                out.append({"id": _number(words[0]), "name": words[1][:60], "type": words[2] if len(words) > 2 else None,
                            "alias": words[3][:60] if len(words) > 3 else None})
            if len(out) >= MAX_NAMES:
                return out
    return out


def _stackup(root: list) -> list[dict[str, str]]:
    """The layers of the stackup in order, each with what it says it is made of, as written."""
    out: list[dict[str, str]] = []
    stackup_nodes = [
        stackup
        for setup in _kids(root, "setup")
        for stackup in _kids(setup, "stackup")
    ]
    if not stackup_nodes:
        stackup_nodes = _kids(root, "stackup")
    for stackup in stackup_nodes:
        for layer in _kids(stackup, "layer"):
            items = layer[1:]
            entry: dict[str, str] = {}
            if items and type(items[0]) is str:
                entry["name"] = items[0][:60]
            index = 1
            if len(items) > 1 and type(items[1]) is str:
                entry["type"] = items[1]
                index = 2
            while index < len(items):
                item = items[index]
                # A layer says its properties in bare word pairs or each in a child node
                # (KiCad 7/8/9 emits `(type "copper") (thickness 0.035)` nodes).
                if type(item) is list and _head(item) in _STACKUP_WORDS and len(item) > 1 and type(item[1]) is str:
                    entry[_head(item)] = item[1][:60]
                elif (type(item) is str and item in _STACKUP_WORDS and index + 1 < len(items)
                      and type(items[index + 1]) is str):
                    entry[item] = items[index + 1][:60]
                    index += 1
                index += 1
            out.append(entry)
            if len(out) >= 64:
                return out
    return out


def _nets(root: list) -> list[str]:
    """The named nets of a board, in the order the file declares them."""
    seen: set[str] = set()
    out: list[str] = []
    for net in _kids(root, "net"):
        words = _args(net)
        if len(words) > 1 and words[1] and words[1] not in seen:
            seen.add(words[1])
            out.append(words[1][:120])
    return out


def _outline(root: list) -> list[float] | None:
    """``[x_min, y_min, x_max, y_max]`` in mm over the points written on the Edge.Cuts items."""
    xs: list[float] = []
    ys: list[float] = []
    for item in root[1:]:
        if type(item) is not list or not _head(item).startswith("gr_") or _value(item, "layer") != "Edge.Cuts":
            continue
        nodes = [*_kids(item, *_EDGE_POINTS), *(xy for pts in _kids(item, "pts") for xy in _kids(pts, "xy"))]
        for node in nodes:
            point = [_number(word) for word in _args(node)[:2]]
            if len(point) == 2 and all(type(value) in (int, float) for value in point):
                xs.append(point[0])
                ys.append(point[1])
    if not xs:
        return None
    return [round(min(xs), 4), round(min(ys), 4), round(max(xs), 4), round(max(ys), 4)]


def _board(root: list) -> tuple[dict[str, Any], list[dict[str, Any]], list[str]]:
    footprints = _kids(root, "footprint", "module")
    nets, layers = _nets(root), _layers(root)
    net_names_by_id: dict[str, str] = {}
    for net in _kids(root, "net"):
        words = _args(net)
        if len(words) > 1 and words[1]:
            net_names_by_id[words[0]] = words[1][:120]

    placed: list[dict[str, Any]] = []
    pad_to_net: list[dict[str, Any]] = []
    for footprint in footprints:
        reference = _property(footprint, "Reference", "reference")
        if not reference:
            continue  # a logo or a mounting hole: placed, but there is no part to look up by it
        names = _args(footprint)
        fp_pads: list[dict[str, Any]] = []
        for pad_node in _kids(footprint, "pad"):
            p_args = _args(pad_node)
            pad_num = p_args[0][:40] if p_args else ""
            pad_type = p_args[1][:40] if len(p_args) > 1 else ""
            net_nodes = _kids(pad_node, "net")
            net_id: str | None = None
            net_name = ""
            if net_nodes:
                nw = _args(net_nodes[0])
                if nw:
                    net_id = nw[0]
                    net_name = nw[1][:120] if len(nw) > 1 else net_names_by_id.get(nw[0], "")
            size_nodes = _kids(pad_node, "size")
            pad_size = [_number(w) for w in _args(size_nodes[0])[:2]] if size_nodes else None
            layer_nodes = _kids(pad_node, "layers")
            pad_layers = _args(layer_nodes[0])[:8] if layer_nodes else []
            pad_entry: dict[str, Any] = {
                "pad": pad_num,
                "type": pad_type,
                "net": net_name,
            }
            if net_id is not None:
                pad_entry["net_id"] = _number(net_id)
            if pad_size:
                pad_entry["size_mm"] = pad_size
            if pad_layers:
                pad_entry["layers"] = pad_layers
            if len(fp_pads) < 128:
                fp_pads.append(pad_entry)
            if pad_type.lower() == "smd" or net_name:
                if len(pad_to_net) < MAX_NAMES:
                    conn_entry: dict[str, Any] = {
                        "reference": reference[:80],
                        "pad": pad_num,
                        "type": pad_type,
                        "net": net_name,
                    }
                    if pad_layers:
                        conn_entry["layers"] = pad_layers
                    pad_to_net.append(conn_entry)
        placed_entry: dict[str, Any] = {
            "reference": reference[:80],
            "value": (_property(footprint, "Value", "value") or "")[:200],
            "footprint": (names[0] if names else "")[:120],
            "layer": _value(footprint, "layer"),
            "at": [_number(word) for word in _args(_kids(footprint, "at")[0])[:3]] if _kids(footprint, "at") else None,
        }
        if fp_pads:
            placed_entry["pads"] = fp_pads
        placed.append(placed_entry)

    # Extract copper segments (trace widths / layers) and vias.
    segments = _kids(root, "segment")
    trace_widths_set: set[float] = set()
    trace_layers_set: set[str] = set()
    trace_samples: list[dict[str, Any]] = []
    for seg in segments:
        w_val = _number(_value(seg, "width"))
        layer_val = _value(seg, "layer") or ""
        net_raw = _value(seg, "net")
        net_label = net_names_by_id.get(net_raw, net_raw) if net_raw is not None else ""
        if isinstance(w_val, (int, float)) and not isinstance(w_val, bool) and w_val > 0:
            trace_widths_set.add(round(float(w_val), 6))
        if layer_val:
            trace_layers_set.add(layer_val[:60])
        if len(trace_samples) < MAX_NAMES:
            s_entry: dict[str, Any] = {}
            if isinstance(w_val, (int, float)) and not isinstance(w_val, bool):
                s_entry["width_mm"] = float(w_val)
            if layer_val:
                s_entry["layer"] = layer_val[:60]
            if net_label:
                s_entry["net"] = net_label[:120]
            if s_entry:
                trace_samples.append(s_entry)
    trace_widths_mm = sorted(trace_widths_set)

    via_nodes = _kids(root, "via")
    via_drills_set: set[float] = set()
    via_sizes_set: set[float] = set()
    via_items: list[dict[str, Any]] = []
    for via in via_nodes:
        sz = _number(_value(via, "size"))
        dr = _number(_value(via, "drill"))
        at_nodes = _kids(via, "at")
        at_xy = [_number(w) for w in _args(at_nodes[0])[:2]] if at_nodes else None
        layer_nodes = _kids(via, "layers")
        v_layers = _args(layer_nodes[0])[:8] if layer_nodes else []
        net_raw = _value(via, "net")
        net_label = net_names_by_id.get(net_raw, net_raw) if net_raw is not None else ""
        if isinstance(dr, (int, float)) and not isinstance(dr, bool) and dr > 0:
            via_drills_set.add(round(float(dr), 6))
        if isinstance(sz, (int, float)) and not isinstance(sz, bool) and sz > 0:
            via_sizes_set.add(round(float(sz), 6))
        if len(via_items) < MAX_NAMES:
            v_entry: dict[str, Any] = {}
            if at_xy:
                v_entry["at"] = at_xy
            if isinstance(sz, (int, float)) and not isinstance(sz, bool):
                v_entry["size_mm"] = float(sz)
            if isinstance(dr, (int, float)) and not isinstance(dr, bool):
                v_entry["drill_mm"] = float(dr)
            if v_layers:
                v_entry["layers"] = v_layers
            if net_label:
                v_entry["net"] = net_label[:120]
            if v_entry:
                via_items.append(v_entry)
    via_drill_sizes_mm = sorted(via_drills_set)
    via_sizes_mm = sorted(via_sizes_set)

    derived: dict[str, Any] = {
        "method": _COUNTED + "; outline_bbox_mm, outline_width_mm and outline_height_mm are the smallest and the "
                  "largest of the points written on Edge.Cuts items (start, mid, end, centre, polygon corners): "
                  "endpoints of Edge.Cuts items, arcs not interpolated",
        "n_footprints": len(footprints),
        "n_pads": sum(len(_kids(item, "pad")) for item in footprints),
        "n_nets": len(nets),
    }
    if (box := _outline(root)) is not None:
        derived |= {"outline_bbox_mm": box, "outline_width_mm": round(box[2] - box[0], 4),
                    "outline_height_mm": round(box[3] - box[1], 4)}
    stackup = _stackup(root)
    substrate: dict[str, Any] | None = None
    if stackup:
        derived["n_stackup_layers"] = len(stackup)
        derived["n_copper_layers"] = sum(
            1 for layer in stackup if "copper" in str(layer.get("type", "")).lower()
        )
        derived["n_dielectric_layers"] = sum(
            1 for layer in stackup if "core" in str(layer.get("type", "")).lower()
            or "prepreg" in str(layer.get("type", "")).lower()
            or "dielectric" in str(layer.get("name", "")).lower()
        )
        for layer in stackup:
            ltype = str(layer.get("type", "")).lower()
            lname = str(layer.get("name", "")).lower()
            is_diel = "core" in ltype or "prepreg" in ltype or "dielectric" in lname or "epsilon_r" in layer
            if not is_diel:
                continue
            cand_sub: dict[str, Any] = {}
            if layer.get("material"):
                cand_sub["name"] = str(layer["material"])[:60]
            elif layer.get("name"):
                cand_sub["name"] = str(layer["name"])[:60]
            er_num = _number(layer.get("epsilon_r"))
            if isinstance(er_num, (int, float)) and not isinstance(er_num, bool) and er_num > 0:
                cand_sub["er"] = float(er_num)
            tan_num = _number(layer.get("loss_tangent"))
            if isinstance(tan_num, (int, float)) and not isinstance(tan_num, bool) and tan_num >= 0:
                cand_sub["tan_delta"] = float(tan_num)
            h_num = _number(layer.get("thickness"))
            if isinstance(h_num, (int, float)) and not isinstance(h_num, bool) and h_num > 0:
                cand_sub["h_mm"] = float(h_num)
            if any(k in cand_sub for k in ("er", "tan_delta", "h_mm")):
                substrate = cand_sub
                break

    if segments:
        derived["n_segments"] = len(segments)
        if trace_widths_mm:
            derived["trace_widths_mm"] = trace_widths_mm
    if via_nodes:
        derived["n_vias"] = len(via_nodes)
        if via_drill_sizes_mm:
            derived["via_drill_sizes_mm"] = via_drill_sizes_mm

    fields: dict[str, Any] = {
        "format": "KiCad board", **_stated(root), "title_block": _title_block(root), "layers": layers,
        "stackup": stackup,
        "footprints": [{"reference": part["reference"], "value": part["value"]} for part in placed[:MAX_NAMES]],
        "nets": nets[:MAX_NAMES], "derived": derived,
    }
    if substrate is not None:
        fields["substrate"] = substrate
    if pad_to_net:
        fields["pad_to_net"] = pad_to_net
    if segments:
        fields["traces"] = {
            "n_segments": len(segments),
            "trace_widths_mm": trace_widths_mm,
            "min_trace_width_mm": trace_widths_mm[0] if trace_widths_mm else None,
            "max_trace_width_mm": trace_widths_mm[-1] if trace_widths_mm else None,
            "layers": sorted(trace_layers_set),
            "segments": trace_samples,
        }
    if via_nodes:
        fields["vias"] = {
            "n_vias": len(via_nodes),
            "drill_sizes_mm": via_drill_sizes_mm,
            "sizes_mm": via_sizes_mm,
            "items": via_items,
        }
    sub_names = [substrate["name"]] if (substrate and substrate.get("name")) else []
    names = [*fields["title_block"].values(), *(layer["name"] for layer in layers), *sub_names, *nets,
             *(f"{part['reference']} {part['value']}".strip() for part in placed)]
    return fields, placed, names


def _kicad_schematic(root: list) -> tuple[dict[str, Any], list[dict[str, Any]], list[str]]:
    """Parse a KiCad ``.kicad_sch`` sheet: placed symbols, net labels, and counts."""
    symbols: list[dict[str, str]] = []
    parts: list[dict[str, Any]] = []
    # The drawings of the libraries in use sit under lib_symbols, one level deeper: only the symbols
    # drawn on this sheet are direct children of the root.
    for symbol in _kids(root, "symbol"):
        reference = _property(symbol, "Reference", "reference")
        if not reference:
            continue
        ref = reference[:80]
        value = (_property(symbol, "Value", "value") or "")[:200]
        footprint = (_property(symbol, "Footprint", "footprint") or "")[:120]
        lib_id = (_value(symbol, "lib_id") or "")[:120]
        at_nodes = _kids(symbol, "at")
        at = [_number(w) for w in _args(at_nodes[0])[:3]] if at_nodes else None
        entry: dict[str, str] = {"reference": ref, "value": value, "lib_id": lib_id}
        if footprint:
            entry["footprint"] = footprint
        symbols.append(entry)
        part: dict[str, Any] = {"reference": ref, "value": value, "lib_id": lib_id}
        if footprint:
            part["footprint"] = footprint
        if at is not None:
            part["at"] = at
        parts.append(part)

    labels_seen: set[str] = set()
    labels: list[str] = []
    for node in _kids(root, "label", "global_label", "hierarchical_label"):
        words = _args(node)
        if words and words[0] and words[0] not in labels_seen:
            labels_seen.add(words[0])
            labels.append(words[0][:120])

    derived: dict[str, Any] = {
        "method": _COUNTED + "; n_sheets counts the (sheet ...) items, which are the sub-sheets drawn in this "
                  "one: this file itself is not counted",
        "n_symbols": len(symbols),
        "n_wires": len(_kids(root, "wire")),
        "n_junctions": len(_kids(root, "junction")),
        "n_sheets": len(_kids(root, "sheet")),
    }
    if labels:
        derived["n_labels"] = len(labels)
    fields: dict[str, Any] = {
        "format": "KiCad schematic",
        **_stated(root),
        "title_block": _title_block(root),
        "symbols": symbols[:MAX_NAMES],
        **({"labels": labels[:MAX_NAMES]} if labels else {}),
        "derived": derived,
    }
    names = [
        *fields["title_block"].values(),
        *(f"{s['reference']} {s['value']}".strip() for s in symbols),
        *(symbol["lib_id"] for symbol in symbols),
        *(symbol["footprint"] for symbol in symbols if symbol.get("footprint")),
        *labels,
    ]
    return fields, parts, names


_schematic = _kicad_schematic


def _symbol_library(root: list) -> tuple[dict[str, Any], list, list[str]]:
    symbols, pins = [], {}
    for symbol in _kids(root, "symbol"):
        names = _args(symbol)
        if not names:
            continue
        name = names[0][:120]
        # A symbol with several units keeps the drawing and the pins of each unit in a node of its own.
        units = _kids(symbol, "symbol")
        symbols.append({"name": name, "reference": _property(symbol, "Reference", "reference"),
                        "value": _property(symbol, "Value", "value")})
        pins[name] = len(_kids(symbol, "pin")) + sum(len(_kids(unit, "pin")) for unit in units)
    fields = {
        "format": "KiCad symbol library", **_stated(root), "symbols": symbols[:MAX_NAMES],
        "derived": {"method": _COUNTED + "; pins counts the (pin ...) items of each symbol, all units together",
                    "n_symbols": len(symbols), "pins": pins},
    }
    return fields, [], [*(symbol["name"] for symbol in symbols), *(symbol["reference"] or "" for symbol in symbols)]


def _footprint_file(root: list) -> tuple[dict[str, Any], list, list[str]]:
    names = _args(root)
    attr = _kids(root, "attr")
    fields = {
        "format": "KiCad footprint", **_stated(root), "name": names[0][:120] if names else None,
        "layer": _value(root, "layer"), "attr": _args(attr[0]) if attr else [],
        "reference": _property(root, "Reference", "reference"), "value": _property(root, "Value", "value"),
        "derived": {"method": _COUNTED, "n_pads": len(_kids(root, "pad"))},
    }
    return fields, [], [names[0] if names else "", fields["reference"] or "", fields["value"] or ""]


def _worksheet(root: list) -> tuple[dict[str, Any], list, list[str]]:
    stated = ("version", "generator", "paper", "title_block")  # about the file, not drawn on the frame
    kinds = Counter(_head(child) for child in root[1:] if type(child) is list and _head(child) not in stated)
    fields = {
        "format": "KiCad worksheet", **_stated(root), "title_block": _title_block(root),
        "derived": {"method": _COUNTED + " as drawn on the frame, the file's own nodes left out",
                    "items": dict(kinds.most_common(40))},
    }
    return fields, [], list(fields["title_block"].values())


class KicadConnector:
    id = "kicad"
    version = "2"
    extensions = ("kicad_pcb", "kicad_sch", "kicad_sym", "kicad_mod", "kicad_wks")

    def extract(self, ctx: ExtractContext) -> Iterable[AssetDraft]:
        rec = ctx.file
        if rec.size > MAX_FILE_MB << 20:
            yield _registered(rec, f"larger than {MAX_FILE_MB} MB: registered, not parsed")
            return
        text = ctx.read_text()
        if "\x00" in text[:8192]:
            raise ValueError("KiCad file could not be read: it holds binary data")
        root, note = _kicad_root(text)
        kind = _FORMS[_head(root)][0]
        if kind == "pcb":
            fields, parts, names = _board(root)
        elif kind == "schematic":
            fields, parts, names = _kicad_schematic(root)
        elif _head(root) in ("footprint", "module"):
            fields, parts, names = _footprint_file(root)
        elif kind == "symbol_library":
            fields, parts, names = _symbol_library(root)
        else:
            fields, parts, names = _worksheet(root)
        fields = _compact({**catalog_fields(rec), **fields})
        if len(parts) > MAX_COMPONENTS:
            note = "; ".join(filter(None, [note, f"only the first {MAX_COMPONENTS} of {len(parts)} parts are assets"]))
        if note:
            fields["note"] = note
        text = _text(rec.name, *names)
        shown = fields.get("title_block", {}).get("title")
        yield AssetDraft(
            kind=kind, title=f"{rec.name} · {shown}"[:300] if shown else rec.name, locator="root", text=text,
            fields=fields, tags=[kind, rec.ext], level=Level.PARSED, method="deterministic",
            evidence={"text_sha256": text_hash(text), "derived": fields["derived"]["method"]},
        )
        part_source = "symbol" if kind == "schematic" else "footprint"
        yield from _components(rec, parts, "ref", part_source, "footprint")


# ------------------------------------------------------------------------- Eagle
def _eagle_nets(groups: Iterable[ElementTree.Element], link: str) -> tuple[list[str], dict[str, int]]:
    """Net names in file order, and how many pads or pins each one joins."""
    names: list[str] = []
    counts: dict[str, int] = {}
    for group in groups:
        name = (group.get("name") or "")[:120]
        if name and name not in counts:
            names.append(name)
            counts[name] = sum(1 for _ in group.iter(link))
    return names, dict(islice(counts.items(), MAX_NAMES))


def _eagle_parts(group: ElementTree.Element | None, package: str) -> list[dict[str, Any]]:
    """The placed parts: the ``elements`` of a board or the ``parts`` of a schematic, attributes as written."""
    out: list[dict[str, Any]] = []
    for item in group if group is not None else ():
        name = item.get("name")
        if not name:
            continue
        part: dict[str, Any] = {"reference": name[:80], "value": (item.get("value") or "")[:200],
                                "library": item.get("library"), package: item.get(package)}
        part.update({key: _number(item.get(key)) for key in ("x", "y") if item.get(key) is not None})
        if item.get("rot"):
            part["rotation"] = item.get("rot")
        out.append(part)
    return out


def _eagle(drawing: ElementTree.Element, version: str | None) -> tuple[str, dict[str, Any], list[dict[str, Any]], list[str]]:
    layers = [{"number": _number(layer.get("number")), "name": layer.get("name")}
              for layer in drawing.findall("layers/layer")][:MAX_NAMES]
    board, schematic = drawing.find("board"), drawing.find("schematic")
    if board is not None:
        parts = _eagle_parts(board.find("elements"), "package")
        nets, links = _eagle_nets(board.findall("signals/signal"), "contactref")
        rules = {item.get("name"): item.get("value") for item in board.findall("designrules/param") if item.get("name")}
        kind, fmt, package, what = "pcb", "Eagle board", "package", "pads counts the contactref elements of each signal"
        derived = {"n_parts": len(parts), "n_nets": len(nets), "pads": links}
    elif schematic is not None:
        parts = _eagle_parts(schematic.find("parts"), "device")
        nets, links = _eagle_nets(schematic.findall("sheets/sheet/nets/net"), "pinref")
        kind, fmt, package, what = "schematic", "Eagle schematic", "device", "pins counts the pinref elements of each net"
        derived = {"n_parts": len(parts), "n_nets": len(nets), "n_sheets": len(schematic.findall("sheets/sheet")),
                   "pins": links}
    else:
        raise ValueError("Eagle file could not be read: it holds neither a board nor a schematic")
    derived["method"] = _COUNTED + "; " + what
    fields: dict[str, Any] = {
        "format": fmt, "version": version, "layers": layers,
        "parts": [{key: part.get(key) for key in ("reference", "value", package)} for part in parts[:MAX_NAMES]],
        "nets": nets[:MAX_NAMES], "derived": derived,
    }
    if board is not None:
        fields["design_rules"] = dict(islice(rules.items(), 80))
    names = [*(f"{part['reference']} {part['value']}".strip() for part in parts), *nets,
             *(layer["name"] or "" for layer in layers)]
    return kind, fields, parts, names


class EagleConnector:
    id = "eagle"
    version = "2"
    extensions = ("schdoc", "pcbdoc", "prjpcb", "brd", "sch")

    def extract(self, ctx: ExtractContext) -> Iterable[AssetDraft]:
        rec = ctx.file
        if rec.size > MAX_FILE_MB << 20:
            yield _registered(rec, f"larger than {MAX_FILE_MB} MB: registered, not parsed")
            return
        data = ctx.read_bytes()
        if data[:8].startswith(OLE_MAGIC):
            yield _registered(rec, "a binary Altium document (OLE compound file): registered, not parsed")
            return
        if b"\x00" in data[:8192]:
            yield _registered(rec, "a binary file, not Eagle XML: registered, not parsed")
            return
        if not ctx.read_text(limit=512).lstrip().startswith("<"):
            yield _registered(rec, "not an Eagle XML document: registered, not parsed")
            return
        if _ENTITY.search(data):  # entities can make a small file expand without end
            yield _registered(rec, "declares XML entities: registered, not parsed")
            return
        try:
            root = ElementTree.fromstring(data)
        except ElementTree.ParseError as exc:
            raise ValueError(f"Eagle file could not be read: {str(exc)[:160]}") from exc
        if root.tag != "eagle":
            raise ValueError(f"Eagle file could not be read: its root element is {root.tag!r}, not 'eagle'")
        drawing = root.find("drawing")
        if drawing is None:
            raise ValueError("Eagle file could not be read: it holds no drawing")
        kind, fields, parts, names = _eagle(drawing, root.get("version"))
        fields = _compact({**catalog_fields(rec), **fields})
        text = _text(rec.name, *names)
        yield AssetDraft(
            kind=kind, title=rec.name, locator="root", text=text, fields=fields, tags=[kind, rec.ext],
            level=Level.PARSED, method="deterministic",
            evidence={"text_sha256": text_hash(text), "derived": fields["derived"]["method"]},
        )
        # A board places elements and names their package; a schematic lists parts and names their device.
        yield from _components(rec, parts, "part", "element" if kind == "pcb" else "part",
                               "package" if kind == "pcb" else "device")


# -------------------------------------------------------------------------- shared
def _registered(rec: FileRecord, note: str) -> AssetDraft:
    """The catalog entry of a file that was not read, saying why."""
    draft = catalog_draft(rec)
    draft.fields["note"] = note
    return draft


def _compact(fields: dict[str, Any]) -> dict[str, Any]:
    """Without the keys that hold nothing: what a file does not state is left out, never filled in."""
    return {key: value for key, value in fields.items() if value not in (None, "", [], {})}


def _text(*parts: str) -> str:
    """Searchable text: the given strings, one per line, each once."""
    return "\n".join(dict.fromkeys(part for part in parts if part))[:MAX_TEXT]


def _locators(prefix: str, names: list[str]) -> list[str]:
    """``prefix:name`` for each part. A name written twice gets a number: assets are keyed by locator."""
    seen: Counter[str] = Counter()
    out: list[str] = []
    for name in names:
        seen[name] += 1
        out.append(f"{prefix}:{name}" if seen[name] == 1 else f"{prefix}:{name}#{seen[name]}")
    return out


def _part_base(rec: FileRecord) -> dict[str, Any]:
    """A file's own facts for a part's asset. The names of its neighbours stay with the file's asset."""
    return {key: value for key, value in catalog_fields(rec).items() if key != "siblings"}


def _components(rec: FileRecord, parts: list[dict[str, Any]], prefix: str, source: str,
                named: str) -> Iterable[AssetDraft]:
    """One asset per placed part, found on its own by the reference it carries."""
    base = _part_base(rec)
    kept = parts[:MAX_COMPONENTS]
    for part, locator in zip(kept, _locators(prefix, [part["reference"] for part in kept]), strict=True):
        words = [str(part[key]) for key in ("reference", "value", named) if part.get(key)]
        yield AssetDraft(
            kind="component", title=" · ".join(words)[:300], locator=locator, text=" ".join(words),
            fields={**base, **part}, tags=["component", rec.ext], level=Level.PARSED, method="deterministic",
            evidence={"source": source}, parent="root",
        )


# ----------------------------------------------------------- IPC-2581 Rev B/C XML
_IPC_UNIT_TO_MM = {
    "mm": 1.0,
    "millimeter": 1.0,
    "millimeters": 1.0,
    "mil": 0.0254,
    "mils": 0.0254,
    "inch": 25.4,
    "inches": 25.4,
    "in": 25.4,
    "micron": 0.001,
    "microns": 0.001,
    "um": 0.001,
    "cm": 10.0,
}


def _xml_local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _xml_attrs_ci(elem: ElementTree.Element) -> dict[str, str]:
    return {k.lower(): v.strip() for k, v in elem.attrib.items() if v is not None and v.strip()}


def _to_mm(raw: Any, unit: str = "mm") -> float | None:
    val = _number(str(raw)) if raw is not None else None
    if not isinstance(val, (int, float)) or isinstance(val, bool) or not math.isfinite(float(val)):
        return None
    factor = _IPC_UNIT_TO_MM.get((unit or "mm").strip().lower(), 1.0)
    return round(float(val) * factor, 6)


def _impedance_entry(
    attrs: dict[str, str],
    *,
    spec_name: str | None = None,
    prop_name: str | None = None,
    default_unit: str = "mm",
) -> dict[str, Any]:
    """Normalize an IPC-2581 ``<Impedance>`` / ``<ImpedanceConstraint>`` record."""
    imp_type = attrs.get("type") or attrs.get("impedancetype") or ""
    imp_name = attrs.get("name") or ""
    val_raw = (
        attrs.get("value")
        or attrs.get("target")
        or attrs.get("ohms")
        or attrs.get("singleended")
        or attrs.get("z0")
    )
    diff_raw = attrs.get("differential") or attrs.get("zdiff")
    val_num = _number(val_raw)
    diff_num = _number(diff_raw)
    is_diff = "diff" in (imp_type + " " + imp_name + " " + (prop_name or "")).lower() or diff_num is not None
    entry: dict[str, Any] = {}
    if spec_name:
        entry["spec"] = spec_name
    if imp_name:
        entry["name"] = imp_name[:120]
    if prop_name:
        entry["property"] = prop_name[:120]
    if imp_type:
        entry["type"] = imp_type[:60]
    if val_num is not None:
        entry["value"] = val_num
    elif diff_num is not None:
        entry["value"] = diff_num
    if isinstance(diff_num, (int, float)) and not isinstance(diff_num, bool):
        entry["zdiff_ohm"] = float(diff_num)
    elif isinstance(val_num, (int, float)) and not isinstance(val_num, bool):
        entry["zdiff_ohm" if is_diff else "z0_ohm"] = float(val_num)
    tol = _number(attrs.get("tolerance") or attrs.get("tol"))
    if tol is not None:
        entry["tolerance"] = tol
    layer_ref = attrs.get("layerref") or attrs.get("layer")
    if layer_ref:
        entry["layer"] = layer_ref[:80]
    net_ref = attrs.get("netref") or attrs.get("net")
    if net_ref:
        entry["net"] = net_ref[:120]
    width_raw = attrs.get("linewidth") or attrs.get("tracewidth") or attrs.get("width")
    if width_raw:
        w_mm = _to_mm(width_raw, attrs.get("widthunit") or attrs.get("units") or default_unit)
        if w_mm is not None and w_mm > 0:
            entry["width_mm"] = w_mm
    unit_s = attrs.get("propertyunit") or attrs.get("unit") or "ohm"
    entry["unit"] = unit_s[:40]
    return entry


def _as_num_or_str(raw: str | None) -> int | float | str | None:
    if raw is None:
        return None
    s = raw.strip()
    if not s:
        return None
    num = _number(s)
    if isinstance(num, (int, float)) and not isinstance(num, bool):
        return num
    return s[:120]


def parse_ipc2581_pcb(data: bytes) -> dict[str, Any]:
    """Single-pass clean-room stdlib parser for IPC-2581 Rev B/C XML PCB exchange files.

    Extracts board metadata, numeric dielectric ``substrate`` (``er``,
    ``tan_delta``, ``h_mm``), stackup layers (preserving raw ``thickness``,
    explicit zero ``tol_plus``/``tol_minus``, and normalized ``thickness_mm``),
    pad-to-net SMD connectivity, trace widths, vias, controlled-impedance rules
    (``z0_ohm``, ``zdiff_ohm``, ``layer``, ``width_mm``), components, and nets.
    Rejects ``<!ENTITY`` declarations before XML parsing.
    """
    if not data or not data.strip():
        raise ValueError("IPC-2581 file could not be read: the file is empty")
    if _ENTITY.search(data):
        raise ValueError("IPC-2581 file declares XML entities: refused")
    root = ElementTree.fromstring(data)
    root_tag = _xml_local(root.tag)
    if root_tag.lower() != "ipc-2581":
        raise ValueError(f"IPC-2581 file could not be read: unexpected root element <{root_tag}>")

    root_attrs = _xml_attrs_ci(root)
    revision = root_attrs.get("revision") or None

    # Default coordinate unit from <CadHeader units="..."/>.
    default_unit = "mm"
    for elem in root.iter():
        if _xml_local(elem.tag).lower() == "cadheader":
            u = _xml_attrs_ci(elem).get("units")
            if u and u.lower() in _IPC_UNIT_TO_MM:
                default_unit = u.lower()
                break

    board_name = ""
    layer_meta: dict[str, dict[str, str]] = {}
    spec_props: dict[str, dict[str, Any]] = {}
    impedances: list[dict[str, Any]] = []
    line_descs: dict[str, float] = {}
    in_spec_impedances: set[int] = set()

    for elem in root.iter():
        tag = _xml_local(elem.tag).lower()
        attrs = _xml_attrs_ci(elem)
        if tag in ("ecad", "step", "board", "design") and not board_name:
            board_name = attrs.get("name") or attrs.get("stepname") or ""
        elif tag == "layer":
            lname = attrs.get("name") or ""
            if lname:
                meta = layer_meta.setdefault(lname, {})
                if attrs.get("layerfunction") or attrs.get("type"):
                    meta["type"] = attrs.get("layerfunction") or attrs["type"]
                if attrs.get("material"):
                    meta["material"] = attrs["material"]
        elif tag == "linedesc" and attrs.get("id"):
            w_mm = _to_mm(attrs.get("linewidth") or attrs.get("width"), attrs.get("units") or default_unit)
            if w_mm is not None and w_mm > 0:
                line_descs[attrs["id"]] = w_mm
        elif tag == "spec":
            sname = attrs.get("name") or ""
            info: dict[str, Any] = {}
            for child in elem.iter():
                ctag = _xml_local(child.tag).lower()
                ca = _xml_attrs_ci(child)
                if ctag == "dielectric":
                    for k in ("material", "dielectricmaterial"):
                        if ca.get(k):
                            info["material"] = ca[k][:80]
                    for k in ("er", "dk", "dielectricconstant", "permittivity"):
                        num = _number(ca.get(k))
                        if isinstance(num, (int, float)) and not isinstance(num, bool) and num > 0:
                            info["er"] = float(num)
                    for k in ("tan_delta", "tandelta", "df", "losstangent", "dissipationfactor"):
                        num = _number(ca.get(k))
                        if isinstance(num, (int, float)) and not isinstance(num, bool) and num >= 0:
                            info["tan_delta"] = float(num)
                    if ca.get("thickness"):
                        raw_t = _as_num_or_str(ca["thickness"])
                        if raw_t is not None:
                            info["thickness"] = raw_t
                        h_val = _to_mm(ca["thickness"], ca.get("units") or default_unit)
                        if h_val is not None and h_val > 0:
                            info["h_mm"] = h_val
                elif ctag == "general":
                    if ca.get("type") == "MATERIAL" and ca.get("comment"):
                        info.setdefault("material", ca["comment"][:80])
                elif ctag == "property":
                    ptxt = (ca.get("text") or ca.get("name") or "").lower()
                    pval = ca.get("value") or ca.get("comment") or ""
                    punit = ca.get("propertyunit") or ca.get("unit") or ""
                    if not pval:
                        continue
                    if ptxt in ("er", "dk", "dielectricconstant", "permittivity"):
                        num = _number(pval)
                        if isinstance(num, (int, float)) and not isinstance(num, bool) and num > 0:
                            info["er"] = float(num)
                    elif ptxt in ("df", "tandelta", "tan_delta", "losstangent", "dissipationfactor"):
                        num = _number(pval)
                        if isinstance(num, (int, float)) and not isinstance(num, bool) and num >= 0:
                            info["tan_delta"] = float(num)
                    elif ptxt in ("material", "dielectricmaterial"):
                        info["material"] = pval[:80]
                    elif ptxt == "thickness":
                        info["thickness"] = f"{pval} {punit}".strip() if punit else _as_num_or_str(pval)
                        h_val = _to_mm(pval, punit or default_unit)
                        if h_val is not None and h_val > 0:
                            info["h_mm"] = h_val
                    elif "impedance" in ptxt and len(impedances) < MAX_NAMES:
                        impedances.append(
                            _impedance_entry(
                                {**ca, "value": pval, "unit": punit or "ohm"},
                                spec_name=sname or None,
                                prop_name=ca.get("text") or ca.get("name") or "impedance",
                                default_unit=default_unit,
                            )
                        )
                elif ctag in ("impedance", "impedanceconstraint"):
                    in_spec_impedances.add(id(child))
                    if len(impedances) < MAX_NAMES:
                        impedances.append(
                            _impedance_entry(ca, spec_name=sname or None, default_unit=default_unit)
                        )
            if attrs.get("impedance") and len(impedances) < MAX_NAMES:
                impedances.append(
                    _impedance_entry(
                        {"value": attrs["impedance"], "unit": attrs.get("unit") or "ohm"},
                        spec_name=sname or None,
                        default_unit=default_unit,
                    )
                )
            if sname and info:
                spec_props[sname] = info
        elif tag in ("impedance", "impedanceconstraint") and id(elem) not in in_spec_impedances:
            entry = _impedance_entry(attrs, default_unit=default_unit)
            if any(entry.get(k) is not None for k in ("value", "type", "name", "z0_ohm", "zdiff_ohm")):
                if len(impedances) < MAX_NAMES and entry not in impedances:
                    impedances.append(entry)

    stackup_layers: list[dict[str, Any]] = []
    substrate: dict[str, Any] | None = None
    for elem in root.iter():
        if _xml_local(elem.tag).lower() != "stackuplayer":
            continue
        if len(stackup_layers) >= 200:
            break
        attrs = _xml_attrs_ci(elem)
        lname = attrs.get("layerorgroupref") or attrs.get("name") or attrs.get("layerref") or ""
        lm = layer_meta.get(lname, {})
        ltype = attrs.get("type") or attrs.get("layerfunction") or lm.get("type") or ""
        material = attrs.get("material") or lm.get("material") or ""
        l_unit = attrs.get("units") or default_unit
        raw_thickness = _as_num_or_str(attrs.get("thickness"))
        tol_plus = _as_num_or_str(attrs.get("tolplus"))
        tol_minus = _as_num_or_str(attrs.get("tolminus"))
        h_mm = _to_mm(attrs.get("thickness"), l_unit) if attrs.get("thickness") else None
        er_raw = _number(attrs.get("er") or attrs.get("dk") or attrs.get("dielectricconstant") or attrs.get("permittivity"))
        er_val = float(er_raw) if isinstance(er_raw, (int, float)) and not isinstance(er_raw, bool) and er_raw > 0 else None
        td_raw = _number(attrs.get("tan_delta") or attrs.get("tandelta") or attrs.get("df") or attrs.get("losstangent"))
        td_val = float(td_raw) if isinstance(td_raw, (int, float)) and not isinstance(td_raw, bool) and td_raw >= 0 else None

        for child in elem.iter():
            ctag = _xml_local(child.tag).lower()
            if ctag in ("specref", "spec"):
                ca = _xml_attrs_ci(child)
                ref = ca.get("id") or ca.get("ref") or ca.get("name") or ""
                sp = spec_props.get(ref)
                if sp:
                    material = material or str(sp.get("material") or "")
                    if raw_thickness is None and sp.get("thickness") is not None:
                        raw_thickness = sp["thickness"]
                    if h_mm is None and sp.get("h_mm") is not None:
                        h_mm = float(sp["h_mm"])
                    if er_val is None and sp.get("er") is not None:
                        er_val = float(sp["er"])
                    if td_val is None and sp.get("tan_delta") is not None:
                        td_val = float(sp["tan_delta"])

        layer_entry: dict[str, Any] = {"name": lname}
        if ltype:
            layer_entry["type"] = ltype
        if material:
            layer_entry["material"] = material
        if raw_thickness is not None:
            layer_entry["thickness"] = raw_thickness
        if h_mm is not None:
            layer_entry["thickness_mm"] = h_mm
        if tol_plus is not None:
            layer_entry["tol_plus"] = tol_plus
        if tol_minus is not None:
            layer_entry["tol_minus"] = tol_minus
        if er_val is not None:
            layer_entry["er"] = er_val
        if td_val is not None:
            layer_entry["tan_delta"] = td_val
        stackup_layers.append(layer_entry)

        if substrate is None and (er_val is not None or td_val is not None or "diel" in ltype.lower() or "core" in ltype.lower() or "prepreg" in ltype.lower()):
            cand: dict[str, Any] = {}
            if material:
                cand["name"] = material[:80]
            elif lname:
                cand["name"] = lname[:80]
            if er_val is not None:
                cand["er"] = er_val
            if td_val is not None:
                cand["tan_delta"] = td_val
            if h_mm is not None:
                cand["h_mm"] = h_mm
            if any(k in cand for k in ("er", "tan_delta", "h_mm")):
                substrate = cand

    components: list[dict[str, Any]] = []
    comp_seen: set[str] = set()
    nets: list[str] = []
    net_seen: set[str] = set()
    pad_to_net: list[dict[str, Any]] = []
    trace_widths_set: set[float] = set()
    trace_layers_set: set[str] = set()
    n_segments = 0
    via_drills_set: set[float] = set()
    via_items: list[dict[str, Any]] = []

    for elem in root.iter():
        tag = _xml_local(elem.tag).lower()
        attrs = _xml_attrs_ci(elem)
        if tag == "component":
            ref = attrs.get("refdes") or attrs.get("name") or ""
            if ref and ref not in comp_seen:
                comp_seen.add(ref)
                if len(components) < MAX_NAMES:
                    comp: dict[str, Any] = {"ref": ref[:80]}
                    if attrs.get("part"):
                        comp["part"] = attrs["part"][:120]
                    if attrs.get("packageref"):
                        comp["package"] = attrs["packageref"][:120]
                    if attrs.get("layerref"):
                        comp["layer"] = attrs["layerref"][:80]
                    components.append(comp)
        elif tag in ("logicalnet", "phynet", "net"):
            nname = attrs.get("name") or ""
            if nname and nname not in net_seen:
                net_seen.add(nname)
                if len(nets) < MAX_NAMES:
                    nets.append(nname[:120])
            for child in elem.iter():
                ctag = _xml_local(child.tag).lower()
                if ctag in ("pinref", "padref"):
                    ca = _xml_attrs_ci(child)
                    cref = ca.get("componentref") or ca.get("refdes") or ""
                    cpin = ca.get("pin") or ca.get("pad") or ""
                    if (cref or cpin) and len(pad_to_net) < MAX_NAMES:
                        pad_to_net.append({
                            "reference": cref[:80],
                            "pad": cpin[:40],
                            "net": nname[:120],
                            "type": ca.get("padtype") or "smd",
                        })
        elif tag == "line":
            n_segments += 1
            ld_ref = None
            for child in elem:
                if _xml_local(child.tag).lower() == "linedescref":
                    ld_ref = _xml_attrs_ci(child).get("id")
                    break
            w_mm = line_descs.get(ld_ref) if ld_ref else _to_mm(attrs.get("linewidth") or attrs.get("width"), attrs.get("units") or default_unit)
            if w_mm is not None and w_mm > 0:
                trace_widths_set.add(w_mm)
            if attrs.get("layerref"):
                trace_layers_set.add(attrs["layerref"][:60])
        elif tag == "hole":
            plating = (attrs.get("platingstatus") or "").lower()
            d_mm = _to_mm(attrs.get("diameter") or attrs.get("drill"), attrs.get("units") or default_unit)
            if d_mm is not None and d_mm > 0 and ("via" in (attrs.get("name") or "").lower() or plating in ("via", "plated", "")):
                via_drills_set.add(d_mm)
                if len(via_items) < MAX_NAMES:
                    v_item: dict[str, Any] = {"drill_mm": d_mm}
                    if attrs.get("name"):
                        v_item["name"] = attrs["name"][:60]
                    via_items.append(v_item)
        elif tag == "via":
            d_mm = _to_mm(attrs.get("diameter") or attrs.get("drill"), attrs.get("units") or default_unit)
            if d_mm is not None and d_mm > 0:
                via_drills_set.add(d_mm)
            if len(via_items) < MAX_NAMES:
                v_item = {}
                if d_mm is not None:
                    v_item["drill_mm"] = d_mm
                if attrs.get("netref") or attrs.get("net"):
                    v_item["net"] = (attrs.get("netref") or attrs.get("net") or "")[:120]
                if v_item:
                    via_items.append(v_item)

    if not board_name:
        for elem in root.iter():
            tag = _xml_local(elem.tag).lower()
            if tag in ("step", "content", "header"):
                attrs = _xml_attrs_ci(elem)
                if attrs.get("name"):
                    board_name = attrs["name"]
                    break

    trace_widths_mm = sorted(trace_widths_set)
    via_drills_mm = sorted(via_drills_set)
    derived: dict[str, Any] = {
        "method": "counts of stackup layers, impedance constraints, unique components and nets in the parsed IPC-2581 XML (dimensions normalized to mm)",
        "n_layers": len(stackup_layers),
        "n_stackup_layers": len(stackup_layers),
        "n_impedance_constraints": len(impedances),
        "n_components": len(comp_seen),
        "n_nets": len(net_seen),
        "n_pad_to_net": len(pad_to_net),
        "n_segments": n_segments,
        "n_vias": len(via_items),
        "components_capped": len(comp_seen) > len(components),
        "nets_capped": len(net_seen) > len(nets),
    }
    if trace_widths_mm:
        derived["trace_widths_mm"] = trace_widths_mm
    if via_drills_mm:
        derived["via_drill_sizes_mm"] = via_drills_mm

    out: dict[str, Any] = {
        "format": "IPC-2581",
        "revision": revision,
        "board_name": board_name or None,
        "units": default_unit,
        "substrate": substrate,
        "stackup": stackup_layers,
        "components": components,
        "nets": nets,
        "pad_to_net": pad_to_net,
        "impedance_constraints": impedances,
        "derived": derived,
    }
    if n_segments or trace_widths_mm:
        out["traces"] = {
            "n_segments": n_segments,
            "trace_widths_mm": trace_widths_mm,
            "min_trace_width_mm": trace_widths_mm[0] if trace_widths_mm else None,
            "max_trace_width_mm": trace_widths_mm[-1] if trace_widths_mm else None,
            "layers": sorted(trace_layers_set),
        }
    if via_items:
        out["vias"] = {
            "n_vias": len(via_items),
            "drill_sizes_mm": via_drills_mm,
            "items": via_items,
        }
    return _compact(out)
