<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/rfauto-ecosystem-zh-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="assets/rfauto-ecosystem-zh-light.svg" />
    <img alt="RFAuto 开源家族关系图" src="assets/rfauto-ecosystem-zh-light.svg" width="100%" />
  </picture>
</p>

<h1 align="center">rfauto-kb (<code>design-kb</code>)</h1>
<p align="center"><sub>仓库：<code>rfauto-kb</code> · 包名：<code>design-kb</code> · 导入：<code>design_kb</code> · CLI：<code>dkb</code></sub></p>

<p align="center">
  <img alt="License: Apache-2.0" src="https://img.shields.io/badge/License-Apache--2.0-0D9488?style=flat-square" />
  <img alt="Python 3.11+" src="https://img.shields.io/badge/Python-3.11%2B-334155?style=flat-square" />
  <img alt="RFAuto Ecosystem" src="https://img.shields.io/badge/RFAuto-Offline%20Library-0D9488?style=flat-square" />
  <img alt="100% Standalone" src="https://img.shields.io/badge/100%25-Standalone-0D9488?style=flat-square" />
  <img alt="状态: 功能完备封板 v0.16.1" src="https://img.shields.io/badge/Status-Feature--Complete%20(v0.16.1)-0D9488?style=flat-square" />
</p>

<p align="center">
  <strong>技术说明：</strong> <a href="docs/TECHNICAL_OVERVIEW_zh.md">图文技术指南（流程 · 截图 · 踩坑复盘）</a> · <a href="docs/TECHNICAL_OVERVIEW.md">Technical Guide (EN)</a> · <a href="AGENTS.md">AGENTS.md</a> · <a href="llms.txt">llms.txt</a>
</p>

<p align="center"><a href="README.md">English</a> | 简体中文</p>

> **项目状态 — 功能完备封板（`v0.16.1`，维护模式）：** 核心功能已经开发完毕并在真实的杂乱工程目录上跑通验证——包括 `41` 类免许可只读解析器、单文件 SQLite WAL + FTS5 索引（Schema `v17`）、`6` 个可扩展的 `design_kb.analyzers` 射频工程记忆分析插件、中英同义词混合搜索、按 S 参数曲线找相似设计、故障闭环保密（NDA）目录隔离、`dkb scan --fast` 极速扫描、PCB 制造文件支持（`IPC-2581` / `Gerber` / `Excellon` / `ODB++`）以及按需展开的 MCP 工具（默认 `7` 个 / 完整 `29` 个）。后续基本不再加新功能，只修 Bug 和兼容新格式；如果经常要解析扫描件或截图表格 PDF，可直接启用仓里预留的可选 `docling` 后端。可以先看 [中文图文技术指南](docs/TECHNICAL_OVERVIEW_zh.md)、[英文技术指南](docs/TECHNICAL_OVERVIEW.md)、[架构说明](docs/architecture.md)、[检索说明](docs/search.md) 或 [隐私边界](docs/privacy.md)。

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
- **单个 SQLite 文件搞定**：核心只依赖 `typer` 和 `pyyaml` 两个包，使用 SQLite WAL + FTS5（Schema `v17`），按 L0–L4 五级深度能读多少存多少。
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
pip install design_kb-0.16.1-py3-none-any.whl

# 方式 B：解压 GitHub 源码压缩包（ZIP/tar.gz）后直接安装
pip install .                          # 或：pip install ".[mcp]" / ".[docs,ocr]"

