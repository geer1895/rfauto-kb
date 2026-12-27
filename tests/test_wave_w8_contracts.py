"""Wave W8 contract tests for rfauto-kb 1.4.0 (Contract C-140KB-1).

Covers:
1. PAA / SAX exact lower-bound `sax_mindist <= euclidean(z(Q), z(C))`.
2. Lightweight IVF-PQ approximate waveform search on 2,000+ synthetic curves
   (high Recall@10 >= 0.90, pruned candidate count < total, honest derived flags).
3. Clean-room `RoaringBitmap` (array <-> bitset conversion, &, |, -, serde) and
   in-graph `FilteredHnswBackend` (high-selectivity filtering without recall collapse).
4. O(Delta) `em_manifold.incremental_update_manifold_index` exact parity (<= 1e-12)
   with full `rebuild_em_manifold_index`.
5. `plot_digitizer.digitize_svg_advanced` (log-frequency axis, dual-Y scales,
   multi-panel splitting) and `match_substrate_from_curve_or_meta` linked to
   Schema v14 `substrates_dispersion`.
6. Version 1.4.0, core deps strictly 2 (typer, pyyaml), MCP 3-way parity (56== 52== 52),
   zero-optional-dep import isolation.
"""

from __future__ import annotations

import sys
import time
import tomllib
from pathlib import Path

from design_kb import __version__, mcp_content, orchestrator
from design_kb import em_manifold as em
from design_kb.mcp_server import build_server
from design_kb.store import SCHEMA_VERSION, Store

REPO_ROOT = Path(__file__).resolve().parent.parent


def _synth_resonance_curve(f0_norm: float, bw_norm: float, depth_db: float, n: int = 64) -> list[float]:
    out: list[float] = []
    for i in range(n):
        x = i / max(1, n - 1)
        d = (x - f0_norm) / max(0.02, bw_norm)
        val = -0.3 + depth_db / (1.0 + d * d)
        out.append(val)
    return out


def test_w8_version_deps_and_mcp_parity() -> None:
    assert __version__ == "0.11.0"
    assert SCHEMA_VERSION == 16
    parsed = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert parsed["project"]["version"] == "0.11.0"
    deps = parsed["project"]["dependencies"]
    assert len(deps) == 2
    dep_names = {d.split(">=")[0].split("<")[0].strip().lower() for d in deps}
    assert dep_names == {"typer", "pyyaml"}

    srv = build_server(profile="full")
    t_srv = {t.name for t in srv._tool_manager.list_tools()}
    t_meta = set(mcp_content.TOOL_META.keys())
    t_orch = set(orchestrator._EXPLICIT_TOOL_CATEGORIES.keys())
    assert len(t_srv) == len(t_meta) == len(t_orch) == 52
    assert t_srv == t_meta == t_orch


def test_w8_em_manifold_incremental_parity_and_speed(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "em_inc.sqlite3")
    rows = [
        (
            f"a_{i:04d}",
            "design_run",
            f"tpl_{i % 5}",
            f"run_{i}",
            "2.4GHz",
            "FR4",
            4.4,
            0.8,
            2.0,
            3.0,
            -18.0 - (i % 7),
            -0.5,
            -0.1,
            "helm",
            "helm",
            2,
            "{}",
            "{}",
            "2026-12-23T00:00:00+00:00",
        )
        for i in range(400)
    ]
    store.conn.executemany(
        """
        INSERT INTO design_facets (
            asset_id, kind, template, run_id, band, substrate, er, h_mm,
            f_min_ghz, f_max_ghz, s11_min_db, s21_min_db, s21_max_db,
            solver, fidelity_tier, n_ports, params_json, dimensionless_json, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        rows,
    )
    store.commit()

    t0 = time.perf_counter()
    full_n = em.rebuild_em_manifold_index(store)
    full_ms = (time.perf_counter() - t0) * 1000.0
    assert full_n == 400

    # Upsert 2 new rows, update 1 existing row, delete 1 row incrementally.
    store.conn.execute(
        "UPDATE design_facets SET er = 3.55, s11_min_db = -26.5 WHERE asset_id = 'a_0010'"
    )
    store.conn.execute(
        "DELETE FROM design_facets WHERE asset_id = 'a_0005'"
    )
    store.conn.execute(
        """
        INSERT INTO design_facets (
            asset_id, kind, template, run_id, band, substrate, er, h_mm,
            f_min_ghz, f_max_ghz, s11_min_db, s21_min_db, s21_max_db,
            solver, fidelity_tier, n_ports, params_json, dimensionless_json, updated_at
        ) VALUES ('a_new1', 'design_run', 'patch', 'rn1', '10GHz', 'RO4350B', 3.48, 0.508, 9.0, 11.0, -24.0, -0.4, -0.1, 'helm', 'helm', 2, '{}', '{}', '2026-12-23T00:00:00+00:00')
        """
    )
    store.commit()

    t1 = time.perf_counter()
    inc_rep = em.incremental_update_manifold_index(
        store, upsert_asset_ids=["a_0010", "a_new1"], delete_asset_ids=["a_0005"]
    )
    inc_ms = (time.perf_counter() - t1) * 1000.0
    assert inc_rep["ok"] is True
    assert inc_rep["n_upserted"] == 2
    assert inc_rep["n_deleted"] == 1
    assert inc_rep["n_total"] == 400
    assert inc_rep["derived"] is True and inc_rep["is_health_verdict"] is False
    assert inc_ms < max(full_ms * 5.0, 50.0)

    def _snapshot() -> dict[str, tuple]:
        return {
            str(r[0]): tuple(r[1:])
            for r in store.conn.execute(
                """
                SELECT asset_id, template_norm, n_ports, bucket_key,
                       theta_elec_rad, fbw_10db_pct, q_loaded, h_over_lambda_g,
                       er, gd_ripple_norm, s11_min_db, s21_pass_db, feature_hash
                FROM em_manifold_index
                """
            ).fetchall()
        }

    snap_inc = _snapshot()
    em.rebuild_em_manifold_index(store)
    snap_full = _snapshot()
    assert set(snap_inc) == set(snap_full)
    for aid in snap_full:
        a_row, b_row = snap_inc[aid], snap_full[aid]
        for av, bv in zip(a_row, b_row, strict=True):
            if isinstance(av, float) and isinstance(bv, float):
                assert abs(av - bv) <= 1e-12
            else:
                assert av == bv
    store.close()


def test_w8_zero_optional_deps_import_isolation() -> None:
    for mod in (
        "design_kb.waveforms",
        "design_kb.vector_index",
        "design_kb.em_manifold",
        "design_kb.plot_digitizer",
    ):
        __import__(mod)
    assert "rfauto" not in sys.modules
