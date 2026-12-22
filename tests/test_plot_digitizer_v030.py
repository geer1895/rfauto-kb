"""Tests for v0.3.0 S-parameter plot digitizer polish and Touchstone export."""

from __future__ import annotations

import ast
import hashlib
import math
from pathlib import Path

import pytest
from typer.testing import CliRunner

from design_kb import plot_digitizer as pd
from design_kb.cli import app

runner = CliRunner()


def _s11_truth_db(f_ghz: float) -> float:
    # Smooth return-loss notch centered at 3.5 GHz (-28 dB dip).
    return -3.0 - 25.0 * math.exp(-((f_ghz - 3.5) / 0.45) ** 2)


def _s21_truth_db(f_ghz: float) -> float:
    # Bandpass transmission centered at 3.5 GHz (-1.5 dB passband, -22 dB skirts).
    return -22.0 + 20.5 * math.exp(-((f_ghz - 3.5) / 0.85) ** 2)


def _render_synthetic_plot(
    out_png: Path,
    *,
    w: int = 560,
    h: int = 380,
    dashed_s21: bool = False,
    with_legend: bool = True,
    with_grid: bool = True,
) -> tuple[int, int, int, int]:
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (w, h), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    x0, y0, x1, y1 = 60, 30, 520, 330
    f_min, f_max = 1.0, 6.0
    y_min, y_max = -40.0, 0.0

    # Faint low-saturation gridlines.
    if with_grid:
        for gx in range(x0 + 46, x1, 46):
            draw.line([(gx, y0), (gx, y1)], fill=(195, 195, 195), width=1)
        for gy in range(y0 + 30, y1, 30):
            draw.line([(x0, gy), (x1, gy)], fill=(195, 195, 195), width=1)

    # Solid dark interior rectangular axis frame.
    draw.rectangle([x0, y0, x1, y1], outline=(35, 35, 35), width=2)

    def to_px(f: float, db: float) -> tuple[float, float]:
        px = x0 + ((f - f_min) / (f_max - f_min)) * (x1 - x0)
        py = y0 + ((y_max - db) / (y_max - y_min)) * (y1 - y0)
        return px, py

    # S11 blue curve.
    pts11 = [to_px(f_min + (f_max - f_min) * i / 300.0, _s11_truth_db(f_min + (f_max - f_min) * i / 300.0)) for i in range(301)]
    draw.line(pts11, fill=(20, 75, 220), width=3)

    # S21 red curve (optionally dashed to test Viterbi gap bridging).
    pts21 = [to_px(f_min + (f_max - f_min) * i / 300.0, _s21_truth_db(f_min + (f_max - f_min) * i / 300.0)) for i in range(301)]
    if dashed_s21:
        for i in range(0, len(pts21) - 10, 14):
            draw.line(pts21[i : i + 9], fill=(220, 35, 35), width=3)
    else:
        draw.line(pts21, fill=(220, 35, 35), width=3)

    # Distracting legend box & colored swatches inside top-right corner of plot box.
    if with_legend:
        draw.rectangle([420, 46, 505, 92], outline=(90, 90, 90), fill=(250, 250, 250), width=1)
        draw.line([(428, 60), (455, 60)], fill=(20, 75, 220), width=3)
        draw.line([(428, 76), (455, 76)], fill=(220, 35, 35), width=3)

    img.save(out_png)
    return x0, y0, x1, y1


def _rmse(freqs: list[float], vals: list[float], truth_fn) -> float:  # type: ignore[no-untyped-def]
    errs = [(v - truth_fn(f)) ** 2 for f, v in zip(freqs, vals, strict=True)]
    return math.sqrt(sum(errs) / len(errs))


def test_plot_digitizer_has_no_top_level_optional_imports() -> None:
    path = Path(pd.__file__)
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] not in {"PIL", "numpy", "scipy", "rfauto", "rfauto_contract"}
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            assert node.module.split(".")[0] not in {"PIL", "numpy", "scipy", "rfauto", "rfauto_contract"}


def test_viterbi_raster_digitizer_with_grid_legend_and_dashed_gap(tmp_path: Path) -> None:
    pytest.importorskip("PIL")
    png = tmp_path / "sparam.png"
    _render_synthetic_plot(png, dashed_s21=True, with_legend=True, with_grid=True)

    s11 = pd.digitize_image_plot(
        png,
        f_min_ghz=1.0,
        f_max_ghz=6.0,
        y_min_db=-40.0,
        y_max_db=0.0,
        param="S11",
        trace_color="blue",
        n_points=101,
    )
    assert s11["tracer"] == "viterbi_dp"
    assert s11["derived"] is True and s11["not_a_solver_result"] is True
    err11 = _rmse(s11["freqs_ghz"], s11["values_db"], _s11_truth_db)
    assert err11 < 1.0, f"S11 RMSE too high: {err11:.3f} dB"

    mt = pd.digitize_image_multitrace(
        png,
        f_min_ghz=1.0,
        f_max_ghz=6.0,
        y_min_db=-40.0,
        y_max_db=0.0,
        params=("S11", "S21"),
        colors={"S11": "blue", "S21": "red"},
        n_points=101,
    )
    err_mt_11 = _rmse(mt["traces"]["S11"]["freqs_ghz"], mt["traces"]["S11"]["values_db"], _s11_truth_db)
    err_mt_21 = _rmse(mt["traces"]["S21"]["freqs_ghz"], mt["traces"]["S21"]["values_db"], _s21_truth_db)
    assert err_mt_11 < 1.0, f"multitrace S11 RMSE too high: {err_mt_11:.3f} dB"
    assert err_mt_21 < 1.0, f"multitrace S21 RMSE too high: {err_mt_21:.3f} dB"


