"""Golden E2E matrix and 5-mode fuzz resilience suite for ALL built-in connectors.

Every connector registered in ``design_kb.connectors.BUILTIN`` is exercised with:

1. A realistic, real-dialect synthetic fixture ingested through the full pipeline:
   fixture -> ``Ingestor.scan(root)`` -> SQLite ``Store`` -> ``run_search(...)``
   -> ``verify_citations(...)`` (for text-bearing parsed assets) or provenance
   verification via ``files`` links (for binary/catalog/optional-degraded assets).
2. A 5-mode fuzz resilience suite:
   - corrupt binary bytes with NULs
   - truncated mid-header / mid-record input
   - zero-byte empty file
   - hostile path and filename (spaces, CJK Unicode, brackets, parentheses, apostrophe)
   - huge malformed single line (200 KB without newline)
"""

from __future__ import annotations

import io
import json
import math
import struct
import tarfile
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from design_kb.citations import verify_citations
from design_kb.config import IngestSettings, RootConfig
from design_kb.connectors import BUILTIN, default_registry
from design_kb.contracts import ExtractContext, FileRecord, Level
from design_kb.pipeline import Ingestor
from design_kb.search import SearchQuery, run_search
from design_kb.store import Store

try:
    import pdfkit
except ImportError:  # pragma: no cover
    pdfkit = None


# ---------------------------------------------------------------------------
# Helpers for synthetic fixtures
# ---------------------------------------------------------------------------

