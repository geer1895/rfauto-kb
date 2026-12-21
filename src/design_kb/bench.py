"""Reproducible wall-clock benchmark suite for a local design-kb library.

Pure stdlib at import time; optional DuckDB comparison is loaded lazily via
:mod:`design_kb.duckdb_bridge`. Reports exact library scale counts and raw
timings with ``derived=True`` and ``not_a_solver_result=True``.
"""

from __future__ import annotations

import statistics
import time
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .store import Store

DEFAULT_BENCH_QUERIES: tuple[str, ...] = (
    "branchline coupler 2.4 GHz",
    "filter S11 return loss",
    "RO4350B substrate thickness",
)

DEFAULT_MANIFOLD_QUERY: dict[str, float] = {
    "fbw_10db_pct": 10.0,
    "q_loaded": 10.0,
    "er": 3.48,
    "s11_min_db": -15.0,
}


def _summarize_runs(runs_ms: list[float]) -> dict[str, Any]:
    rounded = [round(v, 3) for v in runs_ms]
    return {
        "status": "ok",
        "runs": len(rounded),
        "runs_ms": rounded,
        "median_ms": round(statistics.median(runs_ms), 3),
        "min_ms": round(min(runs_ms), 3),
        "max_ms": round(max(runs_ms), 3),
    }


def _time_callable(fn: Callable[[], Any], iterations: int) -> dict[str, Any]:
    runs_ms: list[float] = []
    try:
        for _ in range(iterations):
            t0 = time.perf_counter()
            fn()
            runs_ms.append((time.perf_counter() - t0) * 1000.0)
    except Exception as exc:
        return {
            "status": "error",
            "runs": len(runs_ms),
            "runs_ms": [round(v, 3) for v in runs_ms],
            "median_ms": None,
            "min_ms": None,
            "max_ms": None,
            "error": f"{type(exc).__name__}: {exc}",
        }
    return _summarize_runs(runs_ms)


def _scale_counts(store: Store) -> dict[str, int]:
    def _count(table: str) -> int:
        try:
            row = store.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
            return int(row[0]) if row else 0
        except Exception:
            return 0

    return {
        "n_assets": _count("assets"),
        "n_facets": _count("design_facets"),
        "n_files": _count("files"),
    }


def run_library_bench(
    store: Store,
    *,
    queries: Sequence[str] | None = None,
    include_duckdb: bool = True,
    include_manifold: bool = True,
    include_knowledge_gap: bool = True,
    iterations: int = 3,
) -> dict[str, Any]:
    """Run reproducible latency measurements across core retrieval and analysis paths."""
    from .search import SearchQuery, run_search

    n_iter = max(1, int(iterations))
    bench_queries = [str(q) for q in (queries if queries is not None else DEFAULT_BENCH_QUERIES)]
    scale = _scale_counts(store)
    timings: dict[str, Any] = {}

    # 1. FTS word search across queries
    per_query: dict[str, dict[str, Any]] = {}
    all_fts_ms: list[float] = []
    for q in bench_queries:
        res = _time_callable(lambda q_text=q: run_search(store, SearchQuery(text=q_text, limit=10)), n_iter)
        per_query[q] = res
        if res["status"] == "ok":
            all_fts_ms.extend(res["runs_ms"])
    if all_fts_ms:
        fts_summary = _summarize_runs(all_fts_ms)
        fts_summary["queries"] = bench_queries
        fts_summary["per_query"] = per_query
        timings["fts_search"] = fts_summary
    else:
        timings["fts_search"] = {
            "status": "skipped" if not bench_queries else "error",
            "runs": 0,
            "runs_ms": [],
            "median_ms": None,
            "min_ms": None,
            "max_ms": None,
            "queries": bench_queries,
            "per_query": per_query,
        }

    # 2. EM manifold analogy lookup
    if include_manifold:
        from .em_manifold import search_em_manifold

        timings["em_manifold"] = _time_callable(
            lambda: search_em_manifold(
                store,
                target_features=DEFAULT_MANIFOLD_QUERY,
                require_template=True,
                top_k=10,
            ),
            n_iter,
        )

    # 3. Knowledge gap analysis
    if include_knowledge_gap:
        from .knowledge_gap import analyze_knowledge_gaps

        timings["knowledge_gap"] = _time_callable(lambda: analyze_knowledge_gaps(store), n_iter)

    # 4. DuckDB vs SQLite facet aggregation benchmark (optional)
    if include_duckdb:
        from .duckdb_bridge import benchmark_duckdb_vs_sqlite

        t0 = time.perf_counter()
        try:
            duck = benchmark_duckdb_vs_sqlite(store, warmup=True)
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            timings["duckdb_vs_sqlite"] = {
                "status": "ok",
                "runs": 1,
                "runs_ms": [elapsed_ms],
                "median_ms": elapsed_ms,
                "min_ms": elapsed_ms,
                "max_ms": elapsed_ms,
                "detail": duck,
            }
        except Exception as exc:
            timings["duckdb_vs_sqlite"] = {
                "status": "error",
                "runs": 0,
                "runs_ms": [],
                "median_ms": None,
                "min_ms": None,
                "max_ms": None,
                "error": f"{type(exc).__name__}: {exc}",
            }

    return {
        "scale": scale,
        "n_assets": scale["n_assets"],
        "n_facets": scale["n_facets"],
        "n_files": scale["n_files"],
        "iterations": n_iter,
        "timings": timings,
        "derived": True,
        "not_a_solver_result": True,
    }


__all__ = ["DEFAULT_BENCH_QUERIES", "DEFAULT_MANIFOLD_QUERY", "run_library_bench"]
