# `rfauto-kb`（`design-kb`）：离线只读射频设计记忆库、结构化索引与引文先验检索技术白皮书

**版本：** `0.10.0` · **协议：** Apache-2.0 · **技术栈：** Python 3.11+（仅 `typer` + `pyyaml` 核心依赖，SQLite WAL + FTS5 Schema v15） · **英文版：** [TECHNICAL_OVERVIEW.md](TECHNICAL_OVERVIEW.md)

## 摘要

`rfauto-kb`（包名 `design-kb`、命令行 `dkb`）把分散异构的射频/EDA 工程沉睡目录——Touchstone 扫频、静态 `.aedt`、KiCad/Gerber/Excellon/IPC-2581/ODB++ 制造文件、双栏 IEEE 期刊 PDF、器件手册与 `.rfpack.zip` 求解包——整理成单文件、纯离线、带出处引文的 SQLite 工程资料库。引擎严守仅 2 项核心依赖（`87` 个顶层模块、零运行期大模型），融合审计钩子只读写保护、`41` 个免许可连接器、L0–L4 渐进式索引、`BM25F` + 公式/双语同义词混合检索、尺度不变与史密斯区域波形检索、聚合前 NDA 隔离（`roots.nda = 1`，本地 CLI 可选 `--include-nda`）、极速扫描（`scan --fast`）以及面向前仿真的 `schematic-seed` 先验导出。本文简要归纳其 `v0.10.0` 封板版的实现细节、实测指标以及**成功经验、失败/证伪复盘与客观边界**。

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="../assets/kb-architecture-zh-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="../assets/kb-architecture-zh-light.svg" />
    <img alt="rfauto-kb 工程知识库架构" src="../assets/kb-architecture-zh-light.svg" width="100%" />
  </picture>
</p>
<p align="center"><em>图 1. <code>rfauto-kb</code>（v0.10.0）总体架构：只读守卫采集 41 类格式，写入单文件 SQLite WAL/FTS5 索引，向 CLI、Loop Bench 工作台与渐进式 MCP（默认 7 / 完整 56 工具）提供可溯源服务。</em></p>

---

## 1. 问题定义与动机

历史射频/微波工程资产难以被真正复用，主要源于三类结构性障碍：

1. **多格式异构碎片化**：关键信息散落在 S 参数曲线、嵌套 CAD 归档、制造文件（`Gerber`、`Excellon`、`IPC-2581`、`ODB++`）、表格型数据手册与双栏 IEEE 论文中，常规文本抽取会打乱基板参数与 `S11` 下标。
2. **涉密隔离与零改动刚需**：真实工程目录常混放公开文献与受 NDA 保护的流片/客户资产，物理隔离实验室既不允许上传云端向量库，也不允许索引器改写源目录。
3. **无引文幻觉与物理单位混杂**：朴素 RAG 常混入带外零重叠曲线（`coverage_ratio == 0`）、跨单位误报参数冲突，或编造无源出处的设计建议。

---

## 2. 系统架构与核心方法

`rfauto-kb` 在每个已登记源根目录周围施加只读硬屏障，并按五级深度确定性抽取特征（图 2）。

```mermaid
flowchart LR
  SRC["只读源目录 (.sNp, .aedt, KiCad, Gerber, IPC-2581, PDF, .rfpack)"] --> GRD["审计钩子写保护 + 41 连接器 (L0-L4)"]
  GRD --> DB["SQLite WAL + FTS5 Schema v15 (分面 / 波形 / 验证回执)"]
  DB --> RET["BM25F + 公式/同义词归一化 + 尺度不变/史密斯波形检索"]
  RET --> NDA["聚合前 NDA 隔离 (roots.nda = 1 Fail-Closed)"]
  NDA --> OUT["带引文案例 / 先验 / schematic-seed / UI / MCP (7 或 56)"]
```
<p align="center"><em>图 2. 只读采集、单文件 SQLite WAL/FTS5 渐进式索引、确定性混合检索、聚合前 NDA 隔离与可溯源输出流水线。</em></p>

### 2.1 写保护采集与 41 个免许可连接器
- **操作系统前硬拦截（`guard.py`、`process_guard.py`）**：Python 审计钩子在落盘前阻断对源根目录的任何写入；缺失 PDF/OCR/ONNX 可选包时自动优雅降级为 L0 登记，绝不中断扫描。
- **制造文件与学术 PDF 加固**：
  - **IEEE 双栏 PDF（`connectors/pdf.py`）**：XY-cut 分栏、下标合并（`ε_r`、`S_11`、`S_21`、`tan δ`）、识别罗马数字图题（`TABLE I/II/III`）、无竖线 booktabs 与细矩形/图题锚定表格兜底、保留同字号加粗标题，并结构化提取基板参数（`er`、`tan_delta`、`h_mm`）与 S 参数指标入 `design_facets`。
  - **真实杂乱目录加固与极速扫描**：跳过独立 EM 求解缓存目录（`*.aedtresults`、`*.hfssresults`、`*.maxwellresults`、`*.q3dresults`）与编辑器/缓存目录（`.zcode`、`.cursor`、`.vscode`、`.idea`、`.rf_kb`、`.design-kb`）；静态 `.aedt` 解析上限提至 `128 MB`；区分 TypeScript `.ts` 与 Touchstone 2.0 `.ts`；新增 `dkb scan --fast`/`--ocr`/`--no-ocr`（保持 `IngestSettings.ocr = True` 默认）与 CLI 懒加载降低冷启动耗时。
  - **PCB/CAM 制造交换（`pcb_exchange.py`、`ipc2581.py`）**：单遍 `IPC-2581` XML 解析与 `<Impedance>` 分面、Gerber RS-274X/X2 `G74/G75` 圆弧极值与光圈 mm 归一化、Excellon `G85`/背钻跨层解析及 ODB++ `matrix` 内存列表索引。
  - **中性求解包**：安全校验路径穿越与 SHA-256 的 `.rfpack.zip`（`manifest.schema_version = "1.0"`），索引嵌套 `hb_receipt.metrics`、`load_pull_receipt`、`layout_ports` 与倒置 `d_*_dp` 梯度排行。

