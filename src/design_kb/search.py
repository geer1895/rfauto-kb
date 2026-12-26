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
import time
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from .graph import ppr_expand
from .store import Store, embed_text
from .synonyms import SynonymGroup, expand_terms
from .textutil import make_snippet, match_terms, meaningful, tokenize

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
_SMALL_FILTER_LIMIT = 2500
_ALIAS_PRUNE_TRIGGER = 8
_ALIAS_PRUNE_KEEP = 10
_ALIAS_BROAD_RATIO = 0.25
_PARENT_CTX_MAX_CHARS = 450
_PARENT_CTX_TOTAL_CHARS = 260
_SIBLING_DRILLDOWN_TOP_FILES = 8
_SIBLING_DRILLDOWN_MAX_FILE_SECTIONS = 25  # P-112 safety: never drill into mega-index files
_SIBLING_DRILLDOWN_MAX_CHARS = 800
_SIBLING_DRILLDOWN_MAX_TOTAL = 4
_SIBLING_DRILLDOWN_MAX_PER_FILE = 2
_ANCHOR_MAX_DF_RATIO = 0.05
_ANCHOR_MAX_TERMS = 3
_ALIAS_FTS_MAX_KEEP = 8
_DRILLDOWN_MIN_RERANK = 0.15
_STAGE1_FAST_MIN_SUM_DF = 3000
_PROSE_KINDS = frozenset({"document", "section", "chunk"})

_CJK_CHAR = re.compile(r"[\u4e00-\u9fff]")
_QUESTION_CUE = re.compile(
    r"(?:\b(?:what|how|why|where|which)\b|怎样|怎么|为什么|多少|什么|哪里|哪些)",
    re.IGNORECASE,
)
_LOG_OR_CODE_CUE = re.compile(
    r"(?:\.log\b|\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b|\b0x[0-9a-fA-F]+\b|\b(?:err(?:or)?[_-]?\d+|code\s*\d+|[A-Z]{2,}-\d+)\b)",
    re.IGNORECASE,
)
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
_STOP_ANCHOR_TOKENS = _STOP_SIBLING_TOKENS | frozenset({
    "did", "could", "should", "would", "will", "shall", "may", "might", "must", "any", "our", "your",
    "their", "his", "her", "have", "has", "had", "been", "being", "than", "then", "also", "between",
    "doc", "docs", "file", "files", "ghz", "mhz", "khz", "hz", "mm", "cm", "um", "nm", "mil", "mils",
    "db", "dbm", "ohm", "ohms", "deg", "degree", "degrees", "rad", "sec", "ms", "ns", "ps", "pct",
    "percent", "nominal", "width", "widths", "length", "lengths", "height", "size", "sizes",
    "哪个", "为什么", "多少", "参数", "数值", "宽度", "长度", "高度", "设计", "结果", "数据", "问题",
    "方法", "说明",
})


# ------------------------------------------------- lightweight Porter stemmer
# Matches SQLite FTS5's ``porter unicode61`` tokenizer closely for small-set
# Python scoring, in-memory alias overlap, and fts5vocab DF probes.
_PORTER_STEP2 = (
    ("ational", "ate"), ("tional", "tion"), ("enci", "ence"), ("anci", "ance"),
    ("izer", "ize"), ("bli", "ble"), ("alli", "al"), ("entli", "ent"), ("eli", "e"),
    ("ousli", "ous"), ("ization", "ize"), ("ation", "ate"), ("ator", "ate"),
    ("alism", "al"), ("iveness", "ive"), ("fulness", "ful"), ("ousness", "ous"),
    ("aliti", "al"), ("iviti", "ive"), ("biliti", "ble"), ("logi", "log"),
)
_PORTER_STEP3 = (
    ("icate", "ic"), ("ative", ""), ("alize", "al"), ("iciti", "ic"),
    ("ical", "ic"), ("ful", ""), ("ness", ""),
)
_PORTER_STEP4 = (
    "al", "ance", "ence", "er", "ic", "able", "ible", "ant", "ement",
    "ment", "ent", "ion", "ou", "ism", "ate", "iti", "ous", "ive", "ize",
)


def _p_is_cons(word: str, i: int) -> bool:
    ch = word[i]
    if ch in "aeiou":
        return False
    if ch == "y":
        return True if i == 0 else not _p_is_cons(word, i - 1)
    return True


def _p_measure(stem: str) -> int:
    m = 0
    n = len(stem)
    i = 0
    while i < n and _p_is_cons(stem, i):
        i += 1
    while i < n:
        while i < n and not _p_is_cons(stem, i):
            i += 1
        if i >= n:
            break
        m += 1
        while i < n and _p_is_cons(stem, i):
            i += 1
    return m


def _p_has_vowel(stem: str) -> bool:
    return any(not _p_is_cons(stem, i) for i in range(len(stem)))


def _p_double_cons(stem: str) -> bool:
    return len(stem) >= 2 and stem[-1] == stem[-2] and _p_is_cons(stem, len(stem) - 1)


def _p_cvc(stem: str) -> bool:
    if len(stem) < 3:
        return False
    return (
        _p_is_cons(stem, len(stem) - 1)
        and not _p_is_cons(stem, len(stem) - 2)
        and _p_is_cons(stem, len(stem) - 3)
        and stem[-1] not in "wxy"
    )


def _porter_stem(word: str) -> str:
    """Classic Porter (1980) stemmer for lowercase ASCII alphabetic words."""
    w = word.lower()
    if len(w) <= 2 or not (w.isascii() and w.isalpha()):
        return w
    # Step 1a
    if w.endswith("sses"):
        w = w[:-2]
    elif w.endswith("ies"):
        w = w[:-2]
    elif not w.endswith("ss") and w.endswith("s"):
        w = w[:-1]
    # Step 1b
    step1b_extra = False
    if w.endswith("eed"):
        stem = w[:-3]
        if _p_measure(stem) > 0:
            w = stem + "ee"
    elif w.endswith("ed"):
        stem = w[:-2]
        if _p_has_vowel(stem):
            w = stem
            step1b_extra = True
    elif w.endswith("ing"):
        stem = w[:-3]
        if _p_has_vowel(stem):
            w = stem
            step1b_extra = True
    if step1b_extra:
        if w.endswith(("at", "bl", "iz")):
            w += "e"
        elif _p_double_cons(w) and w[-1] not in "lsz":
            w = w[:-1]
        elif _p_measure(w) == 1 and _p_cvc(w):
            w += "e"
    # Step 1c
    if w.endswith("y") and _p_has_vowel(w[:-1]):
        w = w[:-1] + "i"
    # Step 2
    if len(w) > 3:
        for suffix, repl in _PORTER_STEP2:
            if w.endswith(suffix):
                stem = w[: -len(suffix)]
                if _p_measure(stem) > 0:
                    w = stem + repl
                break
    # Step 3
    for suffix, repl in _PORTER_STEP3:
        if w.endswith(suffix):
            stem = w[: -len(suffix)]
            if _p_measure(stem) > 0:
                w = stem + repl
            break
    # Step 4
    for suffix in _PORTER_STEP4:
        if w.endswith(suffix):
            stem = w[: -len(suffix)]
            if suffix == "ion":
                if _p_measure(stem) > 1 and stem.endswith(("s", "t")):
                    w = stem
            elif _p_measure(stem) > 1:
                w = stem
            break
    # Step 5a
    if w.endswith("e"):
        stem = w[:-1]
        m = _p_measure(stem)
        if m > 1 or (m == 1 and not _p_cvc(stem)):
            w = stem
    # Step 5b
    if _p_measure(w) > 1 and _p_double_cons(w) and w.endswith("l"):
        w = w[:-1]
    return w


def _parse_match_term(term: str) -> tuple[str, bool]:
    """Extract ``(raw_token, is_prefix)`` from a quoted FTS5 term emitted by ``match_terms``."""
    is_prefix = term.endswith('"*')
    if is_prefix and term.startswith('"'):
        return term[1:-2].lower(), True
    if term.startswith('"') and term.endswith('"'):
        return term[1:-1].lower(), False
    return term.strip('"').rstrip("*").lower(), is_prefix


def _term_matches_doc(term: str, doc_tokens: set[str], doc_stems: set[str]) -> bool:
    """Check whether one FTS5 match term hits a document's token/stem sets."""
    raw, is_prefix = _parse_match_term(term)
    if not raw:
        return False
    if is_prefix:
        return any(tok.startswith(raw) for tok in doc_tokens)
    if raw in doc_tokens:
        return True
    if raw.isascii() and raw.isalpha():
        return _porter_stem(raw) in doc_stems
    return False


def _is_natural_question(query_text: str) -> bool:
    """True for natural-language questions (>=5 tokens, interrogative cue, no log/error/snake_case)."""
    text = (query_text or "").strip()
    if not text:
        return False
    if not _QUESTION_CUE.search(text):
        return False
    if _LOG_OR_CODE_CUE.search(text):
        return False
    return len(tokenize(text)) >= 5


def _extract_query_anchors(
    store: Store,
    query_text: str,
    *,
    max_anchors: int = _ANCHOR_MAX_TERMS,
    max_df_ratio: float = _ANCHOR_MAX_DF_RATIO,
) -> list[str]:
    """Return top 1..``max_anchors`` rarest positive-DF topic anchor terms from ``query_text``.

    Uses ``assets_fts_vocab`` document frequencies via ``store.fts_term_df`` to keep
    cross-lingual synonym expansions anchored to the query's specific topology/component.
    """
    text = (query_text or "").strip()
    if not text or max_anchors <= 0:
        return []
    total_row = store.conn.execute("SELECT COUNT(*) FROM assets").fetchone()
    total_assets = int(total_row[0]) if total_row else 0
    if total_assets <= 0:
        return []

    candidates: list[str] = []
    seen: set[str] = set()
    for tok in meaningful(tokenize(text)):
        low = tok.lower()
        if low in seen or low in _STOP_ANCHOR_TOKENS:
            continue
        if _NUMBER.match(low) or low.isdigit():
            continue
        if _CJK_CHAR.search(low):
            if len(low) < 2:
                continue
        elif len(low) < 3 or not (low.isascii() and low.isalpha()):
            continue
        seen.add(low)
        candidates.append(low)
    if not candidates:
        return []

    stems = {tok: _porter_stem(tok) for tok in candidates if tok.isascii() and tok.isalpha()}
    probe_terms = list(dict.fromkeys([*candidates, *stems.values()]))
    df_map = store.fts_term_df(probe_terms)
    if not df_map:
        return []

    threshold = max_df_ratio * total_assets
    if threshold < 1.0:
        return []
    scored: list[tuple[int, int, int, str]] = []
    for idx, tok in enumerate(candidates):
        if tok in stems:
            df = max(df_map.get(tok, 0), df_map.get(stems[tok], 0))
        else:
            df = df_map.get(tok, 0)
        if 0 < df <= threshold:
            scored.append((df, -len(tok), idx, tok))
    if not scored:
        return []
    scored.sort()
    return [tok for _df, _neg_len, _idx, tok in scored[:max_anchors]]


