# rfauto-kb

**本地优先、插件式的工程设计文件知识库。**
指向你的设计、仿真、数据手册、书、网表、测量、CAD 和板图文件夹。它会登记
每一个文件，在不需要厂商软件的前提下读懂能读的部分，并且回答问题时会给出
回到原文件的出处。什么都不会发出去：库、检索索引和所有副产物都只存在你机
器上的一个文件夹里。

为与 rfauto 配合而做，也可以完全单独使用。

原名 design-kb。仓库名是 rfauto-kb，Python 包名是 design-kb，命令是 dkb。

[English](README.md) | 简体中文

---

## 为什么做这个

> 在rfauto项目的开发过程中，我注意到了一件事情，对于本地模型来说，其设计能力是略微落后于最顶尖的开源模型的，而提高能力的办法，则在于清晰的“示例”给出。在一些测试和设计中，我发现对于给出“明确案例”的本地模型，可以有效的提升其设计能力。因此，我萌发了这个念头，如何将本地的知识运用起来，更有效的提升本地模型的设计能力？由于射频类正好缺乏一些rag知识库的开源项目，我因此抛砖引玉，开发了这个。希望可以帮到一些想要进行本地资料整理，或者在不能使用联网模型的情况下，使用本地模型开发设计的人。本项目正好可以和rfauto一起结合使用，当然，也可以单独使用

## 它是什么，不是什么

**它是** 一层建在你已有文件之上的索引与检索：只读扫描，把文件切成可检索的
**资产**（一段正文、一张表、一张图、一次设计运行、一条规则），再通过命令行、
本地网页和 MCP 服务器把这些资产交出去。每条答案都写明它来自哪个文件、文件
里的哪个位置。

**它不是** 物理引擎，也不是自动布线器。它不自己产生设计数值，只整理和检索
已经记录下来的内容，并把工具给出的结论**作为工具的结论**转述。沿途派生出
来的值（计数、极值、范围）会标注为“派生”。

## 两条命令看到效果

```bash
pip install "design-kb[docs,ocr]"
dkb demo
```

`dkb demo` 写出 20 个合成样例文件，把它们索引进一个属于演示自己的库，然后
对着结果给一套检索题打分——笔记本上大约四秒。你自己的库不会被碰。

```text
wrote 20 sample files into dkb-demo
library: dkb-demo-library
scan: 19 seen, 19 read, 0 empty, 0 unreadable, 0 failed, in 1.44 s
  1  passed  rank 1  isolation resistor placement
  ...
 20  passed  rank 1  load_s2p function

recall@5 1.00 (20 of 20 scored, 0 skipped)  mrr 1.00  passed (mark 0.9)
```

然后问它点东西：

```bash
dkb --home dkb-demo-library search "isolation resistor"
dkb --home dkb-demo-library context "WD-2242 divider @2.4GHz"
dkb --home dkb-demo-library serve --port 8765    # http://localhost:8765
```

![检索，墨主题](docs/images/ui-search-dark.png)

## 你能得到什么

- **每个文件的五级理解。** 只登记（L0）→ 格式解析（L1）→ 厂商工具在副本上读
  （L2）→ 带页码的文档结构（L3）→ 人工核准的模型输出（L4）。
- **不需要模型也能搜。** 中英文、数字的全文检索，先按“命中了问题里几个词”
  排序，缺一个词也不会一无所获；每条命中都报出自己的覆盖率。任意 JSON 字段
  都能做结构化过滤。
- **可选本地向量与重排。** 本地 ONNX 编码器和交叉编码重排器（我们的测试里用
  `bge-m3-int8` 与 `bge-reranker-v2-m3-int8`）接入同一套检索：词与向量候选
  融合后重排。全程离线，跑在 CPU 上。
- **同一段文字的副本折叠。** 数据湖里同一份文档常有好多份。近重复扫描找出谁
  是谁的副本，选一份作代表，检索时其余副本折在它背后；不删除任何东西。
- **设计记忆。** 先验包（这一族参数实际在什么范围里成功过）、上下文包、按记录
  规则串起来的调参诊断、按指标找设计、记录点的帕累托前沿、向其它频段/基板的
  一阶迁移，以及无泄漏的训练集导出。
