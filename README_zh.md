<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/rfauto-ecosystem-zh-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="assets/rfauto-ecosystem-zh-light.svg" />
    <img alt="RFAuto 开源家族关系图" src="assets/rfauto-ecosystem-zh-light.svg" width="100%" />
  </picture>
</p>

<h1 align="center">rfauto-kb (<code>design-kb</code>)</h1>

<p align="center">
  <img alt="License: Apache-2.0" src="https://img.shields.io/badge/License-Apache--2.0-0D9488?style=flat-square" />
  <img alt="Python 3.11+" src="https://img.shields.io/badge/Python-3.11%2B-334155?style=flat-square" />
  <img alt="RFAuto Ecosystem" src="https://img.shields.io/badge/RFAuto-Offline%20Library-0D9488?style=flat-square" />
  <img alt="100% Standalone" src="https://img.shields.io/badge/100%25-Standalone-0D9488?style=flat-square" />
  <img alt="状态: 功能完备封板 v0.10.4" src="https://img.shields.io/badge/Status-Feature--Complete%20(v0.10.4)-0D9488?style=flat-square" />
</p>

<p align="center">
  <strong>技术说明：</strong> <a href="docs/TECHNICAL_OVERVIEW_zh.md">图文技术指南（流程 · 截图 · 踩坑复盘）</a> · <a href="docs/TECHNICAL_OVERVIEW.md">Technical Guide (EN)</a> · <a href="AGENTS.md">AGENTS.md</a> · <a href="llms.txt">llms.txt</a>
</p>

<p align="center"><a href="README.md">English</a> | 简体中文</p>

> **项目状态 — 功能完备封板（`v0.10.4`，维护模式）：** 核心功能已经开发完毕并在真实的杂乱工程目录上跑通验证——包括 `41` 类免许可只读解析器、单文件 SQLite 索引、中英同义词混合搜索、按 S 参数曲线找相似设计、保密（NDA）目录隔离、`dkb scan --fast` 极速扫描、PCB 制造文件支持（`IPC-2581` / `Gerber` / `Excellon` / `ODB++`）以及按需展开的 MCP 工具（默认 `7` 个 / 完整 `56` 个）。后续基本不再加新功能，只修 Bug 和兼容新格式；如果经常要解析扫描件或截图表格 PDF，可直接启用仓里预留的可选 `docling` 后端。可以先看 [中文图文技术指南](docs/TECHNICAL_OVERVIEW_zh.md)、[英文技术指南](docs/TECHNICAL_OVERVIEW.md)、[架构说明](docs/architecture.md)、[检索说明](docs/search.md) 或 [隐私边界](docs/privacy.md)。

## 30 秒看懂：它是干什么的？

可以把 **`rfauto-kb`** 当成**放在自己电脑里的射频老工程资料库**：把以前做过的工程记录、S 参数扫频、双栏论文 PDF、器件手册和设计笔记整理成一个本地可搜索的库，搜完直接告诉你答案在哪个文件、哪一节，默认断网就能用，不改动你的原始文件。

> **无需安装全家桶。** 本仓库属于 **RFAuto** 开源家族，**100% 独立可用**，没有 `import rfauto` 依赖。仓库名 `rfauto-kb` · Python 包名 `design-kb` · 导入名 `design_kb` · 命令行 `dkb`。

### 在 RFAuto 家族里的分工

| 仓库 / 包名 | 负责哪一块 | 一句话说明 | 能否单独安装 |
| :--- | :--- | :--- | :--- |
| `rfauto` | 流程编排 | 串起 AI 助手、自动优化与仿真器调度 | 可选宿主 |
| **`rfauto-kb`**（`design-kb`） | **本地资料库** | **👉 本仓库** — 把老工程、论文和数据手册整理成离线可搜的库 | **可以（`MCP / JSON`）** |
| `rfauto-contract`（`rf-contract`） | 检查与把关 | 算物理极限、查 `.sNp` 毛病、核对指标与加工文件 | 可以（零求解器、零大模型） |
| `rfauto-helm` | 电磁计算 | 开源频域麦克斯韦/亥姆霍兹加速引擎 | 可以（零大模型） |

