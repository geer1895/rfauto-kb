from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pytest

from design_kb.connectors import default_registry
from design_kb.connectors import markup as markup_connector
from design_kb.contracts import ExtractContext, FileRecord, Level

pytest.importorskip("bs4")

PAGE = """<!doctype html>
<html lang="en"><head><title>Wilkinson power divider - datasheet</title>
<meta name="author" content="A. Author"><meta name="description" content="A two-port divider"></head>
<body>
<header>Site menu</header>
<nav><a href="/">Home</a></nav>
<h1>Wilkinson power divider</h1>
<p>The divider splits the input signal into two output ports.</p>
<script>alert("tracking")</script>
<h2 id="specs">Specifications</h2>
<p>Table 1. Electrical specifications at 2.4 GHz.</p>
<table id="t1"><tr><th>Parameter</th><th>Min</th><th>Max</th></tr>
<tr><td>Frequency (GHz)</td><td>2.3</td><td>2.5</td></tr>
<tr><td>Isolation (dB)</td><td>20</td><td></td></tr></table>
<figure id="f1"><img src="images/layout.png" alt="Divider layout" width="600" height="400">
<figcaption>Figure 1. Layout of the divider.</figcaption></figure>
<div>Text set straight in a <b>division</b>, with no paragraph around it.</div>
<img src="icon.png" width="16" height="16" alt="an icon">
<h3>Notes</h3><p>Matched with a 100 ohm resistor across the outputs.</p>
<footer>Copyright</footer>
</body></html>
"""


def context(path: Path, home: Path, **settings) -> ExtractContext:
    stat = path.stat()
    record = FileRecord(
        path=path, rel_path=path.name, name=path.name, ext=path.suffix.lstrip("."), size=stat.st_size,
        mtime_ns=stat.st_mtime_ns, content_sha256="0" * 64, root_id="r", root_path=path.parent,
    )
    return ExtractContext(record, home / "tmp" / "w", home / "derived" / "w", settings)


def read(connector, path: Path, home: Path) -> dict[str, list]:
    kinds: dict[str, list] = {}
    for draft in connector.extract(context(path, home)):
        kinds.setdefault(draft.kind, []).append(draft)
    return kinds


def build_epub(path: Path) -> Path:
    chapter = """<?xml version="1.0" encoding="utf-8"?>
<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Chapter 1</title></head><body>
<h1>Chapter 1 Introduction</h1><p>A Wilkinson power divider splits the input signal.</p>
<h2 id="even">Even and odd modes</h2><p>The even mode drives both ports in phase.</p>
<figure><img src="../images/fig1.png" alt="The layout"/><figcaption>Figure 1.1 Layout.</figcaption></figure>
</body></html>"""
    package = """<?xml version="1.0" encoding="utf-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="id">
<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
<dc:title>Power Dividers</dc:title><dc:creator>A. Author</dc:creator><dc:creator>B. Author</dc:creator>
<dc:language>en</dc:language><dc:publisher>Small Press</dc:publisher><dc:date>2020-05-01</dc:date>
<dc:subject>Power dividers</dc:subject><dc:description>&lt;p&gt;A short book&lt;/p&gt;</dc:description>
</metadata>
<manifest>
<item id="c1" href="text/ch1.xhtml" media-type="application/xhtml+xml"/>
<item id="c2" href="text/ch2.xhtml" media-type="application/xhtml+xml"/>
<item id="css" href="style/main.css" media-type="text/css"/>
<item id="pic" href="images/fig1.png" media-type="image/png"/>
</manifest>
<spine><itemref idref="c1"/><itemref idref="css"/><itemref idref="c2"/></spine>
</package>"""
    from PIL import Image

    picture = io.BytesIO()
    Image.new("RGB", (40, 30), (200, 30, 30)).save(picture, format="PNG")
    with zipfile.ZipFile(path, "w") as book:
        book.writestr("mimetype", "application/epub+zip")
        book.writestr("META-INF/container.xml", """<?xml version="1.0"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>
</container>""")
        book.writestr("OEBPS/content.opf", package)
        book.writestr("OEBPS/text/ch1.xhtml", chapter)
        book.writestr("OEBPS/images/fig1.png", picture.getvalue())
    return path


