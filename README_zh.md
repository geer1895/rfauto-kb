<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/rfauto-ecosystem-zh-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="assets/rfauto-ecosystem-zh-light.svg" />
    <img alt="RFAuto 射频自动化开源生态架构图" src="assets/rfauto-ecosystem-zh-light.svg" width="100%" />
  </picture>
</p>

<h1 align="center">rfauto-kb (<code>design-kb</code>)</h1>

<p align="center">
  <img alt="License: Apache-2.0" src="https://img.shields.io/badge/License-Apache--2.0-0D9488?style=flat-square" />
  <img alt="Python 3.11+" src="https://img.shields.io/badge/Python-3.11%2B-334155?style=flat-square" />
  <img alt="RFAuto Ecosystem" src="https://img.shields.io/badge/RFAuto-Memory%20Plane-0D9488?style=flat-square" />
  <img alt="100% Standalone" src="https://img.shields.io/badge/100%25-Standalone-0D9488?style=flat-square" />
</p>

<p align="center"><a href="README.md">English</a> | 简体中文</p>

## 30 秒看懂：它是干什么的？

可以把 **`rfauto-kb`** 理解成**放在本机的历史射频设计资料库**：把过往工程记录、S 参数扫频、数据手册与设计笔记整理成可检索的结构资产、典型案例卡（Worked-Case Card）与热启动先验，默认纯离线运行，守护工程保密底线。

> **无需安装全家桶。** 本仓库属于 **RFAuto** 开源生态，**100% 独立可用**：零 `import rfauto` 运行时耦合。仓库名 `rfauto-kb` · Python 包名 `design-kb` · 导入名 `design_kb` · 命令行 `dkb`。

### 本仓库在 RFAuto 家族中的位置

| 仓库 / 包名 | 架构分层 | 一句话说清做什么 | 能否独立安装 |
| :--- | :--- | :--- | :--- |
| `rfauto` | 编排与智能体层 | 统筹 AI Agent、优化闭环与仿真器调度 | 可选宿主 |
| **`rfauto-kb`**（`design-kb`） | **记忆与先验层** | **👉 本仓库** — 本地离线沉淀历史电路资产与热启动先验 | **可以（`MCP / JSON`）** |
| `rfauto-contract`（`rf-contract`） | 法典与验收层 | 算物理极限、做 `.sNp` 体检、验 YAML 契约 | 可以（零求解器、零大模型） |
| `rfauto-helm` | 物理算力层 | 开源频域麦克斯韦/亥姆霍兹电磁加速引擎 | 可以（零大模型） |

### 我该安装哪一个？
- 想管 **本地离线历史工程资产、典型案例卡与设计先验** → 安装 `rfauto-kb` *（本仓库）*。
- 想搭 **端到端自动设计与仿真编排闭环** → 安装 `rfauto`。
- 想做 **S 参数体检、CI 门禁与物理极限预审** → 安装 `rfauto-contract`。
- 想用 **开源高速频域电磁扫频引擎** → 安装 `rfauto-helm`。

> **用 AI Coding Agent 操作本仓库？** 请先让 Agent 阅读仓库根目录的 [AGENTS.md](AGENTS.md) 与 [skills/rfauto-kb/SKILL.md](skills/rfauto-kb/SKILL.md) 以获取命令表、退出码和安全红线。

---

## 安装：独立安装与家族共装（仅 GitHub，永不发 PyPI）

按项目决定，`design-kb` **仅通过 GitHub 分发**（源码检出或 GitHub Release 预编译 wheel/sdist，永久不向 PyPI 上传）。

- **独立安装**（零 `rfauto`、零 `rfauto-contract`、零 `rfauto-helm` 依赖）：

```bash
git clone https://github.com/geer1895/rfauto-kb.git
cd rfauto-kb
pip install -e "."                     # 核心：目录、FTS5、结构化分面、先验、波形指纹、中性交换 v1.0
pip install -e ".[mcp]"                # + MCP 服务器（compact 7 工具与 full 54 工具模式）
pip install -e ".[analytics]"          # + 可选 DuckDB 引擎，用于大规模分析聚合
pip install -e ".[docs,ocr]"           # + PDF/Office/HTML/EPUB 与本地 OCR
pip install -e ".[all]"                # 全部宽松许可证可选依赖（不含 AEDT 许可）
```

- **家族共装**（通过中性 `.rfpack.zip` / JSON v1.0 契约或可选 entry point 协同；兄弟仓同样仅从 GitHub Release 或源码检出安装）。

