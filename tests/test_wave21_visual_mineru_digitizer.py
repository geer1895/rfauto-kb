"""Tests for Wave 21C: visual_index, mineru_marker bridge, and plot_digitizer."""

from __future__ import annotations

import math
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from design_kb.connectors.mineru_marker import MinerUMarkerBridge
from design_kb.connectors.pdf import PdfConnector
from design_kb.contracts import ExtractContext, FileRecord
from design_kb.plot_digitizer import (
    digitize_image_plot,
    digitize_svg_plot,
    search_by_digitized_plot,
)
from design_kb.store import Store
from design_kb.visual_index import (
    DeterministicVisualPatchEncoder,
    ExternalVlmVisualEncoder,
    index_visual_pages,
    pack_patches,
    search_visual_pages,
    unpack_patches,
)
from design_kb.waveforms import extract_waveform_signature, store_signature


def _make_store(tmp_path: Path) -> Store:
    return Store.open(tmp_path / "kb.sqlite3")


def _make_file_ctx(
    tmp_path: Path,
    pdf_path: Path,
    *,
    settings: dict | None = None,
) -> ExtractContext:
    stat = pdf_path.stat()
    rec = FileRecord(
        path=pdf_path,
        rel_path=pdf_path.name,
        name=pdf_path.name,
        ext="pdf",
        size=stat.st_size,
        mtime_ns=stat.st_mtime_ns,
        content_sha256="0" * 64,
        root_id="root1",
        root_path=pdf_path.parent,
    )
    return ExtractContext(
        file=rec,
        work_dir=tmp_path / "work",
        derived_dir=tmp_path / "derived",
        settings=settings or {},
    )


