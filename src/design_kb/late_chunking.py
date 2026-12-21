"""Late chunking: pool contextualized token vectors over asset character spans.

Runs in a separate vector namespace (``<encoder>:late`` by default) so live
dense vectors, ``assets.text``, and ``assets_fts`` are never mutated.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from .store import Store, embed_text
from .vector_index import invalidate_index
from .vectors import _encode_passages, _unit

_SEPARATOR = "\n\n"


def _encoder_key(encoder: Any, namespace: str) -> str:
    ns = (namespace or "").strip()
    if ns in ("", "live"):
        return str(encoder.name)
    return f"{encoder.name}:{ns}"


def _mean_pool_normalized(vectors: Sequence[Sequence[float]]) -> list[float]:
    if not vectors:
        return []
    try:
        import numpy as np
    except ImportError:
        np = None  # type: ignore[assignment]
    if np is not None:
        mat = np.asarray(vectors, dtype=np.float32)
        pooled = np.mean(mat, axis=0)
        norm = float(np.linalg.norm(pooled))
        if norm > 0.0:
            pooled = pooled / norm
        return pooled.tolist()

    dim = len(vectors[0])
    acc = [0.0] * dim
    for vec in vectors:
        for idx, val in enumerate(vec):
            acc[idx] += float(val)
    scale = 1.0 / len(vectors)
    return _unit([val * scale for val in acc])


def _doc_header(rows: Sequence[Any], max_chars: int = 240) -> tuple[str, str]:
    """Choose the best same-file overview header ``(header_asset_id, header_text)``."""
    for row in rows:
        if row["kind"] == "document":
            block = " ".join(embed_text(row["title"] or "", row["text"] or "").split())
            if block:
                return str(row["asset_id"]), block[:max_chars]
    for row in rows:
        block = " ".join(embed_text(row["title"] or "", row["text"] or "").split())
        if block:
            return str(row["asset_id"]), block[:max_chars]
    return "", ""


def late_chunk_file(
    store: Store,
    file_id: str,
    encoder: Any,
    *,
    max_tokens: int = 4096,
    kinds: tuple[str, ...] = ("section", "table"),
    namespace: str = "late",
    max_asset_chars: int = 600,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Compute contextualized vectors for a file's short assets without mutating ``assets``."""
    encoder_key = _encoder_key(encoder, namespace)
    rows = store.conn.execute(
        "SELECT a.asset_id, a.kind, a.title, a.text, fa.ordinal "
        "FROM file_assets fa "
        "JOIN assets a ON a.asset_id = fa.asset_id "
        "WHERE fa.file_id = ? "
        "ORDER BY fa.ordinal ASC, a.asset_id ASC",
        (str(file_id),),
    ).fetchall()
    if not rows:
        return {
            "file_id": str(file_id),
            "namespace": namespace,
            "encoder_key": encoder_key,
            "mode": "empty",
            "assets_total": 0,
            "assets_eligible": 0,
            "assets_pooled": 0,
            "assets_skipped": 0,
            "dry_run": dry_run,
        }

    parts: list[str] = []
    spans: list[tuple[Any, int, int, str]] = []
    cursor = 0
    for row in rows:
        block = embed_text(row["title"] or "", row["text"] or "")
        if parts:
            cursor += len(_SEPARATOR)
        start_char = cursor
        parts.append(block)
        end_char = start_char + len(block)
        cursor = end_char
        spans.append((row, start_char, end_char, block))
    full_text = _SEPARATOR.join(parts)

    kind_set = frozenset(kinds)
    eligible = [
        (row, start_char, end_char, block)
        for row, start_char, end_char, block in spans
        if row["kind"] in kind_set
        and len(row["text"] or "") <= max_asset_chars
        and block.strip()
    ]
    if not eligible:
        return {
            "file_id": str(file_id),
            "namespace": namespace,
            "encoder_key": encoder_key,
            "mode": "none_eligible",
            "assets_total": len(rows),
            "assets_eligible": 0,
            "assets_pooled": 0,
            "assets_skipped": 0,
            "dry_run": dry_run,
        }

    token_fn = getattr(encoder, "encode_token_embeddings", None)
    offsets: list[tuple[int, int]] | None = None
    token_vecs: list[list[float]] | None = None
    mode = "contextual_window"
    if callable(token_fn):
        try:
            offsets, token_vecs = token_fn(full_text, max_length=max_tokens)
            if offsets and token_vecs and len(offsets) == len(token_vecs):
                mode = "late_chunking"
            else:
                offsets, token_vecs = None, None
        except (RuntimeError, NotImplementedError):
            offsets, token_vecs = None, None

    pooled_count = 0
    skipped_count = 0
    fallback_items: list[tuple[str, str]] = []

    if mode == "late_chunking" and offsets is not None and token_vecs is not None:
        for row, start_char, end_char, block in eligible:
            selected = [
                vec
                for (off_s, off_e), vec in zip(offsets, token_vecs, strict=True)
                if off_e > off_s and off_e > start_char and off_s < end_char
            ]
            if not selected:
                fallback_items.append((str(row["asset_id"]), block))
                continue
            pooled = _mean_pool_normalized(selected)
            if not dry_run:
                store.set_vector(str(row["asset_id"]), encoder_key, pooled)
            pooled_count += 1
    else:
        fallback_items = [(str(row["asset_id"]), block) for row, _s, _e, block in eligible]

    if fallback_items:
        header_id, header_text = _doc_header(rows)
        ctx_texts = [
            f"{header_text}\n{block}" if (header_text and aid != header_id) else block
            for aid, block in fallback_items
        ]
        vecs = _encode_passages(encoder, ctx_texts)
        for (aid, _block), vec in zip(fallback_items, vecs, strict=True):
            if not vec:
                skipped_count += 1
                continue
            if not dry_run:
                store.set_vector(aid, encoder_key, _unit([float(v) for v in vec]))
            pooled_count += 1

    if not dry_run and pooled_count > 0:
        store.commit()
        invalidate_index(store, encoder_key)

    return {
        "file_id": str(file_id),
        "namespace": namespace,
        "encoder_key": encoder_key,
        "mode": mode,
        "assets_total": len(rows),
        "assets_eligible": len(eligible),
        "assets_pooled": pooled_count,
        "assets_skipped": skipped_count,
        "dry_run": dry_run,
    }


def late_chunk_library(
    store: Store,
    encoder: Any,
    *,
    limit_files: int | None = None,
    max_siblings_per_file: int = 40,
    namespace: str = "late",
    dry_run: bool = False,
) -> dict[str, Any]:
    """Run late chunking across library files, skipping mega-index files (P-112)."""
    encoder_key = _encoder_key(encoder, namespace)
    file_rows = store.conn.execute(
        "SELECT file_id, COUNT(*) AS n_assets FROM file_assets "
        "GROUP BY file_id ORDER BY file_id ASC"
    ).fetchall()
    files_processed = 0
    files_skipped_mega = 0
    assets_pooled = 0

    for row in file_rows:
        if limit_files is not None and files_processed >= int(limit_files):
            break
        n_assets = int(row["n_assets"])
        if n_assets > int(max_siblings_per_file):
            files_skipped_mega += 1
            continue
        res = late_chunk_file(
            store,
            str(row["file_id"]),
            encoder,
            namespace=namespace,
            dry_run=dry_run,
        )
        files_processed += 1
        assets_pooled += int(res["assets_pooled"])

    return {
        "namespace": namespace,
        "encoder_key": encoder_key,
        "files_processed": files_processed,
        "files_skipped_mega": files_skipped_mega,
        "assets_pooled": assets_pooled,
        "dry_run": dry_run,
    }
