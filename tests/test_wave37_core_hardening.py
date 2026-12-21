"""Wave 37A regression tests: physics, math, and core engine hardening."""

from __future__ import annotations

import json
import math
import sqlite3
import warnings
from pathlib import Path
from typing import Any

import pytest

from design_kb.connectors.sparam_file import _complex
from design_kb.datasheet_compare import (
    _asset_fields_belong_to_part,
    _compile_part_regex,
    _nearest_anchor_for_span,
    _relative_spread,
    compare_parts,
)
from design_kb.duckdb_bridge import (
    _matching_raw_templates as ddb_matching_templates,
)
from design_kb.duckdb_bridge import (
    cross_query_external_table,
    duckdb_knowledge_gap_agg,
    facet_analytics_summary,
)
from design_kb.em_manifold import (
    _project_candidate_tuple,
    project_em_point,
    search_em_manifold,
)
from design_kb.failure_radar import _derive_symptoms, build_failure_radar
from design_kb.knowledge_gap import (
    _matching_raw_templates as kg_matching_templates,
)
from design_kb.knowledge_gap import (
    analyze_knowledge_gaps,
)
from design_kb.multi_head import SparseInvertedIndex, muvera_encode_passages
from design_kb.muvera import MUVERAConfig, MUVERAEncoder, fde_rank
from design_kb.rational_fingerprint import (
    _extract_poles_s11,
    _refine_extremum,
    compare_rational_fingerprints,
    extract_rational_from_touchstone,
)
from design_kb.solver_convergence import (
    _CANDIDATE_EXTS,
    analyze_library_convergence,
    parse_hfss_adaptive_passes,
    parse_openems_energy_decay,
)
from design_kb.sparam_hygiene import (
    _compute_causality_telemetry,
    _max_sv_stdlib,
    inspect_sparam_file,
)
from design_kb.store import Store

_NOW = "2026-12-21T00:00:00+00:00"