def _write_minimal_pdf(path: Path, text: str = "Patch antenna at 2.4 GHz return loss report") -> None:
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode("latin-1")
    objs = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        (
            b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>\nendobj\n"
        ),
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        (
            f"5 0 obj\n<< /Length {len(stream)} >>\nstream\n".encode("ascii")
            + stream
            + b"\nendstream\nendobj\n"
        ),
    ]
    buf = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objs:
        offsets.append(len(buf))
        buf.extend(obj)
    xref_pos = len(buf)
    buf.extend(f"xref\n0 {len(offsets)}\n".encode("ascii"))
    buf.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.extend(
        f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    path.write_bytes(bytes(buf))


def _make_resonant_s11_db(freqs_ghz: list[float], f_res: float = 2.45, depth_db: float = -24.0) -> list[float]:
    vals: list[float] = []
    for f in freqs_ghz:
        detune = (f - f_res) / 0.12
        lorentz = 1.0 / (1.0 + detune * detune)
        vals.append(-1.5 + (depth_db + 1.5) * lorentz)
    return vals


# ------------------------------------------------------------------ visual_index


def test_patch_pack_unpack_roundtrip() -> None:
    mat = [[1.5, -2.25, 0.0, 3.75], [-0.5, 4.0, 1.25, -8.0]]
    blob = pack_patches(mat)
    assert len(blob) == 2 * 4 * 4
    restored = unpack_patches(blob, patch_dim=4)
    assert len(restored) == 2
    for row_a, row_b in zip(mat, restored, strict=True):
        for a, b in zip(row_a, row_b, strict=True):
            assert math.isclose(a, b, rel_tol=1e-6, abs_tol=1e-6)
    with pytest.raises(ValueError):
        unpack_patches(blob + b"\x00", patch_dim=4)


def test_visual_index_and_maxsim_search(tmp_path: Path) -> None:
    pil_image = pytest.importorskip("PIL.Image")
    red_path = tmp_path / "red_plot.png"
    blue_path = tmp_path / "blue_plot.png"
    pil_image.new("RGB", (64, 64), (220, 30, 30)).save(red_path)
    pil_image.new("RGB", (64, 64), (20, 50, 230)).save(blue_path)

    store = _make_store(tmp_path)
    enc = DeterministicVisualPatchEncoder(grid=4, patch_dim=32)

    r_red = index_visual_pages(store, red_path, encoder=enc, text_hints={1: "red smith chart"})
    r_blue = index_visual_pages(store, blue_path, encoder=enc, text_hints={1: "blue s11 return loss"})
    assert r_red["status"] == "ok" and r_red["pages_indexed"] == 1
    assert r_blue["status"] == "ok" and r_blue["pages_indexed"] == 1
    assert r_blue["derived"] is True and r_blue["not_a_solver_result"] is True

    res = search_visual_pages(store, "blue s11", encoder=enc, top_k=5)
    assert res["n_pages_searched"] == 2
    assert res["encoder"] == enc.name
    assert res["derived"] is True
    assert res["not_a_solver_result"] is True
    assert len(res["hits"]) == 2
    assert res["hits"][0]["page_id"] == r_blue["page_ids"][0]
    assert res["hits"][0]["score"] > res["hits"][1]["score"]
    store.close()


def test_visual_index_pdf_unavailable_without_pypdfium2(tmp_path: Path) -> None:
    pdf_path = tmp_path / "doc.pdf"
    _write_minimal_pdf(pdf_path)
    store = _make_store(tmp_path)
    import builtins

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "pypdfium2":
            raise ImportError("simulated missing pypdfium2")
        return real_import(name, *args, **kwargs)

    with patch.object(builtins, "__import__", side_effect=fake_import):
        res = index_visual_pages(store, pdf_path)
    assert res["status"] == "unavailable"
    assert res["pages_indexed"] == 0
    store.close()


def test_external_vlm_encoder_rejects_remote_unless_opted_in() -> None:
    with pytest.raises(ValueError, match="non-loopback"):
        ExternalVlmVisualEncoder("https://example.com/encode")
    with pytest.raises(ValueError, match="scheme"):
        ExternalVlmVisualEncoder("file:///tmp/model")
    local = ExternalVlmVisualEncoder("http://127.0.0.1:8080/encode")
    assert local.allow_remote is False
    remote = ExternalVlmVisualEncoder("https://example.com/encode", allow_remote=True)
    assert remote.allow_remote is True


# ------------------------------------------------------------------ mineru_marker + pdf.py


def test_mineru_marker_unavailable_and_mocked_cli(tmp_path: Path) -> None:
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    pdf_path = src_dir / "paper.pdf"
    _write_minimal_pdf(pdf_path)
    before_files = sorted(p.name for p in src_dir.iterdir())

    bridge = MinerUMarkerBridge("mineru")
    with patch("design_kb.connectors.mineru_marker.shutil.which", return_value=None):
        assert bridge.is_available() is False
        with pytest.raises(RuntimeError, match="not installed"):
            bridge.convert_pdf_to_markdown(pdf_path, tmp_path / "work1")

    def fake_run(cmd, cwd, capture_output, text, encoding, errors, timeout, check):
        assert "-o" in cmd
        out_dir = Path(cmd[cmd.index("-o") + 1])
        input_pdf = Path(cmd[cmd.index("-p") + 1])
        # Input copied into work_dir, never pointed directly at src_dir.
        assert input_pdf.parent.resolve() == Path(cwd).resolve()
        assert out_dir.is_relative_to(Path(cwd))
        (out_dir / "result.md").write_text(
            "# Patch Antenna\n\n"
            "Resonant frequency is $f_0 = 2.45\\,\\text{GHz}$.\n\n"
            "$$\nS_{11} = \\frac{Z_L - Z_0}{Z_L + Z_0}\n$$\n\n"
            "Table 1 Measured metrics\n"
            "| Param | Value |\n"
            "| --- | --- |\n"
            "| f0 | 2.45 GHz |\n"
            "| S11 | -24 dB |\n",
            encoding="utf-8",
        )
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    work2 = tmp_path / "work2"
    with (
        patch("design_kb.connectors.mineru_marker.shutil.which", return_value="/fake/mineru"),
        patch.object(subprocess, "run", side_effect=fake_run),
    ):
        md = bridge.convert_pdf_to_markdown(pdf_path, work2)

    assert "S_{11}" in md
    assert sorted(p.name for p in src_dir.iterdir()) == before_files

    ctx = _make_file_ctx(tmp_path, pdf_path, settings={"pdf_backend": "mineru"})
    drafts = bridge.parse_markdown_to_drafts(md, ctx, method="tool")
    kinds = {d.kind for d in drafts}
    assert {"document", "section", "table"}.issubset(kinds)
    table_drafts = [d for d in drafts if d.kind == "table"]
    assert len(table_drafts) == 1
    assert table_drafts[0].fields["caption"] == "Table 1 Measured metrics"
    assert table_drafts[0].fields["rows"][1] == ["f0", "2.45 GHz"]
    formula_drafts = [d for d in drafts if d.kind == "section" and d.fields.get("display_math")]
    assert len(formula_drafts) == 1
    assert "Z_L - Z_0" in formula_drafts[0].fields["formula"]
    inline_drafts = [d for d in drafts if d.kind == "section" and d.fields.get("formulas")]
    assert len(inline_drafts) == 1
    assert "$f_0 = 2.45\\,\\text{GHz}$" in inline_drafts[0].fields["formulas"]


def test_pdf_connector_default_unchanged_and_mineru_fallback(tmp_path: Path) -> None:
    pdf_path = tmp_path / "sample.pdf"
    _write_minimal_pdf(pdf_path, "Antenna gain test 2.4 GHz return loss report")
    conn = PdfConnector()

    ctx_default = _make_file_ctx(tmp_path / "d1", pdf_path, settings={})
    drafts_default = list(conn.extract(ctx_default))
    doc_default = next(d for d in drafts_default if d.kind == "document")
    assert doc_default.fields["pdf_backend"] == "default"
    assert not any("mineru" in n.lower() for n in doc_default.fields.get("notes", []))

    ctx_mineru = _make_file_ctx(tmp_path / "d2", pdf_path, settings={"pdf_backend": "mineru"})
    with patch("design_kb.connectors.mineru_marker.shutil.which", return_value=None):
        drafts_fb = list(conn.extract(ctx_mineru))
    doc_fb = next(d for d in drafts_fb if d.kind == "document")
    assert doc_fb.fields["pdf_backend"] == "default"
    assert any("mineru" in n.lower() for n in doc_fb.fields.get("notes", []))


# ------------------------------------------------------------------ plot_digitizer


def test_digitize_svg_plot_and_xxe_rejection() -> None:
    f_min, f_max = 1.0, 4.0
    y_min, y_max = -30.0, 0.0
    px0, py0, pw, ph = 50.0, 20.0, 500.0, 300.0

    freqs = [f_min + i * (f_max - f_min) / 120 for i in range(121)]
    dbs = _make_resonant_s11_db(freqs, f_res=2.45, depth_db=-24.0)
    pts = " ".join(
        f"{px0 + (f - f_min) / (f_max - f_min) * pw:.2f},"
        f"{py0 + (y_max - db) / (y_max - y_min) * ph:.2f}"
        for f, db in zip(freqs, dbs, strict=True)
    )
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 600 360">'
        f'<rect x="{px0}" y="{py0}" width="{pw}" height="{ph}" fill="none" stroke="black"/>'
        f'<line x1="{px0}" y1="{py0 + 100}" x2="{px0 + pw}" y2="{py0 + 100}" stroke="gray"/>'
        f'<polyline points="{pts}" fill="none" stroke="blue" stroke-width="2"/>'
        "</svg>"
    )
    res = digitize_svg_plot(
        svg,
        f_min_ghz=f_min,
        f_max_ghz=f_max,
        y_min_db=y_min,
        y_max_db=y_max,
        param="S11",
        n_points=121,
    )
    assert res["source"] == "svg_digitized"
    assert res["derived"] is True and res["not_a_solver_result"] is True
    assert res["n_points"] == 121
    min_idx = min(range(len(res["values_db"])), key=lambda i: res["values_db"][i])
    assert abs(res["freqs_ghz"][min_idx] - 2.45) <= 0.05
    assert abs(res["values_db"][min_idx] - (-24.0)) <= 0.5

    xxe_svg = '<!DOCTYPE svg [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><svg></svg>'
    with pytest.raises(ValueError, match="DTD/ENTITY"):
        digitize_svg_plot(xxe_svg, f_min_ghz=1.0, f_max_ghz=4.0, y_min_db=-30.0, y_max_db=0.0)


