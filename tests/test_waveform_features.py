from __future__ import annotations

import cmath
import json
import math
import sys
from pathlib import Path

import pytest

from design_kb import waveform_features as wf
from design_kb.contracts import AssetDraft
from design_kb.finder import compare_s_param_curves
from design_kb.store import Store
from design_kb.waveform_features import (
    extract_waveform_features,
    get_waveform_features,
    load_multiport_curves,
    search_by_features,
    upsert_waveform_features,
)
from design_kb.waveforms import extract_waveform_signature, store_signature


def _add_asset(store: Store, file_id: str, kind: str, title: str, text: str = "") -> str:
    ids = store.replace_assets(
        file_id,
        [AssetDraft(kind=kind, title=title, text=text or title)],
        content_sha256=f"sha-{file_id}",
        connector_id="test",
        connector_version="1",
    )
    return ids[0]


def test_tdr_delayed_reflection_numpy_and_pure_python(monkeypatch: pytest.MonkeyPatch) -> None:
    # S11(f) = 0.3 * exp(-j * 2*pi*f*tau0), tau0 = 600 ps, 1..10 GHz (101 pts)
    tau0_s = 600e-12
    gamma = 0.3
    freqs_hz = [1e9 + i * (9e9 / 100.0) for i in range(101)]
    s11 = [gamma * cmath.exp(-1j * 2.0 * math.pi * f * tau0_s) for f in freqs_hz]

    # Run with numpy (if available in environment)
    feats_np = extract_waveform_features(freqs_hz, {"S11": s11})
    assert feats_np["derived"] is True
    assert feats_np["not_a_solver_result"] is True
    assert feats_np["derived_method"] == wf.DERIVED_METHOD
    assert feats_np["tdr_res_ps"] == pytest.approx(1e12 / (2.0 * 9e9), abs=1e-3)
    assert len(feats_np["tdr_peaks"]) >= 1
    peak_np = feats_np["tdr_peaks"][0]
    assert abs(peak_np["delay_ps"] - 600.0) <= feats_np["tdr_res_ps"]
    assert peak_np["amplitude"] == pytest.approx(gamma, abs=0.02)
    assert peak_np["approx_z_ratio"] == pytest.approx((1.0 + gamma) / (1.0 - gamma), abs=0.1)
    assert feats_np["warnings"] == ["q_loaded_unavailable_crossing_outside_sweep"] or (
        "tdr_narrow_bandwidth_lt_1ghz" not in feats_np["warnings"]
    )

    # Hide numpy -> pure-Python radix-2 Cooley-Tukey fallback must match identically!
    monkeypatch.setitem(sys.modules, "numpy", None)
    assert wf._get_numpy() is None
    feats_py = extract_waveform_features(freqs_hz, {"s11": [(z.real, z.imag) for z in s11]})
    assert feats_py["tdr_peaks"][0]["delay_ps"] == pytest.approx(peak_np["delay_ps"], abs=1e-3)
    assert feats_py["tdr_peaks"][0]["amplitude"] == pytest.approx(peak_np["amplitude"], abs=1e-5)
    assert feats_py["tdr_res_ps"] == pytest.approx(feats_np["tdr_res_ps"], abs=1e-6)

    # Verify JSON contains zero NaN/Inf.
    encoded = json.dumps(feats_py, allow_nan=False)
    assert encoded


def test_tdr_narrowband_and_few_points_warnings() -> None:
    freqs_hz = [2.4e9 + i * 0.05e9 for i in range(10)]  # 0.45 GHz BW, 10 pts
    s11 = [0.2 * cmath.exp(-1j * 2.0 * math.pi * f * 1e-9) for f in freqs_hz]
    feats = extract_waveform_features(freqs_hz, {"s11": s11})
    assert "tdr_narrow_bandwidth_lt_1ghz" in feats["warnings"]
    assert "tdr_few_points_lt_16" in feats["warnings"]
    assert feats["tdr_res_ps"] == pytest.approx(1e12 / (2.0 * 0.45e9), abs=0.05)


