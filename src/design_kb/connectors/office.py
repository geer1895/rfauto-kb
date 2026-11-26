"""Word, PowerPoint and Excel, and what came before them.

Each is read by its own library, for what the file states:

- **Word**: a paragraph styled as a heading is a heading; tables are read
  cell by cell; a picture is a figure, with the caption paragraph under it.
- **PowerPoint**: slide by slide, with each slide's text, tables, pictures and
  the speaker's notes.
- **Excel**: sheet by sheet, each sheet a table with its first rows shown.

None of the three has pages. A Word passage is located by its heading path and
its place among the body's paragraphs, a slide by its number, a sheet by its
name.

The formats before them (DOC, PPT, XLS), and RTF and the OpenDocument formats,
have no library that reads their structure well. They are converted with
LibreOffice, on a copy inside the library's scratch folder, and the result is
read like the modern format. Without LibreOffice on the machine they stay at
the catalog level until it is there.
"""

from __future__ import annotations

import glob
import os
import re
import shutil
import subprocess
import zipfile
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from importlib import import_module
from itertools import islice
from pathlib import Path
from typing import Any

from ..contracts import AssetDraft, ExtractContext, Level
from .catalog import catalog_draft
from .docbuilder import DocumentBuilder, clip
from .pdf import _CAPTION

CONVERT_TIMEOUT_S = 180
MAX_SAVED_PICTURES = 120
MAX_PICTURE_MB = 8
SHEET_ROWS_SHOWN = 60
SHEET_COLS_SHOWN = 80
CAPTION_REACH = 457200  # a caption sits within half an inch of its figure (EMU)
_HEADING_STYLE = re.compile(r"heading\s*(\d)", re.IGNORECASE)
_CAPTION_STYLE = re.compile(r"caption|题注|图注", re.IGNORECASE)
# Old format -> the format it is converted to, and the reader of that format.
_CONVERTS: dict[str, str] = {
    "doc": "docx", "dot": "docx", "docm": "docx", "rtf": "docx", "odt": "docx", "wpd": "docx",
    "ppt": "pptx", "pps": "pptx", "odp": "pptx",
    "xls": "xlsx", "xlsm": "xlsx", "ods": "xlsx", "wb2": "xlsx",
}


def library(name: str):
    try:
        return import_module(name)
    except ImportError:
        return None


def converter(settings: dict[str, Any]) -> str | None:
    """The program that converts old formats: LibreOffice's ``soffice``, configured or found."""
    told = str(settings.get("office_converter") or os.environ.get("DKB_SOFFICE") or "").strip('"')
    if told:
        return told if Path(told).is_file() or shutil.which(told) else None
    found = shutil.which("soffice") or shutil.which("soffice.exe")
    if found:
        return found
    for pattern in (
        r"C:\Program Files\LibreOffice\program\soffice.exe",
        r"C:\Program Files (x86)\LibreOffice\program\soffice.exe",
        "/Applications/LibreOffice.app/Contents/MacOS/soffice",
        "/usr/lib/libreoffice/program/soffice",
        "/opt/libreoffice*/program/soffice",
    ):
        for path in sorted(glob.glob(pattern)):
            return path
    return None


def convert(source: Path, work: Path, target: str, program: str) -> Path:
    """Convert a copy of ``source`` to ``target`` inside ``work``. The source itself is only read.

    LibreOffice keeps its settings in a profile folder. A private one is given
    to it here, so that nothing is written into the user's own profile and two
    conversions can run at once.
    """
    inbox, outbox, profile = work / "in", work / "out", work / "profile"
    for folder in (inbox, outbox, profile):
        folder.mkdir(parents=True, exist_ok=True)
    copy = inbox / f"{source.stem}.{source.suffix.lstrip('.').lower()}"
    shutil.copy2(source, copy)
    command = [
        program, f"-env:UserInstallation={profile.resolve().as_uri()}", "--headless", "--norestore",
        "--nolockcheck", "--nodefault", "--convert-to", target, "--outdir", str(outbox), str(copy),
    ]
    try:
        done = subprocess.run(command, capture_output=True, timeout=CONVERT_TIMEOUT_S, cwd=work)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"the converter did not finish in {CONVERT_TIMEOUT_S} s") from exc
    result = outbox / f"{source.stem}.{target}"
    if not result.is_file():
        tail = (done.stderr or done.stdout or b"").decode("utf-8", "replace").strip()[-200:]
        raise RuntimeError(f"the converter produced no {target} file" + (f": {tail}" if tail else ""))
    return result


