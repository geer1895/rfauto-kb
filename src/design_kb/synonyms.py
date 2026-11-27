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

# General RF, microwave, EM solver, and engineering knowledge-base terminology.
DEFAULT_SYNONYM_GROUPS: tuple[SynonymGroup, ...] = (
    ("介电常数", "相对介电常数", "permittivity", "dielectric constant", "eps_r", "dk", "nrw"),
    ("损耗角正切", "介电损耗", "loss tangent", "tan_delta", "tand"),
    ("特征阻抗", "特性阻抗", "characteristic impedance", "impedance", "z0"),
    ("反射系数", "回波损耗", "return loss", "reflection coefficient", "s11"),
    ("插入损耗", "插损", "insertion loss", "s21"),
    ("隔离度", "isolation", "s32", "s41"),
    ("驻波比", "电压驻波比", "vswr", "swr"),
    ("谐振频率", "共振频率", "共振点", "resonant frequency", "resonance", "f0"),
    ("频率偏高", "谐振偏高", "往高频移动", "偏高", "higher than expected", "shifted high"),
    ("频率偏低", "谐振偏低", "往低频移动", "偏低", "lower than expected", "shifted low"),
    ("馈电", "馈电位置", "feed", "feed offset"),
    ("功分器", "功率分配器", "power divider", "wilkinson", "wilkinson_power_divider"),
    ("分支线耦合器", "分支线", "branchline", "branch-line", "coupler", "branchline_coupler"),
    ("两节分支线", "两节耦合器", "two-section branchline", "branchline_2sect"),
    ("贴片天线", "微带天线", "patch antenna", "patch", "patch_antenna"),
    ("微带线", "传输线", "microstrip", "transmission line", "mline"),
    ("共面波导", "coplanar waveguide", "cpw"),
    ("名义参数", "标称参数", "nominal", "baseline parameters"),
    ("线宽", "宽度", "width", "widths"),
    ("串联支臂", "串联臂", "series arm", "series_w_mm"),
    ("并联支臂", "并联臂", "分支臂", "shunt arm", "shunt_w_mm"),
    ("臂长", "支臂长度", "arm length", "arm_len_mm"),
    ("基板", "介质板", "substrate"),
    ("无源性", "passivity", "EnforcePassivity"),
    ("误差容限", "容限", "error tolerance", "tolerance", "PassivityErrorTolerance"),
    ("插值扫频", "interpolating sweep", "interpolating"),
    ("S参数", "散射参数", "反射传输", "s-parameter", "s-parameters", "s11", "s21"),
    ("反推", "提取", "extract", "extraction", "nrw_extract"),
    ("只读", "零写入", "写保护", "反向修改", "修改或污染", "read-only", "write guard"),
    ("伴生知识库", "先验引擎", "design-kb", "prior engine", "rfauto"),
    ("并发", "并发数", "并发请求", "不限并发", "concurrency", "concurrent"),
    ("向量嵌入", "嵌入服务", "本地嵌入", "embedding", "ollama"),
    ("能力卡", "capability card", "nominal"),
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


def _contains_term(lowered_query: str, term: str) -> bool:
    needle = term.lower().strip()
    if not needle:
        return False
    if _ASCII_WORD.match(needle):
        pattern = rf"(?<![a-z0-9_]){re.escape(needle)}(?![a-z0-9_])"
        return re.search(pattern, lowered_query) is not None
    return needle in lowered_query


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
    text = path.read_text(encoding="utf-8")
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


def expand_terms(
    query_text: str,
    *,
    extra_groups: tuple[SynonymGroup, ...] = (),
    base_groups: tuple[SynonymGroup, ...] = DEFAULT_SYNONYM_GROUPS,
    max_added: int = 16,
) -> ExpandedQuery:
    """Return bounded domain aliases triggered by terms inside ``query_text``."""
    raw = (query_text or "").strip()
    if not raw or max_added <= 0:
        return ExpandedQuery(original=raw, added_terms=(), expanded=raw, matched_groups=())
    lowered = raw.lower()
    groups = (*base_groups, *extra_groups)
    added: list[str] = []
    seen_added = set()
    matched_labels: list[str] = []
    for group in groups:
        hits = [term for term in group if _contains_term(lowered, term)]
        if not hits:
            continue
        matched_labels.append(hits[0])
        for candidate in group:
            low = candidate.lower()
            if _contains_term(lowered, candidate) or low in seen_added:
                continue
            seen_added.add(low)
            added.append(candidate)
            if len(added) >= max_added:
                break
        if len(added) >= max_added:
            break
    expanded = f"{raw} {' '.join(added)}".strip() if added else raw
    return ExpandedQuery(
        original=raw,
        added_terms=tuple(added),
        expanded=expanded,
        matched_groups=tuple(matched_labels),
    )
