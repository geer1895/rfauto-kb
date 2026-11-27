"""Benchmark near-duplicate detection on an exported slice of a library (measurement only).

Loads a JSON-lines sample (``texts.jsonl`` with ``{asset_id, kind, text}``,
``paths.jsonl`` with ``{asset_id, root, rel_path, status}``) into a temporary
Store, runs :func:`design_kb.dedup.find_duplicates` once per requested
similarity, and prints time, peak traced memory and the statistics of what was
found. Nothing here runs against a real library home; the Store lives in a
temporary folder.

Usage::

    python benchmarks/dedup/bench_dedup.py TEXTS.jsonl PATHS.jsonl [--similarity F ...] [--keep]

Peak memory comes from ``tracemalloc``, which sees Python allocations only;
the SQLite page cache sits outside it, so the process total is somewhat
higher. Paths of single clusters are not printed unless ``--show-paths N`` is
given, and the script is meant for measuring: it writes nothing but the
temporary Store.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
import time
import tracemalloc
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from design_kb.dedup import find_duplicates  # noqa: E402
from design_kb.store import Store, file_id_for, utcnow  # noqa: E402


def build_store(store: Store, texts_path: Path, paths_path: Path, progress_every: int = 20_000) -> None:
    """Load the exported sample into the temporary store, in one transaction."""
    conn = store.conn
    conn.execute("BEGIN")
    roots: set[str] = set()
    pending: list[tuple[str, str]] = []  # (file_id, root_id) not yet inserted
    file_rows: list[tuple] = []
    link_rows: list[tuple] = []
    seen_files: set[str] = set()
    now = utcnow()
    started = time.monotonic()

    def flush_files() -> None:
        if not pending:
            return
        for root_id in {root_id for _file_id, root_id in pending}:
            if root_id not in roots:
                roots.add(root_id)
                conn.execute(
                    "INSERT OR IGNORE INTO roots (id, name, path, nda, options_json, added_at) "
                    "VALUES (?, ?, ?, 0, '{}', ?)",
                    (root_id, root_id, f"/bench/{root_id}", now),
                )
        conn.executemany(
            "INSERT OR IGNORE INTO files (file_id, root_id, rel_path, name, ext, size, mtime_ns, "
            "content_sha256, container, depth, status, n_assets, scanned_at) "
            "VALUES (?, ?, ?, ?, ?, 0, 0, NULL, ?, 0, 'ok', 0, ?)",
            file_rows,
        )
        conn.executemany(
            "INSERT OR IGNORE INTO file_assets (file_id, asset_id, ordinal, parent_asset_id) "
            "VALUES (?, ?, 0, NULL)",
            link_rows,
        )
        pending.clear()
        file_rows.clear()
        link_rows.clear()

    with open(paths_path, encoding="utf-8") as handle:
        for count, line in enumerate(handle, 1):
            row = json.loads(line)
            if row.get("status") == "missing":
                continue
            root_id = str(row["root"])
            rel_path = str(row["rel_path"])
            file_id = file_id_for(root_id, rel_path)
            if file_id not in seen_files:
                seen_files.add(file_id)
                member = "#" in rel_path
                container = rel_path.split("#", 1)[0] if member else None
                name = rel_path.rsplit("/", 1)[-1].rsplit("#", 1)[-1]
                ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
                pending.append((file_id, root_id))
                file_rows.append((file_id, root_id, rel_path, name, ext, container, now))
            link_rows.append((file_id, str(row["asset_id"])))
            if count % progress_every == 0:
                flush_files()
                print(f"  paths: {count:,}", file=sys.stderr, flush=True)
    flush_files()
    print(f"paths loaded in {time.monotonic() - started:.1f} s", file=sys.stderr, flush=True)

    started = time.monotonic()

    def asset_rows() -> list[tuple]:
        rows: list[tuple] = []
        with open(texts_path, encoding="utf-8") as handle:
            for count, line in enumerate(handle, 1):
                row = json.loads(line)
                rows.append(
                    (str(row["asset_id"]), str(row["kind"]), str(row.get("text") or ""))
                )
                if count % progress_every == 0:
                    print(f"  texts: {count:,}", file=sys.stderr, flush=True)
        return rows

    conn.executemany(
        "INSERT OR IGNORE INTO assets (asset_id, kind, title, text, fields_json, tags_json, "
        "locator, level, method, evidence_json, created_at) "
        "VALUES (?, ?, '', ?, '{}', '[]', '', 1, 'deterministic', '{}', ?)",
        ((asset_id, kind, text, now) for asset_id, kind, text in asset_rows()),
    )
    conn.commit()
    print(f"texts loaded in {time.monotonic() - started:.1f} s", file=sys.stderr, flush=True)


def run_once(store: Store, similarity: float, min_chars: int) -> dict:
    def progress(event: str, done: int, total: int) -> None:
        print(f"  [{similarity}] {event}: {done:,}/{total:,}", file=sys.stderr, flush=True)

    tracemalloc.start()
    started = time.monotonic()
    report = find_duplicates(store, similarity=similarity, min_chars=min_chars, progress=progress)
    elapsed = time.monotonic() - started
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()

    by_method: Counter = Counter()
    by_kind: Counter = Counter()
    similarities: list[float] = []
    for cluster in report.clusters:
        for member in cluster.members[1:]:
            by_method[str(member["method"])] += 1
            by_kind[cluster.kind] += 1
            similarities.append(float(member["similarity"]))
    canonical_class = Counter(cluster.members[0]["location_class"] for cluster in report.clusters)
    class_names = {0: "established", 1: "ordinary", 2: "generated"}
    sizes = sorted((len(c.members) for c in report.clusters), reverse=True)
    top = []
    for cluster in sorted(report.clusters, key=lambda c: -len(c.members))[:5]:
        methods = Counter(str(m["method"]) for m in cluster.members[1:])
        top.append(
            f"kind {cluster.kind}: {len(cluster.members)} members "
            f"(exact {methods.get('exact', 0)}, near {methods.get('near', 0)})"
        )
    return {
        "similarity": similarity,
        "seconds": elapsed,
        "peak_mib": peak / (1 << 20),
        "fingerprinted": report.fingerprinted,
        "skipped_short": report.skipped_short,
        "clusters": len(report.clusters),
        "copies": report.copies,
        "exact": by_method.get("exact", 0),
        "near": by_method.get("near", 0),
        "by_kind": dict(by_kind.most_common()),
        "largest": sizes[:10],
        "top_detail": top,
        "canonical_class": {class_names[k]: v for k, v in sorted(canonical_class.items())},
        "similarity_histogram": dict(Counter(round(s, 2) for s in similarities).most_common()),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("texts", type=Path, help="texts.jsonl (asset_id, kind, text)")
    parser.add_argument("paths", type=Path, help="paths.jsonl (asset_id, root, rel_path, status)")
    parser.add_argument("--similarity", type=float, action="append", default=None,
                        help="run with this threshold; repeatable (default: 0.9 and 0.95)")
    parser.add_argument("--min-chars", type=int, default=200)
    parser.add_argument("--show-paths", type=int, default=0,
                        help="print this many members of the largest clusters (may contain real paths)")
    parser.add_argument("--keep", action="store_true", help="keep the temporary store")
    args = parser.parse_args()
    similarities = args.similarity or [0.9, 0.95]

    tmp = Path(tempfile.mkdtemp(prefix="dkb_bench_dedup_"))
    try:
        store = Store.open(tmp / "bench.sqlite3")
        build_store(store, args.texts, args.paths)
        results = [run_once(store, similarity, args.min_chars) for similarity in similarities]
        store.close()

        print()
        for got in results:
            print(f"similarity {got['similarity']:.2f}  min_chars {args.min_chars:,}")
            print(
                f"  fingerprinted {got['fingerprinted']:,}  skipped as too short {got['skipped_short']:,}"
            )
            print(
                f"  clusters {got['clusters']:,}  copies {got['copies']:,}  "
                f"(exact {got['exact']:,}, near {got['near']:,})"
            )
            print(f"  seconds {got['seconds']:.1f}  peak traced memory {got['peak_mib']:.0f} MiB")
            print(f"  copies by kind: {got['by_kind']}")
            print(f"  largest clusters (members): {got['largest']}")
            for line in got["top_detail"]:
                print(f"    top cluster: {line}")
            print(f"  canonical location class: {got['canonical_class']}")
            print(f"  copy similarity histogram: {got['similarity_histogram']}")
            print()
        if len(results) == 2:
            low, high = results
            print(
                f"threshold 0.9 vs {high['similarity']:.2f}: near copies "
                f"{low['near']:,} -> {high['near']:,}, exact copies unchanged "
                f"({low['exact']:,})"
            )
        if args.show_paths:
            store2 = Store.open(tmp / "bench.sqlite3")
            report = find_duplicates(store2, similarity=similarities[0], min_chars=args.min_chars)
            for cluster in sorted(report.clusters, key=lambda c: -len(c.members))[: args.show_paths]:
                print(f"[{cluster.kind}] {len(cluster.members)} members, canonical {cluster.canonical_id}")
                for member in cluster.members[:6]:
                    print(f"  {'*' if member['canonical'] else ' '} {member.get('root')}/{member.get('rel_path')}")
            store2.close()
    finally:
        if args.keep:
            print(f"temporary store kept at {tmp}")
        else:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