- 想管 **本地离线历史工程资料与设计参考** → 装 `rfauto-kb` *（本仓库）*。
- 想搭 **自动设计与仿真调度闭环** → 装 `rfauto`。
- 想做 **S 参数体检、CI 门禁与物理极限预审** → 装 `rfauto-contract`。
- 想用 **开源高速频域电磁扫频引擎** → 装 `rfauto-helm`。

> **交给 AI 编程助手使用？** 请让它先读 [AGENTS.md](AGENTS.md)、[skills/rfauto-kb/SKILL.md](skills/rfauto-kb/SKILL.md) 和 [llms.txt](llms.txt)，里面有命令速查表、退出码含义和注意事项。

---

## 主要能力一览

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/kb-architecture-zh-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="assets/kb-architecture-zh-light.svg" />
    <img alt="rfauto-kb 总体结构图" src="assets/kb-architecture-zh-light.svg" width="100%" />
  </picture>
</p>

- **只读扫描与 41 类格式解析**：系统审计钩子锁住源目录只读不写，免许可读取 `.sNp`、静态 `.aedt`、KiCad / Gerber / Excellon / IPC-2581 / ODB++、双栏 IEEE PDF / Office 和 `.rfpack.zip` 求解包，自动跳过 `*.aedtresults` 和 `.vscode` 等缓存目录。
- **单个 SQLite 文件搞定**：核心只依赖 `typer` 和 `pyyaml` 两个包，使用 SQLite WAL + FTS5（Schema `v15`），按 L0–L4 五级深度能读多少存多少。
- **不用大模型也能搜得准**：`BM25F` 混合数值筛选、公式/单位统一、`75` 组中英射频同义词、按 S 参数曲线找相似设计（默认过滤带外无关结果），所有统计与参考范围均明确标明 `derived=True`、`not_a_solver_result=True`。
- **默认挡住保密（NDA）目录**：在汇总、波形检索、网页、导出和 MCP 之前直接排除标记为保密的目录，只有本机命令行显式加 `--include-nda` 才查看。
- **延伸阅读**：图文并茂的流程、隔离边界与踩坑复盘见 [技术指南](docs/TECHNICAL_OVERVIEW_zh.md)（完整设计见 [architecture.md](docs/architecture.md) 与 [privacy.md](docs/privacy.md)）。

---

## 本地网页界面一览（完全离线、中英双语）

用纯原生 ES 模块编写，不连任何外部 CDN，支持**深色仪器台**和**浅色工程纸**双主题切换、6 步新手引导和术语表。

<p align="center">
  <img alt="浅色主题下的资料库搜索界面" src="docs/images/ui-search-light.png" width="100%" />
</p>
<p align="center"><sub><b>① 搜资料（浅色）</b> — 输入关键词同时命中手册段落和器件手册，每条结果标清来自哪个文件和哪一节。</sub></p>

<p align="center">
  <img alt="深色主题下的 S 参数曲线检索与 Smith 圆图" src="docs/images/ui-curves-dark.png" width="100%" />
</p>
<p align="center"><sub><b>② 按曲线找老设计（深色）</b> — 按目标频段和回波损耗门限筛出历史 S 参数曲线，右侧直接对照 Smith 圆图。</sub></p>

<p align="center">
  <img alt="深色主题下的调参诊断界面" src="docs/images/ui-diagnose-dark.png" width="100%" />
</p>
<p align="center"><sub><b>③ 查调参规律（深色）</b> — 输入遇到的问题现象，自动串起历史诊断规则、参数敏感度和参考范围，并附带全部引文 ID。</sub></p>

---

## 安装方式（仅 GitHub 分发，不上 PyPI）

`design-kb` **永久不上传 PyPI**，只通过 GitHub 源码或 Release 资产（`.whl` / `.tar.gz`）安装。

```bash
# 方式 A：直接安装从 GitHub Release 下载的 wheel 包（离线开箱即用）
pip install design_kb-0.10.4-py3-none-any.whl

# 方式 B：解压 GitHub 源码压缩包（ZIP/tar.gz）后直接安装
pip install .                          # 或：pip install ".[mcp]" / ".[docs,ocr]"

# 方式 C：克隆仓库本地安装
git clone https://github.com/geer1895/rfauto-kb.git
cd rfauto-kb
pip install -e "."                     # 核心功能：目录索引、全文与参数筛选、波形匹配、参考范围
pip install -e ".[mcp]"                # + MCP 服务（默认 7 个常用工具，可展开到 56 个）
pip install -e ".[docs,ocr]"           # + PDF/Office/HTML/EPUB 与本地 OCR
pip install -e ".[all]"                # 全部宽松协议可选依赖（不需要 AEDT 许可）
```

