from __future__ import annotations

import json
import struct
import zipfile
from pathlib import Path

import pytest

from design_kb.connectors import default_registry
from design_kb.connectors.cad import CadConnector
from design_kb.contracts import ExtractContext, FileRecord, Level

STEP = """ISO-10303-21;
HEADER;
FILE_DESCRIPTION(('A two-part assembly'),'demo');
FILE_NAME('divider_box.step','2026-01-01T00:00:00',('A. Person'),('Somewhere'),'demo writer','','');
FILE_SCHEMA(('AUTOMOTIVE_DESIGN { 1 0 10303 214 1 1 1 1 }'));
ENDSEC;
DATA();
#1=PRODUCT('Divider box','DIV-001','Machined aluminium enclosure');
#2=PRODUCT('Lid','DIV-002','');
#3=NEXT_ASSEMBLY_USAGE_OCCURRENCE('u1','Divider box<Lid','',#10,#11,.F.);
#4=CARTESIAN_POINT('',(0.0,0.0,0.0));
#5=CARTESIAN_POINT('',(10.0,5.0,2.5));
#6=CARTESIAN_POINT('',(-1.0,2.0,0.5));
#7=(B_SPLINE_CURVE(2,(#4,#5),.UNSPECIFIED.,.F.,.F.)B_SPLINE_CURVE_WITH_KNOTS((3,2,0.),.UNSPECIFIED.));
#8=SI_UNIT(.MILLI.,.METRE.);
#9=MANIFOLD_SOLID_BREP('Divider body',#20);
#10=ADVANCED_FACE('',(#21),#22,.F.);
#11=ADVANCED_FACE('',(#23),#24,.T.);
ENDSEC;
END-ISO-10303-21;
"""
DXF = """  0
SECTION
  2
HEADER
  9
$ACADVER
  1
AC1032
  9
$INSUNITS
 70
     4
  9
$PROJECTNAME
  1
Divider outline
  0
ENDSEC
  0
SECTION
  2
TABLES
  0
TABLE
  2
LAYER
  0
LAYER
  2
TopLayer
 70
     0
  0
LAYER
  2
Bottom
  0
ENDTAB
  0
ENDSEC
  0
SECTION
  2
BLOCKS
  0
BLOCK
  2
CAP
 70
     0
  0
ENDBLK
  0
ENDSEC
  0
SECTION
  2
ENTITIES
  0
LINE
  8
TopLayer
 10
0.0
 20
0.0
  0
LINE
  0
CIRCLE
  8
Bottom
  0
ENDSEC
  0
EOF
"""


def context(path: Path, home: Path, **settings) -> ExtractContext:
    stat = path.stat()
    record = FileRecord(
        path=path, rel_path=path.name, name=path.name, ext=path.suffix.lstrip(".").lower(), size=stat.st_size,
        mtime_ns=stat.st_mtime_ns, content_sha256="0" * 64, root_id="r", root_path=path.parent,
    )
    return ExtractContext(record, home / "tmp" / "w", home / "derived" / "w", settings)


def read(path: Path, home: Path, **settings) -> list:
    return list(CadConnector().extract(context(path, home, **settings)))


def iges_line(section: str, number: int, body: str) -> str:
    return body.ljust(72) + f"{section}{number:07d}"


