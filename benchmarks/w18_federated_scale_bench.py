"""Wave W18 honest large-scale + projected-1M federated query benchmark.

Builds real temporary SQLite FTS5 + B-tree synthetic indexes of physics-factory
fingerprints and literature entries (default tiers: 10,000 and 50,000 records),
measures ingest throughput (records/s), DB size (MB), peak RSS (MB), and warm
query p50/p95/p99 latency (ms), and prints an explicitly flagged linear
``projected_1m`` estimate (never claiming unrun 1M rows were executed).
"""

from __future__ import annotations

import argparse
import ctypes
import json
import math
import sys
import tempfile
import time
import tracemalloc
from pathlib import Path
from typing import Any

from design_kb.store import Store, utcnow

_TEMPLATES = ("wilkinson_power_divider", "hairpin_bpf", "wr90_waveguide", "patch_antenna")


def _peak_rss_mb() -> float:
    """Best-effort process peak RSS in MB using stdlib only."""
    if sys.platform == "win32":
        try:
            class _ProcessMemoryCounters(ctypes.Structure):
                _fields_ = [
                    ("cb", ctypes.c_ulong),
                    ("PageFaultCount", ctypes.c_ulong),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            counters = _ProcessMemoryCounters()
            counters.cb = ctypes.sizeof(_ProcessMemoryCounters)
            handle = ctypes.windll.kernel32.GetCurrentProcess()
            if ctypes.windll.psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
                return round(float(counters.PeakWorkingSetSize) / (1024.0 * 1024.0), 2)
        except Exception:
            pass
    try:
        import resource

        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return round(float(rss) / (1024.0 * 1024.0 if sys.platform == "darwin" else 1024.0), 2)
    except Exception:
        _cur, peak = tracemalloc.get_traced_memory()
        return round(float(peak) / (1024.0 * 1024.0), 2)


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return round(float(ordered[idx]), 3)


def _run_single_tier(n_records: int, *, n_queries: int) -> dict[str, Any]:
    now = utcnow()
    with tempfile.TemporaryDirectory() as td:
        db_path = Path(td) / "bench.sqlite3"
        store = Store.open(db_path, threaded=False)
        try:
            store.conn.execute(
                "INSERT INTO roots (id, name, path, nda, options_json, added_at) VALUES ('r1','pf','pf',0,'{}',?)",
                (now,),
            )
            t0 = time.perf_counter()
            asset_rows = []
            fts_rows = []
            for i in range(n_records):
                tpl = _TEMPLATES[i % len(_TEMPLATES)]
                kind = "paper" if (i % 5 == 0) else "physics_fingerprint"
                aid = f"b_{i}"
                title = f"{tpl} record {i}"
                text = f"band_{2 + (i % 10)}ghz synthetic {kind} entry"
                fields = json.dumps({"template": tpl, "f_min_ghz": 2.0 + (i % 10), "f_max_ghz": 3.0 + (i % 10)})
                tags = json.dumps([tpl, kind])
                asset_rows.append((aid, kind, title, text, fields, tags, "", 1, "bench", "{}", now))
                fts_rows.append((aid, title, text, f"{tpl} {kind}"))

            store.conn.executemany(
                """
                INSERT INTO assets (
                    asset_id, kind, title, text, fields_json, tags_json, locator, level, method, evidence_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                asset_rows,
            )
            store.conn.executemany(
                "INSERT INTO assets_fts (asset_id, title, body, tags) VALUES (?, ?, ?, ?)",
                fts_rows,
            )
            store.conn.commit()
            ingest_s = max(1e-6, time.perf_counter() - t0)

            latencies_ms: list[float] = []
            for q_idx in range(n_queries):
                tpl = _TEMPLATES[q_idx % len(_TEMPLATES)]
                qt0 = time.perf_counter()
                store.conn.execute(
                    "SELECT asset_id FROM assets_fts WHERE assets_fts MATCH ? LIMIT 20",
                    (tpl,),
                ).fetchall()
                latencies_ms.append((time.perf_counter() - qt0) * 1000.0)

            db_bytes = db_path.stat().st_size
            wal_path = Path(f"{db_path}-wal")
            if wal_path.is_file():
                db_bytes += wal_path.stat().st_size
            return {
                "measured_n": int(n_records),
                "ingest_s": round(ingest_s, 4),
                "ingest_rps": round(n_records / ingest_s, 1),
                "db_bytes_mb": round(db_bytes / (1024.0 * 1024.0), 3),
                "peak_rss_mb": _peak_rss_mb(),
                "n_queries": int(n_queries),
                "query_p50_ms": _percentile(latencies_ms, 50.0),
                "query_p95_ms": _percentile(latencies_ms, 95.0),
                "query_p99_ms": _percentile(latencies_ms, 99.0),
            }
        finally:
            store.close()


def run_scale_benchmark(
    *,
    tiers: tuple[int, ...] = (10_000, 50_000),
    n_queries: int = 25,
) -> dict[str, Any]:
    """Run real measured tiers and compute an explicitly labeled 1M projection."""
    tracemalloc.start()
    try:
        measured = [_run_single_tier(int(n), n_queries=int(n_queries)) for n in tiers]
    finally:
        tracemalloc.stop()

    ref = measured[-1]
    scale = 1_000_000.0 / float(ref["measured_n"])
    bytes_per_rec = (float(ref["db_bytes_mb"]) * 1024.0 * 1024.0) / float(ref["measured_n"])
    projected_1m = {
        "target_n": 1_000_000,
        "is_extrapolated": True,
        "extrapolation_method": "linear_from_largest_measured_tier",
        "based_on_measured_n": int(ref["measured_n"]),
        "projected_ingest_s": round(float(ref["ingest_s"]) * scale, 2),
        "projected_db_size_mb": round((bytes_per_rec * 1_000_000.0) / (1024.0 * 1024.0), 2),
        "projected_query_p95_ms_range": [
            round(float(ref["query_p95_ms"]) * max(1.0, math.log10(scale) * 1.2), 3),
            round(float(ref["query_p95_ms"]) * max(2.0, math.sqrt(scale) * 1.2), 3),
        ],
    }
    return {
        "schema": "dkb.federated_scale_bench.v1",
        "measured_tiers": measured,
        "projected_1m": projected_1m,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Wave W18 federated scale benchmark")
    parser.add_argument("--tiers", default="10000,50000", help="Comma-separated record counts")
    parser.add_argument("--queries", type=int, default=25, help="Warm FTS5 queries per tier")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    args = parser.parse_args(argv)
    tiers = tuple(max(100, int(tok.strip())) for tok in args.tiers.split(",") if tok.strip())
    report = run_scale_benchmark(tiers=tiers, n_queries=max(1, args.queries))
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        for row in report["measured_tiers"]:
            print(
                f"n={row['measured_n']} rps={row['ingest_rps']} db={row['db_bytes_mb']}MB "
                f"rss={row['peak_rss_mb']}MB p50={row['query_p50_ms']}ms p95={row['query_p95_ms']}ms"
            )
        p1 = report["projected_1m"]
        print(
            f"projected_1m (extrapolated from {p1['based_on_measured_n']}): "
            f"ingest={p1['projected_ingest_s']}s db={p1['projected_db_size_mb']}MB "
            f"p95_range={p1['projected_query_p95_ms_range']}ms"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