要求 Python 3.11+，运行时不会自动下载任何模型权重。与其他 RFAuto 家族项目装在一起时，通过标准 `.rfpack.zip` / JSON 文件或可选 entry point 配合即可，无需硬性跨仓依赖。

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

> 记得始终把 `--home <library_dir>` 写在子命令**前面**。

## `v0.10.0` 重点更新

- **真实杂乱目录扫得更快更干净**：自动跳过 `*.aedtresults`、`*.hfssresults`、`*.maxwellresults`、`*.q3dresults` 以及 `.zcode`、`.cursor`、`.vscode`、`.idea` 等缓存和编辑器目录；静态 `.aedt` 读取上限提到 `128 MB`；能正确区分 TypeScript `.ts` 和 Touchstone 2.0 `.ts`。
- **新增 `dkb scan --fast`**：跳过耗时 OCR 加速冷扫描（默认配置不变），同时通过命令行懒加载缩短启动时间。
- **PDF 表格与保密隔离加固**：补充细横线和图题锚定表格提取；把保密（NDA）默认排除贯穿到全部波形检索入口，只在本机命令行提供 `--include-nda`（禁止与 `--attach-lib` 联用）并在零命中时给出提示；自动折叠压缩包里的完全重复副本。
- **PCB/CAM 制造文件解析更准**：`IPC-2581` 合并为单遍解析并提取受控阻抗规则；修好 Gerber 圆弧外包框、补齐孔径毫米宽度和填充区统计；补充 Excellon 孔径、槽孔和盲埋/背钻层跨；免解压读取 ODB++ `matrix` 文件列表；不同时间记录的数值冲突按（指标名、单位）分桶避免误报。
- **参考种子与打包**：支持导出带出处的 `dkb prior --format schematic-seed`；sdist 补齐 `llms.txt`，并将双语 README 和技术指南重写为通俗易懂的工程语言，补充流程示意图与界面截图。

<details>
<summary><b>展开查看历史版本摘要（`v0.2.0` – `v0.9.0`）</b></summary>

- **`v0.9.0`**：支持 `.rfpack.zip` 里的 Load-Pull 回执、端口列表和梯度排行；提取 PCB 板材数值（`er`/`tan_delta`/`h_mm`）与 `IPC-2581` 基础信息；支持带单位数值约束筛选、跨频段极零点归一化比较、微带恒定 `Z0` 线宽缩放以及留一频段评测。
- **`v0.8.0`**：新增频率/波长缩放波形匹配、Smith 圆图区域查询、失败历史参考（先排除 NDA）、器件对比矩阵、器件到板级关联查找与两次运行结果差异汇总，以及 BEIR 对齐的 `nDCG@10` 评测指标。
- **`v0.7.0`**：默认过滤零重叠带外波形结果；加固双栏 IEEE PDF 抽取（补齐 `pypdfium2>=4`、上下标合并、罗马数字三线表、基板/S 参数抽取）；补齐多格式目录评测基准。
- **`v0.6.0`**：加入 MAP-Elites 多样种子挑选、统一 NDA 排除、Kirschning–Jansen 毫米单位修正、`python -m design_kb` 入口及未初始化库扫描退出码 `2`。
- **`v0.3.0`**：新增脱敏且排除 NDA 的 SFT/DPO 轨迹导出；升级曲线图数字化提取器（网格抑制、多曲线分离与 Touchstone 导出）。
- **`v0.2.0`**：建立 `41` 类免许可连接器、Schema `v15`、75 组双语同义词与公式统一、离线双主题网页界面及 `compact 7 / full 56` MCP 工具体系。

完整逐条变更见 [CHANGELOG.md](CHANGELOG.md)。

</details>

## 可选模块与功能开关（30 项：20 默认开启，10 默认关闭）

全部 30 项内置功能都在 `design_kb.features` 中登记（不会隐式导入可选依赖），第三方也可以通过 `design_kb.plugins` entry point 挂载自定义模块。

