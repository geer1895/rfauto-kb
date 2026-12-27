"""PDF: pages, headings, tables, figures and captions, with the page each one is on.

PDFium does the reading: it is fast, it reports every character's font size and
box, and it renders a page when the page has to be looked at instead of read.
From that, four things are found, each the plain way:

- **Headings.** A short line of prose set in a larger or bolder font than the
  body of the document is a heading. Its size decides its level.
- **Tables.** Ruled tables, on pages that have a text layer, read from the
  lines that rule them (``pdfplumber``).
- **Figures.** The images a page holds, each with the caption next to it when
  there is one ("Figure 3", "表 2-1").
- **Running heads and folios.** A line repeated at the top or bottom of many
  pages is a running head; it is left out of the text and counted.

A page with no text layer is a scan. It is rendered and read by the OCR engine
when the ``ocr`` extra is installed, and its text is marked as read that way.
Without the engine the page is recorded as unread: said, not hidden.

When the ``pdf_backend`` setting says ``"docling"``, the file is instead read
through IBM Docling (reading order, borderless tables, formulas as LaTeX) and
poured into the same builder, so the assets keep the same shape whichever way
they were read. That backend asks for three things — the ``docling`` extra, a
local folder of model artifacts named by ``docling_artifacts_dir``, and the
package importable — and if any one is missing the default reader above takes
the file, with one warning and the reason on the document. Nothing is ever
downloaded: the artifacts folder is handed to Docling explicitly and its
remote-service and external-asset switches are off.

Nothing here decides what the document means. An unread page, a caption with no
figure: both are noted in the document's record.
"""

from __future__ import annotations

import io
import math
import re
import statistics
import threading
import time
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from importlib import import_module
from pathlib import Path
from typing import Any

from .. import ocr
from ..contracts import AssetDraft, ExtractContext, Level
from .docbuilder import DocumentBuilder, clean_space, clip

MIN_TEXT_CHARS = 24  # fewer than this on a page and the page has no text layer
MIN_FIGURE_PT = 24.0  # smaller images are icons and bullets
CAPTION_REACH = 70.0  # points between a figure or table and its caption
MAX_HEADING_CHARS = 60  # a longer line set in display type is a lead-in or a table row, not a heading
MIN_UNDER_HEADING = 30  # characters of running text a heading needs under it, unless it is numbered
MIN_TABULAR_GAPS = 3  # column-wide gaps on a page before columns without rulings are looked for
_UNRULED = {  # pdfplumber's table settings for finding columns where the words line up
    "vertical_strategy": "text", "horizontal_strategy": "text", "min_words_vertical": 2,
    "min_words_horizontal": 1, "text_x_tolerance": 4.0, "text_y_tolerance": 3.0, "snap_tolerance": 3,
    "join_tolerance": 3, "intersection_tolerance": 3,
}
_BOOKTABS = {  # IEEE / LaTeX booktabs three-rule tables (horizontal rules, no vertical lines)
    "vertical_strategy": "text", "horizontal_strategy": "lines", "min_words_vertical": 2,
    "min_words_horizontal": 1, "text_x_tolerance": 4.0, "text_y_tolerance": 3.0, "snap_tolerance": 3,
    "join_tolerance": 3, "intersection_tolerance": 3,
}
MAX_SAVED_FIGURES = 120
MAX_IMAGE_PIXELS = 25_000_000  # a larger image is described, not saved
OCR_SCALE = 2.0  # pixels per point when a page is rendered to be read
RUNNING_BAND = 0.075  # the top and bottom shares of a page where running heads sit
RUNNING_SHARE = 0.2
IMAGE_OBJECT = 3  # PDFium's FPDF_PAGEOBJ_IMAGE

_CAPTION = re.compile(
    r"^\s*(?:"
    r"(?i:图|表|Fig\.?|Figure|Table|Tab\.|Abb\.|Scheme|Eq\.|Equation)\s*\.?\s*\d"
    r"|(?:TABLE|Table|TAB\.|Tab\.|FIGURE|Figure|FIG\.|Fig\.)\s*\.?\s*[IVXLC]+(?=[\s.:–—\-]|$)"
    r")"
)
_TABLE_CAPTION = re.compile(
    r"^\s*(?:(?i:表|Table|Tab\.)\s*\.?\s*\d|(?:TABLE|Table|TAB\.|Tab\.)\s*\.?\s*[IVXLC]+(?=[\s.:–—\-]|$))"
)
_FIG_CAPTION = re.compile(
    r"^\s*(?:(?i:图|Fig\.?|Figure)\s*\.?\s*\d|(?:FIGURE|Figure|FIG\.|Fig\.)\s*\.?\s*[IVXLC]+(?=[\s.:–—\-]|$))"
)
_SUBSCRIPT_BASES = frozenset({"ε", "ϵ", "S", "s", "f", "Z", "Γ", "γ", "h", "D", "L", "C"})
_GREEK_CHARS = frozenset({"δ", "ε", "ϵ", "μ", "ω", "λ", "π", "σ", "θ", "φ", "Γ"})
_SENTENCE_END = re.compile(r"[.,;:，。；：]$")
_FOLIO = re.compile(r"^[\divxlcIVXLC]+\s*$")
_NUMBERED = re.compile(
    r"^\s*(?:\d+(?:\.\d+)*[.)]?|[（(]\d+[)）]|[一二三四五六七八九十]+[、.．]|第[一二三四五六七八九十百\d]+[章节部分]"
    r"|Chapter\s+\d+|Section\s+\d+|[IVXLC]+[.)])\s*\S",
    re.IGNORECASE,
)
# Punctuation that prose titles do not carry: a line with it is code, a path or a command.
_CODEY = re.compile(r'''[={}\[\]|\\;<>]|://|"{2,}|["“”'].+["“”']|\b(?:def|class|import|from|return|function|const|var|let)\s''')
_MONOSPACE = re.compile(r"mono|courier|consol|typewriter|code", re.IGNORECASE)
_DATE = re.compile(r"D?:?(\d{4})(\d{2})(\d{2})")
_RF_FREQ_RE = re.compile(
    r"\b\d+(?:\.\d+)?(?:\s*(?:[-–—]|to)\s*\d+(?:\.\d+)?)?\s*(?:GHz|MHz|kHz)\b",
    re.IGNORECASE,
)
_RF_SPARAM_RE = re.compile(r"\bS(?:_?(?:[1-9][1-9])|\s*[\[\(]\s*\d+\s*,\s*\d+\s*[\]\)])")
_RF_DB_RE = re.compile(r"(?<![A-Za-z0-9])[-+]?\d+(?:\.\d+)?\s*(?:dBm|dBi|dBc|dB)\b", re.IGNORECASE)
_RF_VSWR_RE = re.compile(r"\bVSWR\s*(?:[:=<>≤≥]|of|is)?\s*(\d+(?:\.\d+)?(?:\s*:\s*1)?)", re.IGNORECASE)
_RF_GAIN_RE = re.compile(
    r"\bgain\s*(?:[:=<>≤≥]|of|is)?\s*([-+]?\d+(?:\.\d+)?\s*(?:dBi|dB))\b",
    re.IGNORECASE,
)
_SUBSTRATE_NAME_RE = re.compile(
    r"\b("
    r"(?:Rogers\s+)?RO\s*\d{4}[A-Z]?"
    r"|RT\s*/?\s*[Dd]uroid\s*\d{4}"
    r"|Taconic\s*(?:TLX|TLM|TLY)[- ]?\d+"
    r"|Isola\s*Astra(?:\s*MT\d+)?"
    r"|Megtron\s*\d+"
    r"|FR[- ]?4"
    r"|Al2O3|Alumina|Quartz|PTFE|GaAs|SiC"
    r")\b",
    re.IGNORECASE,
)
_ER_RE = re.compile(
    r"(?:ε_?r|ϵ_?r|\bE_?r\b|\bD_?k\b|dielectric\s+constant)\s*(?:[:=~]|is|of)?\s*(\d+(?:\.\d+)?)",
    re.IGNORECASE,
)
_TAND_RE = re.compile(
    r"(?:tan\s*[δd]|D_?f|loss\s+tangent)\s*(?:[:=~]|is|of)?\s*(\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)",
    re.IGNORECASE,
)
_H_RE = re.compile(
    r"(?:\b(?:thickness|substrate\s+height)\b|(?<![A-Za-z])h\s*(?:[:=~]|is|of))\s*(?:[:=~]|is|of)?\s*"
    r"(\d+(?:\.\d+)?)\s*(mm|mil|um|µm|μm)\b",
    re.IGNORECASE,
)
_H_INLINE_RE = re.compile(r"\b(\d+(?:\.\d+)?)\s*(mm|mil)[- ]thick\b", re.IGNORECASE)
_FREQ_RANGE_RE = re.compile(
    r"\b(\d+(?:\.\d+)?)\s*(?:[-–—]|to)\s*(\d+(?:\.\d+)?)\s*(GHz|MHz)\b",
    re.IGNORECASE,
)
_F0_RE = re.compile(
    r"(?:\bf_?0\b|center\s+frequency)\s*(?:[:=~]|is|of)?\s*(\d+(?:\.\d+)?)\s*(GHz|MHz)\b",
    re.IGNORECASE,
)
_S11_RE = re.compile(
    r"(?:\bS_?11\b)\s*(?:[:=<>≤≥]|is|of|less\s+than|below)?\s*([-+]?\d+(?:\.\d+)?)\s*dB\b",
    re.IGNORECASE,
)
_RL_RE = re.compile(
    r"\breturn\s+loss\s*(?:[:=<>≤≥]|is|of|greater\s+than|better\s+than)?\s*(\d+(?:\.\d+)?)\s*dB\b",
    re.IGNORECASE,
)
_S21_RE = re.compile(
    r"(?:\bS_?21\b)\s*(?:[:=<>≤≥]|is|of|greater\s+than|above)?\s*([-+]?\d+(?:\.\d+)?)\s*dB\b",
    re.IGNORECASE,
)
_IL_RE = re.compile(
    r"\binsertion\s+loss\s*(?:[:=<>≤≥]|is|of|less\s+than|below)?\s*(\d+(?:\.\d+)?)\s*dB\b",
    re.IGNORECASE,
)
_BW_RE = re.compile(
    r"\b(?:bandwidth|BW)\s*(?:[:=~]|is|of)?\s*(\d+(?:\.\d+)?)\s*(GHz|MHz)\b",
    re.IGNORECASE,
)
_TEMPLATE_HINT_RE = (
    ("wilkinson_power_divider", re.compile(r"\bwilkinson\b|\bpower\s+divider\b", re.IGNORECASE)),
    ("branchline_coupler", re.compile(r"\bbranch[- ]?line\b|\bhybrid\s+coupler\b", re.IGNORECASE)),
    ("patch_antenna", re.compile(r"\bpatch\s+antenna\b|\bmicrostrip\s+antenna\b", re.IGNORECASE)),
    ("bandpass_filter", re.compile(r"\bband[- ]?pass\s+filter\b|\bcoupled[- ]line\s+filter\b", re.IGNORECASE)),
    ("lowpass_filter", re.compile(r"\blow[- ]?pass\s+filter\b", re.IGNORECASE)),
    ("cpw", re.compile(r"\bcoplanar\s+waveguide\b|\bcpw\b", re.IGNORECASE)),
    ("mline", re.compile(r"\bmicrostrip\s+(?:line|transmission)\b", re.IGNORECASE)),
)