要求 Python 3.11+，运行时不下载任何模型权重。

## 快速上手

```bash
dkb doctor
dkb demo
dkb --home dkb-demo-library search "isolation resistor"
dkb --home dkb-demo-library case wilkinson_power_divider --json
dkb --home dkb-demo-library accelerate wilkinson_power_divider --json
dkb --home dkb-demo-library wave-search --f-min 2.3 --f-max 2.5 --s11-max -15 --json
dkb --home dkb-demo-library serve --port 8780
```

> 请始终把 `--home <library_dir>` 放在子命令**之前**。

## 0.8.0 主要更新

- **家族中性便携交换 v1.0 与 `rfauto-helm` 连接器（41 个内置连接器）**：新增 `connectors/rfauto_helm.py`（识别 `run.json`、`exact_adjoint_helm` `gradients.json` 与 `.rfpack.zip`，严格防路径穿越并校验 SHA-256）、`family_exchange.py`（`solver_hints.json`、`spec_targets.json`、`.rfpack.zip` 检查/导入/导出、`diagnose_symptom`、`hygiene_audit`）、只读 `query_root_cause_notes`（`?mode=ro`）、`POST /api/rfpack/inspect`、`examples/public_arena_60s.py`、GitHub Release 发布工作流（零 PyPI）、6 条新 CLI 命令与 5 个新 MCP 工具（**full 54 / compact 7**）。

## 0.7.1 主要更新

- **RFAuto 家族联调契约对齐**：新增导出 `rfauto.priors:rfauto-kb` 预实例化单例（`RfAutoKbPrior`，严格只读 `?mode=ro` 复用 `prior_export.build_prior_spec`）；修复 `RfAutoKbGate` 冷启动默认不误杀无先验新拓扑（仅 `require_kb_prior=True` 时严格要求历史先验）；`RfAutoKbHook`/`RfAutoKbGate` 兼容 `model_type` 键；`contract_bridge` 优先提取 `CheckResult.rule_id`；`rfauto_common` 保留 F-020 衬底/边界键并在 `fidelity_tier` 中识别 `helm`。

## 0.7.0 亮点回顾

- **可选 DuckDB `[analytics]` 与向量化电磁流形**：新增可选 `pip install -e ".[analytics]"`（`duckdb_bridge.py`），支持阈值自动路由、离线安全 `LOAD sqlite`、`duckdb_knowledge_gap_agg`、只读外部 CSV/Parquet 联合查询与 `benchmark_duckdb_vs_sqlite`；全面向量化 `em_manifold.py`（元组读取、`O(M)` 兄弟模板回填、JSON1 SQL 提取、top-K `shape_invariants` 与惰性 NumPy 距离矩阵）。
- **跨语言、中文别名、MUVERA FDE 与精确稀疏检索**：加入跨语言锚点融合、精简中文别名 BM25、有界 `sibling_drilldown`、`LONG_EN` Stage-1 高 IDF FTS 加速、`muvera.py`（近似 ColBERT MaxSim 的 MUVERA FDE 非对称 sum-vs-mean 编码），以及带精确 MaxScore/WAND 提前终止的 `SparseInvertedIndex`。
- **S 参数因果/混模遥测、求解器收敛与器件对比**：`sparam_hygiene.py` 新增 IFFT/Kramers-Kronig 因果遥测与四端口混模变换（`--port-map 12_34|13_24`，显式 `is_health_verdict=False`）；新增 HFSS 自适应网格与 openEMS 能量衰减收敛遥测（`dkb convergence`）、引文锁定且零编造的器件/板材横向对比矩阵（`dkb compare-parts`），以及可选有理极点/`Q`/有限传输零点指纹（`rational_fingerprint.py`）。
- **主控编排就绪、新 CLI 与 MCP 49/7 工具面**：新增 `dkb manifest`、`dkb bench`、`dkb convergence`、`dkb compare-parts`、`dkb design-brief` 与 `dkb sparam-hygiene --port-map`；MCP `full` 模式由 **44 → 49 工具**（`compact` 保持 **7 工具**），新增 `dkb_manifest`、`dkb_discover_tools`、`dkb_design_brief`、`dkb_convergence` 与 `dkb_compare_parts`。
- **Loop Bench v6.2 与 30 项特性开关**：新增因果与混模遥测条、30 项特性矩阵（**18 默认开启 / 12 默认关闭**）、Models Doctor 中的 DuckDB 状态、器件对比视图、求解器收敛卡片与编排清单浏览器。

