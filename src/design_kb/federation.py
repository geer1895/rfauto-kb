"""Read-only multi-library federated search with strict NDA isolation.

Attached libraries are opened strictly in SQLite read-only URI mode so this
module never mutates an attached database or writes sidecar WAL/SHM files into
an attached directory when no active WAL file is present.

Every attached library carries an ``allow_nda`` flag (default ``False``).
When ``allow_nda`` is ``False``, hits whose files belong only to ``nda=1``
roots in that attached library are excluded, and NDA file entries are stripped
from deduplicated hits that also appear in non-NDA roots.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from .search import SearchQuery, hybrid_search
from .store import STATUS_MISSING, Store

_DB_FILENAME = "dkb.sqlite3"


@dataclass(frozen=True)
class AttachedLibrarySpec:
    """Normalized specification for a read-only attached library mount."""

    name: str
    path: Path
    allow_nda: bool = False
    enabled: bool = True


def _coerce_spec(spec: Any) -> AttachedLibrarySpec:
    from .config import _coerce_bool

    if isinstance(spec, AttachedLibrarySpec):
        return spec
    if isinstance(spec, dict):
        name = str(spec.get("name") or spec.get("alias") or "").strip()
        raw_path = spec.get("path", "")
        allow_nda = _coerce_bool(
            f"attached_libraries.{name or 'attached'}.allow_nda", spec.get("allow_nda", False)
        )
        enabled = _coerce_bool(
            f"attached_libraries.{name or 'attached'}.enabled", spec.get("enabled", True)
        )
        return AttachedLibrarySpec(
            name=name or Path(str(raw_path)).name or "attached",
            path=Path(str(raw_path)),
            allow_nda=allow_nda,
            enabled=enabled,
        )
    name = str(getattr(spec, "name", "") or getattr(spec, "alias", "")).strip()
    raw_path = getattr(spec, "path", "")
    allow_nda = _coerce_bool(
        f"attached_libraries.{name or 'attached'}.allow_nda", getattr(spec, "allow_nda", False)
    )
    enabled = _coerce_bool(
        f"attached_libraries.{name or 'attached'}.enabled", getattr(spec, "enabled", True)
    )
    return AttachedLibrarySpec(
        name=name or Path(str(raw_path)).name or "attached",
        path=Path(str(raw_path)),
        allow_nda=allow_nda,
        enabled=enabled,
    )


def _resolve_db_path(raw_path: Path) -> Path:
    if raw_path.is_dir():
        return raw_path / _DB_FILENAME
    if raw_path.suffix == "" and not raw_path.exists():
        return raw_path / _DB_FILENAME
    return raw_path


def _open_readonly_store(db_path: Path) -> Store:
    """Open an attached SQLite database strictly read-only.

    Uses ``?mode=ro&immutable=1`` when no non-empty ``-wal`` sidecar exists so
    SQLite never creates ``-wal``/``-shm`` files in an attached directory. When
    a non-empty ``-wal`` file is present, uses ``?mode=ro`` so committed WAL
    frames are visible.
    """
    resolved = db_path.resolve()
    wal_path = Path(f"{resolved}-wal")
    has_wal = wal_path.is_file() and wal_path.stat().st_size > 0
    uri = f"{resolved.as_uri()}?mode=ro" if has_wal else f"{resolved.as_uri()}?mode=ro&immutable=1"
    conn = sqlite3.connect(uri, uri=True, check_same_thread=True, timeout=10)
    try:
        conn.execute("PRAGMA query_only = ON")
    except sqlite3.Error:
        pass
    return Store(conn, readonly=True)


def _validate_library_schema(store: Store) -> None:
    tables = {
        str(row[0])
        for row in store.conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }
    required = {"assets", "files", "roots"}
    missing = required - tables
    if missing:
        raise ValueError(f"attached database missing required tables: {sorted(missing)}")


def _sha_map_for_assets(store: Store, asset_ids: Sequence[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    ids = [str(aid) for aid in asset_ids if aid]
    for start in range(0, len(ids), 400):
        chunk = ids[start : start + 400]
        marks = ",".join("?" * len(chunk))
        for row in store.conn.execute(
            "SELECT fa.asset_id, f.content_sha256 "
            "FROM file_assets fa "
            "JOIN files f ON f.file_id = fa.file_id "
            f"WHERE fa.asset_id IN ({marks}) AND f.status != ? "
            "AND f.content_sha256 IS NOT NULL AND f.content_sha256 != '' "
            "ORDER BY f.rel_path",
            (*chunk, STATUS_MISSING),
        ):
            out.setdefault(str(row["asset_id"]), str(row["content_sha256"]))
    return out


def _dedup_key(hit: dict[str, Any], sha_by_id: dict[str, str]) -> tuple[str, ...]:
    aid = str(hit.get("asset_id") or "")
    sha = str(hit.get("content_sha256") or sha_by_id.get(aid) or "")
    locator = str(hit.get("locator") or "")
    if sha:
        return ("sha", sha, locator)
    return ("asset_id", aid)


def list_attached_libraries(config: Any) -> dict[str, Any]:
    """Inspect ``config.attached_libraries`` read-only and report availability."""
    raw_specs = getattr(config, "attached_libraries", None) or []
    entries: list[dict[str, Any]] = []
    for raw in raw_specs:
        spec = _coerce_spec(raw)
        db_path = _resolve_db_path(spec.path)
        entry: dict[str, Any] = {
            "alias": spec.name,
            "path": str(spec.path),
            "available": False,
            "allow_nda": spec.allow_nda,
            "enabled": spec.enabled,
            "asset_count": 0,
            "nda_roots_count": 0,
            "error": None,
        }
        if not db_path.is_file():
            entry["error"] = f"database not found: {db_path.name}"
            entries.append(entry)
            continue
        store: Store | None = None
        try:
            store = _open_readonly_store(db_path)
            _validate_library_schema(store)
            asset_count = int(
                store.conn.execute("SELECT COUNT(*) FROM assets").fetchone()[0]
            )
            nda_count = int(
                store.conn.execute("SELECT COUNT(*) FROM roots WHERE nda != 0").fetchone()[0]
            )
            entry["available"] = True
            entry["asset_count"] = asset_count
            entry["nda_roots_count"] = nda_count
        except Exception as exc:
            entry["error"] = str(exc)
        finally:
            if store is not None:
                store.close()
        entries.append(entry)

    return {
        "libraries": entries,
        "count": len(entries),
        "available_count": sum(1 for item in entries if item["available"]),
    }


def _filter_nda_hits(
    hits: list[dict[str, Any]],
    nda_roots: set[str],
) -> list[dict[str, Any]]:
    """Strip NDA file entries and drop hits whose files are solely in NDA roots."""
    if not nda_roots:
        return hits
    kept: list[dict[str, Any]] = []
    for hit in hits:
        files = hit.get("files") or []
        if not files:
            continue
        non_nda_files = [
            f for f in files if str(f.get("root") or "") not in nda_roots
        ]
        if not non_nda_files:
            continue
        item = dict(hit)
        item["files"] = non_nda_files
        kept.append(item)
    return kept


def federated_search(
    primary_store: Store,
    query: SearchQuery,
    attached_specs: Sequence[Any],
    *,
    mode: str = "auto",
    limit: int = 20,
    rrf_k: int = 60,
    encoder: Any = None,
    reranker: Any = None,
    expand: bool = True,
) -> dict[str, Any]:
    """Run read-only federated search across primary and attached libraries.

    Merges ranked lists with Reciprocal Rank Fusion (``1 / (rrf_k + rank)``),
    deduplicating hits by ``(content_sha256, locator)`` when available else
    ``asset_id``, while preserving provenance in ``also_in``.
    """
    effective_limit = max(int(limit), 0)
    pool_limit = max(effective_limit + max(int(query.offset), 0), int(query.limit), 20)
    base_q = replace(query, limit=pool_limit, offset=0)

    errors: list[dict[str, str]] = []
    lib_summaries: list[dict[str, Any]] = []
    # List of (alias, role, hits, sha_map)
    ranked_lists: list[tuple[str, str, list[dict[str, Any]], dict[str, str]]] = []

    # 1. Search primary store first.
    primary_hits, primary_total = hybrid_search(
        primary_store,
        base_q,
        encoder=encoder,
        reranker=reranker,
        mode=mode,
        expand=expand,
    )
    tagged_primary: list[dict[str, Any]] = []
    for hit in primary_hits:
        item = dict(hit)
        item["library_alias"] = "primary"
        item["library_role"] = "primary"
        tagged_primary.append(item)
    primary_sha = _sha_map_for_assets(
        primary_store, [str(h.get("asset_id") or "") for h in tagged_primary]
    )
    ranked_lists.append(("primary", "primary", tagged_primary, primary_sha))
    lib_summaries.append({
        "alias": "primary",
        "role": "primary",
        "available": True,
        "allow_nda": True,
        "hit_count": len(tagged_primary),
        "total": primary_total,
        "error": None,
    })

    # 2. Search each enabled attached library read-only with NDA isolation.
    for raw in attached_specs:
        spec = _coerce_spec(raw)
        if not spec.enabled:
            lib_summaries.append({
                "alias": spec.name,
                "role": "attached",
                "available": False,
                "enabled": False,
                "allow_nda": spec.allow_nda,
                "hit_count": 0,
                "total": 0,
                "error": "disabled",
            })
            continue

        db_path = _resolve_db_path(spec.path)
        if not db_path.is_file():
            err_msg = f"database not found: {db_path.name}"
            errors.append({"alias": spec.name, "error": err_msg})
            lib_summaries.append({
                "alias": spec.name,
                "role": "attached",
                "available": False,
                "enabled": True,
                "allow_nda": spec.allow_nda,
                "hit_count": 0,
                "total": 0,
                "error": err_msg,
            })
            continue

        att_store: Store | None = None
        try:
            att_store = _open_readonly_store(db_path)
            _validate_library_schema(att_store)
            roots_rows = att_store.conn.execute(
                "SELECT name, nda FROM roots"
            ).fetchall()
            nda_roots = {str(r["name"]) for r in roots_rows if r["nda"]}
            non_nda_roots = [str(r["name"]) for r in roots_rows if not r["nda"]]

            att_q = replace(base_q, exclude_nda=not spec.allow_nda)
            skip_search = False
            if not spec.allow_nda:
                if query.roots:
                    allowed = [r for r in query.roots if r not in nda_roots]
                    if not allowed:
                        skip_search = True
                    else:
                        att_q = replace(att_q, roots=allowed)
                elif not non_nda_roots:
                    skip_search = True
                else:
                    att_q = replace(att_q, roots=non_nda_roots)

            if skip_search:
                tagged_att: list[dict[str, Any]] = []
                att_total = 0
                att_sha: dict[str, str] = {}
            else:
                att_hits, att_total = hybrid_search(
                    att_store,
                    att_q,
                    encoder=encoder,
                    reranker=reranker,
                    mode=mode,
                    expand=expand,
                )
                if not spec.allow_nda and nda_roots:
                    att_hits = _filter_nda_hits(att_hits, nda_roots)
                    att_total = len(att_hits)
                tagged_att = []
                for hit in att_hits:
                    item = dict(hit)
                    item["library_alias"] = spec.name
                    item["library_role"] = "attached"
                    tagged_att.append(item)
                att_sha = _sha_map_for_assets(
                    att_store, [str(h.get("asset_id") or "") for h in tagged_att]
                )

            ranked_lists.append((spec.name, "attached", tagged_att, att_sha))
            lib_summaries.append({
                "alias": spec.name,
                "role": "attached",
                "available": True,
                "enabled": True,
                "allow_nda": spec.allow_nda,
                "hit_count": len(tagged_att),
                "total": att_total,
                "error": None,
            })
        except Exception as exc:
            err_msg = str(exc)
            errors.append({"alias": spec.name, "error": err_msg})
            lib_summaries.append({
                "alias": spec.name,
                "role": "attached",
                "available": False,
                "enabled": True,
                "allow_nda": spec.allow_nda,
                "hit_count": 0,
                "total": 0,
                "error": err_msg,
            })
        finally:
            if att_store is not None:
                att_store.close()

    # 3. Reciprocal Rank Fusion + cross-library deduplication.
    k = max(int(rrf_k), 1)
    fused_scores: dict[tuple[str, ...], float] = {}
    reps: dict[tuple[str, ...], dict[str, Any]] = {}
    also_in: dict[tuple[str, ...], list[dict[str, Any]]] = {}

    for alias, role, hits, sha_map in ranked_lists:
        seen_in_lib: set[tuple[str, ...]] = set()
        for rank, hit in enumerate(hits, start=1):
            key = _dedup_key(hit, sha_map)
            if key in seen_in_lib:
                continue
            seen_in_lib.add(key)
            fused_scores[key] = fused_scores.get(key, 0.0) + (1.0 / (k + rank))
            if key not in reps:
                reps[key] = dict(hit)
                also_in[key] = []
            else:
                also_in[key].append({
                    "library_alias": alias,
                    "library_role": role,
                    "asset_id": hit.get("asset_id"),
                    "rank": rank,
                })

    ordered_keys = sorted(
        fused_scores,
        key=lambda key: (
            -fused_scores[key],
            0 if reps[key].get("library_role") == "primary" else 1,
            str(reps[key].get("asset_id") or ""),
        ),
    )

    total_unique = len(ordered_keys)
    start = max(int(query.offset), 0)
    end = start + effective_limit
    page_keys = ordered_keys[start:end]

    fused_hits: list[dict[str, Any]] = []
    for key in page_keys:
        item = dict(reps[key])
        item["score"] = round(fused_scores[key], 6)
        item["rrf_score"] = round(fused_scores[key], 6)
        if also_in[key]:
            item["also_in"] = also_in[key]
        fused_hits.append(item)

    return {
        "hits": fused_hits,
        "total": total_unique,
        "libraries": lib_summaries,
        "federated": True,
        "errors": errors,
    }


def get_sync_cursor(store: Store, peer_id: str) -> dict[str, Any] | None:
    """Return the persisted ``pack_sync_cursors`` watermark row for ``peer_id``, if any."""
    try:
        row = store.conn.execute(
            """
            SELECT peer_id, last_exported_cursor, last_imported_cursor, last_sync_at, policy, stats_json
            FROM pack_sync_cursors
            WHERE peer_id = ?
            """,
            (str(peer_id).strip(),),
        ).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    import json

    try:
        stats = json.loads(row["stats_json"] or "{}")
    except (ValueError, TypeError):
        stats = {}
    return {
        "peer_id": str(row["peer_id"]),
        "last_exported_cursor": str(row["last_exported_cursor"]),
        "last_imported_cursor": str(row["last_imported_cursor"]),
        "last_sync_at": str(row["last_sync_at"]),
        "policy": str(row["policy"]),
        "stats": stats,
    }


def sync_federated_pack(
    primary_store: Store,
    peer_path: str | Path,
    *,
    peer_id: str,
    policy: str = "prefer_verified_higher_lcb",
    dry_run: bool = False,
    allow_nda: bool = False,
    templates: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Incrementally sync a peer library into ``primary_store`` via ``.rfkb-pack v3``.

    Opens the peer strictly read-only (``?mode=ro&immutable=1`` when no active WAL
    exists), enforces ``allow_nda=False`` hard exclusion by default, exports an
    incremental ``dkb.pack.v3`` bundle from the persisted ``pack_sync_cursors``
    watermark, imports it with deterministic conflict resolution, and updates the
    cursor watermark atomically.
    """
    import tempfile

    from .pack import SCHEMA_V3, export_pack, import_pack

    if allow_nda:
        raise ValueError("federated pack sync forbids allow_nda=True; NDA roots remain isolated")

    pid = str(peer_id).strip()
    if not pid:
        raise ValueError("peer_id must not be empty")

    db_path = _resolve_db_path(Path(peer_path))
    if not db_path.is_file():
        raise FileNotFoundError(f"peer database not found: {db_path.name}")

    prev = get_sync_cursor(primary_store, pid)
    cursor_before = str(prev["last_imported_cursor"]) if prev else ""

    peer_store = _open_readonly_store(db_path)
    try:
        _validate_library_schema(peer_store)
        with tempfile.TemporaryDirectory(prefix="dkb_fedsync_") as tmpdir:
            pack_file = Path(tmpdir) / "incremental.rfkb-pack"
            exp = export_pack(
                peer_store,
                pack_file,
                templates=templates,
                schema=SCHEMA_V3,
                since_cursor=cursor_before or None,
                include_imported_projections=True,
                nda_attestation=True,
            )
            imp = import_pack(
                primary_store,
                pack_file,
                dry_run=dry_run,
                merge_policy=policy,
                peer_id=pid,
            )
    finally:
        peer_store.close()

    return {
        "ok": True,
        "peer_id": pid,
        "policy": policy,
        "dry_run": bool(dry_run),
        "read_only_peer": True,
        "nda_excluded": True,
        "schema": SCHEMA_V3,
        "cursor_before": cursor_before,
        "cursor_after": imp["next_cursor"],
        "exported_counts": exp["counts"],
        "pack_sha256": imp["pack_sha256"],
        "rules_imported": imp["rules_imported"],
        "rules_skipped": imp["rules_skipped"],
        "notes_imported": imp["notes_imported"],
        "notes_skipped": imp["notes_skipped"],
        "notes_superseded": imp["notes_superseded"],
        "priors_imported": imp["priors_imported"],
        "waveform_features_imported": imp["waveform_features_imported"],
        "hypergraph_imported": imp["hypergraph_imported"],
        "conflicts": imp["conflicts"],
        "conflict_count": imp["conflict_count"],
        "idempotent_replay": (
            imp["rules_imported"] == 0
            and imp["notes_imported"] == 0
            and imp["priors_imported"] == 0
            and imp["waveform_features_imported"] == 0
            and imp["hypergraph_imported"] == 0
        ),
    }
