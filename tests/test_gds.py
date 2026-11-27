from __future__ import annotations

import json
import struct
from pathlib import Path

import pytest

from design_kb.connectors import default_registry
from design_kb.connectors import gds as gds_connector
from design_kb.connectors.gds import GdsConnector
from design_kb.contracts import ExtractContext, FileRecord, Level

EXTENT_METHOD = ("smallest and largest coordinates of the XY records read, placements included, "
                 "converted to the unit the UNITS record states; nothing was measured")
COVERAGE_METHOD = ("drawn boundary area summed per layer (the shoelace sum over each closed "
                   "boundary's recorded points) divided by the area of the cell's recorded extent; "
                   "overlapping polygons count each time they are drawn")


def context(path: Path, home: Path, **settings) -> ExtractContext:
    stat = path.stat()
    record = FileRecord(
        path=path, rel_path=path.name, name=path.name, ext=path.suffix.lstrip(".").lower(),
        size=stat.st_size, mtime_ns=stat.st_mtime_ns, content_sha256="0" * 64, root_id="r",
        root_path=path.parent,
    )
    return ExtractContext(record, home / "tmp" / "w", home / "derived" / "w", settings)


def read(path: Path, home: Path) -> list:
    return list(GdsConnector().extract(context(path, home)))


def record(rtype: int, dtype: int, payload: bytes = b"") -> bytes:
    if len(payload) % 2:
        payload += b"\0"  # records are padded to even length
    return struct.pack(">HBB", 4 + len(payload), rtype, dtype) + payload


def real8(value: float) -> bytes:
    """A GDSII REAL_8: a sign bit, a base-16 exponent biased by 64, a 56-bit fraction."""
    if value == 0:
        return b"\0" * 8
    sign = 0x80 if value < 0 else 0
    value = abs(value)
    exponent = 64
    while value >= 1:
        value /= 16
        exponent += 1
    while value < 1 / 16:
        value *= 16
        exponent -= 1
    return bytes([sign | exponent]) + int(value * (1 << 56)).to_bytes(7, "big")


def xy(points: list[tuple[int, int]]) -> bytes:
    return record(0x10, 0x03, b"".join(struct.pack(">ii", *point) for point in points))


def hand_library() -> bytes:
    """A two-cell GDSII file written record by record: TOP places SUB and draws one boundary."""
    dates = bytes(24)

    def boundary(layer, datatype, points):
        return (record(0x08, 0x00)
                + record(0x0D, 0x02, struct.pack(">h", layer))
                + record(0x0E, 0x02, struct.pack(">h", datatype))
                + xy(points) + record(0x11, 0x00))
    return (
        record(0x00, 0x02, struct.pack(">h", 600))  # HEADER: the stream version
        + record(0x01, 0x02, dates)  # BGNLIB
        + record(0x02, 0x07, b"HANDBUILT")  # LIBNAME
        + record(0x03, 0x06, real8(0.001) + real8(1e-9))  # UNITS
        + record(0x05, 0x02, dates) + record(0x06, 0x07, b"SUB")  # BGNSTR, STRNAME
        + boundary(1, 0, [(0, 0), (2, 0), (2, 1), (0, 1), (0, 0)])
        + record(0x07, 0x00)  # ENDSTR
        + record(0x05, 0x02, dates) + record(0x06, 0x07, b"TOP")
        + record(0x0A, 0x00)  # SREF
        + record(0x12, 0x07, b"SUB")  # SNAME
        + xy([(5, 5)])
        + record(0x11, 0x00)
        + boundary(2, 3, [(10, 0), (14, 0), (14, 4), (10, 4), (10, 0)])
        + record(0x0C, 0x00)  # TEXT
        + record(0x0D, 0x02, struct.pack(">h", 10))
        + record(0x16, 0x02, struct.pack(">h", 0))
        + record(0x19, 0x07, b"PORT1")  # STRING
        + xy([(1, 2)])
        + record(0x11, 0x00)
        + record(0x07, 0x00)
        + record(0x04, 0x00)  # ENDLIB
    )


