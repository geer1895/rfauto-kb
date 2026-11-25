"""Search: full text, structured fields, and any combination of the two."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from .store import Store
from .textutil import fts_query, make_snippet

# Column weights for bm25: asset_id is UNINDEXED (weight 0), title counts most,
# then tags, then body.
_RANK = "bm25(assets_fts, 0.0, 5.0, 1.0, 3.0)"

_SYMBOLS = (">=", "<=", "!=", "==", "=", ">", "<", ":", "~")
_OP_NAMES = {">=": "ge", "<=": "le", "!=": "ne", "==": "eq", "=": "eq", ">": "gt", "<": "lt",
             ":": "contains", "~": "contains"}
_NUMBER = re.compile(r"^[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?$")
_RANGE_OPS = ("ge", "le", "gt", "lt")


def parse_where(text: str) -> tuple[str, str, str]:
    """Split ``"key>=2.4"`` into ``("key", "ge", "2.4")``."""
    positions = []
    for symbol in _SYMBOLS:
        found = text.find(symbol)
        if found > 0:
            positions.append((found, -len(symbol), symbol))
    if not positions:
        raise ValueError(f"cannot parse condition {text!r}; expected key=value or key>=value")
    _, _, symbol = min(positions)
    key, value = text.split(symbol, 1)
    key, value = key.strip(), value.strip()
    op = _OP_NAMES[symbol]
    if not key or not value:
        raise ValueError(f"cannot parse condition {text!r}: both a key and a value are needed")
    if op in _RANGE_OPS and not _NUMBER.match(value):
        raise ValueError(f"{key}{symbol}{value} needs a number on the right")
    return key, op, value


def _split_key(key: str) -> list[str]:
    """Split a field key on dots, honouring double-quoted segments.

    Metric names recorded by tools contain dots ("s11_db_max@2.3-2.5"), so a
    segment with a dot in it is written in quotes: ``outcome."s11_db_max@2.3-2.5"``.
    """
    parts: list[str] = []
    position = 0
    while position < len(key):
        if key[position] == '"':
            end = key.find('"', position + 1)
            if end < 0:
                raise ValueError(f"unclosed quote in field key {key!r}")
            parts.append(key[position + 1 : end])
            position = end + 2 if key[end + 1 : end + 2] == "." else end + 1
            continue
        end = key.find(".", position)
        end = len(key) if end < 0 else end
        if end > position:
            parts.append(key[position:end])
        position = end + 1
    if not parts or not all(parts):
        raise ValueError(f"empty segment in field key {key!r}")
    return parts


def _json_path(key: str) -> str:
    return "$." + ".".join('"' + part.replace('"', '\\"') + '"' for part in _split_key(key))


@dataclass
class SearchQuery:
    text: str | None = None
    kinds: list[str] = field(default_factory=list)
    roots: list[str] = field(default_factory=list)
    exts: list[str] = field(default_factory=list)
    where: list[tuple[str, str, str]] = field(default_factory=list)
    limit: int = 20
    offset: int = 0


def _field_condition(key: str, op: str, value: str) -> tuple[str, list[Any]]:
    """SQL for one condition on a JSON field of ``assets`` (alias ``a``)."""
    path = _json_path(key)
    expr = f"json_extract(a.fields_json, '{path}')"
    numeric = _NUMBER.match(value)
    if op == "eq":
        if value.lower() in ("true", "false"):
            flag = int(value.lower() == "true")
            return f"(CAST({expr} AS INTEGER) = ?)", [flag]
        if numeric:
            return f"({expr} = ? OR CAST({expr} AS REAL) = ?)", [value, float(value)]
        return f"({expr} = ?)", [value]
    if op == "ne":
        return f"({expr} IS NULL OR {expr} != ?)", [value]
    if op in _RANGE_OPS:
        sql_op = {"ge": ">=", "le": "<=", "gt": ">", "lt": "<"}[op]
        return (
            f"(CAST({expr} AS REAL) {sql_op} ? "
            f"AND json_type(a.fields_json, '{path}') IN ('integer','real'))",
            [float(value)],
        )
    if op == "contains":
        pattern = f"%{value}%"
        return (
            f"({expr} LIKE ? OR EXISTS (SELECT 1 FROM json_each(a.fields_json, '{path}') "
            "WHERE json_each.value LIKE ?))",
            [pattern, pattern],
        )
    raise ValueError(f"unknown operator {op!r}")


def _file_filter(query: SearchQuery) -> tuple[str, list[Any]]:
    clauses, params = [], []
    if query.roots:
        clauses.append(f"r.name IN ({','.join('?' * len(query.roots))})")
        params.extend(query.roots)
    if query.exts:
        clauses.append(f"f.ext IN ({','.join('?' * len(query.exts))})")
        params.extend(ext.lstrip(".").lower() for ext in query.exts)
    if not clauses:
        return "", []
    return (
        "EXISTS (SELECT 1 FROM file_assets fa JOIN files f ON f.file_id = fa.file_id "
        "JOIN roots r ON r.id = f.root_id "
        "WHERE fa.asset_id = a.asset_id AND f.status != 'missing' AND "
        + " AND ".join(clauses)
        + ")",
        params,
    )


def build_query(store: Store, query: SearchQuery) -> tuple[str, list[Any], str | None]:
    """Return (WHERE sql without the keyword, params, FTS match expression or None)."""
    clauses: list[str] = []
    params: list[Any] = []
    match = None
    if query.text:
        match = fts_query(query.text) or None
        if match:
            clauses.append("a.asset_id IN (SELECT asset_id FROM assets_fts WHERE assets_fts MATCH ?)")
            params.append(match)
    if query.kinds:
        clauses.append(f"a.kind IN ({','.join('?' * len(query.kinds))})")
        params.extend(query.kinds)
    for condition in query.where:
        sql, values = _field_condition(*condition)
        clauses.append(sql)
        params.extend(values)
    file_sql, file_params = _file_filter(query)
    if file_sql:
        clauses.append(file_sql)
        params.extend(file_params)
    return (" AND ".join(clauses) if clauses else "1 = 1"), params, match


def run_search(store: Store, query: SearchQuery) -> tuple[list[dict[str, Any]], int]:
    """Run a query. Returns (hits, total count)."""
    where, params, match = build_query(store, query)
    has_text = match is not None
    score = (
        f"(SELECT {_RANK} FROM assets_fts WHERE assets_fts MATCH ? "
        "AND assets_fts.asset_id = a.asset_id)"
        if has_text else "0.0"
    )
    conn = store.conn
    total = conn.execute(f"SELECT COUNT(*) FROM assets a WHERE {where}", params).fetchone()[0]
    # The score subquery sits in the SELECT list, so its placeholder binds first.
    leading = [match] if has_text else []
    rows = conn.execute(
        "SELECT a.asset_id, a.kind, a.title, a.level, a.method, a.locator, a.text, "
        "a.fields_json, a.tags_json, a.evidence_json, "
        f"{score} AS score FROM assets a WHERE {where} "
        f"ORDER BY {'score ASC, ' if has_text else ''}a.asset_id LIMIT ? OFFSET ?",
        (*leading, *params, int(query.limit), int(query.offset)),
    ).fetchall()
    hits = [_hit(row, query.text) for row in rows]
    for asset_id, files in store.asset_files([hit["asset_id"] for hit in hits]).items():
        for hit in hits:
            if hit["asset_id"] == asset_id:
                hit["files"] = files
    return hits, int(total)


def run_stats(store: Store, query: SearchQuery, by: str) -> list[dict[str, Any]]:
    """Count the assets a query matches, grouped by the value of one field.

    The counts add up to the query's total: assets where the field is missing
    are reported under ``None`` instead of being dropped.
    """
    where, params, _match = build_query(store, query)
    path = _json_path(by)
    rows = store.conn.execute(
        "SELECT json_extract(a.fields_json, ?) AS value, COUNT(*) AS n "
        f"FROM assets a WHERE {where} GROUP BY value ORDER BY n DESC, value",
        (path, *params),
    ).fetchall()
    return [
        {"value": (json.loads(row["value"]) if isinstance(row["value"], str) and row["value"][:1] in "[{" else row["value"]),
         "count": int(row["n"])}
        for row in rows
    ]


def _hit(row: Any, query_text: str | None) -> dict[str, Any]:
    text = row["text"] or ""
    return {
        "asset_id": row["asset_id"],
        "kind": row["kind"],
        "title": row["title"],
        "level": row["level"],
        "method": row["method"],
        "locator": row["locator"],
        "score": -row["score"] if row["score"] else row["score"],
        "tags": json.loads(row["tags_json"] or "[]"),
        "fields": json.loads(row["fields_json"] or "{}"),
        "evidence": json.loads(row["evidence_json"] or "{}"),
        "snippet": make_snippet(text, query_text),
        "files": [],
    }


def rebuild_fts(store: Store) -> int:
    """Recreate the full-text index from the assets table. Returns rows indexed."""
    conn = store.conn
    conn.execute("DELETE FROM assets_fts")
    rows = conn.execute("SELECT asset_id, title, text, tags_json FROM assets").fetchall()
    from .textutil import token_string

    for row in rows:
        conn.execute(
            "INSERT INTO assets_fts (asset_id, title, body, tags) VALUES (?, ?, ?, ?)",
            (row["asset_id"], token_string(row["title"] or ""),
             token_string(row["text"] or ""),
             token_string(" ".join(json.loads(row["tags_json"] or "[]")))),
        )
    conn.commit()
    return len(rows)