def test_linear_phase_group_delay_with_phase_wrap() -> None:
    # S21(f) = exp(-j * 2*pi*f*tau_g), tau_g = 2.5 ns, 1..6 GHz (201 pts -> step 25 MHz)
    # Phase sweeps 5 GHz * 2.5 ns = 12.5 full cycles (wraps 12+ times across [-pi, pi])!
    tau_g_ns = 2.5
    tau_g_s = tau_g_ns * 1e-9
    freqs_hz = [1e9 + i * (5e9 / 200.0) for i in range(201)]
    s21 = [0.95 * cmath.exp(-1j * 2.0 * math.pi * f * tau_g_s) for f in freqs_hz]

    feats = extract_waveform_features(freqs_hz, {"s21": s21})
    assert feats["gd_mean_ns"] == pytest.approx(tau_g_ns, abs=1e-4)
    assert feats["gd_ripple_ns"] < 0.01
    assert len(feats["gd_freqs_ghz"]) <= 64
    assert len(feats["gd_freqs_ghz"]) == len(feats["gd_ns"])
    assert feats["s21_median_db"] == pytest.approx(20.0 * math.log10(0.95), abs=1e-3)
    assert feats["s21_ripple_db"] < 1e-3


def test_lorentzian_resonator_bandwidth_q_and_honest_nulls() -> None:
    # Synthetic notch: |S11(f)|^2 = 1 - (1 - r_min^2) / (1 + ((f - f0) / gamma)^2)
    f0_ghz = 3.5
    gamma_ghz = 0.1
    r_min = 0.1  # -20 dB at exact resonance
    freqs_ghz = [2.5 + i * (2.0 / 400.0) for i in range(401)]
    freqs_hz = [f * 1e9 for f in freqs_ghz]
    s11: list[complex] = []
    for f in freqs_ghz:
        x = (f - f0_ghz) / gamma_ghz
        mag_sq = 1.0 - (1.0 - r_min * r_min) / (1.0 + x * x)
        s11.append(complex(math.sqrt(max(mag_sq, 0.0)), 0.0))

    feats = extract_waveform_features(freqs_hz, {"s11": s11})
    assert feats["f_res_ghz"] == pytest.approx(f0_ghz, abs=0.005)
    assert feats["s11_min_db"] == pytest.approx(-20.0, abs=0.05)

    # Analytic -10 dB (|S11|^2 = 0.1) half-width: x^2 = (0.1 - 0.01) / (1 - 0.1) = 0.1
    expected_bw_10 = 2.0 * gamma_ghz * math.sqrt(0.1)
    expected_fbw_10 = 100.0 * expected_bw_10 / f0_ghz
    assert feats["fbw_10db_pct"] == pytest.approx(expected_fbw_10, abs=0.1)

    # Analytic +3 dB above dip (|S11|^2 = 2 * 0.01 = 0.02) half-width: x^2 = 0.01 / 0.98
    expected_df_q = 2.0 * gamma_ghz * math.sqrt(0.01 / 0.98)
    expected_q = f0_ghz / expected_df_q
    assert feats["q_loaded"] == pytest.approx(expected_q, rel=0.02)

    # Shallow dip (> -6 dB): MUST report q_loaded = None
    s11_shallow = [10.0 ** ((-4.0 + 2.0 * ((f - 3.5) ** 2)) / 20.0) for f in freqs_ghz]
    shallow_feats = extract_waveform_features(freqs_hz, {"s11": [complex(m, 0.0) for m in s11_shallow]})
    assert shallow_feats["q_loaded"] is None
    assert "q_loaded_unavailable_shallow_dip_gt_neg6db" in shallow_feats["warnings"]

    # Deep dip truncated at sweep edge (right crossing missing): MUST report q_loaded = None
    trunc_freqs = [3.0 + i * 0.01 for i in range(51)]  # stops right at f0 = 3.5 GHz
    trunc_s11 = []
    for f in trunc_freqs:
        x = (f - f0_ghz) / gamma_ghz
        mag_sq = 1.0 - (1.0 - r_min * r_min) / (1.0 + x * x)
        trunc_s11.append(complex(math.sqrt(max(mag_sq, 0.0)), 0.0))
    trunc_feats = extract_waveform_features([f * 1e9 for f in trunc_freqs], {"s11": trunc_s11})
    assert trunc_feats["q_loaded"] is None
    assert "q_loaded_unavailable_crossing_outside_sweep" in trunc_feats["warnings"]


