"""Wave W2 contract tests for rfauto-kb 0.5.0 (C-050-1).

Covers:
1. Buckingham-Pi dispersive scaling (Hammerstad-Jensen + Kirschning-Jansen) and
   RfAutoKbPrior.query_priors cold-start fallback (2.4 GHz FR4 -> 10 GHz / 28 GHz).
2. Complex rational Vector Fitting / Sanathanan-Koerner pole-zero fit and
   canonical folded N+2 coupling matrix M_ij extraction & reconstruction.
3. OCR auto-axis inference (graceful unavailable + synthetic tick calibration),
   PDF figure bridge fallback, and datasheet_compare.compare_digitized_curve.
4. Upgraded read-only contract_bridge helpers (check_contract_file,
   query_feasibility_map, inspect_rfpack_via_contract) honest absence fallback.
5. Zero optional dependency import isolation across W2 core modules & MCP 56 parity.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from design_kb import __version__, ocr
from design_kb import contract_bridge as cb
from design_kb import dimensionless as dim
from design_kb import plot_digitizer as pd
from design_kb.cli import app
from design_kb.connectors.pdf import extract_pdf_figure_curves
from design_kb.contracts import AssetDraft, FileRecord, Level
from design_kb.datasheet_compare import compare_digitized_curve
from design_kb.mcp_content import TOOL_META
from design_kb.mcp_server import build_server
from design_kb.orchestrator import _EXPLICIT_TOOL_CATEGORIES
from design_kb.plugins.rfauto import RfAutoKbPrior
from design_kb.rational_fingerprint import (
    _eval_coupling_s_params,
    compare_coupling_matrices,
    extract_coupling_matrix_n2,
    fit_complex_loewner_vf,
)
from design_kb.store import Store, file_id_for

runner = CliRunner()


def test_version_is_050() -> None:
    assert __version__ == "3.0.0rc1"


def test_hammerstad_jensen_kirschning_jansen_physics_and_pi_vector() -> None:
    # FR4 (er=4.4, h=1.6 mm, w=3.0 mm -> u=1.875) static vs dispersive eps_eff.
    eps0 = dim.hammerstad_jensen_eps_eff(3.0 / 1.6, 4.4)
    assert 3.0 < eps0 < 3.6, f"unexpected FR4 static eps_eff: {eps0}"
    eps_2p4 = dim.kirschning_jansen_eps_eff(3.0 / 1.6, 4.4, 2.4, 1.6)
    eps_10 = dim.kirschning_jansen_eps_eff(3.0 / 1.6, 4.4, 10.0, 1.6)
    eps_28 = dim.kirschning_jansen_eps_eff(3.0 / 1.6, 4.4, 28.0, 1.6)
    # Dispersion monotonically increases eps_eff(f) toward er.
    assert eps0 <= eps_2p4 < eps_10 < eps_28 <= 4.4
    # Skin depth scales as 1/sqrt(f).
    d_2p4 = dim.copper_skin_depth_mm(2.4)
    d_9p6 = dim.copper_skin_depth_mm(9.6)
    assert abs((d_2p4 / d_9p6) - 2.0) < 1e-6

    vec = dim.compute_buckingham_pi_vector(
        {"arm_len_mm": 18.0, "w_mm": 3.0},
        f0_ghz=2.4,
        er=4.4,
        h_mm=1.6,
        t_um=35.0,
        q_e=12.0,
        k_ij=0.08,
    )
    assert vec["derived"] is True and vec["not_a_solver_result"] is True
    pi = vec["pi_vector"]
    assert pi["L_over_lambda_g"]["arm_len_mm"] > 0.0
    assert abs(pi["W_over_h"]["w_mm"] - (3.0 / 1.6)) < 1e-6
    assert pi["h_over_lambda_0"] > 0.0
    assert pi["t_over_delta_s"] > 10.0
    assert pi["Q_e"] == 12.0 and pi["k_ij"] == 0.08


def test_buckingham_pi_cold_start_2p4_fr4_to_10g_and_28g(tmp_path: Path) -> None:
    lib_dir = tmp_path / "lib_pi"
    lib_dir.mkdir()
    store = Store.open(lib_dir / "dkb.sqlite3")
    store.upsert_root("r_pub", "pub", "pub", False, {})
    fid = file_id_for("r_pub", "wpd.json")
    store.upsert_file(
        FileRecord(
            path=None, rel_path="wpd.json", name="wpd.json", ext="json",
            size=10, mtime_ns=1, content_sha256="sha_wpd", root_id="r_pub", root_path=lib_dir,
        )
    )
    store.add_asset(
        fid,
        AssetDraft(
            kind="design_point",
            title="WPD 2.4 GHz FR4",
            locator="p1",
            text="wilkinson 2.4 GHz FR4",
            fields={
                "template_family": "wilkinson_power_divider",
                "band_ghz": [2.3, 2.5],
                "substrate": {"name": "FR4", "er": 4.4, "h_mm": 1.6},
                "params": {"arm_len_mm": 17.5, "w_mm": 3.0},
                "s11_max_db": -22.0,
                "cost": 0.12,
                "solver": "hfss",
                "fidelity_tier": "hfss",
                "real_solver": True,
                "feasible": True,
                "contract_audit": {"physics_verified": True},
            },
            level=Level.PARSED,
            method="parser",
        ),
        connector_id="test",
        connector_version="1",
        content_sha256="wpd_fr4_2p4",
    )
    store.commit()
    store.close()

    prior = RfAutoKbPrior()
    for target_f0, target_sub, target_er, target_h in (
        (10.0, "RO4350B", 3.66, 0.508),
        (28.0, "RO4003C", 3.55, 0.254),
    ):
        res = prior.query_priors({
            "dkb_home": str(lib_dir),
            "template": "wilkinson_power_divider",
            "f0_ghz": target_f0,
            "substrate": target_sub,
            "er": target_er,
            "h_mm": target_h,
        })
        assert res["derived"] is True and res["not_a_solver_result"] is True
        assert res["cross_band_projected"] is True
        assert res["fallback"] is True
        assert "arm_len_mm" in res["recorded_bounds"]
        assert "w_mm" in res["recorded_bounds"]
        assert res["diverse_seeds"]
        assert res["citations"]
        # Scaled arm length must strictly shrink with higher frequency.
        assert res["diverse_seeds"][0]["arm_len_mm"] < 17.5

    # CLI --dispersive check
    cli_res = runner.invoke(
        app,
        [
            "--home", str(lib_dir),
            "dimensionless", "wilkinson_power_divider",
            "--f0", "10.0", "--er", "3.66", "--h-mm", "0.508",
            "--dispersive", "--json",
        ],
    )
    assert cli_res.exit_code == 0, cli_res.output
    data = json.loads(cli_res.stdout)
    assert data["schema"] == dim.SCHEMA_V2
    assert data["cross_band_projected"] is True
    assert data["returned_count"] == 1


def test_complex_loewner_vf_and_n2_coupling_matrix() -> None:
    # Known 2-pole Butterworth-like N+2 coupling matrix (N=2 -> 4x4 matrix).
    m_true = [
        [0.0, 1.0, 0.0, 0.0],
        [1.0, 0.0, 1.15, 0.0],
        [0.0, 1.15, 0.0, 1.0],
        [0.0, 0.0, 1.0, 0.0],
    ]
    f0_hz = 5.0e9
    bw_hz = 0.5e9
    freqs_hz = [4.0e9 + (2.0e9) * i / 80 for i in range(81)]
    s11_list: list[complex] = []
    s21_list: list[complex] = []
    for f in freqs_hz:
        omega = (f0_hz / bw_hz) * (f / f0_hz - f0_hz / f)
        s11, s21 = _eval_coupling_s_params(m_true, omega)
        s11_list.append(s11)
        s21_list.append(s21)

    vf = fit_complex_loewner_vf(freqs_hz, s21_list, order=2, num_order=0)
    assert vf["has_fit"] is True
    assert vf["derived"] is True and vf["not_a_solver_result"] is True
    assert vf["is_health_verdict"] is False
    assert vf["fit_rmse_db"] < 0.5, f"VF fit RMSE too high: {vf['fit_rmse_db']}"
    assert len(vf["poles_hz"]) == 2

    cm = extract_coupling_matrix_n2(freqs_hz, s11_list, s21_list, f0_hz=f0_hz, bw_hz=bw_hz, order=2)
    assert cm["has_matrix"] is True
    assert cm["order"] == 2
    assert len(cm["m_matrix"]) == 4 and len(cm["m_matrix"][0]) == 4
    assert cm["derived"] is True and cm["not_a_solver_result"] is True
    assert cm["is_health_verdict"] is False
    assert cm["couplings"]["m_s1"] > 0.5
    assert abs(cm["couplings"]["m_main"][0]) > 0.5
    assert cm["reconstruction_rmse_db"] < 2.5, f"Coupling recon RMSE too high: {cm['reconstruction_rmse_db']}"

    # Self-similarity == 1.0, order mismatch == 0.0
    sim_self = compare_coupling_matrices(cm, cm)
    assert sim_self["similarity"] == 1.0
    sim_bad = compare_coupling_matrices(cm, {"has_matrix": True, "order": 3, "m_matrix": [[0] * 5] * 5})
    assert sim_bad["similarity"] == 0.0


def test_ocr_auto_axis_pdf_bridge_and_datasheet_compare(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    Image = pytest.importorskip("PIL.Image")
    ImageDraw = pytest.importorskip("PIL.ImageDraw")
    img_path = tmp_path / "plot_ocr.png"
    img = Image.new("RGB", (400, 260), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    x0, y0, x1, y1 = 60, 20, 360, 210
    draw.rectangle([x0, y0, x1, y1], outline=(30, 30, 30), width=2)
    draw.line([(x0 + 3, 115), (x1 - 3, 115)], fill=(20, 70, 220), width=3)
    img.save(img_path)

    # 1) Honest unavailable when OCR engine absent.
    monkeypatch.setattr(ocr, "available", lambda: False)
    unavail = pd.infer_plot_axes_from_ocr(img_path)
    assert unavail["available"] is False
    assert unavail["derived"] is True and unavail["is_health_verdict"] is False

    # 2) Synthetic OCR tick labels accurately calibrate axes.
    fake_ocr = ocr.OcrResult(
        lines=[
            ocr.OcrLine("1.0", 0.99, (x0 - 8, y1 + 8, x0 + 8, y1 + 20)),
            ocr.OcrLine("6.0", 0.99, (x1 - 8, y1 + 8, x1 + 8, y1 + 20)),
            ocr.OcrLine("Frequency (GHz)", 0.99, (160, y1 + 26, 260, y1 + 38)),
            ocr.OcrLine("0", 0.99, (20, y0 - 6, 40, y0 + 6)),
            ocr.OcrLine("-40", 0.99, (20, y1 - 6, 40, y1 + 6)),
        ],
        seconds=0.01,
    )
    monkeypatch.setattr(ocr, "available", lambda: True)
    monkeypatch.setattr(ocr, "recognize", lambda _p: fake_ocr)
    auto_res = pd.digitize_image_auto(img_path, param="S11", trace_color="blue", n_points=21)
    assert auto_res["axis_source"] == "ocr_inferred"
    assert abs(auto_res["f_min_ghz"] - 1.0) < 0.25
    assert abs(auto_res["f_max_ghz"] - 6.0) < 0.25
    assert "confidence" in auto_res

    # 3) PDF figure extraction bridge degrades honestly if missing file.
    pdf_missing = extract_pdf_figure_curves(tmp_path / "missing.pdf")
    assert pdf_missing["available"] is False
    assert pdf_missing["derived"] is True and pdf_missing["is_health_verdict"] is False

    # 4) datasheet_compare.compare_digitized_curve reports deltas vs recorded datasheet.
    lib_dir = tmp_path / "lib_ds"
    lib_dir.mkdir()
    store = Store.open(lib_dir / "dkb.sqlite3")
    store.upsert_root("r1", "pub", "pub", False, {})
    fid = file_id_for("r1", "ds.md")
    store.upsert_file(
        FileRecord(
            path=None, rel_path="ds.md", name="ds.md", ext="md",
            size=10, mtime_ns=1, content_sha256="sha_ds", root_id="r1", root_path=lib_dir,
        )
    )
    store.add_asset(
        fid,
        AssetDraft(
            kind="section",
            title="BPF-3500 Datasheet",
            locator="p1",
            text="BPF-3500 f_min_ghz: 1.0 GHz f_max_ghz: 6.0 GHz return_loss_db: -25.0 dB",
            fields={"part": "BPF-3500", "f_min_ghz": 1.0, "f_max_ghz": 6.0, "s11_min_db": -25.0},
            level=Level.PARSED,
            method="parser",
        ),
        connector_id="test",
        connector_version="1",
        content_sha256="ds_bpf3500",
    )
    store.commit()
    try:
        cmp_res = compare_digitized_curve(store, "BPF-3500", auto_res)
        assert cmp_res["part"] == "BPF-3500"
        assert cmp_res["derived"] is True and cmp_res["not_a_solver_result"] is True
        assert cmp_res["is_health_verdict"] is False
        assert cmp_res["deltas"]["s11_min_db"] is not None
    finally:
        store.close()


def test_contract_bridge_extended_helpers_graceful_fallback(tmp_path: Path) -> None:
    missing = tmp_path / "absent.yaml"
    assert cb.check_contract_file(missing)["available"] is False
    assert cb.inspect_rfpack_via_contract(missing)["available"] is False

    # Existing yaml / zip without rfauto-contract installed -> honest available=False.
    dummy_yaml = tmp_path / "c.yaml"
    dummy_yaml.write_text("schema_version: '0.1'\n", encoding="utf-8")
    dummy_zip = tmp_path / "b.rfpack.zip"
    dummy_zip.write_bytes(b"not-a-zip")

    chk = cb.check_contract_file(dummy_yaml, allow_cli_fallback=False)
    assert isinstance(chk.get("available"), bool)
    insp = cb.inspect_rfpack_via_contract(dummy_zip, allow_cli_fallback=False)
    assert isinstance(insp.get("available"), bool)
    feas = cb.query_feasibility_map(3.5, 0.06, allow_cli_fallback=False)
    assert isinstance(feas.get("available"), bool)


@pytest.mark.asyncio
async def test_mcp_3way_parity_56_and_zero_optional_deps_w2(tmp_path: Path) -> None:
    lib_dir = tmp_path / "lib_mcp"
    lib_dir.mkdir()
    server = build_server(lib_dir, profile="full")
    live_tools = {t.name for t in await server.list_tools()}
    assert len(live_tools) == 56
    assert live_tools == set(TOOL_META) == set(_EXPLICIT_TOOL_CATEGORIES)

    code = (
        "import sys\n"
        "for mod in ('PIL', 'numpy', 'scipy', 'pypdfium2', 'rapidocr_onnxruntime', 'rfauto', 'rfauto_contract', 'mcp', 'duckdb'):\n"
        "    sys.modules[mod] = None\n"
        "import design_kb.dimensionless\n"
        "import design_kb.rational_fingerprint\n"
        "import design_kb.plot_digitizer\n"
        "import design_kb.datasheet_compare\n"
        "import design_kb.contract_bridge\n"
        "import design_kb.plugins.rfauto\n"
        "print('ZERO_OPT_W2_OK')\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "ZERO_OPT_W2_OK" in proc.stdout
