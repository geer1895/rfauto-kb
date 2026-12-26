"""v0.7.0 contract tests & end-to-end AI Agent directory benchmark (C-070KB-PDF-WAVE).

Covers:
1. wave-search default filtering of zero-coverage / endpoint-touch / NaN-gap out-of-band curves
   while preserving partial overlap (0 < coverage_ratio < min_coverage) with satisfied=False.
2. ENH-05 IEEE / RF journal PDF extraction hardening:
   - [docs] extra includes pypdfium2>=4
   - XY-cut 2-column reading order without interleaving
   - Split subscript/Greek merging (eps_r, S_11, S_21, f_0, tan delta)
   - Roman numeral captions (TABLE I/II/III) & multi-line caption continuation
   - Booktabs three-rule tables with sparse/merged headers
   - Bold body-size headings
   - Structured substrate & S-parameter specs in asset fields + design_facets (SCHEMA_VERSION=15)
   - Vector-plot caption fallback + opt-in extract_pdf_figure_curves wiring
3. Full cold-start AI Agent directory benchmark:
   init -> add-root -> scan -> eval --set -> eval --tasks -> wave-search -> MCP -> 3-arm agent_ab
   with Recall@5 >= 0.95, MRR@5 >= 0.88, 0 out-of-band leaks, 0 NDA leaks, 100% verified citations,
   and compact_kb > raw_docs > bare.
"""

from __future__ import annotations

import json
import math
import subprocess
import sys
import tomllib
import urllib.request
from pathlib import Path

import pytest
import yaml
from benchmarks.agent_ab import ABTask, MockAdapter, run_ab
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas
from typer.testing import CliRunner

from design_kb import __version__
from design_kb.cli import app
from design_kb.connectors import pdf as pdf_connector
from design_kb.context import context_pack
from design_kb.contracts import ExtractContext, FileRecord
from design_kb.finder import find_by_spec
from design_kb.mcp_server import build_server
from design_kb.service import waveform_search
from design_kb.store import SCHEMA_VERSION, Store
from design_kb.waveforms import extract_waveform_signature, search_by_mask, store_signature
from design_kb.web.server import BoundedConcurrentHTTPServer, build_app
from pdfkit import PdfPage, Text, build_pdf

pytest.importorskip("pypdfium2")
pytest.importorskip("reportlab")

REPO_ROOT = Path(__file__).resolve().parent.parent