def demo_library():
    """The same little design, written by gdstk itself."""
    gdstk = pytest.importorskip("gdstk")
    lib = gdstk.Library(name="demo", unit=1e-6, precision=1e-9)
    top, sub = gdstk.Cell("GTOP"), gdstk.Cell("GSUB")
    sub.add(gdstk.rectangle((0, 0), (2, 1), layer=1, datatype=0))
    top.add(gdstk.Reference(sub))
    top.add(gdstk.rectangle((10, 0), (14, 4), layer=2, datatype=3))
    top.add(gdstk.Polygon([(0, 0), (1, 0), (1, 1)], layer=5, datatype=1))
    top.add(gdstk.Label("PORT1", (1, 2), layer=10, texttype=0))
    lib.add(top, sub)
    return lib


def by_locator(drafts: list) -> dict:
    return {draft.locator: draft for draft in drafts}


def test_a_hand_built_file_is_read_record_by_record(tmp_path: Path) -> None:
    source = tmp_path / "hand.gds"
    source.write_bytes(hand_library())
    drafts = read(source, tmp_path)
    kinds = by_locator(drafts)
    assert [draft.kind for draft in drafts[:1]] == ["layout"]
    assert sorted(kinds) == ["cell:SUB", "cell:TOP", "root"]

    layout = kinds["root"]
    assert layout.level == Level.PARSED and layout.method == "deterministic"
    fields = layout.fields
    json.dumps(fields, allow_nan=False)
    assert fields["format"] == "GDSII" and fields["header_version"] == 600
    assert fields["libname"] == "HANDBUILT"
    assert fields["user_units_per_db_unit"] == 0.001 and fields["db_unit_in_meters"] == 1e-9
    assert (fields["n_cells"], fields["n_references"], fields["n_elements"]) == (2, 1, 4)
    assert fields["top_cells"] == ["TOP"] and "PORT1" in fields["texts"] and "TOP" in layout.text
    assert fields["cells"] == [
        {"name": "SUB", "elements": {"boundary": 1}, "references": []},
        {"name": "TOP", "elements": {"sref": 1, "boundary": 1, "text": 1}, "references": ["SUB"]},
    ]
    assert fields["layers"] == [
        {"layer": 1, "datatype": 0, "boundary": 1},
        {"layer": 2, "datatype": 3, "boundary": 1},
        {"layer": 10, "datatype": 0, "text": 1},
    ]
    assert fields["derived"] == {
        "n_points": 12,
        "extent": [[0.0, 0.0], [0.014, 0.005]], "size": [0.014, 0.005],
        "unit": "user units (1e-06 m each)",
        "coverage": {"TOP": {"2": 0.246154}},  # 16 um2 of layer 2 over the 65 um2 TOP extent
        "method": EXTENT_METHOD, "coverage_method": COVERAGE_METHOD,
    }

    top = kinds["cell:TOP"]
    assert top.title == "hand.gds > TOP" and top.parent == "root" and "top" in top.tags
    assert top.fields["cell"] == "TOP" and top.fields["top"] is True
    assert top.fields["elements"] == {"sref": 1, "boundary": 1, "text": 1}
    assert top.fields["references"] == ["SUB"] and top.fields["layers"] == ["2/3", "10/0"]
    assert top.fields["derived"] == {
        "extent": [[0.001, 0.0], [0.014, 0.005]], "size": [0.013, 0.005],
        "unit": "user units (1e-06 m each)", "coverage": {"2": 0.246154},
    }
    assert top.fields["derived_method"] == f"{EXTENT_METHOD}; {COVERAGE_METHOD}"

    sub = kinds["cell:SUB"]
    assert sub.fields["top"] is False and "top" not in sub.tags
    assert sub.fields["derived"] == {
        "extent": [[0.0, 0.0], [0.002, 0.001]], "size": [0.002, 0.001],
        "unit": "user units (1e-06 m each)",
    }
    assert "coverage" not in sub.fields["derived"]  # only a top cell reports what its layers cover


