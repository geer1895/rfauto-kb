"""CAD files: what a model is made of, and of what.

Every one of these formats is read for its structure, never for its geometry:
the parts a file names, the units it declares, what kinds of things it is made
of and how many of each. A STEP exchange file is a list of typed records; an
IGES file is fixed-width lines in sections; STL, OBJ and PLY are counts with a
header; DXF is a list of tagged values; 3MF and FreeCAD are containers; the
rest are a header with a body.

Nothing here measures a model. The one exception says so: the extent of the
coordinate points a file holds is reported under ``derived`` together with the
way it was found. It is no more than the smallest and the largest number that
were already in the file.

Who drew a part is not ours to index: author and organisation fields are noted
as dropped and left out.
"""

from __future__ import annotations

import math
import re
import struct
import zipfile
from collections import Counter
from collections.abc import Iterable
from typing import Any

from ..contracts import AssetDraft, ExtractContext, Level
from .archive import _decode_zip_member_name
from .catalog import catalog_draft, catalog_fields

MAX_TEXT_MB = 128
MAX_MEMBER_MB = 16
MAX_POINTS_FOR_EXTENT = 2_000_000
MAX_NAMES = 300
MAX_PARTS = 500

_STEP_HEADER = re.compile(r"(FILE_DESCRIPTION|FILE_NAME|FILE_SCHEMA)\s*\((.*?)\)\s*;", re.DOTALL)
_STEP_ENTITY = re.compile(r"#\d+\s*=\s*\(?\s*([A-Z][A-Z_0-9]*)\s*\(", re.DOTALL)  # a plain or a complex instance
_STEP_PRODUCT = re.compile(
    r"PRODUCT\s*\(\s*'((?:[^']|'')*)'\s*,\s*'((?:[^']|'')*)'\s*,\s*'((?:[^']|'')*)'", re.DOTALL
)
_STEP_USAGE = re.compile(
    r"NEXT_ASSEMBLY_USAGE_OCCURRENCE\s*\(\s*'(?:[^']|'')*'\s*,\s*'((?:[^']|'')*)'\s*,\s*'(?:[^']|'')*'\s*,\s*(#\d+)\s*,\s*(#\d+)",
    re.DOTALL,
)
_STEP_LENGTH = re.compile(r"SI_UNIT\s*\(\s*(\$|\.[A-Z]+\.?)\s*,\s*\.METRE\.\s*\)", re.DOTALL)
_STEP_CONV_UNIT = re.compile(r"CONVERSION_BASED_UNIT\s*\(\s*'((?:[^']|'')*)'", re.DOTALL)
_STEP_POINT = re.compile(
    r"CARTESIAN_POINT\s*\(\s*'(?:[^']|'')*'\s*,\s*\(\s*([-+0-9.Ee]+)\s*,\s*([-+0-9.Ee]+)\s*,\s*([-+0-9.Ee]+)\s*\)",
    re.DOTALL,
)
_STEP_X4 = re.compile(r"\\X4\\([0-9A-Fa-f]+)\\X0\\")
_STEP_X2 = re.compile(r"\\X2\\([0-9A-Fa-f]+)\\X0\\")
_STEP_X1 = re.compile(r"\\X\\([0-9A-Fa-f]{2})")
_STEP_FIELDS = {"FILE_NAME": ("name", "time_stamp"), "FILE_SCHEMA": ("schema",), "FILE_DESCRIPTION": ("description",)}
_STEP_PREFIX = {
    ".MILLI.": "mm",
    ".CENTI.": "cm",
    ".KILO.": "km",
    ".MICRO.": "micron",
    ".NANO.": "nm",
    ".DECI.": "dm",
    ".": "m",
    "": "m",
    "$": "m",
}
_STEP_CONV_MAP = {
    "INCH": "inch",
    "FOOT": "ft",
    "MIL": "mil",
    "MILLIMETRE": "mm",
    "MILLIMETER": "mm",
    "MICROMETRE": "micron",
    "MICROMETER": "micron",
}
_IGES_UNITS = {1: "inch", 2: "mm", 4: "ft", 5: "mi", 6: "m", 7: "km", 8: "mil", 9: "micron", 10: "cm",
               11: "microinch"}