def _prune_alias_terms(
    store: Store,
    alias_text: str,
    *,
    max_trigger: int = _ALIAS_PRUNE_TRIGGER,
    max_keep: int = _ALIAS_PRUNE_KEEP,
    max_df_ratio: float = _ALIAS_BROAD_RATIO,
    phrases: Sequence[str] | None = None,
) -> str:
    """Prune overly broad plain-ASCII alias tokens using ``assets_fts_vocab`` document frequencies.

    Splits on whitespace so CJK phrases and compound identifiers (e.g. ``nrw_extract``,
    ``series_w_mm``) are never shredded into bigrams or dropped as broad terms.
    When ``phrases`` are supplied (in round-robin synonym-group order from ``expand_terms``),
    selects fairly across phrases so no single multi-word phrase starves the cap.
    Falls back cleanly to the original ``alias_text`` when vocabulary stats are absent.
    """
    raw_tokens: list[str] = []
    seen_low: set[str] = set()
    for t in (alias_text or "").split():
        cleaned = t.strip()
        low = cleaned.lower()
        if cleaned and low not in seen_low:
            seen_low.add(low)
            raw_tokens.append(cleaned)
    if len(raw_tokens) <= max_trigger:
        return alias_text
    total_row = store.conn.execute("SELECT COUNT(*) FROM assets").fetchone()
    total_assets = int(total_row[0]) if total_row else 0
    if total_assets <= 0:
        return alias_text

    ascii_tokens = [tok for tok in raw_tokens if tok.isascii() and tok.isalpha()]
    if not ascii_tokens:
        ordered = sorted(
            enumerate(raw_tokens),
            key=lambda it: (0 if ("_" in it[1] or len(it[1]) <= 4) else 1, len(it[1]) if len(it[1]) > 4 else 0, it[0]),
        )
        return " ".join(tok for _i, tok in ordered[:max_keep])

    lowered = {tok: tok.lower() for tok in ascii_tokens}
    stems = {tok: _porter_stem(tok) for tok in ascii_tokens}
    probe_terms = list(dict.fromkeys([*lowered.values(), *stems.values()]))
    df_map = store.fts_term_df(probe_terms)
    if not df_map:
        return " ".join(raw_tokens)

    df_of: dict[str, int] = {}
    for tok in raw_tokens:
        if tok.isascii() and tok.isalpha():
            df_of[tok] = max(df_map.get(lowered[tok], 0), df_map.get(stems[tok], 0))
        else:
            df_of[tok] = 0

    threshold = max_df_ratio * total_assets
    narrow = [
        tok for tok in raw_tokens
        if not (tok.isascii() and tok.isalpha()) or df_of[tok] <= threshold
    ]
    candidates = narrow if len(narrow) >= 2 else raw_tokens

    order_index = {tok: idx for idx, tok in enumerate(raw_tokens)}
    # Keep compound '_' identifiers and concise CJK/non-ASCII tokens (len <= 4) ahead of
    # positive-DF plain ASCII tokens, long CJK phrases (which explode into many FTS bigrams),
    # and finally zero-DF plain ASCII tokens.
    def _rank_key(tok: str) -> tuple[int, int, int]:
        is_plain_ascii = tok.isascii() and tok.isalpha()
        if not is_plain_ascii:
            if "_" in tok or len(tok) <= 4:
                return (0, 0, order_index[tok])
            return (2, len(tok), order_index[tok])
        if df_of[tok] > 0:
            return (1, df_of[tok], order_index[tok])
        return (3, 0, order_index[tok])

    if phrases:
        cand_set = set(candidates)
        phrase_buckets: list[list[str]] = []
        seen_in_bucket: set[str] = set()
        for phrase in phrases:
            toks = [t.strip() for t in phrase.split() if t.strip() and t.strip() in cand_set]
            uniq_toks = list(dict.fromkeys(toks))
            if not uniq_toks:
                continue
            uniq_toks.sort(key=_rank_key)
            # Pick 1 best representative token per phrase during round-robin selection.
            bucket = [t for t in uniq_toks if t not in seen_in_bucket][:1]
            if bucket:
                seen_in_bucket.update(bucket)
                phrase_buckets.append(bucket)
        # Order phrase buckets by their best token's rank key so concise CJK terms and
        # compound '_' identifiers are selected ahead of long CJK phrases that explode
        # into many FTS bigrams.
        phrase_buckets.sort(key=lambda b: _rank_key(b[0]))
        # Round-robin across phrase buckets so every matched synonym group gets represented.
        selected: list[str] = []
        round_idx = 0
        while len(selected) < max_keep and phrase_buckets:
            progressed = False
            for bucket in phrase_buckets:
                if round_idx >= len(bucket):
                    continue
                selected.append(bucket[round_idx])
                progressed = True
                if len(selected) >= max_keep:
                    break
            if not progressed:
                break
            round_idx += 1
        if len(selected) < max_keep:
            chosen = set(selected)
            for tok in sorted(candidates, key=_rank_key):
                if tok not in chosen:
                    selected.append(tok)
                    chosen.add(tok)
                    if len(selected) >= max_keep:
                        break
        return " ".join(selected)

    ranked = sorted(candidates, key=_rank_key)
    return " ".join(ranked[:max_keep])


_RF_UNIT_SCALE_GHZ = {
    "hz": 1e-9,
    "khz": 1e-6,
    "mhz": 1e-3,
    "ghz": 1.0,
}
_RF_FREQ_RANGE_RE = re.compile(
    r"(?<![a-z0-9.])(\d+(?:\.\d+)?)\s*[-–~]\s*(\d+(?:\.\d+)?)\s*(ghz|mhz|khz|hz)\b",
    re.IGNORECASE,
)
_RF_FREQ_SINGLE_RE = re.compile(
    r"(?<![a-z0-9.])(\d+(?:\.\d+)?(?:e[+-]?\d+)?)\s*(ghz|mhz|khz|hz)\b",
    re.IGNORECASE,
)
_RF_S11_RE = re.compile(
    r"\bs11\s*(<=|>=|<|>|=)\s*(-?\d+(?:\.\d+)?)\s*(?:db)?\b",
    re.IGNORECASE,
)
_RF_RL_RE = re.compile(
    r"\b(?:return\s*loss|rl)\s*(>=|>|<=|<|=)\s*(\d+(?:\.\d+)?)\s*(?:db)?\b",
    re.IGNORECASE,
)
_RF_S21_RE = re.compile(
    r"\bs21\s*(<=|>=|<|>|=)\s*(-?\d+(?:\.\d+)?)\s*(?:db)?\b",
    re.IGNORECASE,
)
_RF_BW_RE = re.compile(
    r"\b(?:f?bw|bandwidth)\s*(>=|>|<=|<|=)\s*(\d+(?:\.\d+)?)\s*(%|pct|ghz|mhz)?\b",
    re.IGNORECASE,
)
_RF_Q_RE = re.compile(
    r"\bq(?:_?l|loaded)?\s*(>=|>|<=|<|=)\s*(\d+(?:\.\d+)?)\b",
    re.IGNORECASE,
)
_RF_ER_RE = re.compile(
    r"\b(?:er|eps_r|dk)\s*(=|<=|>=|<|>)\s*(\d+(?:\.\d+)?)\b",
    re.IGNORECASE,
)


def _extract_rf_numeric_constraints(query_text: str | None) -> dict[str, Any]:
    """Parse unit-aware numeric RF constraints from free-text queries (pure stdlib)."""
    text = (query_text or "").strip()
    if not text:
        return {}
    constraints: dict[str, Any] = {}
    range_match = _RF_FREQ_RANGE_RE.search(text)
    if range_match:
        lo_raw = float(range_match.group(1))
        hi_raw = float(range_match.group(2))
        scale = _RF_UNIT_SCALE_GHZ[range_match.group(3).lower()]
        lo_g, hi_g = min(lo_raw, hi_raw) * scale, max(lo_raw, hi_raw) * scale
        if hi_g > 0.0:
            constraints["f_range_ghz"] = (lo_g, hi_g)
            constraints["f_ghz"] = 0.5 * (lo_g + hi_g)
    else:
        f_match = _RF_FREQ_SINGLE_RE.search(text)
        if f_match:
            val_g = float(f_match.group(1)) * _RF_UNIT_SCALE_GHZ[f_match.group(2).lower()]
            if val_g > 0.0:
                constraints["f_ghz"] = val_g

    s11_m = _RF_S11_RE.search(text)
    if s11_m:
        constraints["s11_db"] = (s11_m.group(1), float(s11_m.group(2)))
    else:
        rl_m = _RF_RL_RE.search(text)
        if rl_m:
            op = rl_m.group(1)
            inv_op = {">=": "<=", ">": "<", "<=": ">=", "<": ">", "=": "="}[op]
            constraints["s11_db"] = (inv_op, -abs(float(rl_m.group(2))))

    s21_m = _RF_S21_RE.search(text)
    if s21_m:
        constraints["s21_db"] = (s21_m.group(1), float(s21_m.group(2)))

    bw_m = _RF_BW_RE.search(text)
    if bw_m:
        op, val, unit = bw_m.group(1), float(bw_m.group(2)), (bw_m.group(3) or "%").lower()
        if unit in ("%", "pct"):
            constraints["bw_pct"] = (op, val)
        elif unit in ("ghz", "mhz"):
            constraints["bw_ghz"] = (op, val * _RF_UNIT_SCALE_GHZ[unit])

    q_m = _RF_Q_RE.search(text)
    if q_m:
        constraints["q_loaded"] = (q_m.group(1), float(q_m.group(2)))

    er_m = _RF_ER_RE.search(text)
    if er_m:
        constraints["er"] = (er_m.group(1), float(er_m.group(2)))

    return constraints


def _cmp_num(actual: float, op: str, target: float) -> bool:
    if op == "<=":
        return actual <= target
    if op == "<":
        return actual < target
    if op == ">=":
        return actual >= target
    if op == ">":
        return actual > target
    return abs(actual - target) <= max(1e-6, 0.02 * abs(target))


def _structured_rf_rank(
    store: Store,
    constraints: dict[str, Any],
    *,
    allowed_ids: set[str] | None = None,
    limit: int = 60,
    exclude_nda: bool = True,
) -> list[tuple[str, float]]:
    """Rank ``design_facets`` and ``waveform_features`` rows matching unit-aware RF constraints."""
    if not constraints or limit <= 0:
        return []
    nda_blocked: set[str] = set()
    if exclude_nda:
        try:
            from .causal_graph import nda_asset_ids

            nda_blocked = nda_asset_ids(store)
        except Exception:
            nda_blocked = set()

    rows_by_id: dict[str, dict[str, Any]] = {}
    try:
        for row in store.conn.execute(
            "SELECT df.asset_id, df.f_min_ghz, df.f_max_ghz, df.bw_pct, "
            "df.s11_max_db, df.s11_min_db, df.s21_min_db, df.er, "
            "wf.f_res_ghz, wf.s11_min_db AS wf_s11_min_db, wf.fbw_10db_pct, "
            "wf.q_loaded, wf.s21_min_db AS wf_s21_min_db "
            "FROM design_facets df "
            "LEFT JOIN waveform_features wf ON wf.asset_id = df.asset_id"
        ).fetchall():
            aid = str(row["asset_id"])
            if aid in nda_blocked or (allowed_ids is not None and aid not in allowed_ids):
                continue
            rows_by_id[aid] = dict(row)
    except Exception:
        pass

    try:
        for row in store.conn.execute(
            "SELECT asset_id, f_res_ghz, s11_min_db AS wf_s11_min_db, "
            "fbw_10db_pct, q_loaded, s21_min_db AS wf_s21_min_db "
            "FROM waveform_features"
        ).fetchall():
            aid = str(row["asset_id"])
            if aid in rows_by_id or aid in nda_blocked or (allowed_ids is not None and aid not in allowed_ids):
                continue
            rows_by_id[aid] = dict(row)
    except Exception:
        pass

    if not rows_by_id:
        return []

    scored: list[tuple[str, float]] = []
    total_checks = 0
    for key in ("f_range_ghz", "f_ghz", "s11_db", "s21_db", "bw_pct", "bw_ghz", "q_loaded", "er"):
        if key in constraints:
            if key == "f_ghz" and "f_range_ghz" in constraints:
                continue
            total_checks += 1
    if total_checks <= 0:
        return []

    for aid, r in rows_by_id.items():
        pts = 0.0
        f_lo = r.get("f_min_ghz")
        f_hi = r.get("f_max_ghz")
        f_res = r.get("f_res_ghz")
        if "f_range_ghz" in constraints:
            q_lo, q_hi = constraints["f_range_ghz"]
            if f_lo is not None and f_hi is not None and float(f_hi) >= q_lo and float(f_lo) <= q_hi:
                pts += 1.0
            elif f_res is not None and q_lo <= float(f_res) <= q_hi:
                pts += 1.0
        elif "f_ghz" in constraints:
            q_f = constraints["f_ghz"]
            if f_lo is not None and f_hi is not None:
                c_lo, c_hi = float(f_lo), float(f_hi)
                if c_lo <= q_f <= c_hi:
                    pts += 1.0
                else:
                    center = 0.5 * (c_lo + c_hi)
                    if center > 0.0:
                        rel = abs(q_f - center) / max(center, q_f)
                        if rel <= 0.25:
                            pts += max(0.0, 1.0 - rel / 0.25)
            elif f_res is not None and float(f_res) > 0.0:
                rel = abs(q_f - float(f_res)) / max(float(f_res), q_f)
                if rel <= 0.25:
                    pts += max(0.0, 1.0 - rel / 0.25)

        if "s11_db" in constraints:
            op, tgt = constraints["s11_db"]
            cand = r.get("s11_max_db") if op in ("<=", "<") else r.get("s11_min_db")
            if cand is None:
                cand = r.get("wf_s11_min_db")
            if cand is None:
                cand = r.get("s11_min_db")
            if cand is not None and _cmp_num(float(cand), op, tgt):
                pts += 1.0

        if "s21_db" in constraints:
            op, tgt = constraints["s21_db"]
            cand = r.get("s21_min_db") if r.get("s21_min_db") is not None else r.get("wf_s21_min_db")
            if cand is not None and _cmp_num(float(cand), op, tgt):
                pts += 1.0

        if "bw_pct" in constraints:
            op, tgt = constraints["bw_pct"]
            cand = r.get("bw_pct") if r.get("bw_pct") is not None else r.get("fbw_10db_pct")
            if cand is not None and _cmp_num(float(cand), op, tgt):
                pts += 1.0

        if "bw_ghz" in constraints:
            op, tgt = constraints["bw_ghz"]
            if f_lo is not None and f_hi is not None:
                bw_g = max(0.0, float(f_hi) - float(f_lo))
                if _cmp_num(bw_g, op, tgt):
                    pts += 1.0

        if "q_loaded" in constraints:
            op, tgt = constraints["q_loaded"]
            cand = r.get("q_loaded")
            if cand is not None and _cmp_num(float(cand), op, tgt):
                pts += 1.0

        if "er" in constraints:
            op, tgt = constraints["er"]
            cand = r.get("er")
            if cand is not None and _cmp_num(float(cand), op, tgt):
                pts += 1.0

        if pts > 0.0:
            scored.append((aid, round(pts / total_checks, 6)))

    scored.sort(key=lambda item: (-item[1], item[0]))
    return scored[:limit]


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
    max_candidates: int | None = _SIBLING_TOP_CANDIDATES,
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

    unique_ids = list(dict.fromkeys(candidate_ids))
    if max_candidates is not None:
        unique_ids = unique_ids[:max_candidates]
    short_missing: dict[str, list[str]] = {}
    for aid in unique_ids:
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


