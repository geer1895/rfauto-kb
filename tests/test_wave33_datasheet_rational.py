"""Tests for Wave 33C: datasheet_compare and rational_fingerprint."""

from __future__ import annotations

import ast
import json
import math
import subprocess
import sys
from pathlib import Path

from design_kb.datasheet_compare import compare_parts
from design_kb.rational_fingerprint import (
    compare_rational_fingerprints,
    extract_rational_fingerprint,
    extract_rational_from_touchstone,
)
from design_kb.store import Store

_NOW = "2026-12-21T00:00:00+00:00"
_SRC_DIR = Path(__file__).resolve().parents[1] / "src" / "design_kb"


def _add_asset(
    store: Store,
    *,
    file_id: str,
    rel_path: str,
    asset_id: str,
    kind: str = "document",
    title: str,
    text: str = "",
    fields: dict[str, object] | None = None,
    substrate: str = "",
) -> None:
    store.conn.execute(
        "INSERT OR IGNORE INTO roots (id, name, path, added_at) VALUES (?, ?, ?, ?)",
        ("root_1", "synth", "/synth", _NOW),
    )
    store.conn.execute(
        "INSERT OR IGNORE INTO files "
        "(file_id, root_id, rel_path, name, ext, size, mtime_ns, status, scanned_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            file_id,
            "root_1",
            rel_path,
            Path(rel_path).name,
            Path(rel_path).suffix.lstrip(".") or "txt",
            len(text),
            1,
            "ok",
            _NOW,
        ),
    )
    store.conn.execute(
        "INSERT OR IGNORE INTO assets "
        "(asset_id, kind, title, text, fields_json, tags_json, level, method, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            asset_id,
            kind,
            title,
            text,
            json.dumps(fields or {}, ensure_ascii=False),
            "[]",
            2,
            "synth",
            _NOW,
        ),
    )
    store.conn.execute(
        "INSERT OR IGNORE INTO file_assets (file_id, asset_id, ordinal) VALUES (?, ?, ?)",
        (file_id, asset_id, 0),
    )
    if substrate:
        store.conn.execute(
            "INSERT OR REPLACE INTO design_facets ("
            "asset_id, kind, template, run_id, band, substrate, er, h_mm, "
            "f_min_ghz, f_max_ghz, s11_max_db, s11_min_db, s21_min_db, s21_max_db, "
            "feasible, solver, fidelity_tier, status, contract_verified, n_ports, "
            "params_json, dimensionless_json, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                asset_id,
                "design_point",
                "",
                "",
                "",
                substrate,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                "",
                "",
                "",
                None,
                None,
                "{}",
                "{}",
                _NOW,
            ),
        )


def _assert_fp_honesty(payload: dict[str, object]) -> None:
    assert payload["derived"] is True
    assert payload["not_a_solver_result"] is True
    assert payload["is_health_verdict"] is False


def _rlc_bandpass_s21(freqs_hz: list[float], f0_hz: float, q: float) -> list[complex]:
    out: list[complex] = []
    for f in freqs_hz:
        x = q * (f / f0_hz - f0_hz / f)
        out.append(1.0 / complex(1.0, x))
    return out


def _resonator_s11(freqs_hz: list[float], f0_hz: float, q: float, depth: float = 0.95) -> list[complex]:
    out: list[complex] = []
    for f in freqs_hz:
        x = q * (f / f0_hz - f0_hz / f)
        out.append(1.0 - depth / complex(1.0, x))
    return out


def _elliptic_notch_s21(
    freqs_hz: list[float],
    f0_hz: float,
    bw_hz: float,
    zeros_hz: tuple[float, float],
) -> list[complex]:
    """2nd-order bandpass shaped with two real-frequency finite transmission zeros."""
    q = f0_hz / bw_hz
    fz1, fz2 = zeros_hz
    raw: list[complex] = []
    for f in freqs_hz:
        # Rational numerator vanishes exactly at fz1 and fz2.
        num = (f * f - fz1 * fz1) * (f * f - fz2 * fz2)
        den_z = (f0_hz * f0_hz - fz1 * fz1) * (f0_hz * f0_hz - fz2 * fz2)
        bp = 1.0 / complex(1.0, q * (f / f0_hz - f0_hz / f))
        # Softly roll off far-out numerator growth with an extra bandpass order.
        skirt = 1.0 / complex(1.0, 0.5 * q * (f / f0_hz - f0_hz / f))
        # Normalize zero factor against passband center without blowing up stopband.
        notch_scale = abs(num / den_z)
        notch = notch_scale / (1.0 + 0.35 * notch_scale) * 1.35
        raw.append(bp * skirt * notch)
    peak = max(abs(v) for v in raw)
    return [v / peak for v in raw]


