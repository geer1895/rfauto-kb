"""Tests for Wave 33A: S-parameter causality and 4-port mixed-mode telemetry."""

from __future__ import annotations

import cmath
import math
from pathlib import Path

import pytest

from design_kb.contracts import AssetDraft, FileRecord
from design_kb.sparam_hygiene import (
    _max_sv,
    _mixed_mode_4port,
    _radix2_fft_stdlib,
    inspect_sparam_asset,
    inspect_sparam_file,
)
from design_kb.store import Store


def _write_2port_s2p(
    path: Path,
    freqs_ghz: list[float],
    s11_fn,
    s21_fn,
    *,
    s12_fn=None,
    s22_fn=None,
) -> Path:
    s12_fn = s12_fn or s21_fn
    s22_fn = s22_fn or s11_fn
    lines = ["# GHZ S RI R 50"]
    for f in freqs_ghz:
        s11 = s11_fn(f)
        s21 = s21_fn(f)
        s12 = s12_fn(f)
        s22 = s22_fn(f)
        lines.append(
            f"{f:.6f} "
            f"{s11.real:.10f} {s11.imag:.10f} "
            f"{s21.real:.10f} {s21.imag:.10f} "
            f"{s12.real:.10f} {s12.imag:.10f} "
            f"{s22.real:.10f} {s22.imag:.10f}"
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _write_4port_s4p(
    path: Path,
    freqs_ghz: list[float],
    mat_fn,
) -> Path:
    lines = ["# GHZ S RI R 50"]
    for f in freqs_ghz:
        mat = mat_fn(f)
        assert len(mat) == 4 and all(len(row) == 4 for row in mat)
        row_strs = []
        for r in range(4):
            entries = " ".join(f"{mat[r][c].real:.10f} {mat[r][c].imag:.10f}" for c in range(4))
            if r == 0:
                row_strs.append(f"{f:.6f} {entries}")
            else:
                row_strs.append(f"         {entries}")
        lines.extend(row_strs)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _balanced_diff_pair_matrix(
    f_ghz: float,
    *,
    diff_port_map: str = "12_34",
    tau_ns: float = 0.25,
    skew_ns: float = 0.0,
    coupling: float = 0.0,
) -> list[list[complex]]:
    """Build a passive, reciprocal 4-port differential line matrix.

    For ``diff_port_map="12_34"``, pair 1 is (1, 2) and pair 2 is (3, 4),
    so thru paths are 1<->3 (P) and 2<->4 (N).
    For ``diff_port_map="13_24"``, pair 1 is (1, 3) and pair 2 is (2, 4),
    so thru paths are 1<->2 (P) and 3<->4 (N).
    """
    p1, p2, p3, p4 = (0, 1, 2, 3) if diff_port_map == "12_34" else (0, 2, 1, 3)
    thru_p = 0.92 * cmath.exp(-1j * 2.0 * math.pi * f_ghz * tau_ns)
    thru_n = 0.92 * cmath.exp(-1j * 2.0 * math.pi * f_ghz * (tau_ns + skew_ns))
    xtalk = coupling * cmath.exp(-1j * 2.0 * math.pi * f_ghz * (tau_ns + 0.05))
    refl = 0.05 * cmath.exp(-1j * 2.0 * math.pi * f_ghz * 0.1)

    mat = [[0j for _ in range(4)] for _ in range(4)]
    for p in (p1, p2, p3, p4):
        mat[p][p] = refl
    mat[p1][p3] = mat[p3][p1] = thru_p
    mat[p2][p4] = mat[p4][p2] = thru_n
    # Symmetric crosstalk preserves differential balance (zero mode conversion).
    mat[p1][p4] = mat[p4][p1] = xtalk
    mat[p2][p3] = mat[p3][p2] = xtalk
    return mat


def _assert_telemetry_envelope(rep: dict) -> None:
    assert rep["is_health_verdict"] is False
    assert rep["derived"] is True
    assert rep["not_a_solver_result"] is True


class TestCausalityTelemetry:
    @pytest.mark.parametrize("use_numpy", [True, False])
    def test_causal_first_order_rc_from_dc(self, tmp_path: Path, use_numpy: bool) -> None:
        if use_numpy:
            pytest.importorskip("numpy")
        fc_ghz = 2.0
        freqs = [i * 0.1 for i in range(129)]  # 0.0 to 12.8 GHz
        s2p = _write_2port_s2p(
            tmp_path / "causal_rc.s2p",
            freqs,
            s11_fn=lambda f: (1j * f / fc_ghz) / (1.0 + 1j * f / fc_ghz),
            s21_fn=lambda f: 1.0 / (1.0 + 1j * f / fc_ghz),
        )
        rep = inspect_sparam_file(s2p, use_numpy=use_numpy)
        _assert_telemetry_envelope(rep)
        assert rep["mixed_mode"] is None
        caus = rep["causality"]
        assert caus["checked"] is True
        assert caus["skip_reason"] is None
        assert caus["port_pair"] == "S21"
        assert caus["backend"] == ("numpy_fft" if use_numpy else "stdlib_dft")
        assert caus["dc_extrapolated"] is False
        assert caus["n_fft"] >= 128
        assert caus["precursor_energy_ratio"] is not None
        assert caus["precursor_energy_ratio"] < 0.02
        assert caus["kk_residual"] is not None
        assert caus["kk_residual"] < 0.20
        assert caus["non_causal_flag"] is False
        assert "non_causal_precursor_detected" not in rep["flags"]

    @pytest.mark.parametrize("use_numpy", [True, False])
    def test_causal_delay_line_with_dc_extrapolation(self, tmp_path: Path, use_numpy: bool) -> None:
        if use_numpy:
            pytest.importorskip("numpy")
        tau_ns = 1.0
        freqs = [0.2 + i * 0.1 for i in range(100)]  # 0.2 to 10.1 GHz (no DC bin)
        s2p = _write_2port_s2p(
            tmp_path / "causal_delay.s2p",
            freqs,
            s11_fn=lambda _f: 0.0 + 0.0j,
            s21_fn=lambda f: 0.95 * cmath.exp(-1j * 2.0 * math.pi * f * tau_ns),
        )
        rep = inspect_sparam_file(s2p, use_numpy=use_numpy)
        _assert_telemetry_envelope(rep)
        caus = rep["causality"]
        assert caus["checked"] is True
        assert caus["dc_extrapolated"] is True
        assert caus["precursor_energy_ratio"] < 0.02
        assert caus["non_causal_flag"] is False
        assert "non_causal_precursor_detected" not in rep["flags"]

    @pytest.mark.parametrize("use_numpy", [True, False])
    def test_anticausal_delay_flagged(self, tmp_path: Path, use_numpy: bool) -> None:
        if use_numpy:
            pytest.importorskip("numpy")
        tau_ns = 1.0
        freqs = [i * 0.1 for i in range(129)]  # 0.0 to 12.8 GHz
        s2p = _write_2port_s2p(
            tmp_path / "anticausal.s2p",
            freqs,
            s11_fn=lambda _f: 0.0 + 0.0j,
            s21_fn=lambda f: 0.95 * cmath.exp(+1j * 2.0 * math.pi * f * tau_ns),
        )
        rep = inspect_sparam_file(s2p, use_numpy=use_numpy)
        _assert_telemetry_envelope(rep)
        caus = rep["causality"]
        assert caus["checked"] is True
        assert caus["port_pair"] == "S21"
        assert caus["precursor_energy_ratio"] > 0.30
        assert caus["kk_residual"] is not None
        assert caus["kk_residual"] > 1.0
        assert caus["non_causal_flag"] is True
        assert "non_causal_precursor_detected" in rep["flags"]

    def test_s11_fallback_one_port(self, tmp_path: Path) -> None:
        fc_ghz = 3.0
        freqs = [i * 0.2 for i in range(65)]
        lines = ["# GHZ S RI R 50"]
        for f in freqs:
            s11 = 0.8 / (1.0 + 1j * f / fc_ghz)
            lines.append(f"{f:.6f} {s11.real:.10f} {s11.imag:.10f}")
        s1p = tmp_path / "oneport.s1p"
        s1p.write_text("\n".join(lines) + "\n", encoding="utf-8")

        rep = inspect_sparam_file(s1p, use_numpy=False)
        _assert_telemetry_envelope(rep)
        caus = rep["causality"]
        assert caus["checked"] is True
        assert caus["port_pair"] == "S11"
        assert caus["precursor_energy_ratio"] < 0.02
        assert caus["non_causal_flag"] is False

    def test_skip_reasons_short_non_monotonic_non_uniform(self, tmp_path: Path) -> None:
        short = _write_2port_s2p(
            tmp_path / "short.s2p",
            [1.0, 2.0, 3.0, 4.0],
            s11_fn=lambda _f: 0.1j,
            s21_fn=lambda _f: 0.8 + 0.0j,
        )
        rep_short = inspect_sparam_file(short)
        assert rep_short["causality"]["checked"] is False
        assert rep_short["causality"]["skip_reason"] == "insufficient_points"
        assert "non_causal_precursor_detected" not in rep_short["flags"]

        non_mono_freqs = [float(i) for i in range(1, 20)]
        non_mono_freqs[10], non_mono_freqs[11] = non_mono_freqs[11], non_mono_freqs[10]
        non_mono = _write_2port_s2p(
            tmp_path / "nonmono.s2p",
            non_mono_freqs,
            s11_fn=lambda _f: 0.1 + 0.0j,
            s21_fn=lambda _f: 0.8 + 0.0j,
        )
        rep_nm = inspect_sparam_file(non_mono)
        assert rep_nm["causality"]["checked"] is False
        assert rep_nm["causality"]["skip_reason"] == "non_monotonic_freq"

        # Log-like non-uniform sweep.
        log_freqs = [0.1 * (1.25**i) for i in range(25)]
        non_uni = _write_2port_s2p(
            tmp_path / "log.s2p",
            log_freqs,
            s11_fn=lambda _f: 0.1 + 0.0j,
            s21_fn=lambda _f: 0.8 + 0.0j,
        )
        rep_nu = inspect_sparam_file(non_uni)
        assert rep_nu["causality"]["checked"] is False
        assert rep_nu["causality"]["skip_reason"] == "non_uniform_freq"

    def test_radix2_fft_matches_numpy(self) -> None:
        np = pytest.importorskip("numpy")
        data = [complex(math.sin(0.37 * k), math.cos(0.19 * k)) for k in range(64)]
        fwd_std = _radix2_fft_stdlib(data, inverse=False)
        fwd_np = np.fft.fft(np.asarray(data, dtype=complex))
        for a, b in zip(fwd_std, fwd_np, strict=True):
            assert abs(a - complex(b)) < 1e-10

        inv_std = _radix2_fft_stdlib(fwd_std, inverse=True)
        for a, b in zip(inv_std, data, strict=True):
            assert abs(a - b) < 1e-10


class TestMixedMode4Port:
    @pytest.mark.parametrize("diff_port_map", ["12_34", "13_24"])
    def test_balanced_differential_pair_and_unitary_sv(
        self,
        tmp_path: Path,
        diff_port_map: str,
    ) -> None:
        pytest.importorskip("numpy")
        freqs = [1.0 + i * 0.5 for i in range(20)]
        s4p = _write_4port_s4p(
            tmp_path / f"bal_{diff_port_map}.s4p",
            freqs,
            lambda f: _balanced_diff_pair_matrix(
                f,
                diff_port_map=diff_port_map,
                tau_ns=0.25,
                skew_ns=0.0,
                coupling=0.08,
            ),
        )
        # Verify exact unitary conservation of largest singular value.
        sample_mat = _balanced_diff_pair_matrix(
            3.5,
            diff_port_map=diff_port_map,
            tau_ns=0.25,
            skew_ns=0.03,
            coupling=0.12,
        )
        s_mm = _mixed_mode_4port(sample_mat, diff_port_map=diff_port_map)
        sv_se, _ = _max_sv(sample_mat, use_numpy=True)
        sv_mm, _ = _max_sv(s_mm, use_numpy=True)
        assert abs(sv_mm - sv_se) < 1e-9

        rep = inspect_sparam_file(s4p, diff_port_map=diff_port_map)
        _assert_telemetry_envelope(rep)
        mm = rep["mixed_mode"]
        assert mm is not None
        assert mm["available"] is True
        assert mm["diff_port_map"] == diff_port_map
        assert mm["n_points"] == len(freqs)
        assert mm["derived"] is True
        assert mm["not_a_solver_result"] is True
        assert mm["cmrr_min_db"] == pytest.approx(120.0)
        assert mm["sdc21_max_db"] < -100.0
        assert mm["scd21_max_db"] < -100.0
        assert mm["sdd21_max_db"] > -2.0
        assert mm["scc21_max_db"] > -2.0
        assert mm["sdd11_min_db"] < -20.0

    @pytest.mark.parametrize("diff_port_map", ["12_34", "13_24"])
    def test_asymmetric_skew_degrades_cmrr_and_raises_mode_conversion(
        self,
        tmp_path: Path,
        diff_port_map: str,
    ) -> None:
        freqs = [1.0 + i * 0.25 for i in range(24)]
        s4p = _write_4port_s4p(
            tmp_path / f"skew_{diff_port_map}.s4p",
            freqs,
            lambda f: _balanced_diff_pair_matrix(
                f,
                diff_port_map=diff_port_map,
                tau_ns=0.25,
                skew_ns=0.04,
                coupling=0.0,
            ),
        )
        rep = inspect_sparam_file(s4p, diff_port_map=diff_port_map, use_numpy=False)
        _assert_telemetry_envelope(rep)
        mm = rep["mixed_mode"]
        assert mm is not None
        assert mm["sdc21_max_db"] > -30.0
        assert mm["scd21_max_db"] > -30.0
        assert mm["cmrr_min_db"] < 30.0

    def test_invalid_diff_port_map_raises(self, tmp_path: Path) -> None:
        s2p = _write_2port_s2p(
            tmp_path / "dummy.s2p",
            [1.0, 2.0],
            s11_fn=lambda _f: 0.1 + 0.0j,
            s21_fn=lambda _f: 0.8 + 0.0j,
        )
        with pytest.raises(ValueError, match="diff_port_map"):
            inspect_sparam_file(s2p, diff_port_map="14_23")

        store = Store.open(tmp_path / "dkb.sqlite3")
        try:
            store.upsert_root("r1", "lab", str(tmp_path), False, {})
            fid = store.upsert_file(
                FileRecord(
                    path=s2p,
                    rel_path="dummy.s2p",
                    name="dummy.s2p",
                    ext=".s2p",
                    size=100,
                    mtime_ns=1,
                    content_sha256="sha1",
                    root_id="r1",
                    root_path=tmp_path,
                )
            )
            aid = store.add_asset(
                fid,
                AssetDraft(
                    kind="s_param",
                    title="Dummy",
                    text="dummy",
                    fields={},
                    tags=[],
                    locator="",
                    level=2,
                    method="test",
                ),
                connector_id="test",
                connector_version="1",
                content_sha256="sha1",
            )
            store.conn.commit()
            with pytest.raises(ValueError, match="diff_port_map"):
                inspect_sparam_asset(store, aid, diff_port_map="14_23")
        finally:
            store.close()
