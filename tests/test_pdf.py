from __future__ import annotations

from pathlib import Path

import pytest

from design_kb.connectors import default_registry
from design_kb.connectors import pdf as pdf_connector
from design_kb.contracts import ExtractContext, FileRecord, Level
from pdfkit import PdfPage, Text, build_pdf, page_image, ruled_table, text_image

pytest.importorskip("pypdfium2")
pytest.importorskip("reportlab")

LONG = "A Wilkinson power divider splits the input signal into two output ports of equal amplitude."
CHAPTER = "Chapter 1 Introduction"
SECTION = "1.1 Even and odd modes"
CELLS = [("Material", "Er", "Loss tangent"), ("Rogers RO4350B", "3.48", "0.0037"), ("FR-4", "4.4", "0.02")]
SCAN = ["Scanned page about isolation", "resistor 100 ohm"]


def table_cells(top: float = 590) -> list[Text]:
    return [Text(x, top - 15 - 20 * row, value)
            for row, values in enumerate(CELLS) for x, value in zip((80, 250, 400), values, strict=True)]


def book(*, scanned: bool = True) -> list[PdfPage]:
    """Three pages of text (the last two with a running head and a folio) and, unless told otherwise, a scan."""
    pages = [
        PdfPage(
            text=[
                Text(72, 720, "Power Dividers", 22, bold=True),
                Text(72, 680, CHAPTER, 18, bold=True),
                Text(72, 650, LONG), Text(72, 635, LONG),
                Text(72, 612, "Table 1.1 Typical substrate parameters"),
                *table_cells(),
            ],
            lines=ruled_table(72, 590, [148, 130, 238], 20, 3),
        ),
        PdfPage(
            text=[
                Text(72, 750, CHAPTER),
                Text(72, 720, SECTION, 14, bold=True),
                Text(72, 690, "The even mode drives both output ports in phase, and the odd mode is what isolates them."),
                Text(72, 675, "A resistor across the outputs absorbs the odd mode and leaves the even mode alone."),
                Text(72, 200, "Figure 1.2 Layout of a two-stage divider."),
                Text(300, 30, "2"),
            ],
            image=text_image(["Wilkinson divider", "Rogers RO4350B 0.508 mm"]), image_box=(72, 230, 540, 650),
        ),
        PdfPage(text=[Text(72, 750, CHAPTER), Text(72, 700, LONG), Text(72, 685, LONG), Text(300, 30, "3")]),
    ]
    if scanned:
        pages.append(PdfPage(image=page_image(SCAN), image_box=(0, 0, 612, 792)))
    return pages


def context(path: Path, home: Path, **settings) -> ExtractContext:
    stat = path.stat()
    record = FileRecord(
        path=path, rel_path=path.name, name=path.name, ext=path.suffix.lstrip("."), size=stat.st_size,
        mtime_ns=stat.st_mtime_ns, content_sha256="0" * 64, root_id="r", root_path=path.parent,
    )
    return ExtractContext(record, home / "tmp" / "w", home / "derived" / "w", settings)


def read(path: Path, home: Path, **settings) -> dict[str, list]:
    kinds: dict[str, list] = {}
    for draft in pdf_connector.PdfConnector().extract(context(path, home, **settings)):
        kinds.setdefault(draft.kind, []).append(draft)
    return kinds


