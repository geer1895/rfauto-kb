"""Deterministic context backfill for short section and table assets.

Adds a compact same-file overview ``context_preamble`` to ``fields_json`` and
refreshes only the asset's ``assets_fts`` row so cross-term lexical queries
match short tables and sections. Preserves exact ``asset_id`` values, leaves
``assets.text`` verbatim for citation checks, and never touches ``asset_vectors``.
"""

from __future__ import annotations

import json
from typing import Any

from .store import Store
from .textutil import token_string

_PREAMBLE_MAX_CHARS = 240
_SIBLING_LOCATORS = ("root", "s1", "s2", "p1")


def _clean_line(text: str) -> str:
    """Return the first non-empty line with collapsed whitespace."""
    for line in (text or "").splitlines():
        cleaned = " ".join(line.split())
        if cleaned:
            return cleaned
    return ""


def _build_preamble(siblings: list[tuple[int, str, str]]) -> str:
    """Build a deterministic overview preamble (<=240 chars) from ranked sibling rows."""
    if not siblings:
        return ""
    siblings_sorted = sorted(siblings, key=lambda item: item[0])
    doc_title = ""
    overview_line = ""
    for _prio, sib_title, sib_text in siblings_sorted:
        title_clean = " ".join((sib_title or "").split())
        if not doc_title and title_clean:
            doc_title = title_clean
        line = _clean_line(sib_text)
        if not overview_line and line:
            if not doc_title or line.lower() != doc_title.lower():
                overview_line = line
        if doc_title and overview_line:
            break
    if not overview_line:
        for _prio, _sib_title, sib_text in siblings_sorted:
            line = _clean_line(sib_text)
            if line:
                overview_line = line
                break
    if doc_title and overview_line:
        if overview_line.lower().startswith(doc_title.lower()):
            preamble = overview_line
        elif doc_title.lower() in overview_line.lower():
            preamble = overview_line
        else:
            preamble = f"{doc_title} · {overview_line}"
    else:
        preamble = doc_title or overview_line
    preamble = preamble.strip()
    if len(preamble) > _PREAMBLE_MAX_CHARS:
        preamble = preamble[:_PREAMBLE_MAX_CHARS].rstrip()
    return preamble