### 2.2 Schema v15 索引与确定性射频检索
- **L0–L4 理解深度分级**：`L0` 文件指纹 → `L1` 确定性结构解析 → `L2` 受控工具副本读取 → `L3` 文档标题/表格/图注锚点 → `L4` 人工审核放行的抽取结果。
- **零大模型混合检索**：加权 `BM25F`、`formula_normalizer`、75 组中英双语射频同义词、两阶段高 IDF FTS5 加速、`em_manifold_index` 9 维分桶剪枝（`O(Δ)` 增量）、`rational_fingerprint`（主极点/有载 `Q`/传输零点）与 Buckingham-Pi 色散缩尺（`Hammerstad-Jensen` + `Kirschning-Jansen`）。
- **波形检索与物理差异**：默认过滤零重叠带外结果（`coverage_ratio <= 0.0` 仅在显式 `--allow-out-of-band` 时放行），支持频率/波长 `scale_invariant=True` 检索、史密斯复阻抗区域查询（`reactance_sign`、`gamma_target`、`gamma_radius`）、`compare-parts` `tradeoff_matrix`、`component_lineage` BFS 及按 `(metric_tag, unit)` 分桶的 `bitemporal.py` 冲突检测。

### 2.3 NDA 安全先验、`schematic-seed` 与渐进式 MCP
- **聚合前 NDA 隔离与本地专属开关**：在聚类、MAP-Elites 网格构建、波形/特征检索与 `negative_priors` 聚合*之前*排除 `roots.nda = 1`，同步根治跨项目泄漏与 `top_k` 饥饿。仅本地 CLI（`dkb search` / `dkb wave-search`）开放 `--include-nda`（禁止与 `--attach-lib` 联用，自动绕过 daemon），默认零命中时返回 `nda_roots_excluded` 提示；MCP/Web/导出/联邦各路径保持 100% fail-closed。同时折叠匹配非归档主项 `(content_sha256, kind, locator)` 的归档内副本（`duplicate_archive_copies_folded`）。
- **调研与原理图种子（`prior_export.py`）**：`dkb prior --format schematic-seed` 输出带引文 FoM 权衡表、叠层/BOM 种子与 MAP-Elites 多样性热启动种子，全部派生字段均显式标注 `derived=True, not_a_solver_result=True`。
- **渐进式 MCP 工具发现**：默认以 `compact`（`7` 工具）启动以节约智能体上下文，按需经 `dkb_discover_tools` 展开全部 `56` 工具（`--profile full`）。

### 2.4 核心 Schema v15 表与连接器家族

| 存储 / 连接器分组 | 代表格式 / 数据表 | 核心工程用途 |
| :--- | :--- | :--- |
| 全文与结构化分面 | `assets`、`fts_assets`、`design_facets` | 毫秒级混合 `BM25F` 与 SI 单位归一化 SQL 筛选 |
| 波形与有理函数索引 | `waveform_signatures`、`rational_fingerprint` | 频带/掩模波形检索、频率缩尺不变与史密斯区域查询 |
| 流形与验证回执 | `em_manifold_index`、`outcome_receipts`、`hyperedges` | 9 维分桶邻域检索与持久化 `validated_by` 血缘追踪 |
| 电磁 / PCB / CAM 连接器 | `.sNp`、`.cti`、`.mdf`、静态 `.aedt`、KiCad、Gerber、Excellon、IPC-2581、ODB++ | 免许可确定性结构提取（`L1`），严守源目录零写入 |
| 文献与中性求解包连接器 | IEEE PDF、Office、HTML、EPUB、`.rfpack.zip`（`v1.0`） | XY-cut 表格/基板抽取与 SHA-256 校验求解回执 |

---

## 3. 量化验证与基准测试

