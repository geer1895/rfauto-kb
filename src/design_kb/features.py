"""Feature registry and runtime flag resolution for design-kb.

Built-in features are declared here as pure metadata (zero optional imports).
Third-party plugins may advertise additional features through the
``design_kb.plugins`` entry-point group.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

ENV_PREFIX = "DKB_FEATURE_"

_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off"})


@dataclass(frozen=True)
class FeatureSpec:
    """Metadata describing a built-in or plugin-provided capability flag."""

    feature_id: str
    category: str
    default_enabled: bool
    requires_extras: tuple[str, ...] = ()
    module_path: str = ""
    description_en: str = ""
    description_zh: str = ""


BUILTIN_FEATURES: tuple[FeatureSpec, ...] = (
    # ---- Default ON (19) ----
    FeatureSpec(
        feature_id="retrieval_xray",
        category="retrieval",
        default_enabled=True,
        requires_extras=(),
        module_path="design_kb.search",
        description_en="Explain per-candidate retrieval scores, fusion ranks, and filter drops.",
        description_zh="解释每条检索候选的得分拆解、融合排序与过滤原因。",
    ),
    FeatureSpec(
        feature_id="tree_index",
        category="retrieval",
        default_enabled=True,
        requires_extras=(),
        module_path="design_kb.tree_index",
        description_en="Build deterministic hierarchical summary trees over ingested files.",
        description_zh="为已入库文件构建确定性的层级摘要树索引。",
    ),
    FeatureSpec(
        feature_id="bitemporal_conflicts",
        category="memory",
        default_enabled=True,
        requires_extras=(),
        module_path="design_kb.bitemporal",
        description_en="Track event time vs. ingest time and surface conflicting design notes.",
        description_zh="区分事件时间与入库时间，检测相互冲突的设计笔记。",
    ),
    FeatureSpec(
        feature_id="failure_radar",
        category="rf_brain",
        default_enabled=True,
        requires_extras=(),
        module_path="design_kb.failure_radar",
        description_en="Cluster historical RF design failures and warn before similar runs.",
        description_zh="聚类历史射频设计失败案例并在相似仿真前发出预警。",
    ),
    FeatureSpec(
        feature_id="em_manifold",
        category="rf_brain",
        default_enabled=True,
        requires_extras=(),
        module_path="design_kb.em_manifold",
        description_en="Organize RF designs over dimensionless EM parameter neighborhoods.",
        description_zh="基于无量纲电磁参数邻域组织与检索射频设计。",
    ),
    FeatureSpec(
        feature_id="knowledge_gap",
        category="memory",
        default_enabled=True,
        requires_extras=(),
        module_path="design_kb.knowledge_gap",
        description_en="Highlight under-covered bands, substrates, templates, and missing evidence.",
        description_zh="识别频段、基板、模板与证据覆盖不足的知识盲区。",
    ),
    FeatureSpec(
        feature_id="design_lineage",
        category="memory",
        default_enabled=True,
        requires_extras=(),
        module_path="design_kb.lineage",
        description_en="Trace provenance across templates, runs, S-parameters, and derived notes.",
        description_zh="追踪模板、仿真运行、S 参数与衍生笔记间的血缘关系。",
    ),
    FeatureSpec(
        feature_id="auto_dossier",
        category="automation",
        default_enabled=True,
        requires_extras=(),
        module_path="design_kb.dossier",
        description_en="Assemble structured design dossiers from facets, waveforms, and notes.",
        description_zh="汇总指标分面、波形特征与笔记生成结构化设计档案。",
    ),
    FeatureSpec(
        feature_id="pack_signing",
        category="federation",
        default_enabled=True,
        requires_extras=(),
        module_path="design_kb.pack",
        description_en="Sign and verify exported knowledge packs with integrity digests.",
        description_zh="为导出的知识包提供完整性签名与校验。",
    ),
    FeatureSpec(
        feature_id="sketch_search",
        category="retrieval",
        default_enabled=True,
        requires_extras=(),
        module_path="design_kb.waveforms",
        description_en="Search S-parameter curves using user-sketched target masks.",
        description_zh="支持基于目标掩膜草图检索相似的 S 参数曲线。",
    ),
    FeatureSpec(
        feature_id="formula_normalizer",
        category="retrieval",
        default_enabled=True,
        requires_extras=(),
        module_path="design_kb.formula_normalizer",
        description_en="Normalize RF formulas, units, and symbolic terms before lexical indexing.",
        description_zh="在词法索引前归一化射频公式、单位与符号表达。",
    ),
    FeatureSpec(
        feature_id="robustness_atlas",
        category="rf_brain",
        default_enabled=True,
        requires_extras=(),
        module_path="design_kb.robustness",
        description_en="Estimate empirical neighborhood robustness of recorded RF design points.",
        description_zh="评估已记录射频设计点在参数邻域内的经验鲁棒性。",
    ),
    FeatureSpec(
        feature_id="sparam_hygiene",
        category="rf_brain",
        default_enabled=True,
        requires_extras=(),
        module_path="design_kb.sparam_hygiene",
        description_en="Audit S-parameter assets for passivity, reciprocity, and sweep hygiene.",
        description_zh="检查 S 参数资产的无源性、互易性与扫频数据卫生。",
    ),
    FeatureSpec(
        feature_id="mcp_token_budget",
        category="automation",
        default_enabled=True,
        requires_extras=(),
        module_path="design_kb.mcp_budget",
        description_en="Compact oversized MCP tool payloads to stay within caller token budgets.",
        description_zh="按调用方令牌预算自动压缩过大的 MCP 工具响应。",
    ),
    FeatureSpec(
        feature_id="sibling_drilldown",
        category="retrieval",
        default_enabled=True,
        requires_extras=(),
        module_path="design_kb.search",
        description_en="Drill down from matched summary assets to high-value sibling evidence.",
        description_zh="从命中的摘要资产向下钻取同源高价值兄弟证据。",
    ),
    FeatureSpec(
        feature_id="solver_convergence",
        category="rf_brain",
        default_enabled=True,
        requires_extras=(),
        module_path="design_kb.solver_convergence",
        description_en="Parse HFSS adaptive pass and openEMS FDTD energy-decay convergence telemetry.",
        description_zh="解析 HFSS 自适应网格迭代与 openEMS FDTD 能量衰减收敛遥测。",
    ),
    FeatureSpec(
        feature_id="datasheet_compare",
        category="rf_brain",
        default_enabled=True,
        requires_extras=(),
        module_path="design_kb.datasheet_compare",
        description_en="Compare indexed RF component datasheet specifications side by side.",
        description_zh="横向对比已入库射频器件数据手册的关键规格参数。",
    ),
    FeatureSpec(
        feature_id="orchestrator_manifest",
        category="automation",
        default_enabled=True,
        requires_extras=(),
        module_path="design_kb.orchestrator",
        description_en="Expose capability manifest, progressive MCP tool discovery, and design briefs.",
        description_zh="暴露能力清单、渐进式 MCP 工具发现与仿真前设计简报。",
    ),
    FeatureSpec(
        feature_id="trajectory_export",
        category="automation",
        default_enabled=True,
        requires_extras=(),
        module_path="design_kb.trajectory_export",
        description_en="Export sanitized, NDA-filtered SFT/DPO verified RF design trajectories to JSONL.",
        description_zh="导出经过脱敏与 NDA 过滤的 SFT/DPO 已验真射频设计轨迹 JSONL。",
    ),
    # ---- Default OFF (12) ----
    FeatureSpec(
        feature_id="late_chunking",
        category="retrieval",
        default_enabled=False,
        requires_extras=(),
        module_path="design_kb.late_chunking",
        description_en="Context-preserving late chunking before per-segment pooling.",
        description_zh="在分段池化前执行保留上下文语义的延迟分块。",
    ),
    FeatureSpec(
        feature_id="bge_m3_multi_head",
        category="retrieval",
        default_enabled=False,
        requires_extras=("vectors",),
        module_path="design_kb.multi_head",
        description_en="Multi-head dense + sparse lexical retrieval via local ONNX BGE-M3.",
        description_zh="基于本地 ONNX BGE-M3 的稠密与稀疏多头混合检索。",
    ),
    FeatureSpec(
        feature_id="visual_page_index",
        category="multimodal",
        default_enabled=False,
        requires_extras=("ocr", "pillow"),
        module_path="design_kb.visual_index",
        description_en="Store multi-patch visual embeddings for PDF and report pages.",
        description_zh="为 PDF 与报告页面建立多块视觉向量索引。",
    ),
    FeatureSpec(
        feature_id="mineru_marker_parser",
        category="parsing",
        default_enabled=False,
        requires_extras=("mineru|marker",),
        module_path="design_kb.connectors.mineru_marker",
        description_en="Parse complex scientific PDFs with local MinerU or Marker CLI.",
        description_zh="调用本地 MinerU 或 Marker 命令行解析复杂科技 PDF。",
    ),
    FeatureSpec(
        feature_id="plot_digitizer",
        category="multimodal",
        default_enabled=False,
        requires_extras=("pillow",),
        module_path="design_kb.plot_digitizer",
        description_en="Digitize S-parameter and response curves from raster plot images.",
        description_zh="从位图曲线图片中数字化提取 S 参数等响应曲线。",
    ),
    FeatureSpec(
        feature_id="bench_photo_diag",
        category="multimodal",
        default_enabled=False,
        requires_extras=("pillow",),
        module_path="design_kb.bench_diag",
        description_en="Assist inspection of bench/PCB measurement photos against notes.",
        description_zh="辅助结合设计笔记诊断实测台架与 PCB 照片。",
    ),
    FeatureSpec(
        feature_id="file_watcher",
        category="automation",
        default_enabled=False,
        requires_extras=("watchdog",),
        module_path="design_kb.watcher",
        description_en="Watch configured roots with watchdog for incremental re-ingestion.",
        description_zh="使用 watchdog 监听设计根目录以触发增量入库。",
    ),
    FeatureSpec(
        feature_id="raptor_llm_tree",
        category="memory",
        default_enabled=False,
        requires_extras=(),
        module_path="design_kb.tree_index",
        description_en="Enable optional LLM-synthesized abstractive RAPTOR tree summaries.",
        description_zh="启用可选的大模型抽象式 RAPTOR 层级摘要生成。",
    ),
    FeatureSpec(
        feature_id="multi_lib_federation",
        category="federation",
        default_enabled=False,
        requires_extras=(),
        module_path="design_kb.federation",
        description_en="Federate read-only queries across attached local design-kb libraries.",
        description_zh="跨多个已挂载的本地 design-kb 库执行只读联邦查询。",
    ),
    FeatureSpec(
        feature_id="duckdb_analytics",
        category="performance",
        default_enabled=False,
        requires_extras=("duckdb",),
        module_path="design_kb.duckdb_bridge",
        description_en="Accelerate large analytical aggregations over library tables with DuckDB.",
        description_zh="使用 DuckDB 加速库内大规模分析聚合查询。",
    ),
    FeatureSpec(
        feature_id="muvera_fde",
        category="retrieval",
        default_enabled=False,
        requires_extras=(),
        module_path="design_kb.muvera",
        description_en="Compress multi-vector embeddings into fixed-dimensional encodings (MUVERA FDE).",
        description_zh="将多向量嵌入压缩为定长编码以加速近似检索（MUVERA FDE）。",
    ),
    FeatureSpec(
        feature_id="rational_fingerprint",
        category="rf_brain",
        default_enabled=False,
        requires_extras=(),
        module_path="design_kb.rational_fingerprint",
        description_en="Extract rational pole-residue fingerprints from recorded S-parameter sweeps.",
        description_zh="从已记录的 S 参数扫频数据中提取有理拟合极点留数指纹。",
    ),
)

FEATURE_BY_ID: dict[str, FeatureSpec] = {spec.feature_id: spec for spec in BUILTIN_FEATURES}

_EXTRA_MODULES: dict[str, tuple[str, ...]] = {
    "vectors": ("onnxruntime", "tokenizers", "numpy"),
    "ocr": ("pypdfium2",),
    "docs": ("pypdf",),
    "data": ("numpy", "h5py", "pyarrow", "scipy"),
    "mcp": ("mcp",),
    "docling": ("docling",),
    "gds": ("gdstk",),
    "pillow": ("PIL",),
    "pil": ("PIL",),
    "watchdog": ("watchdog",),
    "duckdb": ("duckdb",),
}

_EXTRA_ANY_MODULES: dict[str, tuple[str, ...]] = {
    "ann": ("usearch", "sqlite_vec"),
    "ansys": ("ansys.aedt.core", "pyaedt"),
}

_EXTRA_BINARIES: dict[str, tuple[str, ...]] = {
    "mineru": ("mineru", "magic-pdf"),
    "marker": ("marker_single",),
}


def env_var_name(feature_id: str) -> str:
    """Return the environment variable name overriding ``feature_id``."""
    return f"{ENV_PREFIX}{feature_id.upper().replace('-', '_')}"


def _parse_bool_env(name: str, raw: str) -> bool | None:
    cleaned = raw.strip().lower()
    if not cleaned:
        return None
    if cleaned in _TRUE_VALUES:
        return True
    if cleaned in _FALSE_VALUES:
        return False
    raise ValueError(
        f"invalid boolean value {raw!r} for {name} (expected 1/true/yes/on or 0/false/no/off)"
    )


def _has_module(module_name: str) -> bool:
    try:
        return importlib.util.find_spec(module_name) is not None
    except (ImportError, ModuleNotFoundError, ValueError):
        return False


def _extra_available(name: str) -> bool:
    """Check whether an optional extra, library, or CLI binary is available without importing it."""
    key = name.strip()
    if not key:
        return True
    if "|" in key:
        return any(_extra_available(part) for part in key.split("|") if part.strip())
    low = key.lower()
    if low in _EXTRA_BINARIES:
        return any(shutil.which(binary) is not None for binary in _EXTRA_BINARIES[low])
    if low in _EXTRA_MODULES:
        return all(_has_module(mod) for mod in _EXTRA_MODULES[low])
    if low in _EXTRA_ANY_MODULES:
        return any(_has_module(mod) for mod in _EXTRA_ANY_MODULES[low])
    return _has_module(key)


def _plugin_specs() -> list[FeatureSpec]:
    from .plugins.registry import discover_plugin_features

    seen = set(FEATURE_BY_ID)
    collected: list[FeatureSpec] = []
    for spec in discover_plugin_features():
        if isinstance(spec, FeatureSpec) and spec.feature_id and spec.feature_id not in seen:
            seen.add(spec.feature_id)
            collected.append(spec)
    return collected


def _all_specs() -> tuple[list[FeatureSpec], set[str]]:
    plugins = sorted(_plugin_specs(), key=lambda item: item.feature_id)
    plugin_ids = {item.feature_id for item in plugins}
    return [*BUILTIN_FEATURES, *plugins], plugin_ids


def known_feature_ids() -> set[str]:
    """Return all built-in and currently discovered plugin feature IDs."""
    specs, _ = _all_specs()
    return {spec.feature_id for spec in specs}


def _extract_overrides(config: Any) -> dict[str, bool]:
    if config is None:
        return {}
    raw = config.get("features") if isinstance(config, Mapping) and "features" in config else None
    if raw is None and isinstance(config, Mapping):
        raw = config
    elif raw is None:
        raw = getattr(config, "features", None)
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, bool] = {}
    for key, val in raw.items():
        if not isinstance(val, bool):
            raise ValueError(f"feature override {key!r} must be a boolean, got {type(val).__name__}")
        out[str(key)] = val
    return out


def resolve_features(
    overrides: Mapping[str, bool] | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> dict[str, bool]:
    """Resolve effective boolean state for all built-in and plugin features.

    Precedence (lowest to highest): ``default_enabled`` < ``overrides`` < ``DKB_FEATURE_<ID>``.
    """
    specs, _ = _all_specs()
    resolved = {spec.feature_id: spec.default_enabled for spec in specs}
    if overrides:
        for key, val in overrides.items():
            if not isinstance(val, bool):
                raise ValueError(f"feature override {key!r} must be a boolean, got {type(val).__name__}")
            resolved[str(key)] = val
    env_map = os.environ if env is None else env
    for feature_id in list(resolved):
        var = env_var_name(feature_id)
        if var in env_map:
            parsed = _parse_bool_env(var, env_map[var])
            if parsed is not None:
                resolved[feature_id] = parsed
    return resolved


def is_feature_enabled(
    feature_id: str,
    config: Any = None,
    *,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Return whether ``feature_id`` is enabled under defaults, ``config``, and ``env``."""
    overrides = _extract_overrides(config)
    resolved = resolve_features(overrides, env=env)
    if feature_id in resolved:
        return resolved[feature_id]
    env_map = os.environ if env is None else env
    var = env_var_name(feature_id)
    if var in env_map:
        parsed = _parse_bool_env(var, env_map[var])
        if parsed is not None:
            return parsed
    return False


def list_features(
    config: Any = None,
    *,
    env: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Return detailed metadata and effective state for all built-in and plugin features."""
    specs, plugin_ids = _all_specs()
    overrides = _extract_overrides(config)
    resolved = resolve_features(overrides, env=env)
    env_map = os.environ if env is None else env

    items: list[dict[str, Any]] = []
    for spec in specs:
        fid = spec.feature_id
        source = "default"
        if fid in overrides:
            source = "config"
        var = env_var_name(fid)
        if var in env_map and _parse_bool_env(var, env_map[var]) is not None:
            source = "env"
        missing_extras = [extra for extra in spec.requires_extras if not _extra_available(extra)]
        items.append({
            "feature_id": fid,
            "category": spec.category,
            "enabled": resolved.get(fid, spec.default_enabled),
            "default_enabled": spec.default_enabled,
            "source": source,
            "available": not missing_extras,
            "missing_extras": missing_extras,
            "module_path": spec.module_path,
            "description_en": spec.description_en,
            "description_zh": spec.description_zh,
            "third_party": fid in plugin_ids,
        })
    return items
