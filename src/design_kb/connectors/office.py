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
import signal
import subprocess
import threading
import zipfile
from collections.abc import Callable, Iterable, Iterator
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
# Shared across docx, pptx, and xlsx because python-docx/python-pptx/openpyxl share lxml state.
_OFFICE_XML_LOCK = threading.Lock()
_PPTX_LOCK = _OFFICE_XML_LOCK
_SOFFICE_LOCK = threading.Lock()
_MAX_DEGRADED_SAMPLES = 20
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
    ext = source.suffix.lstrip(".").lower()
    raw_stem = source.stem
    stem = (
        raw_stem
        if (raw_stem and raw_stem.isascii() and not any(ch in raw_stem for ch in " #%?&"))
        else "doc"
    )
    copy = inbox / f"{stem}.{ext}" if ext else inbox / stem
    shutil.copy2(source, copy)
    command = [
        program, f"-env:UserInstallation={profile.resolve().as_uri()}", "--headless", "--norestore",
        "--nolockcheck", "--nodefault", "--convert-to", target, "--outdir", str(outbox), str(copy),
    ]
    kwargs: dict[str, Any] = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "cwd": work}
    if os.name != "nt":
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(command, **kwargs)
    try:
        stdout_b, stderr_b = proc.communicate(timeout=CONVERT_TIMEOUT_S)
    except subprocess.TimeoutExpired as exc:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
        else:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                proc.kill()
        proc.communicate()
        raise RuntimeError(f"the converter did not finish in {CONVERT_TIMEOUT_S} s") from exc
    result = outbox / f"{stem}.{target}"
    if not result.is_file():
        tail = (stderr_b or stdout_b or b"").decode("utf-8", "replace").strip()[-200:]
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
    flow = _Flow(builder)
    saved = 0
    paragraph_number = 0
    degraded_count = 0
    degraded_items: list[dict[str, Any]] = []
    pending_pictures: list[tuple[int, int, bytes, str]] = []

    def _record_degraded(stage: str, index: int, exc: Exception) -> None:
        nonlocal degraded_count
        degraded_count += 1
        if len(degraded_items) < _MAX_DEGRADED_SAMPLES:
            degraded_items.append({
                "index": index,
                "stage": stage,
                "error": f"{type(exc).__name__}: {str(exc)[:120]}",
            })

    with _OFFICE_XML_LOCK:
        document = docx.Document(str(path))
        try:
            properties = document.core_properties
            _properties(builder, properties, ("title", "subject", "keywords", "category"))
            if properties.author:
                builder.info["author"] = " ".join(properties.author.split())[:200]
            for name in ("created", "modified"):
                value = getattr(properties, name, None)
                if value is not None:
                    builder.info[name] = value.isoformat(timespec="seconds")[:19]
        except Exception as exc:
            _record_degraded("core_properties", 0, exc)
        body = [child for child in document.element.body.iterchildren()
                if child.tag.rsplit("}", 1)[-1] in ("p", "tbl")]

        for index, element in enumerate(body):
            tag = element.tag.rsplit("}", 1)[-1]
            if tag == "tbl":
                flow.flush()
                try:
                    rows = [[cell.text for cell in row.cells] for row in docx.table.Table(element, document).rows]
                    flow.tables += 1
                    builder.add_table(
                        f"t{flow.tables}",
                        rows,
                        caption=_caption_after(body, index, docx, document),
                        fields={"paragraph": paragraph_number},
                        heading_path=[title for _level, title in flow.stack],
                    )
                except Exception as exc:
                    _record_degraded("table", index, exc)
                continue
            paragraph_number += 1
            try:
                paragraph = docx.text.paragraph.Paragraph(element, document)
                text = " ".join(paragraph.text.split())
                try:
                    boxes = " ".join(" ".join(part.split()) for part in element.xpath(".//w:txbxContent//w:t/text()"))
                    if boxes:
                        text = f"{text} {boxes}".strip()
                except Exception as exc:
                    _record_degraded("textbox", paragraph_number, exc)
                try:
                    style = paragraph.style.name if paragraph.style is not None else ""
                except Exception:
                    style = ""
                try:
                    blips = element.xpath(".//a:blip/@r:embed")
                except Exception as exc:
                    _record_degraded("picture_xpath", paragraph_number, exc)
                    blips = []
                for blip in blips:
                    if flow.figures >= MAX_SAVED_PICTURES:
                        break
                    flow.flush()
                    flow.figures += 1
                    fig_idx = len(builder.figures)
                    alt = None
                    try:
                        alt = (element.xpath(".//wp:docPr/@descr") or [None])[0]
                    except Exception:
                        alt = None
                    builder.add_figure(
                        f"f{flow.figures}",
                        alt=alt,
                        caption=_caption_after(body, index, docx, document),
                        fields={"paragraph": paragraph_number, "image": None},
                        heading_path=[title for _level, title in flow.stack],
                    )
                    try:
                        part = document.part.related_parts[blip]
                        blob = part.blob
                        if blob and len(blob) <= MAX_PICTURE_MB << 20:
                            suffix = Path(str(part.partname)).suffix.lower()
                            pending_pictures.append((fig_idx, flow.figures, blob, suffix if suffix[:1] == "." else ".png"))
                    except Exception as exc:
                        _record_degraded("picture_blob", paragraph_number, exc)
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
            except Exception as exc:
                _record_degraded("paragraph", paragraph_number, exc)
        flow.flush()

    for fig_idx, fig_num, blob, suffix in pending_pictures:
        try:
            kept = ctx.save_derived(f"figures/f{fig_num}{suffix}", blob)
            if kept is not None and fig_idx < len(builder.figures):
                builder.figures[fig_idx].extra["image"] = kept
                saved += 1
        except Exception as exc:
            _record_degraded("picture_save", fig_num, exc)

    builder.info["n_paragraphs"] = paragraph_number
    builder.info["pictures_saved"] = saved
    if degraded_count:
        builder.info["degraded_parts"] = {"count": degraded_count, "items": degraded_items}
        builder.note(f"{degraded_count} part(s) skipped due to read errors")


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
        try:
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
        except Exception:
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
def _extract_pptx_picture(shape: Any) -> tuple[bytes, str] | None:
    """Read an embedded slide picture's bytes and safe extension within the size cap."""
    image = shape.image
    blob = image.blob
    if not blob or len(blob) > MAX_PICTURE_MB << 20:
        return None
    ext = str(getattr(image, "ext", "") or "png").lstrip(".").lower()
    if not ext.isalnum() or len(ext) > 6:
        ext = "png"
    return blob, ext