def test_dual_band_dips_detected() -> None:
    freqs_ghz = [1.0 + i * 0.02 for i in range(251)]  # 1..6 GHz
    s11: list[complex] = []
    for f in freqs_ghz:
        db = -2.0 - 20.0 * math.exp(-((f - 2.4) / 0.15) ** 2) - 14.0 * math.exp(-((f - 5.2) / 0.15) ** 2)
        s11.append(complex(10.0 ** (db / 20.0), 0.0))
    feats = extract_waveform_features([f * 1e9 for f in freqs_ghz], {"s11": s11})
    assert len(feats["dips"]) == 2
    assert feats["dips"][0]["f_ghz"] == pytest.approx(2.4, abs=0.02)
    assert feats["dips"][1]["f_ghz"] == pytest.approx(5.2, abs=0.02)
    assert feats["f_res_ghz"] == pytest.approx(2.4, abs=0.02)


def test_multiport_wilkinson_and_90deg_hybrid() -> None:
    freqs_hz = [2.2e9 + i * 0.02e9 for i in range(21)]  # 2.2..2.6 GHz
    mag_3db = 10.0 ** (-3.0 / 20.0)
    iso_mag = 10.0 ** (-24.0 / 20.0)

    # 3-port Wilkinson: S21 = S31 = -3 dB, 0 deg diff, S32 = -24 dB (worst -22 dB at one pt)
    wilk_s21 = [mag_3db * cmath.exp(-1j * 2.0 * math.pi * f * 0.5e-9) for f in freqs_hz]
    wilk_s31 = [
        (10.0 ** (-3.15 / 20.0)) * cmath.exp(-1j * (2.0 * math.pi * f * 0.5e-9 + math.radians(1.0)))
        for f in freqs_hz
    ]
    wilk_s32 = [complex(iso_mag, 0.0) for _ in freqs_hz]
    wilk_s32[10] = complex(10.0 ** (-22.0 / 20.0), 0.0)
    wf_w = extract_waveform_features(
        freqs_hz,
        {"s21": wilk_s21, "s31": wilk_s31, "s32": wilk_s32},
        n_ports=3,
    )
    assert wf_w["n_ports"] == 3
    assert wf_w["amp_imbalance_db"] == pytest.approx(0.15, abs=0.01)
    assert wf_w["phase_diff_deg"] == pytest.approx(1.0, abs=0.1)
    assert wf_w["phase_nominal_deg"] == 0.0
    assert wf_w["phase_imbalance_deg"] == pytest.approx(1.0, abs=0.1)
    assert wf_w["isolation_min_db"] == pytest.approx(-22.0, abs=0.01)

    # 4-port 90-degree hybrid: S21 leads S31 by 90 deg +/- 2 deg
    hyb_s21 = [mag_3db * cmath.exp(1j * math.radians(45.0)) for _ in freqs_hz]
    hyb_s31 = [
        mag_3db * cmath.exp(1j * math.radians(-45.0 + (2.0 if i == 5 else 0.0)))
        for i in range(len(freqs_hz))
    ]
    hyb_s23 = [complex(10.0 ** (-26.0 / 20.0), 0.0) for _ in freqs_hz]
    wf_h = extract_waveform_features(
        freqs_hz,
        {"s21": hyb_s21, "s31": hyb_s31, "s23": hyb_s23},
        n_ports=4,
    )
    assert wf_h["amp_imbalance_db"] == pytest.approx(0.0, abs=1e-4)
    assert wf_h["phase_diff_deg"] == pytest.approx(90.0, abs=0.5)
    assert wf_h["phase_nominal_deg"] == 90.0
    assert wf_h["phase_imbalance_deg"] == pytest.approx(2.0, abs=0.05)
    assert wf_h["isolation_min_db"] == pytest.approx(-26.0, abs=0.01)


