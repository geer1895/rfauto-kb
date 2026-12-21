"""Search: full text, structured fields, and any combination of the two.

A free-text query asks for every word at once, but a question put in plain words
almost never repeats the wording of the passage that answers it ("placement"
against "place it", "isolated" against "isolation"). So nothing is refused for a
missing word. Every asset is ranked by how many of the query's words it holds,
and among those with the same count by bm25, and each hit says how much of the
query it covers. A caller who needs every word asks for ``min_coverage`` 1.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import statistics
import struct
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from .graph import ppr_expand
from .store import Store, embed_text
from .synonyms import SynonymGroup, expand_terms
from .textutil import make_snippet, match_terms, tokenize

if TYPE_CHECKING:
    from .vectors import Encoder, Reranker

# Column weights for bm25: asset_id is UNINDEXED (weight 0), title counts most (5.0),
# then tags (3.0), then body (1.0).
_RANK = "bm25(assets_fts, 0.0, 5.0, 1.0, 3.0)"
_RANKED = f"ranked AS MATERIALIZED (SELECT asset_id, {_RANK} AS rank FROM assets_fts WHERE assets_fts MATCH ?)"
_COVERED = "JOIN coverage cov ON cov.asset_id = a.asset_id"

_SYMBOLS = (">=", "<=", "!=", "==", "=", ">", "<", ":", "~")
_OP_NAMES = {">=": "ge", "<=": "le", "!=": "ne", "==": "eq", "=": "eq", ">": "gt", "<": "lt",
             ":": "contains", "~": "contains"}
_NUMBER = re.compile(r"^[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?$")
_RANGE_OPS = ("ge", "le", "gt", "lt")
# What the relations lead to: the best hits are the seeds of the walk.
_GRAPH_SEEDS = 8
_GRAPH_WEIGHT = 0.3  # relative to the best hit's score
_NOTE_PREFIX = "note:"
_COPIES_SHOWN = 10  # how many copies of a hit are listed on it; ``copy_count`` says how many there are
# When the best reranker score of a pool is below _DEEPEN_ABOVE, OR below _DEEPEN_FLAT_BELOW
# with a flat top-1 vs median spread, read the next candidates in fused order (bounded rounds).
_DEEPEN_ABOVE = 0.12
_DEEPEN_FLAT_BELOW = 0.35
_DEEPEN_MIN_SPREAD = 0.05
_DEEPEN_ROUNDS = 2
_RERANK_WINDOW_CHARS = 900
_SIBLING_MAX_CHARS = 500
_SIBLING_TOP_CANDIDATES = 30
_PROSE_KINDS = frozenset({"document", "section", "chunk"})

_CJK_CHAR = re.compile(r"[\u4e00-\u9fff]")
_EXACT_ID_PATTERNS = re.compile(
    r"(?:"
    r"\bS[1-9][1-9]\b"
    r"|\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b"
    r"|\b0x[0-9a-fA-F]+\b"
    r"|\b(?:err(?:or)?[_-]?\d+|code\s*\d+|[A-Z]{2,}-\d+)\b"
    r")",
    re.IGNORECASE,
)
_CONCEPTUAL_CUE = re.compile(r"(?:如何|怎么|为什么|是什么|哪些|哪个|差异|区别|影响|原理|设计|优化|建议|排查)")
_FREQ_OR_UNIT_TOK = re.compile(r"\b\d+(?:\.\d+)?\b")
_STOP_SIBLING_TOKENS = frozenset({
    "the", "and", "for", "with", "from", "that", "this", "are", "was", "were", "what", "how", "why",
    "into", "over", "under", "about", "where", "which", "when", "does", "can", "all", "its", "not",
    "param", "params", "parameter", "parameters", "value", "values", "table", "section", "page",
    "的参数", "什么", "如何", "怎么", "哪些", "是多少",
})


def _classify_query_weights(query_text: str) -> tuple[float, float, float, float]:
    """Query-type adaptive RRF weights: ``(w_word, w_vec, w_alias_word, w_alias_vec)``.

    Exact technical identifiers / numeric specs tilt toward lexical weight;
    cross-lingual conceptual questions tilt toward dense weight.
    """
    text = (query_text or "").strip()
    if not text:
        return (1.4, 1.0, 0.9, 0.5)
    exact_hits = len(_EXACT_ID_PATTERNS.findall(text))
    has_cjk = bool(_CJK_CHAR.search(text))
    has_concept = bool(_CONCEPTUAL_CUE.search(text))
    if exact_hits >= 1 and not (has_cjk and has_concept and exact_hits == 1):
        return (1.6, 0.85, 0.9, 0.45)
    if has_cjk and (has_concept or len(_CJK_CHAR.findall(text)) >= 4) and exact_hits == 0:
        return (1.25, 1.2, 0.9, 0.65)
    return (1.4, 1.0, 0.9, 0.5)


def _should_deepen(reranked: dict[str, float]) -> bool:
    """Trigger pool deepening when top score is weak OR low-confidence score spread is flat."""
    if not reranked:
        return False
    vals = sorted(reranked.values())
    top = vals[-1]
    if top < _DEEPEN_ABOVE:
        return True
    if top < _DEEPEN_FLAT_BELOW and len(vals) >= 4:
        med = statistics.median(vals)
        if (top - med) < _DEEPEN_MIN_SPREAD:
            return True
    return False


def _query_centered_window(text: str, query_text: str | None, max_chars: int = _RERANK_WINDOW_CHARS) -> str:
    """Extract a ``max_chars`` window centered on the best matching term cluster."""
    body = text or ""
    if len(body) <= max_chars or not query_text:
        return body[:max_chars]
    low_body = body.lower()
    raw_tokens = [tok.lower() for tok in tokenize(query_text) if len(tok) >= 2]
    # Include unsplit identifier/numeric fragments if useful
    for m in _EXACT_ID_PATTERNS.finditer(query_text):
        frag = m.group(0).lower().strip()
        if len(frag) >= 2:
            raw_tokens.append(frag)
    tokens = list(dict.fromkeys(raw_tokens))
    if not tokens:
        return body[:max_chars]

    # Collect match occurrences: (position, token_index)
    hits: list[tuple[int, int]] = []
    for tidx, tok in enumerate(tokens):
        pos = 0
        found_for_tok = 0
        while found_for_tok < 32:
            idx = low_body.find(tok, pos)
            if idx < 0:
                break
            hits.append((idx, tidx))
            pos = idx + max(len(tok), 1)
            found_for_tok += 1
    if not hits:
        return body[:max_chars]
    hits.sort()

    # Two-pointer sweep for window with maximum distinct tokens, then total hits.
    best_score = (-1, -1, 0)
    best_span = (0, max_chars)
    counts: dict[int, int] = {}
    left = 0
    for right, (r_pos, r_tok) in enumerate(hits):
        counts[r_tok] = counts.get(r_tok, 0) + 1
        while r_pos - hits[left][0] >= max_chars:
            l_tok = hits[left][1]
            c = counts[l_tok] - 1
            if c <= 0:
                del counts[l_tok]
            else:
                counts[l_tok] = c
            left += 1
        score = (len(counts), right - left + 1, -hits[left][0])
        if score > best_score:
            best_score = score
            best_span = (hits[left][0], r_pos)

    cluster_mid = (best_span[0] + best_span[1]) // 2
    start = max(0, cluster_mid - max_chars // 2)
    end = start + max_chars
    if end > len(body):
        end = len(body)
        start = max(0, end - max_chars)
    # Snap start/end gently to nearby whitespace so words aren't chopped mid-token.
    if start > 0:
        ws = body.find(" ", start, min(end, start + 30))
        nl = body.find("\n", start, min(end, start + 30))
        snap = min((p for p in (ws, nl) if p >= 0), default=-1)
        if snap >= 0 and (end - (snap + 1)) >= int(max_chars * 0.6):
            start = snap + 1
    if end < len(body):
        ws = body.rfind(" ", max(start, end - 30), end)
        nl = body.rfind("\n", max(start, end - 30), end)
        snap = max(ws, nl)
        if snap > start and (snap - start) >= int(max_chars * 0.6):
            end = snap
    return body[start:end]


def _rerank_with_cache(
    store: Store, reranker: Reranker, query_text: str, passages: list[str]
) -> list[float]:
    """Score ``(query, passage)`` pairs using persistent ``inference_cache`` when available."""
    if not passages:
        return []
    getter = getattr(store, "get_cached_inference", None)
    setter = getattr(store, "set_cached_inference", None)
    can_cache = callable(getter) and callable(setter)
    if not can_cache:
        return [float(v) for v in reranker.score(query_text, passages)]

    q_hash = hashlib.sha256(query_text.encode("utf-8", errors="replace")).hexdigest()
    results: list[float | None] = [None] * len(passages)
    miss_indices: list[int] = []
    miss_passages: list[str] = []
    miss_keys: list[str] = []
    for idx, passage in enumerate(passages):
        p_hash = hashlib.sha256(passage.encode("utf-8", errors="replace")).hexdigest()
        key = f"rr:{reranker.name}:{q_hash}:{p_hash}"
        blob: bytes | None = None
        try:
            blob = getter(key)
        except sqlite3.OperationalError:
            can_cache = False
            break
        if blob is not None and len(blob) == 4:
            results[idx] = float(struct.unpack("<f", blob)[0])
        else:
            miss_indices.append(idx)
            miss_passages.append(passage)
            miss_keys.append(key)

    if not can_cache:
        return [float(v) for v in reranker.score(query_text, passages)]

    if miss_passages:
        fresh = [float(v) for v in reranker.score(query_text, miss_passages)]
        conn = getattr(store, "conn", None)
        was_in_tx = bool(getattr(conn, "in_transaction", False))
        try:
            for idx, key, val in zip(miss_indices, miss_keys, fresh, strict=True):
                results[idx] = val
                setter(key, "rerank_score", reranker.name, struct.pack("<f", val))
            if not was_in_tx:
                store.commit()
        except sqlite3.OperationalError:
            for idx, val in zip(miss_indices, fresh, strict=True):
                results[idx] = val
    return [float(v if v is not None else 0.0) for v in results]


def _sibling_context_boosts(
    store: Store,
    candidate_ids: Sequence[str],
    texts_map: dict[str, tuple[str, str, str, str]],
    query_text: str,
    *,
    extra_synonyms: tuple[SynonymGroup, ...] = (),
    expand: bool = True,
) -> dict[str, float]:
    """Bounded structural bonus when a short section/table's same-file overview supplies missing query facets."""
    if not candidate_ids or not query_text:
        return {}
    # Extract distinct informative query concepts: each concept is a tuple of acceptable lowercase forms
    # (the original token plus optional synonym aliases so bilingual queries match English siblings).
    q_tokens = [
        tok.lower() for tok in tokenize(query_text)
        if tok.lower() not in _STOP_SIBLING_TOKENS and (len(tok) >= 2 or _FREQ_OR_UNIT_TOK.match(tok))
    ]
    # Also preserve decimal frequency tokens like "2.4" that tokenize() may split into "2", "4".
    for m in re.finditer(r"\b\d+\.\d+\b", query_text):
        q_tokens.append(m.group(0))
    q_tokens = list(dict.fromkeys(q_tokens))
    alias_tokens: list[str] = []
    if expand:
        exp = expand_terms(query_text, extra_groups=extra_synonyms)
        alias_tokens = [tok.lower() for tok in tokenize(" ".join(exp.added_terms)) if len(tok) >= 2]
    all_probe_tokens = list(dict.fromkeys([*q_tokens, *alias_tokens]))
    if not all_probe_tokens:
        return {}

    short_missing: dict[str, list[str]] = {}
    for aid in list(dict.fromkeys(candidate_ids))[:_SIBLING_TOP_CANDIDATES]:
        kind, title, text, _rel = texts_map.get(aid, ("", "", "", ""))
        if kind not in ("section", "table") or len(text) > _SIBLING_MAX_CHARS:
            continue
        own_low = f"{title}\n{text}".lower()
        # Require missing query tokens that are NOT already in the short asset itself.
        missing = [tok for tok in all_probe_tokens if tok not in own_low]
        if missing:
            short_missing[aid] = missing
    if not short_missing:
        return {}

    target_ids = list(short_missing)
    sibling_texts: dict[str, list[str]] = {}
    for start in range(0, len(target_ids), 200):
        chunk = target_ids[start : start + 200]
        marks = ",".join("?" * len(chunk))
        rows = store.conn.execute(
            f"SELECT fa_c.asset_id AS cand_id, a_s.title AS sib_title, a_s.text AS sib_text "
            f"FROM file_assets fa_c "
            f"JOIN file_assets fa_s ON fa_s.file_id = fa_c.file_id AND fa_s.asset_id != fa_c.asset_id "
            f"JOIN assets a_s ON a_s.asset_id = fa_s.asset_id "
            f"WHERE fa_c.asset_id IN ({marks}) "
            f"  AND (a_s.kind = 'document' OR a_s.locator IN ('root', 's1', 's2', 'p1', 'slide-1') OR fa_s.ordinal <= 2)",
            chunk,
        ).fetchall()
        for row in rows:
            cid = str(row["cand_id"])
            sibling_texts.setdefault(cid, []).append(f"{row['sib_title'] or ''}\n{row['sib_text'] or ''}".lower())

    boosts: dict[str, float] = {}
    for aid, missing in short_missing.items():
        sib_list = sibling_texts.get(aid)
        if not sib_list:
            continue
        combined_sib = "\n".join(sib_list)
        matched = sum(1 for tok in missing if tok in combined_sib)
        if matched >= 1:
            # Bounded structural co-occurrence bonus in [0.03, 0.06].
            boosts[aid] = min(0.06, 0.03 + 0.01 * (matched - 1))
    return boosts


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
    """SQL for one condition on a JSON field of ``assets`` (alias ``a``).

    All JSON paths are bound via ``?`` parameters so keys can never inject SQL.
    """
    path = _json_path(key)
    expr = "json_extract(a.fields_json, ?)"
    jtype = "json_type(a.fields_json, ?)"
    numeric = _NUMBER.match(value)
    if op == "eq":
        low = value.lower()
        if low in ("true", "false"):
            bool_type = "true" if low == "true" else "false"
            int_val = 1 if low == "true" else 0
            return f"({jtype} = ? OR ({jtype} = 'integer' AND {expr} = ?))", [path, bool_type, path, path, int_val]
        if numeric:
            return (
                f"({jtype} IN ('integer','real') AND CAST({expr} AS REAL) = ?) OR ({jtype} = 'text' AND {expr} = ?)",
                [path, path, float(value), path, path, value],
            )
        return f"({expr} = ?)", [path, value]
    if op == "ne":
        low = value.lower()
        if low in ("true", "false"):
            bool_type = "true" if low == "true" else "false"
            int_val = 1 if low == "true" else 0
            return (
                f"({jtype} IS NULL OR ({jtype} != ? AND NOT ({jtype} = 'integer' AND {expr} = ?)))",
                [path, path, bool_type, path, path, int_val],
            )
        if numeric:
            return (
                f"({expr} IS NULL OR NOT (({jtype} IN ('integer','real') AND CAST({expr} AS REAL) = ?) OR ({jtype} = 'text' AND {expr} = ?)))",
                [path, path, path, float(value), path, path, value],
            )
        return f"({expr} IS NULL OR {expr} != ?)", [path, path, value]
    if op in _RANGE_OPS:
        sql_op = {"ge": ">=", "le": "<=", "gt": ">", "lt": "<"}[op]
        return (
            f"(CAST({expr} AS REAL) {sql_op} ? AND {jtype} IN ('integer','real'))",
            [path, float(value), path],
        )
    if op == "contains":
        escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        pattern = f"%{escaped}%"
        return (
            f"({expr} LIKE ? ESCAPE '\\' OR EXISTS (SELECT 1 FROM json_each(a.fields_json, ?) "
            "WHERE json_each.value LIKE ? ESCAPE '\\'))",
            [path, pattern, path, pattern],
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


def _run_search(
    store: Store, query: SearchQuery, *, count_total: bool = True
) -> tuple[list[dict[str, Any]], int]:
    """Internal search runner with optional skip of ``COUNT(*) OVER()`` for discarded totals."""
    sql = build_query(store, query)
    covered = _COVERED if sql.has_text else ""
    conn = store.conn
    total_col = ", COUNT(*) OVER() AS _total_rows " if count_total else " "
    rows = conn.execute(
        f"{sql.with_clause(ranked=True)}SELECT a.asset_id, a.kind, a.title, a.level, a.method, a.locator, a.text, "
        "a.fields_json, a.tags_json, a.evidence_json, "
        f"{'r.rank' if sql.has_text else '0.0'} AS score, "
        f"{'cov.covered' if sql.has_text else '0'} AS covered"
        f"{total_col}"
        f"FROM assets a {covered}{' JOIN ranked r ON r.asset_id = a.asset_id' if sql.has_text else ''} "
        f"WHERE {sql.where} ORDER BY {sql.order} LIMIT ? OFFSET ?",
        (*sql.params_for(ranked=True), int(query.limit), int(query.offset)),
    ).fetchall()
    if not count_total:
        total = len(rows)
    elif rows:
        total = int(rows[0]["_total_rows"])
    elif query.offset > 0 or query.limit <= 0:
        total = int(
            conn.execute(
                f"{sql.with_clause()}SELECT COUNT(*) FROM assets a {covered} WHERE {sql.where}",
                sql.params_for(),
            ).fetchone()[0]
        )
    else:
        total = 0
    hits = [_hit(row, query.text, len(sql.terms)) for row in rows]
    for asset_id, files in store.asset_files([hit["asset_id"] for hit in hits]).items():
        for hit in hits:
            if hit["asset_id"] == asset_id:
                hit["files"] = files
    return hits, total


def run_search(store: Store, query: SearchQuery) -> tuple[list[dict[str, Any]], int]:
    """Run a query. Returns (hits, total count). The hits come best first and each says how much of the query it covers."""
    return _run_search(store, query, count_total=True)


def _safe_json_load(value: Any) -> Any:
    if isinstance(value, str) and value[:1] in "[{":
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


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
        {"value": _safe_json_load(row["value"]), "count": int(row["n"])}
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


def _note_hit(store: Store, note_id: str, query_text: str | None, score: float) -> dict[str, Any] | None:
    """A design note that takes part, shaped like a hit: its claim, and the files its evidence comes from."""
    note = store.get_note(note_id)
    if note is None or note["status"] != "approved" or note["evidence_missing"]:
        return None
    claim = note["claim"]
    files: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for item in note["evidence"]:
        for origin in store.asset_files([item["asset_id"]]).get(item["asset_id"], []):
            if (origin["root"], origin["rel_path"]) not in seen:
                seen.add((origin["root"], origin["rel_path"]))
                files.append(origin)
    return {
        "asset_id": f"{_NOTE_PREFIX}{note_id}", "kind": "design_note", "title": claim[:120], "level": 4,
        "method": "llm" if note["origin"] == "model" else "person", "locator": "note", "text": claim,
        "score": round(score, 6), "coverage": None, "covered": None, "tags": ["design_note", note["status"]],
        "fields": {key: note[key] for key in ("scope_template", "scope_band", "status", "valid_at", "model")},
        "evidence": note["evidence"], "snippet": make_snippet(claim, query_text), "files": files,
        "retrieval_mode": "graph",
    }


def related_hits(
    store: Store,
    hits: list[dict[str, Any]],
    query_text: str | None = None,
    *,
    limit: int = 4,
    kinds: list[str] | None = None,
    roots: list[str] | None = None,
) -> list[dict[str, Any]]:
    """What the relations lead to from these hits: a supplement to them, never a replacement.

    The best hits are the seeds. Personalized PageRank spreads from them over the relations in
    both directions, and what it reaches that was not already among the hits comes back best
    first, at most ``limit`` of them, each carrying the relations walked under ``graph`` and
    ``retrieval_mode: "graph"``. A design note that takes part is reached through its evidence
    and comes back as kind ``design_note`` with its quotes on it; a kind filter keeps notes out.
    The ranking of the hits themselves is not touched: measured on a real library, letting these
    take the last places of a result pushed out hits that answered the question.
    """
    seeds = [hit["asset_id"] for hit in hits[:_GRAPH_SEEDS] if not hit["asset_id"].startswith(_NOTE_PREFIX)]
    if not seeds or limit <= 0:
        return []
    allowed = matching_asset_ids(store, SearchQuery(kinds=list(kinds or []), roots=list(roots or [])))
    known = {hit["asset_id"] for hit in hits}
    top = max((float(hit.get("score") or 0.0) for hit in hits), default=0.0)
    reached = ppr_expand(store, seeds, top_k=_GRAPH_SEEDS * 3)
    # A copy of a hit adds nothing to it: the walk leaves copies alone, and so does this list.
    clusters = copy_clusters(store, [*known, *(item["id"] for item in reached)])
    shown = {clusters.get(asset_id) for asset_id in known} - {None}
    out: list[dict[str, Any]] = []
    for item in reached:
        if len(out) >= limit:
            break
        node = item["id"]
        if node in known or clusters.get(node) in shown:
            continue
        if node.startswith(_NOTE_PREFIX):
            if kinds:
                continue
            hit = _note_hit(store, node[len(_NOTE_PREFIX):], query_text, _GRAPH_WEIGHT * top * item["score"])
        else:
            if allowed is not None and node not in allowed:
                continue
            hit = _hit_from_asset(store, node, query_text, score=_GRAPH_WEIGHT * top * item["score"],
                                  terms=0, mode="graph")
        if hit is None:
            continue
        hit["graph"] = {"score": round(item["score"], 6), "hops": item["hops"], "path": item["path"]}
        out.append(hit)
        known.add(node)
    return out


def _dedupe_key(kind: str, text: str) -> tuple[str, str] | None:
    """Collapse near-identical long passage clones without merging short distinct items."""
    norm = " ".join((text or "").split())
    if len(norm) < 80:
        return None
    bucket = "prose" if kind in _PROSE_KINDS else kind
    return (bucket, norm[:300])


def copy_clusters(store: Store, asset_ids: Sequence[str]) -> dict[str, str]:
    """``{asset: the asset standing for its copies}`` for these ids: every marked copy, and the
    asset standing for them when it is among the ids (it maps to itself), from what ``dkb dedup
    mark`` recorded.

    Empty until copies were marked: then only the head-of-a-long-passage fold above tells copies
    apart, and it cannot where the copies differ in their first lines.
    """
    unique = list(dict.fromkeys(str(asset_id) for asset_id in asset_ids))
    copies = store.canonical_map(unique) if unique else {}
    return {**copies, **{standing: standing for standing in copies.values()}}


def _fold_keys(
    asset_id: str,
    texts_map: dict[str, tuple[str, str, str, str]],
    clusters: dict[str, str],
) -> tuple[tuple[str, str], ...]:
    """All dedupe keys for ``asset_id``: its copy-cluster standing id and its long-prefix key."""
    keys: list[tuple[str, str]] = []
    standing = clusters.get(asset_id)
    if standing:
        keys.append(("copy of", standing))
    kind, _title, text, _rel = texts_map.get(asset_id, ("", "", "", ""))
    prefix_key = _dedupe_key(kind, text)
    if prefix_key is not None:
        keys.append(prefix_key)
    return tuple(keys)


def _fold_key(
    asset_id: str,
    texts_map: dict[str, tuple[str, str, str, str]],
    clusters: dict[str, str],
) -> tuple[str, str] | None:
    """Primary dedupe key for ``asset_id`` (copy cluster first, else long-passage head)."""
    keys = _fold_keys(asset_id, texts_map, clusters)
    return keys[0] if keys else None


def _mark_copies(store: Store, hits: list[dict[str, Any]], clusters: dict[str, str]) -> list[dict[str, Any]]:
    """Say on each hit which other assets are copies of it: ``canonical_id``, the asset the near-duplicate
    pass chose to stand for them, ``copies`` (ids, at most ten) and ``copy_count``. The hit itself stays
    the copy that matched: it is what the query found, and the others say where else it is."""
    for hit in hits:
        standing = clusters.get(hit["asset_id"])
        if not standing:
            continue
        cluster = set(store.duplicates_of([standing]).get(standing, ())) | {standing}
        cluster.discard(hit["asset_id"])
        hit["canonical_id"] = standing
        hit["copies"] = sorted(cluster)[:_COPIES_SHOWN]
        hit["copy_count"] = len(cluster)
    return hits


def fold_copies(store: Store, hits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Fold hits that are copies of one another, keeping the best ranked of each and saying so on it."""
    clusters = copy_clusters(store, [hit["asset_id"] for hit in hits])
    if not clusters:
        return hits
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for hit in hits:
        standing = clusters.get(hit["asset_id"])
        if standing is not None:
            if standing in seen:
                continue
            seen.add(standing)
        out.append(hit)
    return _mark_copies(store, out, clusters)


def _word_page(store: Store, query: SearchQuery, alias_text: str) -> tuple[list[dict[str, Any]], int]:
    """A page of word hits with copies folded. More is ranked than asked for, so folding leaves the page full."""
    need = max(query.limit + query.offset, 1)
    wide = replace(query, limit=min(max(need * 3, 12), 500), offset=0)
    if alias_text:
        hits, total = _word_search_with_aliases(store, wide, alias_text)
    else:
        hits, total = run_search(store, wide)
    return fold_copies(store, hits)[query.offset : query.offset + query.limit], total


def _short_path(rel_path: str) -> str:
    norm = (rel_path or "").replace("\\", "/").strip("/")
    if not norm:
        return ""
    return "/".join(norm.split("/")[-2:])


def _rerank_passage(kind: str, title: str, text: str, rel_path: str, query_text: str | None = None) -> str:
    windowed = _query_centered_window(text, query_text, max_chars=_RERANK_WINDOW_CHARS)
    body = embed_text(title, windowed)
    short = _short_path(rel_path)
    header = f"[{kind}] {short}".strip() if short else f"[{kind}]"
    return f"{header} | {body}" if body else header


def _asset_texts(store: Store, asset_ids: list[str]) -> dict[str, tuple[str, str, str, str]]:
    out: dict[str, tuple[str, str, str, str]] = {}
    unique = list(dict.fromkeys(asset_ids))
    for start in range(0, len(unique), 400):
        chunk = unique[start : start + 400]
        marks = ",".join("?" * len(chunk))
        for row in store.conn.execute(
            f"SELECT a.asset_id, a.kind, a.title, a.text, COALESCE(MIN(f.rel_path), '') AS rel_path "
            f"FROM assets a "
            f"LEFT JOIN file_assets fa ON fa.asset_id = a.asset_id "
            f"LEFT JOIN files f ON f.file_id = fa.file_id "
            f"WHERE a.asset_id IN ({marks}) GROUP BY a.asset_id",
            chunk,
        ):
            out[row["asset_id"]] = (
                row["kind"] or "", row["title"] or "", row["text"] or "", row["rel_path"] or ""
            )
    return out


def _dedupe_items(
    items: list[Any],
    get_id: Any,
    texts_map: dict[str, tuple[str, str, str, str]],
    clusters: dict[str, str] | None = None,
) -> list[Any]:
    out: list[Any] = []
    seen: set[tuple[str, str]] = set()
    clusters = clusters or {}
    for item in items:
        keys = _fold_keys(get_id(item), texts_map, clusters)
        if keys:
            if any(k in seen for k in keys):
                continue
            seen.update(keys)
        out.append(item)
    return out


def _word_search_with_aliases(store: Store, query: SearchQuery, alias_text: str) -> tuple[list[dict[str, Any]], int]:
    """Supplement low-coverage word hits with alias hits without demoting strong exact matches."""
    need = max(query.limit + query.offset, 1)
    pool = max(need * 2, 40)
    primary, total = run_search(store, replace(query, limit=pool, offset=0))
    alias_hits, alias_total = run_search(store, replace(query, text=alias_text, limit=pool, offset=0))
    if not alias_hits:
        return primary[query.offset : query.offset + query.limit], total
    strong = [hit for hit in primary if float(hit.get("coverage") or 0.0) >= 0.5]
    weak = [hit for hit in primary if float(hit.get("coverage") or 0.0) < 0.5]
    seen = {hit["asset_id"] for hit in strong}
    merged: list[dict[str, Any]] = list(strong)
    tail: list[dict[str, Any]] = []
    for hit in weak:
        aid = hit["asset_id"]
        if aid not in seen:
            seen.add(aid)
            tail.append(hit)
    n_terms = len(match_terms(query.text))
    for hit in alias_hits:
        aid = hit["asset_id"]
        if aid in seen:
            continue
        seen.add(aid)
        item = dict(hit)
        acov = float(item.get("coverage") or 0.0)
        item["coverage"] = 0.0 if n_terms else None
        if n_terms:
            item["covered"] = {"terms": 0, "of": n_terms}
        item["score"] = round(0.25 * acov * max(float(item.get("score") or 0.1), 0.1), 6)
        item["expanded_match"] = True
        tail.append(item)
    merged.extend(tail)
    return merged[query.offset : query.offset + query.limit], max(total, len(merged), alias_total)


def hybrid_search(
    store: Store,
    query: SearchQuery,
    *,
    encoder: Encoder | None = None,
    reranker: Reranker | None = None,
    mode: str = "auto",
    expand: bool = True,
    extra_synonyms: tuple[SynonymGroup, ...] = (),
) -> tuple[list[dict[str, Any]], int]:
    """Run word, vector, or RRF hybrid search (with optional local reranker) depending on ``mode``."""
    if mode not in ("auto", "word", "vector", "hybrid"):
        raise ValueError(f"unknown search mode {mode!r}; expected auto, word, vector, or hybrid")
    if not query.text or query.min_coverage > 0:
        if query.min_coverage > 0 and query.text:
            need = max(query.limit + query.offset, 1)
            wide = replace(query, limit=min(max(need * 3, 12), 500), offset=0)
            hits, total = run_search(store, wide)
            return fold_copies(store, hits)[query.offset : query.offset + query.limit], total
        return run_search(store, query)
    expansion = expand_terms(query.text, extra_groups=extra_synonyms) if expand else None
    alias_text = " ".join(expansion.added_terms) if expansion and expansion.added_terms else ""

    has_vectors = encoder is not None and store.vector_count(encoder.name) > 0
    if mode == "word" or (mode == "auto" and not has_vectors):
        return _word_page(store, query, alias_text)
    if mode == "auto":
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
        raw_ranked = vector_rank(store, encoder, query.text, k=max(need * 4, 80), allowed_ids=allowed)
        if alias_text:
            by_sim: dict[str, float] = dict(raw_ranked)
            for aid, sim in vector_rank(store, encoder, alias_text, k=max(need * 2, 40), allowed_ids=allowed):
                by_sim[aid] = max(by_sim.get(aid, -1e9), 0.88 * sim)
            raw_ranked = sorted(by_sim.items(), key=lambda item: -item[1])
        texts_map = _asset_texts(store, [aid for aid, _sim in raw_ranked])
        clusters = copy_clusters(store, [aid for aid, _sim in raw_ranked])
        ranked = _dedupe_items(raw_ranked, lambda item: item[0], texts_map, clusters)
        page = ranked[query.offset : query.offset + query.limit]
        hits: list[dict[str, Any]] = []
        for aid, sim in page:
            hit = _hit_from_asset(store, aid, query.text, score=sim, terms=0, similarity=sim, mode="vector")
            if hit is not None:
                hits.append(hit)
        return _mark_copies(store, hits, clusters), len(ranked)

    # Hybrid: deduplicate cloned passages, combine word + vector (+ optional alias recall)
    # by coverage-squared RRF, then optionally rescore an adaptive candidate pool.
    pool = max(need * 2, 60)
    word_hits, word_total = run_search(store, replace(query, limit=pool, offset=0))
    vec_ranked = vector_rank(store, encoder, query.text, k=pool, allowed_ids=allowed)
    alias_hits: list[dict[str, Any]] = []
    alias_vec: list[tuple[str, float]] = []
    if alias_text:
        alias_pool = max(pool // 2, 30)
        alias_hits, _ = _run_search(
            store, replace(query, text=alias_text, limit=alias_pool, offset=0), count_total=False
        )
        alias_vec = vector_rank(store, encoder, alias_text, k=alias_pool, allowed_ids=allowed)
    if not vec_ranked and not alias_vec and reranker is None:
        return fold_copies(store, word_hits)[query.offset : query.offset + query.limit], word_total

    all_ids = (
        [hit["asset_id"] for hit in word_hits]
        + [aid for aid, _sim in vec_ranked]
        + [hit["asset_id"] for hit in alias_hits]
        + [aid for aid, _sim in alias_vec]
    )
    texts_map = _asset_texts(store, all_ids)
    # Copies marked by the near-duplicate pass fold into one candidate, whichever list they came from.
    clusters = copy_clusters(store, all_ids)
    wh_dedup = _dedupe_items(word_hits, lambda h: h["asset_id"], texts_map, clusters)
    vec_dedup = _dedupe_items(vec_ranked, lambda item: item[0], texts_map, clusters)
    awh_dedup = _dedupe_items(alias_hits, lambda h: h["asset_id"], texts_map, clusters)
    avec_dedup = _dedupe_items(alias_vec, lambda item: item[0], texts_map, clusters)

    word_by_id = {hit["asset_id"]: hit for hit in wh_dedup}
    cov_by_id = {
        hit["asset_id"]: (float(hit["coverage"]) if hit.get("coverage") is not None else 1.0)
        for hit in wh_dedup
    }
    alias_cov_by_id = {
        hit["asset_id"]: (float(hit["coverage"]) if hit.get("coverage") is not None else 1.0)
        for hit in awh_dedup
    }
    sim_by_id = dict(vec_dedup)
    w_word, w_vec, w_alias_word, w_alias_vec = _classify_query_weights(query.text)
    votes: dict[str, float] = {}
    for pos, hit in enumerate(wh_dedup):
        aid = hit["asset_id"]
        cov = cov_by_id[aid]
        votes[aid] = votes.get(aid, 0.0) + (w_word * (cov ** 2)) / (60 + pos + 1)
    for pos, (aid, _sim) in enumerate(vec_dedup):
        votes[aid] = votes.get(aid, 0.0) + w_vec / (60 + pos + 1)
    for pos, hit in enumerate(awh_dedup):
        aid = hit["asset_id"]
        acov = alias_cov_by_id[aid]
        votes[aid] = votes.get(aid, 0.0) + (w_alias_word * (acov ** 2)) / (60 + pos + 1)
    for pos, (aid, _sim) in enumerate(avec_dedup):
        votes[aid] = votes.get(aid, 0.0) + w_alias_vec / (60 + pos + 1)
    fused_raw = sorted(votes.items(), key=lambda item: -item[1])
    fused = _dedupe_items(fused_raw, lambda item: item[0], texts_map, clusters)
    sib_boosts = _sibling_context_boosts(
        store,
        [aid for aid, _score in fused[:_SIBLING_TOP_CANDIDATES]],
        texts_map,
        query.text,
        extra_synonyms=extra_synonyms,
        expand=expand,
    )

    final_order: list[tuple[str, float, float | None]]
    if reranker is not None and fused and query.offset < max(need, 16):
        pool_rerank = max(need, 24 if alias_text else 16)
        top_cov = max((cov_by_id.get(h["asset_id"], 0.0) for h in wh_dedup[:3]), default=0.0)
        if alias_text and top_cov < 0.75:
            w_take, v_take, aw_take, av_take = 4, 8, 6, 6
        else:
            w_take, v_take, aw_take, av_take = 8, 8, 4, 4
        rerank_ids: list[str] = []
        seen_pool: set[Any] = set()
        skipped_records: list[str] = []
        record_cap = 3 if not query.kinds else pool_rerank
        record_seen = 0

        def kind_of(aid: str) -> str:
            return texts_map.get(aid, ("", "", "", ""))[0]

        def _add_pool(aid: str, *, allow_overflow_record: bool = False) -> None:
            nonlocal record_seen
            if aid in seen_pool:
                return
            keys = _fold_keys(aid, texts_map, clusters)
            if keys and any(k in seen_pool for k in keys):
                return
            if not allow_overflow_record and kind_of(aid) == "record" and record_seen >= record_cap:
                if aid not in skipped_records:
                    skipped_records.append(aid)
                return
            seen_pool.add(aid)
            if keys:
                seen_pool.update(keys)
            if kind_of(aid) == "record":
                record_seen += 1
            rerank_ids.append(aid)

        for hit in wh_dedup[:w_take]:
            if len(rerank_ids) >= pool_rerank:
                break
            _add_pool(hit["asset_id"])
        for aid, _sim in vec_dedup[:v_take]:
            if len(rerank_ids) >= pool_rerank:
                break
            _add_pool(aid)
        if alias_text:
            for hit in awh_dedup[:aw_take]:
                if len(rerank_ids) >= pool_rerank:
                    break
                _add_pool(hit["asset_id"])
            for aid, _sim in avec_dedup[:av_take]:
                if len(rerank_ids) >= pool_rerank:
                    break
                _add_pool(aid)
        for aid, _score in fused:
            if len(rerank_ids) >= pool_rerank:
                break
            _add_pool(aid)
        for aid in skipped_records:
            if len(rerank_ids) >= pool_rerank:
                break
            _add_pool(aid, allow_overflow_record=True)

        passages = [
            _rerank_passage(*texts_map.get(aid, ("", "", "", "")), query_text=query.text)
            for aid in rerank_ids
        ]
        rr_scores = _rerank_with_cache(store, reranker, query.text, passages)
        reranked: dict[str, float] = {aid: float(rr) for aid, rr in zip(rerank_ids, rr_scores, strict=True)}
        # Nothing in the pool that the reranker finds relevant (or flat score spread): the pool
        # was too narrow, not the library too poor. Read the next candidates in fused order, capped
        # at _DEEPEN_ROUNDS so latency stays bounded.
        for _round in range(_DEEPEN_ROUNDS):
            if not _should_deepen(reranked):
                break
            more: list[str] = []
            for aid, _score in fused:
                if aid in reranked or aid in seen_pool:
                    continue
                if kind_of(aid) == "record" and record_seen >= record_cap:
                    if aid not in skipped_records:
                        skipped_records.append(aid)
                    continue
                seen_pool.add(aid)
                if kind_of(aid) == "record":
                    record_seen += 1
                more.append(aid)
                if len(more) >= pool_rerank:
                    break
            if not more:
                for aid in skipped_records:
                    if aid in reranked or aid in seen_pool:
                        continue
                    seen_pool.add(aid)
                    more.append(aid)
                    if len(more) >= pool_rerank:
                        break
            if not more:
                break
            deeper = _rerank_with_cache(
                store,
                reranker,
                query.text,
                [_rerank_passage(*texts_map.get(aid, ("", "", "", "")), query_text=query.text) for aid in more],
            )
            reranked.update(zip(more, (float(rr) for rr in deeper), strict=True))
        # The partial-coverage and alias bonuses are relative to how confident the
        # reranker is about the best of what it read. An absolute bonus decided the
        # order wherever the reranker found nothing strongly relevant: every score
        # near zero, and a 0.05-coverage term that barely matched outranked the
        # passage the reranker liked four to eighty times more (measured on a real
        # library, where pieces of one scratch dump held a paraphrased question's
        # answer out of the page). At a best of 0.5 and above the old weight stands
        # unchanged; an exact hit on every word of the question keeps its absolute
        # anchor either way.
        confidence = min(2.0 * max(reranked.values(), default=0.0), 1.0)
        tiers: dict[str, str] = {}
        for start in range(0, len(reranked), 400):
            chunk = list(reranked)[start : start + 400]
            marks = ",".join("?" * len(chunk))
            for row in store.conn.execute(
                f"SELECT asset_id, COALESCE(json_extract(fields_json, '$.fidelity_tier'), "
                f"json_extract(fields_json, '$.channel')) AS tier FROM assets "
                f"WHERE asset_id IN ({marks})",
                chunk,
            ):
                tiers[str(row["asset_id"])] = row["tier"] or ""
        rescored: list[tuple[str, float, float]] = []
        for aid, rr in reranked.items():
            cov = cov_by_id.get(aid, 0.0)
            word_bonus = (0.15 * cov) if cov >= 0.99 else (0.05 * cov * confidence)
            alias_bonus = 0.08 * (alias_cov_by_id.get(aid, 0.0) ** 2) * confidence
            bonus = max(word_bonus, alias_bonus)
            kind = texts_map.get(aid, ("", "", "", ""))[0]
            # A dump record and a stand-in-channel run or trial are weak evidence of what was
            # actually designed: every other consumer of the library treats them as
            # second-class (the prior pack leaves stand-in points out, the spec
            # finder skips them), so the ranking does not hand them a page place
            # over a passage that answers the question.
            weak_penalty = 0.04 if (not query.kinds and (kind == "record" or (
                kind in ("design_run", "eval_point") and tiers.get(aid) == "fake"))) else 0.0
            sib_bonus = sib_boosts.get(aid, 0.0)
            rescored.append((aid, 0.85 * float(rr) + bonus + sib_bonus - weak_penalty, float(rr)))
        rescored.sort(key=lambda item: -item[1])
        reranked_ids = {aid for aid, _s, _r in rescored}
        final_order = list(rescored)
        min_rescored = min((s for _a, s, _r in rescored), default=0.0)
        base_rrf = fused[0][1] if fused else 1.0
        for aid, rrf_score in fused:
            if aid not in reranked_ids:
                ratio = rrf_score / base_rrf if base_rrf else 0.0
                if min_rescored > 0.0:
                    tail_s = (min_rescored * 0.5) * ratio
                else:
                    # Keep un-reranked tail strictly below every penalized reranked hit and monotonic in RRF.
                    tail_s = (min_rescored - 1e-3) - (1.0 - ratio) * 0.1
                final_order.append((aid, tail_s, None))
    else:
        if sib_boosts:
            base_rrf = fused[0][1] if fused else 0.0
            boosted = [(aid, rrf_score + sib_boosts.get(aid, 0.0) * base_rrf * 2.0, None) for aid, rrf_score in fused]
            boosted.sort(key=lambda item: -item[1])
            final_order = boosted
        else:
            final_order = [(aid, rrf_score, None) for aid, rrf_score in fused]

    n_terms = len(match_terms(query.text))
    combined: list[dict[str, Any]] = []
    for aid, score, rr_val in final_order[query.offset : query.offset + query.limit]:
        if aid in word_by_id:
            item = dict(word_by_id[aid])
            item["score"] = round(score, 6)
            if aid in sim_by_id:
                item["similarity"] = sim_by_id[aid]
            if rr_val is not None:
                item["rerank_score"] = round(rr_val, 4)
            item["retrieval_mode"] = "hybrid"
            combined.append(item)
        else:
            item = _hit_from_asset(
                store, aid, query.text, score=score, terms=n_terms,
                similarity=sim_by_id.get(aid), mode="hybrid",
            )
            if item is not None:
                if rr_val is not None:
                    item["rerank_score"] = round(rr_val, 4)
                combined.append(item)
    return _mark_copies(store, combined, clusters), max(word_total, len(final_order))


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