def test_an_html_page_is_cut_at_its_headings_and_keeps_its_tables_and_figures(tmp_path: Path) -> None:
    source = tmp_path / "datasheet.html"
    source.write_text(PAGE, encoding="utf-8")
    kinds = read(markup_connector.HtmlConnector(), source, tmp_path)

    document = kinds["document"][0]
    assert document.level == Level.DOCUMENT and document.method == "deterministic"
    assert document.title == "Wilkinson power divider - datasheet"
    assert (document.fields["author"], document.fields["language"]) == ("A. Author", "en")
    assert document.fields["description"] == "A two-port divider"
    assert (document.fields["n_sections"], document.fields["n_tables"], document.fields["n_figures"]) == (4, 1, 1)
    assert document.fields["outline"] == ["Wilkinson power divider", "Specifications", "Notes"]

    sections = kinds["section"]
    assert [section.locator for section in sections] == ["s1", "s2", "s3", "s4"]
    assert sections[0].fields["heading_path"] == ["Wilkinson power divider"]
    assert sections[1].fields["heading_path"] == ["Wilkinson power divider", "Specifications"]
    assert sections[1].fields["anchor"] == "specs" and "anchor" not in sections[0].fields
    assert sections[2].text == "Text set straight in a division, with no paragraph around it."
    assert sections[3].fields["heading_path"][-1] == "Notes"
    joined = "\n".join(section.text for section in sections)
    assert "tracking" not in joined and "Site menu" not in joined and "Copyright" not in joined

    table = kinds["table"][0]
    assert (table.locator, table.fields["anchor"]) == ("t1", "t1")
    assert table.fields["caption"] == "Table 1. Electrical specifications at 2.4 GHz."
    assert table.fields["rows"] == [["Parameter", "Min", "Max"], ["Frequency (GHz)", "2.3", "2.5"],
                                    ["Isolation (dB)", "20", ""]]
    assert table.fields["n_rows"] == 3 and table.fields["n_cols"] == 3

    figure = kinds["figure"][0]
    assert (figure.locator, figure.fields["anchor"]) == ("f1", "f1")
    assert figure.fields["caption"] == "Figure 1. Layout of the divider."
    assert figure.fields["alt"] == "Divider layout" and figure.fields["src"] == "images/layout.png"
    assert (figure.fields["width"], figure.fields["height"]) == (600, 400)  # the icon is not a figure


def test_an_epub_is_read_chapter_by_chapter_with_its_own_metadata(tmp_path: Path) -> None:
    source = build_epub(tmp_path / "dividers.epub")
    kinds = read(markup_connector.EpubConnector(), source, tmp_path)

    document = kinds["document"][0]
    assert document.title == "Power Dividers" and document.fields["authors"] == ["A. Author", "B. Author"]
    assert (document.fields["language"], document.fields["publisher"], document.fields["published"]) == (
        "en", "Small Press", "2020-05-01")
    assert document.fields["description"] == "A short book" and document.fields["subjects"] == ["Power dividers"]
    assert document.fields["n_chapters"] == 3 and document.tags[:3] == ["document", "epub", "book"]
    assert "chapter 3 is missing" in document.fields["notes"]  # the spine lists a stylesheet and a chapter that is not there

    sections = kinds["section"]
    assert [section.locator for section in sections] == ["c1s1", "c1s2"]
    assert sections[0].fields["chapter"] == 1 and sections[0].fields["chapter_file"] == "text/ch1.xhtml"
    assert sections[0].fields["heading_path"] == ["Chapter 1 Introduction"]
    assert sections[1].fields["heading_path"] == ["Chapter 1 Introduction", "Even and odd modes"]
    assert sections[1].fields["anchor"] == "even"

    figure = kinds["figure"][0]
    assert figure.locator == "c1f1" and figure.fields["caption"] == "Figure 1.1 Layout."
    assert figure.fields["alt"] == "The layout" and figure.fields["src"] == "../images/fig1.png"
    saved = tmp_path / "derived" / "w" / figure.fields["image"]
    assert saved.name == "c1f1.png" and saved.read_bytes()[:4] == b"\x89PNG"


def test_a_broken_epub_is_reported_not_swallowed(tmp_path: Path) -> None:
    broken = tmp_path / "broken.epub"
    broken.write_bytes(b"PK\x03\x04not really a zip")
    with pytest.raises(ValueError, match="could not be opened"):
        read(markup_connector.EpubConnector(), broken, tmp_path)
    empty = tmp_path / "empty.epub"
    with zipfile.ZipFile(empty, "w") as book:
        book.writestr("hello.txt", "nothing here")
    kinds = read(markup_connector.EpubConnector(), empty, tmp_path)
    assert any("no package document found" in note for note in kinds["document"][0].fields["notes"])
    assert "section" not in kinds


def test_without_the_parser_html_and_epub_are_left_to_the_catalog(tmp_path: Path,
                                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    registry = default_registry()
    page, book = tmp_path / "a.html", build_epub(tmp_path / "b.epub")
    page.write_text(PAGE, encoding="utf-8")
    monkeypatch.setattr(markup_connector, "library", lambda: None)
    assert registry.resolve("html", page) is None and registry.resolve("epub", book) is None