def _write_s2p(
    path: Path,
    freqs_ghz: list[float],
    s11_db: float,
    s21_db: float,
    *,
    comment: str = "synthetic sweep",
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        f"! {comment}",
        "# GHz S DB R 50",
    ]
    for f in freqs_ghz:
        lines.append(f"{f:.4f} {s11_db:.2f} 0.0 {s21_db:.2f} -30.0 {s21_db:.2f} -30.0 {s11_db:.2f} 0.0")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _write_s4p(path: Path, freqs_ghz: list[float], s11_db: float, s21_db: float) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["! synthetic 4-port coupler", "# GHz S DB R 50"]
    for f in freqs_ghz:
        lines.append(
            f"{f:.4f} {s11_db:.2f} 0.0 {s21_db:.2f} 0.0 -3.2 -90.0 -25.0 0.0"
        )
        lines.append(f"{s21_db:.2f} 0.0 {s11_db:.2f} 0.0 -25.0 0.0 -3.2 -90.0")
        lines.append(f"-3.2 -90.0 -25.0 0.0 {s11_db:.2f} 0.0 {s21_db:.2f} 0.0")
        lines.append(f"-25.0 0.0 -3.2 -90.0 {s21_db:.2f} 0.0 {s11_db:.2f} 0.0")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _build_ieee_two_col_pdf(path: Path) -> Path:
    """Build a synthetic IEEE 2-column journal paper with Roman booktabs table and vector plot."""
    path.parent.mkdir(parents=True, exist_ok=True)
    c = canvas.Canvas(str(path), pagesize=letter, invariant=1)
    c.setTitle("Compact Wilkinson Power Divider on RO4350B")
    c.setAuthor("J. Engineer")

    # Full-width title & abstract
    c.setFont("Helvetica-Bold", 15)
    c.drawString(54, 742, "Compact Wilkinson Power Divider on RO4350B for 2.4 GHz")
    c.setFont("Helvetica", 9.5)
    c.drawString(
        54,
        720,
        "Abstract: A compact equal-split Wilkinson power divider operating across 2.2-2.6 GHz is designed on Rogers RO4350B.",
    )
    c.drawString(
        54,
        707,
        "Measured return loss exceeds 18 dB and insertion loss is 0.6 dB with bandwidth 0.4 GHz centered at f0 = 2.4 GHz.",
    )

    # Left column (x=54..285)
    c.setFont("Helvetica-Bold", 10)  # bold body-size heading!
    c.drawString(54, 675, "I. INTRODUCTION")
    c.setFont("Helvetica", 10)
    left_lines = [
        "LEFT_MARKER_TOP: Equal-split power dividers",
        "are widely used in phased array feed networks.",
        "The substrate dielectric constant is 3.48 and",
        "thickness h = 0.508 mm with low loss tangent.",
        "A 100 ohm isolation resistor connects outputs.",
        "LEFT_MARKER_END: Even-odd mode analysis",
        "predicts wide matching across the ISM band.",
    ]
    y = 657
    for line in left_lines:
        c.drawString(54, y, line)
        y -= 13

    # Right column (x=318..558)
    c.setFont("Helvetica-Bold", 10)
    c.drawString(318, 675, "II. DESIGN METHODOLOGY")
    c.setFont("Helvetica", 10)
    right_lines = [
        "RIGHT_MARKER_TOP: Quarter-wave transformer",
        "arms use 70.7 ohm characteristic impedance.",
        "Simulated S11 stays below -18 dB over the",
        "target band from 2.2 to 2.6 GHz with S21",
        "greater than -3.6 dB per output branch.",
        "RIGHT_MARKER_END: Rogers RO4350B minimizes",
        "phase variation across thermal excursions.",
    ]
    y = 657
    for line in right_lines:
        c.drawString(318, y, line)
        y -= 13

    # Subscript test line inside left column: S_11, f_0, er
    c.setFont("Helvetica", 10)
    c.drawString(54, 540, "S")
    c.setFont("Helvetica", 6.5)
    c.drawString(61, 537, "11")
    c.setFont("Helvetica", 10)
    c.drawString(70, 540, " < -18 dB at f")
    c.setFont("Helvetica", 6.5)
    c.drawString(133, 537, "0")
    c.setFont("Helvetica", 10)
    c.drawString(139, 540, " = 2.4 GHz (Er = 3.48, tan d = 0.0037)")

    # IEEE Roman booktabs three-rule table (horizontal rules ONLY, NO vertical rules, sparse header!)
    c.setFont("Helvetica-Bold", 9.5)
    c.drawString(54, 502, "TABLE I")
    c.setFont("Helvetica", 9.5)
    c.drawString(54, 490, "SUBSTRATE PARAMETERS AND LOSS COMPARISON")
    c.setLineWidth(1.0)
    c.line(54, 480, 540, 480)  # toprule
    c.setFont("Helvetica-Bold", 9.5)
    c.drawString(60, 466, "Substrate")
    c.drawString(210, 466, "Er")
    c.drawString(320, 466, "tan d")
    c.drawString(430, 466, "Thickness (mm)")
    c.setLineWidth(0.5)
    c.line(54, 458, 540, 458)  # midrule
    c.setFont("Helvetica", 9.5)
    rows = [
        ("Rogers RO4350B", "3.48", "0.0037", "0.508"),
        ("Rogers RO4003C", "3.55", "0.0027", "0.254"),
        ("FR-4 Standard", "4.40", "0.0200", "1.600"),
    ]
    ry = 442
    for mat, er, td, h in rows:
        c.drawString(60, ry, mat)
        c.drawString(210, ry, er)
        c.drawString(320, ry, td)
        c.drawString(430, ry, h)
        ry -= 15
    c.setLineWidth(1.0)
    c.line(54, ry + 6, 540, ry + 6)  # bottomrule

    # Vector plot box + caption (no raster image!)
    c.setLineWidth(0.7)
    c.rect(54, 240, 260, 130)
    c.setStrokeColorRGB(0.0, 0.25, 0.85)
    c.line(54, 340, 140, 270)
    c.line(140, 270, 220, 255)
    c.line(220, 255, 314, 330)
    c.setStrokeColorRGB(0.0, 0.0, 0.0)
    c.setFont("Helvetica", 9.5)
    c.drawString(54, 224, "Fig. I. Measured S11 response across 2.2-2.6 GHz showing")
    c.drawString(54, 212, "better than -18 dB return loss with 50 ohm port matching.")

    c.showPage()
    c.save()
    return path


def _extract_pdf(path: Path, tmp_path: Path, **settings) -> dict[str, list]:
    stat = path.stat()
    rec = FileRecord(
        path=path,
        rel_path=path.name,
        name=path.name,
        ext="pdf",
        size=stat.st_size,
        mtime_ns=stat.st_mtime_ns,
        content_sha256="a" * 64,
        root_id="r",
        root_path=path.parent,
    )
    ctx = ExtractContext(rec, tmp_path / "work", tmp_path / "derived", settings)
    grouped: dict[str, list] = {}
    for draft in pdf_connector.PdfConnector().extract(ctx):
        grouped.setdefault(draft.kind, []).append(draft)
    return grouped