def test_hsv_extended_color_channels(tmp_path: Path) -> None:
    Image = pytest.importorskip("PIL.Image")
    ImageDraw = pytest.importorskip("PIL.ImageDraw")
    for cname, rgb in (("orange", (240, 140, 20)), ("purple", (150, 40, 210)), ("cyan", (20, 190, 200))):
        img = Image.new("RGB", (240, 180), (255, 255, 255))
        draw = ImageDraw.Draw(img)
        draw.rectangle([20, 20, 220, 160], outline=(30, 30, 30), width=2)
        draw.line([(24, 90), (216, 90)], fill=rgb, width=3)
        p = tmp_path / f"{cname}.png"
        img.save(p)
        res = pd.digitize_image_plot(
            p,
            f_min_ghz=0.0,
            f_max_ghz=10.0,
            y_min_db=-20.0,
            y_max_db=0.0,
            trace_color=cname,
            n_points=21,
        )
        assert res["trace_color_used"] == cname
        assert all(abs(v - (-10.0)) < 0.8 for v in res["values_db"])


def test_svg_bezier_subdivision_samples_intermediate_points() -> None:
    svg = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 200 100">
      <rect x="0" y="0" width="200" height="100" fill="none" stroke="black"/>
      <path d="M 0 10 C 60 95 140 95 200 10" fill="none" stroke="blue"/>
    </svg>"""
    res = pd.digitize_svg_plot(
        svg,
        f_min_ghz=1.0,
        f_max_ghz=5.0,
        y_min_db=-40.0,
        y_max_db=0.0,
        param="S11",
        n_points=41,
    )
    assert res["raw_points"] >= 9
    # Midpoint of cubic Bézier must dip well below the straight chord (-4 dB).
    mid_val = res["values_db"][20]
    assert mid_val < -20.0, f"expected curved midpoint dip, got {mid_val}"


def test_export_digitized_touchstone_s1p_and_s2p_headers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("PIL")
    png = tmp_path / "filter.png"
    _render_synthetic_plot(png, dashed_s21=False, with_legend=False, with_grid=False)
    sha = hashlib.sha256(png.read_bytes()).hexdigest()

    mt = pd.digitize_image_multitrace(
        png,
        f_min_ghz=1.0,
        f_max_ghz=6.0,
        y_min_db=-40.0,
        y_max_db=0.0,
        params=("S11", "S21"),
        colors={"S11": "blue", "S21": "red"},
        n_points=21,
    )

    s1p = tmp_path / "draft.s1p"
    r1 = pd.export_digitized_touchstone(
        mt["traces"]["S11"],
        s1p,
        n_ports=1,
        z0_ohm=50.0,
        source_asset_id="asset_123",
        source_sha256=sha,
        check_hygiene=True,
    )
    txt1 = s1p.read_text(encoding="utf-8")
    for expected in (
        "! derived=True",
        "! not_a_solver_result=True",
        "! is_health_verdict=False",
        "! source_asset_id=asset_123",
        f"! source_sha256={sha}",
        "! phase_status=placeholder_zero_deg_magnitude_only",
        "! coverage_frac=",
        "! gap_bridged_cols=",
        "! gridline_suppression_ratio=",
        "! rms_smoothness_db=",
        "# GHz S DB R 50",
    ):
        assert expected in txt1
    assert set(r1["confidence"]) == {
        "coverage_frac",
        "gap_bridged_cols",
        "gridline_suppression_ratio",
        "rms_smoothness_db",
    }
    assert f"! coverage_frac={r1['confidence']['coverage_frac']:.4f}" in txt1
    assert f"! gap_bridged_cols={r1['confidence']['gap_bridged_cols']}" in txt1
    assert f"! gridline_suppression_ratio={r1['confidence']['gridline_suppression_ratio']:.4f}" in txt1
    assert f"! rms_smoothness_db={r1['confidence']['rms_smoothness_db']:.4f}" in txt1
    assert r1["derived"] is True and r1["not_a_solver_result"] is True
    assert r1["hygiene"] is not None
    assert isinstance(r1["hygiene"].get("available"), bool)

    # Verify optional hygiene check passes origin='digitized_plot' and allow_cli_fallback=False.
    calls: list[dict] = []

    def fake_audit(path, *, origin="", allow_cli_fallback=True, **kwargs):  # type: ignore[no-untyped-def]
        calls.append({"path": str(path), "origin": origin, "allow_cli_fallback": allow_cli_fallback})
        return {"available": True, "physics_verified": True, "overall_status": "PASS"}

    monkeypatch.setattr(pd, "audit_touchstone", fake_audit)
    s2p = tmp_path / "draft.s2p"
    r2 = pd.export_digitized_touchstone(
        mt["traces"]["S11"],
        s2p,
        n_ports=2,
        z0_ohm=50.0,
        s21_curve=mt["traces"]["S21"],
        source_asset_id="asset_123",
        source_sha256=sha,
        check_hygiene=True,
    )
    assert len(calls) == 1
    assert calls[0]["origin"] == "digitized_plot"
    assert calls[0]["allow_cli_fallback"] is False
    assert r2["hygiene"]["physics_verified"] is True
    data_lines = [ln for ln in s2p.read_text(encoding="utf-8").splitlines() if ln and not ln.startswith(("!", "#"))]
    assert len(data_lines) == 21
    assert len(data_lines[0].split()) == 9

    # Test CLI dkb digitize --out-snp --s21-color --asset-id --no-check-hygiene.
    lib_dir = tmp_path / "lib"
    lib_dir.mkdir()
    cli_s2p = tmp_path / "cli_out.s2p"
    cli_res = runner.invoke(
        app,
        [
            "--home", str(lib_dir),
            "digitize", str(png),
            "--f-min", "1.0", "--f-max", "6.0",
            "--y-min", "-40.0", "--y-max", "0.0",
            "--color", "blue",
            "--s21-color", "red",
            "--asset-id", "asset_cli",
            "--out-snp", str(cli_s2p),
            "--no-check-hygiene",
            "--json",
        ],
    )
    assert cli_res.exit_code == 0, cli_res.output
    assert cli_s2p.is_file()
    assert "! source_asset_id=asset_cli" in cli_s2p.read_text(encoding="utf-8")


def test_digitizer_confidence_metrics_clean_vs_dashed_grid_and_svg(tmp_path: Path) -> None:
    pytest.importorskip("PIL")
    clean_png = tmp_path / "clean.png"
    noisy_png = tmp_path / "dashed_grid.png"
    _render_synthetic_plot(clean_png, dashed_s21=False, with_legend=False, with_grid=False)
    _render_synthetic_plot(noisy_png, dashed_s21=True, with_legend=True, with_grid=True)

    clean_s11 = pd.digitize_image_plot(
        clean_png,
        f_min_ghz=1.0,
        f_max_ghz=6.0,
        y_min_db=-40.0,
        y_max_db=0.0,
        param="S11",
        trace_color="blue",
        n_points=101,
    )
    cc = clean_s11["confidence"]
    assert 0.90 <= cc["coverage_frac"] <= 1.0
    assert cc["gap_bridged_cols"] == 0
    assert cc["gridline_suppression_ratio"] == 0.0
    assert cc["rms_smoothness_db"] >= 0.0

    dashed_s21 = pd.digitize_image_plot(
        noisy_png,
        f_min_ghz=1.0,
        f_max_ghz=6.0,
        y_min_db=-40.0,
        y_max_db=0.0,
        param="S21",
        trace_color="red",
        n_points=101,
    )
    dc = dashed_s21["confidence"]
    assert 0.0 < dc["coverage_frac"] < cc["coverage_frac"]
    assert dc["gap_bridged_cols"] > 0
    assert 0.0 < dc["gridline_suppression_ratio"] <= 1.0
    assert dc["rms_smoothness_db"] >= 0.0

    # Smoothness diagnostic must be 0.0 for a straight line and higher for a jagged curve.
    assert pd._compute_rms_smoothness_db([-10.0, -11.0, -12.0, -13.0, -14.0]) == 0.0
    assert pd._compute_rms_smoothness_db([-10.0, -14.0, -10.0, -14.0, -10.0]) > 5.0

    # SVG defaults.
    svg = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 200 100">
      <rect x="0" y="0" width="200" height="100" fill="none" stroke="black"/>
      <polyline points="0,20 100,60 200,20" fill="none" stroke="blue"/>
    </svg>"""
    svg_res = pd.digitize_svg_plot(
        svg,
        f_min_ghz=1.0,
        f_max_ghz=5.0,
        y_min_db=-40.0,
        y_max_db=0.0,
        param="S11",
        n_points=21,
    )
    sc = svg_res["confidence"]
    assert sc["coverage_frac"] == 1.0
    assert sc["gap_bridged_cols"] == 0
    assert sc["gridline_suppression_ratio"] == 0.0
    assert sc["rms_smoothness_db"] >= 0.0
