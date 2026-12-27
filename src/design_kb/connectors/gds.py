"""GDSII and OASIS layout files: the cell tree, the layers, and what each top layer draws.

The GDSII stream format is a flat list of records — a two-byte big-endian
length, a record type, a data type, then the payload — so it is walked here
directly: which cells are never placed anywhere and are therefore top, what
each cell is made of and where it is placed, the element counts per layer and
datatype, the strings the file writes, and the two numbers of the ``UNITS``
record. OASIS compresses and indexes the same information into a binary
container with no such record list; it is read through gdstk when the ``gds``
extra is installed, and the connector steps aside for OASIS until then.

Nothing here measures a layout. The two things worked out from what was read
sit under ``derived`` next to the way they were found: the extent of the
recorded coordinates, and the share of a top cell's extent that the boundaries
on each of its layers cover — the shoelace sum over each closed boundary's
recorded points. Overlapping polygons count each time they are drawn; whether
a layer is metal is not ours to say.

A record that states a length the file does not hold stops the walk: what was
read stands, and the layout says where it stopped. A file with no readable
records at all is registered with a note, never failed.
"""

from __future__ import annotations

import math
import os
import shutil
import struct
from collections import Counter
from collections.abc import Iterable, Iterator
from importlib import import_module
from pathlib import Path
from typing import Any

from ..contracts import AssetDraft, ExtractContext, Level
from .catalog import catalog_draft, catalog_fields

MAX_MB = 64
MAX_CELLS_KEPT = 200  # cells listed in the layout's fields
MAX_CELL_ASSETS = 100  # cells that get an asset of their own
MAX_LAYERS_KEPT = 200
MAX_TEXTS = 50
MAX_ELEMENTS = 400_000  # element records walked; past this the walk stops and says so
MAX_REFERENCES = 400

# GDSII record and data types. These numbers are the format's, not a choice made here.
_HEADER, _BGNLIB, _LIBNAME, _UNITS, _ENDLIB = 0x00, 0x01, 0x02, 0x03, 0x04
_BGNSTR, _STRNAME, _ENDSTR = 0x05, 0x06, 0x07
_BOUNDARY, _PATH, _SREF, _AREF, _TEXT, _NODE, _BOX = 0x08, 0x09, 0x0A, 0x0B, 0x0C, 0x15, 0x2D
_LAYER, _XY, _ENDEL, _SNAME, _STRING = 0x0D, 0x10, 0x11, 0x12, 0x19
_DATATYPE, _TEXTTYPE, _NODETYPE, _BOXTYPE = 0x0E, 0x16, 0x2A, 0x2E
_KINDS = {_BOUNDARY: "boundary", _PATH: "path", _SREF: "sref", _AREF: "aref",
          _TEXT: "text", _NODE: "node", _BOX: "box"}
_SUBTYPES = {_DATATYPE: "datatype", _TEXTTYPE: "texttype", _NODETYPE: "nodetype", _BOXTYPE: "boxtype"}
_I2, _I4 = 0x02, 0x03


def library(name: str):
    """An optional library, or None when its extra is not installed."""
    try:
        return import_module(name)
    except ImportError:
        return None


class _Broken(Exception):
    """A record that states a length the file does not hold."""


class _Cell:
    """What one structure was seen to hold, gathered while the records are walked."""

    __slots__ = ("name", "elements", "layers", "references", "texts", "low", "high", "area", "points")

    def __init__(self, name: str) -> None:
        self.name = name
        self.elements: Counter[str] = Counter()
        self.layers: Counter[tuple[int, int, str]] = Counter()  # (layer, datatype or type, kind)
        self.references: list[str] = []
        self.texts: list[str] = []
        self.low = [math.inf, math.inf]
        self.high = [-math.inf, -math.inf]
        self.area: dict[int, float] = {}  # layer -> drawn boundary area, in database units squared
        self.points = 0

    def see(self, x: float, y: float) -> None:
        self.low[0], self.high[0] = min(self.low[0], x), max(self.high[0], x)
        self.low[1], self.high[1] = min(self.low[1], y), max(self.high[1], y)


