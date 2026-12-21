"""Tests for Wave 33B solver_convergence parser and failure_radar integration."""

from __future__ import annotations

import ast
import json
import math
import re
import sys
from pathlib import Path

from design_kb.failure_radar import build_failure_radar
from design_kb.solver_convergence import (
    analyze_library_convergence,
    parse_hfss_adaptive_passes,
    parse_openems_energy_decay,
    parse_solver_convergence,
)
from design_kb.store import Store

_NOW = "2026-12-21T00:00:00+00:00"
_STDLIB_NAMES = set(sys.stdlib_module_names)
_SRC_DIR = Path(__file__).resolve().parents[1] / "src" / "design_kb"


def _assert_honesty(payload: dict[str, object]) -> None:
    assert payload["is_health_verdict"] is False
    assert payload["derived"] is True
    assert payload["not_a_solver_result"] is True


def _add_asset(
    store: Store,
    *,
    file_id: str,
    rel_path: str,
    ext: str,
    asset_id: str,
    kind: str,
    title: str,
    text: str = "",
    fields: dict[str, object] | None = None,
) -> None:
    store.conn.execute(
        "INSERT OR IGNORE INTO roots (id, name, path, added_at) VALUES (?, ?, ?, ?)",
        ("root_1", "synth", "/synth", _NOW),
    )
    store.conn.execute(
        "INSERT OR IGNORE INTO files "
        "(file_id, root_id, rel_path, name, ext, size, mtime_ns, status, scanned_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (file_id, "root_1", rel_path, Path(rel_path).name, ext, len(text), 1, "ok", _NOW),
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


def _add_facet(
    store: Store,
    *,
    asset_id: str,
    template: str = "siw_bpf",
    feasible: int = 0,
    status: str = "FAIL",
) -> None:
    store.conn.execute(
        "INSERT INTO design_facets ("
        "asset_id, kind, template, run_id, band, substrate, er, h_mm, "
        "f_min_ghz, f_max_ghz, s11_max_db, s11_min_db, s21_min_db, s21_max_db, "
        "feasible, solver, fidelity_tier, status, contract_verified, n_ports, "
        "params_json, dimensionless_json, updated_at"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            asset_id,
            "design_point",
            template,
            "",
            "",
            "",
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            feasible,
            "hfss",
            "hfss",
            status,
            1,
            2,
            "{}",
            "{}",
            _NOW,
        ),
    )


