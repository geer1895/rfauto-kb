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

import codecs
import hashlib
import re
from pathlib import Path


def decode_text_bytes(data: bytes, *, errors: str = "replace") -> str:
    """Decode text bytes honoring UTF-32, UTF-16, and UTF-8 BOMs."""
    if data.startswith(codecs.BOM_UTF32_LE):
        return data[len(codecs.BOM_UTF32_LE) :].decode("utf-32-le", errors=errors)
    if data.startswith(codecs.BOM_UTF32_BE):
        return data[len(codecs.BOM_UTF32_BE) :].decode("utf-32-be", errors=errors)
    if data.startswith(codecs.BOM_UTF16_LE):
        return data[len(codecs.BOM_UTF16_LE) :].decode("utf-16-le", errors=errors)
    if data.startswith(codecs.BOM_UTF16_BE):
        return data[len(codecs.BOM_UTF16_BE) :].decode("utf-16-be", errors=errors)
    if data.startswith(codecs.BOM_UTF8):
        return data.removeprefix(codecs.BOM_UTF8).decode("utf-8", errors=errors)
    return data.decode("utf-8", errors=errors)


def read_text_auto(path: Path, *, limit: int | None = None, errors: str = "replace") -> str:
    """Read a text file and decode it with BOM-aware UTF-32/UTF-16/UTF-8 detection."""
    with open(path, "rb") as handle:
        data = handle.read() if limit is None else handle.read(limit)
    return decode_text_bytes(data, errors=errors)


