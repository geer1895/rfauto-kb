# `rfauto-kb`（`design-kb`）技术说明：把杂乱的本地射频工程整理成可搜索的离线资料库

**版本：** `0.16.1` · **协议：** Apache-2.0 · **运行环境：** Python 3.11+（核心仅依赖 `typer` 和 `pyyaml`，单文件 SQLite WAL + FTS5） · **English:** [TECHNICAL_OVERVIEW.md](TECHNICAL_OVERVIEW.md)

## 这个工具解决什么问题

`rfauto-kb`（包名 `design-kb`，命令行 `dkb`）是一个装在你本机、完全离线的射频资料库工具。它专门帮你收拾那些散落在几十个文件夹里的历史工程——S 参数曲线（`.sNp` / `.ts`）、静态 `.aedt`、KiCad / Gerber / Excellon / IPC-2581 / ODB++ 制造文件、双栏 IEEE 论文 PDF、器件数据手册和 `.rfpack.zip` 求解包——整理进一个带出处页码的本地 SQLite 数据库，搜完直接告诉你答案来自哪个文件、哪一段。

它只依赖 `typer` 和 `pyyaml` 两个基础包（`51` 个顶层 `*.py` / `49` 个非 dunder 模块，共 `110` 个 `.py` 文件，不装大模型也能跑），扫描时用系统审计钩子锁住源目录只读不写，通过独立 `design_kb.nda` 模块默认挡住保密（NDA）目录防止外泄，并附带 `dkb scan --fast` 极速扫描、诚实空库提示的本地网页界面和给 AI 助手用的 MCP 工具（默认 `7` / 完整 `29`）。

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="../assets/kb-architecture-zh-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="../assets/kb-architecture-zh-light.svg" />
    <img alt="rfauto-kb 总体结构图" src="../assets/kb-architecture-zh-light.svg" width="100%" />
  </picture>
</p>
<p align="center"><em>图 1. <code>rfauto-kb</code>（v0.16.1）的整体结构：只读读取 41 类工程文件，存进单个本地 SQLite 数据库（Schema v17），挂载 6 个可扩展的 <code>design_kb.analyzers</code> 分析插件，再提供命令行检索、离线网页界面和按需展开的 MCP 工具（默认 7 个 / 完整 29 个）。</em></p>

---

## 1. 为什么专门做这个工具

实验室和研发团队硬盘里的老项目很难真正复用，原因通常就三个：

1. **文件格式五花八门**：关键数据分散在 S 参数、CAD 工程、制造包（Gerber / Excellon / IPC-2581 / ODB++）、数据手册表格和双栏论文 PDF 里。用普通文本抽取器一扫，板材参数和 `S11` 下标全乱套。
2. **不敢传云端，也不敢让工具乱改源文件**：真实的工程目录常常把公开论文和客户保密项目放一块儿，物理隔离的内网既不能连外部向量库，也不能容忍索引程序改写老工程。
3. **普通 RAG 容易胡编**：搜曲线时经常混进频段根本不搭边的干扰结果，不同单位的数字会被误报成“冲突”，而且给出的参数建议常常找不到原始文件出处。

---

## 2. 扫描与整理流程

每次执行 `dkb scan`，程序都会先给源目录加上只读保护，再自动跳过占地方又没用的缓存目录，最后按五级深度把文件内容整理进一个 SQLite 库里：

```mermaid
flowchart LR
  DIR["杂乱的历史工程目录<br/>(.sNp / .aedt / PCB / PDF / 手册)"] --> SKIP["① 只读保护 + 自动跳过无用缓存<br/>(*.aedtresults / .vscode / .idea 等)"]
  SKIP --> PARSE["② 41 类免许可解析器<br/>识别表格、板材、波形、制造层信息"]
  PARSE --> DB["③ 单个本地 SQLite 文件<br/>全文索引 + 数值参数 + 曲线特征 + 校验回执"]
  DB --> USE["④ 随查随用<br/>命令行 / 离线网页 / 给 AI 用的 MCP"]
```
<p align="center"><em>图 2. 从杂乱工程文件夹到可搜索本地资料库的处理流程：源目录全程只读，缓存和编辑器目录自动跳过，缺了可选依赖时也只降级记录文件信息，不会中断整次扫描。</em></p>

### 2.1 五级解析深度（能读多少算多少，不硬撑）