def test_digitize_image_plot_blue_curve(tmp_path: Path) -> None:
    pil_image = pytest.importorskip("PIL.Image")
    pil_draw = pytest.importorskip("PIL.ImageDraw")

    w, h = 440, 320
    px0, py0, px1, py1 = 40, 20, 400, 280
    img = pil_image.new("RGB", (w, h), (255, 255, 255))
    draw = pil_draw.Draw(img)
    draw.rectangle([px0, py0, px1, py1], outline=(20, 20, 20), width=2)

    f_min, f_max = 1.0, 4.0
    y_min, y_max = -30.0, 0.0
    coords = []
    for x in range(px0 + 2, px1 - 1):
        f = f_min + ((x - px0) / (px1 - px0)) * (f_max - f_min)
        db = _make_resonant_s11_db([f], f_res=2.5, depth_db=-22.0)[0]
        y = int(round(py0 + ((y_max - db) / (y_max - y_min)) * (py1 - py0)))
        coords.append((x, y))
    draw.line(coords, fill=(10, 40, 235), width=3)

    img_path = tmp_path / "s11_blue.png"
    img.save(img_path)

    res = digitize_image_plot(
        img_path,
        f_min_ghz=f_min,
        f_max_ghz=f_max,
        y_min_db=y_min,
        y_max_db=y_max,
        param="S11",
        trace_color="auto",
        n_points=101,
    )
    assert res["source"] == "image_digitized"
    assert res["trace_color_used"] == "blue"
    assert res["derived"] is True and res["not_a_solver_result"] is True
    min_idx = min(range(len(res["values_db"])), key=lambda i: res["values_db"][i])
    assert abs(res["freqs_ghz"][min_idx] - 2.5) <= 0.08
    assert abs(res["values_db"][min_idx] - (-22.0)) <= 1.2