# ---------------------------------------------------------------------------
# datasheet_compare tests
# ---------------------------------------------------------------------------


def test_compare_parts_matrix_conflicts_and_zero_fabrication(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "lib.db")
    try:
        _add_asset(
            store,
            file_id="f_ro1",
            rel_path="datasheets/ro4350b.md",
            asset_id="a_ro1",
            title="RO4350B laminate datasheet",
            text="RO4350B laminate: Dk = 3.48, Df = 0.0037, thickness = 0.508 mm, Tg = 280 C",
            fields={"substrate": "RO4350B", "er": 3.48, "df": 0.0037, "h_mm": 0.508},
            substrate="RO4350B",
        )
        _add_asset(
            store,
            file_id="f_ro2",
            rel_path="notes/ro4350b_legacy.md",
            asset_id="a_ro2",
            title="RO4350B legacy coupon note",
            text="RO4350B measured coupon: Dk = 4.2",
            fields={"substrate": "RO4350B", "dk": 4.2},
            substrate="RO4350B",
        )
        _add_asset(
            store,
            file_id="f_fr4",
            rel_path="datasheets/fr4.md",
            asset_id="a_fr4",
            title="FR4 standard datasheet",
            text="FR4 core: εr = 4.4, tanδ = 0.02, loss tangent: 0.02",
            fields={"substrate": "FR4", "er": 4.4, "loss_tangent": 0.02},
            substrate="FR4",
        )
        store.conn.commit()

        result = compare_parts(
            store,
            ["RO4350B", "FR4", "NO_SUCH_SUBSTRATE"],
            metrics=["dk", "df", "h_mm", "tg_c", "p1db_dbm"],
        )

        assert result["derived"] is True
        assert result["not_a_solver_result"] is True
        assert result["parts"] == ["RO4350B", "FR4", "NO_SUCH_SUBSTRATE"]
        assert result["metrics"] == ["dk", "df", "h_mm", "tg_c", "p1db_dbm"]

        # RO4350B citations and conflict detection (3.48 vs 4.2 -> 17.1% spread > 10%)
        ro_dk = result["matrix"]["dk"]["RO4350B"]
        assert ro_dk is not None
        assert ro_dk["asset_id"] in {"a_ro1", "a_ro2"}
        assert ro_dk["source"] == "fields"
        assert ro_dk["conflict"] is True
        assert len(ro_dk["all_values"]) == 2
        assert {v["asset_id"] for v in ro_dk["all_values"]} == {"a_ro1", "a_ro2"}
        assert any(
            c["part"] == "RO4350B" and c["metric"] == "dk" and c["rel_spread"] > 0.10
            for c in result["conflicts"]
        )

        ro_df = result["matrix"]["df"]["RO4350B"]
        assert ro_df is not None and math.isclose(ro_df["value"], 0.0037, rel_tol=1e-6)
        assert ro_df["rel_path"] == "datasheets/ro4350b.md"

        ro_h = result["matrix"]["h_mm"]["RO4350B"]
        assert ro_h is not None and math.isclose(ro_h["value"], 0.508, rel_tol=1e-6)
        assert ro_h["unit"] == "mm"

        ro_tg = result["matrix"]["tg_c"]["RO4350B"]
        assert ro_tg is not None and math.isclose(ro_tg["value"], 280.0, rel_tol=1e-6)
        assert ro_tg["source"] == "text"

        # FR4 missing p1db_dbm and h_mm -> strictly None
        fr4_dk = result["matrix"]["dk"]["FR4"]
        assert fr4_dk is not None and math.isclose(fr4_dk["value"], 4.4, rel_tol=1e-6)
        assert fr4_dk["asset_id"] == "a_fr4"
        fr4_df = result["matrix"]["df"]["FR4"]
        assert fr4_df is not None and math.isclose(fr4_df["value"], 0.02, rel_tol=1e-6)
        assert result["matrix"]["p1db_dbm"]["FR4"] is None
        assert result["matrix"]["h_mm"]["FR4"] is None

        # Unknown part -> all None, zero matched assets (zero fabrication)
        assert result["coverage"]["NO_SUCH_SUBSTRATE"]["matched_assets"] == 0
        assert result["coverage"]["NO_SUCH_SUBSTRATE"]["populated_metrics"] == 0
        assert result["coverage"]["NO_SUCH_SUBSTRATE"]["missing_metrics"] == result["metrics"]
        for metric in result["metrics"]:
            assert result["matrix"][metric]["NO_SUCH_SUBSTRATE"] is None
    finally:
        store.close()