def test_pyproject_docs_extra_includes_pypdfium2() -> None:
    parsed = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    docs_deps = parsed["project"]["optional-dependencies"]["docs"]
    assert any(d.lower().startswith("pypdfium2") for d in docs_deps), (
        f"[docs] extra must include pypdfium2>=4, got {docs_deps}"
    )


def test_wave_search_filters_out_of_band_by_default_across_all_surfaces(tmp_path: Path) -> None:
    lib_home = tmp_path / "lib"
    store = Store.open(lib_home / "dkb.sqlite3")
    try:
        # 1. Fully in-band good curve [2.0, 3.0]
        sig_in = extract_waveform_signature(
            [2.0e9, 2.5e9, 3.0e9], s11_db=[-20.0, -24.0, -20.0], s21_db=[-0.8, -0.5, -0.8], n_bins=5
        )
        # 2. Endpoint-touch only [0.0, 2.0] vs query [2.0, 4.0]
        sig_touch = extract_waveform_signature(
            [0.0, 1.0e9, 2.0e9], s11_db=[-25.0, -25.0, -25.0], s21_db=[-0.5, -0.5, -0.5], n_bins=5
        )
        # 3. Disjoint NaN channel: s11 only in [1,2], s21 only in [3,4]; query [3,4] with s11_max_db
        sig_nan = extract_waveform_signature(
            [1.0e9, 2.0e9, 3.0e9, 4.0e9],
            s11_db=[-22.0, -22.0, math.nan, math.nan],
            s21_db=[math.nan, math.nan, -0.5, -0.5],
            n_bins=4,
        )
        # 4. Partial overlap [2.0, 2.6] vs query [2.0, 4.0] -> cov ~ 0.3, MUST stay with satisfied=False
        sig_partial = extract_waveform_signature(
            [2.0e9, 2.3e9, 2.6e9], s11_db=[-22.0, -22.0, -22.0], s21_db=[-0.5, -0.5, -0.5], n_bins=5
        )
        assert sig_in and sig_touch and sig_nan and sig_partial
        store_signature(store, "in_band", sig_in)
        store_signature(store, "endpoint_touch", sig_touch)
        store_signature(store, "nan_s11_oob", sig_nan)
        store_signature(store, "partial_ov", sig_partial)
        # Ensure web /api/wave-search uses the live DB path (not empty-library demo fallback).
        store.conn.execute(
            "INSERT OR IGNORE INTO assets (asset_id, kind, title, text, fields_json, tags_json, "
            "locator, level, method, evidence_json, created_at) "
            "VALUES ('in_band', 's_param', 'in-band curve', '', '{}', '[]', 's', 1, 'deterministic', '{}', '2026-12-24T00:00:00Z')"
        )
        store.commit()

        # Default allow_out_of_band=False excludes endpoint_touch & nan_s11_oob, keeps partial_ov
        hits = search_by_mask(store, f_min_ghz=2.0, f_max_ghz=4.0, s11_max_db=-15.0, min_coverage=0.8)
        ids = {h["asset_id"] for h in hits}
        assert "in_band" in ids
        assert "partial_ov" in ids
        assert "endpoint_touch" not in ids
        assert "nan_s11_oob" not in ids
        partial_hit = next(h for h in hits if h["asset_id"] == "partial_ov")
        assert 0.0 < partial_hit["coverage_ratio"] < 0.8
        assert partial_hit["satisfied"] is False

        # Dual-channel mask where S11 is NaN in [3,4] and S21 is finite in [3,4]
        dual_hits = search_by_mask(
            store, f_min_ghz=3.0, f_max_ghz=4.0, s11_max_db=-15.0, s21_min_db=-2.0
        )
        assert "nan_s11_oob" not in {h["asset_id"] for h in dual_hits}

        # allow_out_of_band=True restores endpoint_touch
        hits_oob = search_by_mask(
            store, f_min_ghz=2.0, f_max_ghz=4.0, s11_max_db=-15.0, allow_out_of_band=True
        )
        assert "endpoint_touch" in {h["asset_id"] for h in hits_oob}

        # Service layer threading
        svc_res = waveform_search(
            store, f_min_ghz=2.0, f_max_ghz=4.0, s11_max_db=-15.0, min_coverage=0.8
        )
        assert "endpoint_touch" not in {h["asset_id"] for h in svc_res["hits"]}
        svc_oob = waveform_search(
            store,
            f_min_ghz=2.0,
            f_max_ghz=4.0,
            s11_max_db=-15.0,
            allow_out_of_band=True,
        )
        assert "endpoint_touch" in {h["asset_id"] for h in svc_oob["hits"]}

        # MCP surface threading
        srv = build_server(home=lib_home, profile="full")
        ws_tool = next(t for t in srv._tool_manager.list_tools() if t.name == "dkb_wave_search")
        mcp_default = ws_tool.fn(f_min_ghz=2.0, f_max_ghz=4.0, s11_max_db=-15.0, min_coverage=0.8)
        assert "endpoint_touch" not in {h["asset_id"] for h in mcp_default["hits"]}
        mcp_oob = ws_tool.fn(
            f_min_ghz=2.0, f_max_ghz=4.0, s11_max_db=-15.0, allow_out_of_band=True
        )
        assert "endpoint_touch" in {h["asset_id"] for h in mcp_oob["hits"]}

        # CLI surface threading
        runner = CliRunner()
        r_def = runner.invoke(
            app,
            [
                "--home", str(lib_home), "wave-search",
                "--f-min", "2.0", "--f-max", "4.0", "--s11-max=-15", "--min-coverage", "0.8", "--json",
            ],
        )
        assert r_def.exit_code == 0, r_def.output
        assert "endpoint_touch" not in {h["asset_id"] for h in json.loads(r_def.output)["hits"]}

        r_oob = runner.invoke(
            app,
            [
                "--home", str(lib_home), "wave-search",
                "--f-min", "2.0", "--f-max", "4.0", "--s11-max=-15", "--allow-out-of-band", "--json",
            ],
        )
        assert r_oob.exit_code == 0, r_oob.output
        assert "endpoint_touch" in {h["asset_id"] for h in json.loads(r_oob.output)["hits"]}

        # Web /api/wave-search threading
        httpd, app_store = build_app(lib_home, host="127.0.0.1", port=0)
        assert isinstance(httpd, BoundedConcurrentHTTPServer)
        port = httpd.server_address[1]
        import threading

        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/api/wave-search?f_min=2.0&f_max=4.0&s11_max=-15&min_coverage=0.8"
            ) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            assert "endpoint_touch" not in {h["asset_id"] for h in data["results"]}
            assert data["query"]["allow_out_of_band"] is False
            assert data["query"]["min_coverage"] == 0.8

            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/api/wave-search?f_min=2.0&f_max=4.0&s11_max=-15&allow_out_of_band=true"
            ) as resp:
                data_oob = json.loads(resp.read().decode("utf-8"))
            assert "endpoint_touch" in {h["asset_id"] for h in data_oob["results"]}
            assert data_oob["query"]["allow_out_of_band"] is True
        finally:
            httpd.shutdown()
            httpd.server_close()
            app_store.close()
    finally:
        store.close()