## 模块化插件与功能开关（30 项：18 默认开启，12 默认关闭）

全部 30 项内置特性在 `design_kb.features` 中以纯元数据注册（零隐式可选依赖导入）。第三方扩展可通过 `design_kb.plugins` entry point 组挂载自定义特性。

| Feature ID | 类别 | 默认状态 | 可选依赖 / CLI | 一句话用途 |
| :--- | :--- | :--- | :--- | :--- |
| `retrieval_xray` | retrieval | **开启** | — | 解释每条检索候选的得分拆解、融合排序与过滤原因。 |
| `tree_index` | retrieval | **开启** | — | 为已入库文件构建确定性的层级摘要树索引。 |
| `bitemporal_conflicts` | memory | **开启** | — | 区分事件时间与入库时间，检测相互冲突的设计笔记。 |
| `failure_radar` | rf_brain | **开启** | — | 聚类历史射频设计失败案例并在相似仿真前发出预警。 |
| `em_manifold` | rf_brain | **开启** | — | 基于无量纲电磁参数邻域组织与检索射频设计。 |
| `knowledge_gap` | memory | **开启** | — | 识别频段、基板、模板与证据覆盖不足的知识盲区。 |
| `design_lineage` | memory | **开启** | — | 追踪模板、仿真运行、S 参数与衍生笔记间的血缘关系。 |
| `auto_dossier` | automation | **开启** | — | 汇总分面、波形与笔记生成带引文证书的结构化档案。 |
| `pack_signing` | federation | **开启** | — | 为导出的 `.dkbpack` v2 知识包提供完整性签名与校验。 |
| `sketch_search` | retrieval | **开启** | — | 支持基于目标掩膜草图检索相似的 S 参数曲线。 |
| `formula_normalizer` | retrieval | **开启** | — | 在词法索引前归一化射频公式、单位与符号表达。 |
| `robustness_atlas` | rf_brain | **开启** | — | 评估已记录射频设计点在参数邻域内的经验鲁棒性。 |
| `sparam_hygiene` | rf_brain | **开启** | — | 检查 S 参数资产的无源性、互易性与扫频数据卫生。 |
| `mcp_token_budget` | automation | **开启** | — | 按调用方令牌预算自动压缩过大的 MCP 工具响应。 |
| `sibling_drilldown` | retrieval | **开启** | — | 从命中的摘要资产向下钻取同源高价值兄弟证据。 |
| `solver_convergence` | rf_brain | **开启** | — | 解析 HFSS 自适应网格迭代与 openEMS FDTD 能量衰减收敛遥测。 |
| `datasheet_compare` | rf_brain | **开启** | — | 横向对比已入库射频器件数据手册的关键规格参数。 |
| `orchestrator_manifest` | automation | **开启** | — | 暴露能力清单、渐进式 MCP 工具发现与仿真前设计简报。 |
| `late_chunking` | retrieval | 关闭 | — | 在分段池化前执行保留上下文语义的延迟分块。 |
| `bge_m3_multi_head` | retrieval | 关闭 | `vectors` | 基于本地 ONNX BGE-M3 的稠密与稀疏多头混合检索。 |
| `visual_page_index` | multimodal | 关闭 | `ocr`, `pillow` | 为 PDF 与报告页面建立多块视觉向量索引。 |
| `mineru_marker_parser` | parsing | 关闭 | `mineru\|marker` | 调用本地 MinerU 或 Marker 命令行解析复杂科技 PDF。 |
| `plot_digitizer` | multimodal | 关闭 | `pillow` | 从位图曲线图片中数字化提取 S 参数等响应曲线。 |
| `bench_photo_diag` | multimodal | 关闭 | `pillow` | 辅助结合设计笔记诊断实测台架与 PCB 照片。 |
| `file_watcher` | automation | 关闭 | `watchdog` | 使用 watchdog 监听设计根目录以触发增量入库。 |
| `raptor_llm_tree` | memory | 关闭 | — | 启用可选的大模型抽象式 RAPTOR 层级摘要生成。 |
| `multi_lib_federation` | federation | 关闭 | — | 跨多个已挂载的本地 design-kb 库执行只读联邦查询。 |
| `duckdb_analytics` | performance | 关闭 | `duckdb` | 使用 DuckDB 加速库内大规模分析聚合查询。 |
| `muvera_fde` | retrieval | 关闭 | — | 将多向量嵌入压缩为定长编码以加速近似检索（MUVERA FDE）。 |
| `rational_fingerprint` | rf_brain | 关闭 | — | 从已记录的 S 参数扫频数据中提取有理拟合极点留数指纹。 |