def _save_pptx_picture(ctx: ExtractContext, shape: Any, slide_number: int, fig_number: int) -> str | None:
    """Save an embedded slide picture to ``derived/figures/`` within the size cap."""
    try:
        extracted = _extract_pptx_picture(shape)
        if extracted is None:
            return None
        blob, ext = extracted
        return ctx.save_derived(f"figures/slide-{slide_number}-f{fig_number}.{ext}", blob)
    except Exception:
        return None


def read_pptx(path: Path, builder: DocumentBuilder, ctx: ExtractContext) -> None:
    pptx = library("pptx")
    assert pptx is not None
    _macro_note(builder, path)
    tables = figures = saved = 0
    degraded_count = 0
    degraded_items: list[dict[str, Any]] = []
    pending_pictures: list[tuple[int, int, int, bytes, str]] = []

    def _record_degraded(slide_number: int, stage: str, exc: Exception) -> None:
        nonlocal degraded_count
        degraded_count += 1
        if len(degraded_items) < _MAX_DEGRADED_SAMPLES:
            degraded_items.append({
                "slide": slide_number,
                "stage": stage,
                "error": f"{type(exc).__name__}: {str(exc)[:120]}",
            })

    with _PPTX_LOCK:
        deck = pptx.Presentation(str(path))
        try:
            _properties(builder, deck.core_properties, ("title", "subject", "keywords", "category"))
        except Exception as exc:
            _record_degraded(0, "core_properties", exc)
        slides = list(deck.slides)
        builder.info["n_slides"] = len(slides)
        for number, slide in enumerate(slides, start=1):
            try:
                title = ""
                try:
                    title_shape = slide.shapes.title
                    if title_shape is not None:
                        title = title_shape.text.strip()
                except Exception as exc:
                    _record_degraded(number, "slide_title", exc)
                heading_path = [clip(title, 300)] if title else []
                texts: list[str] = []

                def _on_leaf_error(stage: str, exc: Exception, _n: int = number) -> None:
                    _record_degraded(_n, stage, exc)

                for shape in _leaves(slide.shapes, on_error=_on_leaf_error):
                    try:
                        if getattr(shape, "has_text_frame", False):
                            raw_text = shape.text_frame.text
                            if raw_text and raw_text.strip():
                                texts.append(" ".join(raw_text.split()))
                    except Exception as exc:
                        _record_degraded(number, "text_frame", exc)
                    try:
                        if getattr(shape, "has_table", False):
                            rows = [[cell.text for cell in row.cells] for row in shape.table.rows]
                            tables += 1
                            caption = _near(slide, shape, below=False)
                            builder.add_table(
                                f"slide-{number}:t{tables}",
                                rows,
                                caption=caption,
                                fields={"slide": number},
                                heading_path=heading_path,
                            )
                    except Exception as exc:
                        _record_degraded(number, "table", exc)
                    try:
                        element = shape._element
                        tag = element.tag.rsplit("}", 1)[-1]
                    except Exception as exc:
                        _record_degraded(number, "shape_element", exc)
                        continue
                    if tag == "pic":
                        try:
                            figures += 1
                            shape_name = ""
                            try:
                                shape_name = str(shape.name or "")
                            except Exception as exc:
                                _record_degraded(number, "picture_name", exc)
                            alt = shape_name
                            try:
                                alt = element.xpath("string(.//p:cNvPr/@descr)") or shape_name
                            except Exception as exc:
                                _record_degraded(number, "picture_alt", exc)
                            caption = _near(slide, shape, below=True)
                            fig_idx = len(builder.figures)
                            builder.add_figure(
                                f"slide-{number}:f{figures}",
                                alt=alt,
                                caption=caption,
                                fields={"slide": number, "name": shape_name, "image": None},
                                heading_path=heading_path,
                            )
                            if len(pending_pictures) < MAX_SAVED_PICTURES and fig_idx < len(builder.figures):
                                try:
                                    extracted = _extract_pptx_picture(shape)
                                    if extracted is not None:
                                        pending_pictures.append((fig_idx, number, figures, extracted[0], extracted[1]))
                                except Exception as exc:
                                    _record_degraded(number, "picture_image", exc)
                        except Exception as exc:
                            _record_degraded(number, "picture", exc)
                notes = ""
                try:
                    if slide.has_notes_slide and slide.notes_slide.notes_text_frame is not None:
                        notes = " ".join(slide.notes_slide.notes_text_frame.text.split())
                except Exception as exc:
                    _record_degraded(number, "notes", exc)
                builder.add_section(
                    f"slide-{number}",
                    heading_path,
                    "\n".join([*texts, *([notes] if notes else [])]),
                    extra={"slide": number, "slide_title": title or None, "has_notes": bool(notes)},
                )
            except Exception as exc:
                _record_degraded(number, "slide", exc)

    for fig_idx, slide_number, fig_number, blob, ext in pending_pictures:
        try:
            kept = ctx.save_derived(f"figures/slide-{slide_number}-f{fig_number}.{ext}", blob)
            if kept is not None:
                builder.figures[fig_idx].extra["image"] = kept
                saved += 1
        except Exception as exc:
            _record_degraded(slide_number, "picture_save", exc)

    builder.info["n_tables"] = tables
    builder.info["n_figures"] = figures
    builder.info["pictures_saved"] = saved
    if degraded_count:
        builder.info["degraded_shapes"] = {"count": degraded_count, "items": degraded_items}
        builder.note(f"{degraded_count} shape(s)/slide part(s) skipped due to read errors")