- **引文先核验的笔记。** 学到的东西要带逐字引文才能入库，先核对；模型的笔记
  要等人审；被后续发现推翻的笔记标记为“已被取代”，从不删除。
- **源目录只读。** 扫描只以读方式打开源目录；扫描期间本进程被禁止往这些目录
  里写。中断再跑是安全的；一个坏文件不会中断扫描。
- **三种前端，一个库。** 命令行 `dkb`、带 RF 图表（曲线、史密斯圆图、帕累托）
  的本地网页、以及给 IDE 和代理用的 18 个工具的 MCP 服务器。

## 为什么用知识库，而不是更长的提示词

这个项目的前提很窄：本地模型缺的不是词，是**对的例子**。在我们自己的测试中，
结合了本地知识库的模型，设计出来的结果好于直接对模型进行提示、或者把一堆文档
直接喂给它；而且在同样的上下文预算下，模型的知识面在用了本项目之后更广——因为
预算花在了真正相关的段落上，而不是碰巧塞得进去的内容。

起作用的是三件事：

- **检索把上下文收窄到证据。** 模型看到的是回答这个问题所需的段落，每段都带着
  文件、位置和资产 id，而不是一段长提示词加一个它读不完的文件夹。
- **副本不再挤占窗口。** 同一份文字的多份拷贝折在一个位置，几个镜像目录不会把
  上下文吃光。
- **库里不只放文字，还放设计记忆。** 先验、记录过的上下界、诊断规则和帕累托
  前沿，给模型的是真正做过、测过的数，并带出处，而不是听起来合理的值。

仓库自动衡量的是**检索质量**，不是文笔。在一个私有的、16.5 万资产的真实工程
文件库上：

| 指标 | 结果 |
|---|---|
| 32 道真实文件题的 recall@5 | **0.9688**（31/32） |
| 同一评测集的 MRR / nDCG@5 | **0.8198** / **0.8571** |
| 22 题合成样例集的 recall@5 / MRR | **1.0000** / **0.8788** |
| 折叠到一个命中背后的重复资产 | 43,318 个，9,602 簇 |
| 设计任务集，引文核验 | **100%**（合成库） |

同一模型在“裸提示词 / 一堆文档 / 本知识库”三种条件下的受控 A/B，还没有进入
自动测试：它需要一个固定的本地端点。上表衡量的是本项目负责的那一半——正确的
证据有没有摆到模型面前，并且带着可核对的出处。

## 第一次接触 RAG？先读这一段

RAG（检索增强生成）是个很朴素的想法：在模型回答之前，先把**你的**文档里最
相关的几段递给它，让答案扎在你的材料上，而不是只靠模型记忆。要做到这一点，
文档得先建索引：

1. **扫描**——遍历文件夹，登记每个文件，绝不修改。
2. **读取**——连接器把每种格式变成文本和字段（PDF 变成页和标题，S 参数文件
   变成端口和曲线）。
3. **资产**——文本被切成可检索单元，并留下回到文件、行/页的指针。
4. **检索**——问题先用词匹配（精确、稳、离线），可选再用向量匹配（语义、
   跨语言），然后重排。
5. **带引文回答**——返回的东西都能追溯到出处，引文可以逐字核对。

design-kb 做第 1–4 步，再加一个给第 5 步用的引文核验器。它自己不生成文字：
生成是你通过 MCP 接进来的模型的事。

## 工作原理

```mermaid
flowchart LR
  A["你的文件夹<br/>（只读）"] -->|扫描、续跑、写保护| B["连接器<br/>33 种内置格式"]
  B --> C["资产 + FTS5 + 向量<br/>一个 SQLite 库"]
  C --> D["检索<br/>词 + 向量 + 重排<br/>副本折叠"]
  C --> E["工具<br/>先验 · 诊断 · 找设计<br/>帕累托 · 核验 · 图谱"]
  D --> F["命令行 · 网页 · MCP"]
  E --> F
```

### 五级理解