_DXF_VERSIONS = {"AC1009": "R12", "AC1012": "R13", "AC1014": "R14", "AC1015": "R2000", "AC1018": "R2004",
                 "AC1021": "R2007", "AC1024": "R2010", "AC1027": "R2013", "AC1032": "R2018"}
_DXF_UNITS = {0: "unitless", 1: "inch", 2: "ft", 4: "mm", 5: "cm", 6: "m", 21: "US survey feet"}
_STL_VERTEX = re.compile(r"vertex\s+([-+0-9.Ee]+)\s+([-+0-9.Ee]+)\s+([-+0-9.Ee]+)")
_WRL_NODES = re.compile(r"\b(Shape|Transform|Inline|DEF|USE|Viewpoint|NavigationInfo|LOD|Switch|PROTO|EXTERNPROTO)\b")
_BINARY_NOTES = {
    "dwg": "a binary DWG with no open reader here: registered, not parsed",
    "sab": "a binary ACIS file: registered, not parsed",
    "x_b": "a binary Parasolid file: registered, not parsed",
}


class _Unread(Exception):
    """The file is one of ours but cannot be opened here. The message says why."""


def _is_binary(ctx: ExtractContext, size: int = 8192) -> bool:
    """Whether a file that should be text holds binary data instead: a binary OBJ, a gzipped VRML.

    Read as text, such a file turns its bytes into "keywords" and "names" that mean nothing.
    """
    head = ctx.read_bytes(limit=size)
    return b"\0" in head or head[:2] == b"\x1f\x8b"


_COUNTED = (("n_facets", "facets"), ("n_solids", "solids"), ("n_faces", "faces"), ("n_points", "points"),
            ("n_entities", "entities"))


def _counted(fields: dict[str, Any]) -> list[str]:
    """The counts a reader recorded, said in words, for the text that is searched: "STL 2 facets 6 points"."""
    parts = [f"{fields[key]} {word}" for key, word in _COUNTED if isinstance(fields.get(key), int)]
    for name, count in list((fields.get("counts") or {}).items())[:12]:
        if isinstance(count, int) and count:
            parts.append(f"{name} x{count}")
    return [" ".join([str(fields.get("format", "")), *parts])] if parts else []


