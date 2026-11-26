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


# Words of a question that say nothing about what is looked for. Left out of a query, so
# that "the width of the arm" asks for two things and not five, and a passage holding
# "of" and "the" three times over does not rank above one holding the width and the arm.
_STOP_WORDS = frozenset(
    """a an the and or of to in on for with at by from as is are was were be been being it its this that
    these those into about over under between than then has have had not no nor but if so such can could
    should would will shall may might must do does did i you he she we they me him her us them my your his
    our their theirs what which who whom whose how when where why""".split()
)
_STOP_CJK = frozenset("的了在是我有和就都不也一你上到说要以其这那与呢吧吗啊之还为于及把被让从向对着个们它他她")


def meaningful(tokens: list[str]) -> list[str]:
    """The tokens that carry what is looked for, each once, in order."""
    kept: list[str] = []
    for token in tokens:
        if _CJK_START.match(token):
            if any(character in _STOP_CJK for character in token):
                continue
        elif token in _STOP_WORDS:
            continue
        if token not in kept:
            kept.append(token)
    return kept


def match_terms(text: str, *, prefix_last: bool = True) -> list[str]:
    """The index terms of a query as quoted FTS5 expressions, stop words left out.

    A trailing ASCII word gets a prefix match unless the query ends with
    whitespace, so "wilkins" still finds "wilkinson". A query made of stop
    words alone keeps them: it is better to search for something than for nothing.
    """
    raw = text.strip()
    if not raw:
        return []
    tokens = meaningful(tokenize(raw)) or tokenize(raw)
    # A prefix match only makes sense when the user may have stopped mid-word.
    open_ended = text[-1:].isalnum()
    parts: list[str] = []
    for index, token in enumerate(tokens):
        if (
            prefix_last
            and index == len(tokens) - 1
            and open_ended
            and token.isascii()
            and token.isalpha()
            and len(token) > 1
        ):
            parts.append(f'"{token}"*')
        else:
            parts.append(f'"{token}"')
    return parts


def fts_query(text: str, *, prefix_last: bool = True) -> str:
    """An FTS5 MATCH expression for a query: any of its terms, so that what is found is ranked, not refused."""
    return " OR ".join(match_terms(text, prefix_last=prefix_last))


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
