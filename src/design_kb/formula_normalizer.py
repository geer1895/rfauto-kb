"""Pure-stdlib RF formula, unit, spelling, part-number, and identifier normalizer.

Generates strictly additive index tokens and bounded query-time equivalents so
existing exact tokens and already-indexed FTS5 databases remain backward
compatible while UK/US spelling variants, unit conversions, LaTeX/Unicode RF
symbols, hyphenated part numbers, and CamelCase identifiers match reliably.
"""

from __future__ import annotations

import re
from typing import Any

# Bidirectional UK <-> US RF & engineering spelling pairs (base + inflected forms).
_UK_US_PAIRS: tuple[tuple[str, str], ...] = (
    ("analyser", "analyzer"),
    ("analysers", "analyzers"),
    ("centre", "center"),
    ("centres", "centers"),
    ("centred", "centered"),
    ("centring", "centering"),
    ("polarisation", "polarization"),
    ("polarisations", "polarizations"),
    ("polarise", "polarize"),
    ("polarised", "polarized"),
    ("polarising", "polarizing"),
    ("optimisation", "optimization"),
    ("optimisations", "optimizations"),
    ("optimise", "optimize"),
    ("optimised", "optimized"),
    ("optimising", "optimizing"),
    ("modelling", "modeling"),
    ("modelled", "modeled"),
    ("metre", "meter"),
    ("metres", "meters"),
    ("millimetre", "millimeter"),
    ("millimetres", "millimeters"),
    ("behaviour", "behavior"),
    ("behaviours", "behaviors"),
    ("colour", "color"),
    ("colours", "colors"),
    ("aluminium", "aluminum"),
    ("catalogue", "catalog"),
    ("catalogues", "catalogs"),
    ("normalise", "normalize"),
    ("normalised", "normalized"),
    ("normalising", "normalizing"),
    ("normalisation", "normalization"),
    ("characterise", "characterize"),
    ("characterised", "characterized"),
    ("characterising", "characterizing"),
    ("characterisation", "characterization"),
    ("parametrise", "parameterize"),
    ("parametrised", "parameterized"),
    ("parametrising", "parameterizing"),
    ("parametrisation", "parameterization"),
    ("synthesise", "synthesize"),
    ("synthesised", "synthesized"),
    ("synthesising", "synthesizing"),
    ("minimise", "minimize"),
    ("minimised", "minimized"),
    ("minimising", "minimizing"),
    ("maximise", "maximize"),
    ("maximised", "maximized"),
    ("maximising", "maximizing"),
)


def _build_spelling_map(pairs: tuple[tuple[str, str], ...]) -> dict[str, tuple[str, ...]]:
    mapping: dict[str, list[str]] = {}
    for uk, us in pairs:
        uk_l = uk.lower()
        us_l = us.lower()
        mapping.setdefault(uk_l, [])
        mapping.setdefault(us_l, [])
        if us_l not in mapping[uk_l]:
            mapping[uk_l].append(us_l)
        if uk_l not in mapping[us_l]:
            mapping[us_l].append(uk_l)
    return {k: tuple(v) for k, v in mapping.items()}


_UK_US_MAP: dict[str, tuple[str, ...]] = _build_spelling_map(_UK_US_PAIRS)

