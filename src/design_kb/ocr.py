"""Text recognition for images and scanned pages.

Optional. The engine comes with the ``ocr`` extra, and its models travel
inside the package: nothing is downloaded, ever, and an offline machine is no
handicap. Until the extra is installed every caller sees ``available()`` as
False and says so in its record instead of pretending to have read the page.

What comes back is what the engine read, with the confidence it assigned. A
line the engine was unsure about is marked as such and not corrected: the
library reports, it does not guess.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from typing import Any

LOW_CONFIDENCE = 0.8
MAX_SOURCE_PIXELS = 80_000_000  # hard cap before decode/convert to block decompression bombs
logger = logging.getLogger("design_kb.ocr")


@dataclass(frozen=True)
class OcrLine:
    text: str
    confidence: float
    box: tuple[float, float, float, float]  # x0, y0, x1, y1 in pixels, y counted from the top


@dataclass
class OcrResult:
    lines: list[OcrLine]
    seconds: float

    @property
    def text(self) -> str:
        return "\n".join(line.text for line in self.lines if line.text.strip())

    @property
    def unsure(self) -> int:
        return sum(1 for line in self.lines if line.confidence < LOW_CONFIDENCE)


_engine: Any = None
_failure: str | None = None
_tried = False
_lock = threading.Lock()
_OCR_RUN_LOCK = threading.Lock()
_wait_local = threading.local()


def last_lock_wait_s() -> float:
    """Seconds the calling thread last waited to acquire ``_OCR_RUN_LOCK``."""
    return float(getattr(_wait_local, "wait_s", 0.0))


def engine() -> Any:
    """The recognition engine, loaded lazily under a lock; None when it cannot be loaded."""
    global _engine, _failure, _tried
    if not _tried:
        with _lock:
            if not _tried:
                _tried = True
                try:
                    rapid_cls = import_module("rapidocr_onnxruntime").RapidOCR
                    intra = min(4, max(1, os.cpu_count() or 2))
                    try:
                        _engine = rapid_cls(
                            intra_op_num_threads=intra,
                            inter_op_num_threads=1,
                        )
                    except TypeError:
                        _engine = rapid_cls()
                except Exception as exc:  # a half-installed extra must not break a scan
                    _engine = None
                    _failure = f"{type(exc).__name__}: {str(exc)[:200]}"
                    logger.warning("text recognition is unavailable: %s", _failure)
    return _engine


def available() -> bool:
    return engine() is not None


def unavailable_reason() -> str:
    if not _tried:
        engine()
    return _failure or 'the ocr extra is not installed (pip install -e ".[ocr]")'


def fit(image, max_pixels: int):
    """The image, scaled down when it has more pixels than the engine should be given."""
    if image.width * image.height <= max_pixels:
        return image
    ratio = (max_pixels / (image.width * image.height)) ** 0.5
    return image.resize((max(1, int(image.width * ratio)), max(1, int(image.height * ratio))))


def recognize(source, *, max_pixels: int = 20_000_000) -> OcrResult:
    """Read the text in an image. ``source`` is a path or a Pillow image.

    A picture given as a path is scaled down here first when it holds more
    pixels than the budget allows: the budget bounds what the engine is asked
    to hold, and the engine cannot know it on its own. A picture the image
    library refuses to decode (a decompression bomb) raises, and the caller
    records the file as unreadable.
    """
    import io

    started = time.perf_counter()
    if isinstance(source, (str, Path)):
        try:
            from PIL import Image
        except ImportError as exc:
            raise RuntimeError('Pillow is not installed (pip install -e ".[docs]")') from exc

        with Image.open(source) as picture:
            if picture.width * picture.height > MAX_SOURCE_PIXELS:
                raise ValueError(
                    f"image exceeds safe OCR pixel cap "
                    f"({picture.width * picture.height} > {MAX_SOURCE_PIXELS})"
                )
            if picture.width * picture.height > max_pixels:
                buffer = io.BytesIO()
                fit(picture.convert("RGB"), max_pixels).save(buffer, format="PNG")
                return _read(buffer.getvalue(), started)
            return _read(str(source), started)
    if source.width * source.height > MAX_SOURCE_PIXELS:
        raise ValueError(
            f"image exceeds safe OCR pixel cap "
            f"({source.width * source.height} > {MAX_SOURCE_PIXELS})"
        )
    buffer = io.BytesIO()
    fit(source.convert("RGB"), max_pixels).save(buffer, format="PNG")
    return _read(buffer.getvalue(), started)


def _read(data: Any, started: float) -> OcrResult:
    eng = engine()
    if eng is None:
        raise RuntimeError(unavailable_reason())
    t0 = time.monotonic()
    with _OCR_RUN_LOCK:
        _wait_local.wait_s = max(0.0, time.monotonic() - t0)
        found, _elapsed = eng(data)
    lines = [
        OcrLine(
            text=str(text).strip(), confidence=float(confidence),
            box=(float(box[0][0]), float(box[0][1]), float(box[2][0]), float(box[2][1])),
        )
        for box, text, confidence in (found or [])
        if str(text).strip()
    ]
    lines.sort(key=lambda line: (round(line.box[1] / 12), line.box[0]))
    return OcrResult(lines=lines, seconds=round(time.perf_counter() - started, 2))