def _dedupe_matches(values: Iterable[str], limit: int = 30) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in values:
        item = " ".join(raw.split())
        key = item.lower()
        if item and key not in seen:
            seen.add(key)
            out.append(item[:80])
            if len(out) >= limit:
                break
    return out


def _extract_rf_figure_hints(caption_and_context: str | None) -> dict[str, Any] | None:
    """Deterministically extract explicitly stated RF cues from figure captions/context."""
    text = (caption_and_context or "").strip()
    if not text:
        return None
    frequencies = _dedupe_matches(m.group(0) for m in _RF_FREQ_RE.finditer(text))
    s_parameters = _dedupe_matches(re.sub(r"\s+", "", m.group(0)) for m in _RF_SPARAM_RE.finditer(text))
    db_values = _dedupe_matches(m.group(0) for m in _RF_DB_RE.finditer(text))
    vswr_values = _dedupe_matches(m.group(1) for m in _RF_VSWR_RE.finditer(text))
    gain_values = _dedupe_matches(m.group(1) for m in _RF_GAIN_RE.finditer(text))

    if not (frequencies or s_parameters or db_values or vswr_values or gain_values):
        return None
    hints: dict[str, Any] = {
        "derived": True,
        "not_a_solver_result": True,
    }
    if frequencies:
        hints["frequencies"] = frequencies
    if s_parameters:
        hints["s_parameters"] = s_parameters
    if db_values:
        hints["db_values"] = db_values
    if vswr_values:
        hints["vswr_values"] = vswr_values
    if gain_values:
        hints["gain_values"] = gain_values
    return hints


def library(name: str):
    """One of the PDF libraries, or None when its extra is not installed."""
    try:
        return import_module(name)
    except ImportError:
        return None


@dataclass
class Line:
    text: str
    box: tuple[float, float, float, float]  # left, bottom, right, top; points from the page's bottom left
    size: float  # font size in points
    bold: bool = False
    spaced: bool = False  # column-wide gaps inside the line: a table row, not prose
    gaps: int = 0  # how many such gaps
    code: bool = False  # set in a monospaced font
    page: int = 1
    running: bool = False
    confidence: float | None = None  # when the line was read by text recognition


@dataclass
class Picture:
    box: tuple[float, float, float, float]
    pixels: tuple[int, int]
    obj: Any  # PDFium's image object; it lives as long as the document is open


@dataclass
class Page:
    number: int
    width: float
    height: float
    lines: list[Line] = field(default_factory=list)
    method: str = "deterministic"  # deterministic | ocr | none
    pictures: list[Picture] = field(default_factory=list)
    error: str | None = None
    blocks: int = 0  # sections of running text closed on this page so far

    @property
    def text(self) -> str:
        return "\n".join(line.text for line in self.lines if not line.running)


def _to_mm(value: float, unit: str) -> float:
    low = unit.lower()
    if low == "mil":
        return value * 0.0254
    if low in ("um", "µm", "μm"):
        return value * 0.001
    return value


def _to_ghz(value: float, unit: str) -> float:
    return value * 1e-3 if unit.lower() == "mhz" else value


def _first_float(raw: str) -> float | None:
    m = re.search(r"[-+]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?", raw or "")
    if not m:
        return None
    try:
        val = float(m.group(0))
    except ValueError:
        return None
    return val if math.isfinite(val) else None


def _extract_rf_substrate_specs(
    text: str,
    rows: list[list[str]] | None = None,
) -> dict[str, Any] | None:
    """Deterministically extract RF substrate specs from prose and table rows."""
    substrate_name: str | None = None
    er: float | None = None
    tan_delta: float | None = None
    h_mm: float | None = None
    substrates: list[dict[str, Any]] = []

    if rows and len(rows) >= 2:
        headers = [clean_space(str(c or "")).lower() for c in rows[0]]
        col_name = next((i for i, h in enumerate(headers) if any(k in h for k in ("material", "substrate", "laminate"))), None)
        col_er = next((i for i, h in enumerate(headers) if re.search(r"\ber\b|ε_?r|ϵ_?r|\bdk\b|dielectric", h)), None)
        col_td = next((i for i, h in enumerate(headers) if re.search(r"tan\s*[δd]|loss\s*tan|\bdf\b", h)), None)
        col_h = next((i for i, h in enumerate(headers) if re.search(r"\bh\b|thick|height", h)), None)
        if col_er is not None or col_td is not None or (col_name is not None and col_h is not None):
            h_unit = "mil" if (col_h is not None and "mil" in headers[col_h]) else (
                "um" if (col_h is not None and re.search(r"um|µm|μm", headers[col_h])) else "mm"
            )
            for row in rows[1:]:
                rec: dict[str, Any] = {}
                if col_name is not None and col_name < len(row):
                    nm = clean_space(str(row[col_name] or ""))
                    if nm:
                        rec["substrate_name"] = nm
                if col_er is not None and col_er < len(row):
                    v = _first_float(str(row[col_er] or ""))
                    if v is not None and 1.0 <= v <= 200.0:
                        rec["er"] = round(v, 4)
                if col_td is not None and col_td < len(row):
                    v = _first_float(str(row[col_td] or ""))
                    if v is not None and 0.0 < v < 1.0:
                        rec["tan_delta"] = round(v, 6)
                if col_h is not None and col_h < len(row):
                    cell_h = str(row[col_h] or "")
                    v = _first_float(cell_h)
                    if v is not None and v > 0:
                        unit = "mil" if "mil" in cell_h.lower() else ("um" if re.search(r"um|µm|μm", cell_h, re.I) else h_unit)
                        rec["h_mm"] = round(_to_mm(v, unit), 4)
                if len(rec) >= 2 or (rec.get("er") is not None):
                    substrates.append(rec)
            if substrates:
                primary = substrates[0]
                substrate_name = primary.get("substrate_name")
                er = primary.get("er")
                tan_delta = primary.get("tan_delta")
                h_mm = primary.get("h_mm")

    body = text or ""
    if substrate_name is None:
        m = _SUBSTRATE_NAME_RE.search(body)
        if m:
            substrate_name = clean_space(m.group(1))
    if er is None:
        m = _ER_RE.search(body)
        if m:
            v = float(m.group(1))
            if 1.0 <= v <= 200.0:
                er = round(v, 4)
    if tan_delta is None:
        m = _TAND_RE.search(body)
        if m:
            v = float(m.group(1))
            if 0.0 < v < 1.0:
                tan_delta = round(v, 6)
    if h_mm is None:
        m = _H_RE.search(body) or _H_INLINE_RE.search(body)
        if m:
            v = float(m.group(1))
            if v > 0:
                h_mm = round(_to_mm(v, m.group(2)), 4)

    if substrate_name is None and er is None and tan_delta is None and h_mm is None and not substrates:
        return None
    out: dict[str, Any] = {"derived": True, "not_a_solver_result": True}
    if substrate_name is not None:
        out["substrate_name"] = substrate_name
    if er is not None:
        out["er"] = er
    if tan_delta is not None:
        out["tan_delta"] = tan_delta
    if h_mm is not None:
        out["h_mm"] = h_mm
    if substrates:
        out["substrates"] = substrates[:20]
    return out


def _extract_rf_sparam_specs(
    text: str,
    rows: list[list[str]] | None = None,
) -> dict[str, Any] | None:
    """Deterministically extract frequency/S-parameter specs from prose and table rows."""
    f_min_ghz: float | None = None
    f_max_ghz: float | None = None
    f0_ghz: float | None = None
    s11_db: float | None = None
    s21_db: float | None = None
    bw_ghz: float | None = None
    il_db: float | None = None

    sources = [text or ""]
    if rows:
        sources.extend(" ".join(clean_space(str(c or "")) for c in row) for row in rows)
    combined = "\n".join(s for s in sources if s)

    m_range = _FREQ_RANGE_RE.search(combined)
    if m_range:
        a = _to_ghz(float(m_range.group(1)), m_range.group(3))
        b = _to_ghz(float(m_range.group(2)), m_range.group(3))
        f_min_ghz, f_max_ghz = round(min(a, b), 6), round(max(a, b), 6)
    m_f0 = _F0_RE.search(combined)
    if m_f0:
        f0_ghz = round(_to_ghz(float(m_f0.group(1)), m_f0.group(2)), 6)
        if f_min_ghz is None:
            f_min_ghz, f_max_ghz = f0_ghz, f0_ghz
    m_s11 = _S11_RE.search(combined)
    if m_s11:
        s11_db = round(float(m_s11.group(1)), 4)
    else:
        m_rl = _RL_RE.search(combined)
        if m_rl:
            s11_db = round(-abs(float(m_rl.group(1))), 4)
    m_s21 = _S21_RE.search(combined)
    if m_s21:
        s21_db = round(float(m_s21.group(1)), 4)
    m_il = _IL_RE.search(combined)
    if m_il:
        il_db = round(abs(float(m_il.group(1))), 4)
        if s21_db is None:
            s21_db = round(-il_db, 4)
    elif s21_db is not None and s21_db <= 0:
        il_db = round(-s21_db, 4)
    m_bw = _BW_RE.search(combined)
    if m_bw:
        bw_ghz = round(_to_ghz(float(m_bw.group(1)), m_bw.group(2)), 6)

    if rows and len(rows) >= 2:
        for row in rows[1:]:
            if len(row) < 2:
                continue
            label = clean_space(str(row[0] or "")).lower()
            val_str = " ".join(clean_space(str(c or "")) for c in row[1:])
            if f_min_ghz is None and "freq" in label:
                mr = re.search(r"(\d+(?:\.\d+)?)\s*(?:[-–—]|to)\s*(\d+(?:\.\d+)?)", val_str)
                if mr:
                    unit = "mhz" if "mhz" in (label + " " + val_str).lower() else "ghz"
                    a, b = _to_ghz(float(mr.group(1)), unit), _to_ghz(float(mr.group(2)), unit)
                    f_min_ghz, f_max_ghz = round(min(a, b), 6), round(max(a, b), 6)
            if s11_db is None and ("s11" in label or "s_11" in label or "return loss" in label):
                v = _first_float(val_str)
                if v is not None:
                    s11_db = round(-abs(v) if "return loss" in label else v, 4)
            if il_db is None and "insertion loss" in label:
                v = _first_float(val_str)
                if v is not None:
                    il_db = round(abs(v), 4)
                    if s21_db is None:
                        s21_db = round(-il_db, 4)
            if s21_db is None and ("s21" in label or "s_21" in label):
                v = _first_float(val_str)
                if v is not None:
                    s21_db = round(v, 4)
            if bw_ghz is None and ("bandwidth" in label or label == "bw"):
                v = _first_float(val_str)
                if v is not None and v > 0:
                    unit = "mhz" if "mhz" in (label + " " + val_str).lower() else "ghz"
                    bw_ghz = round(_to_ghz(v, unit), 6)

    if all(v is None for v in (f_min_ghz, f_max_ghz, f0_ghz, s11_db, s21_db, bw_ghz, il_db)):
        return None
    out: dict[str, Any] = {"derived": True, "not_a_solver_result": True}
    if f_min_ghz is not None:
        out["f_min_ghz"] = f_min_ghz
    if f_max_ghz is not None:
        out["f_max_ghz"] = f_max_ghz
    if f0_ghz is not None:
        out["f0_ghz"] = f0_ghz
    if s11_db is not None:
        out["s11_db"] = s11_db
    if s21_db is not None:
        out["s21_db"] = s21_db
    if bw_ghz is not None:
        out["bw_ghz"] = bw_ghz
    if il_db is not None:
        out["il_db"] = il_db
    return out


