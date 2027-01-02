"""Pictures: raster images and SVG.

A raster image is read for what the file states: its size, its format, how
many frames it has, the camera settings kept in its metadata. Where the
picture was taken, and who took it, are not ours to index: those tags are
dropped and the fact is recorded.

What is written in the picture is read by the OCR engine when the ``ocr``
extra is installed. The text comes back as it was read, with the engine's
confidence for each line. Without the engine the picture is registered by its
properties alone.

An SVG is XML: its size, its title and description, the text set in it, its
layers and what it is made of are read straight from the markup. Many a
schematic and many a plot is an SVG whose labels are the useful part.
"""

from __future__ import annotations

import re
import threading
import warnings
import xml.etree.ElementTree as ElementTree
from collections import Counter
from collections.abc import Iterable
from importlib import import_module
from typing import Any

from .. import ocr
from ..contracts import AssetDraft, ExtractContext, Level
from .catalog import catalog_draft, catalog_fields

MAX_SVG_MB = 16
MAX_IMAGE_PIXELS = 80_000_000  # hard header guard matching ocr.MAX_SOURCE_PIXELS
_PIL_OPEN_LOCK = threading.Lock()
MIN_OCR_PIXELS = 64 * 64
MAX_OCR_LINES_KEPT = 400
# Metadata tags that describe the picture or the shot, not the person behind the camera.
_KEPT_TAGS = {
    271: "camera_make", 272: "camera_model", 274: "orientation", 305: "software", 306: "date_time",
    36867: "date_time_original", 37386: "focal_length_mm", 33434: "exposure_time_s", 33437: "f_number",
    34855: "iso", 37385: "exposure_bias_ev", 37383: "metering_mode", 37384: "light_source",
    41989: "focal_length_35mm_mm", 42036: "lens_model",
}
# Tags that say where the photographer stood or who they are: noted, then dropped.
_PRIVATE_TAGS = {
    34853: "GPS", 315: "artist", 33432: "copyright", 0xA430: "camera_owner_name", 0xA431: "body_serial",
    0xA432: "lens_serial", 0xA420: "image_unique_id", 0x9286: "user_comment", 0x9C9B: "xp_title",
    0x9C9C: "xp_comment", 0x9C9D: "xp_author", 0x9C9E: "xp_keywords", 0x9C9F: "xp_subject",
}
_EXIF_IFD, _GPS_IFD = 0x8769, 0x8825
_UNIT = re.compile(r"^\s*([-+]?\d*\.?\d+(?:[eE][-+]?\d+)?)\s*([a-z%]*)\s*$", re.IGNORECASE)
_INKSCAPE_LABEL = "{http://www.inkscape.org/namespaces/inkscape}label"
_HREF = ("{http://www.w3.org/1999/xlink}href", "href")
_SHAPES = ("path", "rect", "circle", "ellipse", "line", "polyline", "polygon", "text", "tspan", "image", "use",
           "g", "defs", "style", "script", "foreignObject", "filter", "linearGradient", "radialGradient", "clipPath",
           "mask", "pattern", "marker", "symbol")
_RF_PLOT_LABEL_RE = re.compile(
    r"\b(?:GHz|MHz|dBm?|dBi|S[1-9][1-9]|S\s*[\[\(]\s*\d+\s*,\s*\d+\s*[\]\)]|VSWR|Gain|Phase|Smith)\b",
    re.IGNORECASE,
)
_PLOT_TICK_RE = re.compile(r"^[-+]?(?:\d+\.?\d*|\.\d+)$")


def _extract_rf_plot_hints(svg_text: str) -> dict[str, Any] | None:
    """Detect scientific/RF plot SVGs and extract lightweight deterministic hints.

    Returns ``None`` when no RF plot axis/label cue is present. Any extracted
    numbers are stated text tick labels, never solver outputs.
    """
    if not svg_text or re.search(r"<!ENTITY", svg_text, re.IGNORECASE):
        return None
    try:
        root = ElementTree.fromstring(svg_text)
    except ElementTree.ParseError:
        return None

    n_polylines = 0
    n_paths = 0
    text_pieces: list[str] = []
    for elem in root.iter():
        tag = elem.tag.rsplit("}", 1)[-1] if isinstance(elem.tag, str) else ""
        if tag == "polyline":
            n_polylines += 1
        elif tag == "path":
            n_paths += 1
        elif tag in ("text", "tspan", "title", "desc"):
            txt = " ".join((elem.text or "").split())
            if txt:
                text_pieces.append(txt)

    if not text_pieces:
        return None

    labels: list[str] = []
    seen_labels: set[str] = set()
    ticks: list[float] = []
    for piece in text_pieces:
        for match in _RF_PLOT_LABEL_RE.findall(piece):
            norm = re.sub(r"\s+", "", match)
            key = norm.lower()
            if key not in seen_labels:
                seen_labels.add(key)
                labels.append(norm)
        if _PLOT_TICK_RE.match(piece):
            try:
                val = float(piece)
            except ValueError:
                continue
            if len(ticks) < 500:
                ticks.append(val)

    if not labels:
        return None

    hints: dict[str, Any] = {
        "derived": True,
        "not_a_solver_result": True,
        "n_polylines": n_polylines,
        "n_paths": n_paths,
        "n_traces": n_polylines + n_paths,
        "labels": labels[:40],
    }
    if len(ticks) >= 2:
        hints["tick_min"] = min(ticks)
        hints["tick_max"] = max(ticks)
        hints["n_ticks"] = len(ticks)
    return hints