_NDA_EXCLUDED_SQL = (
    "NOT EXISTS ("
    "SELECT 1 FROM file_assets _nfa "
    "JOIN files _nf ON _nf.file_id = _nfa.file_id "
    "JOIN roots _nr ON _nr.id = _nf.root_id "
    "WHERE _nfa.asset_id = a.asset_id AND _nr.nda != 0"
    ")"
)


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
    exclude_nda: bool = True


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
    if query.exclude_nda:
        clauses.append(_NDA_EXCLUDED_SQL)
    sql.where = " AND ".join(clauses) if clauses else "1 = 1"
    sql.params = params
    return sql


def _small_set_filtered_search(
    store: Store,
    query: SearchQuery,
    *,
    count_total: bool = True,
) -> tuple[list[dict[str, Any]], int] | None:
    """Invert filtered FTS queries when the structured filter matches <= 2500 assets.

    Scores candidate rows in Python using ``match_terms`` coverage (Porter-stemmed /
    prefix-aware to match ``assets_fts``) and lightweight BM25F weights
    (title=5.0, tags=3.0, body=1.0). Returns ``None`` when the filtered set exceeds
    the fast-path cap so the caller falls through to the SQLite FTS5 SQL path.
    """
    if not query.text or not (query.kinds or query.roots or query.exts or query.where):
        return None
    terms = match_terms(query.text)
    if not terms:
        return None
    filtered = build_query(
        store,
        SearchQuery(
            text=None,
            kinds=query.kinds,
            roots=query.roots,
            exts=query.exts,
            where=query.where,
            exclude_nda=query.exclude_nda,
        ),
    )
    rows = store.conn.execute(
        "SELECT a.asset_id, a.kind, a.title, a.level, a.method, a.locator, a.text, "
        "a.fields_json, a.tags_json, a.evidence_json "
        f"FROM assets a WHERE {filtered.where} LIMIT {_SMALL_FILTER_LIMIT + 1}",
        filtered.params,
    ).fetchall()
    if len(rows) > _SMALL_FILTER_LIMIT:
        return None
    if not rows:
        return [], 0

    parsed_terms = [_parse_match_term(t) for t in terms]
    stemmed_terms = [
        _porter_stem(raw) if (not is_pref and raw.isascii() and raw.isalpha()) else raw
        for raw, is_pref in parsed_terms
    ]
    n_docs = len(rows)
    n_terms = len(terms)
    needed = max(math.ceil(query.min_coverage * n_terms - 1e-9), 1)

    docs: list[tuple[Any, Counter[str], Counter[str], Counter[str], Counter[str], Counter[str], Counter[str], set[str], set[str]]] = []
    tot_title = tot_body = tot_tags = 0
    df = [0] * n_terms
    for row in rows:
        title_toks = tokenize(row["title"] or "")
        try:
            fields_obj = json.loads(row["fields_json"] or "{}")
        except (TypeError, ValueError):
            fields_obj = {}
        preamble = fields_obj.get("context_preamble", "") if isinstance(fields_obj, dict) else ""
        raw_body = row["text"] or ""
        body_text = f"{preamble}\n{raw_body}" if isinstance(preamble, str) and preamble else raw_body
        body_toks = tokenize(body_text)
        try:
            tags_raw = json.loads(row["tags_json"] or "[]")
        except (TypeError, ValueError):
            tags_raw = []
        tags_str = " ".join(str(t) for t in tags_raw) if isinstance(tags_raw, list) else ""
        tags_toks = tokenize(tags_str)
        tot_title += len(title_toks)
        tot_body += len(body_toks)
        tot_tags += len(tags_toks)

        c_title = Counter(title_toks)
        c_body = Counter(body_toks)
        c_tags = Counter(tags_toks)
        s_title = Counter(_porter_stem(t) for t in title_toks if t.isascii() and t.isalpha())
        s_body = Counter(_porter_stem(t) for t in body_toks if t.isascii() and t.isalpha())
        s_tags = Counter(_porter_stem(t) for t in tags_toks if t.isascii() and t.isalpha())
        all_toks = set(c_title) | set(c_body) | set(c_tags)
        all_stems = set(s_title) | set(s_body) | set(s_tags)

        for tidx, (raw, is_pref) in enumerate(parsed_terms):
            if not raw:
                continue
            if is_pref:
                matched = any(t.startswith(raw) for t in all_toks)
            elif raw in all_toks:
                matched = True
            elif raw.isascii() and raw.isalpha():
                matched = stemmed_terms[tidx] in all_stems
            else:
                matched = False
            if matched:
                df[tidx] += 1

        docs.append((row, c_title, c_body, c_tags, s_title, s_body, s_tags, all_toks, all_stems))

    avg_title = tot_title / n_docs if n_docs else 0.0
    avg_body = tot_body / n_docs if n_docs else 0.0
    avg_tags = tot_tags / n_docs if n_docs else 0.0
    idf = [math.log((n_docs - d + 0.5) / (d + 0.5) + 1.0) for d in df]
    k1 = 1.2
    b = 0.75

    def _field_tf(
        c_tok: Counter[str],
        c_stem: Counter[str],
        raw: str,
        is_pref: bool,
        stem: str,
    ) -> int:
        if is_pref:
            return sum(cnt for tok, cnt in c_tok.items() if tok.startswith(raw))
        if raw.isascii() and raw.isalpha():
            return c_stem.get(stem, 0) or c_tok.get(raw, 0)
        return c_tok.get(raw, 0)

    scored: list[tuple[int, float, str, Any]] = []
    for row, c_title, c_body, c_tags, s_title, s_body, s_tags, all_toks, all_stems in docs:
        covered = 0
        bm25 = 0.0
        len_t = sum(c_title.values())
        len_b = sum(c_body.values())
        len_g = sum(c_tags.values())
        for tidx, (raw, is_pref) in enumerate(parsed_terms):
            if not raw:
                continue
            if is_pref:
                hit_term = any(t.startswith(raw) for t in all_toks)
            elif raw in all_toks:
                hit_term = True
            elif raw.isascii() and raw.isalpha():
                hit_term = stemmed_terms[tidx] in all_stems
            else:
                hit_term = False
            if not hit_term:
                continue
            covered += 1
            stem = stemmed_terms[tidx]
            tf_t = _field_tf(c_title, s_title, raw, is_pref, stem)
            tf_b = _field_tf(c_body, s_body, raw, is_pref, stem)
            tf_g = _field_tf(c_tags, s_tags, raw, is_pref, stem)
            tf_total = 0.0
            if tf_t and avg_title > 0.0:
                tf_total += (5.0 * tf_t) / (1.0 - b + b * (len_t / avg_title))
            if tf_b and avg_body > 0.0:
                tf_total += (1.0 * tf_b) / (1.0 - b + b * (len_b / avg_body))
            if tf_g and avg_tags > 0.0:
                tf_total += (3.0 * tf_g) / (1.0 - b + b * (len_g / avg_tags))
            if tf_total > 0.0:
                bm25 += idf[tidx] * (tf_total * (k1 + 1.0)) / (tf_total + k1)
        if covered >= needed:
            # Negative rank mirrors FTS5 BM25 sign convention (lower = better).
            scored.append((-covered, -bm25, str(row["asset_id"]), row))

    scored.sort(key=lambda item: (item[0], item[1], item[2]))
    start = max(int(query.offset), 0)
    end = start + max(int(query.limit), 0)
    page = scored[start:end]
    hits = [
        _hit(
            {
                "asset_id": row["asset_id"],
                "kind": row["kind"],
                "title": row["title"],
                "level": row["level"],
                "method": row["method"],
                "locator": row["locator"],
                "text": row["text"],
                "fields_json": row["fields_json"],
                "tags_json": row["tags_json"],
                "evidence_json": row["evidence_json"],
                "score": neg_bm25,
                "covered": -neg_cov,
            },
            query.text,
            n_terms,
        )
        for neg_cov, neg_bm25, _aid, row in page
    ]
    for asset_id, files in store.asset_files([hit["asset_id"] for hit in hits]).items():
        for hit in hits:
            if hit["asset_id"] == asset_id:
                hit["files"] = files
    total = len(scored) if count_total else len(hits)
    return hits, total


def _build_sql_for_terms(query: SearchQuery, terms: list[str]) -> _Sql:
    """Build SQL pieces matching ``query`` filters using an explicit list of FTS5 terms."""
    sql = _Sql()
    clauses: list[str] = []
    params: list[Any] = []
    if terms:
        values = ", ".join(f"({index}, ?)" for index in range(len(terms)))
        sql.ctes = [
            f"query_terms(ord, token) AS (VALUES {values})",
            "coverage AS MATERIALIZED (SELECT f.asset_id, COUNT(*) AS covered FROM query_terms "
            "JOIN assets_fts f ON assets_fts MATCH query_terms.token GROUP BY f.asset_id)",
        ]
        sql.terms = list(terms)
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
    if query.exclude_nda:
        clauses.append(_NDA_EXCLUDED_SQL)
    sql.where = " AND ".join(clauses) if clauses else "1 = 1"
    sql.params = params
    return sql