def _records(data: bytes) -> Iterator[tuple[int, int, bytes]]:
    """(record type, data type, payload) for each record, until ENDLIB or a broken record."""
    offset, size = 0, len(data)
    while offset + 4 <= size:
        length, rtype, dtype = struct.unpack_from(">HBB", data, offset)
        if length < 4 or length % 2 or offset + length > size:
            raise _Broken(f"the record at byte {offset} states a length of {length} the file does not hold")
        yield rtype, dtype, data[offset + 4:offset + length]
        offset += length
        if rtype == _ENDLIB:
            return


def _ascii(payload: bytes) -> str:
    return payload.split(b"\0", 1)[0].decode("latin-1", "replace").strip()[:200]


def _int(payload: bytes, dtype: int) -> int | None:
    width = 2 if dtype == _I2 else 4 if dtype == _I4 else 0
    if not width or len(payload) < width:
        return None
    return int.from_bytes(payload[:width], "big", signed=True)


def _int_pairs(payload: bytes, dtype: int) -> list[tuple[int, int]]:
    """The (x, y) pairs of an XY record; points of another width are skipped."""
    width = 2 if dtype == _I2 else 4 if dtype == _I4 else 0
    if not width or len(payload) % (2 * width):
        return []
    return list(struct.iter_unpack(">2h" if width == 2 else ">2i", payload))


def _real8(payload: bytes) -> float:
    """A GDSII REAL_8: one sign bit, a base-16 exponent biased by 64, a 56-bit fraction."""
    if len(payload) < 8:
        return math.nan
    exponent = (payload[0] & 0x7F) - 64
    mantissa = int.from_bytes(payload[1:8], "big")
    if mantissa == 0 and exponent == -64:
        return 0.0
    value = math.ldexp(mantissa, 4 * exponent - 56)
    return -value if payload[0] & 0x80 else value


def _units(payload: bytes) -> tuple[float | None, float | None]:
    """The two numbers of a UNITS record: user units per database unit, then metres per db unit.

    The format writes them as eight-byte reals, but gdstk labels the record
    with the data type of a four-byte real; the payload length decides here.
    """
    if len(payload) >= 16:
        return _real8(payload[:8]), _real8(payload[8:16])
    return None, None


def _shoelace(points: list[tuple[int, int]]) -> float:
    """The area of the closed polygon the recorded points run around, in database units squared."""
    if len(points) > 1 and points[0] == points[-1]:
        points = points[:-1]  # boundaries repeat their first point to close
    if len(points) < 3:
        return 0.0
    total = 0.0
    for (x0, y0), (x1, y1) in zip(points, points[1:] + points[:1], strict=True):
        total += x0 * y1 - x1 * y0
    return abs(total) / 2