def _iter_shapes_safe(
    shapes: Any,
    on_error: Callable[[str, Exception], None] | None,
) -> Iterator[Any]:
    """Yield shapes one-by-one so a single failing ``_shape_factory`` never drops siblings."""
    if hasattr(shapes, "_iter_member_elms") and hasattr(shapes, "_shape_factory"):
        try:
            elms = shapes._iter_member_elms()
        except Exception as exc:
            if on_error is not None:
                on_error("shapes_iter", exc)
            return
        while True:
            try:
                elm = next(elms)
            except StopIteration:
                return
            except Exception as exc:
                if on_error is not None:
                    on_error("shapes_next", exc)
                return
            try:
                shape = shapes._shape_factory(elm)
            except Exception as exc:
                if on_error is not None:
                    on_error("shape_factory", exc)
                continue
            yield shape
    try:
        iterator = iter(shapes)
    except Exception as exc:
        if on_error is not None:
            on_error("shapes_iter", exc)
        return
    while True:
        try:
            shape = next(iterator)
        except StopIteration:
            return
        except Exception as exc:
            if on_error is not None:
                on_error("shapes_next", exc)
            return
        yield shape


def _leaves(
    shapes: Any,
    *,
    on_error: Callable[[str, Exception], None] | None = None,
) -> Iterator[Any]:
    for shape in _iter_shapes_safe(shapes, on_error):
        is_group = False
        try:
            is_group = getattr(shape, "shape_type", None) == 6  # a group: its members are what is on the slide
        except Exception as exc:
            if on_error is not None:
                on_error("shape_type", exc)
        if is_group:
            try:
                children = shape.shapes
            except Exception as exc:
                if on_error is not None:
                    on_error("group_shapes", exc)
                yield shape
                continue
            yield from _leaves(children, on_error=on_error)
        else:
            yield shape