class CadConnector:
    id = "cad"
    version = "5"
    extensions = ("step", "stp", "iges", "igs", "stl", "obj", "ply", "3mf", "dxf", "dwg", "x_t", "x_b", "sat",
                  "sab", "fcstd", "wrl")

    def extract(self, ctx: ExtractContext) -> Iterable[AssetDraft]:
        rec = ctx.file
        limit = int(ctx.settings.get("cad_max_mb", MAX_TEXT_MB))
        if rec.ext in _BINARY_NOTES or (rec.ext not in ("3mf", "fcstd") and rec.size > limit << 20):
            draft = catalog_draft(rec)
            draft.fields["parse_depth"] = "catalog_only"
            draft.fields["note"] = _BINARY_NOTES.get(rec.ext, f"larger than {limit} MB: registered, not parsed")
            yield draft
            return
        reader = {
            "step": _step, "stp": _step, "iges": _iges, "igs": _iges, "stl": _stl, "obj": _obj, "ply": _ply,
            "wrl": _wrl, "x_t": _transmit, "sat": _acis, "3mf": _container, "fcstd": _container, "dxf": _dxf,
        }[rec.ext]
        try:
            fields, names, parts = reader(ctx)
        except _Unread as exc:
            draft = catalog_draft(rec)
            draft.fields["parse_depth"] = "catalog_only"
            draft.fields["note"] = str(exc)
            yield draft
            return
        except Exception as exc:
            raise ValueError(f"CAD file could not be read: {type(exc).__name__}: {str(exc)[:160]}") from exc
        names = list(dict.fromkeys(name for name in names if name))
        base = catalog_fields(rec)
        shown = f" ({', '.join(names[:3])})" if names else ""
        yield AssetDraft(
            kind="cad", title=(rec.name + shown)[:300], locator="root",
            # What was counted goes into the text in words: "2 facets" is then a search that can find it.
            text="\n".join([rec.name, *names, *_counted(fields), *rec.siblings]),
            fields={**base, "parse_depth": "parsed", **fields},
            tags=["cad", str(fields.get("format", rec.ext)).lower().replace(" ", "_")], level=Level.PARSED,
            method="deterministic",
            evidence={key: fields[key] for key in ("format", "n_entities", "n_points") if key in fields},
        )
        seen_products: Counter[str] = Counter()
        for part in parts:
            base_loc = f"product:{part['id']}"
            seen_products[base_loc] += 1
            loc = base_loc if seen_products[base_loc] == 1 else f"{base_loc}#{seen_products[base_loc]}"
            yield AssetDraft(
                kind="part", title=f"{rec.name} > {part['name']}"[:300], locator=loc,
                text=" ".join([part["name"], part.get("description", "")]),
                fields={**base, **part, "cad_format": fields.get("format")}, tags=["cad", "part"],
                level=Level.PARSED, method="deterministic", evidence={"source": "PRODUCT entity"}, parent="root",
            )


# ------------------------------------------------------------------------ STEP
def _decode_step_string(raw: str) -> str:
    """Decode ISO 10303-21 string escapes (\\X2\\, \\X4\\, \\X\\, and doubled quotes)."""
    def _dec_x4(match: re.Match[str]) -> str:
        hex_str = match.group(1)
        if len(hex_str) % 8 != 0:
            return match.group(0)
        return bytes.fromhex(hex_str).decode("utf-32-be", errors="replace")

    def _dec_x2(match: re.Match[str]) -> str:
        hex_str = match.group(1)
        if len(hex_str) % 4 != 0:
            return match.group(0)
        return bytes.fromhex(hex_str).decode("utf-16-be", errors="replace")

    def _dec_x1(match: re.Match[str]) -> str:
        return bytes.fromhex(match.group(1)).decode("latin-1")

    decoded = _STEP_X4.sub(_dec_x4, raw)
    decoded = _STEP_X2.sub(_dec_x2, decoded)
    decoded = _STEP_X1.sub(_dec_x1, decoded)
    return decoded.replace("''", "'")