| 评估维度 | 实测结果 | 说明 |
| :--- | :--- | :--- |
| 打包体量与架构约束 | **`2` 核心依赖**、**`87` 模块**、**`SCHEMA_VERSION = 15`** | 核心仅依赖 `typer` 与 `pyyaml` |
| MCP 工具目录一致性 | **`compact 7` / `full 56 == 56 == 56`** | 服务端、文档与测试严格一致 |
| BEIR 检索与拒答质量 | **`nDCG@10 = 1.0`**、**`abstention = 1.0`** | 不可回答查询零编造命中 |
| 多格式目录摄取评测 | **`Recall@5 >= 0.95`**、**`MRR@5 >= 0.88`** | `0` 带外噪声泄漏、`0` NDA 泄漏 |
| Gerber `G74` 圆弧极值验证 | **`200/200`** 随机象限圆弧通过 | 4 候选圆心与 `0°` 退化弧精确处理 |
| 自动化测试套件 | **`1,351` Python 通过（`5` 跳过）**、**`19/19` JS** | 零营销禁用词，`secret_scan` 0 新命中 |
| 真实杂乱工程目录冷扫（`--fast`） | **`139.30 s`**（对比 `274.29 s`，提速 **`1.97×`**） | `0` 失败、`25.43 MB` 库、`203` 波形、`635` 分面 |
| Loop Bench 工作台（`dkb serve`） | 零外部 CDN、`Bench Dark` / `Lab Paper` | `ZH`/`EN`、6 步导览、14 词表、只读 WAL 池 |

---

## 4. 经验总结：成功路线与失败/证伪复盘

### 4.1 已验证的成功经验
1. **极简确定性内核**：在器件型号、公差、基板参数与可复现检索上，SQLite WAL + FTS5 + `BM25F` + 公式归一化比强制大模型/向量栈更准、更轻且完全离线。
2. **渐进式 MCP 发现**：默认仅暴露 `7` 个高频工具、其余 `49` 个按需发现，显著降低智能体选错工具与上下文浪费。
3. **聚合前 NDA 隔离**：把 `roots.nda = 1` 排除前移至聚合之前，同时封死侧信道泄漏与 `top_k` 被挤空的隐患。
4. **严格派生标注**：所有统计摘要、缩尺建议与数据卫生遥测均标注 `derived=True` 与 `not_a_solver_result=True`，防止下游误作求解真值。

### 4.2 失败与被证伪路线复盘

| 失败 / 证伪 / 裁剪路线 | 实测失效现象 | 最终替代方案 |
| :--- | :--- | :--- |
| 强制依赖稠密向量库与 LLM 运行时 | 离线安装臃肿、有外网风险且对精确射频型号召回脆弱 | 2 依赖 SQLite WAL + `BM25F` 核心，可选本地 ONNX `[vectors]` |
| 默认一次性灌入全部 `56` 个 MCP 工具 | 挤占提示词预算并增加工具路由幻觉 | 默认 `compact`（`7` 工具）+ `dkb_discover_tools` 按需展开 |
| 聚合后才过滤 NDA 资产 | 聚合统计泄漏受控边界，且容易饿死正常 `top_k` 结果 | 聚合前 fail-closed 执行 `roots.nda = 1` 隔离 |
| 按行顺序抽取 PDF 且漏列 `pypdfium2` | 双栏表格错乱、`ε_r`/`S_11` 下标劈裂；单装 `.[docs]` 静默降 L0 | XY-cut 分栏、下标合并、booktabs 识别并补齐 `pypdfium2>=4` |
| 仅靠端点算 Gerber 弧框与双遍解析 IPC-2581 | `G74` 圆弧外包框严重偏小；`48 MB` XML 内存翻倍 | 4 候选 `G74` 弧极值 + 合并单遍 `ipc2581.py`（`318 -> 116` 行） |
| 放行 `coverage_ratio == 0` 与未分桶冲突报警 | `wave-search` 混入大量带外噪音；跨指标/单位误报冲突 | 默认丢弃零重叠 + `bitemporal.py` 按 `(metric_tag, unit)` 分桶 |

---

## 5. 功能封板成熟度、诚实边界与深度文档索引

- **项目状态 — 功能完备封板（`v0.10.0`，维护模式）**：作为本地只读射频工程记忆库与先验检索底座，核心功能已经完备成熟；后续基本不再进行大功能扩展，仅做 Bug 修复与兼容性维护。
- **纯规则 PDF 解析的客观天花板**：基于 `pdfplumber` + 细水平矩形 + 图题锚定的纯规则方案适用于规范原生矢量表格，无法可靠解析截图表格、扫描件与多层复杂合并单元格。如有重度文献表格解析需求，建议直接启用仓内已预留的可选 `docling` 视觉版面后端。
- **绝不充当物理引擎或裁判**：`rfauto-kb` 不计算电磁场也不下发健康结论（`sparam-hygiene` 显式标 `is_health_verdict=False`）；物理无源/互易裁决统一归口 `rfauto-contract`。
- **零默认外联与只读插件**：零云端上传、零自动下载模型权重、零反向 `import rfauto`；家族插件以 `?mode=ro` 只读挂载，绝不静默创建用户目录。
- **延伸阅读**：[`architecture.md`](architecture.md) · [`search.md`](search.md) · [`connectors.md`](connectors.md) · [`privacy.md`](privacy.md) · [`mcp.md`](mcp.md)。