def _near(slide: Any, shape: Any, *, below: bool) -> str | None:
    """A caption-like line set right under (or right above) a shape."""
    try:
        s_top = shape.top
        s_height = shape.height
        s_left = shape.left
        s_width = shape.width
        if None in (s_top, s_height, s_left, s_width):
            return None
        slide_shapes = slide.shapes
    except Exception:
        return None
    best: tuple[int, str] | None = None
    for other in _leaves(slide_shapes):
        try:
            if other is shape or not getattr(other, "has_text_frame", False) or getattr(other, "has_table", False):
                continue
            text = " ".join(other.text_frame.text.split())
            if not 0 < len(text) <= 200 or not _CAPTION.match(text):
                continue
            o_top = other.top
            o_height = other.height
            o_left = other.left
            o_width = other.width
            if None in (o_top, o_height, o_left, o_width):
                continue
            gap = o_top - (s_top + s_height) if below else s_top - (o_top + o_height)
            overlap = min(s_left + s_width, o_left + o_width) - max(s_left, o_left)
            if 0 <= gap <= CAPTION_REACH and overlap > 0 and (best is None or gap < best[0]):
                best = (gap, text)
        except Exception:
            continue
    return best[1] if best else None


# ------------------------------------------------------------------------ Excel
_RF_FREQ_COL = re.compile(r"\b(?:freq|frequency|f_?ghz|f_?mhz|f_?hz)\b", re.IGNORECASE)
_RF_PARAM_COL = re.compile(
    r"\b(?:s[1-9][1-9]|gain|nf|noise\s*figure|vswr|il|rl|p1db|oip3|pae|return\s*loss|insertion\s*loss)\b",
    re.IGNORECASE,
)