命令行管理示例：

```bash
dkb --home <lib> features list
dkb --home <lib> features enable multi_lib_federation
dkb --home <lib> features disable raptor_llm_tree
```

也可在 `dkb.toml` 中持久化配置：

```toml
[features]
multi_lib_federation = true
duckdb_analytics = true
auto_dossier = false
```

临时覆盖可使用环境变量 `DKB_FEATURE_<ID>=1` 或 `0`（例如 `DKB_FEATURE_MULTI_LIB_FEDERATION=1`）。优先级从低到高为：默认值 < `dkb.toml [features]` < `DKB_FEATURE_<ID>`。

## 0.6.0 主要更新

- **英文与中英双语 RF 检索增强（`formula_normalizer`、75 组同义词）**：词法索引前归一化射频公式、单位与英美拼写变体；新增零 NDA 的 42 问英文 RF 评测集（`examples/eval_english_rf.yaml`）与两阶段高 IDF FTS5 加速检索（`fts_stage`：`stage1_high_idf` / `stage2_full` / `full`）。
- **40 连接器黄金端到端矩阵与深度分级**：加固 ADS、CAD、PCB、IPC-2581、仪表、Touchstone 与 VNA CSV 方言解析器，修复 ReDoS 正则隐患，并通过 40/40 黄金样例 + 模糊测试矩阵（解析深度分级见 [docs/connectors.md](docs/connectors.md)）。
- **RF 物理外脑 v2、鲁棒性图谱与 S 参数遥测**：升级 `failure_radar` v2 与 `em_manifold` v2；新增经验邻域鲁棒性平坦度排行（`dkb robustness`，`plateau` / `moderate` / `cliff`）及纯事实 S 参数一致性遥测（`dkb sparam-hygiene`，`||S||₂`、互易偏差、频率单调性与单位提示，显式标注 `is_health_verdict=False`）。
- **多库联邦、DuckDB 可选加速、令牌预算与兼容诊断**：支持严格 NDA 隔离的只读多库联邦检索（`multi_lib_federation`）、可选 `duckdb_analytics` 聚合加速、默认开启的 `mcp_token_budget` 响应压缩、**`dkb compat`**、**`dkb models doctor`** 以及 ONNX 执行后端（EP）配置与 P-114 空间守卫。
- **Loop Bench v6.1 与 MCP 44/7 工具面**：工作台 `v6.1`，含 Pareto 鲁棒性平坦度徽章、曲线页 S 参数遥测条、检索页主库/挂载库来源标签、Retrieval X-Ray 的 FTS Turbo 阶段标签与 Models Doctor 自检卡片；MCP `full` 模式为 **44 工具**（`compact` 保持 **7 工具**）。

## 0.5.0 主要更新

- **模块化插件与功能开关架构（`dkb features`）**：首版 18 项内置特性注册表（10 默认开启 / 8 默认关闭）与 `design_kb.plugins` 扩展点。
- **Loop Bench v6.0 RF Lab 驾驶舱（`dkb serve`）**：检索 X-Ray 分数条、拖拽式 Sketch-to-Design S11 画布、失败原型雷达、知识盲区热图、设计血缘时间机与 What-If、证据锁定自动档案与双时态冲突列表。
- **MCP 41 工具完整面与签名 `.dkbpack` v2**：扩展 `full` 模式至 41 工具（`compact` 7 工具），并引入完整性签名 `.dkbpack` v2、可选 `dkb watch`、MinerU/Marker CLI 桥接、视觉页索引、位图曲线数字化与台架照片诊断。

## 0.4.0 主要更新

