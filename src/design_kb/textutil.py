"""Tokenization shared by the index and the query builder.

The token model has to serve three kinds of input at once: English technical
text, numbers with units ("2.4GHz", "S11", "arm_len_mm"), and Chinese, which has
no spaces to split on. The rules are:

- numbers stay whole, including decimals and exponents ("2.4", "1e-3");
- runs of letters become one token, lowercased ("s", "ghz", "wilkinson");
- a run of CJK characters yields every single character plus every adjacent pair,
  so a query for "滤波器" matches without a dictionary and without bigram-only
  blind spots;
- other scripts (Greek and friends) fall back to whole letter runs.
"""

from __future__ import annotations

import hashlib
import re

_TOKEN = re.compile(
    r"\d+(?:\.\d+)?(?:[eE][+-]?\d+)?"  # number
    r"|[A-Za-z]+"  # ASCII letters
    r"|[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+"  # CJK run
    r"|[^\W\d_]+",  # any other letters
    re.UNICODE,
)
_CJK_START = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")


def tokenize(text: str) -> list[str]:
    """Split text into index tokens. Deterministic and dependency-free."""
    tokens: list[str] = []
    for match in _TOKEN.finditer(text):
        piece = match.group(0)
        if _CJK_START.match(piece):
            tokens.extend(piece)
            tokens.extend(piece[i : i + 2] for i in range(len(piece) - 1))
        else:
            tokens.append(piece.lower())
    return tokens


def token_string(text: str) -> str:
    """Whitespace-joined tokens, the form stored in the full-text index."""
    return " ".join(tokenize(text))


def text_hash(text: str) -> str:
    """Hash of the extracted text. Kept separate from the file hash on purpose."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def fts_query(text: str, *, prefix_last: bool = True) -> str:
    """Build an FTS5 MATCH expression: every token must appear.

    A trailing ASCII word gets a prefix match unless the query ends with
    whitespace, so "wilkins" still finds "wilkinson".
    """
    raw = text.strip()
    if not raw:
        return ""
    tokens = tokenize(raw)
    if not tokens:
        return ""
    parts: list[str] = []
    last_index = len(tokens) - 1
    # A prefix match only makes sense when the user may have stopped mid-word.
    open_ended = text[-1:].isalnum()
    for index, token in enumerate(tokens):
        is_last = index == last_index
        if (
            prefix_last
            and is_last
            and open_ended
            and token.isascii()
            and token.isalpha()
            and len(token) > 1
        ):
            parts.append(f'"{token}"*')
        else:
            parts.append(f'"{token}"')
    return " AND ".join(parts)


def make_snippet(text: str, query: str | None, width: int = 180) -> str:
    """A short excerpt centred on the first query token, cut on whitespace."""
    flat = " ".join(text.split())
    if len(flat) <= width:
        return flat
    start = 0
    if query:
        lowered = flat.lower()
        needle = None
        for token in tokenize(query):
            if len(token) < 2:
                continue
            position = lowered.find(token)
            if position >= 0 and (needle is None or position < needle):
                needle = position
        if needle is not None:
            start = max(0, needle - width // 3)
    excerpt = flat[start : start + width]
    if start > 0:
        excerpt = "…" + excerpt
    if start + width < len(flat):
        excerpt = excerpt + "…"
    return excerpt