def _rf_sheet_summary(rows: list[list[Any]]) -> dict[str, Any] | None:
    """Detect an RF parameter table header and summarize its matched columns."""
    if len(rows) < 2:
        return None
    header = [str(cell).strip() if cell is not None else "" for cell in rows[0]]
    freq_cols = [h for h in header if h and _RF_FREQ_COL.search(h)]
    rf_cols = [h for h in header if h and _RF_PARAM_COL.search(h)]
    if not (freq_cols and rf_cols):
        return None
    return {"frequency_columns": freq_cols[:8], "rf_columns": rf_cols[:24]}


def read_xlsx(path: Path, builder: DocumentBuilder) -> None:
    openpyxl = library("openpyxl")
    assert openpyxl is not None
    _macro_note(builder, path)
    rf_sheets: list[str] = []
    degraded_count = 0
    degraded_items: list[dict[str, Any]] = []
    with _OFFICE_XML_LOCK:
        workbook = openpyxl.load_workbook(str(path), read_only=True, data_only=True, keep_links=False)
        try:
            try:
                _properties(builder, workbook.properties, ("title", "subject", "keywords", "category"))
            except Exception as exc:
                degraded_count += 1
                degraded_items.append({"sheet": "", "stage": "properties", "error": f"{type(exc).__name__}: {str(exc)[:120]}"})
            sheet_names = list(workbook.sheetnames)
            builder.info["sheets"] = sheet_names
            builder.info["n_sheets"] = len(sheet_names)
            for name in sheet_names:
                try:
                    sheet = workbook[name]
                    rows = [list(row[:SHEET_COLS_SHOWN])
                            for row in islice(sheet.iter_rows(values_only=True), SHEET_ROWS_SHOWN)]
                    while rows and not any(cell is not None and str(cell).strip() for cell in rows[-1]):
                        rows.pop()
                    if not rows:
                        continue
                    extra: dict[str, Any] = {
                        "sheet": name, "sheet_state": sheet.sheet_state, "rows_shown": len(rows),
                        "rows_cut": bool(sheet.max_row and sheet.max_row > len(rows)),
                    }
                    rf_sum = _rf_sheet_summary(rows)
                    if rf_sum is not None:
                        extra["rf_summary"] = rf_sum
                        rf_sheets.append(name)
                    builder.add_table(f"sheet:{name}", rows, fields=extra, heading_path=[name])
                except Exception as exc:
                    degraded_count += 1
                    if len(degraded_items) < _MAX_DEGRADED_SAMPLES:
                        degraded_items.append({
                            "sheet": str(name)[:80],
                            "stage": "sheet",
                            "error": f"{type(exc).__name__}: {str(exc)[:120]}",
                        })
        finally:
            workbook.close()
    if rf_sheets:
        builder.info["rf_sheets"] = rf_sheets
    if degraded_count:
        builder.info["degraded_sheets"] = {"count": degraded_count, "items": degraded_items}
        builder.note(f"{degraded_count} sheet(s) skipped due to read errors")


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
    version = "3"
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
    version = "3"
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
    version = "2"
    extensions = tuple(_CONVERTS)
    optional = ("docx", "pptx", "openpyxl")
    # LibreOffice is a program, not a library: where it is comes from the ingest settings, and
    # setting that has the files read again.
    settings = ("office_converter",)

    def extract(self, ctx: ExtractContext) -> Iterable[AssetDraft]:
        target = _CONVERTS[ctx.file.ext]
        needed_lib = "openpyxl" if target == "xlsx" else target
        if library(needed_lib) is None:
            draft = catalog_draft(ctx.file)
            draft.fields["note"] = (
                f"missing optional reader {needed_lib!r} for converted {target} output: "
                'install docs extra (pip install -e ".[docs]")'
            )
            yield draft
            return
        program = converter(ctx.settings)
        if program is None:
            # Waiting at the catalog, with the reason where the coverage report shows it.
            draft = catalog_draft(ctx.file)
            draft.fields["note"] = ("no converter for old Office formats: install LibreOffice, or set "
                                    "office_converter in the ingest settings")
            yield draft
            return
        try:
            with _SOFFICE_LOCK:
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