| Feature ID | 类别 | 默认状态 | 可选依赖 / CLI | 一句话用途 |
| :--- | :--- | :--- | :--- | :--- |
| `retrieval_xray` | retrieval | **开启** | — | 说明每条搜索结果的得分来源和过滤原因。 |
| `tree_index` | retrieval | **开启** | — | 按层级为已扫描文件生成摘要树目录。 |
| `bitemporal_conflicts` | memory | **开启** | — | 对比不同时间记录的参数，标出前后矛盾的地方。 |
| `failure_radar` | rf_brain | **开启** | — | 归类以前失败的案例，跑相似仿真前提前提醒。 |
| `em_manifold` | rf_brain | **开启** | — | 按无量纲电磁参数范围查找相近设计。 |
| `knowledge_gap` | memory | **开启** | — | 看看哪些频段、板材或拓扑的资料还太少。 |
| `design_lineage` | memory | **开启** | — | 顺着模板、仿真运行、S 参数和笔记查来龙去脉。 |
| `auto_dossier` | automation | **开启** | — | 把参数、曲线和笔记汇总成带出处的整理稿。 |
| `pack_signing` | federation | **开启** | — | 给导出的 `.dkbpack` v2 资料包加完整性校验。 |
| `sketch_search` | retrieval | **开启** | — | 按手画或指定的目标掩膜找相似 S 参数曲线。 |
| `formula_normalizer` | retrieval | **开启** | — | 搜索前把公式、单位和常见写法统一起来。 |
| `robustness_atlas` | rf_brain | **开启** | — | 按历史记录看某个设计点附近参数稳不稳。 |
| `sparam_hygiene` | rf_brain | **开启** | — | 检查 S 参数文件的基础扫频和混模数据情况（不替代物理裁判）。 |
| `mcp_token_budget` | automation | **开启** | — | 当 MCP 返回内容太大时自动精简，避免撑爆上下文。 |
| `sibling_drilldown` | retrieval | **开启** | — | 从命中的摘要继续展开同目录里的关键原始文件。 |
| `solver_convergence` | rf_brain | **开启** | — | 读取 HFSS 网格迭代和 openEMS 能量衰减收敛记录。 |
| `datasheet_compare` | rf_brain | **开启** | — | 把已入库的器件数据手册规格并排对比。 |
| `orchestrator_manifest` | automation | **开启** | — | 提供工具清单、MCP 按需展开和仿真前简报。 |
| `trajectory_export` | automation | **开启** | — | 导出已脱敏且排除 NDA 的设计过程记录（JSONL）。 |
| `late_chunking` | retrieval | 关闭 | — | 在切段前保留上下文信息的延迟分块。 |
| `bge_m3_multi_head` | retrieval | 关闭 | `vectors` | 基于本地 ONNX BGE-M3 的可选语义检索。 |
| `visual_page_index` | multimodal | 关闭 | `ocr`, `pillow` | 给 PDF 和报告页面建图像块向量索引。 |
| `mineru_marker_parser` | parsing | 关闭 | `mineru\|marker` | 调用本地 MinerU 或 Marker 解析复杂论文 PDF。 |
| `plot_digitizer` | multimodal | 关闭 | `pillow` | 从截图曲线里重新读出 S 参数数据点。 |
| `bench_photo_diag` | multimodal | 关闭 | `pillow` | 结合设计笔记辅助查看实测台架和 PCB 照片。 |
| `file_watcher` | automation | 关闭 | `watchdog` | 监听目录变化并自动增量更新资料库。 |
| `raptor_llm_tree` | memory | 关闭 | — | 可选的大模型层级摘要生成。 |
| `multi_lib_federation` | federation | 关闭 | — | 同时只读查询多个挂载的本地资料库。 |
| `muvera_fde` | retrieval | 关闭 | — | 把多向量压缩成定长编码以加快近似查找。 |
| `rational_fingerprint` | rf_brain | **开启** | — | 从历史 S 参数里提取主极点、Q 值和零点特征。 |

管理开关的命令：

```bash
dkb --home <lib> features list
dkb --home <lib> features enable multi_lib_federation
dkb --home <lib> features disable raptor_llm_tree
```

也可以写进 `dkb.toml`（环境变量 `DKB_FEATURE_<ID>=1/0` 优先级更高）：

```toml
[features]
multi_lib_federation = true
auto_dossier = false
```

## 五级文件解析

