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

## 安装（仅源码检出，不发 PyPI）

按项目决定，`design-kb` 仅从 GitHub 源码检出安装（永久不向 PyPI 上传）：

```bash
git clone https://github.com/geer1895/rfauto-kb.git
cd rfauto-kb
pip install -e "."                     # 核心：目录、FTS5、结构化分面、先验、波形指纹
pip install -e ".[mcp]"                # + MCP 服务器（compact 7 工具与 full 31 工具模式）
pip install -e ".[docs,ocr]"           # + PDF/Office/HTML/EPUB 与本地 OCR
pip install -e ".[all]"                # 全部宽松许可证可选依赖（不含 AEDT 许可）
```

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