def test_compare_parts_edge_cases_wildcards_and_cross_part_guard(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "edge.db")
    try:
        _add_asset(
            store,
            file_id="f1",
            rel_path="notes/amp.md",
            asset_id="a_lna",
            title="LNA-100 evaluation",
            text="LNA-100: gain: 18.5 dB, NF = 1.2 dB, P1dB = 22 dBm",
            fields={"part": "LNA-100"},
        )
        _add_asset(
            store,
            file_id="f2",
            rel_path="notes/fr4_vs_ro.md",
            asset_id="a_cmp",
            title="FR4 baseline run",
            text=(
                "Compared against RO4350B in literature.\n"
                "RO4350B (Dk = 3.48) vs FR4 (Dk = 4.4)\n"
            ),
            fields={"substrate": "FR4", "er": 4.4},
            substrate="FR4",
        )
        store.conn.commit()

        # Empty names
        empty_res = compare_parts(store, [])
        assert empty_res["parts"] == []
        assert empty_res["matrix"] == {}
        assert empty_res["derived"] is True
        assert empty_res["not_a_solver_result"] is True

        # Single part + text parsing
        single = compare_parts(store, ["LNA-100"])
        assert single["coverage"]["LNA-100"]["matched_assets"] == 1
        assert math.isclose(single["matrix"]["gain_db"]["LNA-100"]["value"], 18.5)
        assert math.isclose(single["matrix"]["nf_db"]["LNA-100"]["value"], 1.2)
        assert math.isclose(single["matrix"]["p1db_dbm"]["LNA-100"]["value"], 22.0)

        # SQL wildcard characters must be escaped literally (never match arbitrary chars)
        wild = compare_parts(store, ["%", "_", "FR_4"], metrics=["dk"])
        assert wild["coverage"]["%"]["matched_assets"] == 0
        assert wild["coverage"]["_"]["matched_assets"] == 0
        assert wild["coverage"]["FR_4"]["matched_assets"] == 0
        assert wild["matrix"]["dk"]["%"] is None
        assert wild["matrix"]["dk"]["_"] is None
        assert wild["matrix"]["dk"]["FR_4"] is None

        # Cross-part contamination guard: FR4 fields_json (er=4.4) must NOT leak to RO4350B
        cmp_res = compare_parts(store, ["RO4350B", "FR4"], metrics=["er", "loss_tangent"])
        assert cmp_res["metrics"] == ["er", "loss_tangent"]
        assert math.isclose(cmp_res["matrix"]["er"]["RO4350B"]["value"], 3.48, rel_tol=1e-6)
        assert cmp_res["matrix"]["er"]["RO4350B"]["source"] == "text"
        assert math.isclose(cmp_res["matrix"]["er"]["FR4"]["value"], 4.4, rel_tol=1e-6)
        assert cmp_res["matrix"]["er"]["FR4"]["source"] == "fields"
        assert cmp_res["matrix"]["loss_tangent"]["RO4350B"] is None
    finally:
        store.close()


# ---------------------------------------------------------------------------
# rational_fingerprint tests
# ---------------------------------------------------------------------------


def test_rational_fingerprint_rlc_bandpass_f0_and_q() -> None:
    f0_true = 2.4e9
    q_true = 20.0
    n_pts = 401
    freqs = [1.8e9 + (3.0e9 - 1.8e9) * i / (n_pts - 1) for i in range(n_pts)]
    s21 = _rlc_bandpass_s21(freqs, f0_true, q_true)

    fp = extract_rational_fingerprint(freqs, s21)
    _assert_fp_honesty(fp)
    assert fp["has_features"] is True
    assert fp["detected_mode"] == "s21"
    assert fp["fingerprint_summary"]["n_poles"] >= 1

    dom = fp["poles"][0]
    assert abs(dom["f0_hz"] - f0_true) / f0_true < 0.01
    assert dom["q_loaded"] is not None
    assert abs(dom["q_loaded"] - q_true) / q_true < 0.10
    assert dom["pole_approx_hz"] is not None
    assert dom["pole_approx_hz"][0] < 0.0
    assert math.isclose(dom["pole_approx_hz"][1], dom["f0_hz"])