def backfill_short_asset_context(
    store: Store,
    *,
    max_text_chars: int = 450,
    max_siblings_per_file: int = 40,
    limit: int | None = None,
    batch_size: int = 250,
) -> dict[str, int]:
    """Backfill ``fields_json.context_preamble`` and refresh ``assets_fts`` for short sections/tables.

    Skips mega-index files whose total asset count exceeds ``max_siblings_per_file`` so
    shared navigation headers are never copied onto hundreds of unrelated micro-tables.
    Returns ``{"scanned": ..., "updated": ..., "skipped": ...}``.
    """
    if limit is not None and limit <= 0:
        return {"scanned": 0, "updated": 0, "skipped": 0}
    step = max(int(batch_size), 1)
    query_sql = (
        "SELECT a.asset_id, a.kind, a.title, a.text, a.fields_json, a.tags_json "
        "FROM assets a "
        "WHERE a.kind IN ('section', 'table') "
        "  AND length(a.text) <= ? "
        "  AND json_extract(a.fields_json, '$.context_preamble') IS NULL "
        "ORDER BY a.asset_id"
    )
    params: list[Any] = [int(max_text_chars)]
    if limit is not None:
        query_sql += " LIMIT ?"
        params.append(int(limit))

    rows = store.conn.execute(query_sql, params).fetchall()
    scanned = len(rows)
    if scanned == 0:
        return {"scanned": 0, "updated": 0, "skipped": 0}

    updated = 0
    skipped = 0
    pending_since_commit = 0
    loc_marks = ",".join("?" * len(_SIBLING_LOCATORS))

    for start in range(0, scanned, 400):
        chunk_rows = rows[start : start + 400]
        chunk_ids = [str(r["asset_id"]) for r in chunk_rows]
        id_marks = ",".join("?" * len(chunk_ids))

        # Skip assets belonging to mega-index files (> max_siblings_per_file assets).
        mega_skip_ids: set[str] = set()
        if max_siblings_per_file > 0:
            fa_rows = store.conn.execute(
                f"SELECT asset_id, file_id FROM file_assets WHERE asset_id IN ({id_marks})",
                chunk_ids,
            ).fetchall()
            file_ids = list({str(r["file_id"]) for r in fa_rows})
            if file_ids:
                f_marks = ",".join("?" * len(file_ids))
                counts = {
                    str(r["file_id"]): int(r["cnt"])
                    for r in store.conn.execute(
                        f"SELECT file_id, COUNT(*) AS cnt FROM file_assets "
                        f"WHERE file_id IN ({f_marks}) GROUP BY file_id",
                        file_ids,
                    ).fetchall()
                }
                for r in fa_rows:
                    if counts.get(str(r["file_id"]), 0) > max_siblings_per_file:
                        mega_skip_ids.add(str(r["asset_id"]))

        sib_rows = store.conn.execute(
            f"SELECT fa_c.asset_id AS cand_id, a_s.kind AS sib_kind, a_s.locator AS sib_loc, "
            f"a_s.title AS sib_title, a_s.text AS sib_text, fa_s.ordinal AS sib_ord "
            f"FROM file_assets fa_c "
            f"JOIN file_assets fa_s ON fa_s.file_id = fa_c.file_id AND fa_s.asset_id != fa_c.asset_id "
            f"JOIN assets a_s ON a_s.asset_id = fa_s.asset_id "
            f"WHERE fa_c.asset_id IN ({id_marks}) "
            f"  AND (a_s.kind = 'document' OR a_s.locator IN ({loc_marks}))",
            (*chunk_ids, *_SIBLING_LOCATORS),
        ).fetchall()

        siblings_by_id: dict[str, list[tuple[int, str, str]]] = {}
        for srow in sib_rows:
            cid = str(srow["cand_id"])
            skind = srow["sib_kind"] or ""
            sloc = (srow["sib_loc"] or "").lower()
            sord = int(srow["sib_ord"]) if srow["sib_ord"] is not None else 999
            if skind == "document":
                prio = 0
            elif sloc in ("root", "s1", "p1"):
                prio = 1 + min(sord, 10)
            else:
                prio = 20 + min(sord, 10)
            siblings_by_id.setdefault(cid, []).append(
                (prio, srow["sib_title"] or "", srow["sib_text"] or "")
            )

        for row in chunk_rows:
            aid = str(row["asset_id"])
            if aid in mega_skip_ids:
                skipped += 1
                continue
            title = row["title"] or ""
            text = row["text"] or ""
            preamble = _build_preamble(siblings_by_id.get(aid, []))
            if not preamble:
                skipped += 1
                continue
            own_low = f"{title}\n{text}".lower()
            if preamble.lower() in own_low:
                skipped += 1
                continue
            try:
                fields = json.loads(row["fields_json"] or "{}")
            except (TypeError, ValueError):
                skipped += 1
                continue
            if not isinstance(fields, dict):
                skipped += 1
                continue
            try:
                tags = json.loads(row["tags_json"] or "[]")
            except (TypeError, ValueError):
                tags = []
            if not isinstance(tags, list):
                tags = []

            fields["context_preamble"] = preamble
            new_fields_json = json.dumps(fields, ensure_ascii=False, default=str)
            store.conn.execute(
                "UPDATE assets SET fields_json = ? WHERE asset_id = ?",
                (new_fields_json, aid),
            )
            store.fts_remove(aid)
            store.fts_add(
                aid,
                token_string(title),
                token_string(f"{preamble}\n{text}"),
                token_string(" ".join(str(t) for t in tags)),
            )
            updated += 1
            pending_since_commit += 1
            if pending_since_commit >= step:
                store.commit()
                pending_since_commit = 0

    if pending_since_commit > 0:
        store.commit()

    return {"scanned": scanned, "updated": updated, "skipped": skipped}