def test_search_by_features_and_nan_safety(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "wf.sqlite3")
    aid_w = _add_asset(store, "f-w", "s_param", "Wilkinson 2.4 GHz")
    aid_h = _add_asset(store, "f-h", "s_param", "Hybrid 90deg 2.4 GHz")
    aid_r = _add_asset(store, "f-r", "s_param", "High-Q resonator 5.8 GHz")

    freqs = [1e9, 2e9, 3e9]
    store_signature(store, aid_w, extract_waveform_signature(freqs, s11_db=[-10, -20, -10], n_ports=3))
    store_signature(store, aid_h, extract_waveform_signature(freqs, s11_db=[-10, -22, -10], n_ports=4))
    store_signature(store, aid_r, extract_waveform_signature([5e9, 5.8e9, 6.5e9], s11_db=[-5, -25, -5], n_ports=1))

    upsert_waveform_features(
        store,
        aid_w,
        {
            "derived": True,
            "not_a_solver_result": True,
            "f_res_ghz": 2.4,
            "s11_min_db": -22.0,
            "fbw_10db_pct": 18.0,
            "q_loaded": 12.0,
            "amp_imbalance_db": 0.2,
            "phase_diff_deg": 1.5,
            "phase_imbalance_deg": 2.0,
            "isolation_min_db": -24.0,
            "gd_ripple_ns": 0.05,
            "tdr_peaks": [{"delay_ps": 120.0, "amplitude": 0.15, "approx_z_ratio": 1.35}],
            "tdr_res_ps": 50.0,
            "extra_bad": math.nan,
        },
    )
    upsert_waveform_features(
        store,
        aid_h,
        {
            "derived": True,
            "not_a_solver_result": True,
            "f_res_ghz": 2.45,
            "s11_min_db": -20.0,
            "fbw_10db_pct": 25.0,
            "q_loaded": 8.0,
            "amp_imbalance_db": 0.4,
            "phase_diff_deg": 91.0,
            "phase_imbalance_deg": 3.5,
            "isolation_min_db": -21.0,
            "gd_ripple_ns": 0.12,
            "tdr_peaks": [{"delay_ps": 450.0, "amplitude": 0.22, "approx_z_ratio": 1.56}],
            "tdr_res_ps": 50.0,
        },
    )
    upsert_waveform_features(
        store,
        aid_r,
        {
            "derived": True,
            "not_a_solver_result": True,
            "f_res_ghz": 5.8,
            "s11_min_db": -28.0,
            "fbw_10db_pct": 3.5,
            "q_loaded": 120.0,
            "tdr_peaks": [{"delay_ps": 800.0, "amplitude": 0.3, "approx_z_ratio": 1.86}],
            "tdr_res_ps": 33.0,
        },
    )

    got_w = get_waveform_features(store, aid_w)
    assert got_w is not None
    assert got_w["features"]["extra_bad"] is None
    assert got_w["derived"] is True
    assert got_w["not_a_solver_result"] is True

    # Filter by resonance band + high Q
    res_q = search_by_features(store, f_res_min_ghz=5.0, q_min=50.0)
    assert [r["asset_id"] for r in res_q] == [aid_r]

    # Filter by phase target (90 deg +/- 10 deg) and isolation
    res_hyb = search_by_features(
        store,
        phase_diff_target_deg=90.0,
        phase_diff_tol_deg=10.0,
        amp_imbalance_max_db=0.5,
        isolation_max_db=-20.0,
    )
    assert [r["asset_id"] for r in res_hyb] == [aid_h]

    # Filter by TDR peak window
    res_tdr = search_by_features(store, tdr_peak_min_ps=100.0, tdr_peak_max_ps=200.0)
    assert [r["asset_id"] for r in res_tdr] == [aid_w]

    # Filter by FBW + GD ripple
    res_gd = search_by_features(store, fbw_min_pct=15.0, gd_ripple_max_ns=0.08)
    assert [r["asset_id"] for r in res_gd] == [aid_w]
    store.close()