class _Walk:
    """One pass over the records of a GDSII file."""

    def __init__(self) -> None:
        self.lib: dict[str, Any] = {"format": "GDSII"}
        self.cells: list[_Cell] = []
        self.by_name: dict[str, _Cell] = {}
        self.elements = 0
        self.stopped = ""
        self.current: _Cell | None = None
        self.pending: dict[str, Any] = {}

    def run(self, data: bytes) -> None:
        try:
            self._walk(data)
        except _Broken as exc:
            self.stopped = self.stopped or str(exc)
        self.current = None

    def _walk(self, data: bytes) -> None:
        for rtype, dtype, payload in _records(data):
            if rtype == _HEADER:
                version = _int(payload, dtype)
                if version is not None:
                    self.lib["header_version"] = version
            elif rtype == _LIBNAME and payload:
                self.lib["libname"] = _ascii(payload)
            elif rtype == _UNITS:
                user, meters = _units(payload)
                if user is not None and math.isfinite(user) and user > 0:
                    self.lib["user_units_per_db_unit"] = user
                if meters is not None and math.isfinite(meters) and meters > 0:
                    self.lib["db_unit_in_meters"] = meters
            elif rtype == _STRNAME and payload:
                name = _ascii(payload)
                cell = self.by_name.get(name)
                if cell is None:
                    cell = _Cell(name)
                    self.by_name[name] = cell
                    self.cells.append(cell)
                self.current = cell
            elif rtype == _ENDSTR:
                self.current = None
            elif rtype in _KINDS:
                if self.elements >= MAX_ELEMENTS:
                    raise _Broken(f"the walk stopped at {MAX_ELEMENTS:,} elements")
                self.elements += 1
                self.pending = {"kind": _KINDS[rtype]}
            elif rtype == _LAYER:
                value = _int(payload, dtype)
                if value is not None:
                    self.pending["layer"] = value
            elif rtype in _SUBTYPES:
                value = _int(payload, dtype)
                if value is not None:
                    self.pending["subtype"] = value
            elif rtype == _SNAME and payload:
                name = _ascii(payload)
                self.pending["sname"] = name
                if self.current is not None:
                    self.current.references.append(name)
            elif rtype == _STRING and payload:
                self.pending["string"] = _ascii(payload)
            elif rtype == _XY:
                self.pending["xy"] = _int_pairs(payload, dtype)
            elif rtype == _ENDEL:
                self._commit()
            if rtype == _ENDLIB:
                return
        if self.elements:  # the records ran out before ENDLIB: what was read stands
            self.stopped = self.stopped or "the records run out before the library is closed"

    # Cell lookup stays in ``by_name``; a structure named twice keeps what was read of both.
    def _commit(self) -> None:
        pending, cell = self.pending, self.current
        self.pending = {}
        if cell is None or not pending.get("kind"):
            return
        kind = pending["kind"]
        cell.elements[kind] += 1
        layer, subtype = pending.get("layer"), pending.get("subtype")
        if layer is not None:
            cell.layers[(layer, subtype if subtype is not None else -1, kind)] += 1
        if kind == "text":
            text = pending.get("string")
            if text and len(cell.texts) < MAX_TEXTS:
                cell.texts.append(text)
        points = pending.get("xy") or []
        if points:
            if kind == "boundary" and layer is not None:
                cell.area[layer] = cell.area.get(layer, 0.0) + _shoelace(points)
            for x, y in points:
                cell.see(x, y)
                cell.points += 1


def _placed(cells: list[_Cell]) -> set[str]:
    """The names any SREF or AREF points at, whether or not the cell was kept."""
    return {name for cell in cells for name in cell.references}


def _gds(ctx: ExtractContext) -> tuple[dict[str, Any], list[_Cell], list[str]]:
    data = ctx.read_bytes()
    walk = _Walk()
    walk.run(data)
    notes = []
    if walk.stopped:
        notes.append(f"reading stopped: {walk.stopped}; what was read stands")
    if not walk.cells:
        why = f": {walk.stopped}" if walk.stopped else ""
        notes.insert(0, f"no readable GDSII records were found{why}: registered, not parsed")
    return walk.lib, walk.cells, notes


# ---------------------------------------------------------------------- OASIS


def _ref_name(reference: Any) -> str:
    name = getattr(reference, "cell_name", None)
    if not name:
        cell = getattr(reference, "cell", None)
        name = getattr(cell, "name", "")
    return str(name)[:200]