def _step(ctx: ExtractContext) -> tuple[dict[str, Any], list[str], list[dict[str, Any]]]:
    from ..textutil import decode_touchstone_bytes

    text = decode_touchstone_bytes(ctx.read_bytes())
    # "DATA;" in most exports, "DATA(...)" with parameters in some.
    cut = re.search(r";\s*DATA\s*(?:\(.*?\))?\s*;", text, re.DOTALL)
    if cut:
        header, data = text[:cut.start() + 1], text[cut.end():]
    else:
        header, data = text[:65536], ""
    fields: dict[str, Any] = {"format": "STEP"}
    for kind, body in _STEP_HEADER.findall(header):
        values = re.findall(r"'((?:[^']|'')*)'", body)
        for name, value in zip(_STEP_FIELDS[kind], values, strict=False):
            if value.strip():
                fields[name] = " ".join(_decode_step_string(value).split())[:300]
        if kind == "FILE_NAME" and len(values) > 3:
            fields["tags_dropped"] = ["author", "organisation"]
    entities = Counter(_STEP_ENTITY.findall(data))
    conv_length: str | None = None
    for conv in _STEP_CONV_UNIT.finditer(data):
        conv_name = _decode_step_string(conv.group(1)).strip().upper()
        if conv_name in _STEP_CONV_MAP:
            conv_length = _STEP_CONV_MAP[conv_name]
            break
    if conv_length is not None:
        fields["length_unit"] = conv_length
    else:
        unit = _STEP_LENGTH.search(data)
        if unit:
            fields["length_unit"] = _STEP_PREFIX.get(unit.group(1), unit.group(1).strip("."))
    fields["n_entities"] = sum(entities.values())
    if entities:
        fields["entity_types"] = dict(entities.most_common(25))
    fields["n_solids"] = entities.get("MANIFOLD_SOLID_BREP", 0) + entities.get("BREP_WITH_VOIDS", 0)
    fields["n_faces"] = entities.get("ADVANCED_FACE", 0) + entities.get("FACE_SURFACE", 0)
    parts = [
        {
            "name": _decode_step_string(name)[:200],
            "id": _decode_step_string(code)[:80],
            "description": _decode_step_string(note)[:300],
        }
        for name, code, note in _STEP_PRODUCT.findall(data)
    ]
    if parts:
        fields["products"] = [{"name": part["name"], "id": part["id"]} for part in parts[:MAX_NAMES]]
    links = [
        {"name": _decode_step_string(name)[:120], "parent": parent, "child": child}
        for name, parent, child in _STEP_USAGE.findall(data)
    ]
    fields["n_assembly_links"] = len(links)
    if links:
        fields["assembly_links"] = links[:MAX_NAMES]
    if entities.get("CARTESIAN_POINT", 0) <= MAX_POINTS_FOR_EXTENT:
        points = []
        for x, y, z in _STEP_POINT.findall(data):
            try:
                points.append((float(x), float(y), float(z)))
            except ValueError:
                continue  # a coordinate that is not a number: the rest of the file stands
        fields["n_points"] = len(points)
        if points:
            _extent(fields, points)
    return fields, [part["name"] for part in parts] + [link["name"] for link in links], parts[:MAX_PARTS]


# ------------------------------------------------------------------------ IGES
def _iges(ctx: ExtractContext) -> tuple[dict[str, Any], list[str], list[dict[str, Any]]]:
    lines = [line for line in ctx.read_text(encoding="latin-1").splitlines() if len(line) > 72]
    if not lines:
        raise _Unread("no IGES sections found: registered, not parsed")
    sections = Counter(line[72] for line in lines)
    fields: dict[str, Any] = {"format": "IGES", "n_lines": len(lines),
                              "sections": {name: sections[name] for name in sorted(sections)}}
    start = " ".join(line[:72].rstrip() for line in lines[:12] if line[72] == "S")
    if start.strip():
        fields["description"] = " ".join(start.split())[:500]
    _iges_units(fields, lines)
    types = Counter(line[0:8].strip() for line in lines if line[72] == "D" and line[0:8].strip())
    fields["n_entities"] = sum(types.values())  # one typed directory line per entity; its pair is blank
    if types:
        fields["entity_types"] = dict(types.most_common(25))
    return fields, [], []


def _iges_units(fields: dict[str, Any], lines: list[str]) -> None:
    """The global section is one list of parameters over several physical lines.

    The first two parameters are the parameter delimiter and the record
    delimiter, each written as a one-character Hollerith constant ("1H," then
    "1H;"). The fifteenth parameter is the unit flag.
    """
    stream = "".join(line[:72] for line in lines if line[72] == "G")
    if not stream.startswith("1H") or len(stream) < 4:
        return
    values = [stream[:3], *stream[4:].split(stream[2])]
    if len(values) > 14 and values[14].strip().isdigit():
        flag = int(values[14])
        fields["units_flag"] = flag
        fields["length_unit"] = _IGES_UNITS.get(flag, f"flag {flag}")


