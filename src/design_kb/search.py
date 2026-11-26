"""Search: full text, structured fields, and any combination of the two.

A free-text query asks for every word at once, but a question put in plain words
almost never repeats the wording of the passage that answers it ("placement"
against "place it", "isolated" against "isolation"). So nothing is refused for a
missing word. Every asset is ranked by how many of the query's words it holds,
and among those with the same count by bm25, and each hit says how much of the
query it covers. A caller who needs every word asks for ``min_coverage`` 1.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from .store import Store
from .textutil import make_snippet, match_terms

if TYPE_CHECKING:
    from .vectors import Encoder

# Column weights for bm25: asset_id is UNINDEXED (weight 0), title counts most,
# then tags, then body.
_RANK = "bm25(assets_fts, 0.0, 5.0, 1.0, 3.0)"
_RANKED = f"ranked AS MATERIALIZED (SELECT asset_id, {_RANK} AS rank FROM assets_fts WHERE assets_fts MATCH ?)"
_COVERED = "JOIN coverage cov ON cov.asset_id = a.asset_id"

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
    min_coverage: float = 0.0  # the share of the query's words a hit must hold; 1.0: every word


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


@dataclass
class _Sql:
    """A query in pieces: the text index part comes first as a WITH clause, the rest is a plain select."""

    ctes: list[str] = field(default_factory=list)
    expression: str = ""  # the query's terms joined with OR, for ranking
    terms: list[str] = field(default_factory=list)
    where: str = "1 = 1"
    params: list[Any] = field(default_factory=list)  # for the where clause, after the WITH clause's
    order: str = "a.asset_id"

    @property
    def has_text(self) -> bool:
        return bool(self.terms)

    def with_clause(self, *, ranked: bool = False) -> str:
        parts = [*self.ctes, *([_RANKED] if ranked and self.has_text else [])]
        return f"WITH {', '.join(parts)} " if parts else ""

    def params_for(self, *, ranked: bool = False) -> list[Any]:
        return [*self.terms, *([self.expression] if ranked and self.has_text else []), *self.params]


def build_query(store: Store, query: SearchQuery) -> _Sql:
    sql = _Sql()
    clauses: list[str] = []
    params: list[Any] = []
    if query.text:
        terms = match_terms(query.text)
        if terms:
            # For every asset, how many of the query's terms it holds: one pass per term over the index.
            values = ", ".join(f"({index}, ?)" for index in range(len(terms)))
            sql.ctes = [
                f"query_terms(ord, token) AS (VALUES {values})",
                "coverage AS MATERIALIZED (SELECT f.asset_id, COUNT(*) AS covered FROM query_terms "
                "JOIN assets_fts f ON assets_fts MATCH query_terms.token GROUP BY f.asset_id)",
            ]
            sql.terms = terms
            sql.expression = " OR ".join(terms)
            sql.order = "cov.covered DESC, r.rank, a.asset_id"
            needed = math.ceil(query.min_coverage * len(terms) - 1e-9)
            if needed > 1:
                clauses.append("cov.covered >= ?")
                params.append(needed)
    if query.kinds:
        clauses.append(f"a.kind IN ({','.join('?' * len(query.kinds))})")
        params.extend(query.kinds)
    for condition in query.where:
        condition_sql, values = _field_condition(*condition)
        clauses.append(condition_sql)
        params.extend(values)
    file_sql, file_params = _file_filter(query)
    if file_sql:
        clauses.append(file_sql)
        params.extend(file_params)
    sql.where = " AND ".join(clauses) if clauses else "1 = 1"
    sql.params = params
    return sql


def run_search(store: Store, query: SearchQuery) -> tuple[list[dict[str, Any]], int]:
    """Run a query. Returns (hits, total count). The hits come best first and each says how much of the query it covers."""
    sql = build_query(store, query)
    covered = _COVERED if sql.has_text else ""
    conn = store.conn
    total = conn.execute(
        f"{sql.with_clause()}SELECT COUNT(*) FROM assets a {covered} WHERE {sql.where}", sql.params_for()
    ).fetchone()[0]
    rows = conn.execute(
        f"{sql.with_clause(ranked=True)}SELECT a.asset_id, a.kind, a.title, a.level, a.method, a.locator, a.text, "
        "a.fields_json, a.tags_json, a.evidence_json, "
        f"{'r.rank' if sql.has_text else '0.0'} AS score, "
        f"{'cov.covered' if sql.has_text else '0'} AS covered "
        f"FROM assets a {covered}{' JOIN ranked r ON r.asset_id = a.asset_id' if sql.has_text else ''} "
        f"WHERE {sql.where} ORDER BY {sql.order} LIMIT ? OFFSET ?",
        (*sql.params_for(ranked=True), int(query.limit), int(query.offset)),
    ).fetchall()
    hits = [_hit(row, query.text, len(sql.terms)) for row in rows]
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
    sql = build_query(store, query)
    covered = _COVERED if sql.has_text else ""
    rows = store.conn.execute(
        f"{sql.with_clause()}SELECT json_extract(a.fields_json, ?) AS value, COUNT(*) AS n "
        f"FROM assets a {covered} WHERE {sql.where} GROUP BY value ORDER BY n DESC, value",
        (*sql.terms, _json_path(by), *sql.params),
    ).fetchall()
    return [
        {"value": (json.loads(row["value"]) if isinstance(row["value"], str) and row["value"][:1] in "[{" else row["value"]),
         "count": int(row["n"])}
        for row in rows
    ]


def _hit(row: Any, query_text: str | None, terms: int) -> dict[str, Any]:
    text = row["text"] or ""
    covered = int(row["covered"]) if terms else 0
    return {
        "asset_id": row["asset_id"],
        "kind": row["kind"],
        "title": row["title"],
        "level": row["level"],
        "method": row["method"],
        "locator": row["locator"],
        "score": -row["score"] if row["score"] else row["score"],
        "coverage": round(covered / terms, 2) if terms else None,
        "covered": {"terms": covered, "of": terms} if terms else None,
        "tags": json.loads(row["tags_json"] or "[]"),
        "fields": json.loads(row["fields_json"] or "{}"),
        "evidence": json.loads(row["evidence_json"] or "{}"),
        "snippet": make_snippet(text, query_text),
        "files": [],
    }


def matching_asset_ids(store: Store, query: SearchQuery) -> set[str] | None:
    """Ids of assets matching the structured filters of ``query``, or None when unfiltered."""
    if not (query.kinds or query.roots or query.exts or query.where):
        return None
    filtered = build_query(
        store,
        SearchQuery(text=None, kinds=query.kinds, roots=query.roots, exts=query.exts, where=query.where),
    )
    rows = store.conn.execute(
        f"SELECT a.asset_id FROM assets a WHERE {filtered.where}", filtered.params
    ).fetchall()
    return {row["asset_id"] for row in rows}


def _hit_from_asset(
    store: Store,
    asset_id: str,
    query_text: str | None,
    *,
    score: float,
    terms: int,
    similarity: float | None = None,
    mode: str = "vector",
) -> dict[str, Any] | None:
    asset = store.get_asset(asset_id)
    if asset is None:
        return None
    text = asset.get("text") or ""
    return {
        "asset_id": asset["asset_id"],
        "kind": asset["kind"],
        "title": asset["title"],
        "level": asset["level"],
        "method": asset["method"],
        "locator": asset["locator"],
        "score": round(score, 6),
        "coverage": 0.0 if (terms and mode == "hybrid") else None,
        "covered": {"terms": 0, "of": terms} if (terms and mode == "hybrid") else None,
        "tags": asset["tags"],
        "fields": asset["fields"],
        "evidence": asset["evidence"],
        "snippet": make_snippet(text, query_text),
        "files": asset["files"],
        **({"similarity": similarity} if similarity is not None else {}),
        "retrieval_mode": mode,
    }


def hybrid_search(
    store: Store,
    query: SearchQuery,
    *,
    encoder: Encoder | None = None,
    mode: str = "auto",
) -> tuple[list[dict[str, Any]], int]:
    """Run word, vector, or RRF hybrid search depending on ``mode`` and available vectors."""
    if mode not in ("auto", "word", "vector", "hybrid"):
        raise ValueError(f"unknown search mode {mode!r}; expected auto, word, vector, or hybrid")
    if not query.text or mode == "word" or query.min_coverage > 0:
        return run_search(store, query)
    has_vectors = encoder is not None and store.vector_count(encoder.name) > 0
    if mode == "auto":
        if not has_vectors:
            return run_search(store, query)
        effective = "hybrid"
    else:
        if encoder is None:
            raise ValueError(f"search mode {mode!r} needs a vector encoder")
        effective = mode

    from .vectors import vector_rank

    assert encoder is not None
    need = max(query.limit + query.offset, 1)
    allowed = matching_asset_ids(store, query)

    if effective == "vector":
        ranked = vector_rank(store, encoder, query.text, k=need, allowed_ids=allowed)
        page = ranked[query.offset : query.offset + query.limit]
        hits: list[dict[str, Any]] = []
        for aid, sim in page:
            hit = _hit_from_asset(store, aid, query.text, score=sim, terms=0, similarity=sim, mode="vector")
            if hit is not None:
                hits.append(hit)
        return hits, len(ranked)

    # Hybrid: combine word ranking and vector ranking by coverage-weighted reciprocal rank fusion.
    # Full-coverage lexical matches keep strong weight (1.2), while low-coverage partial matches
    # automatically yield to high-similarity semantic/cross-lingual vector hits (1.0).
    pool = max(need, 60)
    word_hits, word_total = run_search(store, replace(query, limit=pool, offset=0))
    vec_ranked = vector_rank(store, encoder, query.text, k=pool, allowed_ids=allowed)
    if not vec_ranked:
        return word_hits[query.offset : query.offset + query.limit], word_total

    word_by_id = {hit["asset_id"]: hit for hit in word_hits}
    sim_by_id = dict(vec_ranked)
    votes: dict[str, float] = {}
    for pos, hit in enumerate(word_hits):
        cov = float(hit["coverage"]) if hit.get("coverage") is not None else 1.0
        votes[hit["asset_id"]] = votes.get(hit["asset_id"], 0.0) + (0.4 + 0.8 * cov) / (60 + pos + 1)
    for pos, (aid, _sim) in enumerate(vec_ranked):
        votes[aid] = votes.get(aid, 0.0) + 1.0 / (60 + pos + 1)
    fused = sorted(votes.items(), key=lambda item: -item[1])
    n_terms = len(match_terms(query.text))
    combined: list[dict[str, Any]] = []
    for aid, rrf_score in fused[query.offset : query.offset + query.limit]:
        if aid in word_by_id:
            item = dict(word_by_id[aid])
            item["score"] = round(rrf_score, 6)
            if aid in sim_by_id:
                item["similarity"] = sim_by_id[aid]
            item["retrieval_mode"] = "hybrid"
            combined.append(item)
        else:
            item = _hit_from_asset(
                store, aid, query.text, score=rrf_score, terms=n_terms,
                similarity=sim_by_id.get(aid), mode="hybrid",
            )
            if item is not None:
                combined.append(item)
    return combined, max(word_total, len(fused))


def rebuild_fts(store: Store) -> int:
    """Recreate the full-text index from the assets table. Returns rows indexed."""
    conn = store.conn
    conn.execute("DELETE FROM assets_fts")
    conn.execute("DELETE FROM fts_rows")
    rows = conn.execute("SELECT asset_id, title, text, tags_json FROM assets").fetchall()
    from .textutil import token_string

    for row in rows:
        store.fts_add(
            row["asset_id"], token_string(row["title"] or ""), token_string(row["text"] or ""),
            token_string(" ".join(json.loads(row["tags_json"] or "[]"))),
        )
    conn.commit()
    return len(rows)