- **L0**：只记文件名、路径、大小和 SHA-256（比如未识别的二进制网格文件，或缺了 PDF 可选包时）。
- **L1**：确定性直接解析（`.sNp`/`.cti`/`.mdf`、静态 `.aedt`、CSV/表格、网表、KiCad/Gerber/Excellon/IPC-2581/ODB++）。
- **L2**：通过厂商工具读副本（仅在显式开启时用）。
- **L3**：提取文档标题、章节、表格、图注和页码（PDF/DOCX/PPTX/HTML/EPUB）。
- **L4**：经人工在 `dkb review` 里核对放行的抽取结果。

---

## 3. 平时怎么用（附真实界面截图）

### 3.1 搜老笔记、数据手册和双栏论文 PDF

- 针对射频术语做了 `75` 组中英同义词和公式/单位统一化，搜 `εr`、`er`、`介电常数` 或 `isolation resistor` 都能命中，并用 `BM25F` 混合数值筛选。
- **双栏 IEEE PDF 专门加固**：用分栏阅读顺序避免左右栏串行，把被拆开的下标（`ε_r`、`S_11`、`S_21`、`tan δ`）拼回原样，识别罗马数字三线表（`TABLE I/II/III`）和无竖线表格，保留同字号加粗小节标题，并把板材参数（`er`、`tan_delta`、`h_mm`）和 S 参数指标直接抽进筛选字段。
- **真实杂乱目录更快更稳**：自动跳过 `*.aedtresults`、`*.hfssresults`、`*.maxwellresults`、`*.q3dresults` 以及 `.zcode`、`.cursor`、`.vscode`、`.idea`、`.rf_kb`、`.design-kb`；静态 `.aedt` 解析上限提到 `128 MB`；能分清 TypeScript `.ts` 和 Touchstone 2.0 `.ts`；加上 `dkb scan --fast`（跳过耗时 OCR，默认行为不变）后冷扫描快了将近一倍。

<p align="center">
  <img alt="浅色主题下的资料库搜索界面" src="images/ui-search-light.png" width="100%" />
</p>
<p align="center"><em>图 3. 搜索界面（浅色纸面主题）：输入 <code>isolation resistor</code>，同时搜出手册段落和器件数据手册，每条结果都清楚标着来自哪个文件、哪一节。</em></p>

### 3.2 按 S 参数曲线找相似老设计

- 默认把频段完全不重叠（`coverage_ratio <= 0`）的带外干扰结果直接过滤掉，只有显式加 `--allow-out-of-band` 时才放出来。
- 支持**按频段缩放找同类拓扑**（比如拿 5 GHz 的目标去参考 2.4 GHz 做得不错的功分器，并明确标出缩放倍数），也支持在 Smith 圆图上按感性/容性或目标反射系数区域筛曲线。

<p align="center">
  <img alt="深色主题下的 S 参数曲线对比与 Smith 圆图界面" src="images/ui-curves-dark.png" width="100%" />
</p>
<p align="center"><em>图 4. S 参数曲线视图（深色主题）：按目标频段（如 2.3–2.5 GHz）和回波损耗门限筛出历史曲线，右侧直接对照 Smith 圆图。</em></p>

### 3.3 查历史调参规律与参数范围

- 把同一模板过去跑过的记录整理成稳健参数范围（IQR）、经验敏感度、诊断规则和参数权衡表，支持用 `dkb prior --format schematic-seed` 导出带出处的参考种子。
- **所有统计和建议都会标明 `derived=True`、`not_a_solver_result=True`**——清楚告诉你这是翻老账总结出来的参考，不是电磁仿真算出的新结果。

<p align="center">
  <img alt="深色主题下的调参诊断界面" src="images/ui-diagnose-dark.png" width="100%" />
</p>
<p align="center"><em>图 5. 调参诊断界面（深色主题）：输入现象（比如“2.4 GHz 功分器 S11 谐振频率偏高”），自动把相关诊断规则、历史敏感度和参数范围串在一起，并附带全部引文 ID。</em></p>

### 3.4 制造文件支持与给 AI 用的精简 MCP 工具