# ----------------------------------------------------------------- meshes
def _stl(ctx: ExtractContext) -> tuple[dict[str, Any], list[str], list[dict[str, Any]]]:
    data = ctx.read_bytes()
    fields: dict[str, Any] = {"format": "STL"}
    points: list[tuple[float, float, float]] = []
    is_binary = False
    if len(data) >= 84:
        bin_count = int.from_bytes(data[80:84], "little")
        if len(data) == 84 + 50 * bin_count:
            is_binary = True
        elif not data.lstrip()[:5].lower() == b"solid":
            is_binary = True
    if is_binary:
        count = int.from_bytes(data[80:84], "little")
        fields["encoding"] = "binary"
        fields["n_facets"] = count if len(data) == 84 + 50 * count else (len(data) - 84) // 50
        head = data[:80].split(b"\0", 1)[0].decode("latin-1", "replace").strip()
        if head:
            fields["header"] = head[:120]
        points = []
        if 0 < fields["n_facets"] <= 400_000:
            body = data[84:84 + 50 * fields["n_facets"]]
            points = [(values[offset], values[offset + 1], values[offset + 2])
                      for values in struct.iter_unpack("<12fH", body) for offset in (3, 6, 9)]
    else:
        text = data.decode("latin-1", "replace")
        fields["encoding"] = "ascii"
        fields["n_facets"] = text.count("facet normal")
        named = re.search(r"solid\s+([^\r\n]+)", text)
        if named and not named.group(1).strip().startswith("facet"):
            fields["name"] = named.group(1).strip()[:200]
        points = []
        for x, y, z in _STL_VERTEX.findall(text):
            try:
                points.append((float(x), float(y), float(z)))
            except ValueError:
                continue
        points = points[:MAX_POINTS_FOR_EXTENT]
    fields["n_points"] = len(points)
    if points:
        _extent(fields, points)
    return fields, [fields["name"]] if fields.get("name") else [], []


def _obj(ctx: ExtractContext) -> tuple[dict[str, Any], list[str], list[dict[str, Any]]]:
    if _is_binary(ctx):
        raise _Unread("a binary OBJ, not the text form: registered, not parsed")
    counts: Counter[str] = Counter()
    names: list[str] = []
    libraries: list[str] = []
    from ..textutil import decode_touchstone_bytes

    for line in decode_touchstone_bytes(ctx.read_bytes()).splitlines():
        parts = line.split(maxsplit=1)
        if not parts:
            continue
        # A keyword or a name that runs for megabytes is hostile, not a name: kept short.
        counts[parts[0][:64]] += 1
        if len(parts) > 1 and parts[0] in ("o", "g", "usemtl", "mtllib"):
            names.append(parts[1].strip()[:200])
            if parts[0] == "mtllib":
                libraries.append(parts[1].strip()[:200])
    fields: dict[str, Any] = {"format": "OBJ", "n_entities": sum(counts.values()), "counts": dict(counts.most_common(20))}
    if libraries:
        fields["material_libraries"] = libraries[:50]
    return fields, names[:MAX_NAMES], []


def _ply(ctx: ExtractContext) -> tuple[dict[str, Any], list[str], list[dict[str, Any]]]:
    data = ctx.read_bytes(limit=1 << 20)
    end = data.find(b"end_header")
    if end < 0:
        raise _Unread("no PLY header: registered, not parsed")
    fields: dict[str, Any] = {"format": "PLY"}
    elements: dict[str, int] = {}
    for line in data[:end].decode("ascii", "replace").splitlines():
        parts = line.split()
        if parts[:1] == ["format"] and len(parts) > 1:
            fields["encoding"] = parts[1]
        elif parts[:1] == ["element"] and len(parts) > 2 and parts[2].isdigit():
            elements[parts[1]] = int(parts[2])
        elif parts[:1] == ["comment"] and "comment" not in fields:
            fields["comment"] = " ".join(parts[1:])[:200]
    fields["elements"] = elements
    fields["n_entities"] = sum(elements.values())
    return fields, [], []


