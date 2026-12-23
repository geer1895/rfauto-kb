"""Wave W21 real N=100,000 retrieval latency stress benchmark (pure stdlib).

Builds a temporary SQLite library containing ``N = 100,000`` synthetic public
physics-factory/literature records (plus ``n_nda`` ``roots.nda = 1`` negative
controls) without touching any user library, and measures REAL timings across:
1. SQLite ``assets`` + ``assets_fts`` bulk ingest throughput, DB size, peak RSS,
   peak ``tracemalloc`` memory, and warm FTS5 ``p50``/``p95``/``p99`` latency.
2. ``physics_factory_index.query_federated_physics_and_literature`` latency and
   NDA exclusion accuracy over the full ``N = 100,000`` table.
3. Real sub-index latency snapshots (honestly labeled with each engine's exact
   ``measured_n``): ``IvfPqWaveformIndex``, ``FilteredHnswBackend`` with
   ``RoaringBitmap`` high-selectivity filter, and ``em_manifold`` bucketed search.

All derived outputs carry ``derived=True``, ``not_a_solver_result=True``, and
``is_health_verdict=False``.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import math
import random
import sys
import tempfile
import time
import tracemalloc
from pathlib import Path
from typing import Any

from design_kb.em_manifold import rebuild_em_manifold_index, search_em_manifold
from design_kb.physics_factory_index import query_federated_physics_and_literature
from design_kb.store import Store, utcnow
from design_kb.vector_index import FilteredHnswBackend, RoaringBitmap
from design_kb.waveforms import IvfPqWaveformIndex

_TEMPLATES = ("wilkinson_power_divider", "hairpin_bpf", "wr90_waveguide", "patch_antenna")
_NDA_SENTINEL = "W21_NDA_STRESS_SECRET_TOKEN"


def _peak_rss_mb() -> float:
    if sys.platform == "win32":
        try:
            class _PMC(ctypes.Structure):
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

            pmc = _PMC()
            pmc.cb = ctypes.sizeof(_PMC)
            handle = ctypes.windll.kernel32.GetCurrentProcess()
            if ctypes.windll.psapi.GetProcessMemoryInfo(handle, ctypes.byref(pmc), pmc.cb):
                return round(float(pmc.PeakWorkingSetSize) / (1024.0 * 1024.0), 2)
        except Exception:
            pass
    try:
        import resource

        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return round(float(rss) / (1024.0 * 1024.0 if sys.platform == "darwin" else 1024.0), 2)
    except Exception:
        return 0.0


def _pct(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, math.ceil((p / 100.0) * len(ordered)) - 1))
    return round(float(ordered[idx]), 3)


def _lat_stats(samples_ms: list[float]) -> dict[str, Any]:
    return {
        "n_queries": len(samples_ms),
        "p50_ms": _pct(samples_ms, 50.0),
        "p95_ms": _pct(samples_ms, 95.0),
        "p99_ms": _pct(samples_ms, 99.0),
    }


def run_stress_benchmark(
    *,
    n_main: int = 100_000,
    n_nda: int = 200,
    n_fts_queries: int = 30,
    n_fed_queries: int = 5,
    n_ivfpq: int = 2_000,
    n_hnsw: int = 1_000,
    n_manifold: int = 2_000,
    seed: int = 20261223,
) -> dict[str, Any]:
    """Execute the full real-measurement retrieval stress suite inside a temp dir."""
    rng = random.Random(int(seed))
    now = utcnow()
    tracemalloc.start()
    try:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "stress_100k.sqlite3"
            store = Store.open(db_path, threaded=False)
            try:
                store.conn.execute(
                    "INSERT INTO roots (id, name, path, nda, options_json, added_at) VALUES ('r_pub','pub','pub',0,'{}',?)",
                    (now,),
                )
                store.conn.execute(
                    "INSERT INTO roots (id, name, path, nda, options_json, added_at) VALUES ('r_nda','nda','nda',1,'{}',?)",
                    (now,),
                )
                store.conn.execute(
                    "INSERT INTO files (file_id, root_id, rel_path, name, ext, size, mtime_ns, status, n_assets, scanned_at) VALUES ('f_pub','r_pub','pub.jsonl','pub.jsonl','.jsonl',100,0,'ok',?,?)",
                    (n_main, now),
                )
                store.conn.execute(
                    "INSERT INTO files (file_id, root_id, rel_path, name, ext, size, mtime_ns, status, n_assets, scanned_at) VALUES ('f_nda','r_nda','nda.jsonl','nda.jsonl','.jsonl',100,0,'ok',?,?)",
                    (n_nda, now),
                )

                # 1) Real N=100,000 SQLite assets + FTS5 ingest.
                t0 = time.perf_counter()
                chunk = 10_000
                for start in range(0, n_main, chunk):
                    stop = min(n_main, start + chunk)
                    asset_rows = []
                    fts_rows = []
                    fa_rows = []
                    for i in range(start, stop):
                        tpl = _TEMPLATES[i % len(_TEMPLATES)]
                        kind = "paper" if (i % 5 == 0) else "physics_fingerprint"
                        aid = f"s_{i}"
                        fmin = 2.0 + (i % 10)
                        fmax = fmin + 1.0
                        title = f"{tpl} {kind} {i}"
                        text = f"band_{int(fmin)}ghz rf synthetic {tpl}"
                        fields = json.dumps({"template": tpl, "f_min_ghz": fmin, "f_max_ghz": fmax})
                        tags = json.dumps([tpl, kind])
                        asset_rows.append((aid, kind, title, text, fields, tags, "", 1, "stress", "{}", now))
                        fts_rows.append((aid, title, text, f"{tpl} {kind}"))
                        fa_rows.append(("f_pub", aid, i))
                    store.conn.executemany(
                        "INSERT INTO assets (asset_id, kind, title, text, fields_json, tags_json, locator, level, method, evidence_json, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        asset_rows,
                    )
                    store.conn.executemany(
                        "INSERT INTO assets_fts (asset_id, title, body, tags) VALUES (?,?,?,?)",
                        fts_rows,
                    )
                    store.conn.executemany(
                        "INSERT INTO file_assets (file_id, asset_id, ordinal) VALUES (?,?,?)",
                        fa_rows,
                    )
                nda_rows = []
                nda_fts = []
                nda_fa = []
                for j in range(n_nda):
                    aid = f"nda_{j}"
                    tpl = _TEMPLATES[j % len(_TEMPLATES)]
                    title = f"{_NDA_SENTINEL} {tpl} {j}"
                    fields = json.dumps({"template": tpl, "f_min_ghz": 2.0, "f_max_ghz": 3.0})
                    nda_rows.append((aid, "physics_fingerprint", title, _NDA_SENTINEL, fields, json.dumps([tpl]), "", 1, "nda", "{}", now))
                    nda_fts.append((aid, title, _NDA_SENTINEL, tpl))
                    nda_fa.append(("f_nda", aid, j))
                store.conn.executemany(
                    "INSERT INTO assets (asset_id, kind, title, text, fields_json, tags_json, locator, level, method, evidence_json, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    nda_rows,
                )
                store.conn.executemany(
                    "INSERT INTO assets_fts (asset_id, title, body, tags) VALUES (?,?,?,?)",
                    nda_fts,
                )
                store.conn.executemany(
                    "INSERT INTO file_assets (file_id, asset_id, ordinal) VALUES (?,?,?)",
                    nda_fa,
                )
                store.conn.commit()
                ingest_s = max(1e-6, time.perf_counter() - t0)

                db_bytes = db_path.stat().st_size
                wal_path = Path(f"{db_path}-wal")
                if wal_path.is_file():
                    db_bytes += wal_path.stat().st_size

                # 2) Warm FTS5 latency on full N=100,000.
                fts_ms: list[float] = []
                for q in range(n_fts_queries):
                    tpl = _TEMPLATES[q % len(_TEMPLATES)]
                    qt0 = time.perf_counter()
                    store.conn.execute(
                        "SELECT asset_id FROM assets_fts WHERE assets_fts MATCH ? LIMIT 20",
                        (tpl,),
                    ).fetchall()
                    fts_ms.append((time.perf_counter() - qt0) * 1000.0)

                # 3) physics_factory_index federated query latency & NDA exclusion on full N=100,000.
                fed_ms: list[float] = []
                nda_leaks = 0
                nda_excluded_reported = 0
                for q in range(n_fed_queries):
                    tpl = _TEMPLATES[q % len(_TEMPLATES)]
                    qt0 = time.perf_counter()
                    rep = query_federated_physics_and_literature(
                        store,
                        query_text=tpl.split("_")[0],
                        freq_ghz=2.5,
                        template=tpl,
                        limit=20,
                    )
                    fed_ms.append((time.perf_counter() - qt0) * 1000.0)
                    nda_excluded_reported = max(nda_excluded_reported, int(rep["n_nda_excluded_assets"]))
                    if _NDA_SENTINEL in json.dumps(rep):
                        nda_leaks += 1

                # 4) em_manifold real index rebuild + search on design_facets.
                facet_rows = []
                for i in range(n_manifold):
                    tpl = _TEMPLATES[i % len(_TEMPLATES)]
                    fmin = 2.0 + (i % 8) * 0.5
                    facet_rows.append((
                        f"s_{i}",
                        "design_run",
                        tpl,
                        f"run_{i}",
                        "c_band",
                        "RO4350B",
                        3.48 + (i % 5) * 0.05,
                        0.508,
                        fmin,
                        fmin + 1.0,
                        10.0 + (i % 15),
                        -12.0 - (i % 12),
                        -25.0,
                        -0.8 - (i % 5) * 0.2,
                        -0.2,
                        0.3,
                        1,
                        1.0,
                        "synth",
                        "l2",
                        0,
                        now,
                    ))
                store.conn.executemany(
                    """
                    INSERT INTO design_facets (
                        asset_id, kind, template, run_id, band, substrate, er, h_mm,
                        f_min_ghz, f_max_ghz, bw_pct, s11_max_db, s11_min_db,
                        s21_min_db, s21_max_db, s21_ripple_db, feasible, cost,
                        solver, fidelity_tier, real_solver, updated_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    facet_rows,
                )
                store.conn.commit()
                mt0 = time.perf_counter()
                rebuild_em_manifold_index(store)
                manifold_build_s = max(1e-6, time.perf_counter() - mt0)
                manifold_ms: list[float] = []
                for q in range(20):
                    qt0 = time.perf_counter()
                    search_em_manifold(
                        store,
                        target_features={"fbw_pct": 12.0 + (q % 5), "s11_max_db": -16.0, "s21_min_db": -1.0},
                        top_k=10,
                        allow_fake=True,
                        use_index=True,
                    )
                    manifold_ms.append((time.perf_counter() - qt0) * 1000.0)

                # 5) IVF-PQ waveform index latency.
                c_ids = [f"c_{i}" for i in range(n_ivfpq)]
                curves = [
                    [math.sin(0.2 * k + (i % 17) * 0.3) + rng.uniform(-0.05, 0.05) for k in range(32)]
                    for i in range(n_ivfpq)
                ]
                ivf = IvfPqWaveformIndex(n_lists=min(16, max(4, n_ivfpq // 100)), n_subspaces=4, n_codewords=8)
                it0 = time.perf_counter()
                ivf.build(c_ids, curves)
                ivf_build_s = max(1e-6, time.perf_counter() - it0)
                ivf_ms: list[float] = []
                for q in range(20):
                    qt0 = time.perf_counter()
                    ivf.search(curves[q], top_k=10)
                    ivf_ms.append((time.perf_counter() - qt0) * 1000.0)

                # 6) FilteredHnswBackend + RoaringBitmap high-selectivity query latency.
                h_ids = [f"h_{i}" for i in range(n_hnsw)]
                vecs = [[rng.gauss(0.0, 1.0) for _ in range(16)] for _ in range(n_hnsw)]
                hnsw = FilteredHnswBackend(encoder_name="w21_stress", dim=16)
                ht0 = time.perf_counter()
                hnsw.rebuild(h_ids, vecs)
                hnsw_build_s = max(1e-6, time.perf_counter() - ht0)
                bm = RoaringBitmap()
                for i in range(0, n_hnsw, 20):
                    bm.add(i)
                hnsw_ms: list[float] = []
                for q in range(20):
                    qt0 = time.perf_counter()
                    hnsw.query(vecs[q], k=10, allowed_bitmap=bm)
                    hnsw_ms.append((time.perf_counter() - qt0) * 1000.0)

                _cur, peak_tm = tracemalloc.get_traced_memory()
                return {
                    "schema": "dkb.w21_100k_retrieval_stress.v1",
                    "measured_n": int(n_main),
                    "n_nda_seeded": int(n_nda),
                    "nda_leaks": int(nda_leaks),
                    "nda_excluded_reported": int(nda_excluded_reported),
                    "ingest_s": round(ingest_s, 4),
                    "ingest_rps": round((n_main + n_nda) / ingest_s, 1),
                    "db_bytes_mb": round(db_bytes / (1024.0 * 1024.0), 3),
                    "peak_rss_mb": _peak_rss_mb(),
                    "peak_tracemalloc_mb": round(float(peak_tm) / (1024.0 * 1024.0), 2),
                    "engines": {
                        "fts5": {"measured_n": int(n_main), **_lat_stats(fts_ms)},
                        "physics_factory_federated": {"measured_n": int(n_main), **_lat_stats(fed_ms)},
                        "em_manifold": {"measured_n": int(n_manifold), "build_s": round(manifold_build_s, 4), **_lat_stats(manifold_ms)},
                        "ivf_pq": {"measured_n": int(n_ivfpq), "build_s": round(ivf_build_s, 4), **_lat_stats(ivf_ms)},
                        "filtered_hnsw_roaring": {"measured_n": int(n_hnsw), "build_s": round(hnsw_build_s, 4), "selectivity": 0.05, **_lat_stats(hnsw_ms)},
                    },
                    "derived": True,
                    "not_a_solver_result": True,
                    "is_health_verdict": False,
                }
            finally:
                store.close()
    finally:
        tracemalloc.stop()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Wave W21 real 100k retrieval stress benchmark")
    parser.add_argument("--n-main", type=int, default=100_000)
    parser.add_argument("--n-nda", type=int, default=200)
    parser.add_argument("--n-ivfpq", type=int, default=2_000)
    parser.add_argument("--n-hnsw", type=int, default=1_000)
    parser.add_argument("--n-manifold", type=int, default=2_000)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    rep = run_stress_benchmark(
        n_main=args.n_main,
        n_nda=args.n_nda,
        n_ivfpq=args.n_ivfpq,
        n_hnsw=args.n_hnsw,
        n_manifold=args.n_manifold,
    )
    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=2))
    else:
        print(
            f"measured_n={rep['measured_n']} ingest={rep['ingest_s']}s ({rep['ingest_rps']} rec/s) "
            f"db={rep['db_bytes_mb']}MB rss={rep['peak_rss_mb']}MB tm={rep['peak_tracemalloc_mb']}MB "
            f"nda_excluded={rep['nda_excluded_reported']} nda_leaks={rep['nda_leaks']}"
        )
        for name, st in rep["engines"].items():
            print(f"  {name}: n={st['measured_n']} p50={st['p50_ms']}ms p95={st['p95_ms']}ms p99={st['p99_ms']}ms")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