def test_rational_fingerprint_s11_resonator_dip() -> None:
    f0_true = 3.5e9
    q_true = 25.0
    n_pts = 401
    freqs = [3.0e9 + (4.0e9 - 3.0e9) * i / (n_pts - 1) for i in range(n_pts)]
    s11 = _resonator_s11(freqs, f0_true, q_true, depth=0.96)

    fp = extract_rational_fingerprint(freqs, s11)
    _assert_fp_honesty(fp)
    assert fp["has_features"] is True
    assert fp["detected_mode"] == "s11"
    dom = fp["poles"][0]
    assert abs(dom["f0_hz"] - f0_true) / f0_true < 0.01
    assert dom["q_loaded"] is not None
    assert abs(dom["q_loaded"] - q_true) / q_true < 0.10
    assert fp["zeros"] == []


def test_rational_fingerprint_two_finite_transmission_zeros() -> None:
    f0_true = 2.4e9
    bw_true = 0.25e9
    fz1_true = 1.8e9
    fz2_true = 3.1e9
    n_pts = 501
    freqs = [1.2e9 + (3.8e9 - 1.2e9) * i / (n_pts - 1) for i in range(n_pts)]
    s21 = _elliptic_notch_s21(freqs, f0_true, bw_true, (fz1_true, fz2_true))

    fp = extract_rational_fingerprint(freqs, s21, mode="s21", min_prominence_db=3.0)
    _assert_fp_honesty(fp)
    assert fp["has_features"] is True
    assert fp["fingerprint_summary"]["n_zeros"] >= 2

    found_zeros = sorted(z["f_zero_hz"] for z in fp["zeros"][:2])
    assert abs(found_zeros[0] - fz1_true) / fz1_true < 0.015
    assert abs(found_zeros[1] - fz2_true) / fz2_true < 0.015
    assert fp["fingerprint_summary"]["lowest_zero_hz"] <= found_zeros[0]
    assert fp["fingerprint_summary"]["highest_zero_hz"] >= found_zeros[1]


def test_compare_rational_fingerprints_similarity_ordering() -> None:
    freqs_a = [1.2e9 + (3.8e9 - 1.2e9) * i / 400 for i in range(401)]
    fp_ref = extract_rational_fingerprint(
        freqs_a, _elliptic_notch_s21(freqs_a, 2.4e9, 0.20e9, (1.8e9, 3.1e9)), mode="s21"
    )
    fp_shifted = extract_rational_fingerprint(
        freqs_a, _elliptic_notch_s21(freqs_a, 2.45e9, 0.22e9, (1.85e9, 3.15e9)), mode="s21"
    )
    freqs_u = [3.5e9 + (7.5e9 - 3.5e9) * i / 400 for i in range(401)]
    fp_unrelated = extract_rational_fingerprint(
        freqs_u, _rlc_bandpass_s21(freqs_u, 5.8e9, 5.0), mode="s21"
    )

    sim_self = compare_rational_fingerprints(fp_ref, fp_ref)
    sim_shifted = compare_rational_fingerprints(fp_ref, fp_shifted)
    sim_unrel = compare_rational_fingerprints(fp_ref, fp_unrelated)

    for payload in (sim_self, sim_shifted, sim_unrel):
        _assert_fp_honesty(payload)
    assert math.isclose(sim_self["similarity"], 1.0, abs_tol=1e-6)
    assert sim_shifted["similarity"] > sim_unrel["similarity"]
    assert sim_shifted["similarity"] > 0.80

    empty_fp = extract_rational_fingerprint([], [])
    sim_empty = compare_rational_fingerprints(fp_ref, empty_fp)
    _assert_fp_honesty(sim_empty)
    assert sim_empty["similarity"] is None


def test_rational_fingerprint_invalid_and_flat_sweeps() -> None:
    # Empty
    fp_empty = extract_rational_fingerprint([], [])
    _assert_fp_honesty(fp_empty)
    assert fp_empty["has_features"] is False
    assert fp_empty["skip_reason"] == "insufficient_points"

    # Short (< 5 points)
    fp_short = extract_rational_fingerprint([1e9, 2e9, 3e9, 4e9], [1, 1, 1, 1])
    _assert_fp_honesty(fp_short)
    assert fp_short["has_features"] is False
    assert fp_short["skip_reason"] == "insufficient_points"

    # Constant / flat
    freqs = [1e9 + i * 1e8 for i in range(20)]
    fp_flat = extract_rational_fingerprint(freqs, [0.5 + 0.0j] * 20)
    _assert_fp_honesty(fp_flat)
    assert fp_flat["has_features"] is False
    assert fp_flat["skip_reason"] == "flat_response"

    # Non-monotonic
    fp_nonmono = extract_rational_fingerprint([1e9, 2e9, 1.5e9, 3e9, 4e9], [0.1, 0.5, 1.0, 0.5, 0.1])
    _assert_fp_honesty(fp_nonmono)
    assert fp_nonmono["has_features"] is False
    assert fp_nonmono["skip_reason"] == "non_monotonic_freq"

    # Non-finite
    fp_nan = extract_rational_fingerprint(freqs[:6], [0.1, 0.5, complex(math.nan, 0), 0.5, 0.1, 0.05])
    _assert_fp_honesty(fp_nan)
    assert fp_nan["has_features"] is False
    assert fp_nan["skip_reason"] == "non_finite_values"

    # Length mismatch
    fp_mis = extract_rational_fingerprint(freqs[:6], [0.1, 0.5, 1.0])
    _assert_fp_honesty(fp_mis)
    assert fp_mis["has_features"] is False
    assert fp_mis["skip_reason"] == "length_mismatch"