def test_a_step_file_tells_its_parts_its_units_and_what_it_is_made_of(tmp_path: Path) -> None:
    source = tmp_path / "divider_box.step"
    source.write_text(STEP, encoding="utf-8")
    drafts = read(source, tmp_path)
    cad = drafts[0]

    assert cad.kind == "cad" and cad.level == Level.PARSED
    assert cad.fields["format"] == "STEP" and cad.fields["name"] == "divider_box.step"
    assert cad.fields["description"] == "A two-part assembly" and cad.fields["schema"].startswith("AUTOMOTIVE")
    assert cad.fields["length_unit"] == "mm"
    assert (cad.fields["n_solids"], cad.fields["n_faces"], cad.fields["n_assembly_links"]) == (1, 2, 1)
    assert cad.fields["entity_types"]["CARTESIAN_POINT"] == 3 and cad.fields["entity_types"]["B_SPLINE_CURVE"] == 1
    assert cad.fields["assembly_links"] == [{"name": "Divider box<Lid", "parent": "#10", "child": "#11"}]
    assert [part["name"] for part in cad.fields["products"]] == ["Divider box", "Lid"]
    derived = cad.fields["derived"]
    assert derived["extent"] == [[-1.0, 10.0], [0.0, 5.0], [0.0, 2.5]] and derived["size"] == [11.0, 5.0, 2.5]
    assert derived["unit"] == "mm" and "nothing was measured" in derived["method"]
    # Whoever drew it is not indexed; the fact that it was dropped is.
    everything = json.dumps([draft.fields for draft in drafts], ensure_ascii=False)
    assert "A. Person" not in everything and "Somewhere" not in everything
    assert cad.fields["tags_dropped"] == ["author", "organisation"]
    # One asset per part, so that a search for a part name finds the part, not only the file.
    parts = [draft for draft in drafts if draft.kind == "part"]
    assert [(part.locator, part.title) for part in parts] == [
        ("product:DIV-001", "divider_box.step > Divider box"), ("product:DIV-002", "divider_box.step > Lid"),
    ]
    assert "Machined aluminium enclosure" in parts[0].text and parts[0].parent == "root"
    assert "Divider box" in cad.text and "Lid" in cad.text


def test_iges_sections_and_the_unit_flag(tmp_path: Path) -> None:
    globals_ = ",".join(["1H,", "1H;", "1HD", "1HD", "1H ", "1H ", "1H ", "1H ", "1H ", "32", "8", "1", "1", "1", "2", "1H "])
    directory = f"{'110':>8}{'1':>8}{'0':>8}{'0':>8}{'0':>8}{'':>8}{'':>8}{'0':>8}{'00000':>8}"  # 72 columns
    lines = [
        iges_line("S", 1, "A bracket, drawn as a demo"),
        iges_line("G", 1, globals_[:72]),
        iges_line("G", 2, globals_[72:]),
        iges_line("D", 1, directory),
        iges_line("D", 2, " " * 72),
        iges_line("D", 3, directory.replace("     110", "     214", 1)),
        iges_line("D", 4, " " * 72),
        iges_line("P", 1, "0.,0."),
        iges_line("T", 1, " " * 72),
    ]
    source = tmp_path / "bracket.igs"
    source.write_text("\n".join(lines) + "\n", encoding="ascii")
    (cad,) = read(source, tmp_path)
    assert cad.fields["format"] == "IGES" and cad.fields["description"] == "A bracket, drawn as a demo"
    assert cad.fields["length_unit"] == "mm" and cad.fields["units_flag"] == 2
    assert cad.fields["n_entities"] == 2 and cad.fields["entity_types"] == {"110": 1, "214": 1}