def test_search_by_digitized_plot_matches_waveform_signature(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    freqs_ghz = [1.0 + i * (3.0 / 60) for i in range(61)]
    freqs_hz = [f * 1e9 for f in freqs_ghz]
    s11_match = _make_resonant_s11_db(freqs_ghz, f_res=2.45, depth_db=-24.0)
    s11_other = _make_resonant_s11_db(freqs_ghz, f_res=3.6, depth_db=-18.0)

    sig_match = extract_waveform_signature(freqs_hz, s11_db=s11_match, n_ports=1)
    sig_other = extract_waveform_signature(freqs_hz, s11_db=s11_other, n_ports=1)
    assert sig_match is not None and sig_other is not None
    store_signature(store, "asset:match", sig_match)
    store_signature(store, "asset:other", sig_other)
    store.conn.commit()

    digitized = {
        "param": "S11",
        "freqs_ghz": freqs_ghz,
        "values_db": s11_match,
        "source": "svg_digitized",
    }
    res = search_by_digitized_plot(store, digitized, limit=5)
    assert res["derived"] is True and res["not_a_solver_result"] is True
    assert res["source"] == "svg_digitized"
    assert res["mode"] == "curve"
    assert len(res["hits"]) == 2
    assert res["hits"][0]["asset_id"] == "asset:match"
    assert res["hits"][0]["score"] > res["hits"][1]["score"]
    store.close()
