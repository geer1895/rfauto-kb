"""Tests for Wave 31A real DuckDB bridge, auto-routing, cross-query, and benchmarks."""

from __future__ import annotations

import math
from pathlib import Path
from unittest.mock import patch

import pytest

from design_kb.contracts import AssetDraft
from design_kb.duckdb_bridge import (
    benchmark_duckdb_vs_sqlite,
    cross_query_external_table,
    duckdb_available,
    duckdb_knowledge_gap_agg,
    facet_analytics_summary,
)
from design_kb.knowledge_gap import analyze_knowledge_gaps
from design_kb.store import Store


def _seed_analytics_store(db_path: Path) -> Store:
    store = Store.open(db_path)
    rows = [
        ("a1", "design_run", "patch_antenna", "r1", "2.4-2.5", "ro4350b", 1, -18.5, -1.0, "hfss", "hfss"),
        ("a2", "design_run", "patch_antenna", "r1", "2.4-2.5", "ro4350b", 1, -12.0, -2.0, "hfss", "hfss"),
        ("a3", "design_run", "patch_antenna", "r2", "2.4-2.5", "fr4", 0, -6.0, -5.0, "openems", "openems"),
        ("a4", "design_run", "patch_antenna", "r2", "2.4-2.5", "fr4", 1, -15.0, -1.8, "hfss", "fake"),
        ("a5", "design_run", "hairpin_filter", "r3", "5.1-5.9", "ro4350b", 1, -20.0, -1.5, "vna", "measured"),
        ("a6", "design_run", "hairpin_filter", "r3", "5.1-5.9", "ro4350b", None, -15.0, None, "fdtd", ""),
        ("a7", "design_run", "hairpin_filter", "r4", "5.1-5.9", "fr4", 1, -22.0, -1.2, "cst", "cst"),
        ("a8", "design_run", "wilkinson_divider", "r5", "2.4-2.5", "fr4", 0, -9.0, -4.0, "openems", "openems"),
    ]
    for aid, kind, tpl, run_id, band, sub, feas, s11, s21, solver, tier in rows:
        store.conn.execute(
            "INSERT INTO design_facets "
            "(asset_id, kind, template, run_id, band, substrate, feasible, "
            " s11_min_db, s21_min_db, solver, fidelity_tier, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '2026-01-01T00:00:00Z')",
            (aid, kind, tpl, run_id, band, sub, feas, s11, s21, solver, tier),
        )
    store.conn.commit()
    return store


def _seed_gap_store(db_path: Path) -> Store:
    drafts: list[AssetDraft] = []
    for i, w in enumerate((1.0, 1.1, 2.0)):
        drafts.append(
            AssetDraft(
                kind="eval_point",
                title=f"wilkinson open {i}",
                locator=f"wo{i}",
                text=f"wilkinson openems {i}",
                fields={
                    "template_family": "wilkinson_power_divider",
                    "run_id": "r_open",
                    "band": "2.4-2.5",
                    "substrate": "fr4",
                    "solver": "openems",
                    "fidelity_tier": "openems",
                    "verdict": "PASS",
                    "metrics": {"s11_db_max_in_band": -14.0, "s21_db_min_in_band": -3.5},
                    "params": {"w_mm": w},
                },
            )
        )
    for i in range(3):
        drafts.append(
            AssetDraft(
                kind="eval_point",
                title=f"wilkinson fake {i}",
                locator=f"wf{i}",
                text=f"wilkinson fake {i}",
                fields={
                    "template_family": "wilkinson_power_divider",
                    "run_id": "r_fake",
                    "band": "2.4-2.5",
                    "substrate": "fr4",
                    "solver": "hfss",
                    "fidelity_tier": "fake",
                    "verdict": "PASS",
                    "metrics": {"s11_db_max_in_band": -20.0},
                    "params": {"w_mm": 1.4 + 0.1 * i},
                },
            )
        )
    for i in range(4):
        drafts.append(
            AssetDraft(
                kind="eval_point",
                title=f"wilkinson hfss {i}",
                locator=f"wh{i}",
                text=f"wilkinson hfss {i}",
                fields={
                    "template_family": "wilkinson_power_divider",
                    "run_id": "r_hfss",
                    "band": "5.1-5.9",
                    "substrate": "ro4350b",
                    "solver": "hfss",
                    "fidelity_tier": "hfss",
                    "verdict": "PASS" if i < 3 else "FAIL",
                    "metrics": {"s11_db_max_in_band": -18.0},
                    "params": {"l_mm": 10.0 + 0.2 * i},
                },
            )
        )
    drafts.append(
        AssetDraft(
            kind="eval_point",
            title="wilkinson measured",
            locator="wm0",
            text="wilkinson measured",
            fields={
                "template_family": "wilkinson_power_divider",
                "run_id": "r_meas",
                "band": "5.1-5.9",
                "substrate": "ro4350b",
                "solver": "vna",
                "fidelity_tier": "measured",
                "verdict": "PASS",
                "metrics": {"s11_db_max_in_band": -19.0},
                "params": {"l_mm": 10.5},
            },
        )
    )
    drafts.append(
        AssetDraft(
            kind="eval_point",
            title="patch other",
            locator="po0",
            text="patch antenna",
            fields={
                "template_family": "patch_antenna",
                "run_id": "r_patch",
                "band": "2.4-2.5",
                "substrate": "fr4",
                "solver": "hfss",
                "fidelity_tier": "hfss",
                "verdict": "PASS",
                "metrics": {"s11_db_max_in_band": -16.0},
                "params": {"w_mm": 30.0},
            },
        )
    )
    store = Store.open(db_path)
    store.replace_assets("f1", drafts, content_sha256="gap31", connector_id="test", connector_version="1")
    store.commit()
    return store


