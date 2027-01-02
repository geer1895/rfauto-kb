"""Wave 9A counterexample-first tests: concurrency determinism (RF-047) & deep-corpus throughput.

Covers:
1. office.py: unified _OFFICE_XML_LOCK (aliased by _PPTX_LOCK), _SOFFICE_LOCK, and per-element /
   per-sheet fault isolation in read_docx & read_xlsx.
2. pdf.py: _PDFPLUMBER_LOCK serialization (no nesting with _PDFIUM_LOCK), per-page deadline
   enforcement in _rich, skipping pdfplumber.open on all-scanned PDFs, and rect_ys > 80 guard.
3. markup.py (_MARKUP_LOCK) & images.py (_PIL_OPEN_LOCK) thread-safety locks.
4. Multi-worker metamorphic stress test: workers=1 vs workers=4 vs workers=8 over mixed
   PPTX/DOCX/XLSX/PDF/S2P/AEDT/HTML/corrupt/duplicate inputs asserts EXACT 0-delta parity
   on assets, edges, degraded, failed, and exact asset sets.
5. Synthetic multi-root `dkb stats --by fidelity_tier --json` verifies exact_file_duplicates,
   exclude_nda=True, derived=True, and contract_verified remains None.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from typer.testing import CliRunner

from design_kb.cli import app
from design_kb.config import IngestSettings, LibraryConfig, RootConfig
from design_kb.connectors import default_registry, images, markup, office, pdf
from design_kb.connectors.docbuilder import DocumentBuilder
from design_kb.contracts import ExtractContext, FileRecord
from design_kb.pipeline import Ingestor
from design_kb.store import SCHEMA_VERSION, Store


def _ctx(path: Path, home: Path, **settings: Any) -> ExtractContext:
    stat = path.stat()
    rec = FileRecord(
        path=path,
        rel_path=path.name,
        name=path.name,
        ext=path.suffix.lstrip(".").lower(),
        size=stat.st_size,
        mtime_ns=stat.st_mtime_ns,
        content_sha256="0" * 64,
        root_id="r",
        root_path=path.parent,
    )
    return ExtractContext(rec, home / "tmp" / "w", home / "derived" / "w", settings)


def test_thread_safety_locks_exist_and_office_unified() -> None:
    assert hasattr(office, "_OFFICE_XML_LOCK")
    assert office._PPTX_LOCK is office._OFFICE_XML_LOCK
    assert hasattr(office, "_SOFFICE_LOCK")
    assert hasattr(pdf, "_PDFPLUMBER_LOCK")
    assert pdf._PDFPLUMBER_LOCK is not pdf._PDFIUM_LOCK
    assert hasattr(markup, "_MARKUP_LOCK")
    assert hasattr(images, "_PIL_OPEN_LOCK")


def test_read_docx_isolates_failing_table_and_keeps_paragraphs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    docx_mod = pytest.importorskip("docx")
    path = tmp_path / "mixed.docx"
    doc = docx_mod.Document()
    doc.add_heading("RF Filter Notes", level=1)
    doc.add_paragraph("Healthy paragraph before table must survive.")
    tbl = doc.add_table(rows=2, cols=2)
    tbl.cell(0, 0).text = "f_ghz"
    tbl.cell(0, 1).text = "s11_db"
    tbl.cell(1, 0).text = "5.8"
    tbl.cell(1, 1).text = "-22"
    doc.add_paragraph("Healthy paragraph after table must survive.")
    doc.save(str(path))

    class _BoomTable:
        def __init__(self, *_a, **_k):
            raise RuntimeError("corrupt table xml")

    monkeypatch.setattr(docx_mod.table, "Table", _BoomTable)
    ctx = _ctx(path, tmp_path)
    builder = DocumentBuilder(ctx.file, fmt="docx")
    office.read_docx(path, builder, ctx)

    joined = "\n".join(p.text for p in builder.parts)
    assert "Healthy paragraph before table must survive." in joined
    assert "Healthy paragraph after table must survive." in joined
    assert builder.info["degraded_parts"]["count"] >= 1


def test_read_xlsx_isolates_failing_sheet_and_keeps_healthy_sheet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    openpyxl = pytest.importorskip("openpyxl")
    path = tmp_path / "mixed.xlsx"
    wb = openpyxl.Workbook()
    s1 = wb.active
    s1.title = "BadSheet"
    s1.append(["A", "B"])
    s1.append([1, 2])
    s2 = wb.create_sheet("GoodSheet")
    s2.append(["freq_ghz", "S11"])
    s2.append([2.4, -18.5])
    wb.save(str(path))

    real_load = openpyxl.load_workbook

    class _WrapWB:
        def __init__(self, inner):
            self._inner = inner
            self.properties = inner.properties
            self.sheetnames = inner.sheetnames

        def __getitem__(self, name: str):
            if name == "BadSheet":
                raise ValueError("corrupt worksheet xml")
            return self._inner[name]

        def close(self):
            self._inner.close()

    monkeypatch.setattr(openpyxl, "load_workbook", lambda *a, **k: _WrapWB(real_load(*a, **k)))
    ctx = _ctx(path, tmp_path)
    builder = DocumentBuilder(ctx.file, fmt="xlsx")
    office.read_xlsx(path, builder)

    assert len(builder.tables) == 1
    assert builder.tables[0].locator == "sheet:GoodSheet"
    assert builder.info["degraded_sheets"]["count"] == 1


def test_pdf_rich_skips_pdfplumber_when_all_pages_scanned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_pdf = tmp_path / "scanned.pdf"
    fake_pdf.write_bytes(b"%PDF-1.4\n%%EOF\n")
    ctx = _ctx(fake_pdf, tmp_path)
    builder = DocumentBuilder(ctx.file, fmt="pdf")
    scanned_pages = [
        pdf.Page(1, 595.0, 842.0, method="ocr"),
        pdf.Page(2, 595.0, 842.0, method="none"),
    ]

    def _boom_lib(name: str):
        if name == "pdfplumber":
            raise AssertionError("pdfplumber must not be opened when 0 pages are deterministic")
        return None

    monkeypatch.setattr(pdf, "library", _boom_lib)
    tables, figures, saved, plumb_ok = pdf._rich(ctx, builder, scanned_pages, fake_pdf, True, None)
    assert (tables, figures, saved) == (0, 0, 0)
    assert plumb_ok is False


def test_pdf_rich_enforces_per_page_deadline_and_serializes_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_pdf = tmp_path / "slow.pdf"
    fake_pdf.write_bytes(b"%PDF-1.4\n%%EOF\n")
    pages = [pdf.Page(i, 595.0, 842.0, method="deterministic") for i in range(1, 6)]

    active = 0
    max_active = 0
    guard = threading.Lock()
    visited: list[int] = []

    class _FakeSheet:
        horizontal_edges: list[Any] = []
        rects: list[Any] = []

        def find_tables(self, **_k):
            nonlocal active, max_active
            with guard:
                active += 1
                max_active = max(max_active, active)
            time.sleep(0.02)
            with guard:
                active -= 1
            return []

    class _FakeDoc:
        def __init__(self):
            self.pages = [_FakeSheet() for _ in range(5)]

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    fake_plumb = SimpleNamespace(open=lambda _p: _FakeDoc())
    monkeypatch.setattr(pdf, "library", lambda name: fake_plumb if name == "pdfplumber" else None)

    # 1. Verify _PDFPLUMBER_LOCK serializes concurrent calls.
    def _run_one():
        ctx = _ctx(fake_pdf, tmp_path)
        b = DocumentBuilder(ctx.file, fmt="pdf")
        pdf._rich(ctx, b, pages[:1], fake_pdf, True, None)

    threads = [threading.Thread(target=_run_one) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)
    assert max_active == 1

    # 2. Verify expired deadline stops table loop cleanly on page 1.
    ctx = _ctx(fake_pdf, tmp_path)
    builder = DocumentBuilder(ctx.file, fmt="pdf")

    class _CountingSheet(_FakeSheet):
        def __init__(self, idx: int):
            self.idx = idx

        def find_tables(self, **_k):
            visited.append(self.idx)
            return []

    class _CountingDoc:
        pages = [_CountingSheet(i) for i in range(1, 6)]

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    monkeypatch.setattr(
        pdf, "library", lambda name: SimpleNamespace(open=lambda _p: _CountingDoc()) if name == "pdfplumber" else None
    )
    pdf._rich(ctx, builder, pages, fake_pdf, True, None, deadline=time.monotonic() - 1.0)
    assert visited == []
    assert any("table extraction stopped" in n for n in builder.notes)


def test_pdf_rich_skips_dense_thin_rect_hatch_storm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_pdf = tmp_path / "hatch.pdf"
    fake_pdf.write_bytes(b"%PDF-1.4\n%%EOF\n")
    pages = [pdf.Page(1, 595.0, 842.0, method="deterministic")]
    calls: list[dict[str, Any]] = []

    class _HatchSheet:
        horizontal_edges: list[Any] = []
        # 120 distinct thin rects -> dense vector hatch, NOT a booktabs table
        rects = [{"top": float(i), "bottom": float(i) + 1.0, "x0": 0.0, "x1": 100.0} for i in range(120)]

        def find_tables(self, **kwargs):
            calls.append(kwargs)
            return []

    class _HatchDoc:
        pages = [_HatchSheet()]

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    monkeypatch.setattr(
        pdf, "library", lambda name: SimpleNamespace(open=lambda _p: _HatchDoc()) if name == "pdfplumber" else None
    )
    ctx = _ctx(fake_pdf, tmp_path)
    builder = DocumentBuilder(ctx.file, fmt="pdf")
    pdf._rich(ctx, builder, pages, fake_pdf, True, None)
    assert not any(
        (c.get("table_settings") or {}).get("horizontal_strategy") == "explicit" for c in calls
    )


def test_multi_worker_metamorphic_zero_delta_mixed_corpus(tmp_path: Path) -> None:
    """Mixed PPTX/DOCX/XLSX/PDF/S2P/AEDT/HTML/corrupt/duplicate corpus: w1 == w4 == w8 exact 0-delta."""
    pptx = pytest.importorskip("pptx")
    docx_mod = pytest.importorskip("docx")
    openpyxl = pytest.importorskip("openpyxl")

    src = tmp_path / "corpus"
    src.mkdir()

    # Healthy + duplicate PPTXs
    for i in range(4):
        d = pptx.Presentation()
        s = d.slides.add_slide(d.slide_layouts[1])
        s.shapes.title.text = f"Deck {i}"
        s.shapes.placeholders[1].text_frame.text = f"Body text for RF deck {i}."
        d.save(str(src / f"deck_{i}.pptx"))
    (src / "deck_dup.pptx").write_bytes((src / "deck_0.pptx").read_bytes())

    # DOCX files
    for i in range(4):
        doc = docx_mod.Document()
        doc.add_heading(f"Report {i}", level=1)
        doc.add_paragraph(f"Coupled bandpass filter note {i}.")
        t = doc.add_table(rows=2, cols=2)
        t.cell(0, 0).text = "freq"
        t.cell(0, 1).text = "S21"
        t.cell(1, 0).text = f"{2 + i * 0.1:.1f}"
        t.cell(1, 1).text = "-0.5"
        doc.save(str(src / f"report_{i}.docx"))

    # XLSX files
    for i in range(4):
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Sweep"
        ws.append(["freq_ghz", "S11", "S21"])
        ws.append([2.4 + i * 0.1, -18.0, -0.4])
        wb.save(str(src / f"sweep_{i}.xlsx"))

    # Synthetic valid PDFs (via reportlab if installed, else skip PDF generation safely)
    try:
        from reportlab.pdfgen import canvas as rl_canvas

        for i in range(3):
            p = src / f"paper_{i}.pdf"
            c = rl_canvas.Canvas(str(p))
            c.drawString(72, 720, f"Synthetic RF paper {i}: Rogers RO4350B filter at 5.8 GHz")
            c.showPage()
            c.save()
    except ImportError:
        pass

    # S-parameters (VNA, EM, ambiguous)
    (src / "vna_0.s2p").write_text(
        "! Rohde & Schwarz ZNB20\n# GHz S DB R 50\n2.0 -18 0 -0.4 0 -0.4 0 -18 0\n3.0 -16 0 -0.5 0 -0.5 0 -16 0\n",
        encoding="utf-8",
    )
    (src / "hfss_0.s2p").write_text(
        "! ANSYS HFSS 2025 R1\n# GHz S DB R 50\n2.0 -20 0 -0.3 0 -0.3 0 -20 0\n3.0 -19 0 -0.4 0 -0.4 0 -19 0\n",
        encoding="utf-8",
    )
    (src / "amb_0.s2p").write_text(
        "! HFSS vs CST comparison\n# GHz S DB R 50\n2.0 -15 0 -0.6 0 -0.6 0 -15 0\n",
        encoding="utf-8",
    )

    # AEDT static project
    (src / "filt.aedt").write_text(
        "$begin 'AnsoftProject'\n\tName='F'\n\t$begin 'HFSSModel'\n\t\tName='BPF'\n\t$end 'HFSSModel'\n$end 'AnsoftProject'\n",
        encoding="utf-8",
    )

    # HTML markup files
    for i in range(3):
        (src / f"note_{i}.html").write_text(
            f"<html><body><h1>Title {i}</h1><p>Wilkinson divider note {i}</p></body></html>",
            encoding="utf-8",
        )

    # Corrupt files
    (src / "bad.pdf").write_bytes(b"%PDF-1.4\ncorrupt\n")
    (src / "bad.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)

    snapshots: dict[int, tuple[int, int, int, int, set[tuple[str, str, str]]]] = {}
    for workers in (1, 4, 8):
        home = tmp_path / f"lib_w{workers}"
        home.mkdir()
        store = Store.open(home / "dkb.sqlite3")
        try:
            ing = Ingestor(store, default_registry(), home, IngestSettings(ocr=False))
            rep = ing.scan(RootConfig(name="corpus", path=src), workers=workers)
            rows = store.conn.execute("SELECT asset_id, kind, locator FROM assets").fetchall()
            asset_set = {(str(r[0]), str(r[1]), str(r[2])) for r in rows}
            snapshots[workers] = (rep.assets_written, rep.edges_written, rep.degraded, rep.failed, asset_set)
        finally:
            store.close()

    assert snapshots[1] == snapshots[4] == snapshots[8]
    assert snapshots[1][2] >= 2  # corrupt pdf + png degraded identically across workers
    assert snapshots[1][3] == 0


def test_stats_by_fidelity_tier_exact_dups_and_nda_safety(tmp_path: Path) -> None:
    assert SCHEMA_VERSION == 17
    home = tmp_path / "home"
    pub = tmp_path / "pub"
    nda = tmp_path / "nda"
    home.mkdir()
    pub.mkdir()
    nda.mkdir()

    vna = "! Rohde & Schwarz ZNB20\n# GHz S DB R 50\n2.0 -18 0 -0.4 0 -0.4 0 -18 0\n"
    em = "! ANSYS HFSS 2025 R1\n# GHz S DB R 50\n2.0 -20 0 -0.3 0 -0.3 0 -20 0\n"
    nda_vna = "! Rohde & Schwarz ZNB20\n# GHz S DB R 50\n4.0 -22 0 -0.5 0 -0.5 0 -22 0\n"
    (pub / "vna_a.s2p").write_text(vna, encoding="utf-8")
    (pub / "vna_b.s2p").write_text(vna, encoding="utf-8")
    (pub / "em_a.s2p").write_text(em, encoding="utf-8")
    (nda / "nda_vna.s2p").write_text(nda_vna, encoding="utf-8")
    (nda / "nda_only_1.bin").write_bytes(b"Z" * 512)
    (nda / "nda_only_2.bin").write_bytes(b"Z" * 512)

    cfg = LibraryConfig(
        home=home,
        roots=[
            RootConfig(name="pub", path=pub, nda=False),
            RootConfig(name="nda", path=nda, nda=True),
        ],
    )
    cfg.save()
    runner = CliRunner()
    assert runner.invoke(app, ["--home", str(home), "scan", "--no-guard", "--json"]).exit_code == 0

    res = runner.invoke(app, ["--home", str(home), "stats", "--by", "fidelity_tier", "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["nda_roots_excluded"] == 1
    groups = {g["value"]: g["count"] for g in data["groups"]}
    assert groups.get("vna_measurement") == 1
    assert groups.get("em_simulation") == 1
    ex = data["exact_file_duplicates"]
    assert ex["derived"] is True
    assert ex["exclude_nda"] is True
    assert ex["cluster_count"] == 1
    assert ex["redundant_copies"] == 1
    assert ex["wasted_bytes"] == (pub / "vna_a.s2p").stat().st_size
    assert "nda_only" not in json.dumps(ex)

    store = Store.open(home / "dkb.sqlite3", readonly=True)
    try:
        rows = store.conn.execute("SELECT fields_json FROM assets").fetchall()
        for row in rows:
            f = json.loads(row[0] or "{}")
            assert f.get("contract_verified") is None
    finally:
        store.close()