def library(name: str):
    try:
        return import_module(name)
    except ImportError:
        return None


def length_of(value: Any) -> list | None:
    """A length as written in an SVG ("12mm", "100%") as ``[number, unit]``; None when it is not one."""
    match = _UNIT.match(str(value or ""))
    if not match:
        return None
    return [float(match.group(1)), match.group(2).lower() or "px"]


class ImageConnector:
    id = "image"
    version = "3"
    extensions = ("png", "jpg", "jpeg", "tif", "tiff", "bmp", "gif", "webp", "jp2", "j2k")
    optional = ("PIL", "rapidocr_onnxruntime")  # the docs and ocr extras
    settings = ("ocr", "ocr_max_pixels")

    def accepts(self, path) -> bool:
        return library("PIL") is not None

    def extract(self, ctx: ExtractContext) -> Iterable[AssetDraft]:
        try:
            from PIL import Image
        except ImportError:
            draft = catalog_draft(ctx.file)
            draft.fields["note"] = 'Pillow is not installed (pip install -e ".[docs]"); image registered only'
            yield draft
            return

        rec = ctx.file
        exceeds_cap = False
        width: int | None = None
        height: int | None = None
        try:
            with warnings.catch_warnings(), _PIL_OPEN_LOCK:
                warnings.simplefilter("ignore", Image.DecompressionBombWarning)
                with Image.open(rec.path) as picture:
                    width, height = picture.size
                    fields: dict[str, Any] = {
                        **catalog_fields(rec), "width": width, "height": height, "mode": picture.mode,
                        "format": picture.format, "megapixels": round(width * height / 1e6, 3),
                    }
                    frames = getattr(picture, "n_frames", 1)
                    if frames and frames > 1:
                        fields["frames"] = frames
                    if width * height > MAX_IMAGE_PIXELS:
                        exceeds_cap = True
                    else:
                        if picture.info.get("dpi"):
                            fields["dpi"] = [round(float(value), 1) for value in picture.info["dpi"][:2]]
                        fields.update(metadata_of(picture))
        except Exception as exc:
            raise ValueError(f"image could not be read: {type(exc).__name__}: {str(exc)[:160]}") from exc

        text = " ".join([rec.name, *rec.siblings])
        level, method = Level.PARSED, "deterministic"
        if exceeds_cap:
            fields["ocr"] = {"status": "skipped", "reason": "image exceeds 80 MP safety cap"}
        elif not ctx.settings.get("ocr", True):
            fields["ocr"] = {"status": "off"}
        elif width is not None and height is not None and width * height < MIN_OCR_PIXELS:
            fields["ocr"] = {"status": "skipped", "reason": "smaller than 64 x 64 pixels"}
        elif not ocr.available():
            fields["ocr"] = {"status": "unavailable", "reason": ocr.unavailable_reason()[:160]}
        else:
            result = ocr.recognize(rec.path, max_pixels=int(ctx.settings.get("ocr_max_pixels", 20_000_000)))
            fields["ocr"] = {
                "status": "read", "lines": len(result.lines), "unsure_lines": result.unsure,
                "seconds": result.seconds,
                "mean_confidence": (round(sum(line.confidence for line in result.lines) / len(result.lines), 4)
                                    if result.lines else None),
            }
            fields["ocr_text"] = [line.text for line in result.lines[:MAX_OCR_LINES_KEPT]]
            if result.lines:
                text = "\n".join([text, *(line.text for line in result.lines)])
                level, method = Level.DOCUMENT, "ocr"
        title = f"{rec.name} ({width} x {height})" if (width is not None and height is not None) else rec.name
        evidence: dict[str, Any] = {}
        if width is not None and height is not None:
            evidence = {"width": width, "height": height}
        elif exceeds_cap:
            evidence = {"skipped_reason": "image exceeds 80 MP safety cap"}
        yield AssetDraft(
            kind="image", title=title, locator="root", text=text, fields=fields,
            tags=["image", rec.ext, *(["ocr"] if method == "ocr" else [])], level=level, method=method,
            evidence=evidence,
        )


def metadata_of(picture: Any) -> dict[str, Any]:
    """The tags that describe the picture and the shot. The private ones are counted and dropped."""
    out: dict[str, Any] = {}
    try:
        exif = picture.getexif()
    except Exception:
        return out
    sources: list[dict] = [dict(exif)]
    for ifd in (_EXIF_IFD, _GPS_IFD):
        try:
            sub = dict(exif.get_ifd(ifd))
        except Exception:
            sub = {}
        if sub:
            sources.append(sub)
    dropped = {name for source in sources for tag, name in _PRIVATE_TAGS.items() if tag in source}
    for source in sources:
        for tag, value in source.items():
            name = _KEPT_TAGS.get(tag)
            if name and name not in out and not isinstance(value, bytes):
                shown = _scalar(value)
                if shown not in (None, "", []):
                    out[name] = shown
    if dropped:
        out["tags_dropped"] = sorted(dropped)
    return out


