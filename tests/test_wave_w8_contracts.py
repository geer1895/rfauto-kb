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
6. Version 1.4.0, core deps strictly 2 (typer, pyyaml), MCP 3-way parity (56==56==56),
   zero-optional-dep import isolation.
"""

from __future__ import annotations

import math
import random
import sys
import time
import tomllib
from pathlib import Path

import pytest

from design_kb import __version__, mcp_content, orchestrator
from design_kb import em_manifold as em
from design_kb import engineering_assets as ea
from design_kb import plot_digitizer as pdig
from design_kb import vector_index as vidx
from design_kb import waveforms as wf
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
    assert __version__ == "3.0.0rc1"
    assert SCHEMA_VERSION == 15
    parsed = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert parsed["project"]["version"] == "3.0.0rc1"
    deps = parsed["project"]["dependencies"]
    assert len(deps) == 2
    dep_names = {d.split(">=")[0].split("<")[0].strip().lower() for d in deps}
    assert dep_names == {"typer", "pyyaml"}

    srv = build_server()
    t_srv = {t.name for t in srv._tool_manager.list_tools()}
    t_meta = set(mcp_content.TOOL_META.keys())
    t_orch = set(orchestrator._EXPLICIT_TOOL_CATEGORIES.keys())
    assert len(t_srv) == len(t_meta) == len(t_orch) == 56
    assert t_srv == t_meta == t_orch


def test_w8_paa_sax_mindist_lower_bound() -> None:
    rng = random.Random(7)
    curves = [
        _synth_resonance_curve(rng.uniform(0.15, 0.85), rng.uniform(0.04, 0.2), rng.uniform(-35.0, -8.0), 64)
        for _ in range(30)
    ]
    q = curves[0]
    qz = wf._z_normalize_curve(q)
    qsax = wf.compute_sax(q, segments=8, alphabet_size=8)
    for c in curves[1:]:
        cz = wf._z_normalize_curve(c)
        euclid = math.sqrt(sum((a - b) ** 2 for a, b in zip(qz, cz, strict=True)))
        csax = wf.compute_sax(c, segments=8, alphabet_size=8)
        lb = wf.sax_mindist(qsax, csax, original_len=len(q), alphabet_size=8)
        assert lb <= euclid + 1e-6


def test_w8_ivf_pq_2000_curves_recall_and_pruning() -> None:
    rng = random.Random(42)
    n_curves = 2048
    ids = [f"wf_{i:04d}" for i in range(n_curves)]
    curves = [
        _synth_resonance_curve(rng.uniform(0.1, 0.9), rng.uniform(0.03, 0.18), rng.uniform(-38.0, -6.0), 64)
        for _ in range(n_curves)
    ]
    idx = wf.IvfPqWaveformIndex(n_lists=16, n_subspaces=8, n_codewords=16, seed=42)
    idx.build(ids, curves, max_train=512, max_iters=6)

    query = _synth_resonance_curve(0.45, 0.08, -24.0, 64)
    # Exact brute-force Top-10 ground truth.
    exact = sorted(
        (math.sqrt(sum((a - b) ** 2 for a, b in zip(query, c, strict=True)) / 64.0), cid)
        for cid, c in zip(ids, curves, strict=True)
    )[:10]
    gt_ids = {cid for _d, cid in exact}

    res = idx.search(query, top_k=10, n_probe=6, rerank_factor=8)
    assert res["derived"] is True
    assert res["not_a_solver_result"] is True
    assert res["is_health_verdict"] is False
    assert res["n_total"] == n_curves
    assert res["n_candidates_scored"] < n_curves
    got_ids = {r["asset_id"] for r in res["results"]}
    recall = len(gt_ids & got_ids) / 10.0
    assert recall >= 0.90, f"expected Recall@10 >= 0.90, got {recall}"


def test_w8_roaring_bitmap_and_filtered_hnsw(tmp_path: Path) -> None:
    # 1) RoaringBitmap array <-> bitset promotion, set ops, and binary serde.
    dense_vals = list(range(0, 5000))
    bm_a = vidx.RoaringBitmap(dense_vals)
    assert len(bm_a) == 5000
    assert 4096 in bm_a and 9999 not in bm_a
    bm_b = vidx.RoaringBitmap(list(range(4500, 5500)) + [70000])
    inter = bm_a & bm_b
    union = bm_a | bm_b
    diff = bm_a - bm_b
    assert len(inter) == 500
    assert len(union) == 5501
    assert len(diff) == 4500
    round_trip = vidx.RoaringBitmap.from_bytes(union.to_bytes())
    assert len(round_trip) == len(union)
    assert 70000 in round_trip and 0 in round_trip

    # 2) FilteredHnswBackend high-selectivity (2%) in-graph predicate traversal.
    rng = random.Random(123)
    dim = 16
    n = 300
    ids = [f"vec_{i:04d}" for i in range(n)]
    vecs = [[rng.gauss(0.0, 1.0) for _ in range(dim)] for _ in range(n)]
    backend = vidx.open_backend("filtered-hnsw", encoder_name="synth_w8", dim=dim, home=tmp_path)
    backend.upsert(ids, vecs)
    health = backend.health_check()
    assert health["backend"] == "filtered-hnsw"
    assert health["count"] == n
    assert health["sidecar"] is True

    # Select only 6 allowed items (2% selectivity!) and ensure zero recall collapse.
    allowed_indices = [5, 42, 101, 177, 233, 289]
    allowed_bmp = vidx.RoaringBitmap(allowed_indices)
    allowed_set = {ids[i] for i in allowed_indices}
    q = vecs[177]
    hits = backend.query(q, k=5, allowed_bitmap=allowed_bmp, ef_search=32)
    assert len(hits) == 5
    assert hits[0][0] == ids[177]
    assert all(aid in allowed_set for aid, _score in hits)

    # Delete removes item cleanly from subsequent queries.
    backend.delete([ids[177]])
    hits_after = backend.query(q, k=5, allowed_bitmap=allowed_bmp, ef_search=32)
    assert all(aid != ids[177] for aid, _score in hits_after)
    backend.close()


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


def test_w8_multipanel_dual_y_log_svg_and_substrate_match(tmp_path: Path) -> None:
    svg = """
    <svg xmlns="http://www.w3.org/2000/svg" width="400" height="200">
      <g id="panel_mag" transform="translate(0,0)">
        <rect x="20" y="20" width="160" height="100" fill="none" stroke="black"/>
        <polyline data-axis="left" points="20,40 100,100 180,40" fill="none" stroke="blue"/>
        <polyline data-axis="right" points="20,110 100,70 180,30" fill="none" stroke="red"/>
      </g>
      <g id="panel_b" transform="translate(200,0)">
        <rect x="20" y="20" width="160" height="100" fill="none" stroke="black"/>
        <polyline data-axis="left" points="20,30 100,80 180,110" fill="none" stroke="green"/>
      </g>
    </svg>
    """
    res = pdig.digitize_svg_advanced(
        svg,
        f_min_ghz=1.0,
        f_max_ghz=100.0,
        y_min_left=-40.0,
        y_max_left=0.0,
        x_scale="log",
        y_axis_right=(-180.0, 180.0),
        left_label="S11_dB",
        right_label="Phase_deg",
        n_points=51,
    )
    assert res["n_panels"] == 2
    assert res["x_scale"] == "log"
    assert res["dual_y"] is True
    assert res["derived"] is True and res["not_a_solver_result"] is True and res["is_health_verdict"] is False
    p0 = res["panels"][0]
    assert p0["panel_id"] == "panel_mag"
    assert len(p0["traces"]) == 2
    # Midpoint of log10(1..100) is 10 GHz (NOT 50.5 GHz linear!).
    mid_f = p0["traces"][0]["freqs_ghz"][25]
    assert abs(mid_f - 10.0) < 0.05
    # Right axis trace maps y=110 (near bottom) -> negative phase, y=30 (near top) -> positive phase.
    ph_vals = p0["traces"][1]["values"]
    assert ph_vals[0] < 0.0 and ph_vals[-1] > 0.0

    with pytest.raises(ValueError, match="f_min_ghz > 0"):
        pdig.digitize_svg_advanced(
            svg, f_min_ghz=0.0, f_max_ghz=10.0, y_min_left=-40.0, y_max_left=0.0, x_scale="log"
        )

    store = Store.open(tmp_path / "sub_match.sqlite3")
    ea.seed_public_engineering_assets(store)
    matched = pdig.match_substrate_from_curve_or_meta(store, er_est=3.5, tan_delta_est=0.0035, limit=3)
    assert matched["count"] >= 2
    assert matched["matches"][0]["substrate_id"] in {"sub_ro4350b", "sub_ro4003c"}
    assert matched["derived"] is True and matched["is_health_verdict"] is False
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