# ------------------------------------------------------------------------ Word
def _macro_note(builder: DocumentBuilder, path: Path) -> None:
    """A macro project is named in the record. Its macros are never inspected or run.

    A VBA project sits in the package as a binary part; nothing here reads it.
    """
    try:
        with zipfile.ZipFile(path) as package:
            carries = any(name.endswith("vbaProject.bin") for name in package.namelist())
    except (OSError, zipfile.BadZipFile):
        return  # not a package at all: the reader reports that its own way
    if carries:
        builder.note("carries VBA macros (vbaProject.bin): macros were not inspected")


@dataclass
class _Flow:
    """Running text between headings, and where in the document each part sits."""
    builder: DocumentBuilder
    stack: list[tuple[int, str]] = field(default_factory=list)
    block: list[str] = field(default_factory=list)
    first: int = 0
    sections: int = 0
    tables: int = 0
    figures: int = 0

    def flush(self) -> None:
        if self.block:
            self.sections += 1
            self.builder.add_section(f"s{self.sections}", [title for _level, title in self.stack],
                                     "\n".join(self.block), extra={"paragraph": self.first})
            self.block.clear()


def read_docx(path: Path, builder: DocumentBuilder, ctx: ExtractContext) -> None:
    docx = library("docx")
    assert docx is not None
    _macro_note(builder, path)
    document = docx.Document(str(path))
    properties = document.core_properties
    _properties(builder, properties, ("title", "subject", "keywords", "category"))
    if properties.author:
        builder.info["author"] = " ".join(properties.author.split())[:200]
    for name in ("created", "modified"):
        value = getattr(properties, name, None)
        if value is not None:
            builder.info[name] = value.isoformat(timespec="seconds")[:19]
    body = [child for child in document.element.body.iterchildren()
            if child.tag.rsplit("}", 1)[-1] in ("p", "tbl")]
    flow = _Flow(builder)
    saved = 0
    paragraph_number = 0

    for index, element in enumerate(body):
        if element.tag.rsplit("}", 1)[-1] == "tbl":
            flow.flush()
            flow.tables += 1
            rows = [[cell.text for cell in row.cells] for row in docx.table.Table(element, document).rows]
            builder.add_table(f"t{flow.tables}", rows, caption=_caption_after(body, index, docx, document),
                              fields={"paragraph": paragraph_number})
            continue
        paragraph_number += 1
        paragraph = docx.text.paragraph.Paragraph(element, document)
        text = " ".join(paragraph.text.split())
        boxes = " ".join(" ".join(part.split()) for part in element.xpath(".//w:txbxContent//w:t/text()"))
        if boxes:
            text = f"{text} {boxes}".strip()
        try:
            style = paragraph.style.name if paragraph.style is not None else ""
        except KeyError:
            style = ""
        for blip in element.xpath(".//a:blip/@r:embed"):
            if flow.figures >= MAX_SAVED_PICTURES:
                break
            flow.flush()
            flow.figures += 1
            kept = _save_word_picture(ctx, document, blip, flow.figures)
            saved += kept is not None
            alt = (element.xpath(".//wp:docPr/@descr") or [None])[0]
            builder.add_figure(f"f{flow.figures}", alt=alt, caption=_caption_after(body, index, docx, document),
                               fields={"paragraph": paragraph_number, "image": kept})
        level = _level(style)
        if not text:
            continue
        if level is not None:
            flow.flush()
            while flow.stack and flow.stack[-1][0] >= level:
                flow.stack.pop()
            flow.stack.append((level, clip(text, 300)))
        else:
            if not flow.block:
                flow.first = paragraph_number
            flow.block.append(text)
    flow.flush()
    builder.info["n_paragraphs"] = paragraph_number
    builder.info["pictures_saved"] = saved


def _properties(builder: DocumentBuilder, properties: Any, names: tuple[str, ...]) -> None:
    for name in names:
        value = " ".join(str(getattr(properties, name, "") or "").split())
        if value:
            builder.info[name] = value[:300]


def _level(style: str) -> int | None:
    found = _HEADING_STYLE.search(style)
    if found:
        return min(int(found.group(1)), 6)
    # The document's title sits above every heading; it is level 0.
    return 0 if style.strip().lower() in ("title", "subtitle") else None