def test_a_file_written_by_gdstk_is_read_the_same_way(tmp_path: Path) -> None:
    lib = demo_library()
    source = tmp_path / "demo.gds"
    lib.write_gds(str(source))
    kinds = by_locator(read(source, tmp_path))
    layout = kinds["root"]
    fields = layout.fields
    json.dumps(fields, allow_nan=False)
    assert fields["format"] == "GDSII" and fields["libname"] == "demo"
    assert fields["n_cells"] == 2 and fields["top_cells"] == ["GTOP"]
    # gdstk writes the coordinates in database units, and the UNITS record as it likes: the
    # reader takes both as they come.
    assert fields["user_units_per_db_unit"] == 0.001 and fields["db_unit_in_meters"] == 1e-9
    assert fields["derived"]["extent"] == [[0.0, 0.0], [14.0, 4.0]]
    assert fields["derived"]["size"] == [14.0, 4.0]
    assert fields["derived"]["unit"] == "user units (1e-06 m each)"
    assert fields["derived"]["coverage"] == {"GTOP": {"2": 0.285714, "5": 0.008929}}
    top = kinds["cell:GTOP"]
    assert top.fields["derived"]["coverage"] == {"2": 0.285714, "5": 0.008929}


def test_an_oasis_file_is_read_through_gdstk(tmp_path: Path) -> None:
    lib = demo_library()
    oasis = tmp_path / "demo.oas"
    lib.write_oas(str(oasis))
    kinds = by_locator(read(oasis, tmp_path))
    fields = kinds["root"].fields
    json.dumps(fields, allow_nan=False)
    assert fields["format"] == "OASIS" and fields["n_cells"] == 2 and fields["top_cells"] == ["GTOP"]
    assert fields["layers"] == [
        {"layer": 1, "datatype": 0, "boundary": 1},
        {"layer": 2, "datatype": 3, "boundary": 1},
        {"layer": 5, "datatype": 1, "boundary": 1},
        {"layer": 10, "datatype": 0, "text": 1},
    ]
    assert fields["derived"]["extent"] == [[0.0, 0.0], [14.0, 4.0]]
    assert fields["derived"]["coverage"] == {"GTOP": {"2": 0.285714, "5": 0.008929}}
    # The same design read from both formats reports the same coverage, units included.
    gds = tmp_path / "demo.gds"
    lib.write_gds(str(gds))
    twin = by_locator(read(gds, tmp_path))["root"].fields
    assert twin["derived"]["coverage"] == fields["derived"]["coverage"]
    assert twin["derived"]["unit"] == fields["derived"]["unit"]
    assert kinds["cell:GSUB"].fields["references"] == []
    assert kinds["cell:GTOP"].fields["references"] == ["GSUB"]