def test_pure_stdlib_and_clean_source() -> None:
    drive_re = re.compile(r"\b[A-Za-z]:\\")
    email_re = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
    src = (_SRC_DIR / "solver_convergence.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] in _STDLIB_NAMES
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            assert (node.module or "").split(".")[0] in _STDLIB_NAMES
    assert "\\\\" not in src
    assert not drive_re.search(src)
    assert not email_re.search(src)


def test_hfss_converged_conv_table() -> None:
    text = """
    +------------------------------------------------------------------+
    |                    Adaptive Passes Converged                     |
    +------------------------------------------------------------------+
    Target Delta S = 0.02
    | Pass |   Tetrahedra | Total Time |  Max Mag. Delta S |
    |    1 |        4,210 |   00:00:12 |               N/A |
    |    2 |        5,480 |   00:00:15 |           0.08420 |
    |    3 |        7,120 |   00:00:19 |           0.04150 |
    |    4 |        9,240 |   00:00:25 |           0.02510 |
    |    5 |       11,880 |   00:00:34 |           0.01480 |
    Adaptive solution converged
    """
    res = parse_hfss_adaptive_passes(text)
    _assert_honesty(res)
    assert res["has_convergence_data"] is True
    assert len(res["passes"]) == 5
    assert [p["pass"] for p in res["passes"]] == [1, 2, 3, 4, 5]
    assert res["passes"][0] == {"pass": 1, "tetrahedra": 4210, "max_delta_s": None}
    assert res["passes"][4] == {"pass": 5, "tetrahedra": 11880, "max_delta_s": 0.0148}
    assert res["target_delta_s"] == 0.02
    assert res["final_delta_s"] == 0.0148
    assert res["final_tetrahedra"] == 11880
    assert res["converged"] is True
    assert res["stalled"] is False
    assert math.isclose(res["mesh_growth_ratio"], 11880 / 4210, rel_tol=1e-3)
    assert res["flags"] == []


def test_hfss_non_converged_stalled_and_max_passes() -> None:
    text = """
    Maximum Delta S = 0.01
    Pass   # Tet    Max Mag. Delta S   Min Mag. Delta S   Solved
    1      5,000    0.1800             0.0021             Yes
    2      9,500    0.0950             0.0018             Yes
    3      15,000   0.0620             0.0015             Yes
    4      22,000   0.0605             0.0014             Yes
    5      31,000   0.0612             0.0015             Yes
    Maximum number of passes reached. Did not converge.
    Normal completion of simulation on server.
    """
    res = parse_hfss_adaptive_passes(text)
    _assert_honesty(res)
    assert res["has_convergence_data"] is True
    assert res["target_delta_s"] == 0.01
    assert res["final_delta_s"] == 0.0612
    assert res["final_tetrahedra"] == 31000
    assert res["converged"] is False
    assert res["stalled"] is True
    assert math.isclose(res["mesh_growth_ratio"], 31000 / 5000, rel_tol=1e-3)
    assert "mesh_non_convergence" in res["flags"]
    assert "delta_s_stalled" in res["flags"]
    assert "max_passes_reached" in res["flags"]
    assert "high_mesh_growth" in res["flags"]


def test_hfss_summary_lines_and_unknown_convergence() -> None:
    text = """
    Adaptive Pass 1: Tetrahedra = 3200, Max Delta S = 0.145
    Adaptive Pass 2: Tetrahedra = 4500, Max Delta S = 0.052
    """
    res = parse_hfss_adaptive_passes(text)
    _assert_honesty(res)
    assert res["has_convergence_data"] is True
    assert res["target_delta_s"] is None
    assert res["converged"] is None
    assert res["final_delta_s"] == 0.052
    assert res["final_tetrahedra"] == 4500
    assert res["flags"] == []

    # Standalone Max Delta S line without target -> still honest converged=None
    solo = parse_hfss_adaptive_passes("Summary: Max Delta S = 0.0085")
    _assert_honesty(solo)
    assert solo["has_convergence_data"] is True
    assert solo["final_delta_s"] == 0.0085
    assert solo["passes"] == []
    assert solo["converged"] is None

    # Target present without explicit cue -> infer from final vs target
    inferred = parse_hfss_adaptive_passes(
        "Converged Criteria: 0.02\nAdaptive Pass 4 ... Max Mag. Delta S = 0.0182"
    )
    assert inferred["converged"] is True
    assert inferred["final_delta_s"] == 0.0182
    assert inferred["target_delta_s"] == 0.02


def test_openems_converged_energy_decay() -> None:
    text = """
    openEMS FDTD run
    End criteria: 1e-5
    [@      2s] Timestep:   2000 || Speed:  12.5 MC/s (4.100e-03 s/TS) || Energy: ~1.00e-02 (-20.0 dB)
    [@      4s] Timestep:   4000 || Speed:  12.8 MC/s (4.000e-03 s/TS) || Energy: ~1.23e-04 (-39.1 dB)
    [@      6s] Timestep:   6000 || Speed:  12.7 MC/s (4.020e-03 s/TS) || Energy: ~6.31e-06 (-52.0 dB)
    Energy decay criterion reached.
    """
    res = parse_openems_energy_decay(text)
    _assert_honesty(res)
    assert res["has_convergence_data"] is True
    assert len(res["samples"]) == 3
    assert math.isclose(res["end_criteria_db"], -50.0, rel_tol=1e-4)
    assert res["min_energy_db"] == -52.0
    assert res["final_energy_db"] == -52.0
    assert math.isclose(res["decay_rate_db_per_1k_steps"], -8.0, rel_tol=1e-4)
    assert res["converged"] is True
    assert res["energy_trapped"] is False
    assert res["diverged"] is False
    assert res["flags"] == []


def test_openems_energy_trapped_cavity() -> None:
    text = """
    openEMS FDTD run
    End criteria: -50 dB
    Time for 2000 iterations with 150000 cells : 3.21 sec | timestep: 2000 | speed: 93.5 MC/s | Energy: 4.00e-02 (-14.0 dB)
    Time for 6000 iterations with 150000 cells : 9.40 sec | timestep: 6000 | speed: 95.1 MC/s | Energy: 3.80e-02 (-14.2 dB)
    Time for 10000 iterations with 150000 cells : 15.60 sec | timestep: 10000 | speed: 94.8 MC/s | Energy: 3.98e-02 (-14.0 dB)
    Max. number of timesteps was reached!
    """
    res = parse_openems_energy_decay(text)
    _assert_honesty(res)
    assert res["has_convergence_data"] is True
    assert res["end_criteria_db"] == -50.0
    assert res["final_energy_db"] == -14.0
    assert res["converged"] is False
    assert res["energy_trapped"] is True
    assert res["diverged"] is False
    assert "fdtd_energy_trapped" in res["flags"]
    assert "fdtd_max_timesteps_reached" in res["flags"]


def test_openems_diverged_nan_log_is_json_safe() -> None:
    text = """
    openEMS FDTD run
    [@ 1s] Timestep: 500 || Speed: 10.0 MC/s || Energy: 1.00e-01 (-10.0 dB)
    [@ 2s] Timestep: 1000 || Speed: 10.0 MC/s || Energy: NaN (NaN dB)
    Simulation became unstable!
    """
    res = parse_openems_energy_decay(text)
    _assert_honesty(res)
    assert res["has_convergence_data"] is True
    assert res["diverged"] is True
    assert res["converged"] is False
    assert res["energy_trapped"] is False
    assert "fdtd_diverged" in res["flags"]
    # Ensure strict JSON safety (no raw NaN/Inf floats).
    serialized = json.dumps(res, allow_nan=False)
    assert serialized


def test_auto_detection_and_irrelevant_text() -> None:
    empty = parse_solver_convergence("")
    _assert_honesty(empty)
    assert empty["solver_detected"] == "unknown"
    assert empty["has_convergence_data"] is False
    assert empty["converged"] is None
    assert empty["flags"] == []

    unrelated = parse_solver_convergence(
        "Meeting notes: review antenna gain, substrate info, and fabrication tolerances."
    )
    _assert_honesty(unrelated)
    assert unrelated["solver_detected"] == "unknown"
    assert unrelated["has_convergence_data"] is False
    assert unrelated["converged"] is None

    hfss_only = parse_solver_convergence(
        "Target Delta S = 0.02\nAdaptive Pass 3: Tetrahedra = 8000, Max Delta S = 0.015"
    )
    assert hfss_only["solver_detected"] == "hfss"
    assert hfss_only["has_convergence_data"] is True
    assert hfss_only["converged"] is True

    openems_only = parse_solver_convergence("Energy = -52.3 dB\nEnd criteria: -50 dB")
    assert openems_only["solver_detected"] == "openems"
    assert openems_only["has_convergence_data"] is True
    assert openems_only["converged"] is True

    both = parse_solver_convergence(
        "Target Delta S = 0.02\nAdaptive Pass 3: Tetrahedra = 8000, Max Delta S = 0.015\n"
        "End criteria: -50 dB\n[@ 4s] Timestep: 4000 || Energy: -14.0 dB\n"
        "Max. number of timesteps was reached!"
    )
    assert both["solver_detected"] == "both"
    assert both["converged"] is False
    assert "fdtd_energy_trapped" in both["flags"]


def test_analyze_library_convergence_with_citations(tmp_path: Path) -> None:
    empty_store = Store.open(tmp_path / "empty_conv.sqlite")
    try:
        empty = analyze_library_convergence(empty_store)
        _assert_honesty(empty)
        assert empty["total_parsed"] == 0
        assert empty["records"] == []
    finally:
        empty_store.close()

    store = Store.open(tmp_path / "conv.sqlite")
    try:
        _add_asset(
            store,
            file_id="f_h_ok",
            rel_path="runs/hfss_ok.conv",
            ext=".conv",
            asset_id="a_h_ok",
            kind="log",
            title="HFSS converged pass log",
            text=(
                "Target Delta S = 0.02\n"
                "| Pass | Tetrahedra | Max Mag. Delta S |\n"
                "| 1 | 4000 | 0.11 |\n"
                "| 2 | 5600 | 0.017 |\n"
                "Adaptive solution converged\n"
            ),
        )
        _add_asset(
            store,
            file_id="f_h_fail",
            rel_path="runs/hfss_fail.log",
            ext=".log",
            asset_id="a_h_fail",
            kind="log",
            title="HFSS stalled adaptive passes",
            text=(
                "Target Delta S = 0.01\n"
                "| Pass | Tetrahedra | Max Mag. Delta S |\n"
                "| 1 | 5000 | 0.08 |\n"
                "| 2 | 8000 | 0.075 |\n"
                "| 3 | 12000 | 0.076 |\n"
                "Maximum number of passes reached. Did not converge.\n"
            ),
        )
        _add_asset(
            store,
            file_id="f_o_trap",
            rel_path="runs/openems_cavity.log",
            ext=".log",
            asset_id="a_o_trap",
            kind="document",
            title="openEMS cavity run",
            text=(
                "End criteria: -50 dB\n"
                "[@ 2s] Timestep: 2000 || Energy: -13.5 dB\n"
                "[@ 6s] Timestep: 6000 || Energy: -13.2 dB\n"
                "Max. number of timesteps was reached!\n"
            ),
        )
        _add_asset(
            store,
            file_id="f_o_div",
            rel_path="runs/openems_bad.log",
            ext=".log",
            asset_id="a_o_div",
            kind="report",
            title="openEMS diverged run",
            text="[@ 1s] Timestep: 500 || Energy: NaN (NaN dB)\nUnstable FDTD run\n",
        )
        _add_asset(
            store,
            file_id="f_note",
            rel_path="notes/readme.txt",
            ext=".txt",
            asset_id="a_note",
            kind="document",
            title="General design note",
            text="Substrate RO4350B has er=3.48 and loss tangent 0.0037.",
        )
        store.conn.commit()

        summary = analyze_library_convergence(store, limit=50)
        _assert_honesty(summary)
        assert summary["total_parsed"] == 4
        assert summary["converged_count"] == 1
        assert summary["non_converged_count"] == 3
        assert summary["energy_trapped_count"] == 1
        assert summary["diverged_count"] == 1
        assert summary["flag_counts"]["mesh_non_convergence"] == 1
        assert summary["flag_counts"]["fdtd_energy_trapped"] == 1
        assert summary["flag_counts"]["fdtd_diverged"] == 1

        by_id = {r["asset_id"]: r for r in summary["records"]}
        assert "a_note" not in by_id
        assert by_id["a_h_ok"]["rel_path"] == "runs/hfss_ok.conv"
        assert by_id["a_h_ok"]["final_delta_s"] == 0.017
        assert by_id["a_h_ok"]["converged"] is True
        assert by_id["a_o_trap"]["rel_path"] == "runs/openems_cavity.log"
        assert by_id["a_o_trap"]["final_energy_db"] == -13.2
        _assert_honesty(by_id["a_o_trap"])
    finally:
        store.close()


def test_failure_radar_recognizes_convergence_archetypes(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "radar_conv.sqlite")
    try:
        _add_asset(
            store,
            file_id="f_mesh_nc",
            rel_path="runs/mesh_nc.json",
            ext=".json",
            asset_id="dp_mesh_nc",
            kind="design_point",
            title="Mesh non-convergence case",
            fields={"failure_reason": "mesh_non_convergence: adaptive passes stalled with Delta S = 0.06"},
        )
        _add_facet(store, asset_id="dp_mesh_nc", template="siw_bpf")

        _add_asset(
            store,
            file_id="f_trapped",
            rel_path="runs/trapped.json",
            ext=".json",
            asset_id="dp_trapped",
            kind="design_point",
            title="openEMS trapped case",
            text="openEMS log: Max. number of timesteps was reached with residual energy -14 dB (fdtd_energy_trapped).",
        )
        _add_facet(store, asset_id="dp_trapped", template="cavity_filter")
        store.conn.commit()

        radar = build_failure_radar(store)
        sigs = [arch["symptom_signature"] for arch in radar["archetypes"]]
        labels = [arch["label"] for arch in radar["archetypes"]]
        assert any("mesh_non_convergence" in s for s in sigs)
        assert any("fdtd_energy_trapped" in s for s in sigs)
        assert any("Mesh Non-Convergence" in lbl for lbl in labels)
        assert any("FDTD Energy Trapped" in lbl for lbl in labels)
    finally:
        store.close()