- **Schema v10 与大规模高速引擎**：新增 `hyperedges` 超边表与 `dimensionless_json` 分面列；`int8-mmap` 与 SQLite `binary-int8` 向量索引后端；常驻 `dkb daemon` 避免冷启动；多进程并行扫描入库与 Turbo FTS5 索引加速。
- **40 个零许可内置连接器**：新增纯标准库 **`AntennaPatternConnector`**（`.ffd`、`.ffe`、`.msi`、`.pln`、`.pat` 远场方向图，提取峰值增益、HPBW-E/H、F/B、SLL、XPD 及 E/H 切面），并覆盖 IBIS、仪表迹线、IPC-2581 与 CST 静态元数据解析。
- **无量纲跨频段不变量（`dkb dimensionless` / `dkb_dimensionless_search`）**：基于一阶 `L/lambda_g` 与 `W/h` 跨频段/基板投影初始尺寸区间，附显式求解器复核告警与 `asset_id` 出处（`derived=True`、`not_a_solver_result=True`）。
- **多保真系统偏差（`dkb fidelity-bias`）与 RF 超图反事实分析（`dkb hypergraph`）**：统计 `openems` / `hfss` / `ads` / `cst` / `meas` 中位偏移、置信度等级与预补偿提示；支持按基板/频段/求解器队列对比指标增量、失败簇变化与新增触发规则。
- **`.dkbpack` 便携包、MCP 31 工具完整面与 Loop Bench v5.0 驾驶舱（`dkb serve`）**：支持 NDA 强过滤离线分享包、31 工具 `full` MCP 模式（`compact` 保持 7 工具）、交互式 SVG **远场极坐标方向图**、跨频段与超图分析面板及实时 `/api/perf-stats` 遥测条。

## 0.3.0 主要更新

- **Schema v9 增量底座**：持久化 `outcome_receipts`（全量重建图谱不丢失）、`waveform_features`、内容寻址 SQLite `inference_cache`（查询向量与重排打分缓存），以及 `design_notes` 时序生命周期字段（`confidence_state`：`active` / `validated` / `contested` / `superseded`）。
- **物理感知 RF 波形特征引擎 2.0（`dkb wave-features` / `dkb compare-curves`）**：谐振谷底、`-10 dB` 带宽与相对带宽 `FBW%`、有载 `Q_L`、解卷绕群时延、3/4 端口幅相不平衡与隔离度、Hann 窗 IFFT TDR 前三反射峰（纯 Python Cooley-Tukey 回退）、特征筛选 `dkb wave-search` 及 Sim-vs-Meas 差分诊断（全部标注 `derived=True`、`not_a_solver_result=True`）。
- **几何与梯度感知优化加速 2.0（`dkb jacobian` / `dkb_jacobian`）**：经验局部雅可比图谱（单变量差分 + 正则化岭回归斜率、符号一致性、步长建议）、相关可行域流形（正则化协方差、Cholesky、PCA 主轴、Spearman 耦合、马氏 OOD 评分）、留一法（`LORO`）防负迁移置信度、跨保真度 Space-Mapping 偏移表与无泄漏 `mahalanobis_ellipsoid` 回放臂。
- **上下文检索与单机性能加速**：零 LLM 章节面包屑与短表 `context_preamble`、通用双语 RF 同义词、`BM25F` 列加权、同文档兄弟段落上下文加成、查询中心 `900` 字重排截窗、持久化 `inference_cache`、核心查询全面迁移 `design_facets` 以及 23× 加速的 MinHash 稠密化。
- **确定性离线归并、图谱解释与零许可静态 EDA**：`dkb consolidate`、`dkb graph explain`、纯文本 **`SonnetConnector`（`.son`）**、KiCad `.kicad_sch` 元件符号与网络标签解析，以及增强版 `.aedt` 静态扫频/`MaxDeltaS`/叠层提取。
- **Loop Bench v4.0 射频驾驶舱与 MCP 2026（`compact` 7 / `full` 27 工具）**：专业交互史密斯圆图（`Z`、`Y`、`VSWR`、`RL`、等 `Q` 圆、导纳网、Sim-vs-Meas `ΔS11`）、群时延与 TDR 迷你图、经验雅可比表与防抖 What-If 滑块、交互式 SVG 血缘图谱，以及按实例拆分释放重 I/O 锁的 MCP 服务端。

## 0.2.0 主要更新

- **结构化分面索引与波形指纹表（Schema v8）**：新增 `design_facets` 与 float32 重采样 `waveform_signatures` 表（`dkb rebuild-facets`、`dkb rebuild-waveforms`、`dkb wave-search` 指标 Mask 检索与曲线相似/故障反查 `diagnose`）。
- **典型案例卡（`dkb case` / `dkb_case`）**：按字符预算确定性组装最佳成功案例、灵敏度排行、调参轨迹、反面模式、适用规则、已批准笔记与去重 `asset_id` 引文。
- **优化加速计划（`dkb accelerate` / `dkb_accelerate`）与近邻评估查找（`dkb nearest-eval` / `dkb_nearest_eval`）**：稳健分位范围、多模态盆地聚类、维度冻结建议、失败警戒区、多保真度偏差统计以及归一化 k-NN 历史插值查询（均显式标注 `derived=True`、`not_a_solver_result=True`）。
- **零许可 `.aedt` 静态 L1 解析与按需单文件读取（`dkb read` / `dkb_read_file`）**：默认无需启动 AEDT 即可从结构化文本 `.aedt`/`.aedtz` 提取工程名、设计类型、变量、材料、端口/边界与 Setup。可选 L2 PyAEDT 读取需同时满足 `ansys_read = true` 且（`ansys_agent_read = true` 或显式 `--allow-aedt`），并受单实例 PID/超时锁保护。
- **精简 7 工具 MCP 模式（`dkb mcp --profile compact`）**：为本地 7B–32B 模型提供低 token 占用工具面，同时保留完整 23 工具模式（`--profile full`），附带 `resource_links`、持锁动态资源/prompt 与分页 `dkb_get`。
- **Loop Bench v3.1 模块化 Web 工作台（`dkb serve`）**：零 CDN ES 模块前端，统一 `Bench Dark` / `Lab Paper` 双主题与青绿 `#0D9488`/`#2DD4BF` 主色、中英双语切换与快速导览；**修复史密斯圆图直接绘制复数 $\Gamma = S_{11}$** 并增加 VSWR 圆；严格 CSP、`allow_nan=False`、16 MB `413` 限制以及空库只读演示回退（Demo Fallback）。
- **可选 RFAuto 家族集成**：导出预实例化无状态单例 `rfauto_kb_hook`（`rfauto.hooks`）与 `rfauto_kb_gate`（`rfauto.candidate_gates`），零 `import rfauto`，未配置时不静默创建 `~/.design-kb`；可选 `rfauto-contract` 物理体检桥接（`[ingest] contract_check` 默认 `false`），异常记录保留入库并标 `physics_verified: false`，默认从先验/检索/导出中过滤。
- **安全、S 参数与物理核心加固**：`design_kb.security` 单源规则引擎、`dataset_export` NDA 根过滤、单例 `realpath` 写保护与 POSIX `dir_fd` 子进程守卫、`TarExpander` 安全解包、Touchstone 1.0/2.0 `DB` 复数相位与多端口续行解析，以及修复 `transfer.py` 线宽缩放物理错误。

## 五级文件理解

| 级别 | 含义 | 示例 |
| :--- | :--- | :--- |
| L0 | 只登记 | 未识别二进制网格：文件名、路径、大小、SHA-256 |
| L1 | 确定性解析 | Touchstone/CITIfile/MDIF、`.aedt` 静态文本、TAR/ZIP、CSV/表格、网表、KiCad/Gerber/GDS |
| L2 | 厂商工具副本读取 | 通过 PyAEDT 读 `.aedt`/`.aedtz`（显式门禁控制） |
| L3 | 文档结构 | PDF/DOCX/PPTX/HTML/EPUB 标题、表格、图与页码定位 |
| L4 | 人工核准模型输出 | 引文逐字核验并通过 `dkb review` 批准的图注或抽取字段 |

完整内置连接器列表由代码自动生成，见 [docs/connectors.md](docs/connectors.md)。

## 隐私与安全边界

- 源工程目录严格**只读**；`dkb scan` 与 `dkb read` 默认开启进程审计写保护（`design_kb.guard`）和子进程保护（`design_kb.process_guard`）。
- 所有运行时数据集中在指定的单个 SQLite 库目录（`--home` 或 `DKB_HOME`）。
- 零遥测、零运行时模型下载、前端零外部 CDN。
- `dkb export` 与 `dkb export-dataset` 强制排除 `roots.nda`，脱敏后若仍命中规则则拒绝写出。
- `dkb serve` 与 `dkb mcp --transport http` 默认仅绑本机回环地址（`localhost`），启用严格 CSP、`nosniff`、`DENY`、`no-referrer`、`no-store`。

## 许可证与文档

- **许可证**：Apache-2.0 —— 见 [LICENSE](LICENSE) 与 [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md)。
- **文档索引**：[docs/cli.md](docs/cli.md) · [docs/mcp.md](docs/mcp.md) · [docs/agents.md](docs/agents.md) · [docs/configuration.md](docs/configuration.md) · [docs/connectors.md](docs/connectors.md) · [docs/search.md](docs/search.md) · [docs/models.md](docs/models.md) · [docs/limits.md](docs/limits.md) · [CONTRIBUTING.md](CONTRIBUTING.md) · [SECURITY.md](SECURITY.md) · [CHANGELOG.md](CHANGELOG.md)。