def _wrl(ctx: ExtractContext) -> tuple[dict[str, Any], list[str], list[dict[str, Any]]]:
    if _is_binary(ctx):
        raise _Unread("a binary or compressed VRML file: registered, not parsed")
    from ..textutil import decode_touchstone_bytes

    text = decode_touchstone_bytes(ctx.read_bytes())
    counts = Counter(_WRL_NODES.findall(text))
    names = [name[:200] for name in re.findall(r"\bDEF\s+(\S+)", text)]
    return {"format": "VRML", "n_entities": sum(counts.values()), "counts": dict(counts)}, names[:MAX_NAMES], []


# ------------------------------------------------------------- containers, text
def _container(ctx: ExtractContext) -> tuple[dict[str, Any], list[str], list[dict[str, Any]]]:
    is_3mf = ctx.file.ext == "3mf"
    fields: dict[str, Any] = {"format": "3MF" if is_3mf else "FreeCAD"}
    names: list[str] = []
    wanted = "3D/3dmodel.xml" if is_3mf else "Document.xml"
    with zipfile.ZipFile(ctx.file.path) as box:
        infos = box.infolist()
        if len(infos) > 5000:
            raise _Unread("more than 5,000 members: registered, not parsed")
        fields["n_members"] = len(infos)
        fields["members"] = [_decode_zip_member_name(info) for info in infos[:200]]
        found_model = False
        for info in infos:
            if info.filename != wanted:
                continue
            found_model = True
            if info.file_size > MAX_MEMBER_MB << 20:
                continue
            try:
                with box.open(info) as stream:
                    raw = stream.read((MAX_MEMBER_MB << 20) + 1)
            except zipfile.BadZipFile as exc:
                raise _Unread(f"the model document is not what the archive says: {exc}") from exc
            if len(raw) > MAX_MEMBER_MB << 20:
                raise _Unread("the model document is larger than the archive claims: registered, not parsed")
            text = raw.decode("utf-8", "replace")
            if is_3mf:
                model = re.search(r"<model\b[^>]*\bunit=\"([^\"]+)\"", text)
                if model:
                    fields["unit"] = model.group(1)
                fields["n_objects"] = text.count("<object")
                fields["n_build_items"] = text.count("<item")
                names = re.findall(r"<object\b[^>]*\bname=\"([^\"]+)\"", text)[:MAX_NAMES]
            else:
                fields["n_objects"] = len(re.findall(r"<Object\b", text))
                names = re.findall(r"<Object\b[^>]*\bname=\"([^\"]+)\"", text)[:MAX_NAMES]
                fields["types"] = dict(Counter(re.findall(r"<Object\b[^>]*\btype=\"([^\"]+)\"", text)).most_common(25))
    if fields["n_members"] and not found_model:
        raise _Unread("the model document is missing: registered, not parsed")
    return fields, names, []


def _transmit(ctx: ExtractContext) -> tuple[dict[str, Any], list[str], list[dict[str, Any]]]:
    lines = ctx.read_bytes(limit=8192).decode("latin-1", "replace").splitlines()
    fields: dict[str, Any] = {"format": "Parasolid text transmit"}
    if not lines or not lines[0].startswith("**"):
        raise _Unread("not a Parasolid text transmit file: registered, not parsed")
    fields["header"] = [token.strip() for token in lines[0].split(";")[:12]]
    if len(lines) > 1:
        fields["schema"] = lines[1].split()[0][:40] if lines[1].split() else ""
    return fields, [], []


def _acis(ctx: ExtractContext) -> tuple[dict[str, Any], list[str], list[dict[str, Any]]]:
    text = ctx.read_bytes(limit=16 << 20).decode("latin-1", "replace")
    lines = text.splitlines()
    if not lines or not re.match(r"^\d+ \d+ \d+ \d+", lines[0]):
        raise _Unread("not an ACIS SAT file: registered, not parsed")
    counts = Counter(match.group(1) for match in re.finditer(r"(?m)^(\w+)\s", text)
                     if match.group(1) in ("body", "shell", "face", "loop", "coedge", "edge", "vertex", "attrib"))
    return {"format": "ACIS SAT", "version": " ".join(lines[0].split()[:4]),
            "n_entities": sum(counts.values()), "entity_types": dict(counts)}, [], []