- **PCB/CAM 文件解析**：单遍读取 `IPC-2581` XML 并提取受控阻抗规则；精确计算 Gerber `G02/G03` 圆弧外包框、孔径毫米宽度和填充区；提取 Excellon 钻孔直径、槽孔和盲埋/背钻层跨；免解压读取 ODB++ `matrix` 文件列表；同时支持校验过路径穿越和 SHA-256 的 `.rfpack.zip`（`v1.0`）求解包。
- **MCP 工具按需展开**：默认只给 AI 助手开放 `7` 个最常用的工具（`compact` 模式），避免一下塞进几十个工具占满上下文；需要深入操作时，再通过 `--profile full` 启用全部 `29` 个工具。
- **不同时间记下的参数冲突检测**：按（指标名、单位）分开比对，避免把“回波损耗 dB”和“插损 dB”误报成自相矛盾。
- **可信度与 `N-6` 证据不全降级门禁**：`contract_bridge.py` 在遇到证据不全记录（`evidence_complete=False` 含 SQLite `0`、`OUT_OF_SCOPE`、部分 `measured_mask`、缺频带或模糊/未估计误差条）时将 `contract_verified` 降级为 `None`（严禁写为 `1`），显式物理失败保持为 `0`。全部 9 个调用点（7 个模块 / 8 个函数：`dataset_export`、`family_exchange`、`finder`、`pareto`、`plugins/rfauto`、`priors`、`service`）统一复用 `is_contract_untrusted_for_prior()`，防止未完备或 NDA 数据泄漏进先验、数据集或排序。

---

## 4. 保密目录（NDA）是怎么挡住的

很多实验室都会把公开论文和客户保密工程放在同一个资料库里。`rfauto-kb` 的做法很简单：**在任何统计、汇总、波形检索、网页展示和导出之前，先把标记为 `roots.nda = 1` 的目录直接挡在外面**。只有你在本机终端里明确敲 `--include-nda` 才允许查看（而且不能和联邦查询混用）。

```mermaid
flowchart TD
  ROOT["已登记的源目录"] --> CHK{"这个目录标了<br/>保密（NDA）吗？"}
  CHK -- "否（普通目录）" --> PUB["正常参与搜索、波形筛选、<br/>统计汇总、网页查看、MCP 和导出"]
  CHK -- "是（NDA 保密目录）" --> GATE{"当前从哪里访问？"}
  GATE -- "MCP / 网页界面 / 统计汇总 /<br/>导出文件 / 联邦查询" --> BLK["直接拦截（不参与计算、不返回统计）<br/>避免漏出内容或挤掉正常结果"]
  GATE -- "本机命令行默认查询" --> HINT["默认不显示保密结果<br/>若 0 命中则提示 nda_roots_excluded"]
  GATE -- "本机命令行显式加 --include-nda" --> LOC["仅在当前本地终端显示<br/>（禁止与 --attach-lib 联用）"]
```
<p align="center"><em>图 6. 保密目录的隔离规则。汇总之前就把保密数据剔除掉，既防止通过“总数量/均值”间接泄密，也避免保密文件占满前 <code>top_k</code> 个名额。</em></p>

另外，压缩包里如果存了一份和外部文件完全一模一样的副本（内容哈希、类型和定位完全一致），检索时会自动折叠，不让同一份文件刷屏。

---

## 5. 实测数据一览

| 测试项目 | 实测结果 | 说明 |
| :--- | :--- | :--- |
| 安装体量与结构 | **`2` 个核心依赖**、**`51` 个顶层 `*.py` / `49` 个非 dunder 模块（共 `110` 个 `.py`）**、`SCHEMA_VERSION = 17` | 核心只装 `typer` 和 `pyyaml` |
| MCP 工具数量一致性 | **`compact 7` / `full 29 == 29 == 29`** | 服务端、文档与测试完全对齐 |
| 检索与拒答评测 | **`nDCG@10 = 1.0`**、**`abstention = 1.0`** | 资料库里没有答案的问题不乱编命中 |
| 多格式目录评测 | **`Recall@5 >= 0.95`**、**`MRR@5 >= 0.88`** | `0` 条带外噪声混入，`0` 条保密泄漏 |
| Gerber 圆弧边界验证 | **`200/200`** 随机象限圆弧通过 | 正确处理 4 个候选圆心与退化弧 |
| 自动化测试 | **`1,065` 项 Python 通过（`4` 跳过）** | 无隐式 `click` 依赖（严格仅需 `typer` + `pyyaml`）；`secret_scan` `review: 0` |
| 去重、统计与族召回（`C-9`/`C-3`） | **`560` 资产合成语料 `100%`（`100/100`）族召回** | 保留规范标题与 NDA 隔离、短 `.s2p` 精准去重、`stats --by kind` 直列分组 |
| `failure_radar` 与 Mission C v5b（5D EM） | **构建缓存 `182–242×`（查询 `7.0–8.8 ms`）** | 七态分离、无耦合 `band_hz -> df.band`；**`advisory_only`**（`B=12 C vs C0 +0.37 dB, p=0.414`；`B=20 +0.33 dB, p=0.129`） |
| 真实杂乱目录冷扫描（`--fast`） | **`139.30 s`**（原 `274.29 s`，快 **`1.97×`**） | `0` 报错，库大小 `25.43 MB`，`203` 波形，`635` 字段 |
| 本地网页界面（`dkb serve`） | 完全离线、深浅双主题、中英双语 | 内置 6 步引导、术语表与只读连接池 |