# 方式 C：克隆仓库本地安装
git clone https://github.com/geer1895/rfauto-kb.git
cd rfauto-kb
pip install -e "."                     # 核心功能：目录索引、全文与参数筛选、波形匹配、参考范围
pip install -e ".[mcp]"                # + MCP 服务（默认 7 个常用工具，完整 29 个）
pip install -e ".[docs,ocr]"           # + PDF/Office/HTML/EPUB 与本地 OCR
pip install -e ".[all]"                # 全部宽松协议可选依赖（不需要 AEDT 许可）
```

要求 Python 3.11+，运行时不会自动下载任何模型权重。与其他 RFAuto 家族项目装在一起时，通过标准 `.rfpack.zip` / JSON 文件或可选 entry point 配合即可，无需硬性跨仓依赖。

## 快速上手

```bash
dkb doctor
dkb demo
dkb --home dkb-demo-library search "isolation resistor"
dkb --home dkb-demo-library prior wilkinson_power_divider --json
dkb --home dkb-demo-library analyze list --json
dkb --home dkb-demo-library analyze run worked_case --template wilkinson_power_divider --json
dkb --home dkb-demo-library wave-search --f-min 2.3 --f-max 2.5 --s11-max -15 --json
dkb --home dkb-demo-library serve --port 8780
# 索引你自己的本地目录（root add 需依次传 <name> <path>）：
dkb --home my-lib init
dkb --home my-lib root add my_runs ./runs
dkb --home my-lib scan --fast
```

> 记得始终把 `--home <library_dir>` 写在子命令**前面**。

## `v0.16.0` 重点更新

- **首跑体验与缺失扩展提示（`scan` / `doctor` / `coverage` / `demo`）**：在 `design_kb.connectors` 中统一探测可选依赖（`docs`/`ocr`/`mcp`/`data`/`vectors`/`ann`/`gds`/`docling`/`ansys`），给出仅 GitHub 分发的安装命令；在 Python 3.13+ 明确告警 `rapidocr-onnxruntime` 上游限制（`python_version<'3.13'`）；`dkb coverage` 区分 `missing_extra`（缺可选依赖）与 `no_connector_yet`（无连接器）；`dkb demo` 明确说明跳过用例原因；在 `README*` 与 `dkb --help` 顶部说清四名对应关系（`rfauto-kb` / `design-kb` / `design_kb` / `dkb`）。
- **检索去噪与运行健壮性**：从 `catalog`/`ads`/`cad`/`images`/`ipc2581` 主 FTS 文本中移除邻近文件名 `*rec.siblings`（保留 `fields["siblings"]` 元数据），避免损坏或无关文件借邻居文件名获得 `1.0` 覆盖率；`dkb serve` 对 `/favicon.ico` 返回 `204 No Content`；`pipeline.py::Ingestor.scan` 新增 `SIGINT`/`SIGTERM` 优雅停止并执行 `PRAGMA wal_checkpoint(TRUNCATE)` 后恢复原信号处理器；同步 `docs/mcp.md` 全部 `29` 个完整 / `7` 个精简 MCP 工具。
- **继承自 `v0.15.1` 后的加固（`17b7a5c` / `3c0bd95` / `710c54d`）**：统一 `_OFFICE_XML_LOCK` 与 DOCX/PPTX/XLSX 单形状/部件/表级故障隔离、`.jp2`/`.j2k` 与 `80 MP` 图像头上限、`hygiene-audit` 按 `asset_id ASC` 确定性分页、零表结构变更 `exact_file_duplicates`（默认排除 `nda=1`）、派生 `solver`/`fidelity_tier`（`contract_verified=None`），以及 `N-6` `is_contract_untrusted_for_prior()` 覆盖全部 **9 个调用点（7 个模块 / 8 个函数）**。
- **此前 `v0.15.1` 安全加固**：统一 `design_kb.nda` 规范化函数封堵 Windows 扩展路径（`\\?\`、`//?/`、`\\?\UNC\`、`\\.\`）与 `file://` 绕过、有界显式栈 SVG 遍历、6 个分析插件严格有限数值与禁 `bool` 校验、`allow_fake=False` 过滤 `solver == 'fake'` 及兼容干净 `typer 0.29+`。
- **精简架构演进（`v0.11.0` – `v0.14.1`）**：SQLite Schema 升级至 `v17`（清理 14 张历史幽灵表），收敛至 `49` 个顶层非下划线核心模块与 `compact 7 / full 29` MCP 工具；新增多端口功分器/耦合器端口角色识别（`detect_port_roles` / `align_port_channels`）、GB18030 Touchstone 回退与 `.cti`/`.mdf` 抽取。

<details>
<summary><b>展开查看历史版本摘要（`v0.2.0` – `v0.10.4`）</b></summary>

- **`v0.10.0` – `v0.10.4`**：杂乱目录扫描加速（跳过 `*.aedtresults`/`.vscode`/`.idea`，`STATIC_MAX_MB=128`，区分 TypeScript 与 Touchstone `.ts`）、新增 `dkb scan --fast`、单遍 `IPC-2581`/Gerber 圆弧/Excellon/ODB++ 解析、线性功率域波形自查询一致性、主极点优先排序、`dkb --version` 及 Windows 非 ASCII 路径加固（`v0.11`–`v0.13` 瘦身前为 Schema `v15` / `full 56` MCP 工具）。
- **`v0.9.0`**：支持 `.rfpack.zip` 里的 Load-Pull 回执、端口列表和梯度排行；提取 PCB 板材数值（`er`/`tan_delta`/`h_mm`）与 `IPC-2581` 基础信息；支持带单位数值约束筛选、跨频段极零点归一化比较、微带恒定 `Z0` 线宽缩放以及留一频段评测。
- **`v0.8.0`**：新增频率/波长缩放波形匹配、Smith 圆图区域查询、失败历史参考（先排除 NDA）、器件对比矩阵、器件到板级关联查找与两次运行结果差异汇总，以及 BEIR 对齐的 `nDCG@10` 评测指标。
- **`v0.7.0`**：默认过滤零重叠带外波形结果；加固双栏 IEEE PDF 抽取（补齐 `pypdfium2>=4`、上下标合并、罗马数字三线表、基板/S 参数抽取）；补齐多格式目录评测基准。
- **`v0.6.0`**：加入 MAP-Elites 多样种子挑选、统一 NDA 排除、Kirschning–Jansen 毫米单位修正、`python -m design_kb` 入口及未初始化库扫描退出码 `2`。
- **`v0.3.0`**：新增脱敏且排除 NDA 的 SFT/DPO 轨迹导出；升级曲线图数字化提取器（网格抑制、多曲线分离与 Touchstone 导出）。
- **`v0.2.0`**：建立 `41` 类免许可连接器、Schema `v15`、75 组双语同义词与公式统一、离线双主题网页界面及 `compact 7 / full 56` MCP 工具体系。