def test_load_multiport_curves_touchstone_and_csv(tmp_path: Path) -> None:
    s3p = tmp_path / "wilk.s3p"
    s3p.write_text(
        "# GHz S DB R 50\n"
        "2.0 -12 0 -3.1 -45 -3.1 -45   -3.1 -45 -12 0 -22 0   -3.1 -45 -22 0 -12 0\n"
        "2.4 -20 0 -3.0 -90 -3.0 -90   -3.0 -90 -20 0 -25 0   -3.0 -90 -25 0 -20 0\n"
        "2.8 -12 0 -3.1 -135 -3.1 -135 -3.1 -135 -12 0 -22 0  -3.1 -135 -22 0 -12 0\n",
        encoding="utf-8",
    )
    mp = load_multiport_curves(s3p)
    assert mp["n_ports"] == 3
    assert {"s11", "s21", "s31", "s32"}.issubset(set(mp["s_params_complex"].keys()))
    feats = extract_waveform_features(mp["freqs_hz"], mp["s_params_complex"], n_ports=mp["n_ports"])
    assert feats["amp_imbalance_db"] == pytest.approx(0.0, abs=1e-4)
    assert feats["phase_diff_deg"] == pytest.approx(0.0, abs=1e-3)
    assert feats["isolation_min_db"] == pytest.approx(-22.0, abs=1e-3)


def test_single_col_phased_array_csv_infers_150_ports(tmp_path: Path) -> None:
    from design_kb.waveforms import load_csv_sparams_curves

    cols = ["freq_hz"]
    for i in range(1, 151):
        cols.extend([f"re_S{i}1", f"im_S{i}1"])
    row1 = ["2.4e9"] + ["0.1", "0.0"] * 150
    row2 = ["2.5e9"] + ["0.2", "0.0"] * 150
    csv_path = tmp_path / "array_150.csv"
    csv_path.write_text(
        ",".join(cols) + "\n" + ",".join(row1) + "\n" + ",".join(row2) + "\n",
        encoding="utf-8",
    )
    curves = load_csv_sparams_curves(csv_path)
    assert curves["n_ports"] == 150
    mp = load_multiport_curves(csv_path)
    assert mp["n_ports"] == 150

    # Magnitude-only CSV should NOT fabricate phase / group delay / TDR
    csv_mag = tmp_path / "mag_only.csv"
    csv_mag.write_text(
        "Freq [GHz],dB(S(1,1)),dB(S(2,1))\n"
        "2.0,-6.0,-4.0\n"
        "2.4,-20.0,-0.8\n"
        "2.8,-6.0,-4.0\n",
        encoding="utf-8",
    )
    mp_csv = load_multiport_curves(csv_mag)
    assert "s11" in mp_csv["s_params_db"]
    assert "s11" not in mp_csv["s_params_complex"]
    feats_csv = extract_waveform_features(
        mp_csv["freqs_hz"],
        mp_csv["s_params_complex"],
        s_params_db=mp_csv["s_params_db"],
        n_ports=mp_csv["n_ports"],
    )
    assert feats_csv["f_res_ghz"] == pytest.approx(2.4, abs=1e-5)
    assert feats_csv["gd_mean_ns"] is None
    assert feats_csv["tdr_peaks"] == []
    assert "tdr_unavailable_no_s11_phase" in feats_csv["warnings"]