def has_binary_nul(data: bytes) -> bool:
    """Return True if data has NUL bytes and is not valid BOM-tagged UTF-16/UTF-32 text."""
    for bom, width in (
        (codecs.BOM_UTF32_LE, 4),
        (codecs.BOM_UTF32_BE, 4),
        (codecs.BOM_UTF16_LE, 2),
        (codecs.BOM_UTF16_BE, 2),
    ):
        if data.startswith(bom):
            payload = data[len(bom) :]
            usable = (len(payload) // width) * width
            if usable == 0:
                return False
            codec = (
                "utf-32-le"
                if bom == codecs.BOM_UTF32_LE
                else "utf-32-be"
                if bom == codecs.BOM_UTF32_BE
                else "utf-16-le"
                if bom == codecs.BOM_UTF16_LE
                else "utf-16-be"
            )
            try:
                decoded = payload[:usable].decode(codec, errors="strict")
            except UnicodeDecodeError:
                return True
            ctrl = sum(1 for ch in decoded if ord(ch) < 32 and ch not in "\t\n\r\f\v")
            return ctrl > 0
    return b"\x00" in data


def decode_touchstone_bytes(data: bytes) -> str:
    """Decode Touchstone bytes honoring BOMs, then UTF-8 -> GB18030 -> latin-1 fallback."""
    if data.startswith(codecs.BOM_UTF32_LE):
        return data[len(codecs.BOM_UTF32_LE) :].decode("utf-32-le", errors="replace")
    if data.startswith(codecs.BOM_UTF32_BE):
        return data[len(codecs.BOM_UTF32_BE) :].decode("utf-32-be", errors="replace")
    if data.startswith(codecs.BOM_UTF16_LE):
        return data[len(codecs.BOM_UTF16_LE) :].decode("utf-16-le", errors="replace")
    if data.startswith(codecs.BOM_UTF16_BE):
        return data[len(codecs.BOM_UTF16_BE) :].decode("utf-16-be", errors="replace")
    if data.startswith(codecs.BOM_UTF8):
        return data.removeprefix(codecs.BOM_UTF8).decode("utf-8", errors="replace")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        pass
    try:
        return data.decode("gb18030")
    except UnicodeDecodeError:
        return data.decode("latin-1")

_TOKEN = re.compile(
    r"\d+(?:\.\d+)?(?:[eE][+-]?\d+)?"  # number
    r"|[A-Za-z]+"  # ASCII letters
    r"|[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+"  # CJK run
    r"|[^\W\d_]+",  # any other letters
    re.UNICODE,
)
_CJK_START = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
_RF_COMPOSITE = re.compile(r"(?<![A-Za-z0-9])([Ss][1-9]\d?|[Ff]0|[Zz]0)(?![A-Za-z0-9])")
_NEG_DB = re.compile(r"(?<![A-Za-z0-9])(-\d+(?:\.\d+)?)\s*(?=[dD][bB]\b)")


def tokenize(text: str) -> list[str]:
    """Split text into index tokens. Deterministic and dependency-free.

    Preserves base tokens (so ``"S11"`` yields ``"s"``, ``"11"``) and also
    emits dual-indexed RF composite symbols (``"s11"``, ``"f0"``, ``"z0"``,
    and FTS5-safe negative dB tokens like ``"neg_15_db"`` in ``"-15 dB"``).
    """
    tokens: list[str] = []
    pos = 0
    length = len(text)
    matches = list(_TOKEN.finditer(text))
    i = 0
    while i < len(matches):
        match = matches[i]
        piece = match.group(0)
        if _CJK_START.match(piece):
            tokens.extend(piece)
            tokens.extend(piece[j : j + 2] for j in range(len(piece) - 1))
            i += 1
            continue
        low = piece.lower()
        tokens.append(low)
        # Dual-index RF composite symbols (e.g. S11 -> s, 11, s11; f0 -> f, 0, f0; Z0 -> z, 0, z0).
        if i > 0:
            prev = matches[i - 1]
            if prev.end() == match.start():
                combined = prev.group(0) + piece
                if _RF_COMPOSITE.fullmatch(combined):
                    tokens.append(combined.lower())
        # Dual-index negative dB values as FTS5-safe tokens (e.g. "-15 dB" -> ..., neg_15_db, db).
        start = match.start()
        if start > 0 and text[start - 1] == "-" and piece[:1].isdigit():
            if _NEG_DB.match(text, start - 1):
                tokens.append(f"neg_{low}_db")
        pos = match.end()
        _ = pos
        i += 1
    _ = length
    return tokens


def extra_rf_tokens(text: str) -> list[str]:
    """Additive RF formula, unit, spelling, part-number, and CamelCase index tokens."""
    from .formula_normalizer import normalize_index_tokens

    return normalize_index_tokens(text)


def token_string(text: str) -> str:
    """Whitespace-joined tokens, the form stored in the full-text index.

    Keeps the exact output of ``tokenize(text)`` first and appends only new
    additive normalized RF tokens not already emitted by ``tokenize(text)``.
    """
    base = tokenize(text)
    if not base:
        return ""
    seen = set(base)
    extras = [tok for tok in extra_rf_tokens(text) if tok not in seen]
    if not extras:
        return " ".join(base)
    return " ".join([*base, *extras])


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
# Generic RF single-character CJK nouns/suffixes pruned when CJK bigrams are already present.
_GENERIC_CJK_UNIGRAMS = frozenset("器波线频阻电")
# Structural particles that almost never belong inside a real technical bigram (e.g. "器的", "的隔").
_BOUNDARY_PARTICLES = frozenset("的了呢吧吗啊之与及把被让们这那其你我他她它")
# Explicit two-character Chinese stopwords; avoids wiping real RF bigrams containing
# content-bearing single chars like 一/上/为/从/向/对/个/在/有/和/不/到.
_STOP_CJK_BIGRAMS = frozenset(
    """我们 你们 他们 她们 它们 这个 那个 什么 怎么 可以 就是 不是 没有 以及 因为 所以 但是 如果 虽然
    或者 还是 这里 那里 一下 一些 一个 一种 之后 之前 其中 进行 对于 关于 由于 通过 使用 作为 成为
    也是 都是 还是 只是 正在 已经 需要 应该 能够""".split()
)


def meaningful(tokens: list[str]) -> list[str]:
    """The tokens that carry what is looked for, each once, in order."""
    has_cjk_bigram = any(len(tok) >= 2 and bool(_CJK_START.match(tok)) for tok in tokens)
    kept: list[str] = []
    for token in tokens:
        if _CJK_START.match(token):
            if len(token) == 1:
                if token in _STOP_CJK:
                    continue
                if has_cjk_bigram and token in _GENERIC_CJK_UNIGRAMS:
                    continue
            elif token in _STOP_CJK_BIGRAMS or any(ch in _BOUNDARY_PARTICLES for ch in token):
                continue
        elif token in _STOP_WORDS:
            continue
        if token not in kept:
            kept.append(token)
    return kept


def match_terms(text: str, *, prefix_last: bool = True) -> list[str]:
    """The index terms of a query as quoted FTS5 expressions, stop words left out.

    A trailing ASCII word gets a prefix match unless the query ends with
    whitespace (or a dropped trailing stop word), so "wilkins" still finds
    "wilkinson". A query made of stop words alone keeps them: it is better to
    search for something than for nothing.
    """
    raw = text.strip()
    if not raw:
        return []
    all_tokens = tokenize(raw)
    tokens = meaningful(all_tokens) or all_tokens
    # A prefix match only makes sense when the user may have stopped mid-word
    # and the final token was not a dropped trailing stop word.
    last_raw = all_tokens[-1] if all_tokens else ""
    open_ended = bool(text[-1:].isalnum()) and bool(tokens) and tokens[-1] == last_raw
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
        raw_tokens = tokenize(query)
        focus_tokens = meaningful(raw_tokens) or raw_tokens
        for token in focus_tokens:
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