def _write_text(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _write_bytes(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _has_module(name: str) -> bool:
    import importlib.util

    try:
        return importlib.util.find_spec(name) is not None
    except Exception:
        return False


def _gds_record(rtype: int, dtype: int, payload: bytes = b"") -> bytes:
    if len(payload) % 2:
        payload += b"\x00"
    return struct.pack(">HBB", 4 + len(payload), rtype, dtype) + payload


def _gds_real8(value: float) -> bytes:
    if value == 0:
        return b"\x00" * 8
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


def _build_gds(path: Path, libname: str, cellname: str) -> Path:
    dates = bytes(24)
    pts = [(0, 0), (1000, 0), (1000, 500), (0, 500), (0, 0)]
    xy = _gds_record(0x10, 0x03, b"".join(struct.pack(">ii", *p) for p in pts))
    data = (
        _gds_record(0x00, 0x02, struct.pack(">h", 600))
        + _gds_record(0x01, 0x02, dates)
        + _gds_record(0x02, 0x07, libname.encode("ascii"))
        + _gds_record(0x03, 0x06, _gds_real8(0.001) + _gds_real8(1e-9))
        + _gds_record(0x05, 0x02, dates)
        + _gds_record(0x06, 0x07, cellname.encode("ascii"))
        + _gds_record(0x08, 0x00)
        + _gds_record(0x0D, 0x02, struct.pack(">h", 1))
        + _gds_record(0x0E, 0x02, struct.pack(">h", 0))
        + xy
        + _gds_record(0x11, 0x00)
        + _gds_record(0x07, 0x00)
        + _gds_record(0x04, 0x00)
    )
    return _write_bytes(path, data)


def _build_touchstone_v2(token: str) -> str:
    return (
        f"! {token} two-port bandpass filter\n"
        "[Version] 2.0\n"
        "# GHz S DB R 50\n"
        "[Number of Ports] 2\n"
        "[Two-Port Data Order] 21_12\n"
        "[Number of Frequencies] 3\n"
        "[Network Data]\n"
        "2.30 -12.0 -15.0 -1.2 -40.0 -1.2 -40.0 -12.0 -15.0\n"
        "2.40 -24.0 -20.0 -0.5 -50.0 -0.5 -50.0 -24.0 -20.0\n"
        "2.50 -14.0 -18.0 -1.0 -42.0 -1.0 -42.0 -14.0 -18.0\n"
        "[End]\n"
    )


def _build_ffd(token: str) -> str:
    lines = [
        f"! {token}",
        "0 180 19",
        "0 90 2",
        "Frequencies 1",
        "Frequency 2.45e9",
        "AcceptedPower 1.0",
    ]
    for i in range(19):
        th = i * 10.0
        gain_db = -((th / 45.0) ** 2)
        e_theta = math.pow(10.0, gain_db / 20.0) * 5.0
        e_phi = e_theta * 0.1
        for _ph in (0.0, 90.0):
            lines.append(f"{e_theta:.6f} 0.0 {e_phi:.6f} 0.0")
    return "\n".join(lines) + "\n"


def _build_ipc356(token: str) -> str:
    def rec(pad_type: str, net: str, ref: str, pin: str, hole: str = "D0000") -> str:
        return (
            f"3{pad_type}7{net:<14}   {ref:<6}-{pin:<4} {hole}PA00"
            "X+0100000Y+0100000X+000Y+000R000 S0      "
        )

    return "\n".join([
        "C  IPC-D-356A Netlist",
        f"P  JOB {token}",
        "P  UNITS CUST 1",
        "P  REV 01",
        rec("1", "GND", "R1", "1", "D0080"),
        rec("2", "RFIN", "C1", "1"),
        rec("2", "GND", "C1", "2"),
        "9",
    ]) + "\n"


def _build_odb_archive(path: Path, token: str) -> Path:
    files = {
        f"{token}/misc/info": f"ODB++ Job 1.1\nJOB  {token}\nUNITS MM\n",
        f"{token}/steps/pcb/profile": "OBJ VG 0 0 4000000\n",
        f"{token}/steps/pcb/eda/data": "NET 0 1 GND\n",
        f"{token}/steps/pcb/layers/top/features": "OBJ VG 0 0\n5000 5000 r200\n",
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        for name, body in files.items():
            zf.writestr(name, body)
    return path


def _build_minimal_pdf(path: Path, token: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if pdfkit is not None:
        return pdfkit.build_pdf(
            path,
            [
                pdfkit.PdfPage(
                    text=[
                        pdfkit.Text(72, 720, f"Title {token}", size=16, bold=True),
                        pdfkit.Text(72, 680, f"RF filter specification {token} at 2.4 GHz."),
                    ]
                )
            ],
            title=f"Spec {token}",
        )
    # Minimal hand-crafted PDF 1.4 fallback when reportlab is unavailable.
    stream = f"BT /F1 12 Tf 72 720 Td ({token} specification) Tj ET".encode("latin1")
    objs = [
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >> endobj\n",
        f"4 0 obj << /Length {len(stream)} >> stream\n".encode("ascii") + stream + b"\nendstream endobj\n",
        b"5 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n",
    ]
    buf = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objs:
        offsets.append(len(buf))
        buf.extend(obj)
    xref = len(buf)
    buf.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.extend(
        f"trailer << /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode("ascii")
    )
    return _write_bytes(path, bytes(buf))


def _build_epub(path: Path, token: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    chapter = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Chapter 1</title></head>'
        f"<body><h1>Chapter 1 {token}</h1><p>Wilkinson divider notes for {token}.</p></body></html>"
    )
    package = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="id">'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
        f"<dc:title>Book {token}</dc:title><dc:language>en</dc:language></metadata>"
        '<manifest><item id="c1" href="text/ch1.xhtml" media-type="application/xhtml+xml"/></manifest>'
        '<spine><itemref idref="c1"/></spine></package>'
    )
    container = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
        '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>'
        "</rootfiles></container>"
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zf.writestr("META-INF/container.xml", container)
        zf.writestr("OEBPS/content.opf", package)
        zf.writestr("OEBPS/text/ch1.xhtml", chapter)
    return path


def _build_docx(path: Path, token: str) -> Path:
    if _has_module("docx"):
        from docx import Document

        doc = Document()
        doc.core_properties.title = f"Docx {token}"
        doc.add_heading(f"Design Report {token}", 0)
        doc.add_paragraph(f"Return loss measured for {token} is below -18 dB.")
        path.parent.mkdir(parents=True, exist_ok=True)
        doc.save(str(path))
        return path
    return _write_bytes(path, b"PK\x03\x04placeholder")


def _build_pptx(path: Path, token: str) -> Path:
    if _has_module("pptx"):
        from pptx import Presentation

        deck = Presentation()
        deck.core_properties.title = f"Deck {token}"
        slide = deck.slides.add_slide(deck.slide_layouts[1])
        slide.shapes.title.text = f"Slide {token}"
        slide.shapes.placeholders[1].text_frame.text = f"Overview of {token} filter."
        path.parent.mkdir(parents=True, exist_ok=True)
        deck.save(str(path))
        return path
    return _write_bytes(path, b"PK\x03\x04placeholder")


def _build_xlsx(path: Path, token: str) -> Path:
    if _has_module("openpyxl"):
        import openpyxl

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Metrics"
        ws.append(["Tag", "FreqGHz", "S11dB"])
        ws.append([token, 2.4, -19.5])
        path.parent.mkdir(parents=True, exist_ok=True)
        wb.save(str(path))
        return path
    return _write_bytes(path, b"PK\x03\x04placeholder")


def _build_png(path: Path) -> Path:
    if _has_module("PIL"):
        from PIL import Image

        path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (64, 48), (40, 100, 180)).save(str(path), format="PNG")
        return path
    # Minimal 1x1 PNG header bytes fallback.
    return _write_bytes(
        path,
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde",
    )


def _build_npy(path: Path) -> Path:
    if _has_module("numpy"):
        import numpy as np

        path.parent.mkdir(parents=True, exist_ok=True)
        np.save(str(path), np.array([1.0, 2.0, 3.0, 4.0], dtype=np.float32))
        return path
    return _write_bytes(path, b"\x93NUMPY\x01\x00placeholder")


def _build_zip(path: Path, token: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(f"inner_{token}.md", f"# Archive {token}\n\nPacked markdown content for {token}.\n")
    return path


def _build_tar_gz(path: Path, token: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = f"# Tarball {token}\n\nPacked tar content for {token}.\n".encode()
    with tarfile.open(path, "w:gz") as tf:
        info = tarfile.TarInfo(name=f"inner_{token}.md")
        info.size = len(payload)
        tf.addfile(info, io.BytesIO(payload))
    return path


# ---------------------------------------------------------------------------
# Golden case definitions (all 40 built-in connectors)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class GoldenCase:
    connector_id: str
    token: str
    build: Callable[[Path], Path]
    fuzz_name: str
    text_citation: bool = True
    optional_deps: tuple[str, ...] = ()
    is_container: bool = False
    allow_catalog_fallback: bool = False
    truncate_bytes: int = 32


def _make_rfauto_run(root: Path, tok: str) -> Path:
    run_dir = root / f"run_{tok}"
    run_dir.mkdir(parents=True, exist_ok=True)
    _write_text(
        run_dir / "meta.json",
        json.dumps(
            {
                "run_id": tok,
                "schema_version": 1,
                "plugin_version": "schema1",
                "package_version": "0.14.0",
                "git_sha": "abc1234",
                "aedt_version": "fake",
                "ads_version": "n/a",
                "timestamp": "2026-11-20T03:00:00+00:00",
                "model": f"wilkinson_{tok}",
                "adapter": "fake",
                "status": "done",
            },
            indent=1,
        ),
    )
    _write_text(
        run_dir / "recipe.yaml",
        f"model: wilkinson_{tok}\n"
        "schema_version: 1\n"
        f"notes: tuning run {tok} at 2.4 GHz\n"
        "params:\n"
        "  f0_ghz: {value: 2.4, unit: GHz}\n"
        "setup:\n"
        "  solver: DrivenModal\n"
        "  freq_range_ghz: [1.5, 3.5]\n",
    )
    _write_text(
        run_dir / "sparams.csv",
        "freq_hz,re_S11,im_S11,re_S12,im_S12,re_S21,im_S21,re_S22,im_S22\n"
        "2.3e9,-0.12,-0.10,-0.02,0.85,-0.02,0.85,-0.12,-0.10\n"
        "2.4e9,-0.05,-0.04,-0.01,0.92,-0.01,0.92,-0.05,-0.04\n",
    )
    return run_dir / "meta.json"


def _make_rfauto_point(root: Path, tok: str) -> Path:
    pt_dir = root / f"point_{tok}"
    pt_dir.mkdir(parents=True, exist_ok=True)
    _write_text(
        pt_dir / "sparams.csv",
        "freq_hz,re_S11,im_S11,re_S12,im_S12,re_S21,im_S21,re_S22,im_S22\n"
        "2.0e9,-0.11,-0.96,0.0,0.0,0.0,0.0,-0.11,-0.96\n"
        "2.4e9,-0.05,-0.04,0.0,0.0,0.0,0.0,-0.05,-0.04\n",
    )
    _write_text(
        pt_dir / "calib.json",
        json.dumps(
            {
                "pt": tok,
                "design_params": {"gap_mm": 0.7},
                "f0_ghz": 2.4,
                "verdict": "PASS",
            }
        ),
    )
    return pt_dir / "sparams.csv"


GOLDEN_CASES: dict[str, GoldenCase] = {
    "rfauto_run": GoldenCase(
        connector_id="rfauto_run",
        token="gmxrfautorun01",
        build=lambda r: _make_rfauto_run(r, "gmxrfautorun01"),
        fuzz_name="meta.json",
        text_citation=True,
    ),
    "rfauto_knowledge": GoldenCase(
        connector_id="rfauto_knowledge",
        token="gmxrfautoknow02",
        build=lambda r: _write_text(
            r / "rules.yaml",
            "rules:\n"
            "- id: R901\n"
            "  category: initial_value\n"
            "  description: Quarter wave arm estimate for gmxrfautoknow02\n"
            "  formula: arm_len_mm = 20.5\n"
            "  applicable_models: [wilkinson_power_divider]\n",
        ),
        fuzz_name="rules.yaml",
        text_citation=True,
    ),
    "rfauto_point": GoldenCase(
        connector_id="rfauto_point",
        token="gmxrfautopoint03",
        build=lambda r: _make_rfauto_point(r, "gmxrfautopoint03"),
        fuzz_name="sparams.csv",
        text_citation=True,
    ),
    "rfauto_helm": GoldenCase(
        connector_id="rfauto_helm",
        token="gmxrfautohelm04",
        build=lambda r: _write_text(
            r / "run.json",
            json.dumps(
                {
                    "schema_version": "3.0",
                    "case": "gmxrfautohelm04",
                    "adapter": "rfauto-helm",
                    "backend": "rust_cpu",
                    "active_plugins": ["fast_sparse_waveport"],
                    "max_var_bound_db": -62.5,
                    "amr_passes": 2,
                    "accuracy_certificate": {
                        "schema_version": "3.0",
                        "case": "gmxrfautohelm04",
                        "seed_anchors_hz": [1.0e10],
                    },
                }
            ),
        ),
        fuzz_name="run.json",
        text_citation=True,
    ),
    "pdf": GoldenCase(
        connector_id="pdf",
        token="gmxpdf04",
        build=lambda r: _build_minimal_pdf(r / "spec_gmxpdf04.pdf", "gmxpdf04"),
        fuzz_name="bad.pdf",
        text_citation=True,
        optional_deps=("pypdfium2",),
        allow_catalog_fallback=True,
    ),
    "epub": GoldenCase(
        connector_id="epub",
        token="gmxepub05",
        build=lambda r: _build_epub(r / "book_gmxepub05.epub", "gmxepub05"),
        fuzz_name="bad.epub",
        text_citation=True,
        optional_deps=("bs4",),
        allow_catalog_fallback=True,
    ),
    "html": GoldenCase(
        connector_id="html",
        token="gmxhtml06",
        build=lambda r: _write_text(
            r / "page_gmxhtml06.html",
            "<!doctype html><html><head><title>Filter gmxhtml06</title></head>"
            "<body><h1>Coupled Line gmxhtml06</h1><p>Insertion loss below 1 dB for gmxhtml06.</p></body></html>",
        ),
        fuzz_name="bad.html",
        text_citation=True,
        optional_deps=("bs4",),
        allow_catalog_fallback=True,
    ),
    "docx": GoldenCase(
        connector_id="docx",
        token="gmxdocx07",
        build=lambda r: _build_docx(r / "report_gmxdocx07.docx", "gmxdocx07"),
        fuzz_name="bad.docx",
        text_citation=True,
        optional_deps=("docx",),
        allow_catalog_fallback=True,
    ),
    "pptx": GoldenCase(
        connector_id="pptx",
        token="gmxpptx08",
        build=lambda r: _build_pptx(r / "deck_gmxpptx08.pptx", "gmxpptx08"),
        fuzz_name="bad.pptx",
        text_citation=True,
        optional_deps=("pptx",),
        allow_catalog_fallback=True,
    ),
    "xlsx": GoldenCase(
        connector_id="xlsx",
        token="gmxxlsx09",
        build=lambda r: _build_xlsx(r / "metrics_gmxxlsx09.xlsx", "gmxxlsx09"),
        fuzz_name="bad.xlsx",
        text_citation=True,
        optional_deps=("openpyxl",),
        allow_catalog_fallback=True,
    ),
    "office_legacy": GoldenCase(
        connector_id="office_legacy",
        token="gmxlegacy10",
        build=lambda r: _write_text(
            r / "memo_gmxlegacy10.rtf",
            r"{\rtf1\ansi\deff0 {\fonttbl{\f0 Arial;}} Legacy RF note gmxlegacy10.\par}",
        ),
        fuzz_name="bad.rtf",
        text_citation=False,
        allow_catalog_fallback=True,
    ),
    "image": GoldenCase(
        connector_id="image",
        token="gmximage11",
        build=lambda r: _build_png(r / "layout_gmximage11.png"),
        fuzz_name="bad.png",
        text_citation=False,
        optional_deps=("PIL",),
        allow_catalog_fallback=True,
    ),
    "svg": GoldenCase(
        connector_id="svg",
        token="gmxsvg12",
        build=lambda r: _write_text(
            r / "drawing_gmxsvg12.svg",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<svg xmlns="http://www.w3.org/2000/svg" width="100mm" height="50mm" viewBox="0 0 100 50">'
            "<title>Divider gmxsvg12</title>"
            '<text x="10" y="20">Port1 gmxsvg12</text></svg>',
        ),
        fuzz_name="bad.svg",
        text_citation=True,
    ),
    "cad": GoldenCase(
        connector_id="cad",
        token="gmxcad13",
        build=lambda r: _write_text(
            r / "enclosure_gmxcad13.step",
            "ISO-10303-21;\n"
            "HEADER;\n"
            "FILE_DESCRIPTION(('RF housing gmxcad13'),'demo');\n"
            "FILE_NAME('enclosure_gmxcad13.step','2026-01-01T00:00:00',('Author'),('Org'),'demo','','');\n"
            "FILE_SCHEMA(('AUTOMOTIVE_DESIGN'));\n"
            "ENDSEC;\n"
            "DATA();\n"
            "#1=PRODUCT('Housing gmxcad13','H-001','Machined enclosure');\n"
            "#2=SI_UNIT(.MILLI.,.METRE.);\n"
            "#3=CARTESIAN_POINT('',(0.0,0.0,0.0));\n"
            "#4=MANIFOLD_SOLID_BREP('Body',#3);\n"
            "ENDSEC;\n"
            "END-ISO-10303-21;\n",
        ),
        fuzz_name="bad.step",
        text_citation=True,
    ),
    "gds": GoldenCase(
        connector_id="gds",
        token="gmxgds14",
        build=lambda r: _build_gds(r / "chip_gmxgds14.gds", "GMXGDSLIB", "TOP_GMXGDS14"),
        fuzz_name="bad.gds",
        text_citation=False,
    ),
    "ansys": GoldenCase(
        connector_id="ansys",
        token="gmxansys15",
        build=lambda r: _write_text(
            r / "patch_gmxansys15.aedt",
            "$begin 'AnsoftProject'\n"
            "\tProductVersion='2025.1'\n"
            "\tName='Project_gmxansys15'\n"
            "\t$begin 'HFSSModel'\n"
            "\t\tName='Patch_gmxansys15'\n"
            "\t\tSolutionType='DrivenModal'\n"
            "\t\t$begin 'Properties'\n"
            "\t\t\tVariableProp('patch_len', 'UD', '', '30mm')\n"
            "\t\t$end 'Properties'\n"
            "\t$end 'HFSSModel'\n"
            "$end 'AnsoftProject'\n",
        ),
        fuzz_name="bad.aedt",
        text_citation=True,
    ),
    "ads": GoldenCase(
        connector_id="ads",
        token="gmxads16",
        build=lambda r: _write_text(
            r / "pa_gmxads16.wrk",
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<workspace name="WS_gmxads16">\n'
            '  <library name="pa_lib" path="./pa_lib"/>\n'
            '  <cell name="doherty_gmxads16" lib="pa_lib"/>\n'
            '  <substrate name="ro4350b.subst"/>\n'
            "  <comment>Two stage PA gmxads16</comment>\n"
            "</workspace>\n",
        ),
        fuzz_name="bad.wrk",
        text_citation=True,
    ),
    "sonnet": GoldenCase(
        connector_id="sonnet",
        token="gmxsonnet17",
        build=lambda r: _write_text(
            r / "spiral_gmxsonnet17.son",
            "FTYP SONPROJ 17\n"
            "VER 17.52\n"
            "HDR gmxsonnet17 inductor model\n"
            "DIM\n"
            "FREQ_UNIT GHZ\n"
            "LNG_UNIT MM\n"
            "BOX 10 10 2 100 100 0\n"
            "DIE Air 0 1 1 0 0 0 0\n"
            "DIE RO4350B 0.508 3.48 1 0.0037 0 0 0\n"
            "MET Copper 1 5.8e7 0 0\n"
            "POR1 STD\n"
            "NUM 1\n"
            "FREQ SWEEP 1.0 5.0 0.1\n",
        ),
        fuzz_name="bad.son",
        text_citation=True,
    ),
    "sparam_file": GoldenCase(
        connector_id="sparam_file",
        token="gmxsparam18",
        build=lambda r: _write_text(r / "bpf_gmxsparam18.s2p", _build_touchstone_v2("gmxsparam18")),
        fuzz_name="bad.s2p",
        text_citation=True,
    ),
    "antenna": GoldenCase(
        connector_id="antenna",
        token="gmxantenna19",
        build=lambda r: _write_text(r / "patch_gmxantenna19.ffd", _build_ffd("gmxantenna19")),
        fuzz_name="bad.ffd",
        text_citation=False,
    ),
    "ibis": GoldenCase(
        connector_id="ibis",
        token="gmxibis20",
        build=lambda r: _write_text(
            r / "chip_gmxibis20.ibs",
            "[IBIS Ver]    6.1\n"
            "[File Name]   chip_gmxibis20.ibs\n"
            "[Component]   MCU_gmxibis20\n"
            "[Manufacturer] SynthSemi\n"
            "[Package]\n"
            "R_pkg  200m  150m  250m\n"
            "L_pkg  1.5n  1.0n  2.0n\n"
            "C_pkg  0.8p  0.6p  1.0p\n"
            "[Pin]  signal_name  model_name\n"
            "A1  TX_P  IO_3V3\n"
            "[Model]  IO_3V3\n"
            "Model_type  I/O\n"
            "C_comp  1.2p  0.9p  1.5p\n"
            "[End]\n",
        ),
        fuzz_name="bad.ibs",
        text_citation=True,
    ),
    "instrument_trace": GoldenCase(
        connector_id="instrument_trace",
        token="gmxinstr21",
        build=lambda r: _write_bytes(
            r / "scope_gmxinstr21.isf",
            (
                ':WFMPRE:BYT_NR 1;BIT_NR 8;ENC BIN;BN_FMT RI;BYT_OR MSB;'
                'NR_PT 8;WFID "Ch1 gmxinstr21";PT_FMT Y;'
                'XUNIT "s";XINCR 1.0E-9;XZERO 0.0;YMULT 0.01;YOFF 0.0;YZERO 0.0;YUNIT "V";'
                "CURVE #18"
            ).encode("ascii")
            + b"\x01\x02\x80\xff\x05\x06\x07\x08",
        ),
        fuzz_name="bad.isf",
        text_citation=True,
    ),
    "netlist": GoldenCase(
        connector_id="netlist",
        token="gmxnetlist22",
        build=lambda r: _write_text(
            r / "lna_gmxnetlist22.sp",
            "* LNA input matching gmxnetlist22\n"
            ".subckt lna_gmxnetlist22 in out gnd\n"
            "R1 in n1 50\n"
            "C1 n1 out 10p\n"
            ".ends lna_gmxnetlist22\n",
        ),
        fuzz_name="bad.sp",
        text_citation=True,
    ),
    "cst": GoldenCase(
        connector_id="cst",
        token="gmxcst23",
        build=lambda r: _write_text(
            r / "antenna_gmxcst23.par",
            "f0 = 2.4 ' gmxcst23 center frequency\npatch_len = 32.1\n",
        ),
        fuzz_name="bad.par",
        text_citation=False,
    ),
    "hdl": GoldenCase(
        connector_id="hdl",
        token="gmxhdl24",
        build=lambda r: _write_text(
            r / "mixer_gmxhdl24.sv",
            "module mixer_gmxhdl24 #(\n"
            "  parameter int WIDTH = 16\n"
            ") (\n"
            "  input logic clk,\n"
            "  output logic [WIDTH-1:0] data_out\n"
            ");\n"
            "  assign data_out = '0;\n"
            "endmodule\n",
        ),
        fuzz_name="bad.sv",
        text_citation=True,
    ),
    "constraints": GoldenCase(
        connector_id="constraints",
        token="gmxsdc25",
        build=lambda r: _write_text(
            r / "timing_gmxsdc25.sdc",
            "# Timing constraints gmxsdc25\n"
            "create_clock -name clk_gmxsdc25 -period 10.0 [get_ports clk]\n"
            "set_input_delay 1.5 -clock clk_gmxsdc25 [get_ports data_in]\n",
        ),
        fuzz_name="bad.sdc",
        text_citation=True,
    ),
    "script": GoldenCase(
        connector_id="script",
        token="gmxscript26",
        build=lambda r: _write_text(
            r / "sweep_gmxscript26.py",
            '"""Frequency sweep helper for gmxscript26."""\n'
            "def run_gmxscript26(freq_ghz: float) -> float:\n"
            "    return freq_ghz * 2.0\n",
        ),
        fuzz_name="bad.py",
        text_citation=True,
    ),
    "table": GoldenCase(
        connector_id="table",
        token="gmxtable27",
        build=lambda r: _write_text(
            r / "measurements_gmxtable27.csv",
            "label,temp_c,gain_db\n"
            "gmxtable27,25.0,14.2\n"
            "baseline,25.0,12.8\n",
        ),
        fuzz_name="bad.csv",
        text_citation=True,
    ),
    "array": GoldenCase(
        connector_id="array",
        token="gmxarray28",
        build=lambda r: _build_npy(r / "tensor_gmxarray28.npy"),
        fuzz_name="bad.npy",
        text_citation=False,
        optional_deps=("numpy",),
        allow_catalog_fallback=True,
    ),
    "kicad": GoldenCase(
        connector_id="kicad",
        token="gmxkicad29",
        build=lambda r: _write_text(
            r / "board_gmxkicad29.kicad_pcb",
            '(kicad_pcb (version 20240108) (generator "pcbnew")\n'
            '  (title_block (title "Board gmxkicad29") (rev "A"))\n'
            '  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))\n'
            '  (net 0 "") (net 1 "GND") (net 2 "RF_OUT")\n'
            '  (footprint "R_SMD:R_0603" (layer "F.Cu") (at 10 10)\n'
            '    (property "Reference" "R1" (at 0 0) (layer "F.SilkS"))\n'
            '    (property "Value" "50" (at 0 1) (layer "F.Fab"))\n'
            '    (pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net 1 "GND")))\n'
            ")\n",
        ),
        fuzz_name="bad.kicad_pcb",
        text_citation=True,
    ),
    "eagle": GoldenCase(
        connector_id="eagle",
        token="gmxeagle30",
        build=lambda r: _write_text(
            r / "board_gmxeagle30.brd",
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<eagle version="9.6.2"><drawing>\n'
            '<layers><layer number="1" name="Top" color="4" fill="1" visible="yes" active="yes"/></layers>\n'
            "<board><libraries/><elements>\n"
            '<element name="R1" library="rcl" package="R0603" value="gmxeagle30" x="10" y="10"/>\n'
            '</elements><signals><signal name="GND"><contactref element="R1" pad="1"/></signal></signals>'
            "</board></drawing></eagle>\n",
        ),
        fuzz_name="bad.brd",
        text_citation=False,
    ),
    "gerber": GoldenCase(
        connector_id="gerber",
        token="gmxgerber31",
        build=lambda r: _write_text(
            r / "top_gmxgerber31.gbr",
            "G04 Layer gmxgerber31*\r\n"
            "%TF.GenerationSoftware,KiCad,Pcbnew,8.0.0*%\r\n"
            "%TF.FileFunction,Copper,L1,Top*%\r\n"
            "%FSLAX46Y46*%%MOMM*%\r\n"
            "%ADD10C,0.250000*%\r\n"
            "D10*\r\n"
            "X1000000Y1000000D03*\r\n"
            "M02*\r\n",
        ),
        fuzz_name="bad.gbr",
        text_citation=True,
    ),
    "excellon": GoldenCase(
        connector_id="excellon",
        token="gmxexcellon32",
        build=lambda r: _write_text(
            r / "holes_gmxexcellon32.drl",
            "M48\n"
            "; DRILL gmxexcellon32\n"
            "; #@! TF.FileFunction,Plated,1,2,PTH\n"
            "METRIC,TZ\n"
            "T01C0.800\n"
            "%\n"
            "G90\n"
            "G05\n"
            "T01\n"
            "X10.0Y20.0\n"
            "M30\n",
        ),
        fuzz_name="bad.drl",
        text_citation=False,
    ),
    "ipc356": GoldenCase(
        connector_id="ipc356",
        token="gmxipc35633",
        build=lambda r: _write_text(r / "netlist_gmxipc35633.ipc356", _build_ipc356("gmxipc35633")),
        fuzz_name="bad.ipc356",
        text_citation=True,
    ),
    "ipc2581": GoldenCase(
        connector_id="ipc2581",
        token="gmxipc258134",
        build=lambda r: _write_text(
            r / "carrier_gmxipc258134.cvg",
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<IPC-2581 revision="C" xmlns="http://webstds.ipc.org/2581">\n'
            '  <Content roleRef="Owner"><LayerRef name="L1_TOP"/></Content>\n'
            '  <Ecad name="Carrier_gmxipc258134"><CadData>\n'
            '    <Layer name="L1_TOP" layerFunction="SIGNAL"/>\n'
            '    <Spec name="SPEC_RO4350B">\n'
            '      <Dielectric material="RO4350B" dielectricConstant="3.48" lossTangent="0.0037" thickness="0.508"/>\n'
            "    </Spec>\n"
            '    <Stackup name="Main"><StackupGroup name="Primary">\n'
            '      <StackupLayer layerOrGroupRef="L1_TOP" thickness="0.035" material="Copper"/>\n'
            "    </StackupGroup></Stackup>\n"
            '    <Step name="PCB"><LogicalNet name="RF_IN"/></Step>\n'
            "  </CadData></Ecad>\n"
            "</IPC-2581>\n",
        ),
        fuzz_name="bad.cvg",
        text_citation=True,
    ),
    "odb": GoldenCase(
        connector_id="odb",
        token="gmxodb35",
        build=lambda r: _build_odb_archive(r / "job_gmxodb35.odb", "gmxodb35"),
        fuzz_name="bad.odb",
        text_citation=True,
    ),
    "text": GoldenCase(
        connector_id="text",
        token="gmxtext36",
        build=lambda r: _write_text(
            r / "notes_gmxtext36.md",
            "# Filter Notes gmxtext36\n\n"
            "## Matching\n\nQuarter-wave transformer verified for gmxtext36.\n",
        ),
        fuzz_name="bad.md",
        text_citation=True,
    ),
    "structured": GoldenCase(
        connector_id="structured",
        token="gmxstruct37",
        build=lambda r: _write_text(
            r / "config_gmxstruct37.yaml",
            "project: gmxstruct37\n"
            "frequency_ghz: 2.45\n"
            "substrate: ro4350b\n",
        ),
        fuzz_name="bad.yaml",
        text_citation=True,
    ),
    "zip": GoldenCase(
        connector_id="zip",
        token="gmxzip38",
        build=lambda r: _build_zip(r / "bundle_gmxzip38.zip", "gmxzip38"),
        fuzz_name="bad.zip",
        text_citation=True,
        is_container=True,
    ),
    "tar": GoldenCase(
        connector_id="tar",
        token="gmxtar39",
        build=lambda r: _build_tar_gz(r / "bundle_gmxtar39.tar.gz", "gmxtar39"),
        fuzz_name="bad.tar.gz",
        text_citation=True,
        is_container=True,
    ),
    "catalog": GoldenCase(
        connector_id="catalog",
        token="gmxcatalog40",
        build=lambda r: _write_bytes(r / "blob_gmxcatalog40.binxyz", b"\x01\x02\x03unknown-binary"),
        fuzz_name="bad.binxyz",
        text_citation=False,
        allow_catalog_fallback=True,
    ),
}


# ---------------------------------------------------------------------------
# Helpers for pipeline execution
# ---------------------------------------------------------------------------

def _open_ingestor(home: Path, settings: IngestSettings | None = None) -> tuple[Store, Ingestor]:
    home.mkdir(parents=True, exist_ok=True)
    store = Store.open(home / "dkb.sqlite3")
    ingestor = Ingestor(store, default_registry(), home, settings or IngestSettings())
    return store, ingestor


def _extract_ctx(path: Path, home: Path, settings: dict[str, Any] | None = None) -> ExtractContext:
    stat = path.stat()
    rec = FileRecord(
        path=path,
        rel_path=path.name,
        name=path.name,
        ext=path.suffix.lstrip(".").lower(),
        size=stat.st_size,
        mtime_ns=stat.st_mtime_ns,
        content_sha256="0" * 64,
        root_id="fuzz",
        root_path=path.parent,
    )
    return ExtractContext(rec, home / "work", home / "derived", dict(settings or {}))


# ---------------------------------------------------------------------------
# 1. Registry completeness guard
# ---------------------------------------------------------------------------

def test_golden_matrix_covers_all_builtin_connectors() -> None:
    builtin_ids = {c.id for c in BUILTIN}
    assert len(builtin_ids) == 41
    assert set(GOLDEN_CASES) == builtin_ids, (
        f"Missing: {sorted(builtin_ids - set(GOLDEN_CASES))}; "
        f"Extra: {sorted(set(GOLDEN_CASES) - builtin_ids)}"
    )


# ---------------------------------------------------------------------------
# 2. Full E2E matrix: fixture -> Ingestor.scan -> Store -> run_search -> verify_citations
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("cid", sorted(GOLDEN_CASES))
def test_connector_golden_e2e(tmp_path: Path, cid: str) -> None:
    case = GOLDEN_CASES[cid]
    src = tmp_path / "src"
    home = tmp_path / "lib"
    src.mkdir()
    fixture_path = case.build(src)
    assert fixture_path.exists()

    store, ingestor = _open_ingestor(home)
    try:
        report = ingestor.scan(RootConfig(name="golden", path=src))
        assert report.failed == 0, f"{cid}: unexpected scan failure: {report}"

        hits, total = run_search(store, SearchQuery(text=case.token, limit=5))
        assert total >= 1 and hits, f"{cid}: search for {case.token!r} returned no hits"

        top = hits[0]
        asset = store.get_asset(top["asset_id"])
        assert asset is not None
        assert asset.get("files"), f"{cid}: top hit has no linked source files provenance"

        deps_ready = all(_has_module(dep) for dep in case.optional_deps)
        if deps_ready and not case.allow_catalog_fallback:
            assert int(asset["level"]) >= int(Level.PARSED), (
                f"{cid}: expected parsed asset (>=L1), got level={asset['level']} kind={asset['kind']}"
            )

        if case.text_citation and deps_ready and int(asset["level"]) >= int(Level.PARSED):
            snippet = (top.get("snippet") or "").strip()
            quote = ""
            if case.token.casefold() in (asset.get("text") or "").casefold():
                quote = case.token
            elif case.token.casefold() in snippet.casefold():
                quote = case.token
            elif asset.get("text"):
                first_line = next(
                    (ln.strip() for ln in asset["text"].splitlines() if len(ln.strip()) >= 4),
                    "",
                )
                quote = first_line[:80]
            if quote:
                verdict = verify_citations(
                    store,
                    [{"asset_id": top["asset_id"], "quote": quote, "claim": f"Golden E2E for {cid}"}],
                )
                assert (
                    verdict["failed"] == 0 and verdict["verified"] == 1
                ), f"{cid}: citation verification failed: {verdict}"
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 3. 5-Mode Fuzz Resilience Suite across all 40 built-in connectors
# ---------------------------------------------------------------------------

def _fuzz_payloads(case: GoldenCase, tmp_path: Path) -> list[tuple[str, str, bytes]]:
    ref_root = tmp_path / "ref_good"
    ref_root.mkdir(parents=True, exist_ok=True)
    ref_path = case.build(ref_root)
    good_bytes = ref_path.read_bytes() if ref_path.is_file() else b""
    truncated = good_bytes[: max(1, min(case.truncate_bytes, len(good_bytes) // 2 or 1))]
    stem, dot, ext = case.fuzz_name.partition(".")
    suffix = f"{dot}{ext}" if dot else ""
    hostile_name = f"滤波器 [v1] (copy) 'quote' {stem}{suffix}"
    huge_line = b"X" * (200 * 1024)
    return [
        ("corrupt_binary", case.fuzz_name, b"\x00\x01\x02\x03garbage\xff\xfe"),
        ("truncated", case.fuzz_name, truncated),
        ("empty", case.fuzz_name, b""),
        ("hostile_path", hostile_name, good_bytes or b"hostile"),
        ("huge_line", case.fuzz_name, huge_line),
    ]


@pytest.mark.parametrize("cid", sorted(GOLDEN_CASES))
def test_connector_5mode_fuzz_resilience(tmp_path: Path, cid: str) -> None:
    case = GOLDEN_CASES[cid]
    reg = default_registry()
    conn = reg.get(cid)
    assert conn is not None

    fuzz_settings = IngestSettings(office_converter="disabled-for-fuzz")
    direct_settings = {"office_converter": "disabled-for-fuzz"}
    payloads = _fuzz_payloads(case, tmp_path)
    for mode, fname, data in payloads:
        mode_root = tmp_path / mode / "src"
        mode_home = tmp_path / mode / "lib"
        if mode == "hostile_path":
            fpath = mode_root / "中文目录 [test] (a'b)" / fname
        else:
            fpath = mode_root / fname
        _write_bytes(fpath, data)

        # (a) Full pipeline must NEVER raise an unhandled exception.
        store, ingestor = _open_ingestor(mode_home, settings=fuzz_settings)
        try:
            report = ingestor.scan(RootConfig(name="fuzz", path=mode_root))
            assert report is not None
        finally:
            store.close()

        # (b) Direct connector invocation must succeed or raise clean expected errors.
        if case.is_container:
            try:
                list(conn.expand(_extract_ctx(fpath, mode_home, settings=direct_settings)))
            except (OSError, ValueError, zipfile.BadZipFile, tarfile.TarError, EOFError, RuntimeError):
                pass
        else:
            try:
                list(conn.extract(_extract_ctx(fpath, mode_home, settings=direct_settings)))
            except ValueError:
                pass
