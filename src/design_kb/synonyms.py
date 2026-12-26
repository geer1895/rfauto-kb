"""Bilingual RF/EM domain synonym expansion for query-time recall.

Synonyms never rewrite the stored library or alter strict ``min_coverage > 0``
lexical queries: they generate bounded alias expansions that feed supplementary
candidates into ranking while keeping exact-match coverage intact.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

if TYPE_CHECKING:
    from .config import LibraryConfig

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python < 3.11
    import tomli as tomllib  # type: ignore[no-redef]

SynonymGroup = tuple[str, ...]

# High-IDF RF, microwave, EM solver, and engineering knowledge-base terminology.
# Specific multi-word groups appear before general ones so trigger-span
# deduplication avoids firing both "branchline_2sect" and 1-section "branchline".
DEFAULT_SYNONYM_GROUPS: tuple[SynonymGroup, ...] = (
    ("两节分支线耦合器", "两节分支线", "two-section branchline", "branchline_2sect"),
    ("分支线耦合器", "branchline coupler", "branchline", "branch-line", "90度耦合器", "quadrature hybrid"),
    ("介电常数", "相对介电常数", "permittivity", "dielectric constant", "eps_r", "nrw", "nrw_extract", "dk", "er"),
    ("损耗角正切", "loss tangent", "tan_delta", "df", "dissipation factor"),
    ("特征阻抗", "特性阻抗", "characteristic impedance", "z0"),
    ("反射系数", "回波损耗", "return loss", "s11", "rl"),
    ("插入损耗", "插损", "insertion loss", "s21", "il"),
    ("隔离度", "isolation", "s32", "s41"),
    ("驻波比", "vswr"),
    ("谐振频率", "共振点", "resonant frequency", "f0"),
    ("频率偏高", "谐振偏高", "往高频移动", "higher than expected", "shifted high"),
    ("频率偏低", "谐振偏低", "往低频移动", "lower than expected", "shifted low"),
    ("馈电位置", "馈电", "feed_offset"),
    ("功分器", "功率分配器", "power divider", "wilkinson"),
    ("贴片天线", "微带天线", "patch antenna", "patch"),
    ("微带线", "microstrip", "mline"),
    ("gcpw", "grounded coplanar waveguide", "cbcpw", "conductor-backed coplanar waveguide"),
    ("共面波导", "coplanar waveguide", "cpw"),
    ("名义参数", "nominal", "名义值", "标称", "nominal parameters"),
    ("series and shunt", "series_w_mm", "shunt_w_mm", "arm_len_mm"),
    ("串联支臂", "串联臂", "横臂", "series arm", "series_w_mm"),
    ("并联支臂", "并联臂", "竖臂", "shunt arm", "shunt_w_mm"),
    ("线宽", "trace width", "line width", "arm width", "arm widths"),
    ("臂长", "arm length", "quarter wave", "lambda/4", "arm_len_mm"),
    ("无源性", "passivity", "EnforcePassivity"),
    ("误差容限", "PassivityErrorTolerance"),
    ("插值扫频", "Interpolating"),
    ("只读", "read-only"),
    # Instruments & calibration
    ("vna", "vector network analyzer", "vector network analyser", "network analyzer", "network analyser"),
    ("sna", "scalar network analyzer", "scalar network analyser"),
    ("spectrum analyzer", "spectrum analyser"),
    ("tdr", "time domain reflectometry", "time-domain reflectometry"),
    ("trl", "thru-reflect-line", "thru reflect line"),
    ("solt", "short-open-load-thru", "short open load thru"),
    ("de-embedding", "deembedding", "de-embed", "fixture removal"),
    # Active & passive blocks
    ("lna", "low noise amplifier", "low-noise amplifier"),
    ("pa", "power amplifier"),
    ("bpf", "bandpass filter", "band-pass filter"),
    ("lpf", "lowpass filter", "low-pass filter"),
    ("hpf", "highpass filter", "high-pass filter"),
    ("bsf", "bandstop filter", "band-stop filter", "notch filter"),
    ("vco", "voltage controlled oscillator", "voltage-controlled oscillator"),
    ("pll", "phase-locked loop", "phase locked loop"),
    ("spdt", "rf switch", "single-pole double-throw"),
    ("balun", "balanced-to-unbalanced"),
    ("circulator", "isolator", "rf isolator"),
    ("directional coupler", "coupled-line coupler", "coupled line coupler"),
    # RF metrics
    ("nf", "noise figure", "noise factor"),
    ("iip3", "oip3", "ip3", "third order intercept", "third-order intercept"),
    ("p1db", "1db compression", "1-db compression", "compression point"),
    ("pae", "power added efficiency", "power-added efficiency"),
    ("evm", "error vector magnitude"),
    ("aclr", "acpr", "adjacent channel leakage", "adjacent channel power ratio"),
    ("gd", "group delay"),
    ("fbw", "fractional bandwidth", "relative bandwidth"),
    # Antenna & propagation
    ("hpbw", "half power beamwidth", "half-power beamwidth", "3db beamwidth", "3-db beamwidth"),
    ("sll", "sidelobe level", "side lobe level", "side-lobe level"),
    ("fbr", "front to back ratio", "front-to-back ratio"),
    ("xpd", "cross polarization", "cross polarisation", "cross-pol"),
    ("axial ratio", "circularity"),
    ("eirp", "effective isotropic radiated power"),
    ("rhcp", "lhcp", "circular polarization", "circular polarisation"),
    # Substrates, transmission lines & packaging
    ("siw", "substrate integrated waveguide", "substrate-integrated waveguide"),
    ("ltcc", "low temperature co-fired ceramic", "low-temperature co-fired ceramic"),
    ("mmic", "monolithic microwave integrated circuit"),
    ("pdk", "process design kit"),
    ("ro4350b", "rogers 4350b", "4350b"),
    ("ro4003c", "rogers 4003c", "4003c"),
    ("rt/duroid 5880", "duroid 5880", "ro5880", "rt5880"),
    ("fr-4", "fr4", "flame retardant 4"),
    # Engineering & datasheet terms
    ("dut", "device under test"),
    ("pcb", "printed circuit board"),
    ("bom", "bill of materials"),
    ("eval", "evaluation board", "evb"),
    ("rev", "revision"),
)

_ASCII_WORD = re.compile(r"^[a-z0-9_.\-+]+$", re.IGNORECASE)


@dataclass(frozen=True)
class ExpandedQuery:
    original: str
    added_terms: tuple[str, ...]
    expanded: str
    matched_groups: tuple[str, ...]

    @property
    def has_expansion(self) -> bool:
        return bool(self.added_terms)


def _find_spans(lowered_query: str, term: str) -> list[tuple[int, int]]:
    needle = term.lower().strip()
    if not needle:
        return []
    if _ASCII_WORD.match(needle):
        pattern = rf"(?<![a-z0-9_]){re.escape(needle)}(?![a-z0-9_])"
        return [(m.start(), m.end()) for m in re.finditer(pattern, lowered_query)]
    spans: list[tuple[int, int]] = []
    pos = 0
    while True:
        idx = lowered_query.find(needle, pos)
        if idx < 0:
            break
        spans.append((idx, idx + len(needle)))
        pos = idx + len(needle)
    return spans


def _contains_term(lowered_query: str, term: str) -> bool:
    return bool(_find_spans(lowered_query, term))


def _coerce_groups(payload: Any) -> list[SynonymGroup]:
    if payload is None:
        return []
    raw_groups: list[Any]
    if isinstance(payload, dict):
        if "groups" in payload and isinstance(payload["groups"], list):
            raw_groups = payload["groups"]
        else:
            raw_groups = [[key, *(vals if isinstance(vals, list) else [vals])] for key, vals in payload.items()]
    elif isinstance(payload, list):
        raw_groups = payload
    else:
        raise ValueError("synonyms file must contain a list of term groups or a mapping")

    groups: list[SynonymGroup] = []
    for entry in raw_groups:
        if not isinstance(entry, (list, tuple)):
            raise ValueError(f"each synonym group must be a list of strings, got {type(entry).__name__}")
        cleaned = tuple(str(item).strip() for item in entry if str(item).strip())
        if len(cleaned) >= 2:
            groups.append(cleaned)
    return groups


def load_synonyms(path: Path) -> tuple[SynonymGroup, ...]:
    """Load extra synonym groups from a JSON, YAML, or TOML file."""
    if not path.is_file():
        raise ValueError(f"synonyms file not found: {path}")
    from .textutil import read_text_auto

    text = read_text_auto(path)
    suffix = path.suffix.lower()
    try:
        if suffix == ".json":
            payload = json.loads(text)
        elif suffix == ".toml":
            payload = tomllib.loads(text)
        else:
            payload = yaml.safe_load(text)
    except Exception as exc:
        raise ValueError(f"cannot parse synonyms file {path}: {exc}") from exc
    return tuple(_coerce_groups(payload))


def load_library_synonyms(config: LibraryConfig) -> tuple[SynonymGroup, ...]:
    """Load configured library synonyms file if set, preserving path resolution inside home."""
    spec = config.search.synonyms_file.strip()
    if not spec:
        return ()
    candidate = Path(spec)
    if not candidate.is_absolute():
        candidate = config.home / candidate
    return load_synonyms(candidate)


def _inside_covered(span: tuple[int, int], covered: list[tuple[int, int]]) -> bool:
    start, end = span
    return any(c_start <= start and end <= c_end for c_start, c_end in covered)


def expand_terms(
    query_text: str,
    *,
    extra_groups: tuple[SynonymGroup, ...] = (),
    base_groups: tuple[SynonymGroup, ...] = DEFAULT_SYNONYM_GROUPS,
    max_added: int = 10,
    normalize_formulas: bool = True,
) -> ExpandedQuery:
    """Return bounded domain aliases triggered by non-subsumed spans in ``query_text``.

    When ``normalize_formulas`` is true (default), also pulls bounded query-time
    equivalents (UK/US spellings, unit conversions, LaTeX/RF symbols, part-number
    variants, and CamelCase splits) from ``formula_normalizer``.
    """
    raw = (query_text or "").strip()
    if not raw or max_added <= 0:
        return ExpandedQuery(original=raw, added_terms=(), expanded=raw, matched_groups=())
    lowered = raw.lower()
    groups = (*extra_groups, *base_groups)
    added: list[str] = []
    seen_added: set[str] = set()
    matched_labels: list[str] = []
    covered_spans: list[tuple[int, int]] = []
    group_candidates: list[list[str]] = []

    for group in groups:
        matches: list[tuple[str, list[tuple[int, int]]]] = []
        for term in sorted(group, key=len, reverse=True):
            spans = _find_spans(lowered, term)
            if spans:
                matches.append((term, spans))
        if not matches:
            continue
        fresh_spans = [sp for _t, sps in matches for sp in sps if not _inside_covered(sp, covered_spans)]
        if not fresh_spans:
            continue
        covered_spans.extend(fresh_spans)
        matched_labels.append(matches[0][0])
        cands: list[str] = []
        for candidate in group:
            low = candidate.lower()
            if _contains_term(lowered, candidate) or low in seen_added:
                continue
            cands.append(candidate)
        if cands:
            group_candidates.append(cands)

    if normalize_formulas:
        from .formula_normalizer import normalize_query_text

        norm = normalize_query_text(raw)
        eq_cands: list[str] = []
        queued = {item.lower() for grp in group_candidates for item in grp}
        for eq in norm.get("equivalents", ()):
            low = eq.lower()
            if _contains_term(lowered, eq) or low in queued or low in seen_added:
                continue
            queued.add(low)
            eq_cands.append(eq)
        if eq_cands:
            matched_labels.append("formula_normalizer")
            group_candidates.append(eq_cands)

    # Fair round-robin fill across matched groups so early groups cannot starve later concepts.
    round_idx = 0
    while len(added) < max_added and group_candidates:
        progressed = False
        for cands in group_candidates:
            if round_idx >= len(cands):
                continue
            candidate = cands[round_idx]
            low = candidate.lower()
            if low in seen_added:
                continue
            seen_added.add(low)
            added.append(candidate)
            progressed = True
            if len(added) >= max_added:
                break
        if not progressed:
            break
        round_idx += 1

    expanded = f"{raw} {' '.join(added)}".strip() if added else raw
    return ExpandedQuery(
        original=raw,
        added_terms=tuple(added),
        expanded=expanded,
        matched_groups=tuple(matched_labels),
    )
