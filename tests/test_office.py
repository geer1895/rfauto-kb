from __future__ import annotations

import io
from pathlib import Path

import pytest

from design_kb.connectors import default_registry, office
from design_kb.contracts import ExtractContext, FileRecord, Level

pytest.importorskip("docx")
pytest.importorskip("pptx")
pytest.importorskip("openpyxl")

ROWS = [["Parameter", "Min", "Max"], ["Frequency (GHz)", 2.3, 2.5], ["Isolation (dB)", 20, None]]
CAPTION = "Figure 1. Layout of the divider."


def context(path: Path, home: Path, **settings) -> ExtractContext:
    stat = path.stat()
    record = FileRecord(
        path=path, rel_path=path.name, name=path.name, ext=path.suffix.lstrip("."), size=stat.st_size,
        mtime_ns=stat.st_mtime_ns, content_sha256="0" * 64, root_id="r", root_path=path.parent,
    )
    return ExtractContext(record, home / "tmp" / "w", home / "derived" / "w", settings)


def read(connector, path: Path, home: Path, **settings) -> dict[str, list]:
    kinds: dict[str, list] = {}
    for draft in connector.extract(context(path, home, **settings)):
        kinds.setdefault(draft.kind, []).append(draft)
    return kinds


def picture(path: Path) -> Path:
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (64, 48), (30, 120, 200)).save(buffer, format="PNG")
    path.write_bytes(buffer.getvalue())
    return path


def build_docx(path: Path, image: Path) -> Path:
    from docx import Document
    from docx.shared import Inches

    document = Document()
    document.core_properties.title = "Divider Datasheet"
    document.core_properties.author = "A. Author"
    document.add_heading("Divider Datasheet", 0)
    document.add_paragraph("A Wilkinson power divider splits the input signal into two output ports.")
    document.add_heading("Specifications", level=1)
    table = document.add_table(rows=3, cols=3)
    for row, values in zip(table.rows, ROWS, strict=True):
        for cell, value in zip(row.cells, values, strict=True):
            cell.text = "" if value is None else str(value)
    document.add_picture(str(image), width=Inches(2))
    document.add_paragraph(CAPTION, style="Caption")
    document.add_heading("Notes", level=2)
    document.add_paragraph("Matched with a 100 ohm resistor across the outputs.")
    document.save(str(path))
    return path


def build_pptx(path: Path, image: Path) -> Path:
    from pptx import Presentation
    from pptx.util import Emu, Inches

    deck = Presentation()
    deck.core_properties.title = "Divider Overview"
    first = deck.slides.add_slide(deck.slide_layouts[1])
    first.shapes.title.text = "Wilkinson power divider"
    first.shapes.placeholders[1].text_frame.text = "Two output ports, equal amplitude and phase."
    table = first.shapes.add_table(3, 3, Emu(0), Emu(3000000), Inches(5), Inches(2)).table
    for index, values in enumerate(ROWS):
        for column, value in enumerate(values):
            table.cell(index, column).text = "" if value is None else str(value)
    second = deck.slides.add_slide(deck.slide_layouts[5])  # title only
    second.shapes.title.text = "Layout"
    held = second.shapes.add_picture(str(image), Inches(1), Inches(2), Inches(3), Inches(2))
    caption = second.shapes.add_textbox(
        held.left, held.top + held.height + 100000, held.width, Emu(400000)
    )
    caption.text_frame.text = "Figure 2. Layout of the divider."
    second.notes_slide.notes_text_frame.text = "Mention the isolation resistor."
    deck.save(str(path))
    return path


def build_xlsx(path: Path) -> Path:
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Data"
    for values in ROWS + [["Return loss (dB)", 15, 30]]:
        sheet.append(values)
    workbook.create_sheet("Empty")
    workbook.create_sheet("Hidden sheet").sheet_state = "hidden"
    workbook.save(str(path))
    return path


def test_a_word_document_is_cut_at_its_heading_styles(tmp_path: Path) -> None:
    source = build_docx(tmp_path / "datasheet.docx", picture(tmp_path / "fig.png"))
    kinds = read(office.DocxConnector(), source, tmp_path)

    document = kinds["document"][0]
    assert document.level == Level.DOCUMENT and document.title == "Divider Datasheet"
    assert document.fields["author"] == "A. Author"
    assert (document.fields["n_sections"], document.fields["n_tables"], document.fields["n_figures"]) == (3, 1, 1)
    assert document.fields["outline"] == ["Divider Datasheet", "Specifications", "Notes"]

    sections = kinds["section"]
    assert [section.locator for section in sections] == ["s1", "s2", "s3"]
    assert sections[0].fields["heading_path"] == ["Divider Datasheet"]
    assert sections[0].fields["paragraph"] == 2  # the title line is the first paragraph
    assert sections[1].fields["heading_path"] == ["Divider Datasheet", "Specifications"]
    assert sections[2].fields["heading_path"] == ["Divider Datasheet", "Specifications", "Notes"]
    assert "splits the input signal" in sections[0].text and "100 ohm resistor" in sections[2].text

    table = kinds["table"][0]
    assert table.locator == "t1" and table.fields["caption"] is None  # the caption below is the picture's
    assert table.fields["rows"] == [["Parameter", "Min", "Max"], ["Frequency (GHz)", "2.3", "2.5"],
                                    ["Isolation (dB)", "20", ""]]

    figure = kinds["figure"][0]
    assert figure.locator == "f1" and figure.fields["caption"] == CAPTION
    assert figure.fields["image"] and (tmp_path / "derived" / "w" / figure.fields["image"]).is_file()