---

## 6. 做对了什么，以及踩过的坑和失败的方案

### 6.1 实测证明好用且值得坚持的做法
1. **简单可靠的确定性检索为核心**：找器件型号、基板厚度、公差和历史曲线时，SQLite WAL + FTS5 + `BM25F` + 单位/公式统一化，比强上大模型和向量库更准、更轻，而且断网即用。
2. **默认只给 AI 露 7 个常用工具**：省掉大半上下文开销，AI 选错工具的概率也明显下降。
3. **在汇总之前就排除保密目录**：同时堵住了统计信息间接泄密和 `top_k` 结果被挤空两个坑。
4. **把“参考统计”和“仿真结果”分开标**：所有范围、敏感度和建议都带 `derived=True` 与 `not_a_solver_result=True`，免得下游脚本误拿它当真值。

### 6.2 失败与被证伪的做法复盘

| 当时试过的失败 / 证伪做法 | 实际出了什么问题 | 后来换成的做法 |
| :--- | :--- | :--- |
| 强制安装稠密向量库和 LLM 运行时 | 离线包臃肿、容易触发外网下载，而且精确型号反而经常搜不准 | 改用 2 依赖 SQLite + `BM25F` 核心，可选装本地 ONNX 向量包 |
| 一上来把全部 `29` 个 MCP 工具塞给 AI | 提示词预算浪费严重，AI 经常挑错功能相似的工具 | 默认 `compact`（`7` 个），需要时用 `--profile full` 启用全部 `29` 个 |
| 算完统计汇总之后再过滤 NDA 数据 | 汇总数字仍然可能泄露保密边界，而且容易把公开结果挤没 | 在聚合和排序之前就直接排除 `roots.nda = 1` |
| 按行顺序抽 PDF，且 `[docs]` 漏写了 `pypdfium2` | 双栏表格错行、`ε_r/S_11` 下标劈裂，单装 `.[docs]` 默默降成 L0 | 改用分栏顺序、下标合并、无竖线表识别，并补齐 `pypdfium2>=4` |
| 只用起止点算 Gerber 圆弧框、双遍读 IPC-2581 | `G74` 圆弧外框严重偏小；`48 MB` XML 内存翻倍 | 精确算 4 候选圆心极值；合并成单遍读取（`318 -> 116` 行） |
| 放行零重叠波形结果、跨单位直接比冲突 | 波形搜索里塞满无关频段曲线；不同指标被误报成“数据冲突” | 默认过滤零重叠曲线；按（指标名、单位）分桶后再比对冲突 |

---

## 7. 当前状态、客观边界与延伸阅读

- **项目状态（`v0.16.1` 功能完备封板，维护模式）**：作为本地只读的射频工程资料库，日常检索、波形对比、制造文件整理、`design_kb.analyzers` 分析插件和故障闭环保密隔离都已经去伪存真且稳定。后续基本不再加新功能，只做 Bug 修复与兼容性维护。
- **客观边界**：纯规则 PDF 解析（`pdfplumber` + 细横线和图题锚定）适合规整的原生矢量表格，碰到扫描件、截图表格或复杂多层合并单元格会力不从心；有重度文献表格抽取需求时，直接启用仓内预留的可选 `docling` 后端即可。
- **不代替仿真器，也不下健康判决**：`rfauto-kb` 不算电磁场，也不判 S 参数合不合格（`hygiene-audit` 明确标 `is_health_verdict=False`）；物理无源/互易检查请交给 `rfauto-contract`。
- **零默认外联**：不上传云端、不自动下载模型权重、不反向 `import rfauto`；作为插件被挂载时只以 `?mode=ro` 只读打开数据库。
- **延伸阅读**：[`architecture.md`](architecture.md) · [`search.md`](search.md) · [`connectors.md`](connectors.md) · [`privacy.md`](privacy.md) · [`mcp.md`](mcp.md)。
