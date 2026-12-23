"""Pure-stdlib meta-indexer for ``rfauto.physics_factory.v1`` datasets.

Indexes ``dataset_manifest.json``, optional Zarr v3 ``zarr.json`` metadata,
``records_index.jsonl``, and optionally Parquet via lazy ``pyarrow`` import
into existing Schema v15 tables (``roots``, ``files``, ``assets``,
``file_assets``, ``assets_fts``) with zero new mandatory dependencies.

Enforces hard dual-layer ``roots.nda = 1`` exclusion on federated queries and
stamps every derived result with ``derived=True``, ``not_a_solver_result=True``,
and ``is_health_verdict=False``.
"""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from typing import Any

from .causal_graph import nda_asset_ids
from .store import Store, utcnow
from .textutil import token_string

FACTORY_MANIFEST_NAME = "dataset_manifest.json"
FACTORY_ZARR_META_NAME = "zarr.json"
FACTORY_JSONL_NAME = "records_index.jsonl"
FACTORY_PARQUET_NAME = "records_index.parquet"

_LIT_KINDS = frozenset({"paper", "citation", "document", "equation", "formula"})
_PHYS_KINDS = frozenset({"physics_fingerprint", "design_run", "s_param", "eval_point"})


def _read_json_file(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    return obj if isinstance(obj, dict) else None


def _read_jsonl_records(path: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    if not path.is_file():
        return records
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            raw = line.strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw)
            except ValueError:
                continue
            if isinstance(obj, dict):
                records.append(obj)
    return records


def _try_read_parquet_records(path: Path) -> tuple[list[dict[str, Any]], bool]:
    if not path.is_file():
        return [], False
    try:
        import pyarrow.parquet as pq  # type: ignore[import-not-found]
    except Exception:
        return [], False
    try:
        table = pq.read_table(path)
        rows = table.to_pylist()
    except Exception:
        return [], False
    return [r for r in rows if isinstance(r, dict)], True


def _ensure_root(store: Store, *, root_name: str, dataset_dir: Path, nda: bool) -> str:
    row = store.conn.execute("SELECT id FROM roots WHERE name = ?", (root_name,)).fetchone()
    if row is not None:
        rid = str(row[0])
        store.conn.execute(
            "UPDATE roots SET nda = ? WHERE id = ?",
            (1 if nda else 0, rid),
        )
        return rid
    now = utcnow()
    rid = "pf_" + hashlib.sha256(root_name.encode("utf-8")).hexdigest()[:12]
    store.conn.execute(
        "INSERT INTO roots (id, name, path, nda, options_json, added_at) VALUES (?, ?, ?, ?, ?, ?)",
        (
            rid,
            root_name,
            str(dataset_dir.name or root_name),
            1 if nda else 0,
            json.dumps({"source": "physics_factory_v1"}),
            now,
        ),
    )
    return rid


def _finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        fv = float(value)
    except (TypeError, ValueError):
        return None
    return fv if math.isfinite(fv) else None


def index_physics_factory_dataset(
    store: Store,
    dataset_dir: str | Path,
    *,
    root_name: str = "physics_factory",
    nda: bool = False,
) -> dict[str, Any]:
    """Index an ``rfauto.physics_factory.v1`` directory into existing Schema v15 tables."""
    ds_path = Path(dataset_dir)
    if not ds_path.is_dir():
        raise FileNotFoundError(f"physics factory dataset directory not found: {ds_path.name}")

    manifest = _read_json_file(ds_path / FACTORY_MANIFEST_NAME)
    zarr_meta = _read_json_file(ds_path / FACTORY_ZARR_META_NAME)
    records = _read_jsonl_records(ds_path / FACTORY_JSONL_NAME)
    parquet_read = False
    if not records:
        pq_rows, parquet_read = _try_read_parquet_records(ds_path / FACTORY_PARQUET_NAME)
        if pq_rows:
            records = pq_rows
    elif (ds_path / FACTORY_PARQUET_NAME).is_file():
        # Report native parquet availability truthfully without duplicating JSONL rows.
        try:
            import pyarrow.parquet  # type: ignore[import-not-found]  # noqa: F401
            parquet_read = True
        except Exception:
            parquet_read = False

    now = utcnow()
    rid = _ensure_root(store, root_name=root_name, dataset_dir=ds_path, nda=nda)
    n_indexed = 0
    n_skipped = 0

    for idx, rec in enumerate(records):
        rec_id = str(rec.get("record_id") or rec.get("id") or rec.get("asset_id") or f"rec_{idx}")
        tpl = str(rec.get("template") or rec.get("template_family") or "generic_rf")
        title = str(rec.get("title") or f"{tpl} {rec_id}")
        summary = str(rec.get("summary") or rec.get("text") or f"Physics fingerprint for {tpl}")
        sha = str(rec.get("sha256") or "")
        if not sha:
            sha = hashlib.sha256(
                json.dumps(rec, sort_keys=True, ensure_ascii=False, allow_nan=False).encode("utf-8")
            ).hexdigest()
        asset_id = "pf_" + hashlib.sha256(f"{root_name}:{rec_id}:{sha}".encode()).hexdigest()[:16]
        file_id = "pff_" + asset_id

        f_min = _finite_float(rec.get("f_min_ghz"))
        f_max = _finite_float(rec.get("f_max_ghz"))
        freq_center = _finite_float(rec.get("freq_ghz"))
        if f_min is None and freq_center is not None:
            f_min = freq_center
        if f_max is None and freq_center is not None:
            f_max = freq_center

        tags = [str(t) for t in (rec.get("tags") or []) if str(t).strip()]
        if tpl not in tags:
            tags.append(tpl)
        if "physics_factory" not in tags:
            tags.append("physics_factory")

        fields: dict[str, Any] = {
            "source_schema": str((manifest or {}).get("schema_version") or "rfauto.physics_factory.v1"),
            "storage_format": str((manifest or {}).get("storage_format") or ("zarr" if zarr_meta else "jsonl")),
            "record_id": rec_id,
            "template": tpl,
            "sha256": sha,
            "has_zarr_meta": zarr_meta is not None,
            "parquet_native": parquet_read,
            "derived": True,
            "not_a_solver_result": True,
            "is_health_verdict": False,
        }
        if f_min is not None:
            fields["f_min_ghz"] = f_min
        if f_max is not None:
            fields["f_max_ghz"] = f_max
        for extra_k in ("s11_min_db", "il_db", "margin_db", "q_factor", "band", "solver"):
            if extra_k in rec and rec[extra_k] is not None:
                fields[extra_k] = rec[extra_k]

        rel_path = f"{root_name}/{rec_id}.json"
        raw_bytes = json.dumps(fields, sort_keys=True, ensure_ascii=False).encode("utf-8")
        try:
            store.conn.execute(
                """
                INSERT OR REPLACE INTO files (
                    file_id, root_id, rel_path, name, ext, size, mtime_ns,
                    content_sha256, status, n_assets, scanned_at
                ) VALUES (?, ?, ?, ?, '.json', ?, 0, ?, 'ok', 1, ?)
                """,
                (file_id, rid, rel_path, f"{rec_id}.json", len(raw_bytes), sha, now),
            )
            store.conn.execute(
                """
                INSERT OR REPLACE INTO assets (
                    asset_id, kind, title, text, fields_json, tags_json,
                    locator, level, method, evidence_json, created_at
                ) VALUES (?, 'physics_fingerprint', ?, ?, ?, ?, ?, 1, 'physics_factory', ?, ?)
                """,
                (
                    asset_id,
                    title,
                    summary,
                    json.dumps(fields, ensure_ascii=False),
                    json.dumps(tags, ensure_ascii=False),
                    f"record:{rec_id}",
                    json.dumps({"manifest_sha256": (manifest or {}).get("sha256_tree", ""), "has_zarr": zarr_meta is not None}),
                    now,
                ),
            )
            store.conn.execute(
                "INSERT OR REPLACE INTO file_assets (file_id, asset_id, ordinal) VALUES (?, ?, 0)",
                (file_id, asset_id),
            )
            store.conn.execute("DELETE FROM assets_fts WHERE asset_id = ?", (asset_id,))
            store.conn.execute(
                "INSERT INTO assets_fts (asset_id, title, body, tags) VALUES (?, ?, ?, ?)",
                (asset_id, token_string(title), token_string(summary), token_string(" ".join(tags))),
            )
            n_indexed += 1
        except Exception:
            n_skipped += 1

    store.conn.commit()
    return {
        "ok": True,
        "root_name": root_name,
        "nda": bool(nda),
        "dataset_manifest_found": manifest is not None,
        "zarr_meta_found": zarr_meta is not None,
        "parquet_read": parquet_read,
        "manifest_schema": str((manifest or {}).get("schema_version") or ""),
        "storage_format": str((manifest or {}).get("storage_format") or ("zarr" if zarr_meta else "jsonl")),
        "n_indexed": n_indexed,
        "n_skipped": n_skipped,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }


def query_federated_physics_and_literature(
    store: Store,
    *,
    query_text: str = "",
    freq_ghz: float | None = None,
    template: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    """Federated query over physics-factory fingerprints and literature assets.

    Strictly excludes ``roots.nda = 1`` via dual-layer SQL + in-memory checks.
    """
    cap = max(1, min(int(limit), 200))
    blocked = nda_asset_ids(store)
    q_tokens = [tok.lower() for tok in str(query_text or "").split() if tok.strip()]
    tpl_norm = str(template or "").strip().lower()
    f_target = _finite_float(freq_ghz)

    rows = store.conn.execute(
        """
        SELECT a.asset_id, a.kind, a.title, a.text, a.fields_json, a.tags_json
        FROM assets a
        WHERE NOT EXISTS (
            SELECT 1
            FROM file_assets fa
            JOIN files f ON f.file_id = fa.file_id
            JOIN roots r ON r.id = f.root_id
            WHERE fa.asset_id = a.asset_id AND r.nda = 1
        )
        ORDER BY a.asset_id
        """
    ).fetchall()

    total_row = store.conn.execute("SELECT COUNT(*) FROM assets").fetchone()
    total_assets = int(total_row[0]) if total_row else 0
    n_nda_excluded = max(len(blocked), max(0, total_assets - len(rows)))

    physics_hits: list[dict[str, Any]] = []
    literature_hits: list[dict[str, Any]] = []

    for row in rows:
        aid = str(row[0])
        if aid in blocked:
            continue
        kind = str(row[1] or "").strip().lower()
        if kind not in _LIT_KINDS and kind not in _PHYS_KINDS:
            continue
        title = str(row[2] or "")
        text = str(row[3] or "")
        try:
            fields = json.loads(str(row[4] or "{}"))
        except ValueError:
            fields = {}
        if not isinstance(fields, dict):
            fields = {}
        try:
            tags = json.loads(str(row[5] or "[]"))
        except ValueError:
            tags = []
        if not isinstance(tags, list):
            tags = []

        if tpl_norm:
            rec_tpl = str(fields.get("template") or fields.get("template_family") or "").lower()
            if tpl_norm not in rec_tpl and tpl_norm not in " ".join(str(t).lower() for t in tags):
                continue

        if f_target is not None and kind in _PHYS_KINDS:
            f_min = _finite_float(fields.get("f_min_ghz"))
            f_max = _finite_float(fields.get("f_max_ghz"))
            if f_min is not None and f_max is not None:
                lo, hi = min(f_min, f_max), max(f_min, f_max)
                if not (lo * 0.9 <= f_target <= hi * 1.1):
                    continue

        hay = f"{title} {text} {' '.join(str(t) for t in tags)} {fields.get('template', '')}".lower()
        score = sum(1.0 for tok in q_tokens if tok in hay) if q_tokens else 1.0
        if q_tokens and score <= 0.0:
            continue

        item = {
            "asset_id": aid,
            "kind": kind,
            "source_group": "literature" if kind in _LIT_KINDS else "physics_factory",
            "title": title,
            "template": str(fields.get("template") or fields.get("template_family") or ""),
            "score": round(score, 4),
            "f_min_ghz": fields.get("f_min_ghz"),
            "f_max_ghz": fields.get("f_max_ghz"),
            "derived": True,
            "not_a_solver_result": True,
            "is_health_verdict": False,
        }
        if kind in _LIT_KINDS:
            literature_hits.append(item)
        else:
            physics_hits.append(item)

    physics_hits.sort(key=lambda x: (-float(x["score"]), x["asset_id"]))
    literature_hits.sort(key=lambda x: (-float(x["score"]), x["asset_id"]))
    combined = sorted(physics_hits + literature_hits, key=lambda x: (-float(x["score"]), x["asset_id"]))[:cap]
    return {
        "hits": combined,
        "physics_hits": physics_hits[:cap],
        "literature_hits": literature_hits[:cap],
        "n_total": len(physics_hits) + len(literature_hits),
        "n_nda_excluded_assets": n_nda_excluded,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }


__all__ = [
    "FACTORY_JSONL_NAME",
    "FACTORY_MANIFEST_NAME",
    "FACTORY_PARQUET_NAME",
    "FACTORY_ZARR_META_NAME",
    "index_physics_factory_dataset",
    "query_federated_physics_and_literature",
]