def test_a_deck_is_read_slide_by_slide_with_notes_tables_and_pictures(tmp_path: Path) -> None:
    source = build_pptx(tmp_path / "overview.pptx", picture(tmp_path / "fig.png"))
    kinds = read(office.PptxConnector(), source, tmp_path)

    document = kinds["document"][0]
    assert document.title == "Divider Overview" and document.fields["n_slides"] == 2
    assert (document.fields["n_tables"], document.fields["n_figures"]) == (1, 1)
    sections = kinds["section"]
    assert [section.locator for section in sections] == ["slide-1", "slide-2"]
    assert sections[0].fields["slide"] == 1 and sections[0].fields["slide_title"] == "Wilkinson power divider"
    assert sections[0].fields["has_notes"] is False and "equal amplitude" in sections[0].text
    assert sections[1].fields["has_notes"] is True and "isolation resistor" in sections[1].text
    assert sections[0].fields["heading_path"] == ["Wilkinson power divider"]
    table = kinds["table"][0]
    assert (table.locator, table.fields["slide"]) == ("slide-1:t1", 1) and table.fields["n_rows"] == 3
    figure = kinds["figure"][0]
    assert (figure.locator, figure.fields["caption"]) == ("slide-2:f1", "Figure 2. Layout of the divider.")


def test_a_workbook_is_read_sheet_by_sheet_as_tables(tmp_path: Path) -> None:
    kinds = read(office.XlsxConnector(), build_xlsx(tmp_path / "measurements.xlsx"), tmp_path)

    document = kinds["document"][0]
    assert document.level == Level.PARSED and document.fields["sheets"] == ["Data", "Empty", "Hidden sheet"]
    assert "section" not in kinds  # a sheet is a table, not prose
    assert [table.locator for table in kinds["table"]] == ["sheet:Data"]  # the empty sheet is left out
    table = kinds["table"][0]
    assert table.fields["rows"][:2] == [["Parameter", "Min", "Max"], ["Frequency (GHz)", "2.3", "2.5"]]
    assert table.fields["rows_shown"] == 4 and table.fields["rows_cut"] is False


def test_a_workbook_with_no_value_says_so(tmp_path: Path) -> None:
    from openpyxl import Workbook

    source = tmp_path / "blank.xlsx"
    Workbook().save(str(source))
    kinds = read(office.XlsxConnector(), source, tmp_path)
    assert kinds["document"][0].fields["notes"] == ["no sheet holds a value"]


def test_files_that_are_not_what_they_say_are_reported_not_swallowed(tmp_path: Path) -> None:
    for name, connector, word in (("x.docx", office.DocxConnector(), "Word document"),
                                  ("x.pptx", office.PptxConnector(), "PowerPoint deck"),
                                  ("x.xlsx", office.XlsxConnector(), "Excel workbook")):
        broken = tmp_path / name
        broken.write_bytes(b"PK\x03\x04not really an Office file")
        with pytest.raises(ValueError, match=rf"{word} could not be read"):
            list(connector.extract(context(broken, tmp_path)))


def test_an_old_format_is_converted_on_a_copy_and_says_so(tmp_path: Path) -> None:
    program = office.converter({})
    if program is None:
        pytest.skip("LibreOffice is not on this machine")
    modern = build_docx(tmp_path / "datasheet.docx", picture(tmp_path / "fig.png"))
    home = tmp_path / "home"
    old = office.convert(modern, home / "make", "doc", program)  # makes the fixture: a real DOC file
    assert old.suffix == ".doc"
    before = old.stat()
    modern_before = modern.stat()

    kinds = read(office.LegacyOfficeConnector(), old, home, office_converter=program)
    document = kinds["document"][0]
    assert document.method == "tool" and "converted" in document.tags
    assert document.evidence["converted_from"] == "doc" and document.fields["ext"] == "doc"
    assert document.fields["outline"] == ["Divider Datasheet", "Specifications", "Notes"]
    assert kinds["table"][0].fields["rows"][1] == ["Frequency (GHz)", "2.3", "2.5"]
    assert "100 ohm resistor" in kinds["section"][-1].text
    # The source was only read, and nothing was left next to it: the copy lives in the scratch folder.
    after, modern_after = old.stat(), modern.stat()
    assert (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns)
    assert (modern_after.st_size, modern_after.st_mtime_ns) == (modern_before.st_size, modern_before.st_mtime_ns)
    assert (home / "tmp" / "w" / "in" / "datasheet.doc").is_file()
    assert sorted(path.name for path in old.parent.iterdir()) == ["datasheet.doc"]


def test_without_a_converter_old_formats_wait_at_the_catalog_and_say_why(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "old.doc"
    source.write_bytes(b"\xd0\xcf\x11\xe0not really")
    registry = default_registry()
    monkeypatch.setattr(office, "converter", lambda settings: settings.get("office_converter"))
    connector = registry.resolve("doc", source)
    assert connector.__class__ is office.LegacyOfficeConnector  # chosen either way: the record says what happened

    waiting = list(connector.extract(context(source, tmp_path)))
    assert len(waiting) == 1 and waiting[0].level == Level.CATALOG
    assert "no converter" in waiting[0].fields["note"] and "office_converter" in waiting[0].fields["note"]
    # A converter named in the settings is the one used, though none is on the PATH.
    modern = build_docx(tmp_path / "modern.docx", picture(tmp_path / "fig.png"))
    used = {}

    def stand_in(source, work, target, program):
        used["program"] = program
        return modern  # stands in for what LibreOffice would have made

    monkeypatch.setattr(office, "convert", stand_in)
    drafts = list(connector.extract(context(source, tmp_path, office_converter="/somewhere/soffice")))
    assert used["program"] == "/somewhere/soffice"
    assert drafts[0].level > Level.CATALOG and drafts[0].method == "tool" and drafts[0].tags[0] == "converted"