def _oasis(ctx: ExtractContext) -> tuple[dict[str, Any], list[_Cell], list[str]]:
    """OASIS through gdstk: compute full placed set across all cells before truncating."""
    gdstk = library("gdstk")
    if gdstk is None:  # accepts() keeps this from happening; if it does, the file waits at the catalog
        return {}, [], ["no gdstk to read OASIS with: registered, not parsed"]
    oas_path = ctx.file.path
    if os.name == "nt" and not str(oas_path).isascii():
        ctx.work_dir.mkdir(parents=True, exist_ok=True)
        oas_path = ctx.work_dir / "input.oas"
        shutil.copyfile(ctx.file.path, oas_path)
    try:
        lib = gdstk.read_oas(str(oas_path))
    except Exception as exc:
        return {}, [], [f"OASIS could not be read: {type(exc).__name__}: {str(exc)[:160]}; "
                        "registered, not parsed"]
    info: dict[str, Any] = {"format": "OASIS"}
    if getattr(lib, "name", ""):
        info["libname"] = str(lib.name)[:200]
    unit, precision = float(getattr(lib, "unit", 0) or 0), float(getattr(lib, "precision", 0) or 0)
    factor = precision / unit if unit and precision else None
    if factor:
        info["user_units_per_db_unit"] = factor
        info["db_unit_in_meters"] = precision
    cells: list[_Cell] = []
    references = 0
    all_cells = list(getattr(lib, "cells", []) or [])
    info["_total_cells"] = len(all_cells)
    # Compute placed references across ALL cells before truncating to MAX_CELLS_KEPT.
    all_placed: set[str] = set()
    for cell_obj in all_cells:
        for reference in getattr(cell_obj, "references", []) or []:
            all_placed.add(_ref_name(reference))
    info["_all_placed"] = all_placed
    for cell_obj in all_cells[:MAX_CELLS_KEPT]:
        cell = _Cell(str(getattr(cell_obj, "name", ""))[:200])
        cells.append(cell)
        for polygon in getattr(cell_obj, "polygons", []) or []:
            cell.elements["boundary"] += 1
            layer = int(getattr(polygon, "layer", -1))
            cell.layers[(layer, int(getattr(polygon, "datatype", -1)), "boundary")] += 1
            try:
                drawn = float(polygon.area())
            except Exception:
                drawn = 0.0
            # gdstk hands out areas in user units; the walk keeps database units squared, so
            # convert once here and _coverage converts back.
            if factor:
                drawn /= factor * factor
            cell.area[layer] = cell.area.get(layer, 0.0) + drawn
        for path_obj in getattr(cell_obj, "paths", []) or []:
            cell.elements["path"] += 1
            cell.layers[(int(getattr(path_obj, "layer", -1)), int(getattr(path_obj, "datatype", -1)),
                         "path")] += 1
        for label in getattr(cell_obj, "labels", []) or []:
            cell.elements["text"] += 1
            cell.layers[(int(getattr(label, "layer", -1)), int(getattr(label, "texttype", -1)), "text")] += 1
            if len(cell.texts) < MAX_TEXTS and getattr(label, "text", ""):
                cell.texts.append(str(label.text)[:200])
        for reference in getattr(cell_obj, "references", []) or []:
            cell.elements["sref"] += 1
            references += 1
            cell.references.append(_ref_name(reference))
        # The extent of a cell comes from gdstk, which counts what its references place too; the
        # coordinates are not walked again here.
        try:
            box = cell_obj.bounding_box()
        except Exception:
            box = None
        if box:
            (x0, y0), (x1, y1) = box
            # gdstk hands out the box in user units; the walk keeps database units, so come back
            # down by the same factor _extent multiplies up with.
            if factor:
                x0, x1, y0, y1 = x0 / factor, x1 / factor, y0 / factor, y1 / factor
            cell.low, cell.high = [float(x0), float(y0)], [float(x1), float(y1)]
            cell.points = 1  # a recorded extent, not a walked one
    notes = [f"only the first {MAX_CELLS_KEPT} cells are listed"] if len(all_cells) > MAX_CELLS_KEPT else []
    if references:
        info["n_references"] = references
    return info, cells, notes


# ------------------------------------------------------------------- the asset


class GdsConnector:
    id = "gds"
    version = "2"
    extensions = ("gds", "gds2", "oas")
    # OASIS is read through gdstk; the pipeline appends it to the version it records when present,
    # so installing the gds extra has these files read again by an ordinary scan.
    optional = ("gdstk",)

    def accepts(self, path: Path) -> bool:
        # Without gdstk an OASIS file steps aside: it is registered with a note by the constraints
        # connector, and read here once the extra is installed.
        return Path(path).suffix.lower().lstrip(".") != "oas" or library("gdstk") is not None

    def extract(self, ctx: ExtractContext) -> Iterable[AssetDraft]:
        rec = ctx.file
        if rec.size > MAX_MB << 20:
            draft = catalog_draft(rec)
            draft.fields["note"] = f"larger than {MAX_MB} MB: registered, not parsed"
            yield draft
            return
        if rec.ext == "oas":
            lib, cells, notes = _oasis(ctx)
        else:
            lib, cells, notes = _gds(ctx)
        if not cells:
            draft = catalog_draft(rec)
            draft.fields["note"] = notes[0] if notes else (
                f"no readable {'OASIS' if rec.ext == 'oas' else 'GDSII'} records were found: "
                "registered, not parsed")
            yield draft
            return
        placed = lib.pop("_all_placed", None)
        if placed is None:
            placed = _placed(cells)
        if len(cells) > MAX_CELL_ASSETS:
            notes.append(f"{len(cells) - MAX_CELL_ASSETS} more cells have no asset of their own")
        yield _layout(ctx, lib, cells, placed, notes)
        tops_first = [item for item in cells if item.name not in placed] + \
            [item for item in cells if item.name in placed]
        for cell in tops_first[:MAX_CELL_ASSETS]:
            yield _cell(ctx, cell, cell.name not in placed, lib)