class _BareStore:
    """Minimal Store-like wrapper over a raw empty SQLite database."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.conn = sqlite3.connect(str(path))
        self.conn.row_factory = sqlite3.Row

    def close(self) -> None:
        self.conn.close()


# ---------------------------------------------------------------------------
# 1. sparam_hygiene.py & 2. connectors/sparam_file.py
# ---------------------------------------------------------------------------


def test_cmrr_uses_sdc21_not_scd21(tmp_path: Path) -> None:
    # Build a non-reciprocal 4x4 matrix where S_mm = M @ S @ M^T has distinct
    # S_DD21 = 0.8, S_DC21 = 0.2, S_CD21 = 0.01 (so CMRR_DC = 20*log10(0.8/0.2) = 12.0412 dB,
    # whereas erroneous CMRR_CD would be 20*log10(0.8/0.01) = 38.0618 dB).
    inv = 1.0 / math.sqrt(2.0)
    m = [
        [inv, -inv, 0.0, 0.0],
        [0.0, 0.0, inv, -inv],
        [inv, inv, 0.0, 0.0],
        [0.0, 0.0, inv, inv],
    ]
    s_mm_target = [
        [0.0, 0.0, 0.0, 0.0],
        [0.8, 0.0, 0.2, 0.0],   # S_DD21 = 0.8, S_DC21 = 0.2
        [0.0, 0.0, 0.0, 0.0],
        [0.01, 0.0, 0.7, 0.0],  # S_CD21 = 0.01, S_CC21 = 0.7
    ]
    # S = M^T @ S_mm @ M
    tmp_m = [
        [sum(m[k][r] * s_mm_target[k][c] for k in range(4)) for c in range(4)]
        for r in range(4)
    ]
    s_se = [
        [sum(tmp_m[r][k] * m[k][c] for k in range(4)) for c in range(4)]
        for r in range(4)
    ]
    lines = ["# GHZ S RI R 50"]
    for f in (1.0, 2.0):
        for r in range(4):
            entries = " ".join(f"{s_se[r][c]:.10f} 0.0" for c in range(4))
            lines.append(f"{f:.3f} {entries}" if r == 0 else f"      {entries}")
    s4p = tmp_path / "nonrecip.s4p"
    s4p.write_text("\n".join(lines) + "\n", encoding="utf-8")

    rep = inspect_sparam_file(s4p, use_numpy=False, diff_port_map="12_34")
    assert rep["derived"] is True
    assert rep["not_a_solver_result"] is True
    assert rep["is_health_verdict"] is False
    mm = rep["mixed_mode"]
    expected_cmrr = 20.0 * math.log10(0.8 / 0.2)
    assert mm["cmrr_min_db"] == pytest.approx(expected_cmrr, abs=1e-3)


def test_max_sv_stdlib_prescales_extreme_magnitudes() -> None:
    zero2 = [[0j, 0j], [0j, 0j]]
    assert _max_sv_stdlib(zero2) == (0.0, "stdlib_exact")
    zero3 = [[0j, 0j, 0j], [0j, 0j, 0j], [0j, 0j, 0j]]
    assert _max_sv_stdlib(zero3) == (0.0, "stdlib_power_iter")

    big = 1e200
    mat2 = [[complex(big, 0.0), 0j], [0j, complex(big, 0.0)]]
    sv2, backend2 = _max_sv_stdlib(mat2)
    assert backend2 == "stdlib_exact"
    assert math.isfinite(sv2)
    assert sv2 == pytest.approx(big, rel=1e-6)

    mat3 = [
        [complex(big, 0.0), 0j, 0j],
        [0j, complex(0.5 * big, 0.0), 0j],
        [0j, 0j, complex(0.25 * big, 0.0)],
    ]
    sv3, backend3 = _max_sv_stdlib(mat3)
    assert backend3 == "stdlib_power_iter"
    assert math.isfinite(sv3)
    assert sv3 == pytest.approx(big, rel=1e-4)


def test_csv_db_overflow_and_complex_overflow_handled(tmp_path: Path) -> None:
    assert _complex(10000.0, 45.0, "DB") is None

    csv_path = tmp_path / "overflow.csv"
    csv_path.write_text(
        "Freq(GHz),S11(dB)\n"
        "1.0,10000.0\n"
        "2.0,-10.0\n",
        encoding="utf-8",
    )
    rep = inspect_sparam_file(csv_path, use_numpy=False)
    assert rep["derived"] is True
    assert rep["non_finite_count"] >= 1


def test_causality_telemetry_prescales_large_spectrum() -> None:
    scale = 1e200
    series = [
        (i * 1e9, complex(scale / (1.0 + i * 0.25), -scale * i * 0.25 / (1.0 + i * 0.25)))
        for i in range(32)
    ]
    res = _compute_causality_telemetry(
        parameter="S",
        n_points=32,
        non_finite_count=0,
        freq_monotonic_strict=True,
        s21_series=series,
        s11_series=[],
        np_mod=None,
    )
    assert res["checked"] is True
    assert res["precursor_energy_ratio"] is not None
    assert math.isfinite(res["precursor_energy_ratio"])
    assert res["kk_residual"] is not None
    assert math.isfinite(res["kk_residual"])


# ---------------------------------------------------------------------------
# 3. solver_convergence.py
# ---------------------------------------------------------------------------


def test_solver_convergence_hardening(tmp_path: Path) -> None:
    assert _CANDIDATE_EXTS == ("log", "conv", "txt", "out")

    # Invalid solver rejected even on empty DB.
    bare = _BareStore(tmp_path / "empty_bare.sqlite")
    try:
        with pytest.raises(ValueError, match="Unsupported solver"):
            analyze_library_convergence(bare, solver="magic")  # type: ignore[arg-type]
    finally:
        bare.close()

    # Zero-energy (-inf dB) on timestep 0 is underflow, NOT diverged.
    log_underflow = """
    openEMS FDTD run
    End criteria: -50 dB
    [@ 0s] Timestep: 0 || Energy: 0 (-inf dB)
    [@ 2s] Timestep: 2000 || Energy: 1.00e-02 (-20.0 dB)
    [@ 6s] Timestep: 6000 || Energy: 3.16e-06 (-55.0 dB)
    Energy decay criterion reached.
    """
    res_u = parse_openems_energy_decay(log_underflow)
    assert res_u["diverged"] is False
    assert "fdtd_diverged" not in res_u["flags"]
    assert res_u["samples"][0]["energy_db"] is None
    assert res_u["converged"] is True

    # Non-finite linear energy with (-inf dB) or NaN stays diverged.
    res_bad = parse_openems_energy_decay(
        "openEMS FDTD run\n[@ 1s] Timestep: 100 || Energy: 1e999 (-inf dB)\n"
    )
    assert res_bad["diverged"] is True
    assert "fdtd_diverged" in res_bad["flags"]

    res_nan = parse_openems_energy_decay(
        "openEMS FDTD run\n[@ 1s] Timestep: 100 || Energy: NaN (NaN dB)\n"
    )
    assert res_nan["diverged"] is True

    # Reversed/equal timesteps yield decay_rate_db_per_1k_steps = None.
    res_rev = parse_openems_energy_decay(
        "[@ 1s] Timestep: 5000 || Energy: -20.0 dB\n"
        "[@ 2s] Timestep: 2000 || Energy: -40.0 dB\n"
    )
    assert res_rev["decay_rate_db_per_1k_steps"] is None

    # HFSS [0.0, 0.0, 0.0] delta_series must not mark stalled.
    res_zero = parse_hfss_adaptive_passes(
        "Adaptive Pass 1: Tetrahedra = 1000, Max Delta S = 0.0\n"
        "Adaptive Pass 2: Tetrahedra = 2000, Max Delta S = 0.0\n"
        "Adaptive Pass 3: Tetrahedra = 3000, Max Delta S = 0.0\n"
    )
    assert res_zero["stalled"] is False
    assert "mesh_non_convergence" not in res_zero["flags"]

    # SQL matches ext without leading dot and excludes status='missing'.
    store = Store.open(tmp_path / "conv_ext.sqlite")
    try:
        store.conn.execute(
            "INSERT INTO roots (id, name, path, added_at) VALUES ('r1', 's', '/s', ?)",
            (_NOW,),
        )
        for fid, aid, rel, ext, status in (
            ("f1", "a1", "runs/run_ok", "log", "ok"),
            ("f2", "a2", "runs/run_gone", ".log", "missing"),
        ):
            store.conn.execute(
                "INSERT INTO files (file_id, root_id, rel_path, name, ext, size, mtime_ns, status, scanned_at) "
                "VALUES (?, 'r1', ?, ?, ?, 100, 1, ?, ?)",
                (fid, rel, Path(rel).name, ext, status, _NOW),
            )
            store.conn.execute(
                "INSERT INTO assets (asset_id, kind, title, text, fields_json, tags_json, level, method, created_at) "
                "VALUES (?, 'other', 'misc', 'Target Delta S = 0.02\nAdaptive Pass 2: Tetrahedra = 5000, Max Delta S = 0.01', '{}', '[]', 2, 'synth', ?)",
                (aid, _NOW),
            )
            store.conn.execute(
                "INSERT INTO file_assets (file_id, asset_id, ordinal) VALUES (?, ?, 0)",
                (fid, aid),
            )
        store.conn.commit()
        lib_res = analyze_library_convergence(store)
        ids = [r["asset_id"] for r in lib_res["records"]]
        assert ids == ["a1"]
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 4. failure_radar.py
# ---------------------------------------------------------------------------


def test_failure_radar_nan_ports_and_trimmed_fake(tmp_path: Path) -> None:
    syms = _derive_symptoms({"n_ports": float("nan"), "s21_min_db": -10.0})
    assert "excessive_insertion_loss" in syms
    syms_inf = _derive_symptoms({"n_ports": float("inf"), "s21_min_db": -10.0})
    assert "excessive_insertion_loss" in syms_inf

    store = Store.open(tmp_path / "fr.sqlite")
    try:
        store.conn.execute(
            "INSERT INTO design_facets (asset_id, kind, template, feasible, status, fidelity_tier, updated_at) "
            "VALUES ('fake1', 'design_point', 'patch', 0, 'failed', '  FAKE  ', ?)",
            (_NOW,),
        )
        store.conn.commit()
        radar = build_failure_radar(store, allow_fake=False)
        assert radar["n_failures_scanned"] == 0
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 5. rational_fingerprint.py
# ---------------------------------------------------------------------------


def test_rational_fingerprint_hardening(tmp_path: Path) -> None:
    # Touchstone 1.x with unknown port count returns skip_reason="unknown_port_count".
    weird_s1p = tmp_path / "mystery.snp"
    weird_s1p.write_text("# GHZ S RI R 50\n1.0 0.1 0.2 0.3\n", encoding="utf-8")
    fp_unk = extract_rational_from_touchstone(weird_s1p)
    assert fp_unk["has_features"] is False
    assert fp_unk["skip_reason"] == "unknown_port_count"
    assert fp_unk["derived"] is True
    assert fp_unk["not_a_solver_result"] is True
    assert fp_unk["is_health_verdict"] is False

    # _refine_extremum clamps overshoot on strongly non-uniform grid.
    freqs = [0.0, 0.01, 100.0]
    ys = [0.0, 10.0, 9.9]
    f_ref, y_ref = _refine_extremum(freqs, ys, 1, is_max=True)
    assert f_ref == freqs[1]
    assert y_ref == ys[1]

    # Dual-resonance S11 notches do not merge across the saddle point.
    f_grid = [2.0 + i * 0.01 for i in range(201)]  # 2.0 to 4.0 GHz
    s11_db = []
    for f in f_grid:
        # Two sharp notches at 2.8 GHz and 3.2 GHz with a -6 dB saddle between them.
        g1 = -18.0 / (1.0 + ((f - 2.8) / 0.05) ** 2)
        g2 = -18.0 / (1.0 + ((f - 3.2) / 0.05) ** 2)
        s11_db.append(min(0.0, g1 + g2))
    poles = _extract_poles_s11(
        [f * 1e9 for f in f_grid],
        s11_db,
        min_prominence_db=3.0,
        max_poles=4,
    )
    assert len(poles) == 2
    for p in poles:
        assert p["q_loaded"] is not None
        assert p["q_loaded"] > 10.0  # Would drop below ~7 if notches merged.

    # compare_rational_fingerprints guards non-finite dominant_f0_hz & invalid zeros.
    cmp_nan = compare_rational_fingerprints(
        {"fingerprint_summary": {"dominant_f0_hz": float("nan")}},
        {"fingerprint_summary": {"dominant_f0_hz": 2.4e9}},
    )
    assert cmp_nan["similarity"] is None
    assert cmp_nan["skip_reason"] == "missing_dominant_mode"

    cmp_zeros = compare_rational_fingerprints(
        {
            "fingerprint_summary": {"dominant_f0_hz": 2.4e9, "dominant_q": 20.0},
            "zeros": [
                {"f_zero_hz": 3.0e9},
                {"f_zero_hz": float("nan")},
                {"f_zero_hz": float("inf")},
                {"f_zero_hz": -1.0e9},
                {"f_zero_hz": 0.0},
            ],
        },
        {
            "fingerprint_summary": {"dominant_f0_hz": 2.4e9, "dominant_q": 20.0},
            "zeros": [{"f_zero_hz": 3.0e9}],
        },
    )
    assert cmp_zeros["similarity"] == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# 6. datasheet_compare.py
# ---------------------------------------------------------------------------


def test_datasheet_compare_hardening(tmp_path: Path) -> None:
    fr4_re = _compile_part_regex("FR4")
    assert fr4_re.search("FR4") is not None
    assert fr4_re.search("FR4-TG170") is None
    assert fr4_re.search("FR4_TG170") is None

    # Order-independent longest-match anchor tie-breaking.
    p_short = ("FR4", _compile_part_regex("FR4"))
    p_long = ("FR4 TG170", _compile_part_regex("FR4 TG170"))
    line = "FR4 TG170 Dk=4.3"
    assert _nearest_anchor_for_span(line, 10, p_long[1], [p_short, p_long], "FR4 TG170") is True
    assert _nearest_anchor_for_span(line, 10, p_short[1], [p_short, p_long], "FR4") is False
    assert _nearest_anchor_for_span(line, 10, p_long[1], [p_long, p_short], "FR4 TG170") is True
    assert _nearest_anchor_for_span(line, 10, p_short[1], [p_long, p_short], "FR4") is False

    # _asset_fields_belong_to_part rejects shorter name subsumed by longer queried name.
    assert (
        _asset_fields_belong_to_part(
            p_short[1], [p_short, p_long], "FR4", "Laminate", {"substrate": "FR4 TG170"}, ""
        )
        is False
    )
    assert (
        _asset_fields_belong_to_part(
            p_long[1], [p_short, p_long], "FR4 TG170", "Laminate", {"substrate": "FR4 TG170"}, ""
        )
        is True
    )

    # _relative_spread half-scales safely on [-1e308, 1e308].
    spread = _relative_spread([-1e308, 1e308])
    assert math.isfinite(spread)
    assert spread == pytest.approx(2.0)

    # Missing tables return cleanly.
    bare = _BareStore(tmp_path / "bare_ds.sqlite")
    try:
        res = compare_parts(bare, ["RO4350B", "FR4"])  # type: ignore[arg-type]
        assert res["derived"] is True
        assert res["not_a_solver_result"] is True
        assert res["coverage"]["RO4350B"]["matched_assets"] == 0
    finally:
        bare.close()


# ---------------------------------------------------------------------------
# 7. duckdb_bridge.py & 8. knowledge_gap.py
# ---------------------------------------------------------------------------


def test_duckdb_bridge_and_knowledge_gap_hardening(tmp_path: Path) -> None:
    bare = _BareStore(tmp_path / "bare_ddb.sqlite")
    try:
        fa = facet_analytics_summary(bare, use_duckdb=True)  # type: ignore[arg-type]
        assert fa["total_facets"] == 0
        assert fa["derived"] is True
        assert fa["not_a_solver_result"] is True

        kg_agg = duckdb_knowledge_gap_agg(bare, use_duckdb=True)  # type: ignore[arg-type]
        assert kg_agg["rows"] == []
        assert kg_agg["derived"] is True
        assert kg_agg["not_a_solver_result"] is True

        csv_file = tmp_path / "ext.csv"
        csv_file.write_text("template,note\nfilter,ok\n", encoding="utf-8")
        cq = cross_query_external_table(bare, csv_file, use_duckdb=False)  # type: ignore[arg-type]
        assert cq["rows"] == []
        assert cq["derived"] is True
        assert cq["not_a_solver_result"] is True

        kg_bare = analyze_knowledge_gaps(bare, sparse_threshold=0)  # type: ignore[arg-type]
        assert kg_bare["gaps"] == []
        assert kg_bare["sparse_threshold"] == 1
        assert kg_bare["derived"] is True
        assert kg_bare["not_a_solver_result"] is True
    finally:
        bare.close()

    store = Store.open(tmp_path / "kg.sqlite")
    try:
        for i, val in enumerate((-1e308, 0.9e308, 1e308)):
            store.conn.execute(
                "INSERT INTO design_facets (asset_id, kind, template, band, substrate, params_json, updated_at) "
                "VALUES (?, 'design_point', 'patch', '2.4GHz', 'FR4', ?, ?)",
                (f"a{i}", json.dumps({"w_mm": val}), _NOW),
            )
        store.conn.commit()

        assert ddb_matching_templates(store, "---") == []
        assert kg_matching_templates(store, "---") == []

        kg_dash = analyze_knowledge_gaps(store, template="---", sparse_threshold=0)
        assert kg_dash["gaps"] == []
        assert kg_dash["sparse_threshold"] == 1

        kg_ext = analyze_knowledge_gaps(store)
        serialized = json.dumps(kg_ext, allow_nan=False)
        assert serialized
        assert any(g["gap_type"] == "parameter_void" for g in kg_ext["gaps"])
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 9. em_manifold.py
# ---------------------------------------------------------------------------


def test_em_manifold_hardening(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "em.sqlite")
    try:
        store.conn.execute(
            "INSERT INTO design_facets (asset_id, kind, template, er, s11_min_db, fidelity_tier, updated_at) "
            "VALUES ('fake_em', 'design_point', 'patch', 4.4, -20.0, '  fake  ', ?)",
            (_NOW,),
        )
        store.conn.commit()

        res = search_em_manifold(
            store,
            target_features={
                "er": -3.0,
                "q_loaded": 0.0,
                "h_over_lambda_g": -0.01,
                "n_ports": 0,
                "theta_elec_rad": -1.0,
                "fbw_10db_pct": -5.0,
                "gd_ripple_norm": -0.2,
                "s11_min_db": -15.0,
            },
            allow_fake=False,
        )
        assert res["target_vector"] == {"s11_min_db": -15.0}
        assert res["analogs"] == []

        # Extreme f_center * sqrt(er) does not leak Inf/NaN.
        pt = project_em_point({"f_min_ghz": 1e308, "er": 1e308, "h_mm": 1.0})
        assert all(math.isfinite(v) for v in pt.values())
        tup = _project_candidate_tuple(
            1e308, 1.0, 1e308, None, None,
            None, None, None, None, "{}", "{}",
            None, None, None, None, None, None, None,
        )
        assert not any(math.isinf(v) for v in tup)
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 10. muvera.py & 11. multi_head.py
# ---------------------------------------------------------------------------


def test_muvera_no_divide_warning() -> None:
    pytest.importorskip("numpy")
    cfg = MUVERAConfig(d=4, k_sim=1, num_repetitions=1, d_proj=4, seed=7)
    enc = MUVERAEncoder(cfg)
    q_tokens = [[1.0, 0.0, 0.0, 0.0]]
    d_zero = [0.0] * enc.dim
    d_one = enc.encode_doc([[1.0, 0.0, 0.0, 0.0]])
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", RuntimeWarning)
        ranked = fde_rank(q_tokens, [d_zero, d_one], cfg, top_k=2, normalize=True)
    assert not [w for w in caught if issubclass(w.category, RuntimeWarning)]
    assert ranked[0][0] == 1
    assert ranked[1][0] == 0
    assert ranked[1][1] == 0.0


def test_multi_head_hardening() -> None:
    np = pytest.importorskip("numpy")

    class _NoColbert:
        supports_colbert = False

    r1 = muvera_encode_passages(_NoColbert(), ["hello"])
    assert r1["available"] is False
    assert r1["derived"] is True
    assert r1["not_a_solver_result"] is True

    class _MismatchColbert:
        supports_colbert = True

        def encode_multi_head(self, passages: list[str], **_: Any) -> dict[str, Any]:
            return {"colbert": []}

    r2 = muvera_encode_passages(_MismatchColbert(), ["hello"])
    assert r2["available"] is False
    assert r2["derived"] is True
    assert r2["not_a_solver_result"] is True

    class _EmptyColbert:
        supports_colbert = True

        def encode_multi_head(self, passages: list[str], **_: Any) -> dict[str, Any]:
            return {"colbert": [np.zeros((0, 0), dtype=np.float32)]}

    r3 = muvera_encode_passages(_EmptyColbert(), ["hello"])
    assert r3["available"] is False
    assert r3["derived"] is True
    assert r3["not_a_solver_result"] is True

    class _NumpyColbert:
        supports_colbert = True

        def encode_multi_head(self, passages: list[str], **_: Any) -> dict[str, Any]:
            return {"colbert": [np.ones((2, 4), dtype=np.float32) for _ in passages]}

    r_ok = muvera_encode_passages(_NumpyColbert(), ["hello", "world"])
    assert r_ok["available"] is True
    assert r_ok["derived"] is True
    assert r_ok["not_a_solver_result"] is True
    assert len(r_ok["fdes"]) == 2

    # SparseInvertedIndex skips NaN/Inf weights in both add and search.
    idx = SparseInvertedIndex()
    idx.add("d1", {"rf": 1.0, "bad_nan": float("nan"), "bad_inf": float("inf")})
    hits = idx.search({"rf": 1.0, "bad_nan": float("nan"), "bad_inf": float("-inf")})
    assert len(hits) == 1
    assert hits[0][0] == "d1"
    assert math.isfinite(hits[0][1])
    assert hits[0][1] == pytest.approx(1.0)
