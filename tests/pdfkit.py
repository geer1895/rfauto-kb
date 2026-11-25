"""PDF files for tests, written with ReportLab.

A small vocabulary so that each test says what its file contains: lines of text
at chosen sizes and weights, a table ruled with lines, a picture with a caption,
a page that is nothing but a scanned picture, bookmarks. Text is Latin-1: the
standard fonts show nothing else.
"""

from __future__ import annotations

import io
from dataclasses import dataclass, field
from pathlib import Path

from reportlab.lib.pagesizes import letter
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

PAGE_W, PAGE_H = letter  # 612 x 792 points
BODY = 11.0


@dataclass
class Text:
    x: float
    y: float  # from the bottom of the page, in points
    string: str
    size: float = BODY
    bold: bool = False


@dataclass
class PdfPage:
    text: list[Text | tuple[float, float, str]] = field(default_factory=list)  # x, y, string at body size
    lines: list[tuple[float, float, float, float]] = field(default_factory=list)  # x0, y0, x1, y1
    image: tuple[bytes, int, int] | None = None  # raw RGB pixels, width, height
    image_box: tuple[float, float, float, float] = (72, 230, 540, 650)  # x0, y0, x1, y1

    def texts(self) -> list[Text]:
        return [item if isinstance(item, Text) else Text(item[0], item[1], item[2]) for item in self.text]


def ruled_table(x: float, top: float, widths: list[float], row_height: float, n_rows: int) -> list[tuple[float, float, float, float]]:
    """The rulings of a closed grid: the outer box and the separators inside it."""
    right, bottom = x + sum(widths), top - row_height * n_rows
    lines = [(x, top, right, top), (x, bottom, right, bottom), (x, bottom, x, top), (right, bottom, right, top)]
    lines += [(x + sum(widths[:column]), bottom, x + sum(widths[:column]), top) for column in range(1, len(widths))]
    lines += [(x, top - row_height * row, right, top - row_height * row) for row in range(1, n_rows)]
    return lines


def build_pdf(path: Path, pages: list[PdfPage], *, title: str = "Untitled", author: str = "",
              outline: list[tuple[str, int]] | None = None) -> Path:
    """Write ``pages`` to ``path``. ``outline`` is a list of (bookmark title, page index from 0)."""
    sheet = canvas.Canvas(str(path), pagesize=letter, invariant=1)
    sheet.setTitle(title)
    sheet.setAuthor(author)
    sheet.setSubject("")
    sheet.setCreator("")
    for number, page in enumerate(pages, start=1):
        mark = f"page{number}"
        sheet.bookmarkPage(mark)
        for name, index in outline or []:
            if index == number - 1:
                sheet.addOutlineEntry(name, mark, level=0, closed=False)
        sheet.setLineWidth(0.6)
        for x0, y0, x1, y1 in page.lines:
            sheet.line(x0, y0, x1, y1)
        if page.image is not None:
            from PIL import Image

            data, width, height = page.image
            x0, y0, x1, y1 = page.image_box
            picture = Image.open(io.BytesIO(_png(data, width, height)))
            sheet.drawImage(ImageReader(picture), x0, y0, x1 - x0, y1 - y0)
        for item in page.texts():
            sheet.setFont("Helvetica-Bold" if item.bold else "Helvetica", item.size)
            sheet.drawString(item.x, item.y, item.string)
        sheet.showPage()
    sheet.save()
    return path


def _png(data: bytes, width: int, height: int) -> bytes:
    from PIL import Image

    buffer = io.BytesIO()
    Image.frombytes("RGB", (width, height), data).save(buffer, format="PNG")
    return buffer.getvalue()


def text_image(lines: list[str], *, width: int = 900, scale: int = 4) -> tuple[bytes, int, int]:
    """Raw RGB pixels of ``lines`` set in Pillow's bundled font, black on white."""
    from PIL import Image, ImageDraw, ImageFont

    font = ImageFont.load_default(size=10 * scale)
    height = len(lines) * 14 * scale + 8 * scale
    picture = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(picture)
    for number, line in enumerate(lines):
        draw.text((16 * scale, 4 * scale + number * 14 * scale), line, fill="black", font=font)
    return picture.tobytes(), width, height


def page_image(lines: list[str]) -> tuple[bytes, int, int]:
    """A scanned page: body-size text at the top of a white page with a US Letter's shape."""
    from PIL import Image, ImageDraw, ImageFont

    width, height = 1224, 1584  # two pixels per point
    picture = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(picture)
    font = ImageFont.load_default(size=22)  # 11 points
    for number, line in enumerate(lines):
        draw.text((72 * 2, 72 * 2 + number * 30), line, fill="black", font=font)
    return picture.tobytes(), width, height