def test_without_gdstk_oasis_steps_aside_and_gds_stays(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = gds_connector.library
    source = tmp_path / "demo.oas"
    demo_library().write_oas(str(source))
    monkeypatch.setattr(gds_connector, "library",
                        lambda name: None if name == "gdstk" else real(name))
    connector = GdsConnector()
    assert connector.accepts(source) is False  # the pipeline gives it to the constraints connector
    registry = default_registry()
    resolved = registry.resolve("oas", source)
    assert resolved is not None and resolved.id == "constraints"
    gds_file = tmp_path / "hand.gds"
    gds_file.write_bytes(hand_library())
    assert connector.accepts(gds_file) is True
    assert registry.resolve("gds", gds_file).id == "gds"
    (entry,) = read(source, tmp_path)  # called directly, it says why instead of stepping aside
    assert entry.level == Level.CATALOG and "gdstk" in entry.fields["note"]

    monkeypatch.setattr(gds_connector, "library", real)
    assert registry.resolve("oas", source).id == "gds"
    assert registry.resolve("gds2", gds_file).id == "gds"


def test_a_truncated_file_degrades_with_a_note(tmp_path: Path) -> None:
    whole = hand_library()
    cut_outside_a_cell = tmp_path / "cut1.gds"
    cut_outside_a_cell.write_bytes(whole[:40])  # into the LIBNAME record
    (entry,) = read(cut_outside_a_cell, tmp_path)
    assert entry.level == Level.CATALOG
    assert "length" in entry.fields["note"] and "registered, not parsed" in entry.fields["note"]

    cut_inside_a_cell = tmp_path / "cut2.gds"
    cut_inside_a_cell.write_bytes(whole[:whole.index(b"PORT1") + 8])  # into TOP, mid-text
    partial = read(cut_inside_a_cell, tmp_path)[0]
    assert partial.kind == "layout" and partial.fields["n_cells"] >= 1
    notes = partial.fields["notes"]
    assert any("reading stopped" in note for note in notes)

    ends_without_endlib = tmp_path / "cut3.gds"
    ends_without_endlib.write_bytes(whole[:-4])  # the records just run out
    late = read(ends_without_endlib, tmp_path)[0]
    assert late.kind == "layout" and any("run out" in note for note in late.fields["notes"])


def test_an_empty_file_and_binary_garbage_are_registered_with_a_note(tmp_path: Path) -> None:
    empty = tmp_path / "empty.gds"
    empty.write_bytes(b"")
    (entry,) = read(empty, tmp_path)
    assert entry.kind == "file" and entry.level == Level.CATALOG
    assert "no readable GDSII records" in entry.fields["note"]

    junk = tmp_path / "junk.gds"
    junk.write_bytes(b"\x03\x00garbage!")
    (entry,) = read(junk, tmp_path)
    assert entry.level == Level.CATALOG
    assert "record at byte 0" in entry.fields["note"]

    numbers = tmp_path / "numbers.gds"
    numbers.write_bytes(struct.pack(">HBB", 12, 0x0D, 0x02, ) + bytes(8))
    (entry,) = read(numbers, tmp_path)
    assert entry.level == Level.CATALOG  # records parse, but there is no library in them


def test_a_file_past_the_size_cap_is_registered_not_parsed(tmp_path: Path,
                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "big.gds"
    source.write_bytes(hand_library())
    monkeypatch.setattr(gds_connector, "MAX_MB", 0)
    (entry,) = read(source, tmp_path)
    assert entry.kind == "file" and entry.level == Level.CATALOG
    assert entry.fields["note"] == "larger than 0 MB: registered, not parsed"


def test_many_cells_get_assets_up_to_a_bound_and_the_rest_are_listed(tmp_path: Path) -> None:
    gdstk = pytest.importorskip("gdstk")
    lib = gdstk.Library(name="many", unit=1e-6, precision=1e-9)
    top = gdstk.Cell("MANY")
    for number in range(gds_connector.MAX_CELL_ASSETS + 10):
        sub = gdstk.Cell(f"cell{number}")
        sub.add(gdstk.rectangle((0, 0), (1, 1), layer=number, datatype=0))
        top.add(gdstk.Reference(sub))
        lib.add(sub)
    lib.add(top)
    source = tmp_path / "many.gds"
    lib.write_gds(str(source))
    drafts = read(source, tmp_path)
    layout = drafts[0]
    assert len([draft for draft in drafts if draft.kind == "cell"]) == gds_connector.MAX_CELL_ASSETS
    assert any("more cells have no asset of their own" in note for note in layout.fields["notes"])
    assert layout.fields["n_cells"] == gds_connector.MAX_CELL_ASSETS + 11
    assert "cells_omitted" not in layout.fields  # every cell is listed, even those without an asset