def test_compare_s_param_curves_delta_symptoms_and_rule_citations(tmp_path: Path) -> None:
    def _write_s2p(path: Path, f0_ghz: float, il_db: float, s11_floor_db: float, delay_ps: float) -> None:
        lines = ["# GHz S RI R 50"]
        tau_s = delay_ps * 1e-12
        il_lin = 10.0 ** (il_db / 20.0)
        for i in range(41):
            f_ghz = 1.5 + i * 0.05  # 1.5..3.5 GHz
            f_hz = f_ghz * 1e9
            # Notch + delayed reflection
            x = (f_ghz - f0_ghz) / 0.15
            mag11 = math.sqrt(10.0 ** (s11_floor_db / 10.0) + (0.3**2) * (x * x) / (1.0 + x * x))
            z11 = mag11 * cmath.exp(-1j * 2.0 * math.pi * f_hz * tau_s)
            z21 = il_lin * cmath.exp(-1j * 2.0 * math.pi * f_hz * 0.5e-9)
            lines.append(
                f"{f_ghz:.4f} {z11.real:.6f} {z11.imag:.6f} "
                f"{z21.real:.6f} {z21.imag:.6f} "
                f"{z21.real:.6f} {z21.imag:.6f} "
                f"{z11.real:.6f} {z11.imag:.6f}"
            )
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    sim_s2p = tmp_path / "sim.s2p"
    meas_s2p = tmp_path / "meas.s2p"
    _write_s2p(sim_s2p, f0_ghz=2.40, il_db=-0.5, s11_floor_db=-22.0, delay_ps=300.0)
    _write_s2p(meas_s2p, f0_ghz=2.55, il_db=-2.2, s11_floor_db=-16.0, delay_ps=520.0)

    store = Store.open(tmp_path / "rules.sqlite3")
    r_freq = _add_asset(
        store,
        "f-r1",
        "rule",
        "R002 resonant frequency shifted high",
        "Check substrate er or shorten patch length when resonant frequency shifts up.",
    )
    r_il = _add_asset(
        store,
        "f-r2",
        "rule",
        "R014 high insertion loss",
        "Check conductor roughness and dielectric loss tangent for S21 attenuation.",
    )
    r_tdr = _add_asset(
        store,
        "f-r3",
        "rule",
        "R021 TDR impedance discontinuity shift",
        "Inspect coax launch transition and via stub length.",
    )

    rep = compare_s_param_curves(sim_s2p, meas_s2p, store=store)
    assert rep["derived"] is True
    assert rep["not_a_solver_result"] is True
    assert rep["features_a"] is not None
    assert rep["features_b"] is not None
    delta = rep["delta"]
    assert delta["delta_f_res_ghz"] == pytest.approx(0.15, abs=0.05)
    assert delta["delta_s21_median_db"] == pytest.approx(-1.7, abs=0.05)
    assert delta["tdr_peak_shift_ps"] == pytest.approx(220.0, abs=40.0)
    assert "resonant_freq_shifted_up" in delta["symptoms"]
    assert "insertion_loss_degraded" in delta["symptoms"]
    assert "return_loss_degraded" in delta["symptoms"]
    assert "imped_discontinuity_shifted" in delta["symptoms"]

    suggested_ids = {r["asset_id"] for r in rep["suggested_rules"]}
    assert {r_freq, r_il, r_tdr}.issubset(suggested_ids)
    store.close()