def _caption_after(body: list, index: int, docx: Any, document: Any) -> str | None:
    """The caption paragraph right after a table or a picture, when there is one."""
    looked = 0
    for following in body[index + 1:index + 4]:
        if following.tag.rsplit("}", 1)[-1] != "p" or following.xpath(".//a:blip"):
            break  # a table, or a picture with a caption of its own: not this one's caption
        text = " ".join(following.xpath("string(.)").split())
        if not text:
            continue
        style = following.xpath("string(./w:pPr/w:pStyle/@w:val)")
        if _CAPTION_STYLE.search(style) or _CAPTION.match(text):
            return clip(text, 400)
        looked += 1
        if looked >= 2:
            break
    return None


def _save_word_picture(ctx: ExtractContext, document: Any, blip: str, number: int) -> str | None:
    try:
        part = document.part.related_parts[blip]
        if len(part.blob) > MAX_PICTURE_MB << 20:
            return None
        suffix = Path(str(part.partname)).suffix.lower()
        return ctx.save_derived(f"figures/f{number}{suffix if suffix[:1] == '.' else '.png'}", part.blob)
    except Exception:
        return None


# ------------------------------------------------------------------- PowerPoint
def read_pptx(path: Path, builder: DocumentBuilder, ctx: ExtractContext) -> None:
    pptx = library("pptx")
    assert pptx is not None
    _macro_note(builder, path)
    deck = pptx.Presentation(str(path))
    _properties(builder, deck.core_properties, ("title", "subject", "keywords", "category"))
    builder.info["n_slides"] = len(deck.slides)
    tables = figures = 0
    for number, slide in enumerate(deck.slides, start=1):
        title = slide.shapes.title.text.strip() if slide.shapes.title is not None else ""
        texts: list[str] = []
        for shape in _leaves(slide.shapes):
            if getattr(shape, "has_text_frame", False) and shape.text_frame.text.strip():
                texts.append(" ".join(shape.text_frame.text.split()))
            if getattr(shape, "has_table", False):
                tables += 1
                rows = [[cell.text for cell in row.cells] for row in shape.table.rows]
                builder.add_table(f"slide-{number}:t{tables}", rows, caption=_near(slide, shape, below=False),
                                  fields={"slide": number})
            if shape._element.tag.rsplit("}", 1)[-1] == "pic":
                figures += 1
                builder.add_figure(
                    f"slide-{number}:f{figures}", alt=shape._element.xpath("string(.//p:cNvPr/@descr)") or shape.name,
                    caption=_near(slide, shape, below=True), fields={"slide": number, "name": shape.name},
                )
        notes = ""
        if slide.has_notes_slide and slide.notes_slide.notes_text_frame is not None:
            notes = " ".join(slide.notes_slide.notes_text_frame.text.split())
        builder.add_section(
            f"slide-{number}", [clip(title, 300)] if title else [],
            "\n".join([*texts, *([notes] if notes else [])]),
            extra={"slide": number, "slide_title": title or None, "has_notes": bool(notes)},
        )
    builder.info["n_tables"] = tables
    builder.info["n_figures"] = figures


def _leaves(shapes: Any) -> Iterator[Any]:
    for shape in shapes:
        if getattr(shape, "shape_type", None) == 6:  # a group: its members are what is on the slide
            yield from _leaves(shape.shapes)
        else:
            yield shape


def _near(slide: Any, shape: Any, *, below: bool) -> str | None:
    """A caption-like line set right under (or right above) a shape."""
    best: tuple[int, str] | None = None
    for other in _leaves(slide.shapes):
        if other is shape or not getattr(other, "has_text_frame", False) or getattr(other, "has_table", False):
            continue
        text = " ".join(other.text_frame.text.split())
        if not 0 < len(text) <= 200 or not _CAPTION.match(text):
            continue
        gap = other.top - (shape.top + shape.height) if below else shape.top - (other.top + other.height)
        overlap = min(shape.left + shape.width, other.left + other.width) - max(shape.left, other.left)
        if 0 <= gap <= CAPTION_REACH and overlap > 0 and (best is None or gap < best[0]):
            best = (gap, text)
    return best[1] if best else None