def test_pages_headings_tables_and_figures_know_their_page(tmp_path: Path) -> None:
    source = build_pdf(
        tmp_path / "dividers.pdf", book(scanned=False), title="Power Dividers", author="A. Author",
        outline=[("1 Introduction", 0), ("1.1 Even and odd modes", 1)],
    )
    kinds = read(source, tmp_path, ocr=False)

    document = kinds["document"][0]
    assert document.level == Level.DOCUMENT and document.method == "deterministic"
    assert document.title == "Power Dividers" and document.fields["author"] == "A. Author"
    assert (document.fields["n_pages"], document.fields["n_tables"], document.fields["n_figures"]) == (3, 1, 1)
    assert [(item["title"], item["page"]) for item in document.fields["bookmarks"]] == [
        ("1 Introduction", 1), ("1.1 Even and odd modes", 2),
    ]
    TITLE = "Power Dividers"  # the title line is the top of the heading tree
    assert document.fields["outline"] == [TITLE, CHAPTER, SECTION]
    assert document.fields["running_heads"] == 4  # the head on two pages and the two folios

    sections = kinds["section"]
    assert [section.locator for section in sections] == ["p1", "p2", "p3"]
    assert [section.fields["page"] for section in sections] == [1, 2, 3]
    assert sections[0].fields["heading_path"] == [TITLE, CHAPTER]
    assert sections[1].fields["heading_path"] == [TITLE, CHAPTER, SECTION]
    assert sections[2].fields["heading_path"] == [TITLE, CHAPTER, SECTION]  # carried over the page break
    assert "splits the input signal" in sections[0].text
    assert "absorbs the odd mode" in sections[1].text and "splits the input signal" in sections[2].text
    assert all(CHAPTER not in section.text for section in sections)  # the running head is left out

    table = kinds["table"][0]
    assert table.locator == "p1:t1" and table.fields["page"] == 1
    assert table.fields["caption"] == "Table 1.1 Typical substrate parameters"
    assert table.fields["rows"] == [list(row) for row in CELLS]
    assert "Rogers RO4350B | 3.48 | 0.0037" in table.text

    figure = kinds["figure"][0]
    assert figure.locator == "p2:f1" and figure.fields["page"] == 2
    assert figure.fields["caption"] == "Figure 1.2 Layout of a two-stage divider."
    assert figure.fields["image"] and (tmp_path / "derived" / "w" / figure.fields["image"]).is_file()
    assert "Figure 1.2" in figure.title


def test_a_scanned_page_is_read_by_text_recognition_and_marked_so(tmp_path: Path) -> None:
    if not pdf_connector.ocr.available():
        pytest.skip("the ocr extra is not installed")
    kinds = read(build_pdf(tmp_path / "with_scan.pdf", book(), title="With a scan"), tmp_path, ocr=True)
    document = kinds["document"][0]
    assert (document.fields["pages_with_text"], document.fields["pages_ocr"], document.fields["pages_unread"]) == (3, 1, 0)
    assert "scanned" in document.tags and document.method == "deterministic"
    scanned = [section for section in kinds["section"] if section.fields["page"] == 4]
    assert len(scanned) == 1
    assert scanned[0].method == "ocr" and "ocr" in scanned[0].tags
    assert scanned[0].fields["ocr_mean_confidence"] > 0.5
    assert "isolation" in scanned[0].text.lower() and "100" in scanned[0].text
    assert [figure.fields["page"] for figure in kinds["figure"]] == [2]  # the page is the picture: no figure


def test_without_text_recognition_a_scanned_page_is_recorded_as_unread(tmp_path: Path) -> None:
    kinds = read(build_pdf(tmp_path / "scan_off.pdf", book(), title="Scan off"), tmp_path, ocr=False)
    document = kinds["document"][0]
    assert (document.fields["pages_with_text"], document.fields["pages_unread"]) == (3, 1)
    assert any("no text layer" in note and "switched off" in note for note in document.fields["notes"])
    assert [section.fields["page"] for section in kinds["section"]] == [1, 2, 3]
    assert document.level == Level.DOCUMENT and "scanned" not in document.tags


def test_a_pdf_that_is_only_pictures_is_registered_as_parsed_not_understood(tmp_path: Path) -> None:
    page = PdfPage(image=page_image(["only a picture"]), image_box=(0, 0, 612, 792))
    kinds = read(build_pdf(tmp_path / "pictures.pdf", [page], title="Pictures"), tmp_path, ocr=False)
    document = kinds["document"][0]
    assert document.level == Level.PARSED and document.fields["pages_unread"] == 1
    assert set(kinds) == {"document"}


def test_a_running_head_is_left_out_of_the_text_and_counted(tmp_path: Path) -> None:
    pages = [
        PdfPage(text=[Text(72, 750, "Handbook of Power Dividers", 14, bold=True),
                      Text(72, 700, f"Page {number} starts here. " + LONG * 2), Text(300, 30, str(number))])
        for number in range(1, 7)
    ]
    kinds = read(build_pdf(tmp_path / "running.pdf", pages), tmp_path, ocr=False)
    assert kinds["document"][0].fields["running_heads"] == 12  # six heads and six folios
    joined = "\n".join(section.text for section in kinds["section"])
    assert "Handbook of Power Dividers" not in joined and "Page 3 starts here." in joined
    assert "outline" not in kinds["document"][0].fields  # repeated large type is not a heading
    assert [section.fields["page"] for section in kinds["section"]] == [1, 2, 3, 4, 5, 6]