def test_facet_analytics_auto_route_threshold(tmp_path: Path) -> None:
    store = _seed_analytics_store(tmp_path / "route.sqlite3")
    try:
        below = facet_analytics_summary(
            store, use_duckdb=True, min_rows_for_duckdb=100, auto_route=True
        )
        assert below["backend"] == "sqlite_fallback"
        assert below["total_facets"] == 8
        assert below["derived"] is True
        assert below["not_a_solver_result"] is True

        if not duckdb_available():
            assert below["fallback_reason"] == "duckdb not installed"
            pytest.skip("duckdb not installed")

        assert below["fallback_reason"] == "below_duckdb_threshold:8<100"

        # min_rows_for_duckdb > 0 implies threshold routing even if auto_route=False.
        below_implicit = facet_analytics_summary(
            store, use_duckdb=True, min_rows_for_duckdb=20, auto_route=False
        )
        assert below_implicit["backend"] == "sqlite_fallback"
        assert below_implicit["fallback_reason"] == "below_duckdb_threshold:8<20"

        above = facet_analytics_summary(
            store, use_duckdb=True, min_rows_for_duckdb=5, auto_route=True
        )
        assert above["backend"] == "duckdb"
        assert above["fallback_reason"] is None
        assert above["total_facets"] == 8
    finally:
        store.close()


def test_real_duckdb_facet_analytics_parity(tmp_path: Path) -> None:
    if not duckdb_available():
        pytest.skip("duckdb not installed")

    store = _seed_analytics_store(tmp_path / "parity.sqlite3")
    try:
        for tpl in (None, "patch_antenna", "hairpin_filter"):
            sql_rep = facet_analytics_summary(store, use_duckdb=False, template=tpl)
            duck_rep = facet_analytics_summary(store, use_duckdb=True, template=tpl)

            assert sql_rep["backend"] == "sqlite_fallback"
            assert duck_rep["backend"] == "duckdb"
            assert duck_rep["fallback_reason"] is None
            assert duck_rep["derived"] is True
            assert duck_rep["not_a_solver_result"] is True
            assert duck_rep["total_facets"] == sql_rep["total_facets"]
            assert duck_rep["fidelity_tiers"] == sql_rep["fidelity_tiers"]
            assert duck_rep["templates"] == sql_rep["templates"]
    finally:
        store.close()