def test_mesh_files_are_counted_and_their_extent_is_labelled_as_derived(tmp_path: Path) -> None:
    ascii_stl = tmp_path / "a.stl"
    ascii_stl.write_text(
        "solid bracket\n"
        "facet normal 0 0 1\nouter loop\nvertex 0 0 0\nvertex 4 0 0\nvertex 0 3 0\nendloop\nendfacet\n"
        "facet normal 0 0 -1\nouter loop\nvertex 0 0 -1\nvertex 4 0 -1\nvertex 0 3 -1\nendloop\nendfacet\n"
        "endsolid bracket\n", encoding="ascii")
    (cad,) = read(ascii_stl, tmp_path)
    assert (cad.fields["encoding"], cad.fields["n_facets"], cad.fields["n_points"]) == ("ascii", 2, 6)
    assert cad.fields["name"] == "bracket" and cad.fields["derived"]["extent"] == [[0.0, 4.0], [0.0, 3.0], [-1.0, 0.0]]
    assert cad.fields["derived"]["unit"] == "file unit"  # STL never says

    facet = struct.pack("<12fH", 0, 0, 1, 0, 0, 0, 2, 0, 0, 0, 2, 0, 0)
    binary = tmp_path / "b.stl"
    binary.write_bytes(b"bracket in binary".ljust(80, b"\0") + struct.pack("<I", 2) + facet * 2)
    (cad,) = read(binary, tmp_path)
    assert (cad.fields["encoding"], cad.fields["n_facets"], cad.fields["header"]) == ("binary", 2, "bracket in binary")
    assert cad.fields["derived"]["size"] == [2.0, 2.0, 0.0]

    obj = tmp_path / "board.obj"
    obj.write_text("# a board\nmtllib board.mtl\no Board\nv 0 0 0\nv 1 0 0\nv 1 1 0\nf 1 2 3\ng Copper\nusemtl copper\n",
                   encoding="utf-8")
    (cad,) = read(obj, tmp_path)
    assert cad.fields["counts"] == {"v": 3, "f": 1, "o": 1, "g": 1, "mtllib": 1, "usemtl": 1, "#": 1}
    assert cad.fields["material_libraries"] == ["board.mtl"] and cad.title == "board.obj (board.mtl, Board, Copper)"

    ply = tmp_path / "mesh.ply"
    ply.write_text("ply\nformat ascii 1.0\ncomment a demo\n element vertex 3 \nproperty float x\nelement face 1\n"
                   "property list uchar int vertex_indices\nend_header\n", encoding="ascii")
    (cad,) = read(ply, tmp_path)
    assert (cad.fields["encoding"], cad.fields["elements"], cad.fields["comment"]) == (
        "ascii", {"vertex": 3, "face": 1}, "a demo")


def test_dxf_layers_blocks_and_entities(tmp_path: Path) -> None:
    source = tmp_path / "outline.dxf"
    source.write_text(DXF, encoding="utf-8")
    (cad,) = read(source, tmp_path)
    assert (cad.fields["version"], cad.fields["length_unit"], cad.fields["project"]) == ("R2018", "mm", "Divider outline")
    assert cad.fields["layers"] == ["TopLayer", "Bottom"] and cad.fields["blocks"] == ["CAP"]
    assert cad.fields["entity_types"] == {"LINE": 2, "CIRCLE": 1} and cad.fields["n_entities"] == 3
    assert "TopLayer" in cad.text and "CAP" in cad.text


def test_containers_and_header_formats(tmp_path: Path) -> None:
    model = tmp_path / "box.3mf"
    with zipfile.ZipFile(model, "w") as box:
        box.writestr("[Content_Types].xml", "<Types/>")
        box.writestr("3D/3dmodel.xml",
                     '<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">'
                     '<resources><object id="1" type="model" name="Box"/></resources>'
                     "<build><item objectid=\"1\"/></build></model>")
    (cad,) = read(model, tmp_path)
    assert (cad.fields["format"], cad.fields["unit"], cad.fields["n_objects"]) == ("3MF", "millimeter", 1)
    assert (cad.fields["n_build_items"], cad.fields["n_members"]) == (1, 2) and "Box" in cad.text

    freecad = tmp_path / "part.FCStd"
    with zipfile.ZipFile(freecad, "w") as box:
        box.writestr("Document.xml", '<Document><Objects>'
                                     '<Object type="Part::Feature" name="Box"/>'
                                     '<Object type="Part::Cut" name="Cut"/></Objects></Document>')
    (cad,) = read(freecad, tmp_path)
    assert (cad.fields["format"], cad.fields["n_objects"]) == ("FreeCAD", 2)
    assert cad.fields["types"] == {"Part::Feature": 1, "Part::Cut": 1}

    x_t = tmp_path / "part.x_t"
    x_t.write_text("**PART1; ; ; ; ; ; ; ; ; ; SCHEMA1\nSCHEMA1 __PART__ ; ; ; ;\n", encoding="ascii")
    (cad,) = read(x_t, tmp_path)
    assert cad.fields["format"] == "Parasolid text transmit" and cad.fields["header"][0] == "**PART1"
    assert cad.fields["schema"] == "SCHEMA1"

    sat = tmp_path / "part.sat"
    sat.write_text("2000 0 1 0\nbody $-1 $-1 $-1 #21 $\nface $-1 $-1 $-1 #22 $\nvertex $-1 $-1 $-1 $\n", encoding="ascii")
    (cad,) = read(sat, tmp_path)
    assert cad.fields["format"] == "ACIS SAT" and cad.fields["version"] == "2000 0 1 0"
    assert cad.fields["entity_types"] == {"body": 1, "face": 1, "vertex": 1}

    wrl = tmp_path / "scene.wrl"
    wrl.write_text("DEF Box Shape { geometry Box {} }\nTransform { children [ USE Box ] }\n", encoding="ascii")
    (cad,) = read(wrl, tmp_path)
    assert cad.fields["counts"]["Shape"] == 1 and cad.fields["counts"]["USE"] == 1 and "Box" in cad.text