def test_a_file_that_is_not_a_pdf_is_reported_not_swallowed(tmp_path: Path) -> None:
    broken = tmp_path / "broken.pdf"
    broken.write_bytes(b"%PDF-1.4\nnot really a pdf")
    with pytest.raises(ValueError, match="could not be opened"):
        list(pdf_connector.PdfConnector().extract(context(broken, tmp_path)))


def test_without_the_engine_a_pdf_is_left_to_the_catalog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = pdf_connector.library
    source = build_pdf(tmp_path / "x.pdf", book(scanned=False))
    registry = default_registry()
    monkeypatch.setattr(pdf_connector, "library", lambda name: None if name == "pypdfium2" else real(name))
    assert registry.resolve("pdf", source) is None  # nothing claims it: the pipeline catalogs it
    monkeypatch.setattr(pdf_connector, "library", real)
    assert registry.resolve("pdf", source).__class__ is pdf_connector.PdfConnector


def test_a_ruled_box_with_little_text_is_not_a_table(tmp_path: Path) -> None:
    page = PdfPage(text=[Text(72, 700, LONG), Text(72, 680, LONG), Text(80, 575, "Name")],
                   lines=ruled_table(72, 590, [148, 130, 238], 20, 3))
    kinds = read(build_pdf(tmp_path / "box.pdf", [page]), tmp_path, ocr=False)
    assert "table" not in kinds and kinds["document"][0].fields["n_tables"] == 0
    assert "Name" in "\n".join(section.text for section in kinds["section"])  # its text is still there


def test_two_sections_on_one_page_are_kept_apart(tmp_path: Path) -> None:
    page = PdfPage(text=[
        Text(72, 720, "Even and odd modes", 14, bold=True), Text(72, 690, LONG),
        Text(72, 650, "The isolation resistor", 14, bold=True),
        Text(72, 620, "A resistor of twice the port impedance absorbs the odd mode and leaves the even mode alone."),
    ])
    kinds = read(build_pdf(tmp_path / "two.pdf", [page]), tmp_path, ocr=False)
    sections = kinds["section"]
    # The second section must not replace the first: a page can hold several, so the locator says which.
    assert [section.locator for section in sections] == ["p1", "p1.2"]
    assert sections[0].fields["heading_path"] == ["Even and odd modes"] and "splits the input" in sections[0].text
    # Two headings of one level: the second opens a section of its own, it does not nest under the first.
    assert sections[1].fields["heading_path"] == ["The isolation resistor"]
    assert "twice the port impedance" in sections[1].text
    assert all(section.fields["page"] == 1 for section in sections)


def test_a_table_with_nothing_drawn_around_it_is_found_where_its_words_line_up(tmp_path: Path) -> None:
    page = PdfPage(text=[
        Text(72, 700, "Table 2. Electrical specifications"), Text(80, 660, "Parameter"), Text(250, 660, "Min"),
        Text(400, 660, "Max"), Text(80, 640, "Frequency (GHz)"), Text(250, 640, "2.3"), Text(400, 640, "2.5"),
        Text(80, 620, "Isolation (dB)"), Text(250, 620, "20"), Text(400, 620, "30"),
    ])
    kinds = read(build_pdf(tmp_path / "plain.pdf", [page]), tmp_path, ocr=False)
    (table,) = kinds["table"]
    assert table.fields["ruled"] is False and table.fields["caption"] == "Table 2. Electrical specifications"
    assert table.fields["rows"] == [["Parameter", "Min", "Max"], ["Frequency (GHz)", "2.3", "2.5"],
                                    ["Isolation (dB)", "20", "30"]]


def test_two_columns_of_running_text_are_not_mistaken_for_a_table(tmp_path: Path) -> None:
    left, right = LONG[:58], LONG[58:]
    page = PdfPage(text=[item for row in range(8)
                         for item in (Text(72, 700 - 14 * row, left), Text(320, 700 - 14 * row, right))])
    kinds = read(build_pdf(tmp_path / "columns.pdf", [page]), tmp_path, ocr=False)
    assert "table" not in kinds
    assert kinds["document"][0].fields["n_tables"] == 0
    assert len(kinds["section"]) == 1 and "splits the input signal" in kinds["section"][0].text