def _extent(cell: _Cell, lib: dict[str, Any]) -> dict[str, Any] | None:
    """The extent of the coordinates read for a cell, in the unit the file states."""
    if cell.high[0] < cell.low[0]:  # nothing was read for this cell
        return None
    factor = lib.get("user_units_per_db_unit")
    if factor and math.isfinite(factor) and factor > 0:
        low = [round(cell.low[0] * factor, 6), round(cell.low[1] * factor, 6)]
        high = [round(cell.high[0] * factor, 6), round(cell.high[1] * factor, 6)]
        meters = lib.get("db_unit_in_meters")
        # The first UNITS number says how big one database unit is in user units, so the user unit
        # is that share of the database unit's length in metres.
        unit = (f"user units ({float(f'{meters / factor:.6g}'):g} m each)"
                if meters and math.isfinite(meters) else "user units (the file states no length for them)")
    else:
        low = [round(cell.low[0], 6), round(cell.low[1], 6)]
        high = [round(cell.high[0], 6), round(cell.high[1], 6)]
        unit = "database units (the file states no unit)"
    return {"extent": [low, high], "size": [round(high[0] - low[0], 6), round(high[1] - low[1], 6)],
            "unit": unit}


def _coverage(cell: _Cell, lib: dict[str, Any]) -> dict[str, Any]:
    """What each layer of a top cell covers, as a share of the cell's extent."""
    extent = _extent(cell, lib)
    if not extent:
        return {}
    width, height = extent["size"]
    if width <= 0 or height <= 0:
        return {}
    factor = lib.get("user_units_per_db_unit") or 1.0
    out = {}
    for layer, drawn in sorted(cell.area.items()):
        if drawn > 0:  # drawn is in database units squared; the extent is in user units
            out[str(layer)] = round(drawn * factor * factor / (width * height), 6)
    return out


_COVERAGE_METHOD = ("drawn boundary area summed per layer (the shoelace sum over each closed "
                    "boundary's recorded points) divided by the area of the cell's recorded extent; "
                    "overlapping polygons count each time they are drawn")
_EXTENT_METHOD = ("smallest and largest coordinates of the XY records read, placements included, "
                  "converted to the unit the UNITS record states; nothing was measured")
_OASIS_EXTENT_METHOD = ("the extent gdstk computes for the cell, what it places through references "
                        "included, in the unit the file states; nothing was measured")