def test_what_cannot_be_read_here_is_registered_with_the_reason(tmp_path: Path) -> None:
    dwg = tmp_path / "board.dwg"
    dwg.write_bytes(b"AC1015" + b"\0" * 40)
    (draft,) = read(dwg, tmp_path)
    assert draft.level == Level.CATALOG and "binary DWG" in draft.fields["note"]
    ply = tmp_path / "broken.ply"
    ply.write_bytes(b"ply\nformat ascii 1.0\n")
    (draft,) = read(ply, tmp_path)
    assert draft.level == Level.CATALOG and "no PLY header" in draft.fields["note"]
    big = tmp_path / "big.step"
    big.write_text(STEP, encoding="utf-8")
    (draft,) = read(big, tmp_path, cad_max_mb=0)
    assert draft.level == Level.CATALOG and "larger than 0 MB" in draft.fields["note"]
    assert CadConnector().extensions.count("dwg") == 1 and default_registry().resolve("step", big) is not None


def test_a_file_that_should_be_text_but_is_binary_is_registered_not_read_as_text(tmp_path: Path) -> None:
    import gzip
    import struct

    # The binary Wavefront form: records of float32, no keywords at all.
    obj = tmp_path / "ground_truth.obj"
    obj.write_bytes(b"".join(struct.pack("<3f", 1.5, -0.25, 3.0) for _ in range(40)))
    (draft,) = read(obj, tmp_path)
    assert draft.level == Level.CATALOG and "binary OBJ" in draft.fields["note"]
    assert "counts" not in draft.fields  # its bytes never become "keywords"

    packed = tmp_path / "scene.wrl"
    packed.write_bytes(gzip.compress(b"#VRML V2.0 utf8\nShape { }\n"))
    (draft,) = read(packed, tmp_path)
    assert draft.level == Level.CATALOG and "VRML" in draft.fields["note"]

    plain = tmp_path / "box.obj"  # the text form is still read
    plain.write_text("o box\nv 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n", encoding="utf-8")
    (draft,) = read(plain, tmp_path)
    assert draft.level == Level.PARSED and draft.fields["format"] == "OBJ"
    assert draft.fields["counts"] == {"v": 3, "f": 1, "o": 1}
    # What was counted is said in words in the text, so that it can be searched for.
    assert "OBJ 5 entities" in draft.text and "v x3" in draft.text and "f x1" in draft.text


def test_a_corrupt_container_is_reported_not_swallowed(tmp_path: Path) -> None:
    broken = tmp_path / "broken.3mf"
    broken.write_bytes(b"PK\x03\x04not really a zip")
    with pytest.raises(ValueError, match="CAD file could not be read"):
        read(broken, tmp_path)
