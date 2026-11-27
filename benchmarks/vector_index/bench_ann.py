"""Benchmark: exact flat scan vs ANN backends (usearch HNSW, sqlite-vec) for
asset-vector search. Plan item P5-4.

    python -m benchmarks.vector_index.bench_ann \\
        --vectors <exported npz> --encoder <model dir> \\
        --queries eval_real.yaml --queries eval_samples.yaml \\
        --probes 200 --rounds 3 --work <scratch dir> \\
        --out benchmarks/results/vector_index_ann.json

For each backend (flat, usearch, sqlite-vec) it reports build time, index size
on disk, Recall@10 against the exact flat result (over the encoded real
queries and over N random real vectors used as probes), warm single-query
latency P50/P95, the time to open the saved index from disk, and the process
RSS increase. The ANN queries are shaped like production ``vector_rank``: more
candidates than k (max(k*4, 64)), truncated afterwards.

numpy and the backends are imported inside functions, never at module import
time, so the script stays runnable on a bare interpreter for --help. Paths are
arguments; nothing about the machine or the data is hard-coded.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any

K = 10
CANDIDATE_OVERFETCH = 4
CANDIDATE_FLOOR = 64


def _percentile(sorted_samples: list[float], fraction: float) -> float:
    """Nearest-rank percentile over pre-sorted samples (seconds)."""
    if not sorted_samples:
        return float("nan")
    rank = min(len(sorted_samples) - 1, max(0, round(fraction * len(sorted_samples))))
    return sorted_samples[rank]


def _rss_mb() -> float | None:
    """Resident set size of this process in MiB, or None when undetectable."""
    try:
        import psutil

        return psutil.Process().memory_info().rss / (1024 * 1024)
    except ImportError:
        pass
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        class _Counters(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                        ("PeakWorkingSetSize", ctypes.c_size_t),
                        ("WorkingSetSize", ctypes.c_size_t),
                        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                        ("PagefileUsage", ctypes.c_size_t),
                        ("PeakPagefileUsage", ctypes.c_size_t)]

        counters = _Counters()
        counters.cb = ctypes.sizeof(_Counters)
        psapi = ctypes.windll.psapi  # type: ignore[attr-defined]
        handle = ctypes.windll.kernel32.GetCurrentProcess()  # type: ignore[attr-defined]
        if psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
            return counters.WorkingSetSize / (1024 * 1024)
        return None
    try:
        import resource

        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
    except ImportError:
        return None


def _dir_bytes(folder: Path) -> int:
    return sum(path.stat().st_size for path in folder.rglob("*") if path.is_file())


def _load_queries(paths: list[Path]) -> list[str]:
    """The ``query`` field of every case in the given evaluation sets."""
    import yaml

    queries: list[str] = []
    for path in paths:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            raise SystemExit(f"{path}: an evaluation set is a YAML list of cases")
        for item in data:
            if isinstance(item, dict) and str(item.get("query") or "").strip():
                queries.append(str(item["query"]))
    return queries


def _tie_aware_recall(scores: Any, got_ids: list[str], index_of: dict[str, int]) -> float:
    """Recall@K of ``got_ids`` against the exact scores of one probe.

    The real library holds duplicate passages, so the exact k-th score is often
    shared by several rows and "the" top-k is not unique. A returned hit counts
    when its exact score is above the k-th best positive score, or ties it while
    the ideal set still has tied slots to fill - so an exact backend always
    scores 1.0, tie order included.
    """
    import numpy as np

    got_rows = [index_of[asset_id] for asset_id in got_ids if asset_id in index_of]
    positive = scores > 0.0
    n_positive = int(positive.sum())
    if n_positive == 0:
        return float("nan")
    k = min(K, n_positive)
    s_k = np.sort(scores[positive])[::-1][k - 1]
    above = int((scores > s_k).sum())
    got_above = int((scores[got_rows] > s_k).sum()) if got_rows else 0
    got_tied = int((scores[got_rows] == s_k).sum()) if got_rows else 0
    return (got_above + min(got_tied, k - above)) / k


def _open_backend(spec: str, *, dim: int, work: Path) -> Any:
    from design_kb.vector_index import open_backend

    return open_backend(spec, encoder_name="bench-encoder", dim=dim, home=work, store=None)


def _bench_backend(spec: str, *, ids: list[str], matrix: Any, queries: list[Any],
                   probes: list[Any], work: Path, rounds: int) -> dict[str, Any]:
    """Build one backend, then measure recall, latency, size, and open time."""
    import numpy as np

    pool = [np.asarray(row, dtype=np.float32) for row in queries] + [
        np.asarray(row, dtype=np.float32) for row in probes
    ]
    record: dict[str, Any] = {"backend": spec}

    start = time.perf_counter()
    backend = _open_backend(spec, dim=int(matrix.shape[1]), work=work)
    backend.rebuild(list(ids), matrix)
    record["build_seconds"] = round(time.perf_counter() - start, 3)

    record["index_bytes"] = _dir_bytes(work)

    # Recall against the exact result, shaped like production: over-fetch, truncate.
    index_of = {asset_id: row for row, asset_id in enumerate(ids)}
    recalls = []
    for vector in pool:
        scores = matrix @ vector
        got = backend.query(vector, max(K * CANDIDATE_OVERFETCH, CANDIDATE_FLOOR))
        recalls.append(_tie_aware_recall(scores, [asset_id for asset_id, _sim in got], index_of))
    recall_queries = recalls[: len(queries)]
    recall_probes = recalls[len(queries):]
    if recall_queries:
        record["recall_at10_queries"] = round(sum(recall_queries) / len(recall_queries), 4)
    if recall_probes:
        record["recall_at10_probes"] = round(sum(recall_probes) / len(recall_probes), 4)

    # Warm single-query latency: one unmeasured pass, then timed rounds.
    for vector in pool:
        backend.query(vector, max(K * CANDIDATE_OVERFETCH, CANDIDATE_FLOOR))
    samples: list[float] = []
    for _round in range(rounds):
        for vector in pool:
            t0 = time.perf_counter_ns()
            backend.query(vector, max(K * CANDIDATE_OVERFETCH, CANDIDATE_FLOOR))
            samples.append((time.perf_counter_ns() - t0) / 1e6)
    samples.sort()
    record["latency_p50_ms"] = round(_percentile(samples, 0.50), 3)
    record["latency_p95_ms"] = round(_percentile(samples, 0.95), 3)
    record["latency_samples"] = len(samples)

    backend.close()

    # Opening the saved index the way a later process would.
    start = time.perf_counter()
    reopened = _open_backend(spec, dim=int(matrix.shape[1]), work=work)
    record["open_from_disk_seconds"] = round(time.perf_counter() - start, 3)
    health = reopened.health_check()
    record["loaded_from_disk"] = bool(health.get("loaded_from_disk"))
    reopened.close()
    return record


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--vectors", required=True, help="NPZ with ids, vectors (float32 n x dim), dim")
    parser.add_argument("--encoder", required=True, help="model folder for encoding the real queries")
    parser.add_argument("--queries", action="append", default=[], help="evaluation YAML (repeatable)")
    parser.add_argument("--probes", type=int, default=200, help="random real vectors used as probes")
    parser.add_argument("--rounds", type=int, default=3, help="timed passes over the query pool")
    parser.add_argument("--limit", type=int, default=None, help="use only the first N vectors")
    parser.add_argument("--backends", default="flat,usearch,sqlite-vec", help="comma separated subset")
    parser.add_argument("--work", default=None, help="scratch folder for the index files (default: temp)")
    parser.add_argument("--out", required=True, help="where to write the JSON report")
    args = parser.parse_args(argv)

    import numpy as np

    from design_kb.vectors import encoder_from

    npz_path = Path(args.vectors)
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    work_root = Path(args.work) if args.work else Path(os.environ.get("TEMP", "/tmp")) / "dkb-bench-ann"
    work_root.mkdir(parents=True, exist_ok=True)

    loaded = np.load(npz_path)
    ids = [str(value) for value in loaded["ids"]]
    matrix = np.ascontiguousarray(loaded["vectors"], dtype=np.float32)
    dim = int(matrix.shape[1])
    if args.limit:
        ids = ids[: args.limit]
        matrix = matrix[: args.limit]
    n = len(ids)
    norms = np.linalg.norm(matrix[:1000], axis=1)
    encoder = encoder_from(args.encoder)

    query_texts = _load_queries([Path(p) for p in args.queries])
    encoded = encoder.encode_queries(query_texts) if query_texts else []
    rng = np.random.RandomState(20261127)
    probe_rows = rng.choice(n, size=min(args.probes, n), replace=False)
    probes = matrix[probe_rows]

    versions = {"python": sys.version.split()[0], "numpy": np.__version__}
    for module_name in ("usearch", "sqlite_vec"):
        try:
            module = __import__(module_name)
            versions[module_name] = getattr(module, "__version__", "?")
        except ImportError:
            versions[module_name] = "not installed"

    report: dict[str, Any] = {
        "vectors": {"source_name": npz_path.name, "n": n, "dim": dim,
                    "unit_norm_range": [float(norms.min()), float(norms.max())]},
        "encoder": encoder.name,
        "queries": len(encoded),
        "probes": len(probes),
        "k": K,
        "candidate_shape": f"max({K}*{CANDIDATE_OVERFETCH}, {CANDIDATE_FLOOR}) then truncate to {K}",
        "recall_note": (
            "Recall@10 vs the exact flat scores; a returned hit counts when its exact "
            "score is above the 10th best positive score or ties it while tied slots "
            "remain, so duplicate passages (exact score ties) do not penalise any backend."
        ),
        "rounds": args.rounds,
        "versions": versions,
        "hardware_acceleration": None,
        "backends": [],
    }
    try:
        from usearch.index import Index

        report["hardware_acceleration"] = str(Index(ndim=dim, metric="cos", dtype="f32").hardware_acceleration)
    except Exception:
        pass

    baseline_rss = _rss_mb()
    rss_now = baseline_rss
    for spec in args.backends.split(","):
        spec = spec.strip()
        if not spec:
            continue
        work = work_root / spec.replace("-", "_")
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True, exist_ok=True)
        print(f"[bench] {spec}: building over {n} x {dim} ...", flush=True)
        record = _bench_backend(
            spec, ids=ids, matrix=matrix, queries=encoded, probes=probes,
            work=work, rounds=args.rounds,
        )
        rss_now = _rss_mb() or rss_now
        record["rss_delta_mb"] = round((rss_now or 0) - (baseline_rss or 0), 1) if baseline_rss else None
        report["backends"].append(record)
        print(f"[bench] {spec}: {json.dumps(record)}", flush=True)

    out_path.write_text(json.dumps(report, indent=2), encoding="utf-8")

    # Console table
    print(f"\nn={n} dim={dim} queries={len(encoded)} probes={len(probes)} k={K}")
    header = f"{'backend':<12}{'build_s':>9}{'size_mb':>9}{'R@10q':>8}{'R@10p':>8}{'p50_ms':>9}{'p95_ms':>9}{'open_s':>8}{'rss_mb':>8}"
    print(header)
    for record in report["backends"]:
        print(
            f"{record['backend']:<12}{record['build_seconds']:>9.3f}"
            f"{record['index_bytes'] / (1024 * 1024):>9.1f}"
            f"{record.get('recall_at10_queries', float('nan')):>8.4f}"
            f"{record.get('recall_at10_probes', float('nan')):>8.4f}"
            f"{record['latency_p50_ms']:>9.3f}{record['latency_p95_ms']:>9.3f}"
            f"{record.get('open_from_disk_seconds', float('nan')):>8.3f}"
            f"{record.get('rss_delta_mb') if record.get('rss_delta_mb') is not None else float('nan'):>8.1f}"
        )
    print(f"\nreport: {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