def test_stage2_bandpass_passband_first_ripple_q_and_cli_fixes(tmp_path: Path) -> None:
    """Generic synthetic 2-port bandpass + harmonic bump, empty scan, stats NDA, --version, VLF regex."""
    import json
    import math

    from typer.testing import CliRunner

    from design_kb.analyzers.failure_radar import _row_band_span_ghz
    from design_kb.cli import app
    from design_kb.waveform_features import _detect_s21_passband

    def _synth_bpf(freqs_ghz: list[float], *, f0_ghz: float = 1.0, q_target: float = 25.0) -> dict[str, list[complex]]:
        # Generic 2-pole Butterworth-like main passband (~-0.5 dB peak) plus a -20 dB
        # stopband harmonic bump at 2.5*f0 (deep -85 dB stopband floor far from f0).
        s11: list[complex] = []
        s21: list[complex] = []
        for f in freqs_ghz:
            x = q_target * (f / f0_ghz - f0_ghz / f)
            t_main = 0.94 / complex(1.0 - 0.5 * x * x, math.sqrt(2.0) * x)
            # Distributed harmonic bump around 2.5*f0 (~-20 dB)
            xh = 12.0 * (f / (2.5 * f0_ghz) - (2.5 * f0_ghz) / f)
            t_harm = 0.10 / complex(1.0, xh)
            t_tot = t_main + t_harm
            # Enforce passive |S21| >= -88 dB floor without modifying main passband
            if abs(t_tot) < 10.0 ** (-88.0 / 20.0):
                t_tot = 10.0 ** (-88.0 / 20.0) + 0j
            mag_s11 = math.sqrt(max(0.0, 1.0 - min(1.0, abs(t_tot) ** 2)))
            s21.append(t_tot)
            s11.append(complex(mag_s11, 0.0))
        return {"s11": s11, "s21": s21, "s12": s21, "s22": s11}

    wb_f_ghz = [0.3 + i * (2.7 / 250.0) for i in range(251)]
    fn_f_ghz = [0.7 + i * (0.6 / 300.0) for i in range(301)]
    wb_feats = extract_waveform_features([f * 1e9 for f in wb_f_ghz], _synth_bpf(wb_f_ghz), n_ports=2)
    fn_feats = extract_waveform_features([f * 1e9 for f in fn_f_ghz], _synth_bpf(fn_f_ghz), n_ports=2)

    assert wb_feats["s21_ripple_db"] is not None and wb_feats["s21_ripple_db"] < 3.0
    assert fn_feats["s21_ripple_db"] is not None and fn_feats["s21_ripple_db"] < 3.0
    assert wb_feats["f_res_ghz"] == pytest.approx(fn_feats["f_res_ghz"], rel=0.01)
    assert wb_feats["q_loaded"] is not None and fn_feats["q_loaded"] is not None
    assert abs(wb_feats["q_loaded"] - fn_feats["q_loaded"]) / fn_feats["q_loaded"] < 0.15

    # Stopband harmonic bump (-20 dB) must never win over -0.5 dB main passband
    pb_db = [-80.0, -40.0, -0.5, -3.5, -40.0, -60.0, -20.0, -60.0]
    pb_f = [0.5, 0.8, 1.0, 1.02, 1.2, 1.8, 2.5, 3.0]
    pb = _detect_s21_passband(pb_f, pb_db)
    assert pb is not None and pb["f0_ghz"] == pytest.approx(1.0, abs=0.05)

    # Single-notch filter must NOT be mistaken for a bandpass peak
    notch_f = [0.5, 0.8, 0.98, 1.0, 1.02, 1.2, 1.5]
    notch_db = [-0.2, -0.3, -15.0, -30.0, -15.0, -0.3, -0.2]
    assert _detect_s21_passband(notch_f, notch_db) is None

    # VLF scientific-notation & kHz band regex in failure_radar
    assert _row_band_span_ghz({"band": "1e-05-5e-05 GHz"}, {}) == pytest.approx((1e-5, 5e-5))
    assert _row_band_span_ghz({"band": "500-800 kHz"}, {}) == pytest.approx((5e-4, 8e-4))

    # CLI: --version, empty-roots scan message, stats NDA transparency & --include-nda
    runner = CliRunner()
    v_res = runner.invoke(app, ["--version"])
    assert v_res.exit_code == 0 and "design-kb" in v_res.output

    home = tmp_path / "cli_stage2_lib"
    assert runner.invoke(app, ["--home", str(home), "init"]).exit_code == 0
    s_txt = runner.invoke(app, ["--home", str(home), "scan"])
    assert s_txt.exit_code == 0 and "root add" in s_txt.output
    s_json = runner.invoke(app, ["--home", str(home), "scan", "--json"])
    assert s_json.exit_code == 0
    assert json.loads(s_json.output)["roots_scanned"] == 0

    nda_dir = tmp_path / "private_src"
    nda_dir.mkdir()
    (nda_dir / "note.md").write_text("# Private\nRestricted note.\n", encoding="utf-8")
    assert runner.invoke(app, ["--home", str(home), "root", "add", "priv", str(nda_dir), "--nda"]).exit_code == 0
    assert runner.invoke(app, ["--home", str(home), "scan"]).exit_code == 0

    st_pub = runner.invoke(app, ["--home", str(home), "stats", "--by", "kind", "--json"])
    assert st_pub.exit_code == 0
    pub_obj = json.loads(st_pub.output)
    assert pub_obj["groups"] == []
    assert pub_obj["nda_roots_excluded"] == 1

    st_pub_txt = runner.invoke(app, ["--home", str(home), "stats", "--by", "kind"])
    assert st_pub_txt.exit_code == 0 and "NDA root(s) excluded" in st_pub_txt.output

    st_nda = runner.invoke(app, ["--home", str(home), "stats", "--by", "kind", "--include-nda", "--json"])
    assert st_nda.exit_code == 0
    nda_obj = json.loads(st_nda.output)
    assert nda_obj["nda_roots_excluded"] == 0
    assert sum(g["count"] for g in nda_obj["groups"]) > 0
