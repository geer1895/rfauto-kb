# `rfauto-kb`（`design-kb`）核心架构与技术细节概览

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="../assets/kb-architecture-zh-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="../assets/kb-architecture-zh-light.svg" />
    <img alt="rfauto-kb 工程知识库架构" src="../assets/kb-architecture-zh-light.svg" width="100%" />
  </picture>
</p>

本文简明介绍 **`rfauto-kb`（包名 `design-kb`、命令 `dkb`）如何在仅依赖 `typer` 与 `pyyaml` 两个核心包的前提下，把历史射频 / EDA 工程文件整理成可检索、带引文、纯本地的工程资料库**。深入细节见 [`architecture.md`](architecture.md)、[`search.md`](search.md)、[`connectors.md`](connectors.md) 与 [`privacy.md`](privacy.md)。

---

## 1. 严格只读采集与 41 个免许可内置连接器

- **源目录只读写保护（`design_kb.guard`）**：所有已登记的源工程根目录严格只读。扫描期间进程会安装审计钩子写保护（以及子进程保护 `design_kb.process_guard`），在操作系统落盘前拦截任何对源目录的写入。
- **41 个免许可内置连接器**：覆盖 Touchstone 1.0/2.0、CITIfile、MDIF、CSV 表格、静态文本 `.aedt`/`.aedtz`（L1 无需 AEDT 许可）、`.son`、天线远场方向图、KiCad/Gerber/GDS/IPC-2581、PDF/Office/HTML/EPUB、安全 TAR/ZIP 解包，以及 **`rfauto-helm` / `.rfpack.zip` v1.0**（强制防路径穿越与 SHA-256 校验）。
- **优雅降级**：未安装某可选扩展（如 PDF/OCR/向量/DuckDB）时，相关文件自动退回基础目录登记，绝不中断扫描。

## 2. 单文件 SQLite 五级渐进式索引

全部运行时数据存放在你指定的单一目录（`--home <lib>` 或 `DKB_HOME`）内，底层为 **SQLite WAL + FTS5（Schema v13）**：

- **L0–L4 理解深度分级**：`L0` 文件登记（名称/大小/SHA-256）→ `L1` 确定性结构解析 → `L2` 受控厂商工具副本读取 → `L3` 文档标题/表格/图注定位 → `L4` 人工审核队列放行的模型抽取输出。
- **结构化射频索引**：`design_facets` 提供毫秒级 SQL 筛选，`em_manifold_index`（分桶剪枝 9 维物化索引，较全扫提速 `7×+`），`waveform_signatures` 与 `rational_fingerprint`（纯标准库 Loewner/VF 极零点与折叠 `N+2` 耦合矩阵 `M_ij`），`outcome_receipts` 持久化 `validated_by` / `refuted_by` 验证回执（重建图谱不丢失），`pack_sync_cursors`（`.rfkb-pack v3` 五表增量联邦同步与 4 策略冲突消解），以及 `hyperedges` 多条件分组对比。

## 3. 混合检索与确定性射频分析辅助

- **零大模型检索栈**：`BM25F` 列加权、章节面包屑上下文、公式与单位归一化（`formula_normalizer`）、75 组中英双语射频同义词与两阶段高 IDF FTS5 加速。可选加装本地 ONNX 向量（`[vectors]`）、`muvera_fde` 多向量压缩与 DuckDB 分析引擎（`[analytics]`，小库自动路由回 SQLite）。
- **分析与规划辅助工具**：`dkb case`（证据锁定案例摘要）、`dkb accelerate`（稳健参数范围、盆地聚类与 LORO 置信度）、`dkb dimensionless --dispersive`（Buckingham-Pi `Hammerstad-Jensen` + `Kirschning-Jansen` 跨频先验回退）、`dkb wave-fingerprint --vf --coupling-matrix`、`dkb diagnose-symptom`（PPR + EM 流形 + Wilson 95% LCB 因果修复图 + 伴随方向对齐）、`dkb sparam-hygiene --port-map 12_34|13_24`（因果性与混模遥测，显式标注 `is_health_verdict=False`）、`dkb export-trajectories --format sft|dpo|grpo`（NDA 隔离与 0 字节拒写防线校验的 SFT/DPO/GRPO-RLVR 六步修复轨迹课程编译器），以及 `dkb digitize --out-snp`（HSV 滤波、网格线抑制、Viterbi 全局追踪与 Touchstone v1.1 溯源导出）。
- **诚实性底线**：所有统计衍生指标一律附带 `derived=True` 与 `not_a_solver_result=True` 及源 `asset_id` 引文，绝不替代电磁求解器或 `rfauto-contract` 物理裁决。

## 4. 交付入口、交互式工作台与家族可选联动

- **CLI 与渐进式 MCP**：`dkb --home <lib> ... --json`；MCP 提供 **`compact`（7 工具）**与 **`full`（56 工具）**两种模式，配合 `dkb_manifest` / `dkb_discover_tools` 按需发现工具。
- **Loop Bench v7.0 工作台（`dkb serve`）**：零外部 CDN ES 模块界面，支持 `Bench Dark` / `Lab Paper` 双主题、完整中英切换、通俗化术语、**6 步交互式聚光灯新手导览**、可折叠 **3 步快速开始卡片**、行内 `?` 提示、14 条双语术语表、只读 SFT/DPO/GRPO 轨迹导出预览、因果修复图（Wilson 95% LCB）与 `N+2` 耦合矩阵比对视图，以及空库内置演示回退。
- **零耦合家族插件**：导出预实例化无状态单例 `rfauto.hooks:kb`（含 `run_completed` 因果回执与版本化 `calibration_profile_recorded` 持久化）、`rfauto.candidate_gates:rfauto_kb` 与 `rfauto.priors:rfauto-kb`（严格只读 `?mode=ro`、冷启动安全、绝不静默创建 `~/.design-kb`）。