def test_enh05_ieee_two_col_pdf_booktabs_facets_and_vector_plot(tmp_path: Path) -> None:
    pdf_path = _build_ieee_two_col_pdf(tmp_path / "ieee_wilkinson.pdf")
    kinds = _extract_pdf(pdf_path, tmp_path, ocr=False, digitize_pdf_figures=True)

    doc = kinds["document"][0]
    assert doc.fields["substrate_name"].upper().replace(" ", "") in ("ROGERSRO4350B", "RO4350B")
    assert doc.fields["er"] == pytest.approx(3.48)
    assert doc.fields["tan_delta"] == pytest.approx(0.0037)
    assert doc.fields["h_mm"] == pytest.approx(0.508)
    assert doc.fields["f_min_ghz"] == pytest.approx(2.2)
    assert doc.fields["f_max_ghz"] == pytest.approx(2.6)
    assert doc.fields["s11_db"] == pytest.approx(-18.0)
    assert doc.fields["bw_ghz"] == pytest.approx(0.4)
    assert doc.fields["il_db"] == pytest.approx(0.6)

    # XY-cut 2-column reading order: LEFT_MARKER_END must appear before RIGHT_MARKER_TOP.
    full_sec_text = "\n".join(s.text for s in kinds["section"])
    assert "LEFT_MARKER_TOP" in full_sec_text and "RIGHT_MARKER_TOP" in full_sec_text
    assert full_sec_text.index("LEFT_MARKER_END") < full_sec_text.index("RIGHT_MARKER_TOP")

    # Split subscript merge preserved S_11 and f_0.
    assert "S_11" in full_sec_text
    assert "f_0" in full_sec_text

    # Bold body-size headings recognized.
    assert "I. INTRODUCTION" in doc.fields.get("outline", [])
    assert "II. DESIGN METHODOLOGY" in doc.fields.get("outline", [])

    # Roman numeral caption & multi-line continuation + booktabs three-rule table extracted.
    tables = kinds.get("table") or []
    assert len(tables) == 1
    cap = tables[0].fields["caption"] or ""
    assert cap.startswith("TABLE I")
    assert "SUBSTRATE PARAMETERS" in cap
    assert len(tables[0].fields["rows"]) == 4
    assert tables[0].fields["substrate_specs"]["er"] == pytest.approx(3.48)

    # Vector-plot caption fallback + RF hints + opt-in curve_extraction field.
    figures = kinds.get("figure") or []
    assert len(figures) == 1
    assert figures[0].fields["vector_plot"] is True
    assert "Fig. I." in (figures[0].fields["caption"] or "")
    assert "return loss" in (figures[0].fields["caption"] or "").lower()
    assert figures[0].fields["rf_figure_hints"]["frequencies"]
    assert "curve_extraction" in figures[0].fields

    # Structured design facet emitted (searchable by find_designs_by_spec & context_pack).
    designs = kinds.get("design") or []
    assert len(designs) == 1
    assert designs[0].fields["er"] == pytest.approx(3.48)
    assert designs[0].fields["f_min_ghz"] == pytest.approx(2.2)

    # Caption regex rejects lowercase English words.
    assert pdf_connector._CAPTION.match("TABLE I")
    assert pdf_connector._CAPTION.match("TABLE III. RESULTS")
    assert pdf_connector._CAPTION.match("Table 1.1 Params")
    assert not pdf_connector._CAPTION.match("Table in this section shows")
    assert not pdf_connector._CAPTION.match("Figure is plotted below")

    # Also verify _is_table accepts sparse/merged booktabs header row.
    assert pdf_connector._is_table(
        [["Substrate", "", "Loss"], ["RO4350B", "3.48", "0.0037"], ["FR-4", "4.4", "0.02"]],
        unruled=True,
    )