_WORD_RE = re.compile(r"[A-Za-z]+")
_FREQ_RE = re.compile(r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*(ghz|mhz|khz)(?![A-Za-z0-9])", re.IGNORECASE)
_LEN_RE = re.compile(r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*(mil|mm)(?![A-Za-z0-9])", re.IGNORECASE)
_OHM_RE = re.compile(
    r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*(?:-\s*)?(?:ohms?|\\Omega|[\u03a9\u2126])(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_DB_RE = re.compile(r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*(?:-\s*)?(dBm|dBi|dBc|dB)(?![A-Za-z0-9])", re.IGNORECASE)

# LaTeX & Unicode RF physical symbols.
_EPS_R_RE = re.compile(
    r"(?:\\(?:var)?epsilon\s*_\s*(?:\{\s*r\s*\}|r\b)"
    r"|[\u03b5\u03f5]\s*_\s*(?:\{\s*r\s*\}|r\b)"
    r"|(?<![A-Za-z0-9_])[\u03b5\u03f5]r(?![A-Za-z0-9_]))",
    re.IGNORECASE,
)
_TAN_DELTA_RE = re.compile(
    r"(?:\\tan\s*\\delta\b"
    r"|(?<![A-Za-z0-9_])tan\s*[\u03b4_]\s*delta\b"
    r"|(?<![A-Za-z0-9_])tan\s*\u03b4(?![A-Za-z0-9_])"
    r"|(?<![A-Za-z0-9_])tan_delta(?![A-Za-z0-9_]))",
    re.IGNORECASE,
)
_S_PARAM_RE = re.compile(
    r"(?<![A-Za-z0-9_])\|?\s*S(?:"
    r"_\s*\{\s*([1-9])\s*,?\s*([1-9])\s*\}"
    r"|_\s*([1-9])([1-9])\b"
    r"|\(\s*([1-9])\s*,\s*([1-9])\s*\)"
    r"|([1-9])([1-9])\b"
    r")\s*\|?(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
_QUARTER_WAVE_RE = re.compile(
    r"(?:\\frac\s*\{\s*\\lambda\s*\}\s*\{\s*4\s*\}"
    r"|\\lambda\s*/\s*4\b"
    r"|\u03bb\s*/\s*4(?![0-9])"
    r"|(?<![A-Za-z0-9_])lambda\s*/\s*4(?![0-9])"
    r"|(?<![A-Za-z0-9_])quarter[\s-]+wave(?![A-Za-z0-9_]))",
    re.IGNORECASE,
)
_Z0_RE = re.compile(r"(?<![A-Za-z0-9_])Z(?:_\s*\{\s*0\s*\}|_\s*0|0)(?![A-Za-z0-9_])", re.IGNORECASE)
_F0_RE = re.compile(r"(?<![A-Za-z0-9_])f(?:_\s*\{\s*0\s*\}|_\s*0|0)(?![A-Za-z0-9_])", re.IGNORECASE)
_QL_RE = re.compile(r"(?<![A-Za-z0-9_])Q(?:_\s*\{\s*L\s*\}|_\s*L)(?![A-Za-z0-9_])")
_QU_RE = re.compile(r"(?<![A-Za-z0-9_])Q(?:_\s*\{\s*u\s*\}|_\s*u)(?![A-Za-z0-9_])")

# Alphanumeric / hyphenated part numbers and laminate codes.
_PART_DIGIT_RE = re.compile(
    r"(?<![A-Za-z0-9_])([A-Za-z]{2,8}(?:-\d+[A-Za-z0-9]*|\d+[A-Za-z0-9]*)(?:-[A-Za-z0-9]+)*)(?![A-Za-z0-9_])"
)
_PART_LETTER_SUFFIX_RE = re.compile(r"(?<![A-Za-z0-9_])([A-Z]{2,6}-[A-Z])(?![A-Za-z0-9_])")

# CamelCase technical identifier splitting.
_CAMEL_CANDIDATE_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z][A-Za-z0-9]*[A-Z][A-Za-z0-9]*(?![A-Za-z0-9])")
_CAMEL_BOUNDARY_RE = re.compile(r"[a-z][A-Z]|[A-Z]{2,}[a-z]")
_CAMEL_PIECE_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z]|\b|[0-9])|[A-Z]?[a-z]+|\d+")

_UNIT_WORDS = frozenset(
    {
        "ghz",
        "mhz",
        "khz",
        "thz",
        "hz",
        "db",
        "dbm",
        "dbi",
        "dbc",
        "mm",
        "mil",
        "cm",
        "um",
        "nm",
        "ph",
        "nh",
        "uh",
        "mh",
        "pf",
        "nf",
        "uf",
        "mf",
        "kv",
        "mv",
        "uv",
        "kw",
        "mw",
        "uw",
    }
)


def _fmt_num(value: float, max_decimals: int = 3) -> str:
    rounded = round(value, max_decimals)
    if rounded == 0:
        return "0"
    text = f"{rounded:.{max_decimals}f}".rstrip("0").rstrip(".")
    return text or "0"


def _add_unique(target: list[str], seen: set[str], value: str) -> None:
    cleaned = value.strip()
    if not cleaned:
        return
    key = cleaned.lower()
    if key not in seen:
        seen.add(key)
        target.append(cleaned)


def _contains_literal(lowered_text: str, phrase: str) -> bool:
    needle = phrase.lower().strip()
    if not needle:
        return True
    if re.fullmatch(r"[a-z0-9_]+", needle):
        return bool(re.search(rf"(?<![a-z0-9_]){re.escape(needle)}(?![a-z0-9_])", lowered_text))
    return needle in lowered_text


def uk_us_variants(token: str) -> tuple[str, ...]:
    """Return UK<->US RF spelling counterparts for ``token`` (lowercased)."""
    return _UK_US_MAP.get(token.strip().lower(), ())


def _freq_equivalents(text: str) -> tuple[list[str], list[str]]:
    tokens: list[str] = []
    equivs: list[str] = []
    for match in _FREQ_RE.finditer(text):
        val = float(match.group(1))
        if val <= 0:
            continue
        unit = match.group(2).lower()
        orig_num = _fmt_num(val, 6)
        tokens.append(f"{orig_num}{unit}")
        if unit == "ghz":
            mhz = val * 1000.0
            mhz_str = _fmt_num(mhz, 3)
            tokens.extend([mhz_str, "mhz", f"{mhz_str}mhz"])
            equivs.extend([f"{mhz_str} MHz", f"{mhz_str}mhz"])
        elif unit == "mhz":
            if val >= 10.0:
                ghz = val / 1000.0
                ghz_str = _fmt_num(ghz, 6)
                tokens.extend([ghz_str, "ghz", f"{ghz_str}ghz"])
                equivs.extend([f"{ghz_str} GHz", f"{ghz_str}ghz"])
            else:
                khz = val * 1000.0
                khz_str = _fmt_num(khz, 3)
                tokens.extend([khz_str, "khz", f"{khz_str}khz"])
                equivs.extend([f"{khz_str} kHz", f"{khz_str}khz"])
        elif unit == "khz":
            if val >= 100.0:
                mhz = val / 1000.0
                mhz_str = _fmt_num(mhz, 6)
                tokens.extend([mhz_str, "mhz", f"{mhz_str}mhz"])
                equivs.extend([f"{mhz_str} MHz", f"{mhz_str}mhz"])
    return tokens, equivs


def _length_equivalents(text: str) -> tuple[list[str], list[str]]:
    tokens: list[str] = []
    equivs: list[str] = []
    for match in _LEN_RE.finditer(text):
        val = float(match.group(1))
        if val <= 0 or val > 10000.0:
            continue
        unit = match.group(2).lower()
        orig_num = _fmt_num(val, 6)
        tokens.append(f"{orig_num}{unit}")
        if unit == "mil":
            mm_str = _fmt_num(val * 0.0254, 3)
            tokens.extend([mm_str, "mm", f"{mm_str}mm"])
            equivs.extend([f"{mm_str} mm", f"{mm_str}mm"])
        elif unit == "mm":
            mils = val / 0.0254
            if abs(mils - round(mils)) <= 0.05:
                mil_str = str(int(round(mils)))
            else:
                mil_str = _fmt_num(mils, 1)
            tokens.extend([mil_str, "mil", f"{mil_str}mil"])
            equivs.extend([f"{mil_str} mil", f"{mil_str}mil"])
    return tokens, equivs


def _impedance_db_equivalents(text: str) -> tuple[list[str], list[str]]:
    tokens: list[str] = []
    equivs: list[str] = []
    for match in _OHM_RE.finditer(text):
        num = _fmt_num(float(match.group(1)), 3)
        tokens.extend([num, "ohm", f"{num}ohm"])
        equivs.extend([f"{num} ohm", f"{num}ohm"])
    for match in _DB_RE.finditer(text):
        num = _fmt_num(float(match.group(1)), 3)
        unit = match.group(2).lower()
        tokens.extend([num, unit, f"{num}{unit}"])
        equivs.extend([f"{num}{unit}", f"{num} {match.group(2)}"])
    return tokens, equivs


def _symbol_equivalents(text: str) -> tuple[list[str], list[str]]:
    tokens: list[str] = []
    equivs: list[str] = []
    if _EPS_R_RE.search(text):
        tokens.extend(["er", "dk"])
        equivs.extend(["er", "dk", "eps_r"])
    if _TAN_DELTA_RE.search(text):
        tokens.extend(["tan_delta", "df"])
        equivs.extend(["tan_delta", "df"])
    for match in _S_PARAM_RE.finditer(text):
        pairs = (
            (match.group(1), match.group(2)),
            (match.group(3), match.group(4)),
            (match.group(5), match.group(6)),
            (match.group(7), match.group(8)),
        )
        for i_port, j_port in pairs:
            if i_port and j_port:
                sym = f"s{i_port}{j_port}"
                tokens.append(sym)
                equivs.append(sym)
                break
    if _QUARTER_WAVE_RE.search(text):
        tokens.extend(["quarter_wave", "lambda_4"])
        equivs.extend(["quarter wave", "lambda/4", "quarter_wave", "lambda_4"])
    if _Z0_RE.search(text):
        tokens.append("z0")
        equivs.append("z0")
    if _F0_RE.search(text):
        tokens.append("f0")
        equivs.append("f0")
    if _QL_RE.search(text):
        tokens.append("ql")
        equivs.append("ql")
    if _QU_RE.search(text):
        tokens.append("qu")
        equivs.append("qu")
    return tokens, equivs


def _part_number_equivalents(text: str) -> tuple[list[str], list[str]]:
    tokens: list[str] = []
    equivs: list[str] = []
    for regex in (_PART_DIGIT_RE, _PART_LETTER_SUFFIX_RE):
        for match in regex.finditer(text):
            raw = match.group(1)
            if len(raw) > 24:
                continue
            low = raw.lower()
            fused = low.replace("-", "")
            if fused and fused != low:
                tokens.extend([fused, low])
                equivs.extend([fused, low])
            elif fused:
                tokens.append(fused)
                equivs.append(fused)
    return tokens, equivs


def _camelcase_equivalents(text: str) -> tuple[list[str], list[str]]:
    tokens: list[str] = []
    equivs: list[str] = []
    for match in _CAMEL_CANDIDATE_RE.finditer(text):
        word = match.group(0)
        low = word.lower()
        if low in _UNIT_WORDS or not _CAMEL_BOUNDARY_RE.search(word):
            continue
        pieces = [p.lower() for p in _CAMEL_PIECE_RE.findall(word)]
        if len(pieces) < 2:
            continue
        tokens.append(low)
        for piece in pieces:
            if len(piece) >= 2:
                tokens.append(piece)
                equivs.append(piece)
    return tokens, equivs


def _spelling_equivalents(text: str) -> tuple[list[str], list[str]]:
    tokens: list[str] = []
    equivs: list[str] = []
    for match in _WORD_RE.finditer(text):
        variants = uk_us_variants(match.group(0))
        if variants:
            tokens.extend(variants)
            equivs.extend(variants)
    return tokens, equivs


def normalize_index_tokens(text: str) -> list[str]:
    """Return strictly additive normalized RF tokens for indexing, deduplicated in order."""
    if not text:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for extractor in (
        _spelling_equivalents,
        _freq_equivalents,
        _length_equivalents,
        _impedance_db_equivalents,
        _symbol_equivalents,
        _part_number_equivalents,
        _camelcase_equivalents,
    ):
        toks, _equivs = extractor(text)
        for tok in toks:
            _add_unique(out, seen, tok.lower())
    return out


def normalize_query_text(query: str) -> dict[str, Any]:
    """Extract normalized RF tokens and human-readable FTS-friendly query equivalents."""
    raw = (query or "").strip()
    if not raw:
        return {"normalized_terms": [], "extra_terms": [], "equivalents": []}

    lowered = raw.lower()
    norm_terms: list[str] = []
    seen_norm: set[str] = set()
    equivalents: list[str] = []
    seen_eq: set[str] = set()

    for extractor in (
        _spelling_equivalents,
        _freq_equivalents,
        _length_equivalents,
        _impedance_db_equivalents,
        _symbol_equivalents,
        _part_number_equivalents,
        _camelcase_equivalents,
    ):
        toks, eqs = extractor(raw)
        for tok in toks:
            low = tok.lower()
            _add_unique(norm_terms, seen_norm, low)
        for eq in eqs:
            if not _contains_literal(lowered, eq):
                _add_unique(equivalents, seen_eq, eq)

    extra_terms = [t for t in norm_terms if not _contains_literal(lowered, t)]
    return {
        "normalized_terms": norm_terms,
        "extra_terms": extra_terms,
        "equivalents": equivalents,
    }


def normalize_formula_key(expr: str) -> str:
    """Return a canonical lowercase key for linking LaTeX/ASCII physics equations."""
    raw = str(expr or "").strip()
    if not raw:
        return ""
    s = raw.replace("$$", "").replace("$", "")
    replacements = (
        ("\\varepsilon", "eps"),
        ("\\epsilon", "eps"),
        ("\\lambda", "lambda"),
        ("\\omega", "omega"),
        ("\\theta", "theta"),
        ("\\phi", "phi"),
        ("\\sigma", "sigma"),
        ("\\mu", "mu"),
        ("\\pi", "pi"),
        ("\\cdot", "*"),
        ("\\times", "*"),
        ("\\left", ""),
        ("\\right", ""),
        ("\\mathrm", ""),
        ("\\text", ""),
    )
    for old, new in replacements:
        s = s.replace(old, new)
    s = re.sub(r"\\frac\s*\{([^{}]+)\}\s*\{([^{}]+)\}", r"(\1)/(\2)", s)
    s = re.sub(r"\s+", "", s).lower()
    return re.sub(r"[^a-z0-9_=\+\-\*/\^\.\(\),]", "", s)