def test_extract_rational_from_touchstone(tmp_path: Path) -> None:
    s2p = tmp_path / "bandpass.s2p"
    f0_true = 2.4e9
    q_true = 20.0
    freqs = [1.8e9 + (3.0e9 - 1.8e9) * i / 240 for i in range(241)]
    s21_vals = _rlc_bandpass_s21(freqs, f0_true, q_true)
    s11_vals = _resonator_s11(freqs, f0_true, q_true, depth=0.95)

    lines = ["# GHZ S RI R 50"]
    for f, s11, s21 in zip(freqs, s11_vals, s21_vals, strict=True):
        lines.append(
            f"{f / 1e9:.6f} "
            f"{s11.real:.8f} {s11.imag:.8f} "
            f"{s21.real:.8f} {s21.imag:.8f} "
            f"{s21.real:.8f} {s21.imag:.8f} "
            f"{s11.real:.8f} {s11.imag:.8f}"
        )
    s2p.write_text("\n".join(lines) + "\n", encoding="utf-8")

    fp_s21 = extract_rational_from_touchstone(s2p, port_pair=(2, 1))
    _assert_fp_honesty(fp_s21)
    assert fp_s21["has_features"] is True
    assert fp_s21["detected_mode"] == "s21"
    assert abs(fp_s21["poles"][0]["f0_hz"] - f0_true) / f0_true < 0.01
    assert abs(fp_s21["poles"][0]["q_loaded"] - q_true) / q_true < 0.10

    fp_s11 = extract_rational_from_touchstone(s2p, port_pair=(1, 1))
    _assert_fp_honesty(fp_s11)
    assert fp_s11["has_features"] is True
    assert fp_s11["detected_mode"] == "s11"
    assert abs(fp_s11["poles"][0]["f0_hz"] - f0_true) / f0_true < 0.01

    fp_missing = extract_rational_from_touchstone(tmp_path / "does_not_exist.s2p")
    _assert_fp_honesty(fp_missing)
    assert fp_missing["has_features"] is False
    assert fp_missing["skip_reason"] == "file_not_found"


def test_pure_core_no_top_level_numpy_and_blocked_import() -> None:
    for mod_name in ("datasheet_compare.py", "rational_fingerprint.py"):
        tree = ast.parse((_SRC_DIR / mod_name).read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, ast.Import):
                assert all(alias.name.split(".")[0] != "numpy" for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".")[0] != "numpy"

    # Runtime verification with numpy blocked at import time
    code = (
        "import sys, math\n"
        "class BlockNumpy:\n"
        "    def find_spec(self, fullname, path, target=None):\n"
        "        if fullname == 'numpy' or fullname.startswith('numpy.'):\n"
        "            raise ImportError('numpy blocked')\n"
        "        return None\n"
        "sys.meta_path.insert(0, BlockNumpy())\n"
        "from design_kb.datasheet_compare import compare_parts\n"
        "from design_kb.rational_fingerprint import extract_rational_fingerprint, compare_rational_fingerprints\n"
        "freqs = [1.8e9 + (3.0e9 - 1.8e9) * i / 200 for i in range(201)]\n"
        "s21 = [1.0 / complex(1.0, 20.0 * (f / 2.4e9 - 2.4e9 / f)) for f in freqs]\n"
        "fp = extract_rational_fingerprint(freqs, s21)\n"
        "assert fp['has_features'] is True\n"
        "assert abs(fp['poles'][0]['f0_hz'] - 2.4e9) / 2.4e9 < 0.01\n"
        "assert 'numpy' not in sys.modules\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