def test_e2e_agent_directory_ingestion_retrieval_and_ab_benchmark(tmp_path: Path) -> None:
    """Full cold-start Agent lifecycle on a realistic multi-format RF project directory."""
    proj = tmp_path / "rf_project"
    nda_dir = tmp_path / "nda_project"
    lib_home = tmp_path / "kb_lib"
    proj.mkdir(parents=True)
    nda_dir.mkdir(parents=True)

    # 1. IEEE 2-column PDF with Roman booktabs table & vector plot
    _build_ieee_two_col_pdf(proj / "papers" / "ieee_wilkinson_ro4350b.pdf")

    # 2. In-band .s2p / .s4p + out-of-band distractors
    _write_s2p(
        proj / "sparam" / "wilkinson_2g4_good.s2p",
        [2.0, 2.2, 2.4, 2.6, 2.8],
        s11_db=-22.0,
        s21_db=-3.3,
        comment="Wilkinson 2.4 GHz measured good",
    )
    _write_s4p(proj / "sparam" / "branchline_2g4.s4p", [2.2, 2.4, 2.6], s11_db=-20.0, s21_db=-3.2)
    _write_s2p(
        proj / "sparam" / "distractor_touch_0g5_2g0.s2p",
        [0.5, 1.0, 1.5, 2.0],
        s11_db=-28.0,
        s21_db=-0.3,
        comment="Endpoint-touch distractor",
    )
    _write_s2p(
        proj / "sparam" / "distractor_xband_9_10.s2p",
        [9.0, 9.5, 10.0],
        s11_db=-25.0,
        s21_db=-0.4,
        comment="X-band out-of-band distractor",
    )

    # 3. VNA CSV
    (proj / "vna").mkdir(parents=True)
    (proj / "vna" / "wilkinson_vna_sweep.csv").write_text(
        "freq_ghz,dB(S11),dB(S21)\n2.0,-16.0,-3.5\n2.4,-24.0,-3.2\n2.8,-17.0,-3.4\n",
        encoding="utf-8",
    )

    # 4. YAML datasheets
    (proj / "datasheets").mkdir(parents=True)
    (proj / "datasheets" / "ro4350b_laminate.yaml").write_text(
        "name: RO4350B\nkind: laminate\ner: 3.48\ndf: 0.0037\nh_mm: 0.508\nnotes: Low-loss ceramic hydrocarbon\n",
        encoding="utf-8",
    )
    (proj / "datasheets" / "fr4_laminate.yaml").write_text(
        "name: FR4\nkind: laminate\ner: 4.4\ndf: 0.02\nh_mm: 1.6\nnotes: Standard epoxy glass FR-4\n",
        encoding="utf-8",
    )

    # 5. Markdown notes
    (proj / "notes").mkdir(parents=True)
    (proj / "notes" / "wilkinson_tuning.md").write_text(
        "# Wilkinson Power Divider Tuning Guide\n\n"
        "Set nominal arm_len_mm = 18.6 mm on RO4350B (0.508 mm) for 2.4 GHz center.\n"
        "If f_meas drifts high above 2.5 GHz, lengthen arm_len_mm by 0.25 mm.\n"
        "Use a 100 ohm thin-film isolation resistor between output ports.\n",
        encoding="utf-8",
    )

    # 6. Synthetic rfauto run folder (meta.json + recipe.snapshot.yaml + results/metrics.json + trials/)
    run_dir = proj / "runs" / "wilkinson_ro4350b_01"
    (run_dir / "results").mkdir(parents=True)
    (run_dir / "trials").mkdir(parents=True)
    (run_dir / "meta.json").write_text(
        json.dumps({
            "run_id": "wilk-ro4350b-01",
            "model": "wilkinson_power_divider",
            "adapter": "hfss",
            "substrate": "RO4350B",
            "params": {"arm_len_mm": 18.6, "trace_w_mm": 1.12, "r_iso_ohm": 100.0},
        }),
        encoding="utf-8",
    )
    (run_dir / "recipe.snapshot.yaml").write_text(
        yaml.safe_dump({
            "name": "wilkinson_ro4350b_01",
            "template": "wilkinson_power_divider",
            "substrate": {"name": "RO4350B", "er": 3.48, "h_mm": 0.508},
            "params": {"arm_len_mm": 18.6, "trace_w_mm": 1.12, "r_iso_ohm": 100.0},
            "objectives": {"band_ghz": [2.3, 2.5], "s11_max_db": -15.0},
        }),
        encoding="utf-8",
    )
    (run_dir / "results" / "metrics.json").write_text(
        json.dumps({
            "template_family": "wilkinson_power_divider",
            "band_ghz": [2.3, 2.5],
            "verdict": "PASS",
            "cost": 0.12,
            "params": {"arm_len_mm": 18.6, "trace_w_mm": 1.12, "r_iso_ohm": 100.0},
            "metrics": {"s11_db_max_in_band": -21.5, "s21_db_min_in_band": -3.35},
        }),
        encoding="utf-8",
    )
    for t_idx, (arm_l, cost_v, s11_v) in enumerate([(18.4, 0.18, -19.5), (18.6, 0.12, -21.5), (18.8, 0.16, -20.2)]):
        (run_dir / "trials" / f"trial_{t_idx}.json").write_text(
            json.dumps({
                "trial_number": t_idx,
                "verdict": "PASS",
                "cost": cost_v,
                "params": {"arm_len_mm": arm_l, "trace_w_mm": 1.12, "r_iso_ohm": 100.0},
                "metrics": {"s11_db_max_in_band": s11_v, "s21_db_min_in_band": -3.35},
            }),
            encoding="utf-8",
        )

    # 7. Separate NDA directory (must NEVER leak!)
    (nda_dir / "classified_notes.md").write_text(
        "# NDA_SECRET_TOKEN_9921 Wilkinson Secret Design\n\nConfidential arm_len_mm = 99.9 mm.\n",
        encoding="utf-8",
    )
    _write_s2p(
        nda_dir / "classified_nda.s2p",
        [2.2, 2.4, 2.6],
        s11_db=-35.0,
        s21_db=-3.05,
        comment="NDA_SECRET_TOKEN_9921",
    )

    # Cold-start CLI lifecycle: init -> add-root -> scan
    runner = CliRunner()
    assert runner.invoke(app, ["--home", str(lib_home), "init"]).exit_code == 0
    assert runner.invoke(app, ["--home", str(lib_home), "root", "add", "proj", str(proj)]).exit_code == 0
    assert (
        runner.invoke(app, ["--home", str(lib_home), "root", "add", "secret", str(nda_dir), "--nda"]).exit_code == 0
    )
    scan_res = runner.invoke(app, ["--home", str(lib_home), "scan"])
    assert scan_res.exit_code == 0, scan_res.output

    # Build eval retrieval set & task set (exercising all 4 newly registered _TOOLS!)
    eval_set = tmp_path / "eval_set.yaml"
    eval_set.write_text(
        yaml.safe_dump([
            {
                "query": "SUBSTRATE PARAMETERS RO4350B 3.48 0.0037",
                "expect": {"file": "papers/ieee_wilkinson_ro4350b.pdf"},
            },
            {
                "query": "100 ohm thin-film isolation resistor arm_len_mm",
                "expect": {"file": "notes/wilkinson_tuning.md"},
            },
            {
                "query": "RO4350B hydrocarbon ceramic laminate",
                "expect": {"file": "datasheets/ro4350b_laminate.yaml"},
            },
            {
                "query": "FR4 epoxy glass standard",
                "expect": {"file": "datasheets/fr4_laminate.yaml"},
            },
            {
                "query": "trial 1 cost 0.12 hfss",
                "expect": {"file": "runs/wilkinson_ro4350b_01/meta.json"},
            },
            {
                "query": "wilkinson_vna_sweep",
                "expect": {"file": "vna/wilkinson_vna_sweep.csv"},
            },
        ]),
        encoding="utf-8",
    )
    ev_res = runner.invoke(
        app,
        ["--home", str(lib_home), "eval", "--set", str(eval_set), "--k", "5", "--json"],
    )
    assert ev_res.exit_code == 0, ev_res.output
    ev_json = json.loads(ev_res.output)
    recall_k = ev_json.get("recall_at_k")
    mrr_k = ev_json.get("mrr")
    assert recall_k is not None and recall_k >= 0.95, ev_json
    assert mrr_k is not None and mrr_k >= 0.88, ev_json

    task_set = tmp_path / "eval_tasks.yaml"
    task_set.write_text(
        yaml.safe_dump({
            "tasks": [
                {
                    "id": "t-search-assets",
                    "tool": "search_assets",
                    "inputs": {"text": "isolation resistor arm_len_mm", "limit": 5},
                    "expect": {"min_matches": 1},
                },
                {
                    "id": "t-context-pack",
                    "tool": "context_pack",
                    "inputs": {"query": "RO4350B 2.4 GHz wilkinson"},
                    "expect": {"min_matches": 1, "template_family": "wilkinson_power_divider"},
                },
                {
                    "id": "t-compare-parts",
                    "tool": "compare_parts",
                    "inputs": {"names": ["RO4350B", "FR4"]},
                    "expect": {
                        "fields_present": ["parts", "matrix", "metrics", "coverage", "derived"],
                    },
                },
                {
                    "id": "t-wave-fingerprint",
                    "tool": "wave_fingerprint",
                    "inputs": {"target": str(proj / "sparam" / "wilkinson_2g4_good.s2p")},
                    "expect": {
                        "fields_present": [
                            "fingerprint_summary", "derived", "port_pair", "source_file",
                        ],
                        "numeric_bounds": {
                            "n_points": [5, 5],
                        },
                    },
                },
                {
                    "id": "t-wave-search-mask",
                    "tool": "waveform_search",
                    "inputs": {"f_min_ghz": 2.2, "f_max_ghz": 2.6, "s11_max_db": -15.0},
                    "expect": {"min_matches": 1},
                },
                {
                    "id": "t-find-spec-pdf",
                    "tool": "find_designs_by_spec",
                    "inputs": {"band_ghz": [2.2, 2.6], "substrate": "RO4350B"},
                    "expect": {"min_matches": 1},
                },
            ]
        }),
        encoding="utf-8",
    )
    tk_res = runner.invoke(app, ["--home", str(lib_home), "eval", "--tasks", str(task_set), "--json"])
    assert tk_res.exit_code == 0, tk_res.output
    tk_json = json.loads(tk_res.output)
    assert tk_json["passed"] == tk_json["tasks"], tk_json
    if tk_json["citations_total"] > 0:
        assert tk_json["citations_verified"] == tk_json["citations_total"]

    # Check wave-search: 0 out-of-band leakage & 0 NDA leaks
    ws_res = runner.invoke(
        app,
        [
            "--home", str(lib_home), "wave-search",
            "--f-min", "2.0", "--f-max", "2.8", "--s11-max=-15", "--json",
        ],
    )
    assert ws_res.exit_code == 0, ws_res.output
    ws_json = json.loads(ws_res.output)
    assert ws_json["hits"]
    assert all(h["coverage_ratio"] > 0.0 for h in ws_json["hits"])
    assert "NDA_SECRET_TOKEN_9921" not in ws_res.output

    # Verify PDF substrate/table extraction in design_facets + SCHEMA_VERSION == 15 + 0 NDA leaks
    store = Store.open(lib_home / "dkb.sqlite3")
    try:
        assert SCHEMA_VERSION == 15
        pdf_facets = store.conn.execute(
            "SELECT substrate, er, h_mm, f_min_ghz, f_max_ghz FROM design_facets WHERE kind = 'design'"
        ).fetchall()
        assert len(pdf_facets) >= 1
        assert any(
            row["er"] == pytest.approx(3.48) and row["f_min_ghz"] == pytest.approx(2.2)
            for row in pdf_facets
        )

        # find_designs_by_spec & context_pack retrieve PDF paper by substrate & band
        found_pdf = find_by_spec(store, band_ghz=[2.2, 2.6], substrate="RO4350B", kinds=["design"])
        assert found_pdf["total_matches"] >= 1
        cp = context_pack(store, "RO4350B 2.4 GHz")
        assert any(it["kind"] == "design" for it in cp["items"])
        assert "NDA_SECRET_TOKEN_9921" not in json.dumps(cp)

        # Verify zero NDA leak via MCP dkb_wave_search & dkb_search
        srv = build_server(home=lib_home, profile="full")
        tools = {t.name: t.fn for t in srv._tool_manager.list_tools()}
        mcp_s = tools["dkb_search"](query="NDA_SECRET_TOKEN_9921")
        assert mcp_s["total"] == 0
        mcp_w = tools["dkb_wave_search"](f_min_ghz=2.0, f_max_ghz=2.8, s11_max_db=-15.0)
        assert all(h["coverage_ratio"] > 0.0 for h in mcp_w["hits"])
        assert "NDA_SECRET_TOKEN_9921" not in json.dumps(mcp_w)

        # 3-arm Agent A/B pipeline contract test (MockAdapter checks wiring/citations/scoring, not real LLM lift).
        ab_task = ABTask(
            task_id="wilkinson-ro4350b-ab",
            template="wilkinson_power_divider",
            question="Recommend starting arm_len_mm and tuning rule for RO4350B 2.4 GHz Wilkinson.",
            required_keywords=("arm_len_mm", "wilkinson_power_divider"),
            numeric_ranges={"arm_len_mm": (18.0, 19.2)},
            raw_doc_snippets=(
                "Set arm_len_mm near 18.6 mm after checking RO4350B 2.4 GHz wilkinson_power_divider.",
            ),
            raw_char_budget=500,
            compact_char_budget=2400,
        )
        ab_report = run_ab([ab_task], MockAdapter(), store=store)
        s_bare = ab_report["summary"]["bare"]["mean_score"]
        s_raw = ab_report["summary"]["raw_docs"]["mean_score"]
        s_kb = ab_report["summary"]["compact_kb"]["mean_score"]
        assert s_kb > s_raw > s_bare, f"Expected compact_kb > raw_docs > bare, got {s_kb}, {s_raw}, {s_bare}"
        assert ab_report["summary"]["compact_kb"]["total_citations_verified"] >= 1
    finally:
        store.close()