def _detect_template_hint(text: str) -> str:
    for name, pattern in _TEMPLATE_HINT_RE:
        if pattern.search(text or ""):
            return name
    return ""


def _build_pdf_design_drafts(
    builder: DocumentBuilder,
    sub_spec: dict[str, Any] | None,
    sp_spec: dict[str, Any] | None,
    full_text: str,
) -> list[AssetDraft]:
    """Emit searchable ``design`` AssetDrafts (indexed into ``design_facets``) from PDF specs."""
    if not sub_spec and not sp_spec:
        return []
    # Only emit a facet row when we have real electrical or substrate measurements (not bare name alone).
    has_sub_val = bool(sub_spec and any(sub_spec.get(k) is not None for k in ("er", "tan_delta", "h_mm")))
    has_sp_val = bool(sp_spec and any(
        sp_spec.get(k) is not None for k in ("f_min_ghz", "f_max_ghz", "s11_db", "s21_db", "bw_ghz", "il_db")
    ))
    if not (has_sub_val or has_sp_val):
        return []

    template = _detect_template_hint(f"{builder.title}\n{full_text[:4000]}")
    sub_dict: dict[str, Any] = {}
    if sub_spec:
        if sub_spec.get("substrate_name"):
            sub_dict["name"] = sub_spec["substrate_name"]
        if sub_spec.get("er") is not None:
            sub_dict["er"] = sub_spec["er"]
        if sub_spec.get("h_mm") is not None:
            sub_dict["h_mm"] = sub_spec["h_mm"]
        if sub_spec.get("tan_delta") is not None:
            sub_dict["tan_delta"] = sub_spec["tan_delta"]

    fields: dict[str, Any] = {
        **builder.base,
        "source_format": "pdf",
        "fidelity_tier": "literature",
        "derived": True,
        "not_a_solver_result": True,
    }
    if template:
        fields["template_family"] = template
    if sub_dict:
        fields["substrate"] = sub_dict
        if "name" in sub_dict:
            fields["substrate_name"] = sub_dict["name"]
        for k in ("er", "h_mm", "tan_delta"):
            if k in sub_dict:
                fields[k] = sub_dict[k]
    if sp_spec:
        f_lo, f_hi = sp_spec.get("f_min_ghz"), sp_spec.get("f_max_ghz")
        if f_lo is not None and f_hi is not None:
            fields["band_ghz"] = [f_lo, f_hi]
            fields["f_min_ghz"] = f_lo
            fields["f_max_ghz"] = f_hi
        if sp_spec.get("f0_ghz") is not None:
            fields["f0_ghz"] = sp_spec["f0_ghz"]
        if sp_spec.get("s11_db") is not None:
            fields["s11_max_db"] = sp_spec["s11_db"]
            fields["s11_db"] = sp_spec["s11_db"]
        if sp_spec.get("s21_db") is not None:
            fields["s21_min_db"] = sp_spec["s21_db"]
            fields["s21_db"] = sp_spec["s21_db"]
        if sp_spec.get("bw_ghz") is not None:
            fields["bw_ghz"] = sp_spec["bw_ghz"]
        if sp_spec.get("il_db") is not None:
            fields["il_db"] = sp_spec["il_db"]

    summary_parts: list[str] = [builder.title]
    if sub_dict.get("name"):
        summary_parts.append(str(sub_dict["name"]))
    if sub_dict.get("er") is not None:
        summary_parts.append(f"er={sub_dict['er']}")
    if sub_dict.get("tan_delta") is not None:
        summary_parts.append(f"tan_d={sub_dict['tan_delta']}")
    if sub_dict.get("h_mm") is not None:
        summary_parts.append(f"h={sub_dict['h_mm']}mm")
    if fields.get("band_ghz"):
        summary_parts.append(f"{fields['band_ghz'][0]:g}-{fields['band_ghz'][1]:g} GHz")
    if fields.get("s11_db") is not None:
        summary_parts.append(f"S11={fields['s11_db']} dB")
    if fields.get("s21_db") is not None:
        summary_parts.append(f"S21={fields['s21_db']} dB")

    return [
        AssetDraft(
            kind="design",
            title=clip(f"{builder.title} · PDF spec summary", 300),
            locator="pdf_spec",
            text=" · ".join(summary_parts),
            fields=fields,
            tags=["design", "pdf", "literature", "derived"],
            level=Level.DOCUMENT,
            method="deterministic",
            evidence={"derived": True, "source": "pdf"},
            parent="root",
        )
    ]


def _build_line(
    group: list[tuple[str, tuple[float, float, float, float], float, bool, bool]],
    bold_chars: int,
    number: int,
) -> Line | None:
    if not group:
        return None
    left = min(box[0] for _char, box, _size, _bold, _mono in group)
    bottom = min(box[1] for _char, box, _size, _bold, _mono in group)
    right = max(box[2] for _char, box, _size, _bold, _mono in group)
    top = max(box[3] for _char, box, _size, _bold, _mono in group)
    shown = [item for item in group if item[0].strip()]
    if not shown:
        return None
    sizes = [item[2] for item in shown]
    pieces: list[str] = []
    wide_gaps = 0
    for index, (char, box, size, _bold, _mono) in enumerate(group):
        if index > 0:
            prev_char, prev_box, prev_size = group[index - 1][0], group[index - 1][1], group[index - 1][2]
            if prev_char.strip() and char.strip():
                if (
                    size < 0.88 * prev_size
                    and box[1] < prev_box[1] - 0.08 * prev_size
                    and prev_char in _SUBSCRIPT_BASES
                    and char not in ("_", " ")
                ):
                    pieces.append("_")
                elif prev_char.lower() == "n" and "".join(pieces[-3:]).lower().endswith("tan") and char in ("δ",):
                    pieces.append(" ")
        pieces.append(char)
        if index + 1 < len(group):
            next_char, next_box = group[index + 1][0], group[index + 1][1]
            if char.strip() and next_char.strip() and next_box[0] - box[2] > 1.2 * size:
                pieces.append(" ")
                wide_gaps += 1
    text = clean_space("".join(pieces))
    if not text:
        return None
    return Line(
        text=text,
        box=(left, bottom, right, top),
        size=statistics.median(sizes) if sizes else 10.0,
        bold=bold_chars * 2 >= max(1, len(sizes)),
        spaced=wide_gaps >= 2,
        gaps=wide_gaps,
        code=sum(1 for item in shown if item[4]) * 2 >= max(1, len(sizes)),
        page=number,
    )


def _split_row_into_columns(line: Line, group: list[tuple[str, tuple[float, float, float, float], float, bool, bool]], number: int) -> list[Line]:
    """Split a baseline group into sub-spans only across wide column gutters."""
    if not group:
        return [line]
    spans: list[list[tuple[str, tuple[float, float, float, float], float, bool, bool]]] = [[]]
    for idx, item in enumerate(group):
        if idx > 0 and spans[-1]:
            prev = spans[-1][-1]
            if prev[0].strip() and item[0].strip():
                gap = item[1][0] - prev[1][2]
                if gap > max(12.0, 1.8 * max(prev[2], item[2])):
                    spans.append([])
        spans[-1].append(item)
    if len(spans) <= 1:
        return [line]
    out: list[Line] = []
    for sp in spans:
        bc = sum(1 for c, _b, _s, bold, _m in sp if c.strip() and bold)
        sub = _build_line(sp, bc, number)
        if sub is not None:
            out.append(sub)
    return out or [line]


def _order_two_column_lines(
    row_entries: list[tuple[Line, list[Line]]],
    page_width: float | None,
) -> list[Line]:
    """Apply XY-cut 2-column reading order while preserving full-width bands and tables."""
    if len(row_entries) < 4:
        return [entry[0] for entry in row_entries]
    all_lines = [entry[0] for entry in row_entries]
    max_x = max(ln.box[2] for ln in all_lines)
    pw = float(page_width) if (page_width and page_width > 0) else (max_x + 36.0)
    lo_band, hi_band = 0.36 * pw, 0.64 * pw

    # Find rows with exactly 2 wide-gap spans straddling the page midline (classic 2-column prose).
    candidates_x: list[float] = []
    for _full, parts in row_entries:
        if len(parts) == 2 and parts[0].box[2] < parts[1].box[0]:
            gx0, gx1 = parts[0].box[2], parts[1].box[0]
            mid = 0.5 * (gx0 + gx1)
            if (gx1 - gx0) >= 10.0 and lo_band <= mid <= hi_band:
                candidates_x.append(mid)
    if len(candidates_x) < 4:
        return all_lines
    gutter_x = statistics.median(candidates_x)

    # Walk contiguous vertical strips where no span crosses gutter_x and no row is a 3+ col table.
    result: list[Line] = []
    idx = 0
    n = len(row_entries)
    while idx < n:
        left_col: list[Line] = []
        right_col: list[Line] = []
        raw_strip: list[Line] = []
        two_part_rows = 0
        start = idx
        while idx < n:
            full, parts = row_entries[idx]
            if len(parts) >= 3:
                break  # 3+ column unruled table: never split vertically
            # Does any span cross gutter_x?
            crosses = any(p.box[0] < gutter_x - 3.0 and p.box[2] > gutter_x + 3.0 for p in parts)
            if crosses:
                break
            if len(parts) == 2 and parts[0].box[2] <= gutter_x + 4.0 and parts[1].box[0] >= gutter_x - 4.0:
                left_col.append(parts[0])
                right_col.append(parts[1])
                raw_strip.append(full)
                two_part_rows += 1
                idx += 1
            elif len(parts) == 1:
                if parts[0].box[2] <= gutter_x + 4.0:
                    left_col.append(parts[0])
                elif parts[0].box[0] >= gutter_x - 4.0:
                    right_col.append(parts[0])
                else:
                    break
                raw_strip.append(full)
                idx += 1
            else:
                break
        if idx == start:
            result.append(row_entries[idx][0])
            idx += 1
            continue
        # Only reorder if we have a real 2-column prose strip (not a short 2-column key-value table).
        avg_len = statistics.mean(len(ln.text) for ln in (left_col + right_col)) if (left_col or right_col) else 0.0
        if two_part_rows >= 4 and len(left_col) >= 4 and len(right_col) >= 4 and avg_len >= 16.0:
            left_col.sort(key=lambda ln: (-ln.box[3], ln.box[0]))
            right_col.sort(key=lambda ln: (-ln.box[3], ln.box[0]))
            result.extend(left_col)
            result.extend(right_col)
        else:
            result.extend(raw_strip)
    return result