| 级别 | 含义 | 示例 |
| :--- | :--- | :--- |
| L0 | 只登记信息 | 未识别的二进制网格：文件名、路径、大小、SHA-256 |
| L1 | 直接确定性解析 | Touchstone/CITIfile/MDIF、静态 `.aedt`、TAR/ZIP、CSV/表格、网表、KiCad/Gerber/GDS |
| L2 | 厂商工具读副本 | 通过 PyAEDT 读 `.aedt`/`.aedtz`（需显式开启） |
| L3 | 文档结构提取 | PDF/DOCX/PPTX/HTML/EPUB 的标题、表格、图注和页码 |
| L4 | 人工核准结果 | 在 `dkb review` 里逐条核对放行的抽取字段 |

完整连接器清单由代码自动生成，见 [docs/connectors.md](docs/connectors.md)。

## 隐私与安全边界

- 源工程目录严格**只读**：`dkb scan` 和 `dkb read` 默认开启文件写保护和子进程保护。
- 所有数据都存在你自己指定的本地目录（`--home` 或 `DKB_HOME`）里的单个 SQLite 文件中。
- 不上传遥测、不自动下载模型、网页界面不加载任何外部 CDN。
- `dkb export` 与 `dkb export-dataset` 强制排除 `roots.nda`，脱敏检查不通过直接拒绝写出。
- `dkb serve` 和 `dkb mcp --transport http` 默认只监听本机 `localhost`，并开启严格 CSP、`nosniff`、`DENY`、`no-referrer` 和 `no-store`。

## 许可证与文档导航

- **许可证**：Apache-2.0 —— 见 [LICENSE](LICENSE) 与 [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md)。
- **文档索引**：[docs/TECHNICAL_OVERVIEW_zh.md](docs/TECHNICAL_OVERVIEW_zh.md) · [docs/TECHNICAL_OVERVIEW.md](docs/TECHNICAL_OVERVIEW.md) · [AGENTS.md](AGENTS.md) · [llms.txt](llms.txt) · [docs/cli.md](docs/cli.md) · [docs/mcp.md](docs/mcp.md) · [docs/agents.md](docs/agents.md) · [docs/configuration.md](docs/configuration.md) · [docs/connectors.md](docs/connectors.md) · [docs/search.md](docs/search.md) · [docs/models.md](docs/models.md) · [docs/limits.md](docs/limits.md) · [CONTRIBUTING.md](CONTRIBUTING.md) · [SECURITY.md](SECURITY.md) · [CHANGELOG.md](CHANGELOG.md)。

## 更新日志

更新日志：本次更新了 `v0.10.4` 纯修复补丁版：补齐了 `dkb --version` / `-V` 立即返回（不创建 `dkb.sqlite3`）以及 `main()` 中非 UTF-8 终端输出 `reconfigure(errors="replace")` 保护，并针对 `wave-fingerprint` 与 `sparam-hygiene` 在打开 SQLite 前拦截目录与缺失 Touchstone/路径参数（退出码 `2`，零残留空库）；优化了 `wave-fingerprint` 极点排序（`S21` 优先低插损真实通带峰值、`S11` 优先最深反射谷，避免阻带伪峰排前）以及缓存特征复用条件（仅在 `port_pair == (2, 1)` 且模式匹配时复用并按请求截断），同时将过时的 `'add-root'` 提示修正为 `'dkb --home ... root add <name> <path>'`，为 `scan`、`root add`/`remove`、`coverage`、`library_coverage`、`read`、`watch`、空参数 `wave-search` 与目录曲率加载补充了可复制的操作提示；以及对于 Windows 中文/非 ASCII 路径兼容（`pdfium.PdfDocument` 改用二进制流 `autoclose=True`、`mineru`/`marker` 拷贝至 ASCII `input.pdf`、`decode_touchstone_bytes` 先严格 UTF-8 再回退 `latin-1`、Windows 下 `gdstk.read_oas` 先拷贝 ASCII 临时文件、VNA CSV 在 `utf-8-sig` 失败后先试 `gb18030` 再回退 `latin-1`，以及 `ansys`/`cad`/`pcb_exchange` 复用 `_decode_zip_member_name`）实现了更改。保持 Schema `v15`、仅 2 个核心依赖、MCP 默认 `7` 个 / 完整 `56` 个工具以及 `87` 个顶层模块不变。目前版本 v0.10.4。