def _scalar(value: Any) -> Any:
    if isinstance(value, str):
        return value[:200]
    if isinstance(value, (int, float)) or value is None:
        return value
    try:
        numbers = [float(item) for item in value]
    except (TypeError, ValueError):
        return str(value)[:200]
    if len(numbers) == 2 and numbers[1]:
        return numbers[0] / numbers[1]  # an IFD rational: exposure time, f-number
    return numbers


class SvgConnector:
    id = "svg"
    version = "3"
    extensions = ("svg",)

    def extract(self, ctx: ExtractContext) -> Iterable[AssetDraft]:
        rec = ctx.file
        if rec.size > MAX_SVG_MB << 20:
            draft = catalog_draft(rec)
            draft.fields["note"] = "larger than 16 MB: registered, not parsed"
            yield draft
            return
        data = ctx.read_bytes()
        if re.search(br"<!ENTITY", data, re.IGNORECASE):
            # Entities can make a small file expand without end. A drawing has no need of them.
            draft = catalog_draft(rec)
            draft.fields["note"] = "declares XML entities: registered, not parsed"
            yield draft
            return
        try:
            root = ElementTree.fromstring(data)
        except ElementTree.ParseError as exc:
            raise ValueError(f"SVG could not be parsed: {str(exc)[:160]}") from exc

        fields: dict[str, Any] = {**catalog_fields(rec)}
        for name in ("width", "height"):
            if length_of(root.get(name)):
                fields[name] = length_of(root.get(name))
        for source, target in (("viewBox", "view_box"), ("version", "svg_version")):
            if root.get(source):
                fields[target] = root.get(source).strip()[:120]
        counts: Counter[str] = Counter()
        texts: list[str] = []
        seen_texts: set[str] = set()
        ids: list[str] = []
        layers: list[str] = []
        links: set[str] = set()
        embedded = 0
        # The drawing's own title and description are reported apart; a text that says the same thing
        # inside the drawing is still a label.
        own = {piece for piece in (_own_text(root, "title"), _own_text(root, "desc"),
                                  _own_text(root, "description")) if piece}
        for element in root.iter():
            name = element.tag.rsplit("}", 1)[-1] if isinstance(element.tag, str) else ""
            if name in _SHAPES:
                counts[name] += 1
            if name in ("text", "tspan", "title") and element.text and piece_of(element) not in own:
                # A title inside the drawing names a part of it: a pin, a block. That is a label.
                piece = " ".join(element.text.split())
                if piece and piece not in seen_texts:
                    seen_texts.add(piece)
                    texts.append(piece)
            if element.get("id"):
                ids.append(element.get("id")[:120])
            if name == "g" and element.get(_INKSCAPE_LABEL):
                layers.append(element.get(_INKSCAPE_LABEL)[:120])
            for attribute in _HREF:
                reference = element.get(attribute)
                if reference:
                    if reference.startswith("data:"):
                        embedded += len(reference)
                    else:
                        links.add(reference[:300])
        if counts:
            fields["elements"] = dict(counts.most_common())
        for name, values, limit in (("texts", texts, 800), ("ids", ids, 800), ("layers", layers, 200),
                                    ("references", sorted(links), 200)):
            if values:
                fields[name] = values[:limit]
        if embedded:
            fields["embedded_data_chars"] = embedded
        title = _own_text(root, "title")
        description = _own_text(root, "desc") or _own_text(root, "description")
        if title:
            fields["title"] = title[:300]
        if description:
            fields["description"] = description[:500]
        plot_hints = _extract_rf_plot_hints(data.decode("utf-8", errors="replace"))
        if plot_hints is not None:
            fields["derived"] = {"plot_hints": plot_hints}
        shown = ""
        if isinstance(fields.get("width"), list) and isinstance(fields.get("height"), list):
            shown = f" ({fields['width'][0]:g} x {fields['height'][0]:g} {fields['height'][1]})"
        yield AssetDraft(
            kind="vector", title=rec.name + shown, locator="root",
            text="\n".join([rec.name, *([title] if title else []), *([description] if description else []),
                            *layers, *texts, *rec.siblings]),
            fields=fields, tags=["image", "svg", *(["has-script"] if counts["script"] else [])],
            level=Level.PARSED, method="deterministic",
            evidence={"texts": len(texts), "elements": sum(counts.values())},
        )


def piece_of(element: ElementTree.Element) -> str:
    return " ".join(element.text.split())


def _own_text(root: ElementTree.Element, name: str) -> str:
    """Text of the drawing's own title or description: one that sits directly under the root."""
    for child in root:
        if child.tag.rsplit("}", 1)[-1] == name:
            return " ".join("".join(child.itertext()).split())
    return ""