| 级别 | 含义 | 例子 |
|---|---|---|
| L0 | 只登记 | 一个 `.vtu` 网格：名字、大小、哈希 |
| L1 | 连接器解析 | Touchstone 文件变成端口、点数、S 参数 |
| L2 | 厂商工具在副本上读 | 通过 PyAEDT 读 Ansys 工程 |
| L3 | 文档结构 | 标题、表格、图，带页码 |
| L4 | 人工核准的模型输出 | 人审过的图注或字段抽取 |

没有连接器的格式照样登记（L0），按名字和路径可搜；`dkb coverage` 会告诉你
哪些被读懂了、哪些还只是登记。

### 开箱即读的格式

33 个连接器，全部感知可选依赖——某个连接器的依赖没装，它就退到一边，文件回
落到目录登记。

| 族 | 格式 |
|---|---|
| 文档 | PDF（页、标题、表格、图；扫描页走 OCR）、Word、PowerPoint、Excel、旧版 Office（经 LibreOffice）、HTML、EPUB、纯文本、Markdown |
| 射频与 EDA | Touchstone 1.x/2.0、CITIfile、MDIF、SPICE 网表、Verilog/SystemVerilog/VHDL、约束边车、KiCad 与 Eagle 板图、Gerber、Excellon、IPC-D-356、ODB++、GDSII（OASIS 需 `gdstk`） |
| 数据 | CSV/TSV 表格、NPY/NPZ、HDF5、MAT、Parquet、带派生摘要的数组 |
| CAD 与图片 | DXF、STEP、STL、SVG、位图、Ansys 工程（副本上走 PyAEDT） |
| 结构 | ZIP 逐成员展开；带触发文件的文件夹可由一个连接器整体认领 |

连接器表由注册表生成：[`docs/connectors.md`](docs/connectors.md)。自己写一
个连接器只要一个文件、一个 `extract` 方法——见
[`docs/writing-a-connector.md`](docs/writing-a-connector.md)。

### 排序，如实说

词检索先按覆盖了问题里几个词排序，再按 bm25；每条命中写明覆盖率，
`--min-coverage 1` 要求每个词都在。配置了向量之后，两路候选融合、副本折叠成
一个命中、重排器再对候选池重新打分。阈值和方法写清楚在
[`docs/search.md`](docs/search.md)，包括它在哪儿弱。

在一个私有的 16.5 万资产库上量过（这些是聚合数字，不含内容）：32 道真实文件
题，全栈 recall@5 0.9688、MRR 0.8198；22 道合成文档题 1.0000、0.8788。
`dkb eval` 可以复现这类数字，报告 nDCG@k、MAP 和延迟分位；`dkb eval --diff`
对比两份保存的报告。

### 副本，以及折叠改变了什么

在那个库上，43,318 个资产被认定为另一个的副本（9,602 簇）——镜像文件夹和重
新生成的文档。执行 `dkb dedup mark` 之后，检索把每簇当一个候选，其余副本列
在命中上，嵌入默认跳过它们。不折叠的话，32 道评测题里有三道会输给挤满页面的
重复段落。

### 可选的模型层

运行时不会下载任何模型，不配置就不会向外发请求。有两个地方可以接本地模型：
一对用于检索的句嵌入/重排模型（放在磁盘上的 ONNX 文件夹），以及一个
OpenAI 兼容端点，用于图注、字段抽取和笔记。模型的输出先进入待审队列；抽出
来的字段只有在原文里逐字找到引文时才保留。

## 网页导览

`dkb serve` 是一个只读的本地页面，默认只绑回环地址。两套完整主题——墨（深
色）与纸（浅色）——在头部切换并被记住；换主题时图表即时重绘。每个标签页开头
都有一句话的引入和可展开的术语解释，头部还有一个术语表。

| 纸主题 | 曲线与史密斯圆图 |
|---|---|
| ![检索，纸主题](docs/images/ui-search-light.png) | ![S 参数](docs/images/ui-curves-dark.png) |

**曲线。** 从库里挑 S 参数资产，画出每个记录参数的 dB 幅频曲线，标注目标频带
和 −10 dB 参考线，旁边是 S11 的史密斯圆图轨迹。只有幅度没有相位的文件会写
明为什么圆图是空的。

