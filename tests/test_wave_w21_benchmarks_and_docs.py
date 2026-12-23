"""Wave W21 (Q5 Milestone) benchmark & documentation contract tests (Contract C-290KB-1).

Covers:
1. Scaled regression run of ``benchmarks/w21_100k_retrieval_stress_bench.py``
   verifying output schema, finite latency percentiles across all 5 engines,
   and ``nda_leaks == 0`` with exact ``nda_excluded_reported``.
2. Anti-drift checks on ``docs/benchmarks.md``, ``docs/architecture.md``, and
   ``docs/search.md`` verifying the real ``N = 100,000`` measured stress table,
   Loop Bench v8.0, and SvS/GRPO/RLVR documentation with zero banned terms
   and zero external CDN links.
3. Version ``3.0.0rc1``, ``SCHEMA_VERSION = 15``, mandatory core deps strictly 2,
   MCP 3-way parity (``56 == 56 == 56``), and clean-subprocess import isolation.
"""

from __future__ import annotations

import math
import subprocess
import sys
import tomllib
from pathlib import Path

from design_kb import __version__, mcp_content, orchestrator
from design_kb.mcp_server import build_server
from design_kb.store import SCHEMA_VERSION

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_w21_version_schema_deps_and_mcp_parity() -> None:
    assert __version__ == "3.0.0rc1"
    assert SCHEMA_VERSION == 15
    parsed = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert parsed["project"]["version"] == "3.0.0rc1"
    deps = parsed["project"]["dependencies"]
    assert len(deps) == 2
    assert {d.split(">=")[0].split("<")[0].strip().lower() for d in deps} == {"typer", "pyyaml"}

    srv = build_server()
    t_srv = {t.name for t in srv._tool_manager.list_tools()}
    assert len(t_srv) == len(mcp_content.TOOL_META) == len(orchestrator._EXPLICIT_TOOL_CATEGORIES) == 56
    assert t_srv == set(mcp_content.TOOL_META.keys()) == set(orchestrator._EXPLICIT_TOOL_CATEGORIES.keys())


def test_w21_stress_benchmark_scaled_regression() -> None:
    sys.path.insert(0, str(REPO_ROOT / "benchmarks"))
    try:
        from w21_100k_retrieval_stress_bench import run_stress_benchmark

        rep = run_stress_benchmark(
            n_main=2_000,
            n_nda=20,
            n_fts_queries=10,
            n_fed_queries=2,
            n_ivfpq=120,
            n_hnsw=80,
            n_manifold=120,
        )
    finally:
        sys.path.remove(str(REPO_ROOT / "benchmarks"))

    assert rep["measured_n"] == 2_000
    assert rep["nda_leaks"] == 0
    assert rep["nda_excluded_reported"] == 20
    assert rep["ingest_rps"] > 0.0
    assert rep["derived"] is True and rep["not_a_solver_result"] is True
    assert rep["is_health_verdict"] is False

    expected_engines = {"fts5", "physics_factory_federated", "em_manifold", "ivf_pq", "filtered_hnsw_roaring"}
    assert set(rep["engines"].keys()) == expected_engines
    for name, st in rep["engines"].items():
        for k in ("p50_ms", "p95_ms", "p99_ms"):
            assert math.isfinite(st[k]) and st[k] >= 0.0, f"{name}.{k} invalid: {st[k]}"
        assert st["p50_ms"] <= st["p95_ms"] <= st["p99_ms"]


def test_w21_docs_sync_no_banned_terms_and_import_isolation() -> None:
    bench_doc = (REPO_ROOT / "docs" / "benchmarks.md").read_text(encoding="utf-8")
    arch_doc = (REPO_ROOT / "docs" / "architecture.md").read_text(encoding="utf-8")
    search_doc = (REPO_ROOT / "docs" / "search.md").read_text(encoding="utf-8")

    assert "100,000" in bench_doc and "22,880.1" in bench_doc and "3,674.875" in bench_doc
    assert "fts5" in bench_doc and "filtered_hnsw_roaring" in bench_doc and "em_manifold" in bench_doc
    assert "Loop Bench v8.0" in arch_doc and "SvS / GRPO / RLVR" in arch_doc
    assert "physics_factory_index" in search_doc and "docs/benchmarks.md" in search_doc

    for txt in (bench_doc, arch_doc, search_doc):
        assert "oscilloscope" not in txt.lower()
        assert "热图" not in txt
        assert "https://cdn." not in txt and "http://cdn." not in txt

    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; import design_kb.em_manifold; import design_kb.physics_factory_index; assert 'rfauto' not in sys.modules",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