def _layout(ctx: ExtractContext, lib: dict[str, Any], cells: list[_Cell], placed: set[str],
            notes: list[str]) -> AssetDraft:
    rec = ctx.file
    total_cells = int(lib.pop("_total_cells", len(cells)))
    tops = [cell.name for cell in cells if cell.name not in placed]
    layers: dict[tuple[int, int], dict[str, Any]] = {}
    for cell in cells:
        for (layer, subtype, kind), count in cell.layers.items():
            entry = layers.setdefault((layer, subtype), {"layer": layer, "datatype": subtype})
            entry[kind] = entry.get(kind, 0) + count
    fields: dict[str, Any] = {
        **catalog_fields(rec), **lib,
        "n_cells": total_cells,
        "top_cells": tops[:MAX_CELLS_KEPT],
        "n_references": sum(len(cell.references) for cell in cells),
        "n_elements": sum(sum(cell.elements.values()) for cell in cells),
        "cells": [
            {"name": cell.name, "elements": dict(cell.elements),
             "references": cell.references[:MAX_REFERENCES]}
            for cell in cells[:MAX_CELLS_KEPT]
        ],
        "layers": sorted(
            ({"layer": entry["layer"], "datatype": entry["datatype"],
              **{kind: count for kind, count in entry.items() if kind not in ("layer", "datatype")}}
             for entry in layers.values()),
            key=lambda entry: (entry["layer"], entry["datatype"]),
        )[:MAX_LAYERS_KEPT],
        "texts": [text for cell in cells[:MAX_CELLS_KEPT] for text in cell.texts][:MAX_TEXTS],
    }
    if total_cells > MAX_CELLS_KEPT:
        fields["cells_omitted"] = total_cells - MAX_CELLS_KEPT
    if len(layers) > MAX_LAYERS_KEPT:
        fields["layers_omitted"] = len(layers) - MAX_LAYERS_KEPT
    whole = _Cell(rec.name)
    for cell in cells:  # the extent of the file: everything every cell was read to hold
        whole.low = [min(a, b) for a, b in zip(whole.low, cell.low, strict=True)]
        whole.high = [max(a, b) for a, b in zip(whole.high, cell.high, strict=True)]
        for layer, drawn in cell.area.items():
            whole.area[layer] = whole.area.get(layer, 0.0) + drawn
    derived: dict[str, Any] = {"n_points": sum(cell.points for cell in cells)}
    extent = _extent(whole, lib)
    if extent:
        derived.update({"extent": extent["extent"], "size": extent["size"], "unit": extent["unit"]})
    coverage = {cell.name: found for cell in cells if cell.name in set(tops)
                for found in (_coverage(cell, lib),) if found}
    if coverage:
        derived["coverage"] = coverage
    derived["method"] = _OASIS_EXTENT_METHOD if lib.get("format") == "OASIS" else _EXTENT_METHOD
    if coverage:
        derived["coverage_method"] = _COVERAGE_METHOD
    fields["derived"] = derived
    if notes:
        fields["notes"] = notes[:10]
    text = "\n".join([rec.name, str(lib.get("libname", "")), *tops, *(cell.name for cell in cells),
                      *fields["texts"]])[:20000]
    return AssetDraft(
        kind="layout", title=f"{rec.name} ({total_cells} cells)", locator="root", text=text,
        fields=fields, tags=["layout", rec.ext, str(lib.get("format", rec.ext)).lower()],
        level=Level.PARSED, method="deterministic",
        evidence={"cells": total_cells, "layers": min(len(layers), MAX_LAYERS_KEPT),
                  "format": str(lib.get("format", rec.ext))},
    )


def _cell(ctx: ExtractContext, cell: _Cell, top: bool, lib: dict[str, Any]) -> AssetDraft:
    rec = ctx.file
    extent = _extent(cell, lib)
    derived: dict[str, Any] = {}
    methods = []
    if extent:
        derived.update({"extent": extent["extent"], "size": extent["size"], "unit": extent["unit"]})
        methods.append(_OASIS_EXTENT_METHOD if lib.get("format") == "OASIS" else _EXTENT_METHOD)
        if top:
            coverage = _coverage(cell, lib)
            if coverage:
                derived["coverage"] = coverage
                methods.append(_COVERAGE_METHOD)
    fields: dict[str, Any] = {
        **catalog_fields(rec), "cell": cell.name, "top": top,
        "elements": dict(cell.elements), "n_elements": sum(cell.elements.values()),
        "references": cell.references[:MAX_REFERENCES],
        "layout_format": lib.get("format"),
    }
    if cell.layers:
        fields["layers"] = [f"{layer}/{subtype}" for (layer, subtype, _kind) in sorted(cell.layers)]
    if derived:
        fields["derived"] = derived
        fields["derived_method"] = "; ".join(methods)
    text = "\n".join([cell.name, *(f"{layer}/{subtype}" for (layer, subtype, _k) in sorted(cell.layers)),
                      *cell.texts])[:20000]
    return AssetDraft(
        kind="cell", title=f"{rec.name} > {cell.name}", locator=f"cell:{cell.name}", text=text,
        fields=fields, tags=["cell", "top" if top else "sub"], level=Level.PARSED,
        method="deterministic", evidence={"elements": sum(cell.elements.values())}, parent="root",
    )