**权衡 (Pareto)。** 选一个模板族和两三个目标；记录点里在前沿上的亮色，被支配
的暗色，点开某个点能看到它背后的资产。

![帕累托前沿](docs/images/ui-pareto-dark.png)

**先验包。** 对一个模板族，给出“实际记录过的点”推出的推荐搜索框——默认
IQR，可选 min–max——下面列出各个历史点。

![先验包](docs/images/ui-prior-dark.png)

**调参诊断。** 描述现象；记录的规则、参数敏感度和先验范围串成一份建议，引文
可以一键核验。

![调参诊断](docs/images/ui-diagnose-dark.png)

**术语表。** 新手会遇到的每个词——资产、根、L0–L4、派生、证据等级、覆盖率、
副本折叠、引文核验——都在一个对话框里。

![术语表](docs/images/ui-glossary-dark.png)

## 和 rfauto 一起用

[rfauto](https://github.com/geer1895/rfauto) 是一个独立开发的调参工具。
design-kb 自带三个读取 rfauto 产出的连接器——运行目录、结构化知识文件、评估
点——所以一个库可以把项目的调参历史和它的数据手册、测量放在一起。两个项目
互相独立：design-kb 不 import rfauto，也不捆绑它；所有和 rfauto 有关的功能在
你把这类文件夹登记为根之前都是关的。

登记了一个运行目录之后就能：

```bash
dkb prior wilkinson_power_divider --f0 2.4      # 这一族实际在哪儿成功过
dkb diagnose "S11 谐振频率偏高" --template wilkinson_power_divider
dkb find-design --band 2.3 2.5 --s11-max -15
dkb pareto wilkinson_power_divider --objective il_db:min --objective s11_db:min
```

格式契约和完整例子在 [`docs/rfauto.md`](docs/rfauto.md)，热启动基准协议在
[`docs/benchmarks.md`](docs/benchmarks.md)。

## 作为代理的工具（MCP）

```bash
dkb mcp                                   # stdio，给 IDE 或代理
dkb mcp --transport http --port 8765      # streamable HTTP，默认只绑回环
```

18 个工具覆盖检索、上下文包、先验、诊断、按指标找设计、对比、帕累托、统计、
覆盖率、图谱、笔记和引文核验。每个工具都有输出 schema；协议和客户端片段在
[`docs/mcp.md`](docs/mcp.md)。

## 在 Codex、Claude Code、Cursor、Gemini CLI 里使用

任何支持 MCP 的 harness 都能挂上 design-kb：代理可以搜索你的文件、打开命中、
取用记录下来的先验与诊断，并让自己的引文被逐字核对。装好服务器可选组、建一次
库，然后把 harness 指向 `dkb --home <library> mcp`。

**Codex CLI** —— 注册一次，或写进 `~/.codex/config.toml`：

```bash
codex mcp add design-kb -- dkb --home /path/to/library mcp
```

```toml
[mcp_servers.design-kb]
command = "dkb"
args = ["--home", "/path/to/library", "mcp"]
startup_timeout_sec = 20
tool_timeout_sec = 120
```

**Claude Code** —— `claude mcp add --transport stdio design-kb -- dkb --home /path/to/library mcp`，
或在项目里提交 `.mcp.json`，`mcpServers` 下同样写 `command`/`args`。**Cursor**
读 `.cursor/mcp.json`（同样的 JSON 结构）；**Gemini CLI** 用
`gemini mcp add design-kb dkb -- --home /path/to/library mcp`，或在它的
`settings.json` 里写 `mcpServers`。

然后给代理一套规则，让它引用而不是编造。把下面这段放进 `AGENTS.md`（Codex）、
`CLAUDE.md`（Claude Code）或编辑器的规则文件：

```markdown
## 设计知识库
- 回答零件、设计或历史问题之前，先用 `design-kb` MCP 服务器。
- 用 `dkb_search` 检索、用 `dkb_get` 打开命中；逐字引用并带上 asset id。
- 绝不编造数值或引文；库里没有就明说。
- 定稿之前调用 `dkb_verify_citations`，失败的引文必须改正或删掉。
```

好用的提示词（完整的按 harness 步骤和排错见 [`docs/agents.md`](docs/agents.md)）：

> 用 design-kb 搜索 "isolation resistor placement 0.5 mm"，用 dkb_get 打开最
> 好的三条命中，用两句话回答，并逐字引用支撑句和它的 asset id；然后用
> dkb_verify_citations 核验这些引文。

> 我的 2.4 GHz Wilkinson 功分器 S11 谐振略偏高。用 template
> wilkinson_power_divider 调用 dkb_diagnose，列出每条规则和它记录的提示与
> 引文，并在回答前核验引文。

> 找出 2.3–2.5 GHz、S11 ≤ −15 dB 的记录设计（dkb_find_design），给出前三条
> 的参数与证据等级，用 dkb_compare 对比，再从 dkb_prior_pack 取记录范围——
> 派生的东西要标出来。

文字由代理写；每个数字和引文都必须来自一次工具调用，出答案之前先过
`dkb_verify_citations` 这道门。

## 隐私与安全

- 源目录只以读方式打开；扫描期间审计钩子让本进程无法写入这些目录。
- 库就是一个 SQLite 数据库加它的索引，放在你选的文件夹里（默认
  `~/.design-kb`，用 `--home` 或 `DKB_HOME` 挪走）。
- 没有遥测、没有上传、运行时不下模型。
- 导出会洗掉机器细节，只要检查还认得出来就拒绝导出；标了 NDA 的根永远不
  会离开。
- 网页和 HTTP 传输只绑定回环地址，并且拒绝外部资源：没有 CDN、没有网络
  字体、没有远程图片。

## 安装

design-kb **从代码检出安装**。它不发布到 PyPI，并且按项目决定以后也不会：
你运行的代码就是仓库里的代码。

```bash
git clone https://github.com/geer1895/rfauto-kb.git
cd rfauto-kb
pip install -e "."                     # 核心：目录、全文、结构化检索
pip install -e ".[mcp]"                # + MCP 服务器
pip install -e ".[docs,ocr]"           # + PDF/Office/HTML/EPUB 与文字识别
pip install -e ".[all]"                # 所有能干净装上的
```

Python 3.11+。每个可选组都离线可用。0.1.0 的依赖树审计过：没有 GPL 或 LGPL
包（细节见 [`docs/contributing.md`](docs/contributing.md#dependencies-and-licences)）。

### 建自己的库

```bash
dkb init
dkb root add papers <folder>          # 永远只读
dkb scan
dkb status
dkb search "input return loss" --kind table
dkb serve
```

## 仓库结构

```
src/design_kb/        包本体（store、pipeline、search、service、web、mcp、connectors/）
tests/                618 个测试，不联网
docs/                 架构、命令行、配置、连接器、检索、MCP、限制……
benchmarks/           热启动协议与记录的结果
examples/             示例配置、钩子、任务集
```

## 状态、限制、路线

0.1.0，beta。存储、摄取、检索、MCP 和导出的核心有测试覆盖；格式连接器还在
不断增加。已知缺口都如实写在 [`docs/limits.md`](docs/limits.md)：近似向量索引
在我们这个规模上不如精确扫描；Docling 后端接好了但还没有在这里真跑过；有些
格式只有合成样例；模型层还没有在这台机器上对真实外部大模型端点测过。

路线（大致按顺序）：对着真实库写一套设计任务评测集；在安静的机器上重量延迟；
让小型表格能被结构化地检索到；有装了 CST 的机器时加 CST 连接器。

## 参与开发

开发环境、测试和许可证政策在
[`docs/contributing.md`](docs/contributing.md)。最容易的切入点是连接器：一个
文件、一个 `extract` 方法、一个测试。

## 许可证

Apache-2.0——见 [LICENSE](LICENSE)。依赖必须是宽松许可证；不接受 GPL 或
LGPL 包。0.1.0 的审计摘要见
[`docs/contributing.md`](docs/contributing.md#dependencies-and-licences)。

## 变更记录

见 [CHANGELOG.md](CHANGELOG.md)。