def read_lines(textpage, number: int, page_width: float | None = None) -> list[Line]:
    """The lines of a page in reading order (with XY-cut 2-column support), with box, size and weight."""
    count = textpage.count_chars()
    whole = textpage.get_text_range()
    aligned = len(whole) == count
    groups: list[tuple[list[tuple[str, tuple[float, float, float, float], float, bool, bool]], int]] = []
    current: list[tuple[str, tuple[float, float, float, float], float, bool, bool]] = []
    bold_chars = 0

    def flush() -> None:
        nonlocal current, bold_chars
        if any(char.strip() for char, _box, _size, _bold, _mono in current):
            groups.append((current[:], bold_chars))
        current, bold_chars = [], 0

    for index in range(count):
        char = whole[index] if aligned else textpage.get_text_range(index, 1)
        item = textpage.get_textobj(index)  # None for the line breaks the engine inserts
        if item is None:
            if char == "\r":
                flush()
            continue
        size = float(item.get_font_size()) or 10.0
        box = textpage.get_charbox(index)
        font = item.get_font()
        name = font.get_base_name() or ""
        bold = "bold" in name.lower() or (font.get_weight() or 0) >= 600
        if char.strip() and bold:
            bold_chars += 1
        if current:
            _prev_char, prev_box, prev_size = current[-1][0], current[-1][1], current[-1][2]
            dy = abs(box[1] - prev_box[1])
            dx = box[0] - prev_box[2]
            is_sub_or_sup = (
                char.strip()
                and size < 0.88 * prev_size
                and dy <= 0.75 * prev_size
                and -0.25 * prev_size <= dx <= 1.0 * prev_size
            )
            is_greek_shift = (
                char in _GREEK_CHARS
                and dy <= 0.55 * max(size, prev_size)
                and -0.2 * max(size, prev_size) <= dx <= 1.2 * max(size, prev_size)
            )
            # Keep subscript/superscript & slightly offset Greek glyphs on the same baseline span.
            base_ref = max(size, prev_size) if (is_sub_or_sup or is_greek_shift) else size
            if not (is_sub_or_sup or is_greek_shift) and dy > 0.45 * base_ref:
                # Guard against returning from a smaller subscript back to the base font on the same line.
                returning_from_sub = (
                    prev_size < 0.88 * size
                    and dy <= 0.75 * size
                    and -0.25 * size <= dx <= 1.0 * size
                )
                if not returning_from_sub:
                    flush()  # a new baseline where the engine wrote no line break
        current.append((char, box, size, bold, bool(_MONOSPACE.search(name))))
    flush()

    row_entries: list[tuple[Line, list[Line]]] = []
    for group, g_bold in groups:
        built = _build_line(group, g_bold, number)
        if built is None:
            continue
        parts = _split_row_into_columns(built, group, number)
        row_entries.append((built, parts))
    return _order_two_column_lines(row_entries, page_width)


def ocr_lines(result: ocr.OcrResult, page: Page) -> list[Line]:
    """What text recognition read on a page, as lines in page coordinates."""
    return [
        Line(
            text=line.text, box=(line.box[0] / OCR_SCALE, page.height - line.box[3] / OCR_SCALE,
                                 line.box[2] / OCR_SCALE, page.height - line.box[1] / OCR_SCALE),
            size=max(4.0, (line.box[3] - line.box[1]) / OCR_SCALE * 0.72), page=page.number,
            confidence=line.confidence,
        )
        for line in result.lines
    ]


def body_size(pages: list[Page]) -> float:
    """The font size the running text of a document is set in."""
    sizes = [line.size for page in pages for line in page.lines if len(line.text) >= 40]
    return statistics.median(sizes) if sizes else 10.0


def mark_running_heads(pages: list[Page]) -> int:
    """Flag the lines that repeat at the top or bottom of many pages. Returns how many."""
    seen: Counter[str] = Counter()
    for page in pages:
        top_band, bottom_band = page.height * (1 - RUNNING_BAND), page.height * RUNNING_BAND
        keys: set[str] = set()
        for index, line in enumerate(page.lines):
            edge = line.box[3] >= top_band or line.box[1] <= bottom_band
            first_or_last = index == 0 or index == len(page.lines) - 1
            if edge and first_or_last and len(line.text) <= 90:
                line.running = True
                keys.add(re.sub(r"\d+", "#", line.text.lower()))
        seen.update(keys)
    # Repeated on at least a fifth of the pages, and on at least two: on a single page nothing repeats.
    enough = max(2, math.ceil(len(pages) * RUNNING_SHARE)) if len(pages) > 1 else 10**6
    kept = 0
    for page in pages:
        for line in page.lines:
            if not line.running:
                continue
            key = re.sub(r"\d+", "#", line.text.lower())
            line.running = seen[key] >= enough or (bool(_FOLIO.match(line.text)) and len(pages) > 1)
            kept += line.running
    return kept


def heading_levels(pages: list[Page], body: float) -> dict[int, int]:
    """Which lines are headings (by ``id``), and at what level; 1 is the top.

    A heading is a short line of prose set larger than the body (or bold at
    body size, when the font is known). A line that looks like that but has
    only a line or two under it before the next such line is text set in
    display type: a table cell, a label. It is not made a heading, unless it
    is numbered ("1.2", "第三章", "Chapter 3") or it opens the document.
    """
    flow = [(page, line) for page in pages for line in page.lines if not line.running]
    candidates: list[Line] = []
    for _page, line in flow:
        text = line.text
        if (line.spaced or line.code or _CODEY.search(text) or not 2 <= len(text) <= MAX_HEADING_CHARS
                or _FOLIO.match(text)):
            continue
        read = line.confidence is not None  # recognised, not read from fonts: sizes are rougher
        large_enough = line.size >= body * (1.2 if read else 1.15)
        bold_heading = (not read) and line.bold and line.size >= body * 0.98 and not _CAPTION.match(text)
        if line.size < body - 0.5 or not (large_enough or bold_heading):
            continue
        if _SENTENCE_END.search(text) and not re.search(r"\d\.$", text):
            continue
        candidates.append(line)
    wanted = {id(line) for line in candidates}
    places = {id(line): index for index, (_page, line) in enumerate(flow) if id(line) in wanted}
    # Walk back from the end. What follows a heading until the next heading that stays decides it;
    # a line that is demoted adds nothing of its own, so a run of display-type lines (a code block,
    # a table set large) leaves at most its first line, and that one only if text follows it.
    kept: list[Line] = []
    following = sum(len(line.text) for _page, line in flow[max(places.values(), default=-1) + 1:])
    for number in range(len(candidates) - 1, -1, -1):
        line = candidates[number]
        start = places[id(line)]
        end = places[id(candidates[number + 1])] if number + 1 < len(candidates) else len(flow)
        between = sum(len(item.text) for _page, item in flow[start + 1:end])
        before = flow[start - 1][1] if start else None
        same_run = before is not None and id(before) in wanted and abs(before.size - line.size) < 0.3
        if (following + between >= MIN_UNDER_HEADING or _NUMBERED.match(line.text) or number == 0) and not same_run:
            kept.append(line)
            following = 0 if between else following  # under a heading that opens with a smaller one:
            # the text is under both
        else:
            following = between
    ratios = sorted({round(line.size / body, 1) for line in kept if line.size >= body * 1.04}, reverse=True)
    levels: dict[int, int] = {}
    for line in kept:
        # Larger type is a higher level; bold at body size is the deepest level there is.
        ratio = round(line.size / body, 1)
        levels[id(line)] = min(ratios.index(ratio) + 1 if ratio in ratios else len(ratios) + 1, 6)
    return levels


class PdfConnector:
    id = "pdf"
    version = "5"
    extensions = ("pdf",)
    # pypdfium2, pdfplumber and pypdf are the docs extra; rapidocr is the ocr extra; docling is
    # the optional backend. The pipeline appends the ones it finds to the version it records.
    optional = ("pypdfium2", "pdfplumber", "pypdf", "rapidocr_onnxruntime", "docling")
    # The backend and its artifacts folder are read per file and recorded with it, so switching
    # the backend (or pointing it at a folder that now exists) has the PDFs read again.
    settings = (
        "ocr", "ocr_max_pages", "ocr_max_pixels", "pdf_backend",
        "docling_artifacts_dir", "doc_budget_s", "digitize_pdf_figures",
    )

    def accepts(self, path: Path) -> bool:
        return library("pypdfium2") is not None

    def extract(self, ctx: ExtractContext) -> Iterable[AssetDraft]:
        pdfium = library("pypdfium2")
        if pdfium is None:
            raise RuntimeError('the pdf engine is not installed (pip install -e ".[docs]")')
        backend = str(ctx.settings.get("pdf_backend", "default")).strip().lower()
        if backend == "docling":
            reasons = _docling_blockers(ctx)
            if reasons:
                ctx.logger.warning("the docling backend was not used for %s: %s",
                                   ctx.file.name, "; ".join(reasons))
                yield from _read_default(pdfium, ctx, docling_note="; ".join(reasons))
            else:
                yield from _read_docling(ctx, pdfium)
            return
        if backend in ("mineru", "marker"):
            yield from _read_mineru_marker(backend, pdfium, ctx)
            return
        yield from _read_default(pdfium, ctx)