# -------------------------------------------------------------------------- DXF
def _dxf(ctx: ExtractContext) -> tuple[dict[str, Any], list[str], list[dict[str, Any]]]:
    data = ctx.read_bytes()
    if data[:22].startswith(b"AutoCAD Binary DXF"):
        raise _Unread("a binary DXF: registered, not parsed")
    from ..textutil import decode_touchstone_bytes

    lines = decode_touchstone_bytes(data).splitlines()
    fields: dict[str, Any] = {"format": "DXF"}
    layers: list[str] = []
    blocks: list[str] = []
    entities: Counter[str] = Counter()
    section = ""
    pending_obj = ""  # "SECTION" | "LAYER" | "BLOCK"
    header_var = ""
    for index in range(0, len(lines) - 1, 2):
        code, value = lines[index].strip(), lines[index + 1].strip()
        if code == "0":
            pending_obj = ""
            header_var = ""
            if value == "SECTION":
                pending_obj = "SECTION"
            elif value == "ENDSEC":
                section = ""
            elif section == "ENTITIES":
                entities[value] += 1
            elif section == "BLOCKS" and value == "BLOCK":
                pending_obj = "BLOCK"
            elif section == "TABLES" and value == "LAYER":
                pending_obj = "LAYER"
        elif code == "2":
            if pending_obj == "SECTION":
                section = value
                pending_obj = ""
            elif pending_obj == "BLOCK":
                if value:
                    blocks.append(value)
                pending_obj = ""
            elif pending_obj == "LAYER":
                if value:
                    layers.append(value)
                pending_obj = ""
        elif section == "HEADER":
            if code == "9":
                header_var = value
            elif header_var == "$INSUNITS" and code == "70" and value.lstrip("-").isdigit():
                fields["length_unit"] = _DXF_UNITS.get(int(value), value)
                header_var = ""
            elif header_var == "$ACADVER" and code == "1":
                fields["version"] = _DXF_VERSIONS.get(value, value)
                header_var = ""
            elif header_var == "$PROJECTNAME" and code == "1":
                fields["project"] = value[:200]
                header_var = ""
    fields["n_entities"] = sum(entities.values())
    if entities:
        fields["entity_types"] = dict(entities.most_common(25))
    if layers:
        fields["layers"] = list(dict.fromkeys(layers))[:MAX_NAMES]
    if blocks:
        fields["blocks"] = list(dict.fromkeys(blocks))[:MAX_NAMES]
    if "version" not in fields and not entities and not layers and not blocks:
        raise _Unread("no DXF header or entities found: registered, not parsed")
    return fields, list(dict.fromkeys(layers + blocks))[:MAX_NAMES], []


def _extent(fields: dict[str, Any], points: list[tuple[float, float, float]]) -> None:
    """The smallest and largest coordinate on each axis. A derived number, and labelled so.

    Coordinates that are not finite numbers (a NaN, 1e400) take no part: an
    extent is derived only from values a measuring mind could compare.
    """
    usable = [point for point in points if all(math.isfinite(value) for value in point)]
    if not usable:
        return
    axes = list(zip(*usable, strict=True))
    extent = [[min(axis), max(axis)] for axis in axes]
    derived: dict[str, Any] = {
        "extent": [[round(value, 6) for value in axis] for axis in extent],
        "size": [round(axis[1] - axis[0], 6) for axis in extent],
        "unit": fields.get("length_unit", "file unit"),
        "method": "smallest and largest coordinates found in the file; nothing was measured",
    }
    if len(usable) < len(points):
        derived["points_ignored"] = len(points) - len(usable)
    fields["derived"] = derived