# ------------------------------------------------------------------------ Excel
def read_xlsx(path: Path, builder: DocumentBuilder) -> None:
    openpyxl = library("openpyxl")
    assert openpyxl is not None
    _macro_note(builder, path)
    workbook = openpyxl.load_workbook(str(path), read_only=True, data_only=True, keep_links=False)
    _properties(builder, workbook.properties, ("title", "subject", "keywords", "category"))
    builder.info["sheets"] = list(workbook.sheetnames)
    builder.info["n_sheets"] = len(workbook.sheetnames)
    try:
        for name in workbook.sheetnames:
            sheet = workbook[name]
            rows = [list(row[:SHEET_COLS_SHOWN])
                    for row in islice(sheet.iter_rows(values_only=True), SHEET_ROWS_SHOWN)]
            while rows and not any(cell is not None and str(cell).strip() for cell in rows[-1]):
                rows.pop()
            if not rows:
                continue
            builder.add_table(f"sheet:{name}", rows, fields={
                "sheet": name, "sheet_state": sheet.sheet_state, "rows_shown": len(rows),
                "rows_cut": bool(sheet.max_row and sheet.max_row > len(rows)),
            })
    finally:
        workbook.close()


# ----------------------------------------------------------------- connectors
class DocxConnector:
    id = "docx"
    version = "2"
    extensions = ("docx",)
    optional = ("docx",)  # the docs extra

    def accepts(self, path: Path) -> bool:
        return library("docx") is not None

    def extract(self, ctx: ExtractContext) -> Iterable[AssetDraft]:
        builder = DocumentBuilder(ctx.file, fmt="docx")
        try:
            read_docx(ctx.file.path, builder, ctx)
        except Exception as exc:
            raise ValueError(f"Word document could not be read: {type(exc).__name__}: {str(exc)[:160]}") from exc
        return builder.drafts(ctx, level=Level.DOCUMENT, method="deterministic", tags=["text"])


class PptxConnector:
    id = "pptx"
    version = "2"
    extensions = ("pptx",)
    optional = ("pptx",)

    def accepts(self, path: Path) -> bool:
        return library("pptx") is not None

    def extract(self, ctx: ExtractContext) -> Iterable[AssetDraft]:
        builder = DocumentBuilder(ctx.file, fmt="pptx")
        try:
            read_pptx(ctx.file.path, builder, ctx)
        except Exception as exc:
            raise ValueError(f"PowerPoint deck could not be read: {type(exc).__name__}: {str(exc)[:160]}") from exc
        return builder.drafts(ctx, level=Level.DOCUMENT, method="deterministic", tags=["slides"])


class XlsxConnector:
    id = "xlsx"
    version = "2"
    extensions = ("xlsx",)
    optional = ("openpyxl",)

    def accepts(self, path: Path) -> bool:
        return library("openpyxl") is not None

    def extract(self, ctx: ExtractContext) -> Iterable[AssetDraft]:
        builder = DocumentBuilder(ctx.file, fmt="xlsx")
        try:
            read_xlsx(ctx.file.path, builder)
        except Exception as exc:
            raise ValueError(f"Excel workbook could not be read: {type(exc).__name__}: {str(exc)[:160]}") from exc
        if not builder.tables:
            builder.note("no sheet holds a value")
        # A sheet is read for what it holds, not for how it reads: tables are the next milestone's.
        return builder.drafts(ctx, level=Level.PARSED, method="deterministic", tags=["workbook"])


class LegacyOfficeConnector:
    """DOC, PPT, XLS, RTF and the OpenDocument formats, read through LibreOffice."""

    id = "office_legacy"
    version = "1"
    extensions = tuple(_CONVERTS)
    # LibreOffice is a program, not a library: where it is comes from the ingest settings, and
    # setting that has the files read again.
    settings = ("office_converter",)

    def extract(self, ctx: ExtractContext) -> Iterable[AssetDraft]:
        target = _CONVERTS[ctx.file.ext]
        program = converter(ctx.settings)
        if program is None:
            # Waiting at the catalog, with the reason where the coverage report shows it.
            draft = catalog_draft(ctx.file)
            draft.fields["note"] = ("no converter for old Office formats: install LibreOffice, or set "
                                    "office_converter in the ingest settings")
            yield draft
            return
        try:
            converted = convert(ctx.file.path, ctx.work_dir, target, program)
        except (OSError, RuntimeError) as exc:
            raise ValueError(f"{ctx.file.ext} file could not be converted: {exc}") from exc
        builder = DocumentBuilder(ctx.file, fmt=ctx.file.ext)
        if target == "docx":
            read_docx(converted, builder, ctx)
        elif target == "pptx":
            read_pptx(converted, builder, ctx)
        else:
            read_xlsx(converted, builder)
        drafts = list(builder.drafts(ctx, level=Level.DOCUMENT, method="tool", tags=["legacy"]))
        for draft in drafts:
            draft.tags = ["converted", *draft.tags]
            draft.evidence = {**draft.evidence, "converted_from": ctx.file.ext, "converted_with": "LibreOffice"}
        yield from drafts