def test_duckdb_knowledge_gap_agg_parity(tmp_path: Path) -> None:
    if not duckdb_available():
        pytest.skip("duckdb not installed")

    store = _seed_gap_store(tmp_path / "gap_parity.sqlite3")
    try:
        # Default auto_route=True routes small DB (12 rows < 10_000) to SQLite.
        auto_rep = duckdb_knowledge_gap_agg(store, use_duckdb=True)
        assert auto_rep["backend"] == "sqlite_fallback"
        assert auto_rep["fallback_reason"] == "below_duckdb_threshold:12<10000"

        for tpl in (None, "wilkinson"):
            for allow_fake in (False, True):
                sql_rep = duckdb_knowledge_gap_agg(
                    store, template=tpl, allow_fake=allow_fake, use_duckdb=False
                )
                duck_rep = duckdb_knowledge_gap_agg(
                    store,
                    template=tpl,
                    allow_fake=allow_fake,
                    use_duckdb=True,
                    min_rows_for_duckdb=0,
                    auto_route=False,
                )
                assert sql_rep["backend"] == "sqlite_fallback"
                assert duck_rep["backend"] == "duckdb"
                assert duck_rep["n_real_facets"] == sql_rep["n_real_facets"]
                assert duck_rep["n_excluded_fake"] == sql_rep["n_excluded_fake"]
                assert duck_rep["rows"] == sql_rep["rows"]
                assert duck_rep["derived"] is True
                assert duck_rep["not_a_solver_result"] is True

        # No matching template returns clean empty schema.
        empty = duckdb_knowledge_gap_agg(
            store, template="nonexistent_topology", auto_route=False
        )
        assert empty["rows"] == []
        assert empty["n_real_facets"] == 0
        assert empty["n_excluded_fake"] == 0
    finally:
        store.close()


def test_cross_query_csv_parquet_and_sqli_guard(tmp_path: Path) -> None:
    store = _seed_analytics_store(tmp_path / "cross.sqlite3")
    try:
        csv_path = tmp_path / "targets.csv"
        csv_path.write_text(
            "template,target_s11_db,priority,facet_count\n"
            "patch_antenna,-15.0,high,999\n"
            "hairpin_filter,-18.0,medium,111\n"
            "missing_tpl,-10.0,low,0\n",
            encoding="utf-8",
        )

        # SQL injection & invalid join_key guards.
        for bad_key in ("template; DROP TABLE design_facets; --", "params_json", ""):
            with pytest.raises(ValueError, match="Unsupported join_key"):
                cross_query_external_table(store, csv_path, join_key=bad_key)

        with pytest.raises(FileNotFoundError):
            cross_query_external_table(store, tmp_path / "does_not_exist.csv")

        bad_ext = tmp_path / "data.txt"
        bad_ext.write_text("template\npatch_antenna\n", encoding="utf-8")
        with pytest.raises(ValueError, match="Unsupported external file suffix"):
            cross_query_external_table(store, bad_ext)

        # Pure-stdlib CSV fallback.
        fb = cross_query_external_table(store, csv_path, join_key="template", use_duckdb=False)
        assert fb["backend"] == "sqlite_csv_fallback"
        assert fb["file_format"] == "csv"
        assert fb["row_count"] == 2
        assert fb["derived"] is True
        assert fb["not_a_solver_result"] is True
        # Colliding external 'facet_count' column is preserved as 'ext_facet_count'.
        assert "ext_facet_count" in fb["columns"]
        by_tpl_fb = {r["template"]: r for r in fb["rows"]}
        assert by_tpl_fb["patch_antenna"]["facet_count"] == 4
        assert by_tpl_fb["patch_antenna"]["feasible_count"] == 3
        assert by_tpl_fb["hairpin_filter"]["facet_count"] == 3
        assert by_tpl_fb["hairpin_filter"]["evaluated_count"] == 2
        assert by_tpl_fb["hairpin_filter"]["feasible_count"] == 2

        if not duckdb_available():
            pytest.skip("duckdb not installed")

        # Real DuckDB CSV cross-query matches fallback counts & stats.
        duck_csv = cross_query_external_table(store, csv_path, join_key="template", use_duckdb=True)
        assert duck_csv["backend"] == "duckdb"
        assert duck_csv["row_count"] == 2
        assert duck_csv["derived"] is True
        assert duck_csv["not_a_solver_result"] is True
        by_tpl_dk = {r["template"]: r for r in duck_csv["rows"]}
        for tpl in ("patch_antenna", "hairpin_filter"):
            assert by_tpl_dk[tpl]["facet_count"] == by_tpl_fb[tpl]["facet_count"]
            assert by_tpl_dk[tpl]["evaluated_count"] == by_tpl_fb[tpl]["evaluated_count"]
            assert by_tpl_dk[tpl]["feasible_count"] == by_tpl_fb[tpl]["feasible_count"]
            assert math.isclose(
                by_tpl_dk[tpl]["s11_min_db_median"],
                by_tpl_fb[tpl]["s11_min_db_median"],
                abs_tol=1e-6,
            )

        # Missing join column in CSV raises ValueError (not silently swallowed).
        bad_csv = tmp_path / "wrong_col.csv"
        bad_csv.write_text("foo,bar\n1,2\n", encoding="utf-8")
        with pytest.raises(ValueError, match="missing join_key"):
            cross_query_external_table(store, bad_csv, join_key="template", use_duckdb=True)

        # Parquet cross-query (created via DuckDB COPY).
        import duckdb

        pq_path = tmp_path / "targets.parquet"
        dconn = duckdb.connect(":memory:")
        try:
            dconn.execute(
                f"COPY (SELECT * FROM read_csv_auto('{csv_path.as_posix()}')) "
                f"TO '{pq_path.as_posix()}' (FORMAT PARQUET)"
            )
        finally:
            dconn.close()

        duck_pq = cross_query_external_table(store, pq_path, join_key="template", use_duckdb=True)
        assert duck_pq["backend"] == "duckdb"
        assert duck_pq["file_format"] == "parquet"
        assert duck_pq["row_count"] == 2
        by_tpl_pq = {r["template"]: r for r in duck_pq["rows"]}
        assert by_tpl_pq["patch_antenna"]["facet_count"] == 4
        assert by_tpl_pq["hairpin_filter"]["facet_count"] == 3

        # Parquet with use_duckdb=False returns structured unavailable response.
        unavail = cross_query_external_table(store, pq_path, join_key="template", use_duckdb=False)
        assert unavail["backend"] == "unavailable"
        assert unavail["file_format"] == "parquet"
        assert unavail["rows"] == []
        assert unavail["derived"] is True
        assert unavail["not_a_solver_result"] is True
    finally:
        store.close()