def _read_default(
    pdfium,
    ctx: ExtractContext,
    docling_note: str | None = None,
    backend_note: str | None = None,
) -> Iterable[AssetDraft]:
    rec = ctx.file
    fh = open(rec.path, "rb")
    try:
        pdf = pdfium.PdfDocument(fh, autoclose=True)
        count = len(pdf)
    except Exception as exc:
        fh.close()
        raise ValueError(f"PDF could not be opened: {type(exc).__name__}: {str(exc)[:160]}") from exc
    try:
        budget = float(ctx.settings.get("doc_budget_s", 300))
        deadline = time.monotonic() + budget
        ocr_left = int(ctx.settings.get("ocr_max_pages", 200)) if ctx.settings.get("ocr", True) else 0
        recognize = ocr.available() if ocr_left else False

        pages: list[Page] = []
        stopped = False
        for index in range(count):
            if time.monotonic() > deadline:
                stopped = True  # a page count from the document is a claim, not a promise
                break
            number = index + 1
            try:
                handle = pdf[index]
                page = Page(number, float(handle.get_width()), float(handle.get_height()))
                page.lines = read_lines(handle.get_textpage(), number, page_width=page.width)
                if sum(len(line.text) for line in page.lines) < MIN_TEXT_CHARS:
                    page.lines = []
                    page.method = "none"
                    if recognize and ocr_left > 0 and time.monotonic() < deadline:
                        ocr_left -= 1
                        page.method = _read_picture(handle, page, ctx) or "none"
                for obj in handle.get_objects(filter=(IMAGE_OBJECT,), max_depth=3):
                    left, bottom, right, top = obj.get_bounds()
                    if right - left >= MIN_FIGURE_PT and top - bottom >= MIN_FIGURE_PT:
                        width, height = obj.get_px_size()
                        page.pictures.append(Picture((left, bottom, right, top), (int(width), int(height)), obj))
            except Exception as exc:
                page = Page(number, 595.0, 842.0, error=f"{type(exc).__name__}: {clip(str(exc), 160)}")
            pages.append(page)

        builder = DocumentBuilder(rec, fmt="pdf")
        if stopped:
            builder.note(f"reading stopped at page {len(pages) + 1} of {count}: the time budget ran out")
        unread = sum(1 for page in pages if page.method == "none")
        running = mark_running_heads(pages)
        levels = heading_levels(pages, body_size(pages))
        _sections(builder, pages, levels)
        time_left = time.monotonic() < deadline
        hmap = _heading_map(pages, levels)
        tables, figures, saved, ruled = _rich(ctx, builder, pages, rec.path, time_left, hmap)

        info = _metadata(pdf, rec.path)
    finally:
        close = getattr(pdf, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass
    info.update({
        "n_pages": count,
        "pages_with_text": sum(1 for page in pages if page.method == "deterministic"),
        "pages_ocr": sum(1 for page in pages if page.method == "ocr"),
        "pages_unread": unread,
        "pages_failed": [page.number for page in pages if page.error][:50],
        "running_heads": running,
        "tables_read": ruled,
        "figures_saved": saved,
        "pdf_backend": "default",
    })
    if docling_note:
        builder.note(f"the docling backend was not used: {clip(docling_note, 200)}")
    if backend_note:
        builder.note(clip(backend_note, 200))
    if unread and not recognize:
        builder.note(f"{unread} page(s) have no text layer and were not read: "
                     f"{clip(ocr.unavailable_reason() if ocr_left else 'text recognition is switched off', 160)}")
    elif unread:
        builder.note(f"{unread} page(s) have no text layer and nothing was read in their picture")
    if info["pages_failed"]:
        builder.note(f"{len(info['pages_failed'])} page(s) could not be read")
    if not ruled:
        if not time_left:
            builder.note("tables were not looked for: no time budget was left for it")
        else:
            builder.note("tables were not looked for: pdfplumber is not installed")
    builder.info = info
    read = [page for page in pages if page.lines]
    full_text = "\n".join(page.text for page in read)
    table_rows_all = [part.extra.get("rows") or [] for part in builder.tables]
    doc_sub = _extract_rf_substrate_specs(full_text)
    doc_sp = _extract_rf_sparam_specs(full_text)
    for t_rows in table_rows_all:
        if doc_sub is None or not doc_sub.get("substrates"):
            t_sub = _extract_rf_substrate_specs("", t_rows)
            if t_sub:
                doc_sub = {**(doc_sub or {}), **t_sub} if doc_sub else t_sub
        if doc_sp is None or any(doc_sp.get(k) is None for k in ("f_min_ghz", "s11_db", "s21_db", "bw_ghz", "il_db")):
            t_sp = _extract_rf_sparam_specs("", t_rows)
            if t_sp:
                merged_sp = dict(doc_sp or {})
                for k, v in t_sp.items():
                    if merged_sp.get(k) is None:
                        merged_sp[k] = v
                doc_sp = merged_sp
    if doc_sub:
        builder.info["substrate_specs"] = doc_sub
        for k in ("substrate_name", "er", "tan_delta", "h_mm"):
            if doc_sub.get(k) is not None:
                builder.info[k] = doc_sub[k]
    if doc_sp:
        builder.info["sparam_specs"] = doc_sp
        for k in ("f_min_ghz", "f_max_ghz", "f0_ghz", "s11_db", "s21_db", "bw_ghz", "il_db"):
            if doc_sp.get(k) is not None:
                builder.info[k] = doc_sp[k]
    if any(page.method == "deterministic" for page in read):
        doc_method = "deterministic"
    elif read:
        doc_method = "ocr"
    else:
        doc_method = "none"
    yield from builder.drafts(
        ctx,
        level=Level.DOCUMENT if read else Level.PARSED,
        method=doc_method,
        tags=["scanned" if any(page.method == "ocr" for page in read) else "text"],
    )
    if read:
        yield from _build_pdf_design_drafts(builder, doc_sub, doc_sp, full_text)


# ------------------------------------------------------------------ structure
def _read_picture(handle: Any, page: Page, ctx: ExtractContext) -> str | None:
    """Render a page with no text layer and read its picture, within the pixel budget.

    The render, not the recognition, is what could eat memory: a page that says
    it is a million points wide is believed only as far as the budget allows,
    and a page too big to render even at the smallest scale stays unread, said
    so. Returns the page's method, or None when nothing was read.
    """
    cap = max(1.0, float(ctx.settings.get("ocr_max_pixels", 20_000_000)))
    scale = OCR_SCALE
    if not (math.isfinite(page.width) and math.isfinite(page.height)):
        return None  # a page size no renderer could hold
    if page.width * scale * page.height * scale > cap:
        scale = max(0.05, (cap / (page.width * page.height)) ** 0.5)
    if page.width * scale * page.height * scale > cap * 4:
        return None  # too big to render even at the smallest scale
    result = ocr.recognize(handle.render(scale=scale).to_pil())
    page.lines = ocr_lines(result, page)
    return "ocr" if page.lines else None


def _sections(builder: DocumentBuilder, pages: list[Page], levels: dict[int, int]) -> None:
    """Running text between headings, cut where the page changes so each part knows its page."""
    stack: list[tuple[int, str]] = []
    for page in pages:
        block: list[Line] = []
        for line in page.lines:
            if line.running:
                continue
            level = levels.get(id(line))
            if level is None:
                block.append(line)
                continue
            _flush(builder, page, block, stack)
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, line.text))
        _flush(builder, page, block, stack)


def _flush(builder: DocumentBuilder, page: Page, block: list[Line], stack: list[tuple[int, str]]) -> None:
    """End the running text under one heading as a section that knows its page and heading path.

    A page can hold several sections. The first is ``p12``; the others are ``p12.2``, ``p12.3``:
    a locator has to tell sections apart, or the later one would replace the earlier one.
    """
    if not block:
        return
    page.blocks += 1
    sure = [line.confidence for line in block if line.confidence is not None]
    extra = ({"ocr_mean_confidence": round(statistics.fmean(sure), 4),
              "ocr_unsure_lines": sum(1 for value in sure if value < ocr.LOW_CONFIDENCE)}
             if sure else {})
    locator = f"p{page.number}" if page.blocks == 1 else f"p{page.number}.{page.blocks}"
    builder.add_section(
        locator, [title for _level, title in stack], "\n".join(line.text for line in block),
        page=page.number, method=page.method, extra=extra,
    )
    block.clear()


def _heading_map(pages: list[Page], levels: dict[int, int]) -> dict[int, tuple[list[str], list[tuple[float, list[str]]]]]:
    """Per page: ``(carry_over_heading_path, [(line_top_y, heading_path_after_line), ...])``."""
    stack: list[tuple[int, str]] = []
    out: dict[int, tuple[list[str], list[tuple[float, list[str]]]]] = {}
    for page in pages:
        carry = [title for _level, title in stack]
        events: list[tuple[float, list[str]]] = []
        for line in page.lines:
            if line.running:
                continue
            level = levels.get(id(line))
            if level is None:
                continue
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, line.text))
            events.append((line.box[3], [title for _level, title in stack]))
        out[page.number] = (carry, events)
    return out


def _heading_at(
    hmap: dict[int, tuple[list[str], list[tuple[float, list[str]]]]] | None,
    page_number: int,
    top_y: float,
) -> list[str]:
    if not hmap:
        return []
    entry = hmap.get(page_number)
    if entry is None:
        return []
    carry, events = entry
    current = carry
    for line_top, path in events:
        if line_top >= top_y - 2.0:
            current = path
    return list(current)


def _normalize_booktabs_rows(rows: list[list[Any]]) -> list[list[str]]:
    """Drop all-empty spacer columns and expand ``\\n``-stacked booktabs data rows."""
    raw = [[str(c).strip() if c is not None else "" for c in row] for row in rows if any(c and str(c).strip() for c in row)]
    if not raw:
        return []
    max_cols = max(len(r) for r in raw)
    padded = [r + [""] * (max_cols - len(r)) for r in raw]
    keep_cols = [c for c in range(max_cols) if any(r[c] for r in padded)]
    if not keep_cols:
        return []
    compact = [[r[c] for c in keep_cols] for r in padded]
    expanded: list[list[str]] = []
    for row in compact:
        splits = [cell.split("\n") if cell else [] for cell in row]
        line_counts = {len(s) for s in splits if s}
        if len(line_counts) == 1:
            k = next(iter(line_counts))
            if k >= 2:
                for i in range(k):
                    expanded.append([s[i].strip() if i < len(s) else "" for s in splits])
                continue
        expanded.append([clean_space(cell) for cell in row])
    return expanded