def _high_idf_plan(
    store: Store,
    terms: list[str],
    *,
    keep_k: int = 6,
    min_total_assets: int = 2000,
) -> tuple[list[str], dict[str, int], int] | None:
    """Compute ``(narrow_terms, df_by_term, total_assets)`` for Stage-1 high-IDF FTS tightening."""
    if len(terms) <= keep_k:
        return None
    total_row = store.conn.execute("SELECT COUNT(*) FROM assets").fetchone()
    total_assets = int(total_row[0]) if total_row else 0
    if total_assets < min_total_assets or total_assets <= 0:
        return None

    parsed = [_parse_match_term(term) for term in terms]
    probe_tokens: list[str] = []
    stems: list[str] = []
    for raw, is_pref in parsed:
        if not raw:
            stems.append("")
            continue
        probe_tokens.append(raw)
        if not is_pref and raw.isascii() and raw.isalpha():
            stem = _porter_stem(raw)
            stems.append(stem)
            probe_tokens.append(stem)
        else:
            stems.append(raw)
    df_map = store.fts_term_df(probe_tokens)
    if not df_map:
        return None

    scored: list[tuple[int, int, int, int, str, int]] = []
    df_by_term: dict[str, int] = {}
    positive_dfs: list[int] = []
    for idx, (term, (raw, is_pref), stem) in enumerate(zip(terms, parsed, stems, strict=True)):
        if not raw:
            df_by_term[term] = 0
            continue
        if is_pref:
            est_df = df_map.get(raw, 0)
            for tok, cnt in df_map.items():
                if tok.startswith(raw) and cnt > est_df:
                    est_df = cnt
            df = est_df
        else:
            df = max(df_map.get(raw, 0), df_map.get(stem, 0))
        df_by_term[term] = df
        if df > 0:
            positive_dfs.append(df)
        is_single_cjk = len(raw) == 1 and bool(_CJK_CHAR.match(raw))
        is_broad_single_cjk = is_single_cjk and df > 0.02 * total_assets
        if df > 0:
            if not is_broad_single_cjk and df <= 0.15 * total_assets:
                tier = 0
                sub = 0
            else:
                tier = 1
                sub = 1 if is_single_cjk else 0
        else:
            tier = 2
            sub = 0 if is_pref else 1
        scored.append((tier, sub, df, idx, term, df))

    if not positive_dfs:
        return None
    scored.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
    # Keep at least keep_k terms; on long (>10-term) queries keep adding rare
    # positive-DF tier-0 terms (up to 10) while cumulative DF is tiny so sparse
    # cross-word CJK bigrams (df=1..14) do not starve Stage-1 into Stage-2.
    max_k = max(keep_k, 10) if len(scored) > 10 else keep_k
    chosen: list[tuple[int, int, int, int, str, int]] = []
    cum_df = 0
    for item in scored:
        if len(chosen) >= max_k:
            break
        if len(chosen) >= 4 and cum_df >= 5000 and item[5] > 0.05 * total_assets:
            break
        if len(chosen) >= keep_k:
            if item[0] != 0 or item[5] <= 0 or cum_df >= 250:
                break
        chosen.append(item)
        if item[5] > 0:
            cum_df += item[5]
    sum_all_df = sum(positive_dfs)
    max_all_df = max(positive_dfs)
    sum_narrow_df = sum(item[5] for item in chosen if item[5] > 0)
    if not (sum_narrow_df < 0.40 * sum_all_df or max_all_df > 0.10 * total_assets):
        return None
    chosen.sort(key=lambda item: item[3])
    narrow_terms = [item[4] for item in chosen]
    return narrow_terms, df_by_term, total_assets


def _high_idf_narrow_terms(
    store: Store,
    terms: list[str],
    *,
    keep_k: int = 6,
    min_total_assets: int = 2000,
) -> list[str] | None:
    """Return high-IDF Stage-1 subset of FTS5 terms when tightening saves substantial scan work."""
    plan = _high_idf_plan(store, terms, keep_k=keep_k, min_total_assets=min_total_assets)
    return plan[0] if plan is not None else None


def _doc_token_sets(row: Any) -> tuple[set[str], set[str]]:
    """Build ``(tokens, porter_stems)`` across title, body (+ context_preamble), and tags."""
    title_toks = tokenize(row["title"] or "")
    try:
        fields_obj = json.loads(row["fields_json"] or "{}")
    except (TypeError, ValueError):
        fields_obj = {}
    preamble = fields_obj.get("context_preamble", "") if isinstance(fields_obj, dict) else ""
    raw_body = row["text"] or ""
    body_text = f"{preamble}\n{raw_body}" if isinstance(preamble, str) and preamble else raw_body
    body_toks = tokenize(body_text)
    try:
        tags_raw = json.loads(row["tags_json"] or "[]")
    except (TypeError, ValueError):
        tags_raw = []
    tags_str = " ".join(str(t) for t in tags_raw) if isinstance(tags_raw, list) else ""
    tags_toks = tokenize(tags_str)
    all_toks = set(title_toks) | set(body_toks) | set(tags_toks)
    all_stems = {_porter_stem(t) for t in all_toks if t.isascii() and t.isalpha()}
    return all_toks, all_stems