完整逐条变更见 [CHANGELOG.md](CHANGELOG.md)。

</details>

## 可选模块与功能开关（9 项：6 默认开启，3 默认关闭）

全部 9 项内置功能开关都在 `design_kb.features` 中登记（不会隐式导入可选依赖），第三方也可以通过 `design_kb.plugins` entry point 挂载自定义模块。6 个射频工程记忆分析插件（`datasheet_compare`、`dimensionless`、`failure_radar`、`fidelity_bias`、`plot_digitizer`、`worked_case`）独立挂载于 `design_kb.analyzers` 插件槽（`dkb analyze list`）。

| Feature ID | 类别 | 默认状态 | 可选依赖 / CLI | 一句话用途 |
| :--- | :--- | :--- | :--- | :--- |
| `retrieval_xray` | retrieval | **开启** | — | 解释每条检索候选的得分拆解、融合排序与过滤原因。 |
| `sketch_search` | retrieval | **开启** | — | 支持基于目标掩膜草图检索相似的 S 参数曲线。 |
| `formula_normalizer` | retrieval | **开启** | — | 在词法索引前归一化射频公式、单位与符号表达。 |
| `mcp_token_budget` | automation | **开启** | — | 按调用方令牌预算自动压缩过大的 MCP 工具响应。 |
| `sibling_drilldown` | retrieval | **开启** | — | 从命中的摘要资产向下钻取同源高价值兄弟证据。 |
| `solver_convergence` | rf_brain | **开启** | — | 解析 HFSS 自适应网格迭代与 openEMS FDTD 能量衰减收敛遥测。 |
| `mineru_marker_parser` | parsing | 关闭 | `mineru\|marker` | 调用本地 MinerU 或 Marker 命令行解析复杂科技 PDF。 |
| `file_watcher` | automation | 关闭 | `watchdog` | 使用 watchdog 监听设计根目录以触发增量入库。 |
| `multi_lib_federation` | federation | 关闭 | — | 跨多个已挂载的本地 `design-kb` 库执行只读联邦查询。 |

管理开关的命令：

```bash
dkb --home <lib> features list
dkb --home <lib> features enable multi_lib_federation
dkb --home <lib> features disable retrieval_xray
```

也可以写进 `dkb.toml`（环境变量 `DKB_FEATURE_<ID>=1/0` 优先级更高）：

```toml
[features]
multi_lib_federation = true
retrieval_xray = false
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

更新日志：`v0.16.0` 新增共享可选依赖探测（统一接入 `doctor`/`coverage`/`scan`/`demo` 并提示 Python 3.13+ OCR 限制）、从主 FTS 文本移除邻近文件名 `*rec.siblings`（保留 `fields["siblings"]` 元数据）、`/favicon.ico` 返回 `204 No Content`、`pipeline.py` 优雅 `SIGINT`/`SIGTERM` WAL checkpoint、同步 `docs/mcp.md` 全部 `29`/`7` MCP 工具，并在顶部与 `dkb --help` 补充四名对照及 `N-6` `9` 个调用点说明。同时修复 3 个真实工程语料库验证问题：`dkb status` 直接透出 `exact_file_duplicates`、`dkb stats --by template` 回退关联 `design_facets.template`、`hygiene-audit --check-physics` 按 `fidelity_tier` 传递 `origin`（含严格 `WARN`/`detected_active` 门控与 `physics_audit_errors` 显式上报）。保留此前 `v0.15.1` 安全加固与 `v0.15.1` 后的 Office/图像/去重/可信度修复。不变量保持不变：Apache-2.0、核心依赖严格 2 个（`typer`、`pyyaml`）、Schema `v17`、`compact 7 / full 29` MCP 工具。目前版本 `v0.16.1`。