def test_benchmark_duckdb_vs_sqlite(tmp_path: Path) -> None:
    store = _seed_analytics_store(tmp_path / "bench.sqlite3")
    try:
        rep = benchmark_duckdb_vs_sqlite(store, warmup=True)
        assert rep["row_count"] == 8
        assert rep["derived"] is True
        assert rep["not_a_solver_result"] is True
        assert isinstance(rep["sqlite_ms"], float)
        assert rep["sqlite_total"] == 8
        assert isinstance(rep["recommendation"], str) and rep["recommendation"]
        if duckdb_available():
            assert rep["duckdb_available"] is True
            assert isinstance(rep["duckdb_version"], str) and rep["duckdb_version"]
            assert isinstance(rep["cold_ms"], float)
            assert isinstance(rep["warm_ms"], float)
            assert rep["duckdb_total"] == 8
            assert rep["counts_match"] is True
            assert rep["speedup_warm"] is not None
    finally:
        store.close()


def test_analyze_knowledge_gaps_use_duckdb_parity(tmp_path: Path) -> None:
    store = _seed_gap_store(tmp_path / "kg_parity.sqlite3")
    try:
        base = analyze_knowledge_gaps(store, template="wilkinson", sparse_threshold=5)
        assert "analytics_backend" not in base

        with_auto = analyze_knowledge_gaps(
            store, template="wilkinson", sparse_threshold=5, use_duckdb=True
        )
        assert "analytics_backend" in with_auto
        assert with_auto["analytics_backend"] == "sqlite_fallback"
        with_auto_cmp = {k: v for k, v in with_auto.items() if k != "analytics_backend"}
        assert with_auto_cmp == base

        if not duckdb_available():
            pytest.skip("duckdb not installed")

        # Force DuckDB path inside analyze_knowledge_gaps to verify end-to-end parity.
        real_agg = duckdb_knowledge_gap_agg

        def _force_duckdb(*args, **kwargs):
            kwargs["min_rows_for_duckdb"] = 0
            kwargs["auto_route"] = False
            return real_agg(*args, **kwargs)

        with patch("design_kb.duckdb_bridge.duckdb_knowledge_gap_agg", side_effect=_force_duckdb):
            with_duck = analyze_knowledge_gaps(
                store, template="wilkinson", sparse_threshold=5, use_duckdb=True
            )
        assert with_duck["analytics_backend"] == "duckdb"
        with_duck_cmp = {k: v for k, v in with_duck.items() if k != "analytics_backend"}
        assert with_duck_cmp == base
    finally:
        store.close()