def _run_search(
    store: Store,
    query: SearchQuery,
    *,
    count_total: bool = True,
    _turbo_min_assets: int = 2000,
    _fts_meta: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Internal search runner with optional skip of ``COUNT(*) OVER()`` for discarded totals."""
    fast = _small_set_filtered_search(store, query, count_total=count_total)
    if fast is not None:
        if _fts_meta is not None:
            _fts_meta["fts_stage"] = "small_set_filter"
        return fast

    conn = store.conn
    relaxed_from_stage1 = False
    if query.text and query.min_coverage <= 0.0:
        full_terms = match_terms(query.text)
        plan = _high_idf_plan(store, full_terms, min_total_assets=_turbo_min_assets)
        if plan is not None:
            narrow_terms, df_by_term, total_assets = plan
            stage1_sql = _build_sql_for_terms(query, narrow_terms)
            stage1_limit = max(int(query.limit) + int(query.offset), 60)
            sum_narrow_df = sum(df_by_term.get(t, 0) for t in narrow_terms)
            if not stage1_sql.params and not query.exclude_nda and (not count_total or sum_narrow_df >= _STAGE1_FAST_MIN_SUM_DF):
                # Single-pass BM25 fast path skips the per-term coverage CTE and
                # COUNT(*) OVER() window. When count_total is requested, count
                # matching FTS rows directly without invoking bm25() across all rows.
                # Low-DF queries (sum_narrow_df < _STAGE1_FAST_MIN_SUM_DF) retain the
                # exact coverage CTE when count_total=True so high-coverage long docs
                # are not dropped before reranking.
                s1_rows = conn.execute(
                    "WITH ranked AS MATERIALIZED ("
                    f"SELECT asset_id, {_RANK} AS rank FROM assets_fts "
                    "WHERE assets_fts MATCH ? ORDER BY rank LIMIT ?"
                    ") SELECT a.asset_id, a.kind, a.title, a.level, "
                    "a.method, a.locator, a.text, a.fields_json, a.tags_json, a.evidence_json, "
                    "r.rank AS score, 0 AS covered "
                    "FROM ranked r JOIN assets a ON a.asset_id = r.asset_id",
                    (stage1_sql.expression, stage1_limit),
                ).fetchall()
                s1_total = (
                    int(
                        conn.execute(
                            "SELECT COUNT(*) FROM assets_fts WHERE assets_fts MATCH ?",
                            (stage1_sql.expression,),
                        ).fetchone()[0]
                    )
                    if (count_total and s1_rows)
                    else len(s1_rows)
                )
            else:
                total_col = ", COUNT(*) OVER() AS _total_rows " if count_total else " "
                s1_rows = conn.execute(
                    f"{stage1_sql.with_clause(ranked=True)}SELECT a.asset_id, a.kind, a.title, a.level, "
                    "a.method, a.locator, a.text, a.fields_json, a.tags_json, a.evidence_json, "
                    "r.rank AS score, cov.covered AS covered"
                    f"{total_col}"
                    f"FROM assets a {_COVERED} JOIN ranked r ON r.asset_id = a.asset_id "
                    f"WHERE {stage1_sql.where} ORDER BY {stage1_sql.order} LIMIT ? OFFSET 0",
                    (*stage1_sql.params_for(ranked=True), stage1_limit),
                ).fetchall()
                s1_total = int(s1_rows[0]["_total_rows"]) if (count_total and s1_rows) else len(s1_rows)
            need_rows = max(int(query.limit) + int(query.offset), 20)
            narrow_set = set(narrow_terms)
            has_specific_dropped = any(
                0 < df_by_term.get(t, 0) <= 0.05 * total_assets
                for t in full_terms
                if t not in narrow_set
            )
            if len(s1_rows) >= need_rows or (len(s1_rows) > 0 and not has_specific_dropped):
                rescored: list[tuple[int, float, str, Any]] = []
                for row in s1_rows:
                    all_toks, all_stems = _doc_token_sets(row)
                    true_covered = sum(
                        1 for term in full_terms if _term_matches_doc(term, all_toks, all_stems)
                    )
                    rescored.append((-true_covered, float(row["score"]), str(row["asset_id"]), row))
                rescored.sort(key=lambda item: (item[0], item[1], item[2]))
                start = max(int(query.offset), 0)
                end = start + max(int(query.limit), 0)
                page = rescored[start:end]
                hits = [
                    _hit(
                        {
                            "asset_id": row["asset_id"],
                            "kind": row["kind"],
                            "title": row["title"],
                            "level": row["level"],
                            "method": row["method"],
                            "locator": row["locator"],
                            "text": row["text"],
                            "fields_json": row["fields_json"],
                            "tags_json": row["tags_json"],
                            "evidence_json": row["evidence_json"],
                            "score": score,
                            "covered": -neg_cov,
                        },
                        query.text,
                        len(full_terms),
                    )
                    for neg_cov, score, _aid, row in page
                ]
                for asset_id, files in store.asset_files([hit["asset_id"] for hit in hits]).items():
                    for hit in hits:
                        if hit["asset_id"] == asset_id:
                            hit["files"] = files
                total = s1_total if count_total else len(hits)
                if _fts_meta is not None:
                    _fts_meta["fts_stage"] = "stage1_high_idf"
                    _fts_meta["fts_narrow_terms"] = list(narrow_terms)
                return hits, total
            relaxed_from_stage1 = True
            if _fts_meta is not None:
                _fts_meta["fts_narrow_terms"] = list(narrow_terms)

    sql = build_query(store, query)
    covered = _COVERED if sql.has_text else ""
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
    if _fts_meta is not None:
        _fts_meta["fts_stage"] = "stage2_full" if relaxed_from_stage1 else "full"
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
    has_filters = bool(query.kinds or query.roots or query.exts or query.where)
    need_nda_filter = False
    if query.exclude_nda and not has_filters:
        has_nda_root = store.conn.execute("SELECT 1 FROM roots WHERE nda != 0 LIMIT 1").fetchone()
        need_nda_filter = has_nda_root is not None
    if not has_filters and not need_nda_filter:
        return None
    filtered = build_query(
        store,
        SearchQuery(
            text=None,
            kinds=query.kinds,
            roots=query.roots,
            exts=query.exts,
            where=query.where,
            exclude_nda=query.exclude_nda,
        ),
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


def _collapse_archive_duplicate_hits(
    store: Store, hits: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Fold archive-nested hits whose ``(content_sha256, kind, locator)`` matches a non-archive hit."""
    if len(hits) < 2:
        return hits
    ids = [str(h["asset_id"]) for h in hits if not str(h["asset_id"]).startswith(_NOTE_PREFIX)]
    if len(ids) < 2:
        return hits
    file_info: dict[str, list[tuple[str | None, str | None]]] = {}
    has_any_archive = False
    for start in range(0, len(ids), 500):
        chunk = ids[start : start + 500]
        marks = ",".join("?" * len(chunk))
        for row in store.conn.execute(
            "SELECT fa.asset_id, f.content_sha256, f.container "
            "FROM file_assets fa "
            "JOIN files f ON f.file_id = fa.file_id "
            f"WHERE fa.asset_id IN ({marks}) AND f.status != 'missing'",
            chunk,
        ):
            container = str(row["container"] or "").strip() or None
            if container is not None:
                has_any_archive = True
            sha = str(row["content_sha256"] or "").strip() or None
            file_info.setdefault(str(row["asset_id"]), []).append((sha, container))
    if not has_any_archive:
        return hits

    primary_by_key: dict[tuple[str, str, str], dict[str, Any]] = {}
    archive_only_ids: set[str] = set()
    for hit in hits:
        aid = str(hit["asset_id"])
        entries = file_info.get(aid) or []
        if not entries:
            continue
        is_archive_only = all(cont is not None for _sha, cont in entries)
        if is_archive_only:
            archive_only_ids.add(aid)
            continue
        for sha, cont in entries:
            if cont is None and sha:
                key = (sha, str(hit.get("kind") or ""), str(hit.get("locator") or ""))
                primary_by_key.setdefault(key, hit)

    if not archive_only_ids or not primary_by_key:
        return hits

    out: list[dict[str, Any]] = []
    for hit in hits:
        aid = str(hit["asset_id"])
        if aid in archive_only_ids:
            matched_primary: dict[str, Any] | None = None
            for sha, _cont in file_info.get(aid) or []:
                if not sha:
                    continue
                key = (sha, str(hit.get("kind") or ""), str(hit.get("locator") or ""))
                if key in primary_by_key:
                    matched_primary = primary_by_key[key]
                    break
            if matched_primary is not None:
                matched_primary["duplicate_archive_copies_folded"] = (
                    int(matched_primary.get("duplicate_archive_copies_folded") or 0) + 1
                )
                continue
        out.append(hit)
    return out


def fold_copies(store: Store, hits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Fold hits that are copies of one another, keeping the best ranked of each and saying so on it."""
    clusters = copy_clusters(store, [hit["asset_id"] for hit in hits])
    if not clusters:
        return _collapse_archive_duplicate_hits(store, hits)
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for hit in hits:
        standing = clusters.get(hit["asset_id"])
        if standing is not None:
            if standing in seen:
                continue
            seen.add(standing)
        out.append(hit)
    return _collapse_archive_duplicate_hits(store, _mark_copies(store, out, clusters))


def _word_page(
    store: Store,
    query: SearchQuery,
    alias_text: str,
    *,
    _fts_meta: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """A page of word hits with copies folded. More is ranked than asked for, so folding leaves the page full."""
    need = max(query.limit + query.offset, 1)
    wide = replace(query, limit=min(max(need * 3, 12), 500), offset=0)
    if alias_text:
        hits, total = _word_search_with_aliases(store, wide, alias_text, _fts_meta=_fts_meta)
    else:
        hits, total = _run_search(store, wide, count_total=True, _fts_meta=_fts_meta)
    return fold_copies(store, hits)[query.offset : query.offset + query.limit], total


def _short_path(rel_path: str) -> str:
    norm = (rel_path or "").replace("\\", "/").strip("/")
    if not norm:
        return ""
    return "/".join(norm.split("/")[-2:])


def _batch_parent_context(
    store: Store,
    candidate_ids: Sequence[str],
    texts_map: dict[str, tuple[str, str, str, str]],
    max_chars: int = _PARENT_CTX_MAX_CHARS,
) -> dict[str, str]:
    """Fetch compact same-file overview headers for short section/table candidates in one SQL query."""
    short_ids = [
        aid for aid in dict.fromkeys(candidate_ids)
        if texts_map.get(aid, ("", "", "", ""))[0] in ("section", "table")
        and len(texts_map.get(aid, ("", "", "", ""))[2]) <= max_chars
    ]
    if not short_ids:
        return {}
    marks = ",".join("?" * len(short_ids))
    rows = store.conn.execute(
        f"SELECT fa_c.asset_id AS cand_id, a_s.kind AS sib_kind, a_s.locator AS sib_loc, "
        f"a_s.title AS sib_title, a_s.text AS sib_text, fa_s.ordinal AS sib_ord "
        f"FROM file_assets fa_c "
        f"JOIN file_assets fa_s ON fa_s.file_id = fa_c.file_id AND fa_s.asset_id != fa_c.asset_id "
        f"JOIN assets a_s ON a_s.asset_id = fa_s.asset_id "
        f"WHERE fa_c.asset_id IN ({marks}) "
        f"  AND (a_s.kind = 'document' OR a_s.locator IN ('root', 's1', 's2', 'p1', 'slide-1')) "
        f"ORDER BY a_s.asset_id",
        short_ids,
    ).fetchall()
    best: dict[str, tuple[int, str, str]] = {}
    for row in rows:
        cid = str(row["cand_id"])
        kind = row["sib_kind"] or ""
        loc = (row["sib_loc"] or "").lower()
        sib_ord = int(row["sib_ord"]) if row["sib_ord"] is not None else 999
        if kind == "document":
            prio = 0
        elif loc in ("root", "s1", "p1", "slide-1"):
            prio = 1
        elif loc == "s2":
            prio = 2
        else:
            prio = 3 + min(sib_ord, 10)
        sib_title = " ".join((row["sib_title"] or "").split())
        sib_text = " ".join((row["sib_text"] or "").split())[:180]
        if len(sib_text) < 65:
            prio += 10
        cur = best.get(cid)
        if cur is None or prio < cur[0]:
            best[cid] = (prio, sib_title, sib_text)
    out: dict[str, str] = {}
    for cid, (_prio, sib_title, sib_text) in best.items():
        if sib_title and sib_text and not sib_text.lower().startswith(sib_title.lower()):
            header = f"{sib_title}: {sib_text}"
        else:
            header = sib_text or sib_title
        header = header.strip()
        if header:
            out[cid] = header[:_PARENT_CTX_TOTAL_CHARS]
    return out


def _small_file_ids(
    store: Store,
    file_ids: Sequence[str],
    max_sections: int = _SIBLING_DRILLDOWN_MAX_FILE_SECTIONS,
) -> set[str]:
    """Return subset of ``file_ids`` with at most ``max_sections`` section/table assets (P-112 guard)."""
    unique = list(dict.fromkeys(file_ids))
    if not unique:
        return set()
    small: set[str] = set()
    for start in range(0, len(unique), 400):
        chunk = unique[start : start + 400]
        marks = ",".join("?" * len(chunk))
        rows = store.conn.execute(
            f"SELECT fa.file_id, COUNT(*) AS n_sec "
            f"FROM file_assets fa "
            f"JOIN assets a ON a.asset_id = fa.asset_id "
            f"WHERE fa.file_id IN ({marks}) AND a.kind IN ('section', 'table') "
            f"GROUP BY fa.file_id "
            f"HAVING n_sec <= ?",
            (*chunk, max_sections),
        ).fetchall()
        for row in rows:
            small.add(str(row["file_id"]))
    return small


def _drilldown_siblings(
    store: Store,
    seed_asset_ids: Sequence[str],
    *,
    query_text: str,
    expanded_terms: Sequence[str],
    already_seen: set[Any],
    allowed_ids: set[str] | None,
    texts_map: dict[str, tuple[str, str, str, str]],
    clusters: dict[str, str],
    top_files: int = _SIBLING_DRILLDOWN_TOP_FILES,
    max_file_sections: int = _SIBLING_DRILLDOWN_MAX_FILE_SECTIONS,
    max_chars: int = _SIBLING_DRILLDOWN_MAX_CHARS,
    max_total: int = _SIBLING_DRILLDOWN_MAX_TOTAL,
    max_per_file: int = _SIBLING_DRILLDOWN_MAX_PER_FILE,
) -> list[str]:
    """Fetch up to ``max_total`` short matching siblings from top non-mega-index files."""
    if not seed_asset_ids or not query_text or max_total <= 0 or top_files <= 0:
        return []
    seeds = list(dict.fromkeys(seed_asset_ids))[:64]
    marks = ",".join("?" * len(seeds))
    fa_rows = store.conn.execute(
        f"SELECT asset_id, file_id FROM file_assets WHERE asset_id IN ({marks})",
        seeds,
    ).fetchall()
    asset_to_files: dict[str, list[str]] = {}
    for row in fa_rows:
        asset_to_files.setdefault(str(row["asset_id"]), []).append(str(row["file_id"]))

    ordered_files: list[str] = []
    seen_files: set[str] = set()
    for aid in seeds:
        for fid in asset_to_files.get(aid, ()):
            if fid not in seen_files:
                seen_files.add(fid)
                ordered_files.append(fid)
                if len(ordered_files) >= top_files * 3:
                    break
        if len(ordered_files) >= top_files * 3:
            break
    if not ordered_files:
        return []

    small_set = _small_file_ids(store, ordered_files, max_sections=max_file_sections)
    target_files = [fid for fid in ordered_files if fid in small_set][:top_files]
    if not target_files:
        return []
    file_rank = {fid: idx for idx, fid in enumerate(target_files)}

    q_toks = {
        tok.lower()
        for tok in meaningful(tokenize(query_text))
        if tok.lower() not in _STOP_ANCHOR_TOKENS
        and not _NUMBER.match(tok)
        and (len(tok) >= 2 if _CJK_CHAR.search(tok) else len(tok) >= 3)
    }
    alias_toks: set[str] = set()
    compound_terms: set[str] = set()
    for term in expanded_terms:
        low_term = term.strip().lower()
        if not low_term:
            continue
        if "_" in low_term or ("-" in low_term and any(ch.isalpha() for ch in low_term)):
            compound_terms.add(low_term)
        for tok in meaningful(tokenize(low_term)):
            tl = tok.lower()
            if tl in _STOP_ANCHOR_TOKENS or _NUMBER.match(tl):
                continue
            if len(tl) >= 2 if _CJK_CHAR.search(tl) else len(tl) >= 3:
                alias_toks.add(tl)
    probe_toks = q_toks | alias_toks
    if not probe_toks and not compound_terms:
        return []

    t_marks = ",".join("?" * len(target_files))
    sib_rows = store.conn.execute(
        f"SELECT fa.file_id, a.asset_id, a.kind, a.title, a.text, f.rel_path "
        f"FROM file_assets fa "
        f"JOIN assets a ON a.asset_id = fa.asset_id "
        f"JOIN files f ON f.file_id = fa.file_id "
        f"WHERE fa.file_id IN ({t_marks}) "
        f"  AND a.kind IN ('section', 'table') "
        f"  AND LENGTH(a.text) <= ?",
        (*target_files, max_chars),
    ).fetchall()
    if not sib_rows:
        return []

    temp_meta: dict[str, tuple[str, str, str, str]] = {}
    new_ids: list[str] = []
    for row in sib_rows:
        aid = str(row["asset_id"])
        if aid in already_seen:
            continue
        if allowed_ids is not None and aid not in allowed_ids:
            continue
        if aid not in temp_meta:
            new_ids.append(aid)
            temp_meta[aid] = (
                row["kind"] or "",
                row["title"] or "",
                row["text"] or "",
                row["rel_path"] or "",
            )
    if not new_ids:
        return []
    sib_clusters = copy_clusters(store, new_ids)
    merged_clusters = {**clusters, **sib_clusters}

    best_by_aid: dict[str, tuple[float, int, int, str]] = {}
    for row in sib_rows:
        aid = str(row["asset_id"])
        if aid not in temp_meta:
            continue
        fid = str(row["file_id"])
        title_low = (row["title"] or "").lower()
        text_low = (row["text"] or "").lower()
        title_toks = set(tokenize(title_low))
        body_toks = set(tokenize(text_low))

        score = 0.0
        for tok in probe_toks:
            weight = 1.0 if tok in q_toks else 1.15
            if tok in title_toks:
                score += 2.0 * weight
            elif tok in body_toks:
                score += 1.0 * weight
        for comp in compound_terms:
            if comp in title_low:
                score += 3.0
            elif comp in text_low:
                score += 2.0
        if score <= 0.0:
            continue
        frank = file_rank[fid]
        cur = best_by_aid.get(aid)
        if cur is None or (score, -frank, -len(text_low)) > (cur[0], -cur[1], -cur[2]):
            best_by_aid[aid] = (score, frank, len(text_low), fid)

    scored = sorted((-sc, frank, tlen, aid, fid) for aid, (sc, frank, tlen, fid) in best_by_aid.items())
    picked: list[str] = []
    per_file: dict[str, int] = {}
    local_seen: set[Any] = set(already_seen)
    for _neg_sc, _frank, _tlen, aid, fid in scored:
        if len(picked) >= max_total:
            break
        if per_file.get(fid, 0) >= max_per_file:
            continue
        keys = _fold_keys(aid, temp_meta, merged_clusters)
        if keys and any(k in local_seen for k in keys):
            continue
        local_seen.add(aid)
        if keys:
            local_seen.update(keys)
        per_file[fid] = per_file.get(fid, 0) + 1
        picked.append(aid)
        texts_map[aid] = temp_meta[aid]
        standing = sib_clusters.get(aid)
        if standing:
            clusters[aid] = standing
            clusters[standing] = standing
    return picked


def _context_eligible_pool_ids(
    store: Store,
    rerank_ids: Sequence[str],
    drilled_ids: Sequence[str],
    texts_map: dict[str, tuple[str, str, str, str]],
    *,
    query_text: str,
    anchor_terms: Sequence[str],
    alias_only_ids: set[str] | None = None,
    max_file_sections: int = _SIBLING_DRILLDOWN_MAX_FILE_SECTIONS,
    max_extra: int = 4,
) -> list[str]:
    """Select drilled siblings plus up to ``max_extra`` short alias-discovered items missing query facets."""
    out = list(dict.fromkeys(drilled_ids))
    drilled_set = set(out)
    facets = list(dict.fromkeys([*anchor_terms, *re.findall(r"\b\d+\.\d+\b", query_text)]))
    if not facets or max_extra <= 0 or not alias_only_ids:
        return out
    short_cands: list[str] = []
    for aid in rerank_ids:
        if aid in drilled_set or aid not in alias_only_ids:
            continue
        kind, title, text, _rel = texts_map.get(aid, ("", "", "", ""))
        if kind not in ("section", "table") or len(text) > _PARENT_CTX_MAX_CHARS:
            continue
        own_low = f"{title}\n{text}".lower()
        if any(f.lower() not in own_low for f in facets):
            short_cands.append(aid)
    if not short_cands:
        return out
    marks = ",".join("?" * len(short_cands))
    fa_rows = store.conn.execute(
        f"SELECT asset_id, file_id FROM file_assets WHERE asset_id IN ({marks})",
        short_cands,
    ).fetchall()
    asset_files: dict[str, list[str]] = {}
    all_fids: list[str] = []
    for row in fa_rows:
        aid_s, fid_s = str(row["asset_id"]), str(row["file_id"])
        asset_files.setdefault(aid_s, []).append(fid_s)
        all_fids.append(fid_s)
    small_set = _small_file_ids(store, all_fids, max_sections=max_file_sections)
    added = 0
    for aid in short_cands:
        if any(fid in small_set for fid in asset_files.get(aid, ())):
            out.append(aid)
            added += 1
            if added >= max_extra:
                break
    return out


def _rerank_passage(
    kind: str,
    title: str,
    text: str,
    rel_path: str,
    query_text: str | None = None,
    parent_context: str = "",
) -> str:
    windowed = _query_centered_window(text, query_text, max_chars=_RERANK_WINDOW_CHARS)
    body = embed_text(title, windowed)
    short = _short_path(rel_path)
    header = f"[{kind}] {short}".strip() if short else f"[{kind}]"
    if parent_context:
        ctx = " ".join(parent_context.split())[:_PARENT_CTX_TOTAL_CHARS]
        if ctx:
            return f"{header} | Context: {ctx} | {body}" if body else f"{header} | Context: {ctx}"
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


def _run_alias_bm25_search(
    store: Store,
    alias_text: str,
    *,
    limit: int,
) -> list[dict[str, Any]] | None:
    """Single-pass BM25 lookup over unfiltered alias terms without CJK Stage-1 pruning."""
    alias_terms = match_terms(alias_text)
    if len(alias_terms) <= 6 or len(alias_terms) > 36:
        return None
    expression = " OR ".join(alias_terms)
    rows = store.conn.execute(
        "WITH ranked AS MATERIALIZED ("
        f"SELECT asset_id, {_RANK} AS rank FROM assets_fts "
        "WHERE assets_fts MATCH ? ORDER BY rank LIMIT ?"
        ") SELECT a.asset_id, a.kind, a.title, a.level, a.method, a.locator, a.text, "
        "a.fields_json, a.tags_json, a.evidence_json, r.rank AS score, 0 AS covered "
        "FROM ranked r JOIN assets a ON a.asset_id = r.asset_id ORDER BY r.rank",
        (expression, int(limit)),
    ).fetchall()
    if not rows:
        return []
    rescored: list[tuple[float, int, str, Any]] = []
    for row in rows:
        all_toks, all_stems = _doc_token_sets(row)
        true_covered = sum(
            1 for term in alias_terms if _term_matches_doc(term, all_toks, all_stems)
        )
        rescored.append((float(row["score"]), -true_covered, str(row["asset_id"]), row))
    rescored.sort(key=lambda item: (item[0], item[1], item[2]))
    hits = [
        _hit(
            {
                "asset_id": row["asset_id"],
                "kind": row["kind"],
                "title": row["title"],
                "level": row["level"],
                "method": row["method"],
                "locator": row["locator"],
                "text": row["text"],
                "fields_json": row["fields_json"],
                "tags_json": row["tags_json"],
                "evidence_json": row["evidence_json"],
                "score": score,
                "covered": -neg_cov,
            },
            alias_text,
            len(alias_terms),
        )
        for score, neg_cov, _aid, row in rescored[: int(limit)]
    ]
    for asset_id, files in store.asset_files([hit["asset_id"] for hit in hits]).items():
        for hit in hits:
            if hit["asset_id"] == asset_id:
                hit["files"] = files
    return hits


def _word_search_with_aliases(
    store: Store,
    query: SearchQuery,
    alias_text: str,
    *,
    _fts_meta: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Supplement low-coverage word hits with alias hits without demoting strong exact matches."""
    need = max(query.limit + query.offset, 1)
    pool = max(need * 2, 40)
    primary, total = _run_search(store, replace(query, limit=pool, offset=0), count_total=True, _fts_meta=_fts_meta)
    alias_hits, alias_total = _run_search(store, replace(query, text=alias_text, limit=pool, offset=0), count_total=False)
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


class _ColbertRerankerAdapter:
    """Adapt an encoder with a ColBERT head to the ``Reranker`` protocol."""

    def __init__(self, encoder: Any) -> None:
        self.name = f"colbert:{encoder.name}"
        self._encoder = encoder

    def score(self, query: str, passages: list[str]) -> list[float]:
        from .multi_head import colbert_rerank

        return colbert_rerank(self._encoder, query, passages)


def _hybrid_search_impl(
    store: Store,
    query: SearchQuery,
    *,
    encoder: Encoder | None = None,
    reranker: Reranker | None = None,
    mode: str = "auto",
    expand: bool = True,
    extra_synonyms: tuple[SynonymGroup, ...] = (),
    use_sparse: bool = False,
    use_colbert: bool = False,
    sibling_drilldown: bool = True,
    _xray: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Internal implementation shared by ``hybrid_search`` and ``explain_search``."""
    if mode not in ("auto", "word", "vector", "hybrid"):
        raise ValueError(f"unknown search mode {mode!r}; expected auto, word, vector, or hybrid")
    t_start = time.perf_counter() if _xray is not None else 0.0
    stages_ms: dict[str, float] = {} if _xray is not None else {}
    fts_meta: dict[str, Any] | None = {} if _xray is not None else None

    if not query.text or query.min_coverage > 0:
        t0 = time.perf_counter() if _xray is not None else 0.0
        if query.min_coverage > 0 and query.text:
            need = max(query.limit + query.offset, 1)
            wide = replace(query, limit=min(max(need * 3, 12), 500), offset=0)
            hits, total = _run_search(store, wide, count_total=True, _fts_meta=fts_meta)
            hits = fold_copies(store, hits)[query.offset : query.offset + query.limit]
        else:
            hits, total = _run_search(store, query, count_total=True, _fts_meta=fts_meta)
        if _xray is not None:
            stages_ms["word_ms"] = round((time.perf_counter() - t0) * 1000.0, 3)
            stages_ms["total_ms"] = round((time.perf_counter() - t_start) * 1000.0, 3)
            _xray.update({
                "query": query.text or "",
                "mode": "word",
                "fts_stage": (fts_meta or {}).get("fts_stage", "full"),
                **({"fts_narrow_terms": fts_meta["fts_narrow_terms"]} if fts_meta and "fts_narrow_terms" in fts_meta else {}),
                "weights": {"word": 1.0, "vec": 0.0, "alias_word": 0.0, "alias_vec": 0.0, "sparse": 0.0},
                "expanded_aliases": [],
                "pruned_aliases": [],
                "stages_ms": stages_ms,
                "candidates": [
                    {
                        "asset_id": h["asset_id"],
                        "title": h.get("title", ""),
                        "kind": h.get("kind", ""),
                        "rank": idx,
                        "word_rank": idx,
                        "word_cov": float(h.get("coverage") or 0.0),
                        "vec_rank": None,
                        "vec_sim": None,
                        "alias_word_rank": None,
                        "alias_vec_rank": None,
                        "sparse_score": None,
                        "colbert_score": None,
                        "rrf_score": 0.0,
                        "rerank_raw": None,
                        "word_bonus": 0.0,
                        "alias_bonus": 0.0,
                        "sib_bonus": 0.0,
                        "sib_gated": False,
                        "weak_penalty": 0.0,
                        "final_score": float(h.get("score") or 0.0),
                    }
                    for idx, h in enumerate(hits, start=1)
                ],
            })
        return hits, total

    t_exp = time.perf_counter() if _xray is not None else 0.0
    rf_constraints = _extract_rf_numeric_constraints(query.text)
    expansion = expand_terms(query.text, extra_groups=extra_synonyms) if expand else None
    expanded_terms = list(expansion.added_terms) if expansion and expansion.added_terms else []
    alias_text = " ".join(expanded_terms) if expanded_terms else ""
    if _xray is not None:
        stages_ms["expand_ms"] = round((time.perf_counter() - t_exp) * 1000.0, 3)

    has_vectors = encoder is not None and store.vector_count(encoder.name) > 0
    if mode == "word" or (mode == "auto" and not has_vectors):
        t0 = time.perf_counter() if _xray is not None else 0.0
        allowed_w = matching_asset_ids(store, query) if rf_constraints else None
        struct_w = (
            _structured_rf_rank(
                store,
                rf_constraints,
                allowed_ids=allowed_w,
                limit=max(max(query.limit + query.offset, 1) * 2, 60),
                exclude_nda=query.exclude_nda,
            )
            if rf_constraints
            else []
        )
        hits, total = _word_page(store, query, alias_text, _fts_meta=fts_meta)
        if struct_w:
            w_by_id = {h["asset_id"]: h for h in hits}
            s_by_id = dict(struct_w)
            w_votes: dict[str, float] = {}
            for pos, h in enumerate(hits):
                cov = float(h["coverage"]) if h.get("coverage") is not None else 1.0
                w_votes[h["asset_id"]] = w_votes.get(h["asset_id"], 0.0) + (1.6 * (cov ** 2)) / (60 + pos + 1)
            for pos, (aid, sc) in enumerate(struct_w):
                w_votes[aid] = w_votes.get(aid, 0.0) + (0.9 * float(sc)) / (60 + pos + 1)
            ordered = sorted(w_votes.items(), key=lambda item: -item[1])
            n_t = len(match_terms(query.text))
            fused_hits: list[dict[str, Any]] = []
            for aid, sc in ordered[: query.limit]:
                if aid in w_by_id:
                    item = dict(w_by_id[aid])
                    item["score"] = round(sc, 6)
                    if aid in s_by_id:
                        item["rf_constraint_score"] = s_by_id[aid]
                    fused_hits.append(item)
                else:
                    item = _hit_from_asset(store, aid, query.text, score=sc, terms=n_t, mode="hybrid")
                    if item is not None:
                        item["rf_constraint_score"] = s_by_id[aid]
                        fused_hits.append(item)
            hits = fused_hits
            total = max(total, len(ordered))
        if _xray is not None:
            stages_ms["word_ms"] = round((time.perf_counter() - t0) * 1000.0, 3)
            stages_ms["total_ms"] = round((time.perf_counter() - t_start) * 1000.0, 3)
            struct_rank_map = {aid: idx for idx, (aid, _sc) in enumerate(struct_w, start=1)}
            _xray.update({
                "query": query.text,
                "mode": "word",
                "fts_stage": (fts_meta or {}).get("fts_stage", "full"),
                **({"fts_narrow_terms": fts_meta["fts_narrow_terms"]} if fts_meta and "fts_narrow_terms" in fts_meta else {}),
                **({"rf_constraints": rf_constraints} if rf_constraints else {}),
                "weights": {"word": 1.0, "vec": 0.0, "alias_word": 0.0, "alias_vec": 0.0, "sparse": 0.0, "struct": 0.9 if struct_w else 0.0},
                "expanded_aliases": expanded_terms,
                "pruned_aliases": [],
                "stages_ms": stages_ms,
                "candidates": [
                    {
                        "asset_id": h["asset_id"],
                        "title": h.get("title", ""),
                        "kind": h.get("kind", ""),
                        "rank": idx,
                        "word_rank": idx,
                        "word_cov": float(h.get("coverage") or 0.0),
                        "vec_rank": None,
                        "vec_sim": None,
                        "alias_word_rank": None,
                        "alias_vec_rank": None,
                        "struct_rank": struct_rank_map.get(h["asset_id"]),
                        "sparse_score": None,
                        "colbert_score": None,
                        "rrf_score": 0.0,
                        "rerank_raw": None,
                        "word_bonus": 0.0,
                        "alias_bonus": 0.0,
                        "sib_bonus": 0.0,
                        "sib_gated": False,
                        "weak_penalty": 0.0,
                        "final_score": float(h.get("score") or 0.0),
                    }
                    for idx, h in enumerate(hits, start=1)
                ],
            })
        return hits, total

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
        t0 = time.perf_counter() if _xray is not None else 0.0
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
        hits = []
        for aid, sim in page:
            hit = _hit_from_asset(store, aid, query.text, score=sim, terms=0, similarity=sim, mode="vector")
            if hit is not None:
                hits.append(hit)
        hits = _mark_copies(store, hits, clusters)
        if _xray is not None:
            stages_ms["vec_ms"] = round((time.perf_counter() - t0) * 1000.0, 3)
            stages_ms["total_ms"] = round((time.perf_counter() - t_start) * 1000.0, 3)
            _xray.update({
                "query": query.text,
                "mode": "vector",
                "weights": {"word": 0.0, "vec": 1.0, "alias_word": 0.0, "alias_vec": 0.88, "sparse": 0.0},
                "expanded_aliases": expanded_terms,
                "pruned_aliases": [],
                "stages_ms": stages_ms,
                "candidates": [
                    {
                        "asset_id": h["asset_id"],
                        "title": h.get("title", ""),
                        "kind": h.get("kind", ""),
                        "rank": idx,
                        "word_rank": None,
                        "word_cov": 0.0,
                        "vec_rank": idx,
                        "vec_sim": h.get("similarity"),
                        "alias_word_rank": None,
                        "alias_vec_rank": None,
                        "sparse_score": None,
                        "colbert_score": None,
                        "rrf_score": 0.0,
                        "rerank_raw": None,
                        "word_bonus": 0.0,
                        "alias_bonus": 0.0,
                        "sib_bonus": 0.0,
                        "sib_gated": False,
                        "weak_penalty": 0.0,
                        "final_score": float(h.get("score") or 0.0),
                    }
                    for idx, h in enumerate(hits, start=1)
                ],
            })
        return hits, len(ranked)

    # Hybrid: deduplicate cloned passages, combine word + vector (+ optional alias / sparse recall)
    # by coverage-squared RRF, then optionally rescore an adaptive candidate pool.
    using_colbert = False
    effective_reranker: Reranker | None = reranker
    if use_colbert and effective_reranker is None and getattr(encoder, "supports_colbert", False):
        effective_reranker = _ColbertRerankerAdapter(encoder)
        using_colbert = True

    pool = max(need * 2, 60)
    t_w = time.perf_counter() if _xray is not None else 0.0
    word_hits, word_total = _run_search(store, replace(query, limit=pool, offset=0), count_total=True, _fts_meta=fts_meta)
    if _xray is not None:
        stages_ms["word_ms"] = round((time.perf_counter() - t_w) * 1000.0, 3)

    t_v = time.perf_counter() if _xray is not None else 0.0
    vec_ranked = vector_rank(store, encoder, query.text, k=pool, allowed_ids=allowed)
    if _xray is not None:
        stages_ms["vec_ms"] = round((time.perf_counter() - t_v) * 1000.0, 3)

    alias_hits: list[dict[str, Any]] = []
    alias_vec: list[tuple[str, float]] = []
    pruned_alias_terms: list[str] = []
    anchor_terms: list[str] = []
    if alias_text:
        t_a = time.perf_counter() if _xray is not None else 0.0
        alias_pool = max(pool // 2, 30)
        pruned_alias_text = _prune_alias_terms(
            store, alias_text, max_keep=_ALIAS_FTS_MAX_KEEP, phrases=expanded_terms
        )
        anchor_terms = _extract_query_anchors(store, query.text)
        if anchor_terms:
            pruned_tokens = [tok for tok in pruned_alias_text.split() if tok.strip()]
            seen_lower = {tok.lower() for tok in pruned_tokens}
            lead = [tok for tok in anchor_terms if tok.lower() not in seen_lower]
            if lead:
                pruned_alias_text = " ".join([*lead, *pruned_tokens])
        if _xray is not None:
            pruned_alias_terms = [tok for tok in pruned_alias_text.split() if tok.strip()]
        alias_fast: list[dict[str, Any]] | None = None
        if not (query.kinds or query.roots or query.exts or query.where):
            alias_fast = _run_alias_bm25_search(store, pruned_alias_text, limit=alias_pool)
        if alias_fast is not None:
            alias_hits = alias_fast
        else:
            alias_hits, _ = _run_search(
                store, replace(query, text=pruned_alias_text, limit=alias_pool, offset=0), count_total=False
            )
        alias_vec = vector_rank(store, encoder, alias_text, k=alias_pool, allowed_ids=allowed)
        if _xray is not None:
            stages_ms["alias_ms"] = round((time.perf_counter() - t_a) * 1000.0, 3)

    sparse_ranked: list[tuple[str, float]] = []
    if use_sparse:
        t_sp = time.perf_counter() if _xray is not None else 0.0
        from .multi_head import sparse_rank

        sparse_ranked = sparse_rank(store, encoder, query.text, k=pool, allowed_ids=allowed)
        if _xray is not None:
            stages_ms["sparse_ms"] = round((time.perf_counter() - t_sp) * 1000.0, 3)

    struct_ranked: list[tuple[str, float]] = []
    if rf_constraints:
        struct_ranked = _structured_rf_rank(
            store,
            rf_constraints,
            allowed_ids=allowed,
            limit=pool,
            exclude_nda=query.exclude_nda,
        )

    if not vec_ranked and not alias_vec and not sparse_ranked and not struct_ranked and effective_reranker is None:
        hits = fold_copies(store, word_hits)[query.offset : query.offset + query.limit]
        if _xray is not None:
            stages_ms["total_ms"] = round((time.perf_counter() - t_start) * 1000.0, 3)
            _xray.update({
                "query": query.text,
                "mode": "hybrid",
                "fts_stage": (fts_meta or {}).get("fts_stage", "full"),
                **({"fts_narrow_terms": fts_meta["fts_narrow_terms"]} if fts_meta and "fts_narrow_terms" in fts_meta else {}),
                "weights": {"word": 1.0, "vec": 0.0, "alias_word": 0.0, "alias_vec": 0.0, "sparse": 0.0},
                "expanded_aliases": expanded_terms,
                "pruned_aliases": pruned_alias_terms,
                "stages_ms": stages_ms,
                "candidates": [
                    {
                        "asset_id": h["asset_id"],
                        "title": h.get("title", ""),
                        "kind": h.get("kind", ""),
                        "rank": idx,
                        "word_rank": idx,
                        "word_cov": float(h.get("coverage") or 0.0),
                        "vec_rank": None,
                        "vec_sim": None,
                        "alias_word_rank": None,
                        "alias_vec_rank": None,
                        "sparse_score": None,
                        "colbert_score": None,
                        "rrf_score": 0.0,
                        "rerank_raw": None,
                        "word_bonus": 0.0,
                        "alias_bonus": 0.0,
                        "sib_bonus": 0.0,
                        "sib_gated": False,
                        "weak_penalty": 0.0,
                        "final_score": float(h.get("score") or 0.0),
                    }
                    for idx, h in enumerate(hits, start=1)
                ],
            })
        return hits, word_total

    all_ids = (
        [hit["asset_id"] for hit in word_hits]
        + [aid for aid, _sim in vec_ranked]
        + [hit["asset_id"] for hit in alias_hits]
        + [aid for aid, _sim in alias_vec]
        + ([aid for aid, _sc in sparse_ranked] if sparse_ranked else [])
        + ([aid for aid, _sc in struct_ranked] if struct_ranked else [])
    )
    texts_map = _asset_texts(store, all_ids)
    # Copies marked by the near-duplicate pass fold into one candidate, whichever list they came from.
    clusters = copy_clusters(store, all_ids)
    wh_dedup = _dedupe_items(word_hits, lambda h: h["asset_id"], texts_map, clusters)
    vec_dedup = _dedupe_items(vec_ranked, lambda item: item[0], texts_map, clusters)
    awh_dedup = _dedupe_items(alias_hits, lambda h: h["asset_id"], texts_map, clusters)
    avec_dedup = _dedupe_items(alias_vec, lambda item: item[0], texts_map, clusters)
    sp_dedup = _dedupe_items(sparse_ranked, lambda item: item[0], texts_map, clusters) if sparse_ranked else []
    st_dedup = _dedupe_items(struct_ranked, lambda item: item[0], texts_map, clusters) if struct_ranked else []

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
    t_rrf = time.perf_counter() if _xray is not None else 0.0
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
    if sp_dedup:
        for pos, (aid, _sc) in enumerate(sp_dedup):
            votes[aid] = votes.get(aid, 0.0) + 0.6 / (60 + pos + 1)
    if st_dedup:
        for pos, (aid, sc) in enumerate(st_dedup):
            votes[aid] = votes.get(aid, 0.0) + (1.1 * float(sc)) / (60 + pos + 1)
    fused_raw = sorted(votes.items(), key=lambda item: -item[1])
    fused = _dedupe_items(fused_raw, lambda item: item[0], texts_map, clusters)
    if _xray is not None:
        stages_ms["rrf_ms"] = round((time.perf_counter() - t_rrf) * 1000.0, 3)

    xray_breakdown: dict[str, dict[str, Any]] | None = {} if _xray is not None else None
    drilled_ids: list[str] = []
    final_order: list[tuple[str, float, float | None]]
    if effective_reranker is not None and fused and query.offset < max(need, 16):
        t_rr = time.perf_counter() if _xray is not None else 0.0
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

        parent_ctx_map: dict[str, str] = {}
        if sibling_drilldown:
            seed_ids = (
                [aid for aid, _score in fused[:16]]
                + [h["asset_id"] for h in wh_dedup[:8]]
                + [aid for aid, _sim in vec_dedup[:8]]
                + [h["asset_id"] for h in awh_dedup[:8]]
                + [aid for aid, _sim in avec_dedup[:8]]
            )
            drilled_ids = _drilldown_siblings(
                store,
                seed_ids,
                query_text=query.text,
                expanded_terms=[*anchor_terms, *expanded_terms],
                already_seen=seen_pool,
                allowed_ids=allowed,
                texts_map=texts_map,
                clusters=clusters,
            )
            for aid in drilled_ids:
                seen_pool.add(aid)
                keys = _fold_keys(aid, texts_map, clusters)
                if keys:
                    seen_pool.update(keys)
                rerank_ids.append(aid)
            if not anchor_terms:
                anchor_terms = _extract_query_anchors(store, query.text)
            alias_only_ids = set(alias_cov_by_id) - set(word_by_id)
            ctx_targets = _context_eligible_pool_ids(
                store,
                rerank_ids,
                drilled_ids,
                texts_map,
                query_text=query.text,
                anchor_terms=anchor_terms,
                alias_only_ids=alias_only_ids,
            )
            if ctx_targets:
                parent_ctx_map = _batch_parent_context(
                    store,
                    ctx_targets,
                    texts_map,
                    max_chars=_SIBLING_DRILLDOWN_MAX_CHARS,
                )

        passages = [
            _rerank_passage(
                *texts_map.get(aid, ("", "", "", "")),
                query_text=query.text,
                parent_context=parent_ctx_map.get(aid, ""),
            )
            for aid in rerank_ids
        ]
        rr_scores = _rerank_with_cache(store, effective_reranker, query.text, passages)
        reranked: dict[str, float] = {aid: float(rr) for aid, rr in zip(rerank_ids, rr_scores, strict=True)}
        drilled_set = set(drilled_ids)
        # Nothing in the pool that the reranker finds relevant (or flat score spread): the pool
        # was too narrow, not the library too poor. Read the next candidates in fused order, capped
        # at _DEEPEN_ROUNDS so latency stays bounded. Exclude low-score drilled siblings that will
        # be dropped from final ranking so they do not mask the deepening threshold.
        for _round in range(_DEEPEN_ROUNDS):
            effective_reranked = {
                aid: rr
                for aid, rr in reranked.items()
                if not (aid in drilled_set and float(rr) < _DRILLDOWN_MIN_RERANK)
            }
            if not _should_deepen(effective_reranked):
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
                effective_reranker,
                query.text,
                [
                    _rerank_passage(
                        *texts_map.get(aid, ("", "", "", "")),
                        query_text=query.text,
                    )
                    for aid in more
                ],
            )
            reranked.update(zip(more, (float(rr) for rr in deeper), strict=True))
        if _xray is not None:
            stages_ms["rerank_ms"] = round((time.perf_counter() - t_rr) * 1000.0, 3)

        t_sib = time.perf_counter() if _xray is not None else 0.0
        # Compute sibling context boosts over top-30 fused candidates (+ rerank pool & drilled siblings).
        sib_cands = list(dict.fromkeys([
            *(aid for aid, _score in fused[:_SIBLING_TOP_CANDIDATES]),
            *rerank_ids,
            *drilled_ids,
        ]))
        sib_boosts = _sibling_context_boosts(
            store,
            sib_cands,
            texts_map,
            query.text,
            extra_synonyms=extra_synonyms,
            expand=expand,
            max_candidates=len(sib_cands),
        )
        if _xray is not None:
            stages_ms["sibling_ms"] = round((time.perf_counter() - t_sib) * 1000.0, 3)

        # The partial-coverage and alias bonuses are relative to how confident the
        # reranker is about the best of what it read. An absolute bonus decided the
        # order wherever the reranker found nothing strongly relevant: every score
        # near zero, and a 0.05-coverage term that barely matched outranked the
        # passage the reranker liked four to eighty times more (measured on a real
        # library, where pieces of one scratch dump held a paraphrased question's
        # answer out of the page). At a best of 0.5 and above the old weight stands
        # unchanged; an exact hit on every word of the question keeps its absolute
        # anchor either way.
        effective_reranked = {
            aid: rr
            for aid, rr in reranked.items()
            if not (aid in drilled_set and float(rr) < _DRILLDOWN_MIN_RERANK)
        }
        confidence = min(2.0 * max(effective_reranked.values(), default=0.0), 1.0)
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
        is_nat_q = _is_natural_question(query.text)
        weak_penalty_amt = 0.07 if is_nat_q else 0.04
        rescored: list[tuple[str, float, float]] = []
        for aid, rr in reranked.items():
            # Prevent low-relevance drilled siblings from displacing primary hits.
            if aid in drilled_set and float(rr) < _DRILLDOWN_MIN_RERANK:
                continue
            cov = cov_by_id.get(aid, 0.0)
            word_bonus = (0.15 * cov) if cov >= 0.99 else (0.05 * cov * confidence)
            acov = alias_cov_by_id.get(aid, 0.0)
            kind, _title, _text, rel_path = texts_map.get(aid, ("", "", "", ""))
            alias_bonus = 0.08 * (acov ** 2) * confidence
            bonus = max(word_bonus, alias_bonus)
            # A dump record and a stand-in-channel run or trial are weak evidence of what was
            # actually designed: every other consumer of the library treats them as
            # second-class (the prior pack leaves stand-in points out, the spec
            # finder skips them), so the ranking does not hand them a page place
            # over a passage that answers the question. Natural-language questions also
            # weakly penalize raw .log files.
            is_weak = (
                kind == "record"
                or (kind in ("design_run", "eval_point") and tiers.get(aid) == "fake")
                or (is_nat_q and rel_path.lower().endswith(".log"))
            )
            weak_penalty = weak_penalty_amt if (not query.kinds and is_weak) else 0.0
            raw_sib = sib_boosts.get(aid, 0.0)
            sib_gated = bool(raw_sib > 0.0 and float(rr) < 0.05)
            sib_bonus = (raw_sib * confidence) if float(rr) >= 0.05 else 0.0
            final_s = 0.85 * float(rr) + bonus + sib_bonus - weak_penalty
            rescored.append((aid, final_s, float(rr)))
            if xray_breakdown is not None:
                xray_breakdown[aid] = {
                    "word_bonus": round(word_bonus, 6),
                    "alias_bonus": round(alias_bonus, 6),
                    "sib_bonus": round(sib_bonus, 6),
                    "sib_gated": sib_gated,
                    "weak_penalty": round(weak_penalty, 6),
                }
        rescored.sort(key=lambda item: -item[1])
        final_order = list(rescored)
        min_rescored = min((s for _a, s, _r in rescored), default=0.0)
        base_rrf = fused[0][1] if fused else 1.0
        for aid, rrf_score in fused:
            if aid not in reranked:
                ratio = rrf_score / base_rrf if base_rrf else 0.0
                if min_rescored > 0.0:
                    tail_s = (min_rescored * 0.5) * ratio
                else:
                    # Keep un-reranked tail strictly below every penalized reranked hit and monotonic in RRF.
                    tail_s = (min_rescored - 1e-3) - (1.0 - ratio) * 0.1
                final_order.append((aid, tail_s, None))
                if xray_breakdown is not None:
                    xray_breakdown[aid] = {
                        "word_bonus": 0.0,
                        "alias_bonus": 0.0,
                        "sib_bonus": 0.0,
                        "sib_gated": False,
                        "weak_penalty": 0.0,
                    }
    else:
        t_sib = time.perf_counter() if _xray is not None else 0.0
        sib_boosts = _sibling_context_boosts(
            store,
            [aid for aid, _score in fused[:_SIBLING_TOP_CANDIDATES]],
            texts_map,
            query.text,
            extra_synonyms=extra_synonyms,
            expand=expand,
        )
        if _xray is not None:
            stages_ms["sibling_ms"] = round((time.perf_counter() - t_sib) * 1000.0, 3)
        if sib_boosts:
            base_rrf = fused[0][1] if fused else 0.0
            boosted = [(aid, rrf_score + sib_boosts.get(aid, 0.0) * base_rrf * 2.0, None) for aid, rrf_score in fused]
            boosted.sort(key=lambda item: -item[1])
            final_order = boosted
            if xray_breakdown is not None:
                for aid, _rrf in fused:
                    sb = sib_boosts.get(aid, 0.0) * base_rrf * 2.0
                    xray_breakdown[aid] = {
                        "word_bonus": 0.0,
                        "alias_bonus": 0.0,
                        "sib_bonus": round(sb, 6),
                        "sib_gated": False,
                        "weak_penalty": 0.0,
                    }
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
    combined = _collapse_archive_duplicate_hits(store, _mark_copies(store, combined, clusters))

    if _xray is not None:
        stages_ms["total_ms"] = round((time.perf_counter() - t_start) * 1000.0, 3)
        word_rank_map = {h["asset_id"]: idx for idx, h in enumerate(wh_dedup, start=1)}
        vec_rank_map = {aid: idx for idx, (aid, _s) in enumerate(vec_dedup, start=1)}
        alias_word_rank_map = {h["asset_id"]: idx for idx, h in enumerate(awh_dedup, start=1)}
        alias_vec_rank_map = {aid: idx for idx, (aid, _s) in enumerate(avec_dedup, start=1)}
        struct_rank_map = {aid: idx for idx, (aid, _s) in enumerate(st_dedup, start=1)}
        sparse_score_map = dict(sp_dedup)
        rrf_map = dict(fused)
        candidates: list[dict[str, Any]] = []
        for rank_idx, (aid, final_s, rr_val) in enumerate(final_order, start=1):
            kind, title, _text, _rel = texts_map.get(aid, ("", "", "", ""))
            bd = (xray_breakdown or {}).get(aid, {})
            candidates.append({
                "asset_id": aid,
                "title": title,
                "kind": kind,
                "rank": rank_idx,
                "word_rank": word_rank_map.get(aid),
                "word_cov": round(cov_by_id.get(aid, 0.0), 4),
                "vec_rank": vec_rank_map.get(aid),
                "vec_sim": sim_by_id.get(aid),
                "alias_word_rank": alias_word_rank_map.get(aid),
                "alias_vec_rank": alias_vec_rank_map.get(aid),
                "struct_rank": struct_rank_map.get(aid),
                "sparse_score": sparse_score_map.get(aid),
                "colbert_score": round(rr_val, 4) if (using_colbert and rr_val is not None) else None,
                "rrf_score": round(rrf_map.get(aid, 0.0), 6),
                "rerank_raw": round(rr_val, 6) if rr_val is not None else None,
                "word_bonus": float(bd.get("word_bonus", 0.0)),
                "alias_bonus": float(bd.get("alias_bonus", 0.0)),
                "sib_bonus": float(bd.get("sib_bonus", 0.0)),
                "sib_gated": bool(bd.get("sib_gated", False)),
                "weak_penalty": float(bd.get("weak_penalty", 0.0)),
                "final_score": round(final_s, 6),
            })
        _xray.update({
            "query": query.text,
            "mode": "hybrid",
            "fts_stage": (fts_meta or {}).get("fts_stage", "full"),
            **({"fts_narrow_terms": fts_meta["fts_narrow_terms"]} if fts_meta and "fts_narrow_terms" in fts_meta else {}),
            **({"rf_constraints": rf_constraints} if rf_constraints else {}),
            "weights": {
                "word": w_word,
                "vec": w_vec,
                "alias_word": w_alias_word,
                "alias_vec": w_alias_vec,
                "sparse": 0.6 if use_sparse else 0.0,
                "struct": 1.1 if st_dedup else 0.0,
            },
            "expanded_aliases": expanded_terms,
            "pruned_aliases": pruned_alias_terms,
            "drilled_siblings": len(drilled_ids),
            "stages_ms": stages_ms,
            "candidates": candidates,
        })

    return combined, max(word_total, len(final_order))


def hybrid_search(
    store: Store,
    query: SearchQuery,
    *,
    encoder: Encoder | None = None,
    reranker: Reranker | None = None,
    mode: str = "auto",
    expand: bool = True,
    extra_synonyms: tuple[SynonymGroup, ...] = (),
    use_sparse: bool = False,
    use_colbert: bool = False,
    sibling_drilldown: bool = True,
) -> tuple[list[dict[str, Any]], int]:
    """Run word, vector, or RRF hybrid search (with optional local reranker) depending on ``mode``."""
    return _hybrid_search_impl(
        store,
        query,
        encoder=encoder,
        reranker=reranker,
        mode=mode,
        expand=expand,
        extra_synonyms=extra_synonyms,
        use_sparse=use_sparse,
        use_colbert=use_colbert,
        sibling_drilldown=sibling_drilldown,
    )


def explain_search(
    store: Store,
    query: SearchQuery,
    *,
    encoder: Encoder | None = None,
    reranker: Reranker | None = None,
    mode: str = "hybrid",
    extra_synonyms: tuple[SynonymGroup, ...] = (),
    expand: bool = True,
    use_sparse: bool = False,
    use_colbert: bool = False,
    sibling_drilldown: bool = True,
) -> dict[str, Any]:
    """Run search and return ``{"hits", "total", "xray"}`` with stage timings and score breakdown."""
    xray: dict[str, Any] = {}
    hits, total = _hybrid_search_impl(
        store,
        query,
        encoder=encoder,
        reranker=reranker,
        mode=mode,
        expand=expand,
        extra_synonyms=extra_synonyms,
        use_sparse=use_sparse,
        use_colbert=use_colbert,
        sibling_drilldown=sibling_drilldown,
        _xray=xray,
    )
    return {"hits": hits, "total": total, "xray": xray}


def rebuild_fts(store: Store) -> int:
    """Recreate the full-text index from the assets table. Returns rows indexed."""
    conn = store.conn
    from .textutil import token_string

    try:
        conn.execute("DELETE FROM assets_fts")
        conn.execute("DELETE FROM fts_rows")
        rows = conn.execute("SELECT asset_id, title, text, tags_json FROM assets").fetchall()
        for row in rows:
            store.fts_add(
                row["asset_id"], token_string(row["title"] or ""), token_string(row["text"] or ""),
                token_string(" ".join(json.loads(row["tags_json"] or "[]"))),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return len(rows)