def _extract_caption_anchored_table(
    sheet: Any,
    page: Page,
    cap_line: Line,
    existing_boxes: list[tuple[float, float, float, float]],
) -> tuple[tuple[float, float, float, float], list[list[str]]] | None:
    """Reconstruct an unruled/rect-ruled table positioned directly beneath a TABLE caption."""
    c_left, c_bot, c_right, c_top = cap_line.box
    # Skip if caption is already within CAPTION_REACH of an extracted table.
    for box in existing_boxes:
        if c_right >= box[0] - 20.0 and c_left <= box[2] + 20.0:
            gap = max(box[1] - c_top, c_bot - box[3], 0.0)
            if gap <= CAPTION_REACH:
                return None

    y0 = max(0.0, page.height - c_bot - 1.0)
    y1 = min(float(sheet.height), y0 + 380.0)
    if y1 - y0 < 16.0:
        return None

    # Constrain crop horizontally to one column when caption sits cleanly in a 2-column half.
    mid_x = page.width * 0.5
    if (c_right - c_left) < 0.55 * page.width:
        if c_right <= mid_x + 12.0:
            x0, x1 = max(0.0, min(c_left, 20.0)), min(float(sheet.width), mid_x + 6.0)
        elif c_left >= mid_x - 12.0:
            x0, x1 = max(0.0, mid_x - 6.0), min(float(sheet.width), max(c_right, page.width - 20.0))
        else:
            x0, x1 = 0.0, float(sheet.width)
    else:
        x0, x1 = 0.0, float(sheet.width)

    try:
        cropped = sheet.crop((x0, y0, x1, y1))
        words = cropped.extract_words(x_tolerance=2.0, y_tolerance=2.5, keep_blank_chars=False)
    except Exception:
        return None
    if not words:
        return None

    words.sort(key=lambda w: (float(w["top"]), float(w["x0"])))
    raw_rows: list[list[dict[str, Any]]] = []
    for w in words:
        w_top = float(w["top"])
        if not raw_rows or abs(w_top - float(raw_rows[-1][0]["top"])) > 3.5:
            raw_rows.append([w])
        else:
            raw_rows[-1].append(w)

    kept_rows: list[list[dict[str, Any]]] = []
    prev_bottom: float | None = None
    for row_words in raw_rows:
        row_words.sort(key=lambda w: float(w["x0"]))
        line_text = clean_space(" ".join(str(w.get("text") or "") for w in row_words))
        if not line_text:
            continue
        r_top = min(float(w["top"]) for w in row_words)
        r_bot = max(float(w["bottom"]) for w in row_words)
        if len(kept_rows) >= 3:
            if _CAPTION.match(line_text) or _NUMBERED.match(line_text):
                break
            if len(line_text) > 75:
                break
            if prev_bottom is not None and (r_top - prev_bottom) > 28.0:
                break
        elif _CAPTION.match(line_text) and len(kept_rows) > 0:
            break
        kept_rows.append(row_words)
        prev_bottom = r_bot

    if len(kept_rows) < 3:
        return None

    # Compute x-coverage intervals across collected rows and split on uncovered gutters >= 7.0 pt.
    spans = sorted(
        (float(w["x0"]), float(w["x1"]))
        for r in kept_rows
        for w in r
    )
    merged: list[list[float]] = []
    for sx0, sx1 in spans:
        if not merged or sx0 > merged[-1][1] + 0.5:
            merged.append([sx0, sx1])
        else:
            merged[-1][1] = max(merged[-1][1], sx1)

    col_bounds: list[tuple[float, float]] = []
    if len(merged) >= 2:
        splits: list[float] = []
        for idx in range(len(merged) - 1):
            gap = merged[idx + 1][0] - merged[idx][1]
            if gap >= 7.0:
                splits.append(0.5 * (merged[idx][1] + merged[idx + 1][0]))
        if splits:
            edges = [x0 - 1.0, *splits, x1 + 1.0]
            col_bounds = [(edges[i], edges[i + 1]) for i in range(len(edges) - 1)]

    ncols = len(col_bounds)
    if not (2 <= ncols <= 12):
        return None

    table_rows: list[list[str]] = []
    for row_words in kept_rows:
        cells = [""] * ncols
        for w in row_words:
            wx_mid = 0.5 * (float(w["x0"]) + float(w["x1"]))
            col_i = ncols - 1
            for idx, (bx0, bx1) in enumerate(col_bounds):
                if bx0 <= wx_mid < bx1:
                    col_i = idx
                    break
            txt = str(w.get("text") or "").strip()
            cells[col_i] = f"{cells[col_i]} {txt}".strip() if cells[col_i] else txt
        if any(cells):
            table_rows.append(cells)

    if len(table_rows) < 3:
        return None
    all_cells = [c for r in table_rows for c in r]
    non_empty = [c for c in all_cells if c]
    if len(non_empty) < 0.50 * len(all_cells):
        return None
    lengths = sorted(len(c) for c in non_empty)
    if lengths[len(lengths) // 2] > 55:
        return None

    tx0 = min(float(w["x0"]) for r in kept_rows for w in r)
    tx1 = max(float(w["x1"]) for r in kept_rows for w in r)
    ty0 = min(float(w["top"]) for r in kept_rows for w in r)
    ty1 = max(float(w["bottom"]) for r in kept_rows for w in r)
    box = (tx0, page.height - ty1, tx1, page.height - ty0)
    if any(_overlap(box, known) > 0.5 for known in existing_boxes):
        return None
    return box, table_rows


def _rich(ctx: ExtractContext, builder: DocumentBuilder, pages: list[Page], path: Path,
          ruled: bool,
          hmap: dict[int, tuple[list[str], list[tuple[float, list[str]]]]] | None = None
          ) -> tuple[int, int, int, bool]:
    """Tables, ruled and unruled, and figures. Returns the counts."""
    plumb = library("pdfplumber") if ruled else None
    plumb_ok = plumb is not None
    tables = figures = saved = 0
    table_boxes: dict[int, list[tuple[float, float, float, float]]] = {}
    if plumb is not None:
        try:
            with plumb.open(str(path)) as document:
                for page in pages:
                    if page.error or page.method != "deterministic" or page.number > len(document.pages):
                        continue
                    try:
                        sheet = document.pages[page.number - 1]
                        found = [(table, False, False) for table in sheet.find_tables()]
                        h_edges = list(getattr(sheet, "horizontal_edges", ()) or ())
                        thin_rects = [
                            rc for rc in (getattr(sheet, "rects", ()) or ())
                            if 0.0 < abs(float(rc.get("bottom", 0.0)) - float(rc.get("top", 0.0))) <= 3.5
                            and abs(float(rc.get("x1", 0.0)) - float(rc.get("x0", 0.0))) >= 28.0
                        ]
                        rect_ys = sorted({round(float(rc.get("top", 0.0)), 1) for rc in thin_rects})
                        if len(h_edges) >= 3:
                            for bt in sheet.find_tables(table_settings=_BOOKTABS):
                                found.append((bt, True, True))
                        if len(rect_ys) >= 2:
                            bt_rect_cfg = {
                                **_BOOKTABS,
                                "horizontal_strategy": "explicit",
                                "explicit_horizontal_lines": rect_ys,
                            }
                            for bt in sheet.find_tables(table_settings=bt_rect_cfg):
                                found.append((bt, True, True))
                        if sum(line.gaps for line in page.lines) >= MIN_TABULAR_GAPS:
                            # Columns set with nothing drawn around them: found where the words line up.
                            found += [(table, True, False) for table in sheet.find_tables(table_settings=_UNRULED)]
                    except Exception as exc:
                        builder.note(f"tables on page {page.number} could not be read: {type(exc).__name__}")
                        continue
                    order = 0
                    all_h_rules = [*h_edges, *thin_rects]
                    for table, unruled, is_booktabs in found:
                        x0, top, x1, bottom = table.bbox
                        if is_booktabs:
                            # Expand x-span to enclosing horizontal rules so rightmost header text is never clipped.
                            rx0, rx1 = x0, x1
                            for e in all_h_rules:
                                ey = float(e.get("top", 0.0))
                                if top - 6.0 <= ey <= bottom + 6.0 and (float(e["x1"]) - float(e["x0"])) >= 0.6 * (x1 - x0):
                                    rx0 = min(rx0, float(e["x0"]))
                                    rx1 = max(rx1, float(e["x1"]))
                            if rx0 < x0 - 1.0 or rx1 > x1 + 1.0:
                                cropped = sheet.crop((rx0, max(0.0, top - 2.0), rx1, min(sheet.height, bottom + 2.0)))
                                re_found = cropped.find_tables(table_settings=_BOOKTABS)
                                if re_found:
                                    table = re_found[0]
                                    x0, top, x1, bottom = table.bbox
                            raw_rows = table.extract() or []
                            rows = _normalize_booktabs_rows(raw_rows)
                        else:
                            rows = [[cell for cell in row] for row in (table.extract() or []) if any(cell for cell in row)]
                        if not _is_table(rows, unruled):
                            continue
                        box = (x0, page.height - bottom, x1, page.height - top)
                        if any(_overlap(box, known) > 0.5 for known in table_boxes.get(page.number, [])):
                            continue  # the same table, found again another way
                        order += 1
                        table_boxes.setdefault(page.number, []).append(box)
                        cap = _caption_near(page, box, kind="table")
                        t_fields: dict[str, Any] = {"bbox": [round(value, 1) for value in box], "ruled": not unruled}
                        t_sub = _extract_rf_substrate_specs(cap or "", rows)
                        t_sp = _extract_rf_sparam_specs(cap or "", rows)
                        if t_sub:
                            t_fields["substrate_specs"] = t_sub
                        if t_sp:
                            t_fields["sparam_specs"] = t_sp
                        builder.add_table(f"p{page.number}:t{order}", rows, page=page.number,
                                          caption=cap,
                                          fields=t_fields,
                                          heading_path=_heading_at(hmap, page.number, box[3]))
                        tables += 1
                    # Caption-anchored fallback for unruled / thin-rect tables missed by pdfplumber.
                    existing = table_boxes.setdefault(page.number, [])
                    for cap_line in page.lines:
                        if cap_line.running or not _TABLE_CAPTION.match(cap_line.text):
                            continue
                        if len(cap_line.text) > 400:
                            continue
                        anchored = _extract_caption_anchored_table(sheet, page, cap_line, existing)
                        if anchored is None:
                            continue
                        box, rows = anchored
                        order += 1
                        existing.append(box)
                        cap_text = _expand_caption(page, cap_line, box)
                        t_fields = {
                            "bbox": [round(value, 1) for value in box],
                            "ruled": False,
                            "extraction": "caption_anchored",
                        }
                        t_sub = _extract_rf_substrate_specs(cap_text, rows)
                        t_sp = _extract_rf_sparam_specs(cap_text, rows)
                        if t_sub:
                            t_fields["substrate_specs"] = t_sub
                        if t_sp:
                            t_fields["sparam_specs"] = t_sp
                        builder.add_table(
                            f"p{page.number}:t{order}",
                            rows,
                            page=page.number,
                            caption=cap_text,
                            fields=t_fields,
                            heading_path=_heading_at(hmap, page.number, box[3]),
                        )
                        tables += 1
        except Exception as exc:
            plumb_ok = False
            builder.note(f"tables could not be read (pdfplumber failed to open file): {type(exc).__name__}")

    from ..config import _coerce_bool

    raw_digitize = ctx.settings.get("digitize_pdf_figures", False)
    digitize_opt = False if raw_digitize is None else _coerce_bool("ingest.digitize_pdf_figures", raw_digitize)
    figures = saved = 0
    for page in pages:
        order = 0
        matched_captions: set[str] = set()
        page_curves: dict[str, Any] | None = None
        for picture in page.pictures:
            box, (width, height) = picture.box, picture.pixels
            area = (box[2] - box[0]) * (box[3] - box[1])
            if area > 0.9 * page.width * page.height:
                continue  # the page itself is a picture: it was read as text, or left unread
            if any(_overlap(box, ruled_box) > 0.8 for ruled_box in table_boxes.get(page.number, [])):
                continue
            order += 1
            kept = None
            if saved < MAX_SAVED_FIGURES and 0 < width * height <= MAX_IMAGE_PIXELS:
                kept = _save_picture(ctx, page.number, order, picture)
                saved += kept is not None
            caption = _caption_near(page, box, kind="figure")
            if caption:
                matched_captions.add(caption)
            hpath = _heading_at(hmap, page.number, box[3])
            fig_fields: dict[str, Any] = {"bbox": [round(value, 1) for value in box], "pixels": [width, height], "image": kept}
            hints = _extract_rf_figure_hints(" ".join(piece for piece in (caption, *hpath) if piece))
            if hints is not None:
                fig_fields["rf_figure_hints"] = hints
            if digitize_opt:
                if page_curves is None:
                    try:
                        page_curves = extract_pdf_figure_curves(path, page_no=page.number)
                    except Exception as exc:
                        page_curves = {"available": False, "reason": str(exc)}
                fig_fields["curve_extraction"] = page_curves
            builder.add_figure(
                f"p{page.number}:f{order}", caption=caption, page=page.number,
                fields=fig_fields,
                heading_path=hpath,
            )
            figures += 1
        # Vector-plot caption fallback: emit figure assets when IEEE vector figures have no raster image.
        for line in page.lines:
            if line.running or not _FIG_CAPTION.match(line.text):
                continue
            cap_text = _expand_caption(page, line, box=None)
            if cap_text in matched_captions or any(line.text in mc for mc in matched_captions):
                continue
            matched_captions.add(cap_text)
            order += 1
            hpath = _heading_at(hmap, page.number, line.box[3])
            fig_fields = {
                "bbox": [round(value, 1) for value in line.box],
                "image": None,
                "vector_plot": True,
            }
            hints = _extract_rf_figure_hints(" ".join(piece for piece in (cap_text, *hpath) if piece))
            if hints is not None:
                fig_fields["rf_figure_hints"] = hints
            if digitize_opt:
                if page_curves is None:
                    try:
                        page_curves = extract_pdf_figure_curves(path, page_no=page.number)
                    except Exception as exc:
                        page_curves = {"available": False, "reason": str(exc)}
                fig_fields["curve_extraction"] = page_curves
            builder.add_figure(
                f"p{page.number}:f{order}", caption=cap_text, page=page.number,
                fields=fig_fields,
                heading_path=hpath,
            )
            figures += 1
    return tables, figures, saved, plumb_ok


def _is_table(rows: list[list[Any]], unruled: bool) -> bool:
    """Whether rows of cells are a table, and not a ruled box or a two-column page mistaken for one."""
    width = max((len(row) for row in rows), default=0)
    cells = [str(cell).strip() if cell is not None else "" for row in rows for cell in row]
    if len(rows) < (3 if unruled else 2) or not 2 <= width <= (12 if unruled else 60):
        return False
    fill_req = 0.6 if unruled else 0.5
    if sum(1 for cell in cells if cell) < fill_req * len(cells):
        return False
    if unruled:
        lengths = sorted(len(cell) for cell in cells if cell)
        widths = [sum(1 for cell in row if cell is not None and str(cell).strip()) for row in rows]
        # Allow IEEE booktabs tables with sparse/merged header row (row 0) as long as data rows align.
        data_widths = widths[1:] if len(rows) >= 3 and widths[0] >= 1 else widths
        if not lengths or lengths[len(lengths) // 2] > 40 or min(data_widths) < 2 or max(data_widths) - min(data_widths) > 1:
            return False
    return True


def _expand_caption(
    page: Page,
    anchor: Line,
    box: tuple[float, float, float, float] | None,
) -> str:
    """Collect up to 3 continuation lines directly beneath a caption line."""
    parts = [anchor.text]
    prev = anchor
    cap_above = box is not None and prev.box[1] >= box[3] - 2.0
    col_left, col_right = anchor.box[0] - 40.0, anchor.box[2] + 40.0
    if box is not None:
        col_left = min(col_left, box[0] - 25.0)
        col_right = max(col_right, box[2] + 25.0)
    cands = sorted(
        (ln for ln in page.lines if ln is not anchor and not ln.running and not ln.spaced),
        key=lambda ln: (-ln.box[3], ln.box[0]),
    )
    for _step in range(3):
        next_ln: Line | None = None
        for ln in cands:
            if ln.box[3] >= prev.box[1] + 1.0:
                continue
            gap = prev.box[1] - ln.box[3]
            if gap > max(16.0, 2.2 * anchor.size):
                break
            if ln.box[2] < col_left or ln.box[0] > col_right:
                continue
            if abs(ln.size - anchor.size) > 1.8:
                continue
            if _CAPTION.match(ln.text) or _NUMBERED.match(ln.text):
                continue
            if cap_above and box is not None and ln.box[1] < box[3] - 2.0:
                continue
            if box is not None and _overlap(ln.box, box) > 0.25:
                continue
            next_ln = ln
            break
        if next_ln is None:
            break
        # Heuristic: avoid pulling ordinary running body sentences into a short title-style caption.
        if len(anchor.text) <= 20 and len(next_ln.text) > 90:
            break
        if _SENTENCE_END.search(prev.text) and len(prev.text) > 25:
            break
        parts.append(next_ln.text)
        prev = next_ln
    return clip(" ".join(parts), 400)


def _caption_near(
    page: Page,
    box: tuple[float, float, float, float],
    *,
    kind: str | None = None,
) -> str | None:
    """The caption-like line (with continuation lines) just above or below a box on the same page."""
    pat = _TABLE_CAPTION if kind == "table" else (_FIG_CAPTION if kind == "figure" else _CAPTION)
    best: tuple[float, Line] | None = None
    for line in page.lines:
        left, bottom, right, top = line.box
        if not pat.match(line.text) or len(line.text) > 400:
            continue
        if right < box[0] - 20 or left > box[2] + 20:
            continue
        gap = max(box[1] - top, bottom - box[3], 0.0)
        if gap <= CAPTION_REACH and (best is None or gap < best[0]):
            best = (gap, line)
    if best is None and kind is not None:
        return None
    return _expand_caption(page, best[1], box) if best else None


def _overlap(a: tuple[float, ...], b: tuple[float, ...]) -> float:
    """How much of the first box lies inside the second."""
    width = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    height = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    area = (a[2] - a[0]) * (a[3] - a[1])
    return width * height / area if area > 0 else 0.0


def _save_picture(ctx: ExtractContext, number: int, order: int, picture: Picture) -> str | None:
    """Keep a copy of a figure under the library, as it was stored when that is possible."""
    try:
        filters = [str(name) for name in (picture.obj.get_filters() or [])]
        if len(filters) == 1 and filters[0] in ("DCTDecode", "JPXDecode"):
            suffix = ".jpg" if filters[0] == "DCTDecode" else ".jp2"
            return ctx.save_derived(f"figures/p{number}-{order}{suffix}", picture.obj.get_data())
        buffer = io.BytesIO()
        picture.obj.get_bitmap().to_pil().save(buffer, format="PNG")
        return ctx.save_derived(f"figures/p{number}-{order}.png", buffer.getvalue())
    except Exception:
        return None


def _metadata(pdf, path: Path) -> dict[str, Any]:
    try:
        raw = dict(pdf.get_metadata_dict())
    except Exception:
        raw = {}
    out: dict[str, Any] = {}
    for source, target in (("Title", "title"), ("Author", "author"), ("Subject", "subject"),
                           ("Creator", "creator"), ("Producer", "producer")):
        value = clean_space(str(raw.get(source) or ""))
        if value and not re.search(r"[\x00-\x08\x0e-\x1f]", value):
            out[target] = value[:300]
    keywords = [item.strip() for item in re.split(r"[;,]", str(raw.get("Keywords") or "")) if item.strip()]
    if keywords:
        out["keywords"] = keywords[:40]
    for source, target in (("CreationDate", "created"), ("ModDate", "modified")):
        match = _DATE.search(str(raw.get(source) or ""))
        if match:
            out[target] = "-".join(match.groups())
    bookmarks = _bookmarks(path)
    if bookmarks:
        out["bookmarks"] = bookmarks
    return out


def _bookmarks(path: Path) -> list[dict[str, Any]]:
    """The document's own bookmarks and the pages they point to, when it has any."""
    pypdf = library("pypdf")
    if pypdf is None:
        return []
    try:
        reader = pypdf.PdfReader(str(path))
        entries: list[dict[str, Any]] = []

        def walk(items: Any, depth: int) -> None:
            for item in items:
                if isinstance(item, list):
                    walk(item, depth + 1)
                elif len(entries) < 400:
                    try:
                        page = reader.get_destination_page_number(item) + 1
                    except Exception:
                        page = None
                    entries.append({"title": clip(item.get("/Title", ""), 200), "level": depth, "page": page})

        walk(reader.outline, 0)
        return entries
    except Exception:
        return []


# ------------------------------------------------------------------ docling backend


def _docling_modules():
    """The three docling modules the backend reads through, or None when the extra is incomplete."""
    converter = library("docling.document_converter")
    options = library("docling.datamodel.pipeline_options")
    base = library("docling.datamodel.base_models")
    return (converter, options, base) if converter and options and base else None


def _docling_blockers(ctx: ExtractContext) -> list[str]:
    """Every reason the docling backend cannot run, in the order it checks for them.

    All three are checked even when the first has failed, so one warning can
    name everything the setup still needs.
    """
    reasons: list[str] = []
    where = str(ctx.settings.get("docling_artifacts_dir", "")).strip()
    if not where:
        reasons.append("no folder of model artifacts is set (the docling_artifacts_dir setting)")
    elif not Path(where).is_dir():
        reasons.append("the folder of model artifacts named by docling_artifacts_dir does not exist")
    if _docling_modules() is None:
        reasons.append('the docling package is not installed (pip install -e ".[docling]")')
    return reasons


_DOCLING_CACHE: dict[tuple[str, bool, float], Any] = {}
_DOCLING_CACHE_MAX = 4
_DOCLING_LOCK = threading.Lock()


def _get_docling_converter(converter_mod, options_mod, base_mod, artifacts_dir: str,
                           do_ocr: bool, timeout_s: float):
    """Build or reuse a cached Docling DocumentConverter for the given settings."""
    key = (artifacts_dir, do_ocr, timeout_s)
    with _DOCLING_LOCK:
        cached = _DOCLING_CACHE.get(key)
        if cached is not None:
            return cached
        options = options_mod.PdfPipelineOptions()
        options.artifacts_path = Path(artifacts_dir)
        options.enable_remote_services = False
        options.allow_external_assets = False
        options.generate_page_images = False
        options.generate_picture_images = False
        options.do_ocr = do_ocr
        if hasattr(options, "document_timeout"):
            options.document_timeout = timeout_s
        structure = getattr(options, "table_structure_options", None)
        if structure is not None and hasattr(options_mod, "TableFormerMode"):
            structure.mode = options_mod.TableFormerMode.ACCURATE
        converter = converter_mod.DocumentConverter(format_options={
            base_mod.InputFormat.PDF: converter_mod.PdfFormatOption(pipeline_options=options),
        })
        while len(_DOCLING_CACHE) >= _DOCLING_CACHE_MAX:
            _DOCLING_CACHE.pop(next(iter(_DOCLING_CACHE)))
        _DOCLING_CACHE[key] = converter
        return converter


def _read_docling(ctx: ExtractContext, pdfium) -> Iterable[AssetDraft]:
    """Read a PDF through IBM Docling and pour the result into the same builder.

    The models Docling runs are local: the artifacts folder is given to it
    explicitly, its remote-service and external-asset switches are off, and the
    pipeline is built for PDF only, so nothing is fetched and nothing is
    downloaded. If conversion fails anyway, the default reader takes the file
    and the reason is said on the document, once.
    """
    try:
        builder, info = _docling_document(ctx)
    except Exception as exc:
        reason = f"conversion failed: {type(exc).__name__}: {clip(str(exc), 160)}"
        ctx.logger.warning("docling could not read %s: %s", ctx.file.name, reason)
        yield from _read_default(pdfium, ctx, docling_note=reason)
        return
    builder.info = info
    yield from builder.drafts(
        ctx, level=Level.DOCUMENT if builder.parts else Level.PARSED, method="tool",
        tags=["text", "docling"],
    )


def _docling_document(ctx: ExtractContext) -> tuple[DocumentBuilder, dict[str, Any]]:
    """Run the Docling pipeline and assemble its reading order into document parts."""
    converter_mod, options_mod, base_mod = _docling_modules()
    assert converter_mod and options_mod and base_mod  # the guard checked this before calling
    artifacts_dir = str(ctx.settings.get("docling_artifacts_dir", "")).strip()
    from ..config import _coerce_bool

    raw_ocr = ctx.settings.get("ocr", True)
    do_ocr = True if raw_ocr is None else _coerce_bool("ingest.ocr", raw_ocr)
    timeout_s = float(ctx.settings.get("doc_budget_s", 300))
    converter = _get_docling_converter(converter_mod, options_mod, base_mod, artifacts_dir, do_ocr, timeout_s)
    result = converter.convert(str(ctx.file.path))
    status = getattr(result, "status", "")
    if getattr(base_mod, "ConversionStatus", None) is not None and status == base_mod.ConversionStatus.FAILURE:
        errors = "; ".join(_error_message(error) for error in list(getattr(result, "errors", []))[:3])
        raise RuntimeError(errors or "the conversion reported failure")
    doc = result.document
    builder = DocumentBuilder(ctx.file, fmt="pdf")
    info: dict[str, Any] = {
        "n_pages": len(getattr(doc, "pages", {}) or {}),
        "pdf_backend": "docling",
        "docling_status": str(getattr(status, "name", status) or "unknown"),
    }
    errors = [_error_message(error) for error in list(getattr(result, "errors", []))[:10]]
    if errors:
        info["docling_errors"] = errors
    if getattr(status, "name", status) and getattr(base_mod, "ConversionStatus", None) is not None \
            and status != base_mod.ConversionStatus.SUCCESS:
        builder.note(f"the conversion finished partly: {info['docling_status']}")
    builder.note("figures are recorded by position only: this backend does not render pictures")
    _docling_parts(builder, info, doc)
    return builder, info


def _error_message(error: Any) -> str:
    return clip(getattr(error, "message", None) or str(error), 200)


def _docling_page(item: Any) -> int | None:
    """The page an item was found on, from the first provenance it carries."""
    for provenance in list(getattr(item, "prov", None) or []):
        page = getattr(provenance, "page_no", None)
        if page:
            return int(page)
    return None


def _docling_parts(builder: DocumentBuilder, info: dict[str, Any], doc: Any) -> None:
    """The items of a Docling document, in its reading order, as sections, tables and figures.

    Docling states no heading levels, so each section header opens a section of
    its own and the outline is the headers in the order they come. A formula is
    kept as a section of its own with its LaTeX as the text. A caption goes to
    the table or figure that follows it, which is where Docling puts it.
    """
    heading: list[str] = []
    block: list[str] = []
    block_page: int | None = None
    sections: Counter = Counter()  # sections and formulas seen per page, for their locators
    tables: Counter = Counter()
    figures: Counter = Counter()
    order = 0
    caption = None
    pages = getattr(doc, "pages", {}) or {}
    for entry in doc.iterate_items():
        # Docling 2.x yields (item, level) tuples; accept bare items too.
        item = entry[0] if isinstance(entry, tuple) else entry
        order += 1
        label = str(getattr(item, "label", "") or "").rsplit(".", 1)[-1]
        page = _docling_page(item)
        if label in ("FORMULA",):
            _flush_block(builder, block, block_page, sections, heading)
            block_page = None
            latex = clip(getattr(item, "orig", None) or getattr(item, "text", "") or "", 400)
            sections[page] += 1
            number = sections[page]
            locator = (f"p{page}" if number == 1 and page is not None else
                       f"p{page}.{number}" if page is not None else f"d{order}")
            builder.add_section(locator, heading, latex, page=page, extra={"formula": latex})
            caption = None
        elif label in ("SECTION_HEADER",):
            _flush_block(builder, block, block_page, sections, heading)
            block_page = None
            heading = [clip(getattr(item, "text", "") or "", 200)]
            caption = None
        elif label in ("TITLE",):
            _flush_block(builder, block, block_page, sections, heading)
            block_page = None
            title = clip(getattr(item, "text", "") or "", 300)
            if title and not info.get("title"):
                info["title"] = title
            caption = None
        elif label in ("TABLE",):
            _flush_block(builder, block, block_page, sections, heading)
            block_page = None
            data = getattr(item, "data", None)
            rows = [[clip(cell.text) if getattr(cell, "text", None) is not None else ""
                     for cell in row] for row in getattr(data, "grid", []) or []]
            tables[page] += 1
            locator = (f"p{page}:t{tables[page]}" if page is not None else f"t{order}")
            builder.add_table(locator, rows, page=page, caption=caption, fields={
                "n_rows_stated": getattr(data, "num_rows", None),
                "n_cols_stated": getattr(data, "num_cols", None),
            }, heading_path=list(heading))
            caption = None
        elif label in ("PICTURE",):
            _flush_block(builder, block, block_page, sections, heading)
            block_page = None
            figures[page] += 1
            locator = (f"p{page}:f{figures[page]}" if page is not None else f"f{order}")
            fig_fields = {"image": None}
            hints = _extract_rf_figure_hints(" ".join(piece for piece in (caption, *heading) if piece))
            if hints is not None:
                fig_fields["rf_figure_hints"] = hints
            builder.add_figure(locator, caption=caption, page=page, fields=fig_fields,
                               heading_path=list(heading))
            caption = None
        elif label in ("CAPTION",):
            caption = clip(getattr(item, "text", "") or "", 300)
        elif label in ("PAGE_HEADER", "PAGE_FOOTER", "EMPTY", "PAGE_FURNITURE"):
            pass  # running heads: the furniture layer, read and left out
        else:
            text = clip(getattr(item, "text", "") or "")
            if not text:
                continue
            if block and page is not None and block_page is not None and page != block_page:
                _flush_block(builder, block, block_page, sections, heading)
                block_page = None
            if not block:
                block_page = page
            block.append(text)
    _flush_block(builder, block, block_page, sections, heading)
    if not pages:
        builder.note("the document states no page sizes")


def _flush_block(builder: DocumentBuilder, block: list[str], page: int | None,
                 sections: Counter, heading: list[str]) -> None:
    """The running text gathered since the last heading or page change, as one section."""
    if not block:
        return
    sections[page] += 1
    number = sections[page]
    locator = f"p{page}" if page is not None else f"doc{number}"
    if number > 1 and page is not None:
        locator = f"p{page}.{number}"
    builder.add_section(locator, heading, "\n".join(block), page=page)
    block.clear()


def _read_mineru_marker(backend: str, pdfium, ctx: ExtractContext) -> Iterable[AssetDraft]:
    """Read a PDF through the opt-in MinerU or Marker CLI bridge, falling back cleanly."""
    from .mineru_marker import MinerUMarkerBridge

    bridge = MinerUMarkerBridge(backend=backend)
    if not bridge.is_available():
        reason = f"the {backend} backend was not used: CLI not installed or not on PATH"
        ctx.logger.warning("%s for %s", reason, ctx.file.name)
        yield from _read_default(pdfium, ctx, backend_note=reason)
        return
    try:
        timeout_s = int(float(ctx.settings.get("doc_budget_s", 300)))
        md_text = bridge.convert_pdf_to_markdown(ctx.file.path, ctx.work_dir, timeout_s=timeout_s)
        drafts = bridge.parse_markdown_to_drafts(md_text, ctx, method="tool")
    except Exception as exc:
        reason = f"the {backend} backend failed: {type(exc).__name__}: {clip(str(exc), 160)}"
        ctx.logger.warning("%s for %s", reason, ctx.file.name)
        yield from _read_default(pdfium, ctx, backend_note=reason)
        return
    yield from drafts


def extract_pdf_figure_curves(
    pdf_path: str | Path,
    *,
    page_no: int | None = None,
    param: str = "S11",
    trace_color: str = "auto",
    n_points: int = 101,
    fallback_axes: tuple[float, float, float, float] | None = None,
) -> dict[str, Any]:
    """Bridge PDF embedded/rendered figures into ``plot_digitizer.digitize_image_auto``.

    Optional ``pypdfium2`` and ``Pillow`` are strictly lazy-imported. When missing,
    returns ``available=False`` honestly without raising.
    """
    import tempfile

    base: dict[str, Any] = {
        "available": False,
        "source": str(pdf_path),
        "figures": [],
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }
    target = Path(pdf_path)
    if not target.is_file():
        return {**base, "reason": f"pdf not found: {target.name}"}
    try:
        pdfium = import_module("pypdfium2")
        from PIL import Image  # noqa: F401
    except ImportError as exc:
        return {**base, "reason": f"optional dependency unavailable: {exc}"}

    from ..plot_digitizer import digitize_image_auto

    results: list[dict[str, Any]] = []
    fh = open(target, "rb")
    try:
        doc = pdfium.PdfDocument(fh, autoclose=True)
    except Exception:
        fh.close()
        raise
    try:
        total_pages = len(doc)
        if page_no is not None:
            idx_list = [page_no - 1] if 1 <= page_no <= total_pages else []
        else:
            idx_list = list(range(total_pages))
        with tempfile.TemporaryDirectory() as td:
            for p_idx in idx_list:
                page = doc[p_idx]
                bitmap = page.render(scale=OCR_SCALE)
                pil_img = bitmap.to_pil()
                img_path = Path(td) / f"page_{p_idx + 1}.png"
                pil_img.save(img_path)
                try:
                    dig = digitize_image_auto(
                        img_path,
                        param=param,
                        trace_color=trace_color,
                        n_points=n_points,
                        fallback_axes=fallback_axes,
                    )
                    results.append({"page_no": p_idx + 1, "digitized": dig})
                except ValueError as exc:
                    results.append({"page_no": p_idx + 1, "error": str(exc)})
                finally:
                    page.close()
    finally:
        doc.close()

    return {
        "available": True,
        "source": target.name,
        "figures": results,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }
