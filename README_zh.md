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
  <img alt="状态: 功能完备封板 v0.10.0" src="https://img.shields.io/badge/Status-Feature--Complete%20(v0.10.0)-0D9488?style=flat-square" />
</p>

<p align="center">
  <strong>技术白皮书：</strong> <a href="docs/TECHNICAL_OVERVIEW_zh.md">论文式图文技术白皮书（架构 · 实测 · 成功与证伪复盘）</a> · <a href="docs/TECHNICAL_OVERVIEW.md">Technical Monograph (EN)</a> · <a href="AGENTS.md">AGENTS.md</a> · <a href="llms.txt">llms.txt</a>
</p>

<p align="center"><a href="README.md">English</a> | 简体中文</p>

> **项目状态说明 — 功能完备封板（`v0.10.0`，维护模式）：** 本项目的核心功能已经开发完善并经过真实杂乱工程目录压测——涵盖 `41` 个免许可只读连接器、SQLite WAL/FTS5 Schema `v15`、混合 `BM25F`/公式/双语同义词检索、尺度不变与史密斯区域波形检索、聚合前 NDA 隔离与本地专属 `--include-nda`、`scan --fast` 极速扫描、PCB/CAM 制造文件索引（`IPC-2581`/`Gerber`/`Excellon`/`ODB++`）以及渐进式 MCP（`7` 精简 / `56` 完整）。后续基本不再进行大的功能扩展，仅保留必要的 Bug 修复与兼容性维护；对于重度扫描件或图片化表格 PDF，可直接启用仓内预留的可选 `docling` 视觉版面后端。欢迎直接阅读 [论文式图文技术白皮书（中文）](docs/TECHNICAL_OVERVIEW_zh.md)、[英文技术白皮书](docs/TECHNICAL_OVERVIEW.md)、[架构文档](docs/architecture.md)、[检索指南](docs/search.md)、[连接器清单](docs/connectors.md)、[隐私与安全边界](docs/privacy.md)、[AGENTS.md](AGENTS.md) 与 [SKILL.md](skills/rfauto-kb/SKILL.md)。

## 30 秒看懂：它是干什么的？

可以把 **`rfauto-kb`** 理解成**放在本机的历史射频设计资料库**：把过往工程记录、S 参数扫频、数据手册与设计笔记整理成可检索的结构资产、完整案例卡（Case Summary）与热启动先验，默认纯离线运行，守护工程保密底线。

> **无需安装全家桶。** 本仓库属于 **RFAuto** 开源生态，**100% 独立可用**：零 `import rfauto` 运行时耦合。仓库名 `rfauto-kb` · Python 包名 `design-kb` · 导入名 `design_kb` · 命令行 `dkb`。

### 本仓库在 RFAuto 家族中的位置

| 仓库 / 包名 | 架构分层 | 一句话说清做什么 | 能否独立安装 |
| :--- | :--- | :--- | :--- |
| `rfauto` | 编排与智能体层 | 统筹 AI Agent、优化闭环与仿真器调度 | 可选宿主 |
| **`rfauto-kb`**（`design-kb`） | **记忆与先验层** | **👉 本仓库** — 本地整理历史电路资产与热启动先验 | **可以（`MCP / JSON`）** |
| `rfauto-contract`（`rf-contract`） | 法典与验收层 | 算物理极限、做 `.sNp` 体检、验 YAML 契约 | 可以（零求解器、零大模型） |
| `rfauto-helm` | 物理算力层 | 开源频域麦克斯韦/亥姆霍兹电磁加速引擎 | 可以（零大模型） |

### 我该安装哪一个？
- 想管 **本地离线历史工程资产、典型案例卡与设计先验** → 安装 `rfauto-kb` *（本仓库）*。
- 想搭 **端到端自动设计与仿真编排闭环** → 安装 `rfauto`。
- 想做 **S 参数体检、CI 门禁与物理极限预审** → 安装 `rfauto-contract`。
- 想用 **开源高速频域电磁扫频引擎** → 安装 `rfauto-helm`。

> **用 AI Coding Agent 操作本仓库？** 请先让 Agent 阅读仓库根目录的 [AGENTS.md](AGENTS.md)、[skills/rfauto-kb/SKILL.md](skills/rfauto-kb/SKILL.md) 与 [llms.txt](llms.txt)，获取命令表、退出码和安全红线。

---

## 核心架构与技术实现

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/kb-architecture-zh-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="assets/kb-architecture-zh-light.svg" />
    <img alt="rfauto-kb 工程知识库架构" src="assets/kb-architecture-zh-light.svg" width="100%" />
  </picture>
</p>

- **只读采集与 41 个连接器**：审计钩子强制保护源工程目录只读，免许可解析 `.sNp`、静态 `.aedt`、KiCad/Gerber/GDS、PDF/Office 以及 `rfauto-helm` / `.rfpack.zip` v1.0。
- **单文件 SQLite WAL + FTS5（Schema v15）**：L0–L4 渐进式理解分级，结合 `design_facets`、`waveform_signatures`、持久化 `outcome_receipts` 与 `hyperedges`。
- **零大模型混合检索与辅助分析**：`BM25F`、公式归一化、75 组双语同义词与可选本地 ONNX 扩展，输出案例摘要、加速建议与数据卫生遥测（一律标明 `derived=True`、`not_a_solver_result=True`）。
- **延伸阅读**：查看图文版 [核心架构与技术细节概览](docs/TECHNICAL_OVERVIEW_zh.md)（完整设计见 [architecture.md](docs/architecture.md) 与 [privacy.md](docs/privacy.md)）。

---

## 安装：独立安装与家族共装（仅 GitHub，永不发 PyPI）

按项目决定，`design-kb` **仅通过 GitHub 分发**（源码检出或 GitHub Release 预编译 wheel/sdist，永久不向 PyPI 上传）。

- **独立安装**（零 `rfauto`、零 `rfauto-contract`、零 `rfauto-helm` 依赖）：

```bash
# 方式 A：直接安装 GitHub Release 发布的 wheel 包（下载即用、零配置离线可用）
pip install design_kb-0.10.0-py3-none-any.whl

# 方式 B：下载 GitHub 源码压缩包（ZIP/tar.gz）解压后直接安装
pip install .                          # 或：pip install ".[mcp]" / ".[docs,ocr]"

# 方式 C：克隆仓库源码可编辑安装
git clone https://github.com/geer1895/rfauto-kb.git
cd rfauto-kb
pip install -e "."                     # 核心：目录、FTS5、结构化分面、先验、波形指纹、中性交换 v1.0
pip install -e ".[mcp]"                # + MCP 服务器（默认 compact 7 工具与 full 56 工具模式）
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

## 0.10.0 主要更新

合并去重 `connectors/pcb.py` 与 `connectors/ipc2581.py` 中的 IPC-2581 XML 双重解析为单遍净室解析，提取归一化受控阻抗规则（`z0_ohm`、`zdiff_ohm`、`layer`、`width_mm`）并写入 `design_facets`；修复 Gerber `G02/G03` 圆弧 `(I, J)` 外包框与增量坐标追踪，补充 `%ADD C/R/O` 毫米孔径宽度、`%TA.AperFunction` 与 `G36/G37` 填充区计数；补充 Excellon 毫米孔径 `diameter_mm`、`G85` 铣槽计数与 X2 `TF.FileFunction` 盲埋/背钻层跨信息；在 `OdbConnector` 中免解压流式读取 ODB++ 归档内 `matrix/matrix`（`<= 64 KB`）；在 `bitemporal.py` 中按 `(metric_tag, unit)` 分桶消除多指标误报冲突；补充可选 `foil_type`/`glass_style`/`solder_mask_er`/`solder_mask_tan_delta` 板材元数据与带溯源的调研转原理图种子（`build_survey_and_schematic_seed()` / `dkb prior --format schematic-seed`）。完成真实杂乱工程目录加固：跳过独立 EM 缓存目录（`*.aedtresults`、`*.hfssresults`、`*.maxwellresults`、`*.q3dresults`）与编辑器/缓存目录（`.zcode`、`.cursor`、`.vscode`、`.idea`、`.rf_kb`、`.design-kb`），将静态 `.aedt` 上限提至 `128 MB`，区分 TypeScript `.ts` 与 Touchstone 2.0 `.ts`，新增 `dkb scan --fast` / `--ocr` / `--no-ocr`（保持 `IngestSettings.ocr = True` 默认），懒加载 CLI 重依赖降低冷启动耗时，补充 PDF 细矩形与图题锚定表格兜底，在全部波形路径透传 `exclude_nda=True` 并在本地 CLI 提供 `--include-nda` 与 `nda_roots_excluded` 提示（MCP/Web/导出/联邦仍 100% 默认 fail-closed），同时自动折叠重复归档副本（`duplicate_archive_copies_folded`）。严格保持 Schema `v15`、2 项核心必选依赖、默认 MCP `compact` `7` 工具、`full` `56 == 56 == 56` 及 `87` 个顶层 `src/design_kb/*.py` 模块。

## 0.9.0 主要更新

在 `.rfpack.zip` 与独立侧车文件中完整摄取 `load_pull_receipt.json` 与 `layout_ports.json`（删除失效的 `_RFPACK_V3_OPTIONAL_KEYS`），将 `hb_receipt`/`load_pull_receipt`/`farfield`/`thermal_drift` 指标提升至 `fields["metrics"]`、`f0_ghz` 与 FTS 检索文本，并从 `hb_receipt["layout_adjoint_gradients"]` 生成 `sensitivity_ranking` 资产；在 `connectors/pcb.py` 与 `store.py` 中解析数值化基板 `er`/`tan_delta`/`h_mm` 到 `fields["substrate"]`，将 `"pcb"` 加入 `FACET_KINDS`，保留 SMD 焊盘到网络连通性、走线宽度与过孔，并新增净室 IPC-2581 Rev B/C XML 解析（单位统一归一化至 mm）；将 `"helm"` 与 `"rfauto-helm"` 加入 `_TIER_ORDER` 与 `_REAL_SOLVERS`；在 `search.py` 中支持带单位的射频数值约束并与 `design_facets`/`waveform_features` 进行混合 RRF 融合；将 Buckingham-Pi 跨频冷启动逻辑统一收口到 `prior_export.build_prior_spec`；在 `dimensionless.py` 中实现 Hammerstad-Jensen 恒定 `Z0` 微带线宽缩放；在 `waveforms.search_by_curve` 中支持基于 `s11_phase_rad` 的 `phase_aware` 卷绕相位匹配；在 `rational_fingerprint.py` 中新增 `normalize_band` 跨频段归一化极零点对比；在 `contract_bridge.py` 中新增 `audit_rfpack()` 封装；并在 `eval.py`/`eval_tasks.py` 中新增按查询类别分层的 `by_query_class` 指标与留一频段交叉评测（`evaluate_lobo_analogs`）。严格保持 Schema `v15`、2 项核心必选依赖、默认 MCP `compact` `7` 工具、`full` `56 == 56 == 56` 及 `87` 个顶层 `src/design_kb/*.py` 模块。

## 0.8.0 主要更新

新增波长/频率尺度不变波形检索（`scale_invariant=True`，输出 `scale_factor = f_query_center / f_hit_center`，关闭时保持 `allow_out_of_band=False` 默认过滤）、复阻抗/史密斯区域检索（`reactance_sign="inductive"|"capacitive"`、`gamma_target`、`gamma_radius`，缺失复相位时平滑跳过）、入库可选契约质量标签（`passivity_ok`、`reciprocity_ok`、`detected_active`、`freq_span_ghz`）、先经 `roots.nda = 1` 隔离的失败先验 `negative_priors` 回溯（`context_pack` 与 `prior_export`）、`compare_parts` 结构化 `tradeoff_matrix`、`causal_graph.component_lineage` 器件到板级溯源、`compare.diff_design_runs` 运行间几何/S 参数/契约裁决差异汇总，以及 `eval.py` 中的 BEIR 对齐 `nDCG@10` 与 `unanswerable_abstention_rate`。严格保持 Schema `v15`、2 项核心必选依赖、默认 MCP `compact` `7` 工具、`full` `56 == 56 == 56` 及 `87` 个顶层 `src/design_kb/*.py` 模块。

## 0.7.0 主要更新

补齐 `wave-search` 默认零覆盖/端点擦边/`NaN` 断档带外过滤（`allow_out_of_band=False`，逐层透传 `min_coverage` 与 `allow_out_of_band`，保留部分重叠并标 `satisfied=False`），全面加固 IEEE / 射频期刊 PDF 抽取（`[docs]` 补全 `pypdfium2>=4`、XY-cut 双栏阅读序、上下标/希腊字母合并、罗马数字三线表与多行图题、正文字号加粗标题、基板/S 参数结构化写入 `design_facets`、矢量图图题回退与可选 `extract_pdf_figure_curves`），在 `eval_tasks._TOOLS` 中注册 `search_assets`/`context_pack`/`compare_parts`/`wave_fingerprint`，并新增多格式冷启动 AI Agent 目录评测基准。严格保持 Schema `v15`、2 项核心必选依赖、默认 MCP `compact` `7` 工具与 `full` `56 == 56 == 56`。

## 0.6.0 主要更新

在 `0.3.0`–`0.5.0`（Stage 2B 瘦身、Loop Bench 界面清理、默认 MCP `compact` 7 工具）基础上新增：确定性 MAP-Elites 多样种子选择（`ABS-011`），跨检索/波形/`em_manifold`/`causal_graph`/`family_exchange`/`.dkbpack` 的失败封闭 `roots.nda = 1` 统一硬隔离，`.rfpack.zip` 可选回执（`hb_receipt`、`calibration_profile`、`poynting_audit`）与严格 `files_sha256` 校验，Kirschning–Jansen mm 单位色散修正，`python -m design_kb` 入口，以及未初始化库执行 `dkb scan` 返回确定性退出码 `2`。

## 0.3.0 主要更新

新增离线已验真 SFT/DPO 设计轨迹导出（`dkb export-trajectories`、MCP `dkb_export_trajectories`、只读 `/api/trajectories/preview`），内置 `roots.nda = 1` 强排除与 `security.clean_and_scan` 脱敏防火墙；升级 S 参数曲线数字化提取器（HSV 色彩似然、矩形图框检测、低饱和网格线抑制、Viterbi DP 全局追踪、多曲线剥离、SVG 贝塞尔曲线细分采样及带来源哈希与占位相位的 Touchstone v1.1 `.s1p`/`.s2p` 导出）。

## 0.2.0 主要更新

相比 `0.1.0`，`design-kb` 在保留仅 2 个必选核心依赖（`typer`、`pyyaml`）与零运行时模型下载的前提下，全面扩展为完整的射频 / EDA 本地工程知识库：

- **检索索引与 41 个内置连接器**：引入 Schema v15 `design_facets` 与 `waveform_signatures`（`dkb wave-search`）、`BM25F` 与标题面包屑上下文、75 组中英双语射频同义词与公式归一化（`formula_normalizer`）、高 IDF FTS5 加速、`SparseInvertedIndex`（MaxScore/WAND）与可选 `muvera_fde` 多向量压缩；内置 41 个免许可连接器（覆盖 Touchstone 1.0/2.0、静态 `.aedt`/`.aedtz`、`.son`、天线远场方向图、KiCad/Gerber/GDS/IPC-2581 及 `rfauto-helm` / `.rfpack.zip`），并新增安全 `TarExpander`。
- **射频分析、遥测与规划辅助**：新增 `dkb case`（证据锁定的案例摘要）、`dkb accelerate`（稳健参数范围、盆地聚类与 LORO 置信度）、`dkb jacobian`、`dkb wave-features` / `dkb compare-curves`（谐振、Q、群时延、TDR）、`dkb sparam-hygiene --port-map 12_34|13_24`（因果性与混模遥测，显式标明 `is_health_verdict=False`）、`dkb convergence`、`dkb compare-parts`、`dkb dimensionless`、`dkb fidelity-bias`、`dkb robustness`、`dkb hypergraph`、`dkb consolidate` 与 `dkb design-brief`。
- **家族中性便携交换 v1.0 与 MCP 56/7 工具**：原生支持 `rfauto-helm` 与 `.rfpack.zip` v1.0（`solver-hints`、`export-targets`、`import-rfpack`、`export-rfpack`、`diagnose-symptom`、`hygiene-audit`），导出预实例化可选单例 `rfauto.hooks:kb`、`rfauto.candidate_gates:rfauto_kb` 与 `rfauto.priors:rfauto-kb`（零 `import rfauto`、严格只读 `?mode=ro`、冷启动安全），提供渐进式工具发现（`dkb_manifest`、`dkb_discover_tools`）、**full 56 / compact 7 工具**与可选 `rfauto-contract` 物理审计桥接。
- **Loop Bench v6.2 工作台与交互式新手导览**：模块化零外部 CDN ES 模块界面（`Bench Dark` / `Lab Paper` 双主题、中英双语一致、严格 CSP），集成 Smith/Bode/极坐标/TDR/溯源图视图、去 AI 味通俗术语、**6 步交互式聚光灯新手导览**、可折叠 **3 步快速开始卡片**、13 处行内 `?` 词条提示、12 条双语术语表、`POST /api/rfpack/inspect` 与空库内置演示回退。
- **安全边界、打包与 GitHub-Only 发布**：统一 `DETECTORS` 脱敏扫描（`design_kb.security`）、NDA 目录强隔离、单例 `realpath` 写与子进程保护、`.dkbpack` v2 完整性签名、`dkb models doctor`、`dkb compat`、`dkb bench`，以及自动化 GitHub Release 发布工作流（`.github/workflows/release.yml`，永久不发 PyPI）。

## 模块化插件与功能开关（30 项：20 默认开启，10 默认关闭）

全部 30 项内置特性在 `design_kb.features` 中以纯元数据注册（零隐式可选依赖导入）。第三方扩展可通过 `design_kb.plugins` entry point 组挂载自定义特性。

| Feature ID | 类别 | 默认状态 | 可选依赖 / CLI | 一句话用途 |
| :--- | :--- | :--- | :--- | :--- |
| `retrieval_xray` | retrieval | **开启** | — | 解释每条检索候选的得分拆解、融合排序与过滤原因。 |
| `tree_index` | retrieval | **开启** | — | 为已入库文件构建确定性的层级摘要树索引。 |
| `bitemporal_conflicts` | memory | **开启** | — | 区分事件时间与入库时间，检测相互冲突的设计笔记。 |
| `failure_radar` | rf_brain | **开启** | — | 聚类历史射频设计失败案例并在相似仿真前发出预警。 |
| `em_manifold` | rf_brain | **开启** | — | 基于无量纲电磁参数邻域组织与检索射频设计。 |
| `knowledge_gap` | memory | **开启** | — | 识别频段、基板、模板与证据覆盖不足的知识盲区。 |
| `design_lineage` | memory | **开启** | — | 追踪模板、仿真运行、S 参数与衍生笔记间的来源与版本演进关系。 |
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
| `trajectory_export` | automation | **开启** | — | 导出经过脱敏与 NDA 过滤的 SFT/DPO 已验真射频设计轨迹 JSONL。 |
| `late_chunking` | retrieval | 关闭 | — | 在分段池化前执行保留上下文语义的延迟分块。 |
| `bge_m3_multi_head` | retrieval | 关闭 | `vectors` | 基于本地 ONNX BGE-M3 的稠密与稀疏多头混合检索。 |
| `visual_page_index` | multimodal | 关闭 | `ocr`, `pillow` | 为 PDF 与报告页面建立多块视觉向量索引。 |
| `mineru_marker_parser` | parsing | 关闭 | `mineru\|marker` | 调用本地 MinerU 或 Marker 命令行解析复杂科技 PDF。 |
| `plot_digitizer` | multimodal | 关闭 | `pillow` | 从位图曲线图片中数字化提取 S 参数等响应曲线。 |
| `bench_photo_diag` | multimodal | 关闭 | `pillow` | 辅助结合设计笔记诊断实测台架与 PCB 照片。 |
| `file_watcher` | automation | 关闭 | `watchdog` | 使用 watchdog 监听设计根目录以触发增量入库。 |
| `raptor_llm_tree` | memory | 关闭 | — | 启用可选的大模型抽象式 RAPTOR 层级摘要生成。 |
| `multi_lib_federation` | federation | 关闭 | — | 跨多个已挂载的本地 design-kb 库执行只读联邦查询。 |
| `muvera_fde` | retrieval | 关闭 | — | 将多向量嵌入压缩为定长编码以加速近似检索（MUVERA FDE）。 |
| `rational_fingerprint` | rf_brain | **开启** | — | 从已记录的 S 参数扫频数据中提取有理拟合极点留数指纹。 |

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
auto_dossier = false
```

临时覆盖可使用环境变量 `DKB_FEATURE_<ID>=1` 或 `0`（例如 `DKB_FEATURE_MULTI_LIB_FEDERATION=1`）。优先级从低到高为：默认值 < `dkb.toml [features]` < `DKB_FEATURE_<ID>`。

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
- **文档索引**：[docs/TECHNICAL_OVERVIEW_zh.md](docs/TECHNICAL_OVERVIEW_zh.md) · [docs/TECHNICAL_OVERVIEW.md](docs/TECHNICAL_OVERVIEW.md) · [AGENTS.md](AGENTS.md) · [llms.txt](llms.txt) · [docs/cli.md](docs/cli.md) · [docs/mcp.md](docs/mcp.md) · [docs/agents.md](docs/agents.md) · [docs/configuration.md](docs/configuration.md) · [docs/connectors.md](docs/connectors.md) · [docs/search.md](docs/search.md) · [docs/models.md](docs/models.md) · [docs/limits.md](docs/limits.md) · [CONTRIBUTING.md](CONTRIBUTING.md) · [SECURITY.md](SECURITY.md) · [CHANGELOG.md](CHANGELOG.md)。

## 更新日志

更新日志：本次更新了 `v0.10.0` 最终功能封板版本（后续仅做 Bug 修复与兼容性维护）：新增了单遍 IPC-2581 XML 解析与受控阻抗规则提取（`z0_ohm`/`zdiff_ohm`/`layer`/`width_mm` 写入 `design_facets`）、Gerber 毫米孔径宽度/`%TA.AperFunction`/`G36/G37` 计数、Excellon `diameter_mm`/`G85` 槽孔/X2 盲埋与背钻层跨、ODB++ `matrix/matrix` 免解压流式索引（`<= 64 KB`）、可选板材元数据、带溯源的调研转原理图种子（`build_survey_and_schematic_seed()` / `dkb prior --format schematic-seed`）、`dkb scan --fast`/`--ocr`/`--no-ocr`（保持 `IngestSettings.ocr = True` 默认）、本地 CLI 专属 `--include-nda` 与零命中 `nda_roots_excluded` 提示（MCP/Web/导出/联邦仍 100% fail-closed）以及归档副本折叠（`duplicate_archive_copies_folded`）；优化了 CLI 懒加载冷启动、真实杂乱目录过滤（`*.aedtresults` 等 EM 缓存与 `.zcode`/`.cursor`/`.vscode`/`.idea`/`.rf_kb`/`.design-kb`）、静态 `.aedt` 上限 `128 MB`、PDF 细矩形/图题锚定表格兜底及发布打包（升级为 `Development Status :: 5 - Production/Stable`，sdist 补齐 `llms.txt`）；以及对于 Gerber `G02/G03` `(I, J)` 圆弧外包框、TypeScript `.ts` 与 Touchstone 2.0 `.ts` 区分、双时态数值冲突按 `(metric_tag, unit)` 分桶实现了更改。已通过 `1,351` 项 Python 测试（`5` 跳过）、`19/19` 项 JS 测试验证，严格维持 Schema `v15`、2 项核心必选依赖（`typer`/`pyyaml`）、默认 MCP `compact` `7` 工具、`full` `56 == 56 == 56` 及 `87` 个顶层 `src/design_kb/*.py` 模块。目前版本 v0.10.0。