def test_digitize_pdf_figures_config_wires_through_dkb_scan(tmp_path: Path) -> None:
    """Enabling [ingest] digitize_pdf_figures = true via dkb.toml invalidates cache and runs during scan."""
    from design_kb.config import LibraryConfig

    docs_dir = tmp_path / "docs"
    lib_home = tmp_path / "cfg_lib"
    _build_ieee_two_col_pdf(docs_dir / "ieee_wilkinson.pdf")

    runner = CliRunner()
    assert runner.invoke(app, ["--home", str(lib_home), "init"]).exit_code == 0
    assert runner.invoke(app, ["--home", str(lib_home), "root", "add", "docs", str(docs_dir)]).exit_code == 0
    assert runner.invoke(app, ["--home", str(lib_home), "scan"]).exit_code == 0

    store = Store.open(lib_home / "dkb.sqlite3")
    try:
        figs_off = store.conn.execute("SELECT fields_json FROM assets WHERE kind = 'figure'").fetchall()
        assert len(figs_off) >= 1
        assert all("curve_extraction" not in json.loads(r["fields_json"]) for r in figs_off)
    finally:
        store.close()

    # Toggle via real dkb.toml [ingest] config (no ctx.settings bypass).
    cfg_path = lib_home / "dkb.toml"
    existing = cfg_path.read_text(encoding="utf-8") if cfg_path.is_file() else ""
    if "digitize_pdf_figures" in existing:
        updated = existing.replace("digitize_pdf_figures = false", "digitize_pdf_figures = true")
    elif "[ingest]" in existing:
        updated = existing.replace("[ingest]", "[ingest]\ndigitize_pdf_figures = true", 1)
    else:
        updated = existing.rstrip() + "\n\n[ingest]\ndigitize_pdf_figures = true\n"
    cfg_path.write_text(updated, encoding="utf-8")
    assert LibraryConfig.load(lib_home).ingest.digitize_pdf_figures is True

    scan_on = runner.invoke(app, ["--home", str(lib_home), "scan"])
    assert scan_on.exit_code == 0, scan_on.output

    store = Store.open(lib_home / "dkb.sqlite3")
    try:
        figs_on = store.conn.execute("SELECT fields_json FROM assets WHERE kind = 'figure'").fetchall()
        assert len(figs_on) >= 1
        assert all("curve_extraction" in json.loads(r["fields_json"]) for r in figs_on)
    finally:
        store.close()


def test_v070_version_and_no_new_top_level_modules(tmp_path: Path) -> None:
    assert __version__ == "0.10.1"
    assert SCHEMA_VERSION == 15
    parsed = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert parsed["project"]["version"] == "0.10.1"
    assert len(parsed["project"]["dependencies"]) == 2
    # Assert no new top-level src/design_kb/*.py modules were added relative to baseline v0.6.0 (7ccf0ef).
    current_top = {p.name for p in (REPO_ROOT / "src" / "design_kb").glob("*.py")}
    assert len(current_top) == 87, f"Expected 87 top-level src/design_kb/*.py modules, got {len(current_top)}"
    # Quick sanity check that python -m design_kb works cleanly
    proc = subprocess.run(
        [sys.executable, "-m", "design_kb", "--help"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    # Ensure reportlab pdfkit helper still builds simple PDFs cleanly (strictly inside tmp_path)
    out_pdf = build_pdf(
        tmp_path / "noop_check.pdf",
        [PdfPage(text=[Text(72, 700, "Simple check")])],
    )
    assert out_pdf.is_file() and out_pdf.stat().st_size > 0
