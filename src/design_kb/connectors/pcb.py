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
    placed: list[dict[str, Any]] = []
    for footprint in footprints:
        reference = _property(footprint, "Reference", "reference")
        if not reference:
            continue  # a logo or a mounting hole: placed, but there is no part to look up by it
        names = _args(footprint)
        placed.append({
            "reference": reference[:80],
            "value": (_property(footprint, "Value", "value") or "")[:200],
            "footprint": (names[0] if names else "")[:120],
            "layer": _value(footprint, "layer"),
            "at": [_number(word) for word in _args(_kids(footprint, "at")[0])[:3]] if _kids(footprint, "at") else None,
        })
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
    if stackup:
        derived["n_stackup_layers"] = len(stackup)
        derived["n_copper_layers"] = sum(
            1 for layer in stackup if "copper" in str(layer.get("type", "")).lower()
        )
        derived["n_dielectric_layers"] = sum(
            1 for layer in stackup if "core" in str(layer.get("type", "")).lower()
            or "prepreg" in str(layer.get("type", "")).lower()
        )
    fields = {
        "format": "KiCad board", **_stated(root), "title_block": _title_block(root), "layers": layers,
        "stackup": stackup,
        "footprints": [{"reference": part["reference"], "value": part["value"]} for part in placed[:MAX_NAMES]],
        "nets": nets[:MAX_NAMES], "derived": derived,
    }
    names = [*fields["title_block"].values(), *(layer["name"] for layer in layers), *nets,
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
