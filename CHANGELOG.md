# Changelog

All notable changes to design-kb are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow
[SemVer](https://semver.org/).

## 0.16.1 - 2027-01-02

Patch release fixing cross-platform POSIX evaluation of Windows-drive and loopback UNC NDA paths (`nda.is_path_under`), keeping SQLite **`SCHEMA_VERSION = 17`**, mandatory core dependencies strictly at **2** (`typer`, `pyyaml`), default MCP profile at **`compact` (`7` core tools)**, full MCP profile at **`29` tools**, and all 6 `design_kb.analyzers` plugins.

### Release Notes / 更新日志

- **English**: Fixed `design_kb.nda.is_path_under()` on POSIX (`ubuntu-latest` CI 3.11/3.12/3.13) when comparing Windows-drive paths produced by `_strip_win_extended_prefix()` (e.g. loopback admin-share UNC paths vs Windows-drive roots). Added lexical `_norm_win_drive_path()` normalization (`posixpath.normpath` + lowercase drive/path, segment-boundary containment check safe against sibling-prefix confusion, `..` traversal, mixed slashes, and drive roots) without touching host `cwd`. Added POSIX-simulated positive and negative regression assertions in `tests/test_stage2_audit_fixes.py::test_p2_9_nda_loopback_unc_variants`.
- **中文**：修复 `design_kb.nda.is_path_under()` 在 POSIX（Ubuntu CI 3.11/3.12/3.13）下比较 `_strip_win_extended_prefix()` 还原后的 Windows 盘符路径（如回环管理共享 UNC 路径与盘符根目录）时因相对 `cwd` 解析而误判 `False` 的问题。新增纯词法 `_norm_win_drive_path()`（`posixpath.normpath` + 盘符/路径小写 + 严格路径段边界检查，防护兄弟前缀混淆、`..` 越界、混合斜杠及盘符根目录边界），不依赖宿主 `cwd`。在 `tests/test_stage2_audit_fixes.py::test_p2_9_nda_loopback_unc_variants` 补充 POSIX 模拟的正反例回归测试。

## 0.16.0 - 2027-01-02

First-run UX polish, search precision, runtime shutdown hardening, and doc parity release keeping SQLite **`SCHEMA_VERSION = 17`**, mandatory core dependencies strictly at **2** (`typer`, `pyyaml`), default MCP profile at **`compact` (`7` core tools)**, full MCP profile at **`29` tools**, and all 6 `design_kb.analyzers` plugins.

### Release Notes / 更新日志

- **English**: Added a single shared optional-extra probe and extension map in `design_kb.connectors` (`OPTIONAL_EXTRAS`, `MODULE_TO_EXTRA`, `EXT_EXTRA_REQUIREMENTS`, `probe_extras`, `missing_extras_for_ext`, `install_hint_for_extras`) reused across `dkb doctor` (adds `optional_extras` and Python 3.13+ `rapidocr-onnxruntime` warning), `dkb coverage` (splits `missing_extra` from `no_connector_yet`), `dkb scan` (adds `missing_extra_files` summary line and JSON field with GitHub-only install hints), and `dkb demo` (explains skipped cases' missing extras). Removed neighboring filenames (`*rec.siblings`) from primary FTS `text` across `catalog`, `ads`, `cad`, `images`, and `ipc2581` while keeping `fields["siblings"]` metadata intact so degraded/unrelated files cannot reach `coverage=1.0` from adjacent filenames. Returned `204 No Content` on `GET /favicon.ico` in `web/server.py`. Added graceful `SIGINT`/`SIGTERM` handling in `pipeline.py::Ingestor.scan` (main-thread safe, restores prior handlers in `finally:`, marks `report.interrupted=True` / `report.complete=False`, commits pending batch, and runs `PRAGMA wal_checkpoint(TRUNCATE)`). Updated `dkb --help`, `README.md`, and `README_zh.md` top lines to clarify all four names (`rfauto-kb` / `design-kb` / `design_kb` / `dkb`), synced `docs/mcp.md` to all `29` full / `7` compact MCP tools, and clarified `N-6` `is_contract_untrusted_for_prior()` coverage as `9` call sites across `7` modules / `8` functions. Also carries forward post-`v0.15.1` hardening (`17b7a5c`, `3c0bd95`, `710c54d`): unified `_OFFICE_XML_LOCK` and per-shape/part/sheet fault isolation across DOCX/PPTX/XLSX, `.jp2`/`.j2k` + `80 MP` image header guard, deterministic `asset_id ASC` tie-breaker in `hygiene-audit`, zero-schema `exact_file_duplicates` (`roots.nda = 0` fail-closed), derived `solver`/`fidelity_tier` (`contract_verified=None`), and `D-14`/`X-19`/`X-20`/`D-12` fixes. Added `tests/test_v016_ux_polish.py`. Also resolved 3 real-corpus verification gaps: surfaced `exact_file_duplicates` and `dkb dedup report`/`mark` guidance in `dkb status` (CLI + JSON), joined `design_facets.template` fallback in `search.py::run_stats` for `--by template` (`value_source: "fields_and_design_facets"`), and passed `origin` derived from `fidelity_tier` (`vna_measurement` / `em_simulation` / `auto`) in `hygiene-audit --check-physics` while excluding `OUT_OF_SCOPE`/`WARN` from `poison_samples` (keeping confirmed `FAIL`/`HARD_VIOLATION` strictly flagged).
- **中文**：在 `design_kb.connectors` 新增共享可选依赖探测与扩展名映射（`OPTIONAL_EXTRAS`、`MODULE_TO_EXTRA`、`EXT_EXTRA_REQUIREMENTS`、`probe_extras`、`missing_extras_for_ext`、`install_hint_for_extras`），统一接入 `dkb doctor`（新增 `optional_extras` 与 Python 3.13+ `rapidocr-onnxruntime` 告警）、`dkb coverage`（区分 `missing_extra` 与 `no_connector_yet`）、`dkb scan`（新增 `missing_extra_files` 汇总行与 JSON 字段，给出仅 GitHub 分发安装命令）及 `dkb demo`（明确说明跳过用例缺少的扩展）。从 `catalog`/`ads`/`cad`/`images`/`ipc2581` 主 FTS 文本中移除邻近文件名 `*rec.siblings`（保留 `fields["siblings"]` 元数据），消除损坏或无关文件借邻居文件名获得 `1.0` 覆盖率的检索污染。`web/server.py` 对 `GET /favicon.ico` 返回 `204 No Content`。`pipeline.py::Ingestor.scan` 新增主线程安全的 `SIGINT`/`SIGTERM` 优雅停止（在 `finally:` 中恢复原信号处理器、标记 `report.interrupted=True` / `report.complete=False`、提交缓冲并执行 `PRAGMA wal_checkpoint(TRUNCATE)`）。在 `dkb --help`、`README.md` 与 `README_zh.md` 顶部补充四名对照（`rfauto-kb` / `design-kb` / `design_kb` / `dkb`），同步 `docs/mcp.md` 全部 `29` 个完整 / `7` 个精简 MCP 工具表，并将 `N-6` `is_contract_untrusted_for_prior()` 覆盖范围澄清为 `7` 个模块 / `8` 个函数共 `9` 个调用点。同时包含 `v0.15.1` 后的加固提交（`17b7a5c`、`3c0bd95`、`710c54d`）：统一 `_OFFICE_XML_LOCK` 与 DOCX/PPTX/XLSX 单形状/部件/表级故障隔离、`.jp2`/`.j2k` 与 `80 MP` 图像头上限、`hygiene-audit` 按 `asset_id ASC` 确定性分页、零表结构 `exact_file_duplicates`（默认排除 `nda=1`）、派生 `solver`/`fidelity_tier`（`contract_verified=None`）以及 `D-14`/`X-19`/`X-20`/`D-12` 修复。新增 `tests/test_v016_ux_polish.py`。同时修复 3 个真实工程语料库验证发现的问题：在 `dkb status`（CLI + JSON）直接透出 `exact_file_duplicates` 并提示运行 `dkb dedup report`/`mark`；在 `search.py::run_stats` 对 `--by template` 关联回退 `design_facets.template`（JSON 标明 `value_source: "fields_and_design_facets"`）；在 `hygiene-audit --check-physics` 按 `fidelity_tier` 传递正确 `origin`（`vna_measurement` / `em_simulation` / `auto`）并将 `OUT_OF_SCOPE`/`WARN` 移出 `poison_samples`（保留确认的 `FAIL`/`HARD_VIOLATION` 严格标记）。

## 0.15.1 - 2026-12-28

Security and numerical hardening patch release keeping SQLite **`SCHEMA_VERSION = 17`**, mandatory core dependencies strictly at **2** (`typer`, `pyyaml`), default MCP profile at **`compact` (`7` core tools)**, full MCP profile at **`29` tools**, and all 6 `design_kb.analyzers` plugins.

### Release Notes / 更新日志

- **English**: Fixed Windows extended-length (`\\?\`, `//?/`, `\\?\UNC\`, `\\.\`) and `file://` NDA path-isolation bypasses by introducing shared path canonicalizers (`reject_file_uri`, `resolve_clean_path`, `normalize_fs_path`, `is_path_under`) in `design_kb.nda` and applying them across `analyzers/plot_digitizer.py` (`_reject_nda_path`, input/output paths) and `mcp_server.py` (`_allowed_roots`, `_assert_under_roots`, skipping empty root paths). Replaced recursive SVG element traversal with bounded iterative traversal (`_MAX_SVG_DEPTH=128`, `_MAX_SVG_NODES=100_000`, `_MAX_SVG_BYTES=16 MiB`), stripped leading UTF-8 BOMs before inline SVG detection (including MCP `dkb_analyze`), enforced `math.isfinite` on SVG numbers/transforms/points, guarded malformed path command arguments (`C/S/Q/T/A`), and capped `n_points`. Fixed `datasheet_compare.compare_parts` `tradeoff_matrix` to use the same deduplicated primary value as `matrix`, and filtered `bool`/non-finite inputs in `compare_digitized_curve`. Fixed `worked_case` negative slicing (`max_examples < 0` / `max_anti_patterns < 0`) and `NaN`/`Inf`/`bool` filtering across sensitivities, trajectories, and `distill_run_logs`. Added `math.isfinite`, `z0_ohm > 0`, and paired 2-port validation to `export_digitized_touchstone` (`s21_curve`), `export_mag_phase_touchstone`, and `search_by_digitized_plot`. Guarded extreme-input domain/overflow errors in `dimensionless` (`hammerstad_jensen_z0`, `kirschning_jansen_eps_eff`) and made `search_buckingham_pi_analogs` raise `ValueError` on invalid `target_h_mm`/`target_w_mm`. Aligned `allow_fake=False` filtering to exclude `lower(trim(coalesce(solver, ''))) == 'fake'` in `failure_radar`, `worked_case`, and `dimensionless`. Hardened `cli/analyze.py` (`_parse_kv_params`, `--params-json`, `allow_nan=False` output) and rejected `bool` numeric kwargs across all 6 analyzer `run()` methods.
- **中文**：修复 `design_kb.analyzers` 的 Windows 扩展路径（`\\?\`、`//?/`、`\\?\UNC\`、`\\.\`）与 `file://` NDA 隔离读写绕过：在 `design_kb.nda` 新增共享路径规范化函数并在 `plot_digitizer.py` 与 `mcp_server.py`（跳过空根目录）统一接入；将 SVG 递归遍历替换为带深度/节点/字节上限的显式栈以消除 `RecursionError`，修复 UTF-8 BOM 内联 SVG 误读盘、补充 SVG 数值有限性与畸形路径参数校验；修复 `datasheet_compare.compare_parts` 中 `tradeoff_matrix` 与 `matrix` 主值不一致及 `compare_digitized_curve` 放行 `bool`/`NaN`/`Inf`；修复 `worked_case` 负切片与 `NaN`/`Inf`/`bool` 泄漏；补齐 Touchstone 导出与 `search_by_digitized_plot` 有限性与配对校验；修复 `dimensionless` 极端值域/溢出误差及非法 `target_h_mm`/`target_w_mm` 静默忽略；对齐 `failure_radar`/`worked_case`/`dimensionless` 在 `allow_fake=False` 下的 `solver != 'fake'` 过滤；加固 `cli/analyze.py` 严格 JSON（`allow_nan=False`）与 6 个插件 `run()` 拒 `bool`。

## 0.10.4 - 2026-12-27

Bugfix-only patch release keeping SQLite **`SCHEMA_VERSION = 15`**, mandatory core dependencies strictly at **2** (`typer`, `pyyaml`), default MCP profile at **`compact` (`7` core tools)**, full 3-way MCP parity exact (`56 == 56 == 56`), and strictly **87** top-level `src/design_kb/*.py` modules.

### Release Notes / 更新日志

- **English**: Fixed `wave-fingerprint` resonant pole sorting in `rational_fingerprint.py`: `_extract_poles_s21` now ranks by `(-s_mag_db, -prominence_db, f0_hz)` so true low-loss passband peaks outrank deep-zero stopband spurious peaks, and `_extract_poles_s11` symmetrically ranks by `(s_mag_db, -prominence_db, f0_hz)` so the deepest reflection dip ranks first. Updated `service.wave_fingerprint` to reuse cached `stored_features` only when `port_pair == (2, 1)` and `mode in ("auto", stored_fp.get("detected_mode"))` (slicing `poles`/`zeros` and refreshing `fingerprint_summary` for requested `max_poles`/`max_zeros`), falling back to source Touchstone recomputation or `waveform_signatures` (`s11_db` for `(1, 1)`). Added eager `dkb --version` / `-V` callback in `cli/__init__.py` (never creates `dkb.sqlite3`) and non-UTF-8 `reconfigure(errors="replace")` guard inside `main()`. Fixed stale `'add-root'` hint in `cli/ingest.py` (`dkb --home ... root add <name> <path>`), added copyable hints for `unknown root`, directory paths, and swapped `<name>/<path>` arguments across `cli/ingest.py`, `cli/search.py`, `service.py`, `on_demand.py`, and `watch.py`, and added CLI flag hint on empty `waveform_search`. Blocked directories and missing Touchstone/path-like targets in `wave-fingerprint` and `sparam-hygiene` before opening SQLite (exit `2`, zero stray `dkb.sqlite3`), and distinguished directory inputs in `_load_curve_file` and `finder._load_curve` (keeping `compare-curves` exit `1`). Hardened Windows non-ASCII paths: binary stream open (`autoclose=True`) for `pdfium.PdfDocument` in `connectors/pdf.py` and `visual_index.py`, ASCII `input.pdf` copy in `connectors/mineru_marker.py`, strict UTF-8 before `latin-1` in `textutil.decode_touchstone_bytes`, Windows ASCII copy before `gdstk.read_oas` in `connectors/gds.py`, `gb18030` before `latin-1` in `readers/sparams_csv.py`, and `_decode_zip_member_name` reuse in `connectors/ansys.py`, `connectors/cad.py`, and `connectors/pcb_exchange.py`. Added `tests/test_v0104_feedback_fixes.py`.
- **中文**：修复 `rational_fingerprint.py` 中 `wave-fingerprint` 极点排序：`_extract_poles_s21` 改为按 `(-s_mag_db, -prominence_db, f0_hz)` 排序，确保低插损真实通带峰值优先于阻带深零点伪峰；`_extract_poles_s11` 对称改为按 `(s_mag_db, -prominence_db, f0_hz)` 排序，确保最深反射谷优先。修复 `service.wave_fingerprint` 缓存复用逻辑：仅在 `port_pair == (2, 1)` 且 `mode in ("auto", stored_fp.get("detected_mode"))` 时复用 `stored_features`（并按请求截断 `poles`/`zeros` 与更新 `fingerprint_summary`），否则从源 Touchstone 文件或 `waveform_signatures`（`(1, 1)` 默认取 `s11_db`）重新计算。在 `cli/__init__.py` 新增立即退出的 `dkb --version` / `-V` 回调（不建库），并在 `main()` 内对非 UTF-8 `stdout`/`stderr` 调用 `reconfigure(errors="replace")`。将 `cli/ingest.py` 中过时的 `'add-root'` 修正为 `'dkb --home ... root add <name> <path>'`，为 `scan`、`root add`/`remove`、`coverage`、`library_coverage`、`read`、`watch` 与空参数 `waveform_search` 补充可复制提示；在 `wave-fingerprint` 与 `sparam-hygiene` 打开 SQLite 前拦截目录与缺失 Touchstone/路径参数（退出码 `2`，零残留空库），并在 `_load_curve_file` 与 `finder._load_curve` 区分目录错误（保持 `compare-curves` 退出码 `1`）。加固 Windows 中文/非 ASCII 路径兼容：`connectors/pdf.py` 与 `visual_index.py` 对 `pdfium.PdfDocument` 改用二进制流 `autoclose=True`，`connectors/mineru_marker.py` 拷贝至 ASCII `input.pdf`，`textutil.decode_touchstone_bytes` 先尝试严格 UTF-8 再回退 `latin-1`，`connectors/gds.py` 在 Windows 下先拷贝 ASCII 临时文件再调用 `gdstk.read_oas`，`readers/sparams_csv.py` 在 `utf-8-sig` 失败后先试 `gb18030` 再回退 `latin-1`，并在 `connectors/ansys.py`、`connectors/cad.py` 与 `connectors/pcb_exchange.py` 中复用 `_decode_zip_member_name`。新增 `tests/test_v0104_feedback_fixes.py`。

## 0.10.3 - 2026-12-27

Bugfix-only patch release keeping SQLite **`SCHEMA_VERSION = 15`**, mandatory core dependencies strictly at **2** (`typer`, `pyyaml`), default MCP profile at **`compact` (`7` core tools)**, full 3-way MCP parity exact (`56 == 56 == 56`), and strictly **87** top-level `src/design_kb/*.py` modules.

### Release Notes / 更新日志

- **English**: Fixed waveform self-query consistency in `waveforms.py` by preserving complex phasor deduplication while resampling `s11` magnitude in the linear power domain (eliminating chord shrinkage so self-queries match at `rmse_db <= 1e-5`, `score == 1.0`), fixed non-monotonic target handling in pure-Python `_linear_resample`, wrapped `os.path.commonpath` operands with `os.path.normcase` in `_resolve_sparam_target`, deduplicated `q_phase` via circular mean, added `exact_file_match` SHA-256 tagging, disclosed omitted channels on `n_ports > 2` signature-only hits, and added exact multi-port Top-K reranking (`query_path`, `channels`, `exact_rerank=True`) using `waveform_features.load_multiport_curves`. Reused canonical waveform loaders in `cli/search.py`, exposed `--channels`, `--phase-aware`, and `--exact-rerank/--no-exact-rerank` on `wave-search`, fixed `score` display in text output, and preserved `nda_roots_excluded` on zero-hit daemon responses. Closed NDA isolation leaks in `family_exchange.run_hygiene_audit(check_physics=True)`, `family_exchange.export_rfpack`, `mcp_server.dkb_inspect_rfpack`, `web/server.py` (`_known_templates`, `POST /api/rfpack/inspect`, `/api/status`), and added `Store.status(exclude_nda=True)` (used by MCP and Web status endpoints). Allowed standalone Smith-chart `GET /api/wave-search` queries and guarded `#` archive separators in `_locate_curve_file`. Replaced bare `bool(...)` string traps with strict `config._coerce_bool` across `config.py`, `federation.py`, `pack.py`, `plugins/rfauto.py`, `eval.py`, `eval_tasks.py`, `connectors/ansys.py`, `connectors/pdf.py`, and `bitemporal.py`, and passed `readonly=True` to read-only `Store` wrappers. Fixed Windows `[WinError 10053]` early HTTP error resets in `daemon.py`, `web/server.py`, `tests/test_wave1c_fixes.py`, and `tests/test_smart.py` (including missing `json.dumps` on non-200 error body). Added `math.isfinite` filtering on `s21` in `finder.compare_s_param_curves`, legacy Windows CP437/GB18030 ZIP member name decoding in `connectors/archive.py`, and ASCII temp filenames for LibreOffice conversion in `connectors/office.py`. Added `tests/test_v0103_patch_fixes.py`.
- **中文**：修复 `waveforms.py` 波形自查询一致性问题（保留复相量去重以维持反相相消语义，同时将 `s11` 幅度重采样改为线性功率域消除弦缩短误差，使自查询达到 `rmse_db <= 1e-5`、`score == 1.0`），修复纯 Python `_linear_resample` 非单调目标处理，`_resolve_sparam_target` 使用 `os.path.normcase` 归一化路径，`search_by_curve` 改用圆均去重查询相位并新增 `exact_file_match` SHA-256 标记、`n_ports > 2` 签名命中遗漏通道告警与基于 `load_multiport_curves` 的多端口精确 Top-K 重排。`cli/search.py` 复用标准波形加载器并在 `wave-search` 上提供 `--channels`、`--phase-aware`、`--exact-rerank/--no-exact-rerank`，修正文本输出 `score` 字段读取及零命中守护进程路径的 `nda_roots_excluded` 提示。修复 `family_exchange.run_hygiene_audit(check_physics=True)`、`export_rfpack`、`mcp_server.dkb_inspect_rfpack`、`web/server.py`（`_known_templates`、`POST /api/rfpack/inspect`、`/api/status`）等 NDA 隔离泄漏，并在 `Store.status(exclude_nda=True)` 中过滤 NDA 根目录与统计计数（供 MCP 与 Web 状态端点调用）。支持 Web `GET /api/wave-search` 独立史密斯圆图查询，修正带 `#` 文件名误判归档分隔符。在 `config.py`、`federation.py`、`pack.py`、`plugins/rfauto.py`、`eval.py`、`eval_tasks.py`、`connectors/ansys.py`、`connectors/pdf.py`、`bitemporal.py` 中统一改用严格 `_coerce_bool` 并为只读 `Store` 包装器传入 `readonly=True`。修复 Windows `[WinError 10053]` 早退 HTTP 连接复位（`daemon.py`、`web/server.py`、`tests/test_wave1c_fixes.py`、`tests/test_smart.py`），补充 `finder.py` 中 `s21` 的 `math.isfinite` 过滤、`connectors/archive.py` 遗留 Windows CP437/GB18030 ZIP 成员名解码以及 `connectors/office.py` LibreOffice ASCII 临时文件名转换。新增 `tests/test_v0103_patch_fixes.py`。

## 0.10.2 - 2026-12-26

Adversarial QA hardening patch release keeping SQLite **`SCHEMA_VERSION = 15`**, mandatory core dependencies strictly at **2** (`typer`, `pyyaml`), default MCP profile at **`compact` (`7` core tools)**, full 3-way MCP parity exact (`56 == 56 == 56`), and strictly **87** top-level `src/design_kb/*.py` modules.

### Release Notes / 更新日志

- **English**: Fixed read-only `GET /api/em-manifold` crashing on empty `em_manifold_index` (no longer attempts `DELETE` on read-only DB; falls back cleanly to `design_facets` scan). Added linear-time JSON nesting depth guard (`<= 200` levels) in `connectors/structured.py` and `connectors/rfauto_common.py` so deeply nested JSON never corrupts SQLite `json_extract` queries (while cyclic YAML aliases continue to summarize safely). Fixed `wave_fingerprint` by `asset_id` by normalizing `(re, im)` 2-tuples from `load_multiport_curves` in `waveforms.py` and `rational_fingerprint.py`. Fixed `datasheet_compare.compare_parts` multi-line Markdown/section extraction, separated `oip3_dbm` / `iip3_dbm` / `ip3_dbm`, and stopped falling back `substrate` to `part_name`. Closed NDA isolation gaps across 8 analytics/search modules (`context`, `failure_radar`, `knowledge_gap`, `lineage`, `robustness`, `finder`, `dimensionless`, `datasheet_compare`), `antenna_patterns`, `tree_index`, `graph.neighbors`, `compare_assets`, and direct-ID service/CLI/MCP/Web routes (adding `nda_file_ids`, `nda_note_ids`, `nda_root_names` helpers in `causal_graph.py`). Fixed `GET /api/lineage` silently falling back to `wilkinson_power_divider` on non-empty DBs (now returns HTTP 400 when `template` is omitted), filtered negative/non-finite frequencies in Touchstone parsing and `design_facets`, changed non-finite `sparam_file._finite` values (`reciprocity_dev_db` etc.) from `"-inf"`/`"inf"` strings to JSON `null`, and stopped `waveform_features` from fabricating bogus `fbw_10db_pct` on wideband matched channels without `-10 dB` crossings. Added CLI UX fixes: uninitialized `dkb status` no longer creates `dkb.sqlite3`, `dkb init` suppresses the missing-library hint, global `--home` works after subcommands, `compare-parts` and `compare` split comma-separated arguments, `wave-search` supports standalone Smith-chart queries without `--f-min`/`--f-max`, MCP `dkb_pareto_front` accepts both dict and `metric:dir` string objectives, `connectors/text.py` rejects binary `.txt` blobs (preserving UTF-8/GB18030/UTF-16) and fixes UTF-16/UTF-32 tail decoding, and `connectors/archive.py` adds compression-ratio bomb guards. Added `tests/test_adversarial_blackbox_torture.py` including an exhaustive all-56-tool MCP NDA canary check.
- **中文**：修复只读 `GET /api/em-manifold` 在 `em_manifold_index` 为空时执行 `DELETE` 崩溃断连的问题（直接回退到只读 `design_facets` 扫描）；在 `connectors/structured.py` 和 `connectors/rfauto_common.py` 增加线性时间 JSON 嵌套深度校验（`<= 200` 层），防止深层嵌套 JSON 破坏 SQLite `json_extract` 查询（保留循环 YAML 别名摘要降级）；修复 `wave_fingerprint` 按 `asset_id` 查询因 `(re, im)` 二元组与复数不匹配导致 100% 失效的问题；修复 `datasheet_compare.compare_parts` 多行数据表提取、拆分 `oip3_dbm`/`iip3_dbm`/`ip3_dbm` 并取消 `substrate` 回退为器件名；补齐 8 个聚合/检索模块（`context`、`failure_radar`、`knowledge_gap`、`lineage`、`robustness`、`finder`、`dimensionless`、`datasheet_compare`）以及 `antenna_patterns`、`tree_index`、`graph.neighbors`、`compare_assets` 和各端按 ID 直读接口的默认 NDA 阻断（`causal_graph.py` 新增 `nda_file_ids`/`nda_note_ids`/`nda_root_names`）；修复非空库 `GET /api/lineage` 未传 `template` 时静默回退 `wilkinson_power_divider`（改为返回 400）；拦截 Touchstone 负频率污染 `design_facets`，将 `sparam_file._finite` 非有限值由字符串 `"-inf"`/`"inf"` 改为 JSON `null`；修复宽带多端口通道无 `-10 dB` 交点时误报 `fbw_10db_pct = 3900%`；优化 CLI 体验（未初始化 `dkb status` 不再静默建库、`dkb init` 不再打印缺失提示、支持子命令后置 `--home`、`compare-parts`/`compare` 拆分逗号参数、`wave-search` 支持独立史密斯圆图查询、MCP `dkb_pareto_front` 同时兼容字典和 `metric:dir` 字符串），增强 `connectors/text.py` 二进制伪装 `.txt` 拦截（兼容 UTF-8/GB18030/UTF-16）与大文件 UTF-16/UTF-32 尾部解码，以及 `connectors/archive.py` 压缩比炸弹防护。新增 `tests/test_adversarial_blackbox_torture.py`（含全部 56 个 MCP 工具 NDA 金丝雀全量排查）。

## 0.10.1 - 2026-12-26

Maintenance patch release keeping SQLite **`SCHEMA_VERSION = 15`**, mandatory core dependencies strictly at **2** (`typer`, `pyyaml`), default MCP profile at **`compact` (`7` core tools)**, full 3-way MCP parity exact (`56 == 56 == 56`), and strictly **87** top-level `src/design_kb/*.py` modules.

### Release Notes / 更新日志

- **English**: Fixed UTF-32/UTF-16/UTF-8 BOM handling across core config/eval/synonyms readers, connectors (`ads`, `netlist`, `pcb`, `pcb_exchange`, `rfauto_knowledge`, `rfauto_common`, `rfauto_helm`, `rfauto_run`, `markup`, `text`, `scripts`, `structured`, `sparam_file`), VNA CSV readers, and Touchstone parsers via shared helpers in `textutil.py`. Added `--n-ports` alias and feature-mode `n_ports` filtering to `wave-search` (and Web API / demo fallback), 4-port coupler `--port-map` and `poor_isolation` rule suggestions to `compare-curves` (preferring `s41`/`s14` when present on 4-port networks with `s32`/`s23` fallback), `.s5p+` / `.s10p` parity across Touchstone helpers and `rfpack` resolution, cross-venv `rfauto-contract` CLI fallback (`RFAUTO_CONTRACT_EXE` / `--contract-exe`), `import_rfpack` Touchstone parse error surfacing, `run_hygiene_audit` truncation metadata (`assets_scanned`, `total_assets`, `truncated`), and `finally: session.close()` cleanup on `import-rfpack`, `export-rfpack`, `diagnose-symptom`, and `hygiene-audit`.
- **中文**：在 `textutil.py` 中统一加入 UTF-32/UTF-16/UTF-8 BOM 解码辅助函数并接入配置、评估、同义词、各类连接器、VNA CSV 与 Touchstone 读取器（修复 `ads.py` 使用 `removeprefix` 去掉单个前导 BOM）；补齐 `wave-search --n-ports` 别名与特征搜索端口筛选（含 Web API 与演示回退）、`compare-curves` 的 4 端口 `--port-map` 与隔离度症状建议（4 端口默认优先 `s41`/`s14`，缺失回退 `s32`/`s23`）、`.s5p+`/`.s10p` 扩展名统一识别、跨虚拟环境 `rfauto-contract` CLI 回退（`RFAUTO_CONTRACT_EXE` / `--contract-exe`）、`import-rfpack` 内嵌 Touchstone 解析报错、`hygiene-audit` 截断字段（`assets_scanned`/`total_assets`/`truncated`）以及相关 CLI 命令的 `session.close()` 清理。

## 0.10.0 - 2026-12-25

Contract `§50 C-100KB-CAM-SURVEY`: keeps SQLite **`SCHEMA_VERSION = 15`**, mandatory core dependencies strictly at **2** (`typer`, `pyyaml`), default MCP profile at **`compact` (`7` core tools)**, full 3-way MCP parity exact (`56 == 56 == 56`), and strictly **87** top-level `src/design_kb/*.py` modules:

### Added, Fixed & Removed

- **Single-Pass IPC-2581 Deduplication & Controlled-Impedance Facets (`KB-F1`, `connectors/pcb.py`, `connectors/ipc2581.py`, `store.py`)**: removed duplicate `_parse_spec_map` / `_parse_ipc2581` from `ipc2581.py` so `Ipc2581Connector` delegates directly to single-pass `pcb.parse_ipc2581_pcb(data)` (preserving explicit zero tolerances, raw `thickness`, and mm-normalized `thickness_mm`), extracts normalized `z0_ohm`/`zdiff_ohm`/`layer`/`width_mm` into `impedance_constraints`, and projects them into `design_facets.params_json` without schema migration.
- **Gerber `G02/G03` Arc Extents & CAM Indexing (`KB-1`, `connectors/pcb_exchange.py`)**:
  - `GerberConnector`: tracks incremental coordinates (`notation="incremental"`), computes exact `G02/G03` `(I, J)` circular arc bounding-box extrema (with `G74/G75`), parses `%ADD<code>C|R|O` numeric aperture widths in `mm`, records `%TA.AperFunction` and `G36/G37` region counts in `fields["derived"]`.
  - `ExcellonConnector`: parses numeric `diameter_mm` (respecting `METRIC`/`M71` vs `INCH`/`M72`), counts `G85` routed slots (`n_slots`), and extracts X2 `;#@! TF.FileFunction` blind/buried/backdrill `drill_span`.
  - `OdbConnector`: stream-reads `matrix/matrix` (`<= 64 KB`, zero disk unpack) from `.tgz`/`.tar.gz`/`.zip` ODB++ archives to index layer names, `CONTEXT=BOARD`, `TYPE`, and dielectric thicknesses.
- **Metric-Tagged Bitemporal Numeric Conflict Bucketing (`KB-2`, `bitemporal.py`)**: buckets `_extract_numeric_claims` and `_find_numeric_conflicts` by `(metric_tag, unit)` (`s11`, `s21`, `s12`, `s22`, `il`, `rl`, `iso`, `nf`, `gain`, `pae`, `p1db`, `imd3`, `w`, `gap`, `h`, `er`) so multi-metric sentences never trigger false conflicts.
- **Laminate Material Metadata & Survey-to-Schematic Seed (`engineering_assets.py`, `datasheet_compare.py`, `prior_export.py`, `cli/design.py`)**: adds optional `foil_type` (`ED`/`RTF`/`HVLP`), `glass_style`, `solder_mask_er`, and `solder_mask_tan_delta` metadata (`SCHEMA_VERSION = 15` unchanged) plus provenance-cited `build_survey_and_schematic_seed()` (`build_prior_spec(..., include_schematic_seed=True)` and `dkb prior --format schematic-seed`, MCP `7/56` unchanged).
- **Real-World Messy-Folder Hardening (`pipeline.py`, `connectors/ansys.py`, `connectors/sparam_file.py`)**:
  - Skips standalone EM solver scratch folders (`*.aedtresults`, `*.hfssresults`, `*.maxwellresults`, `*.q3dresults`) outside trigger-owned run trees (preserving `rfauto_run` `folders_not_listed` / `ignored` accounting) and nested `.rf_kb`/`.design-kb` cache dirs.
  - Raised streaming static `.aedt` parser limit `STATIC_MAX_MB` from `32` to `128`.
  - Disambiguates TypeScript `.ts` source files from invalid Touchstone 2.0 `.ts` files, indexing TS files as searchable `Level.PARSED` `script` assets while keeping non-TS garbage as `Level.CATALOG`.
- **Feature-Freeze Polish (`cli/ingest.py`, `cli_dedup.py`, `pipeline.py`, `connectors/pdf.py`, `waveforms.py`, `waveform_features.py`, `search.py`, `service.py`, `cli/search.py`)**:
  - Added `dkb scan --fast` (disables OCR for that scan and uses `min(4, os.cpu_count() or 1)` workers when `--workers` is 1) and `--ocr`/`--no-ocr` override while preserving `IngestSettings.ocr = True` default.
  - Lazy-imported `connectors`/`pipeline` inside `cli/ingest.py` commands and `dedup` inside `cli_dedup.py` commands to cut CLI cold-start latency.
  - Excluded editor/agent noise folders (`.zcode`, `.cursor`, `.vscode`, `.idea`) in `pipeline.py:dir_excluded`.
  - Extended `connectors/pdf.py` `_rich()` with thin horizontal filled-rectangle booktabs detection (`explicit_horizontal_lines`) and `_extract_caption_anchored_table()` fallback for unruled/rect-ruled tables directly under `TABLE` captions.
  - Threaded `exclude_nda: bool = True` through `search_by_mask`, `search_by_curve`, `search_by_normalized_shape`, `search_by_features`, and `waveform_search`; added local-CLI-only `--include-nda` (refused with `--attach-lib`, bypasses daemon) and zero-hit `nda_roots_excluded` hints on `dkb search` and `dkb wave-search` while keeping MCP/Web/export/federation 100% fail-closed.
  - Added `_collapse_archive_duplicate_hits()` in `search.py` (with `duplicate_archive_copies_folded` counter) to fold archive-nested hits matching a non-archive `(content_sha256, kind, locator)` primary hit.

## 0.9.0 - 2026-12-25

Contract `§46 C-090KB-12M`: keeps SQLite **`SCHEMA_VERSION = 15`**, mandatory core dependencies strictly at **2** (`typer`, `pyyaml`), default MCP profile at **`compact` (`7` core tools)**, full 3-way MCP parity exact (`56 == 56 == 56`), and strictly **87** top-level `src/design_kb/*.py` modules:

### Added, Fixed & Removed

- **`.rfpack.zip` Receipt Ingestion & Cleanup (`connectors/rfauto_helm.py`, `family_exchange.py`)**: ingests `load_pull_receipt.json` and `layout_ports.json` (plus standalone sidecar triggers), removes dead `_RFPACK_V3_OPTIONAL_KEYS`, promotes scalar metrics and `f0_ghz` from `hb_receipt`/`load_pull_receipt`/`farfield`/`thermal_drift` into `fields["metrics"]`, `fields["f0_ghz"]`, and FTS text, and emits `sensitivity_ranking` drafts from `hb_receipt["layout_adjoint_gradients"]`. Preserves `manifest.schema_version = "1.0"`.
- **PCB Substrate, SMD Connectivity & Clean-Room IPC-2581 Rev B/C XML (`connectors/pcb.py`, `store.py`)**: parses numeric `er`/`tan_delta`/`h_mm` into `fields["substrate"]`, adds `"pcb"` to `FACET_KINDS`, preserves pad-to-net SMD connectivity, trace widths, and vias, and adds pure-stdlib clean-room `parse_ipc2581_pcb` / `extract_ipc2581_pcb` with unit normalization to mm and XXE rejection.
- **Helm Tier Parity (`service.py`, `dimensionless.py`)**: adds `"helm"` and `"rfauto-helm"` to `_TIER_ORDER` and `_REAL_SOLVERS`.
- **Unit-Aware Numeric RF Constraints in Hybrid RRF (`search.py`)**: extracts unit-aware frequency/S11/RL/S21/BW/Q/`er` constraints from free-text queries and fuses matching `design_facets` / `waveform_features` hits via RRF with `struct_rank` X-ray attribution.
- **Unified Buckingham-Pi Cold-Start Priors (`prior_export.py`, `plugins/rfauto.py`)**: moves Buckingham-Pi cross-band cold-start fallback into `prior_export.build_prior_spec` and removes duplicated logic from `plugins/rfauto.py`.
- **Hammerstad-Jensen Constant-Z0 Scaling (`dimensionless.py`)**: adds `hammerstad_jensen_z0`, `hammerstad_jensen_u_for_z0`, and `hammerstad_jensen_scale_u` to scale microstrip widths across `eps_r` changes at constant `Z0` (instead of raw `W/h`).
- **Phase-Aware Waveform Search (`waveforms.py`)**: adds `phase_aware` and `s11_phase_rad` support in `search_by_curve` using wrapped angular RMSE against stored `s11_phase_rad` BLOBs (honestly falling back to magnitude-only when phase is missing).
- **Band-Normalized Rational Fingerprint Comparison (`rational_fingerprint.py`)**: adds `normalize_band=True` to `compare_rational_fingerprints` comparing pole/zero frequencies normalized by dominant `f0`.
- **Contract CLI Wrapper (`contract_bridge.py`)**: adds `audit_rfpack()` wrapping `rfauto-contract rfpack-inspect --json` with graceful absence fallback.
- **Stratified & LOBO Evaluation (`eval.py`, `eval_tasks.py`)**: adds `by_query_class` stratified metrics in `evaluate()` and `run_tasks()`, plus `evaluate_lobo_analogs()` leave-one-band-out cross-band projection evaluation.

## 0.8.0 - 2026-12-25

Contract `§42 C-080KB-RFEXAM`: keeps SQLite **`SCHEMA_VERSION = 15`**, mandatory core dependencies strictly at **2** (`typer`, `pyyaml`), default MCP profile at **`compact` (`7` core tools)**, full 3-way MCP parity exact (`56 == 56 == 56`), and strictly **87** top-level `src/design_kb/*.py` modules:

### Added & Enhanced

- **`IDEA-41` Wavelength/Frequency Scale-Invariant Waveform Retrieval (`waveforms.py`, `service.py`, `cli/search.py`, `mcp_server.py`, `web/server.py`, `web/demo_fallback.py`)**: added `scale_invariant: bool = False` matching normalized `f / f_center` and fractional bandwidth across bands with explicit `scale_factor = f_query_center / f_hit_center` (preserving `allow_out_of_band=False` when `scale_invariant=False`).
- **`IDEA-98` Complex Impedance / Smith-Region Retrieval (`waveforms.py`, `service.py`, `cli/search.py`, `mcp_server.py`, `web/server.py`)**: added `reactance_sign` (`"inductive"` | `"capacitive"`), `gamma_target`, and `gamma_radius` filtering over stored complex S11 fingerprints, gracefully skipping assets lacking complex phase data.
- **`IDEA-42` Contract-on-Ingest Quality Tagging (`contract_bridge.py`, `connectors/sparam_file.py`)**: enriched `contract_check` ingestion to record lightweight `passivity_ok`, `reciprocity_ok`, `detected_active`, and `freq_span_ghz` in existing asset `fields` (graceful no-op when `rfauto-contract` is unavailable, no schema bump).
- **`IDEA-46` Negative Prior / Failure Post-Mortem Recall (`prior_export.py`, `context.py`)**: added `collect_negative_priors` (strictly NDA-filtered via `nda_asset_ids` before aggregation) surfacing failed `design_run` records and `root_causes` as `negative_priors` in `build_prior_spec` and `context_pack`.
- **`IDEA-94` + `IDEA-96` + `IDEA-97` Trade-off Matrix, Component Lineage & Physical Diff (`datasheet_compare.py`, `causal_graph.py`, `compare.py`, `mcp_server.py`)**: added structured `tradeoff_matrix` to `compare_parts`, NDA-safe BFS `component_lineage` to `causal_graph` (wired via optional `component` on `dkb_design_lineage`), and `diff_design_runs` to `compare` (attached as `physical_diff` on 2-asset `compare_assets`).
- **`IDEA-44` BEIR-Aligned Retrieval Eval (`eval.py`)**: added cutoff-10 `ndcg_at_10` and `unanswerable_abstention_rate` for out-of-domain `unanswerable: true` queries (including `_SUMMARY_METRICS` support for `dkb eval --diff`).

## 0.7.0 - 2026-12-24

Wave A (`C-070KB-PDF-WAVE`): keeps SQLite **`SCHEMA_VERSION = 15`**, mandatory core dependencies strictly at **2** (`typer`, `pyyaml`), default MCP profile at **`compact` (`7` core tools)**, full 3-way MCP parity exact (`56 == 56 == 56`), and zero new top-level `src/design_kb/*.py` modules:

### Added & Fixed

- **`wave-search` default out-of-band filtering (`waveforms.py`, `service.py`, `cli/search.py`, `mcp_server.py`, `web/server.py`)**: added `allow_out_of_band: bool = False` (threaded alongside `min_coverage`) so zero-coverage, endpoint-touch-only, and single-channel `NaN`-gap candidates are excluded by default while preserving partial overlaps (`0 < coverage_ratio < min_coverage`) with `satisfied=False`.
- **`ENH-05` IEEE / RF Journal PDF extraction hardening (`pyproject.toml`, `connectors/pdf.py`, `finder.py`, `context.py`)**:
  - Added missing `pypdfium2>=4` to `pyproject.toml` `[docs]` extra so PDFs do not silently fall back to Level-0.
  - Added XY-cut 2-column reading order segmentation and subscript/Greek merging (`ε_r`, `S_11`, `S_21`, `f_0`, `tan δ`).
  - Extended `_CAPTION` for IEEE Roman numerals (`TABLE I/II/III`) and multi-line caption continuation capture in `_caption_near`.
  - Improved `_is_table(unruled=True)` and added booktabs horizontal-rule table detection for sparse/merged headers.
  - Recognized bold body-size headings (`line.size >= body * 0.98`) in `heading_levels`.
  - Extracted structured substrate specs (`substrate_name`, `er`, `tan_delta`, `h_mm`) and S-parameter specs (`f_min_ghz`, `f_max_ghz`, `s11_db`, `s21_db`, `bw_ghz`, `il_db`) into asset `fields` and searchable `design` facets (`design_facets`, zero schema migration), discoverable via `find_designs_by_spec` and `context_pack`.
  - Added vector-plot caption fallback with `rf_figure_hints` and wired opt-in `digitize_pdf_figures` to `extract_pdf_figure_curves`.
- **End-to-End Agent Directory Benchmark (`eval_tasks.py`, `tests/test_v070_pdf_wave_bench.py`)**: registered `search_assets`, `context_pack`, `compare_parts`, and `wave_fingerprint` in `eval_tasks._TOOLS`, and added a full multi-format cold-start benchmark (`init -> add-root -> scan -> eval --set -> eval --tasks -> wave-search -> MCP -> 3-arm agent_ab`).

## 0.6.0 - 2026-12-24

Wave 3 closure (`C-181-W3-CLOSURE`): keeps SQLite **`SCHEMA_VERSION = 15`**, mandatory core dependencies strictly at **2** (`typer`, `pyyaml`), default MCP profile at **`compact` (`7` core tools)**, and full 3-way MCP parity exact (`56 == 56 == 56`):

### Added & Fixed

- **`ABS-011` Deterministic MAP-Elites (`src/design_kb/prior_export.py`)**: selects diverse warm-start elites across deterministic `(freq_band, rel_bw_bin, loss_or_area_bin)` behavioral cells derived from existing `design_facets` / point fields before normalized k-center fill, reporting `map_elites` coverage metadata and `map_elites_cell` per seed.
- **Strict `roots.nda = 1` exclusion in `build_prior_spec()`**: hard-filters NDA assets via `nda_asset_ids(store)` before computing bounds, PiBO priors, basins, MAP-Elites cells, or `diverse_seeds`.
- **Optional `.rfpack.zip` receipt pass-through (`src/design_kb/connectors/rfauto_helm.py`, `src/design_kb/family_exchange.py`)**: safely verifies optional `manifest.files_sha256` digests (rejecting tampered bytes) and passes through optional `hb_receipt.json` and `calibration_profile.json` under `manifest.schema_version = "1.0"` with `optional_file_sha256` provenance and zero fabricated fields.
- **Tests (`tests/test_v060_map_elites_priors.py`)**: verifies MAP-Elites coverage gain over Top-K, NDA hard exclusion, determinism, `hb_receipt`/`calibration_profile` pass-through + tamper refusal, and core invariants.

## 0.5.0 - 2026-12-24

Debloat & Honest-Core Convergence release. Strictly keeps SQLite **`SCHEMA_VERSION = 15`**, mandatory core dependencies at **2** (`typer`, `pyyaml`), and MCP 3-way parity exact (`56 == 56 == 56`), while resetting default MCP `--profile` to **`compact` (`7` core tools)** and removing unreachable/redundant code and deceptive UI panels:

### Removed

- Deleted 10 standalone bloat/orphan modules: `visual_vlm_bridge.py`, `rf_selfplay_factory.py`, `step_prm.py`, `causal_scm.py`, `federated_privacy.py`, `ed25519_pure.py`, `physics_factory_index.py`, `duckdb_bridge.py`, `lineage_calibration_bridge.py`, and orphan `xparam_loadpull.py` (plus `benchmarks/w18_federated_scale_bench.py` and `benchmarks/w21_100k_retrieval_stress_bench.py`).
- Trimmed redundant helpers in retained modules: `IvfPqWaveformIndex` / PAA / SAX (`waveforms.py`), `RoaringBitmap` / `FilteredHnswBackend` (`vector_index.py`), `MmapCsrGraph` (`graph.py`), `MuveraTwoStageIndex` (`muvera.py`), `audit_patent_prior_art_elements` (`bitemporal.py`), `digitize_svg_advanced` / `digitize_smith_svg` / `digitize_polar_svg` / `extract_datasheet_table` (`plot_digitizer.py`), `fit_complex_loewner_vf` / `extract_coupling_matrix_n2` (`rational_fingerprint.py`), and `grpo` / `rlvr` / `step_prm` / `prm_dpo` formats (`trajectory_export.py`).
- Removed `duckdb_analytics` feature flag (`31 -> 30` built-in flags) and `dkb selfplay-curriculum` CLI command.
- Removed 5 deceptive Web UI panels/routes (`/api/bounds-coverage`, `/api/privacy-ledger`, `/api/causal/scm-counterfactual` GET+POST, `/api/papers/graph`, `/api/selfplay/review`) plus `/api/waveform/coupling-compare` and their `demo_fallback.py` / `web_static/*` stubs.

### Fixed & Changed

- **`citations.extract_and_link_paper_graph`**: eliminated Cartesian-product fake edges; entities now link strictly when sharing explicit citation IDs (`cite_key`/`arxiv_id`/`doi`/`paper_id`), `asset_id`, `file_id`, or explicit cross-reference fields, reporting `unlinked_count` honestly.
- **`assets_fts` / `fts_rows` integrity**: removed all outside-`Store` direct writers; regression test enforces that only `store.py` and `search.py::rebuild_fts` mutate `assets_fts`.
- **MCP default profile**: switched `build_server()`, `client_config()`, and `dkb mcp` default `--profile` from `full` to `compact` (`7` core tools).
- **`ansys_probe.py`**: kept intentionally (invoked as a subprocess by `connectors/ansys.py` for gated L2 PyAEDT reads).

## 3.0.0rc1 - 2026-12-23

Wave W22 (Q6 Convergence Kickoff, Contract `C-300KB-RC1`) pre-converges `rfauto-kb` to **`3.0.0rc1`** while strictly locking SQLite **`SCHEMA_VERSION = 15`**, mandatory core dependencies at **2** (`typer`, `pyyaml`), and MCP 3-way parity exact (`56 == 56 == 56`, `compact=7`):

- **8 Refreshed Dual-Theme Bilingual SVGs (`assets/*.svg`)**: synced all 4 ecosystem v2 SVGs (byte-identical SHA-256 across the family) and 4 `kb-architecture` SVGs (zero external URLs, XML-valid).
- **Documentation Convergence & `.rfkb-pack v4` Security Whitepaper**: updated `docs/TECHNICAL_OVERVIEW{,_zh}.md` (`Schema v13 / v7.0` -> `Schema v15 / Loop Bench v8.0 / v3.0.0rc1`), added the Schema v15 core table summary to `docs/architecture.md`, added the `.rfkb-pack v4` Security Whitepaper to `docs/privacy.md`, and synced `AGENTS.md`, byte-identical `SKILL.md` mirrors, `llms.txt`, `README{,_zh}.md`, and all 21 version-pinned tests.
- **Convergence Guard (`tests/test_wave_w22_rc1_convergence.py`)**: verifies `3.0.0rc1`, `SCHEMA_VERSION=15`, 2 core deps, MCP `56==56==56`, all 8 SVGs & 4 exact ecosystem SHA-256s, byte-identical `SKILL.md`, whitepaper coverage, and zero banned terms or drive literals.

## 2.9.0 - 2026-12-23

Wave W21 (Q5 Milestone, Contract `C-290KB-1`) delivers the real measured `N = 100,000` retrieval latency stress benchmark and consolidates Loop Bench v8.0 and SvS/GRPO/RLVR documentation while keeping SQLite `SCHEMA_VERSION = 15`, mandatory core dependencies strictly at 2 (`typer`, `pyyaml`), and MCP 3-way parity exact (`56 == 56 == 56`, `compact=7`):

- **Real `N = 100,000` Retrieval Stress Benchmark (`benchmarks/w21_100k_retrieval_stress_bench.py`, `docs/benchmarks.md`)**: measured inside a temporary directory (`200` `roots.nda = 1` controls, `nda_leaks = 0`): ingest `4.3793 s` (`22,880.1 rec/s`, `130.301 MB`, `peak_tracemalloc = 68.29 MB`), `fts5` `p50/p95/p99 = 0.188 / 0.283 / 0.376 ms`, `physics_factory_federated` `3,408.204 / 3,674.875 / 3,674.875 ms` (honest full-table scan cost), plus `em_manifold` (`n=2,000`, `p95=46.273 ms`), `ivf_pq` (`n=2,000`, `p95=6.569 ms`), and `filtered_hnsw_roaring` (`n=1,000`, `5%` selectivity, `p95=19.271 ms`).
- **Loop Bench v8.0 & SvS/GRPO/RLVR Documentation (`docs/architecture.md`, `docs/search.md`, `tests/test_wave_w21_benchmarks_and_docs.py`)**: documents Loop Bench v8.0 (`BoundedConcurrentHTTPServer`, Causal SCM, Paper–Equation–Curve–Repro graph, read-only RLVR/SvS review), SvS/GRPO/RLVR curriculum pipeline, and measured retrieval guidance with automated anti-drift checks.

## 2.8.0 - 2026-12-23

Wave W20 (Contract `C-280KB-1`) hardens `.rfkb-pack v4` archive verification and delivers a 5-class privacy attack simulation suite while keeping SQLite `SCHEMA_VERSION = 15`, mandatory core dependencies strictly at 2 (`typer`, `pyyaml`), and MCP 3-way parity exact (`56 == 56 == 56`, `compact=7`):

- **`.rfkb-pack v4` Verification Hardening (`src/design_kb/federated_privacy.py`)**: `verify_rfkb_pack_v4()` now rejects duplicate archive member names, unsafe zip-slip/traversal paths (`is_safe_rfpack_path`), manifests missing the required `aggregates.json` entry, wrong `signed_member` targets, and malformed Ed25519 public-key/signature byte lengths.
- **Privacy Attack Simulation Suite (`tests/test_wave_w20_privacy_attacks.py`)**: exercises (1) k-anonymity `k_min < 5` refusal, small-bucket suppression, and cross-query differencing attacks; (2) `(epsilon, delta)`-DP budget exhaustion with 0-byte refusal; (3) 10 Ed25519 tamper/key-swap/zip-slip/duplicate-member/missing-member attacks with zero `pack_priors` pollution; (4) `roots.nda = 1` leakage probes across v4 pack, standard pack, lineage bridge, and physics-factory federated search; and (5) residual secret scrub 0-byte write refusal plus clean-subprocess zero-optional-dep import isolation.

## 2.7.0 - 2026-12-23

Wave W19 (Q5 Kickoff, Contract `C-270KB-1`) connects `calibration_profile`, `hil_measurement`, `merkle_lineage`, and optional `tapeout_certificate` payloads across sessions while keeping SQLite `SCHEMA_VERSION = 15`, mandatory core dependencies strictly at 2 (`typer`, `pyyaml`), and MCP 3-way parity exact (`56 == 56 == 56`, `compact=7`):

- **Cross-Session Lineage & Calibration Bridge (`src/design_kb/lineage_calibration_bridge.py`, `src/design_kb/family_exchange.py`)**: pure-stdlib `ingest_calibration_hil_lineage_bundle()` (wired into `import_rfpack()` when v3 lineage/calibration payloads are present) and `trace_measurement_to_reverification()` linking `measured -> sim_bias_root_cause -> process_correction -> reverification` chains across sessions using existing Schema v15 `assets` and `asset_edges` tables, with dual-layer `roots.nda = 1` hard exclusion and `derived=True, not_a_solver_result=True, is_health_verdict=False` flags.
- **Contract Tests (`tests/test_wave_w19_contracts.py`)**: verifies 3-session lineage chaining, NDA isolation, profile/root filters, `SCHEMA_VERSION=15`, 2 core deps, MCP `56==56==56`, and clean-subprocess zero-optional-dep import isolation.

## 2.6.0 - 2026-12-23

Wave W18 (Q4 Milestone, Contract `C-260KB-1`) fixes the W17 Causal SCM blank-SVG UI bug, adds pure-stdlib `rfauto.physics_factory.v1` Zarr/Parquet meta-indexing, and delivers an honest large-scale + projected-1M federated benchmark while keeping SQLite `SCHEMA_VERSION = 15`, mandatory core dependencies strictly at 2 (`typer`, `pyyaml`), and MCP 3-way parity exact (`56 == 56 == 56`, `compact=7`):

- **Causal SCM Blank-SVG Fix (`causal_scm.py`, `web/demo_fallback.py`, `web/server.py`, `web_static/view_verify.js`)**: populates explicit tier mappings for `w_arm_mm` (`0`/`geometry`), `er_eff` (`0`/`stackup`), `s11_db`/`s21_db`/`s12_db`/`s22_db` (`1`/`em_response`), emits both `tier` and `tier_name` on `/api/causal/scm-counterfactual` nodes, and exports pure `layoutScmDagNodes()` supporting integer, string, and `null` tiers via topological-depth fallback so 100% of nodes render.
- **Physics Data Factory Meta-Index (`src/design_kb/physics_factory_index.py`)**: pure-stdlib `index_physics_factory_dataset()` (reads `dataset_manifest.json`, optional Zarr v3 `zarr.json`, `records_index.jsonl`, and optional lazy `pyarrow` Parquet) and `query_federated_physics_and_literature()` with dual-layer `roots.nda = 1` hard exclusion and zero schema bump (`SCHEMA_VERSION = 15`).
- **Federated Scale Benchmark (`benchmarks/w18_federated_scale_bench.py`)**: real measured `10,000` and `50,000`-record SQLite FTS5/B-tree tiers (throughput, DB size, OS peak RSS, warm `p50`/`p95`/`p99` latency) plus explicitly flagged `projected_1m` linear extrapolation.

## 2.5.0 - 2026-12-23

Wave W17 (Q4 Wave 2, Contract `C-250KB-1`) launches **Loop Bench v8.0** while keeping SQLite `SCHEMA_VERSION = 15`, mandatory core dependencies strictly at 2 (`typer`, `pyyaml`), and MCP 3-way parity exact (`56 == 56 == 56`, `compact=7`):

- **Loop Bench v8.0 Read-Only APIs (`design_kb.web.server`, `design_kb.web.demo_fallback`)**: adds `GET/POST /api/causal/scm-counterfactual` (backed by `causal_scm.StructuralCausalModel`), `GET /api/papers/graph` (4-stage `Paper -> Equation -> Curve -> Reproduction` graph backed by `citations.extract_and_link_paper_graph`), and `GET /api/selfplay/review` (strictly read-only SvS curriculum audit backed by `rf_selfplay_factory.SelfPlayCurriculumEngine`), all running inside `BoundedConcurrentHTTPServer` with hard `roots.nda = 1` exclusion, empty-library demo fallbacks, and honest `derived=True, not_a_solver_result=True, is_health_verdict=False` flags.
- **Loop Bench v8.0 Inline-SVG UI (`design_kb.web_static/*`)**: bumps `ui_version` to `"8.0"` (`workbench="Loop Bench v8.0"`) and adds three zero-CDN W3C `SVG_NS` panels (Causal SCM do-calculus DAG & intervention comparison, 4-stage Paper–Equation–Curve–Repro graph, RLVR/SvS tier distribution & `exit_code == 2` trap review) with `ZH`/`EN` i18n, `Bench Dark`/`Lab Paper` themes, and `?` tooltips.
- **Contract Tests (`tests/test_wave_w17_contracts.py`)**: verifies all three v8.0 endpoints, HTTP 400 validation, NDA isolation, zero DB writes, empty-DB fallbacks, clean Windows SQLite handle release (`db_file.unlink()`), and clean-subprocess zero-optional-dep import isolation.

## 2.4.0 - 2026-12-23

Wave W16 (Q4 Kickoff, Contract `C-240KB-1`) upgrades `design_kb.web.server` from unbounded `ThreadingHTTPServer` to a pure-stdlib bounded concurrent worker pool (`BoundedConcurrentHTTPServer` with `ThreadPoolExecutor`, bounded queue backpressure, concurrency telemetry on `/api/perf-stats`, and clean zero-leak shutdown) and adds Loop Bench **B1–B62 Rule Coverage Heatmap** (`/api/bounds-coverage`) and **`.rfkb-pack v4` Privacy Budget Ledger** (`/api/privacy-ledger`) panels with inline W3C `SVG_NS`, `ZH`/`EN`, `Bench Dark`/`Lab Paper`, `?` tooltips, NDA isolation, and empty-library demo fallbacks. Schema stays at `v15`, mandatory core deps remain strictly 2 (`typer`, `pyyaml`), and MCP parity stays exact (`56 == 56 == 56`, `compact=7`).

### Added

- **Bounded Concurrent Web Server (`design_kb.web.server`)**: adds `BoundedConcurrentHTTPServer` and `_WebTelemetry`, exposing `executor_max_workers`, `requests_total`, `in_flight_current`, `in_flight_peak`, `pool_connections_active`, `wal_enabled`, `read_only_mode`, and `avg_latency_ms` on `GET /api/perf-stats`. Verified with 20 concurrent HTTP threads (`60/60` `200 OK`, zero leaks post-close).
- **B1–B62 Coverage Heatmap & DP Privacy Budget Ledger (`design_kb.web.server`, `design_kb.web.demo_fallback`, `design_kb.web_static/*`)**: adds read-only `GET /api/bounds-coverage` (hard-excluding `roots.nda = 1`) and `GET /api/privacy-ledger` (sanitized history, `k_min_policy >= 5`), plus zero-CDN inline-SVG Loop Bench Verify dashboard panels.

## 2.3.0 - 2026-12-23

Wave W15 (Q3 Milestone, Contract `C-230KB-1`) adds the pure-stdlib SvS-style verifiable RF self-play curriculum factory (`design_kb.rf_selfplay_factory`, CLI `dkb selfplay-curriculum`) generating reproducible, NDA-isolated physics mutations and `adversarial_axiom` traps scored by deterministic verifiers (duck-typed against `rfauto-contract` or built-in axiom checker + `step_prm`) with adaptive solve-rate tier scheduling and atomic 0-byte sanitization refusal. Schema stays at `v15`, mandatory core deps remain strictly 2 (`typer`, `pyyaml`), and MCP parity stays exact (`56 == 56 == 56`, `compact=7`).

### Added

- **SvS Verifiable RF Self-Play Curriculum Factory (`design_kb.rf_selfplay_factory`, `dkb selfplay-curriculum`)**: adds `collect_selfplay_seeds` (dual-layer SQL + in-memory `roots.nda = 1` exclusion, `?mode=ro` compatible), `mutate_seed_problem` (deterministic `easy`/`medium`/`hard`/`adversarial_axiom` mutations including `sigma_max > 1`, Caves quantum limit, multipactor breakdown, and negative noise-temp traps), `builtin_verify_candidate` (hard `-1.0` veto on missed `exit_code == 2`, silent passivity clamping, or NDA touch), `SelfPlayCurriculumEngine` (solve-rate `[0.25, 0.75]` tier adaptation & SHA-256 dedupe), and `export_selfplay_curriculum_jsonl` (`SelfPlayExportRefused` 0-byte refusal).

## 2.2.0 - 2026-12-23

Wave W14 (Contract `C-220KB-1`) expands the built-in public/synthetic engineering asset catalog in `design_kb.engineering_assets` (reusing existing Schema `v15` tables with zero schema migration) to cover desensitized templates across `Rogers`, `Isola`, `Murata`, `Coilcraft`, `IHP`, `Sky130`, and cryogenic/superconducting `10mK`/`4K` assets, and adds `query_cryo_priors` and `query_process_template_catalog`. Schema stays at `v15`, mandatory core deps remain strictly 2 (`typer`, `pyyaml`), and MCP parity stays exact (`56 == 56 == 56`, `compact=7`).

### Added

- **Desensitized Process Template Catalog (`design_kb.engineering_assets`)**: idempotently expands seed templates to `12` substrates (`+RO3003`, `RO3010`, `Isola`-class `Astra MT77`/`FR408HR`, `Sapphire @ 10mK`, `HR-Si @ 10mK`), `3` stackups, `15` components (`+Murata`-class 0201/0402/0603 MLCCs, `Coilcraft`-class 0402/0603 inductors, `Nb`/`Al`/`Ta` CPW resonators, `4K HEMT LNA`, `10mK TWPA`, `Cryo 20dB Attenuator`), and `4` PDK nodes (`+pdk_cryo_supercond_al_nb_demo`). Every entry carries `source_ref`, `license_or_origin`, and `is_synthetic` (zero copyrighted vendor datasheets).
- **Cryogenic & Process Catalog Retrieval (`design_kb.engineering_assets`)**: adds read-only `?mode=ro`-compatible `query_cryo_priors(store, temp_regime=..., material=..., category=..., freq_ghz=...)` and `query_process_template_catalog(store, vendor=..., family=...)`, both returning `derived=True, not_a_solver_result=True, is_health_verdict=False`.

## 2.1.0 - 2026-12-23

Wave W13 (Q3 Kickoff, Contract `C-210KB-1`) adds the **`.rfkb-pack v4`** federated privacy and tamper-proof protocol (`design_kb.federated_privacy`, re-exported from `design_kb.pack`) backed by a pure-stdlib RFC 8032 Ed25519 signing/verification module (`design_kb.ed25519_pure`, zero new mandatory deps). Schema stays at `v15`, mandatory core deps remain strictly 2 (`typer`, `pyyaml`), and MCP parity stays exact (`56 == 56 == 56`, `compact=7`).

### Added

- **Pure-Stdlib RFC 8032 Ed25519 (`design_kb.ed25519_pure`)**: implements `generate_keypair`, `public_key_from_seed`, `sign`, and strict canonical `verify` using only `hashlib`, `secrets`, and big-integer modular arithmetic (verified byte-for-byte against official RFC 8032 §7.1 Test 1 & Test 2 vectors; zero `cryptography`/`pynacl` mandatory dependency).
- **`.rfkb-pack v4` Federated Privacy & Tamper-Proof Protocol (`design_kb.federated_privacy`, `design_kb.pack`)**: adds `SCHEMA_V4 = "rfkb.pack.v4"`, `k_anonymize_groups` (`k_min >= 5` enforced, small buckets suppressed with zero leakage), `PrivacyBudgetLedger` (`(epsilon, delta)`-DP Laplace/Gaussian calibrated noise + persistent ledger + 0-byte `PrivacyBudgetExceededError` refusal), `strip_dimensional_fields` (`dimensionless_only=True` removing dimensional/path/ID keys), and Ed25519-signed `export_rfkb_pack_v4` / `verify_rfkb_pack_v4` / `import_rfkb_pack_v4` (rejecting any 1-byte tamper, wrong public key, or missing `signature.json`; preserving `roots.nda = 1` isolation and `clean_and_scan` firewall).

## 2.0.0a1 - 2026-12-23

Wave W12 (Q2 Milestone, Contract `C-200KB-A1`) upgrades SQLite to **Schema v15** with idempotent `v14 -> v15` migration adding `agent_episodes` and `episode_steps`, adds a pure-stdlib 5-signal deterministic Step-Level Process Reward Model (`design_kb.step_prm`), and upgrades `design_kb.trajectory_export` with `step_prm` / `prm_dpo` domain preference exports (`layout`, `circuit`, `solver_config`) while preserving `roots.nda = 1` isolation and 0-byte sanitization refusal. Mandatory core deps remain strictly 2 (`typer`, `pyyaml`), and MCP parity stays exact (`56 == 56 == 56`, `compact=7`).

### Added

- **Schema v15 Episode Ledger (`design_kb.store`)**: bumps `SCHEMA_VERSION` from `14` to `15` with idempotent `v14 -> v15` migration adding `agent_episodes` and `episode_steps` (zero row loss on existing databases).
- **5-Signal Deterministic Step-Level PRM (`design_kb.step_prm`)**: pure-stdlib `score_step_prm`, `record_agent_episode`, and `query_agent_episodes` evaluating `signal_physics` (`exit_code` `0/1/2` hard veto), `signal_margin_delta` (`tanh`), `signal_schema` (`NaN`/`Inf` -> `-1.0`), `signal_provenance` (asset ID / SHA-256), and `signal_safety` (`roots.nda = 1` hard veto marking `nda_clean = 0`). All outputs carry `derived=True`, `not_a_solver_result=True`, `is_health_verdict=False`.
- **Step-PRM & Domain Preference Trajectory Export (`design_kb.trajectory_export`)**: preserves `sft`/`dpo`/`grpo`/`rlvr` and adds `format="step_prm"` / `"prm_dpo"` with optional `domain` filtering (`layout`, `circuit`, `solver_config`), strict `nda_clean = 1` + live NDA asset exclusion, and mandatory `clean_and_scan` 0-byte atomic write-refusal.

## 1.9.0 - 2026-12-23

Wave W11 (Contract `C-190KB-1`) upgrades `design_kb.bitemporal` with closed-interval arithmetic predicate DRC (`Interval`, `parse_interval_predicate`, `check_interval_predicate_drc`) and local non-NDA patent prior-art element auditing (`audit_patent_prior_art_elements` with mandatory `is_legal_opinion=False` disclaimer), and adds `design_kb.visual_vlm_bridge` for strictly opt-in VLM propose-and-verify ingestion over `VisualPageEncoder` with deterministic validation and offline fallback. Schema stays at `v14`, mandatory core deps remain strictly 2 (`typer`, `pyyaml`), and MCP parity stays exact (`56 == 56 == 56`, `compact=7`).

### Added

- **Closed-Interval Arithmetic Predicate DRC (`design_kb.bitemporal`)**: preserves existing bitemporal conflict detection and adds pure-stdlib `Interval` (`+`, `-`, `*`, `/`, `intersect`, `union`, `is_subset_of`), `parse_interval_predicate` (`+/-`, `[]`, `between`, ranges, `>=`/`<=`), `extract_interval_predicates`, and read-only `check_interval_predicate_drc` classifying `disjoint_contradiction`, `partial_overlap_tightening`, and `consistent_subset` while hard-excluding `roots.nda = 1` notes.
- **Patent Prior-Art Element Audit (`design_kb.bitemporal`)**: adds `audit_patent_prior_art_elements` producing per-element matched public `asset_id`s, verbatim excerpts, and `element_coverage_ratio` with mandatory `is_legal_opinion=False`, explicit non-legal-opinion `disclaimer`, `derived=True`, `not_a_solver_result=True`, `is_health_verdict=False`, and hard `roots.nda = 1` zero-leak isolation.
- **Opt-In VLM Propose-and-Verify Bridge (`design_kb.visual_vlm_bridge`)**: adds pure-stdlib `VlmProposal`, `verify_vlm_proposal`, `encode_verified_multivector`, `VisualVlmBridge`, and `propose_and_verify_visual_asset`. Defaults to `vlm_proposer=None` (offline graceful fallback, zero silent network calls), deterministically rejects non-finite, inverted, unphysical, passive-violating, or OCR/SVG-conflicting proposals (`verified=False`, quarantined from `index_safe_fields`), and enriches multi-vector patches only with verified cues.

## 1.8.0 - 2026-12-23

Wave W10 (Q2 Kickoff, Contract `C-180KB-1`) upgrades `design_kb.muvera` with two-stage FDE + exact ColBERT MaxSim retrieval (`MuveraTwoStageIndex`), adds pure-stdlib `.xnp` / Load-Pull ingestion and Smith chart contour queries (`design_kb.xparam_loadpull`), and adds a physics-constrained temporal Structural Causal Model with do-calculus intervention and 3-step Pearl counterfactual attribution (`design_kb.causal_scm`). Schema stays at `v14`, mandatory core deps remain strictly 2 (`typer`, `pyyaml`), and MCP parity stays exact (`56 == 56 == 56`, `compact=7`).

### Added

- **MUVERA Two-Stage MaxSim (`design_kb.muvera`)**: preserves existing `MUVERAConfig`/`encode_*_fde` APIs and adds `maxsim_score`, `slice_waveform_multivectors`, and `MuveraTwoStageIndex` (Stage 1 FDE dot-product recall strictly excluding `nda=True` -> Stage 2 exact ColBERT MaxSim rerank). Verified high `Recall@10 >= 0.90` on 512 multi-vector docs with Stage-2 pruning.
- **`.xnp` / Load-Pull Ingestion & Contour Queries (`design_kb.xparam_loadpull`)**: pure-stdlib `parse_xnp_text`, `parse_loadpull_text`, `ingest_xparam_or_loadpull` (Schema v14 reuse, hard `roots.nda = 1` isolation), and `query_loadpull_contours` (`Gamma_opt`/`Z_opt` and constant-PAE/Pout/gain contour envelopes).
- **Physics-Constrained Temporal SCM (`design_kb.causal_scm`)**: adds `StructuralCausalModel` enforcing physics tier order (rejects same-timestep reverse-physics edges and cycles, permits lagged `t -> t+1` edges), `do_intervene` graph-mutilated ATE estimation, and 3-step Pearl `counterfactual_attribute` (Abduction -> Action -> Prediction) with non-NDA `fit_from_store`.

## 1.6.0 - 2026-12-23

Wave W9 (Q1 Milestone, Contract `C-160KB-1`) adds a pure-stdlib read-only mmap-CSR disk graph store (`design_kb.graph`), BibTeX / arXiv paper-equation-curve-reproduction provenance graph with strictly opt-in GROBID client (`design_kb.citations`, `design_kb.formula_normalizer`), Smith chart / polar pattern / paired mag+phase Touchstone v1.1 / datasheet table extraction (`design_kb.plot_digitizer`), and resolves the W7 browser UI `dialog#gloss` close/backdrop click-through defect (`web_static/app.js`, `web_static/app.css`). Schema stays at `v14`, mandatory core deps remain strictly 2 (`typer`, `pyyaml`), and MCP parity stays exact (`56 == 56 == 56`, `compact=7`).

### Added

- **mmap-CSR Read-Only Disk Graph Store (`design_kb.graph`)**: adds `build_mmap_csr`, `MmapCsrGraph`, and `open_mmap_csr` (aligned little-endian `float64` CSR binary + JSON sidecar with DB stamp validation and deterministic Windows-safe `memoryview -> mmap -> file` close). Matches in-memory `ppr_expand` within `<= 1e-12`.
- **BibTeX / arXiv Provenance Graph & Opt-In GROBID (`design_kb.citations`, `design_kb.formula_normalizer`)**: adds `parse_bibtex_entries`, XXE-hardened `parse_arxiv_metadata`, `normalize_formula_key`, `extract_and_link_paper_graph`, and strictly opt-in `parse_pdf_via_grobid` (offline graceful fallback with zero silent network calls).
- **Smith / Polar / Mag+Phase Touchstone / Datasheet Table Digitizer (`design_kb.plot_digitizer`)**: adds `digitize_smith_points`, `digitize_smith_svg` (honest `outside_unit_circle`, never silently clamped), `digitize_polar_svg`, `export_mag_phase_touchstone` (mandatory provenance headers), and `extract_datasheet_table` (Markdown/TSV/SVG).

### Fixed

- **Glossary Modal Click-Through (`web_static/app.css`, `web_static/app.js`)**: added `dialog.modal:not([open]) { display: none !important; pointer-events: none !important; }` and unified `wireModalDialog(dlg, closeBtn)` with `stopPropagation()`, backdrop `getBoundingClientRect()` dismissal, and safe focus blur so closing `#gloss` never intercepts `EN`/`Bench Dark` clicks.

## 1.4.0 - 2026-12-23

Wave W8 (Contract `C-140KB-1`) adds clean-room PAA/SAX lower-bound pruning and lightweight IVF-PQ approximate waveform search (`design_kb.waveforms`), chunked `RoaringBitmap` + in-graph `FilteredHnswBackend` (`design_kb.vector_index`), O(Delta) `incremental_update_manifold_index` (`design_kb.em_manifold`), and multi-panel / dual-Y / log-frequency SVG digitization with Schema v14 `substrates_dispersion` linkage (`design_kb.plot_digitizer`). Mandatory core deps remain strictly 2 (`typer`, `pyyaml`) and MCP parity stays exact (`56 == 56 == 56`, `compact=7`).

### Added

- **PAA / SAX & IVF-PQ Approximate Waveform Search (`design_kb.waveforms`)**: adds `compute_paa`, `compute_sax` (Gaussian breakpoints), exact lower-bound `sax_mindist`, and `IvfPqWaveformIndex` (deterministic k-means coarse inverted lists + PQ ADC lookup + exact RMSE rerank), achieving high Recall@10 on 2,000+ curves with `derived=True`, `not_a_solver_result=True`, `is_health_verdict=False`.
- **Clean-Room `RoaringBitmap` & `FilteredHnswBackend` (`design_kb.vector_index`)**: adds 16-bit chunked array/bitset `RoaringBitmap` (`&`/`|`/`-`/binary serde) and stdlib `FilteredHnswBackend` supporting in-graph predicate filtering without recall collapse under high selectivity (registered as `"filtered-hnsw"`, zero extra mandatory deps).
- **O(Delta) Incremental EM Manifold Index (`design_kb.em_manifold`)**: adds `incremental_update_manifold_index` sharing `_build_manifold_index_rows` with `rebuild_em_manifold_index` for exact (`<= 1e-12`) parity.
- **Log-Frequency, Dual-Y & Multi-Panel Digitization (`design_kb.plot_digitizer`)**: adds `digitize_svg_advanced` (`x_scale="log"`, `y_axis_right`, `<g id="panel...">` splitting) and `match_substrate_from_curve_or_meta` linked to Schema v14 `substrates_dispersion`.

## 1.2.0 - 2026-12-23

Wave W7 (Contract `C-120KB-1`) upgrades SQLite to **Schema v14** with materialized `causal_remediation_edges` (eliminating the legacy `LIMIT 20000` silent truncation) and 4 standardized public/synthetic engineering asset tables (`substrates_dispersion`, `stackups`, `vendor_components`, `pdk_tech_nodes`), adds optional persistent on-disk DuckDB/Parquet analytics sync with fingerprint skip (`design_kb.duckdb_bridge`), eliminates global `RLock` read contention in `design_kb.web.server` via SQLite WAL + writer-preference reader-reentrant RWLock + thread-local read-only connection pool, and registers all 10 `.rfpack.zip v3` optional payload keys (§15.1, backward-compatible `manifest.schema_version = "1.0"`). Mandatory core deps remain strictly 2 (`typer`, `pyyaml`) and MCP parity stays exact (`56 == 56 == 56`, `compact=7`).

### Added

- **Schema v14 Materialized Causal Graph & 4 Engineering Asset Tables (`design_kb.store`, `design_kb.causal_graph`, `design_kb.engineering_assets`)**: adds idempotent `v13 -> v14` migration, `causal_remediation_edges` with keyset-paginated `rebuild_causal_remediation_edges` (zero `LIMIT 20000` truncation, hard `roots.nda = 1` exclusion, 95% Wilson LCB ordering), and 4 public/synthetic reference tables (`substrates_dispersion`, `stackups`, `vendor_components`, `pdk_tech_nodes`) with idempotent seeding and read-only filter helpers (all outputs tagged `derived=True`, `not_a_solver_result=True`, `is_health_verdict=False`).
- **Persistent DuckDB/Parquet Analytics Sync (`design_kb.duckdb_bridge`)**: adds `sync_persistent_analytics` (fingerprint-based unchanged skip, optional Parquet export) and persistent DuckDB read path in `facet_analytics_summary`, preserving strictly optional `[analytics]` extra and honest `sqlite_fallback`.
- **Web Server WAL + Reader-Writer Lock + Read-Only Pool (`design_kb.web.server`)**: replaces global read serialization with `_ReaderWriterLock` (writer-preference, reader-reentrant) and thread-local `?mode=ro` WAL connections (`_ReaderStorePool`) closed cleanly on `server_close()` (zero Windows file-handle leaks).
- **`.rfpack.zip v3` 10 Optional Keys (`design_kb.connectors.rfauto_helm`, `design_kb.family_exchange`)**: registers and round-trips `formal_proof`, `si_pi_com`, `pdn_signoff`, `xparam_nonlinear`, `quantum_epr`, `multiphysics_stress`, `multipactor_margin`, `hil_measurement`, `merkle_lineage`, and `tapeout_certificate` while maintaining `manifest.schema_version = "1.0"`.

## 1.0.0rc1 - 2026-12-23

Wave W6 release-candidate convergence consolidating Waves W1–W5 across `rfauto-kb`: refreshes all 8 ecosystem v2 and architecture SVGs (light/dark, EN/ZH, zero external URLs), synchronizes `docs/TECHNICAL_OVERVIEW{,_zh}.md`, `AGENTS.md`, `llms.txt`, `README{,_zh}.md`, and byte-identical dual `SKILL.md` mirrors to `Schema v13` / `56` full (`7` compact) MCP tools / `Loop Bench v7.0`, and verifies `1.0.0rc1` strictly keeps 2 mandatory core dependencies (`typer`, `pyyaml`).

### Changed

- **Documentation & Visual Assets Convergence (W1–W5)**: refreshed all 8 SVGs under `assets/` (`rfauto-ecosystem[-zh]-{light,dark}.svg` byte-identical across the family; `kb-architecture[-zh]-{light,dark}.svg` reflecting `.rfkb-pack v3`, Buckingham-Pi dispersive scaling, Loewner/`N+2` coupling matrix, causal remediation graph, materialized `em_manifold_index`, and GRPO/RLVR compiler). Updated `docs/TECHNICAL_OVERVIEW{,_zh}.md` from `Schema v11` / `55 tools` / `v6.2` to `Schema v13` / `56 tools` / `v7.0`.
- **Release-Candidate Version Lock (`1.0.0rc1`)**: aligned package metadata, CLI/MCP docs, and contract tests to PEP 440 `1.0.0rc1` (zero PyPI uploads; GitHub source checkout / Release wheel only).

## 0.8.0 - 2026-12-23

Upgrades `design_kb.trajectory_export` into a pure-stdlib GRPO / RLVR verifier-weighted multi-step closed-loop repair trajectory curriculum compiler (`format="grpo"` / `"rlvr"`, keeping `sft`/`dpo` backward-compatible), widens `#vCausalSym` on Loop Bench `4 Verify` so EN/ZH placeholders never truncate at `960x800` or `1280x900`, and adds `GRPO` preview support. Mandatory core deps remain strictly 2 (`typer`, `pyyaml`) and MCP parity stays exact (`56 == 56 == 56`, `compact=7`).

### Added

- **GRPO / RLVR Multi-Step Repair Curriculum Compiler (`design_kb.trajectory_export`)**: adds `format="grpo"` (alias `"rlvr"`) emitting ordered 6-stage closed-loop repair chains (`spec -> solve -> root_cause -> kb_diagnosis -> fix -> verify`), Group Rollout zero-mean standardized `group_advantage`, continuous `rfauto-contract` margin reward with hard penalty `-1.0` on `exit_code == 2` / refuted / passivity violation, `rfauto-helm` `accuracy_certificate` confidence weight `w_cert` in `[0.25, 1.0]`, and deterministic `difficulty_tier` (`easy`/`medium`/`hard`). Wired through `dkb export-trajectories --format grpo --group-size`, MCP `dkb_export_trajectories`, and `GET /api/trajectories/preview?format=grpo`. Preserves `roots.nda = 1` hard exclusion, `clean_and_scan` 0-byte atomic refusal, SHA-256 dedupe, and `derived=True`/`not_a_solver_result=True`/`is_health_verdict=False`.
- **Loop Bench Verify UI Polish (`web_static/index.html`, `web_static/view_verify.js`)**: widened `#vCausalSym` (`w-lg`, `min-width: 220px`) for untruncated EN/ZH placeholders across `960x800` and `1280x900`, and added `GRPO` to `#vTrajFormat`.

## 0.7.0 - 2026-12-23

Upgrades SQLite schema to v13 with materialized `em_manifold_index` bucket-pruned 9-D retrieval (eliminating full-table JSON scans) and `pack_sync_cursors` persistent watermarks, adds `.rfkb-pack v3` `since_cursor` incremental export and 4 deterministic conflict resolution policies (`keep_local`, `prefer_incoming`, `prefer_verified_higher_lcb`, `merge_provenance`) with read-only federated sync (`sync_federated_pack`), and upgrades the web workbench to Loop Bench v7.0 with inline-SVG Causal Remediation Graph (Wilson 95% LCB) and Loewner / `N+2` Coupling Matrix comparison panels. Mandatory core deps remain strictly 2 (`typer`, `pyyaml`) and MCP parity stays exact (`56 == 56 == 56`, `compact=7`).

### Added

- **Schema v13 Materialized EM Manifold Index (`design_kb.store`, `design_kb.em_manifold`)**: adds `em_manifold_index` (9-D dimensionless scalars + coarse `bucket_key` + composite lookup index), `rebuild_em_manifold_index`, automatic v12->v13 backfill, and bucket-pruned `search_em_manifold(..., use_index=True)` delivering `>= 3x` speedup over full-table scan at `>= 500` records with preserved Top-K recall.
- **Multi-Library Federation & `.rfkb-pack v3` Incremental Cursors (`design_kb.pack`, `design_kb.federation`)**: adds `pack_sync_cursors`, `since_cursor` / `sync_meta` incremental export, 4 deterministic conflict policies (`keep_local`, `prefer_incoming`, `prefer_verified_higher_lcb`, `merge_provenance`) returning structured `conflicts` audit reports, and read-only NDA-isolated `sync_federated_pack` (`?mode=ro&immutable=1`, `allow_nda=False` enforced).
- **Loop Bench v7.0 (`design_kb.web.server`, `design_kb.web_static/*`)**: adds read-only `GET /api/causal/graph` and `GET /api/waveform/coupling-compare` with empty-library demo fallbacks, pure inline W3C `SVG_NS` Causal Remediation Graph Wilson-LCB bar chart and `N+2` Coupling Matrix matrix view, bilingual `ZH`/`EN` keys, dual themes, and `?` tooltips (zero CDN).

## 0.6.0 - 2026-12-22

Adds a pure-stdlib Causal Remediation Graph (`design_kb.causal_graph`) ranked by exact 95% Wilson score lower confidence bound (LCB), adjoint-calibrated empirical Jacobians (`calibrate_jacobian_with_adjoint`), and a unified verifiable `diagnose_symptom` recommender combining `graph.py` PPR expansion, `em_manifold` similarity, Wilson-LCB causal ranking, and adjoint direction alignment while eliminating the legacy `LIMIT 300` substring scan. Mandatory core deps remain strictly 2 (`typer`, `pyyaml`) and MCP parity stays exact (`56 == 56 == 56`, `compact=7`).

### Added

- **Causal Remediation Graph (`design_kb.causal_graph`)**: pure-stdlib `build_causal_remediation_graph`, `wilson_lcb` (`z=1.959964`), `evaluate_adjoint_alignment`, `rank_remediations_for_symptom`, and `nda_asset_ids`. Aggregates `(symptom_code, template) -> delta_params -> validated/refuted` from `causal_receipt` payloads, `outcome_receipts`, and approved remediation notes with hard `roots.nda = 1` exclusion and explicit `derived=True`, `not_a_solver_result=True`, `is_health_verdict=False` provenance.
- **Adjoint-Calibrated Jacobian (`design_kb.jacobian`)**: adds `calibrate_jacobian_with_adjoint` parsing flexible `rfauto-helm` `gradients.json` layouts, preserving raw empirical slopes verbatim, computing scale ratio `gamma`, flagging explicit `sign_conflict`, and wired via `dkb jacobian --adjoint-gradients` and MCP `dkb_jacobian(..., adjoint_gradients=...)`.
- **Upgraded `diagnose_symptom` (`design_kb.family_exchange`)**: removes the legacy `LIMIT 300` cap, fuses `ppr_expand` (`id`/`score`), `search_em_manifold` similarity, Wilson-LCB causal remediation ranking, and optional adjoint direction alignment into `recommended_remediations` while keeping all legacy keys backward-compatible. Exposed via `dkb diagnose-symptom --template --adjoint-gradients` and MCP `dkb_diagnose_symptom(..., template=..., adjoint_gradients=...)`.

## 0.5.0 - 2026-12-22

Adds dispersive Buckingham-Pi scale-invariant retrieval (`Hammerstad-Jensen` + `Kirschning-Jansen`) with cold-start fallback in `RfAutoKbPrior.query_priors`, pure-stdlib complex rational Vector Fitting / Sanathanan-Koerner pole-zero fitting and canonical folded `N+2` coupling matrix `M_ij` extraction, optional OCR auto-axis inference & PDF figure digitization linked to `datasheet_compare`, and full read-only `contract_bridge` helpers (`check`, `feasibility`, `rfpack-inspect`). Mandatory core deps remain strictly 2 (`typer`, `pyyaml`) and MCP parity stays exact (`56 == 56 == 56`, `compact=7`).

### Added

- **Buckingham-Pi Dispersive Scaling & Cold-Start Fallback (`design_kb.dimensionless`, `design_kb.plugins.rfauto`)**: pure-stdlib `hammerstad_jensen_eps_eff`, `kirschning_jansen_eps_eff`, `copper_skin_depth_mm`, `compute_buckingham_pi_vector`, and `search_buckingham_pi_analogs` (`L/lambda_g`, `W/h`, `h/lambda_0`, `t/delta_s`, `Q_e`, `k_ij`, flagged `derived=True`, `not_a_solver_result=True`, `cross_band_projected=True`). Wired as automatic cold-start fallback in `RfAutoKbPrior.query_priors` (e.g., 2.4 GHz FR4 -> 10 GHz / 28 GHz analogs) and exposed via `dkb dimensionless --dispersive` and MCP `dkb_dimensionless_analogs(..., dispersive=True)`.
- **Complex Rational VF & Folded `N+2` Coupling Matrix (`design_kb.rational_fingerprint`)**: pure-stdlib `fit_complex_loewner_vf` (Sanathanan-Koerner iteratively reweighted linear fit + Durand-Kerner complex roots), `extract_coupling_matrix_n2` (lowpass-prototype admittance fit + Givens orthogonal folding + forward reconstruction residual `reconstruction_rmse_db`), and `compare_coupling_matrices`. Exposed via `dkb wave-fingerprint --vf --coupling-matrix` and MCP `dkb_wave_fingerprint(..., include_vf=True, include_coupling_matrix=True)`.
- **OCR Auto-Axis, PDF Figure Bridge & Digitized Comparison (`design_kb.plot_digitizer`, `design_kb.connectors.pdf`, `design_kb.datasheet_compare`)**: adds lazy-imported `infer_plot_axes_from_ocr`, `digitize_image_auto`, `extract_pdf_figure_curves`, and `compare_digitized_curve` with honest graceful fallback when optional `ocr`/`pypdfium2`/`Pillow` are absent and preserving `C-030-2` Touchstone provenance headers and 4 confidence metrics.
- **Full Read-Only `contract_bridge` (`design_kb.contract_bridge`)**: adds `check_contract_file`, `query_feasibility_map`, and `inspect_rfpack_via_contract` alongside existing `audit_touchstone`, returning `available=False` honestly when `rfauto-contract` is absent.

## 0.4.0 - 2026-12-22

Upgrades knowledge packs to `.rfkb-pack v3` (`SCHEMA_V3 = "dkb.pack.v3"`) with lossless 5-table round-trip and isolated SQLite projection tables, upgrades `import_rfpack` to auto-materialize embedded `.sNp` waveforms/features/`rational_fingerprint` and accept `.rfpack.zip v2` optional keys, adds cross-band normalized-frequency shape search (`(f - f0) / BW`), activates `rational_fingerprint` across DB/CLI/MCP (56 full / 7 compact MCP tools; 31 built-in features: 20 Default ON / 11 Default OFF), and bumps SQLite schema to v12.

### Added

- **`.rfkb-pack v3` 5-Table Lossless Round-Trip (`design_kb.pack`, `design_kb.store`)**: adds `SCHEMA_V3 = "dkb.pack.v3"` (backward-compatible with `v1`/`v2`), SQLite schema v12 isolated projection tables (`pack_priors`, `pack_waveform_features`, `pack_hypergraph`) keyed by deterministic `content_sha256` so imported projections never pollute `files`, `design_facets`, `waveform_features`, or `hyperedges`. `import_pack` now imports all 5 sections atomically and idempotently; `export_pack` supports `schema="dkb.pack.v3"`, `include_imported_projections=True`, and incremental `cursor_since` metadata (`cursor`, `table_counts`). Extended `dkb pack export` with `--schema`, `--include-projections`, and `--since`.
- **`import_rfpack` Auto-Materialization & `.rfpack.zip v2` Keys (`design_kb.family_exchange`, `design_kb.connectors.rfauto_helm`)**: parses embedded `.sNp` bytes in memory to materialize `waveform_signatures`, `waveform_features`, and `rational_fingerprint` summaries, enriches `design_facets` from Touchstone metrics and sidecars (`contract_report`, `accuracy_certificate`, `corner_manifest`, `mesh_quality`, `geometry_spec`), and accepts v2 optional keys (`farfield`, `budget_context`, `thermal_drift`, `calibration_profile`, `causal_receipt`).
- **Normalized-Frequency Cross-Band Shape Search (`design_kb.waveforms`)**: adds `search_by_normalized_shape(...)` using dimensionless coordinate `u = (f - f0) / BW` (removing absolute frequency overlap requirements) with `derived=True` and `not_a_solver_result=True`. Exposed via `dkb wave-search --curve-file ... --normalized` and MCP `dkb_wave_search(..., normalized=True)`.
- **Activated `rational_fingerprint` Across DB, CLI & MCP**: wired pure-stdlib pole/Q/zero extraction into waveform indexing (`_index_features_best_effort` and `import_rfpack`), added CLI `dkb wave-fingerprint`, registered MCP tool #56 `dkb_wave_fingerprint` (exact 3-way parity `56 == 56 == 56`, compact `7`), and flipped `rational_fingerprint` to `default_enabled=True` (31 total: 20 Default ON / 11 Default OFF).

## 0.3.0 - 2026-12-22

Adds offline verified SFT/DPO trajectory export with NDA exclusion and sanitization firewall, upgrades the S-parameter plot digitizer with HSV scoring, gridline suppression, Viterbi DP tracing, multi-trace peeling, subdivided SVG Bézier sampling, and Touchstone v1.1 provenance export, expands MCP to 55 full / 7 compact tools and 31 built-in features (19 Default ON / 12 Default OFF), and adds Loop Bench v6.2 trajectory preview and bilingual glossary entries.

### Added

- **Offline Verified Design Trajectory Exporter (`design_kb.trajectory_export`)**: pure-stdlib `export_trajectories(...)` and `preview_trajectories(...)` with `TrajectoryExportRefused`, hard exclusion of `roots.nda = 1` assets and NDA-linked notes, verification classification via `contract_bridge.is_contract_verified`, `promotions`, `reviews`, `design_notes`, and `outcome_receipts`, SFT/DPO JSONL formatting (with `margin_delta` and `rejection_reason`), atomic temp-file writes, and mandatory `security.clean_and_scan` firewall (all 13 `DETECTORS` + `learn_users`). Exposed via `dkb export-trajectories`, MCP `dkb_export_trajectories`, and read-only `GET /api/trajectories/preview`.
- **S-Parameter Plot Digitizer Polish (`design_kb.plot_digitizer`)**: lazy-imported Pillow raster extraction upgraded to `colorsys.rgb_to_hsv` color likelihoods (`auto`, `blue`, `red`, `green`, `orange`, `purple`, `cyan`, `dark`), interior rectangular plot-box detection, run-length low-saturation gridline suppression, global Viterbi DP curve tracing, `digitize_image_multitrace(...)` sequential trace peeling, subdivided SVG cubic/quadratic Bézier sampling (`C/S/Q/T`), and `export_digitized_touchstone(...)` (Touchstone v1.1 `.s1p`/`.s2p` with mandatory `!` provenance headers, explicit `0.0` deg placeholder phase, and optional read-only `rfauto-contract` hygiene check). Extended `dkb digitize` with `--out-snp`, `--s21-color`, `--asset-id`, and `--check-hygiene/--no-check-hygiene`.
- **Feature Registry, MCP & Loop Bench v6.2 Sync**: registered `trajectory_export` in `BUILTIN_FEATURES` (31 total: 19 Default ON / 12 Default OFF), added `dkb_export_trajectories` (55 full / 7 compact MCP tools with exact parity across `mcp_server.py`, `mcp_content.py`, and `orchestrator.py`), added the read-only trajectory preview card in Loop Bench Verify view, and expanded the bilingual glossary from 12 to 14 terms.

## 0.2.0 - 2026-12-22

First major release after `0.1.0`: full RF/EDA engineering memory plane with Schema v8–v11 indexed facets and waveforms, 41 zero-license built-in connectors (including `rfauto-helm` / `.rfpack.zip` v1.0), 30 modular feature toggles (18 Default ON / 12 Default OFF), Loop Bench v6.2 Workbench with plain-language guided walkthrough, MCP 54-tool `full` / 7-tool `compact` profiles, neutral RFAuto family interchange, hardened security guards, and GitHub-only Release packaging (zero PyPI uploads).

### Added

- **Retrieval, Indexing & 41 Built-In Connectors**: Schema v8–v11 additive tables (`design_facets`, `waveform_signatures`, `outcome_receipts`, `waveform_features`, `inference_cache`, `hyperedges`), `BM25F` + contextual heading breadcrumbs + 75 bilingual RF synonym groups + `formula_normalizer`, high-IDF FTS5 turbo search, `SparseInvertedIndex` (MaxScore/WAND), optional `muvera_fde` multi-vector compression, optional `[analytics]` DuckDB engine (`duckdb>=1.0`) with SQLite fallback, safe `TarExpander`, static `.aedt`/`.aedtz` L1 parser + gated L2 single-file read (`dkb read`), pure-text `SonnetConnector`, `AntennaPatternConnector`, `IbisConnector`, `InstrumentTraceConnector`, `Ipc2581Connector`, `CstConnector`, and 41st connector `RfautoHelmConnector` (`run.json`, `exact_adjoint_helm` `gradients.json`, `.rfpack.zip`).
- **RF Analysis, Telemetry & Planning Helpers**: `dkb case`, `dkb accelerate`, `dkb nearest-eval`, `dkb jacobian`, `dkb wave-features`, `dkb compare-curves`, `dkb wave-search`, `dkb sparam-hygiene --port-map 12_34|13_24` (causality & mixed-mode telemetry, explicitly `is_health_verdict=False`), `dkb convergence`, `dkb compare-parts`, `dkb dimensionless`, `dkb fidelity-bias`, `dkb robustness`, `dkb hypergraph`, `dkb consolidate`, `dkb graph explain`, and `dkb design-brief`.
- **Neutral RFAuto Family Interchange v1.0 & Optional Plugins**: `family_exchange.py` (`solver-hints`, `export-targets`, `import-rfpack`, `export-rfpack`, `diagnose-symptom`, `hygiene-audit`), read-only `query_root_cause_notes` (`?mode=ro`), pre-instantiated stateless entry points `rfauto.hooks:kb`, `rfauto.candidate_gates:rfauto_kb`, and `rfauto.priors:rfauto-kb` (zero `import rfauto`, cold-start safe, never silently creates `~/.design-kb`), and optional `rfauto-contract` audit bridge.
- **Modular Features, MCP 54/7 Tools & Benchmarks**: 30 declarative feature flags (`dkb features`, `design_kb.plugins`), SEP-1821-style progressive tool discovery (`dkb manifest`, `dkb discover-tools`), `mcp_token_budget` compaction, **54 full / 7 compact MCP tools**, `dkb compat`, `dkb models doctor`, `dkb bench`, and `examples/public_arena_60s.py`.
- **Loop Bench v6.2 Workbench & Guided Onboarding**: zero-CDN ES-module UI (`Bench Dark` / `Lab Paper`, `ZH`/`EN` parity, strict CSP, `POST /api/rfpack/inspect`, empty-library demo fallback), plain-language terminology, **6-step interactive spotlight walkthrough**, collapsible **3-step quickstart card**, inline `?` tooltips, and 12-term bilingual glossary.
- **GitHub Release Workflow (`.github/workflows/release.yml`)**: builds wheel + sdist, verifies wheel build from sdist, generates `SHA256SUMS.txt`, and publishes GitHub Release assets on `v*` tags (zero PyPI/twine uploads).

### Fixed & Hardened

- **Physics, S-Parameters & Security**: direct complex `Γ = S11` Smith chart plotting, Touchstone 1.0/2.0 complex `DB` phase & multi-port wrapped rows, unified `DETECTORS` redaction engine (`design_kb.security`), NDA root enforcement, singleton `realpath` write/subprocess guards, ReDoS fixes across 40-connector dialect hardening, `.rfpack.zip` path-traversal rejection + SHA-256 verification, and CLI uninitialized-library stderr hint.
- **Cold-Start & Concurrent Safety**: `RfAutoKbGate` allows cold-start templates by default (`require_kb_prior=True` opt-in), `model_type` alias support, `CheckResult.rule_id` extraction, F-020 metadata preservation, `helm` recognition in `fidelity_tier`, and live-store lock safety across MCP tools.

## 0.1.0 - 2026-11-28

First public release. A local-first, plugin-based knowledge base for
engineering design files: read-only indexing into a SQLite library,
full-text and structured search, MCP serving (stdio and Streamable HTTP),
prior and context packs, optional connectors and an optional model layer
behind a review queue.

### Added

- **Web UI themes.** `dkb serve` comes in two complete styles — 墨 (ink dark,
  the default) and 纸 (paper light) — switched in the header and remembered
  across visits. Charts take their colours from the theme and are redrawn
  live on a switch. Still inline SVG, no external resources.
- **Explanations in the web UI.** Every tab starts with a one-sentence
  introduction and a collapsible explanation of its terms; the header has a
  glossary; hits carry a key for their score abbreviations; an empty result
  is a card with what to try instead.
- **Documentation.** A bilingual, illustrated README (`README.md` and
  `README.zh-CN.md`) with the background, a tour of the UI, the architecture,
  the format list and an honest status section, with a Mermaid architecture
  diagram. `docs/agents.md` covers attaching the server to Codex CLI, Claude
  Code, Cursor and Gemini CLI, the rules to give an agent, working prompts and
  troubleshooting.
- **Core library.** SQLite store (schema 5), ingestion pipeline, connector
  registry (built-ins plus third-party packages through the
  `design_kb.connectors` entry-point group), and the `dkb` command line.
- **Scan guarantees.** Source trees are only ever read; while a real scan
  runs, an audit-hook write guard makes this process unable to write into
  the roots. Scans are resumable and idempotent; one broken file is
  recorded as `degraded` with its reason and never stops a scan; a
  connector that reports nothing is recorded as `empty`.
- **Five levels of understanding** per file: catalog (0), parsed (1), tool
  (2, vendor tool on a copy), document (3, headings/tables/figures with
  page references), semantic (4, approved model output with evidence).
- **Connectors.** Documents: PDF (pages, headings, tables, figures; scanned
  pages through OCR), Word, PowerPoint, Excel, legacy Office formats via
  LibreOffice, HTML, EPUB, plain text and Markdown. Engineering: SPICE
  netlists, Verilog/SystemVerilog/VHDL, digital constraint sidecars,
  Touchstone/CITIfile/MDIF, CSV/TSV tables, NPY/NPZ/HDF5/MAT/Parquet,
  scripts and notebooks, CAD formats, KiCad and Eagle boards, Gerber,
  Excellon, IPC-D-356, ODB++, SVG and bitmap pictures. Ansys electronics
  projects (L2) through PyAEDT on a copy, off by default. ZIP archives are
  expanded and their members processed by their own connectors. A folder
  holding a trigger file can be claimed whole by one connector.
- **Search.** Full text over English, numbers and Chinese (CJK indexed as
  characters plus adjacent pairs; English stemmed), ranked first by how
  many of the query's words a hit holds, then bm25; each hit reports its
  coverage; `--min-coverage` requires more. Structured `--where` filters on
  JSON fields, `--kind`, `--root`, `--ext`; `dkb stats` groups counts by one
  field; `dkb coverage` shows what was understood and what still has no
  connector.
- **Evaluation.** `dkb eval` scores retrieval against a YAML case set
  (recall@k, MRR); cases needing a missing optional library are skipped,
  never passed; a look-alike file must not outrank the expected hit.
- **`dkb demo`.** One command: synthetic sample files, a library of their
  own, and a scored evaluation.
- **Prior and context packs.** `dkb prior` ranks a template family's
  historical design points with provenance (params, cost, solver tier,
  band, tool commit), never rescaling between bands or substrates and
  excluding stand-in-channel points unless asked. `dkb context` gathers,
  for a question in plain words, the family's runs, its best points and the
  passages that speak to the rest, each with its origin, within a character
  budget. `dkb graph` shows what an asset states links to.
- **Promotions.** `dkb promote`/`dkb unpromote` record a person's judgement;
  promoted designs lead the packs.
- **Incremental rescans.** Each file records its connector's version stamp,
  including the optional libraries present and the settings followed;
  installing a library or changing a setting makes the next ordinary scan
  re-read the affected files.
- **MCP server.** `dkb mcp` serves status, coverage, search, get, stats,
  prior packs, context packs, the asset graph and guarded scans as `dkb_*`
  tools, over stdio or Streamable HTTP (loopback by default; usable from a
  plain JSON-RPC client).
- **Optional model layer.** OpenAI-compatible chat/vision endpoints
  (configured, never assumed; the API key is read from an environment
  variable at call time and never stored), a review queue where extracted
  values are kept only when the model's supporting quote appears verbatim
  in the document, and approval as level-4 assets with full provenance.
  Vectors from the built-in word-hashing encoder or a local ONNX model;
  `dkb embed` / `dkb similar`; reciprocal rank fusion.
- **Scrubbed exports.** `dkb export` writes selected assets (JSON,
  Markdown, and a portable mini-library), scrubbed of machine details and
  then checked; while the check recognises anything the pack is refused;
  NDA roots never leave.
- **Warm-start benchmark** (`benchmarks/`): a paired protocol (cold vs
  history-fed vs random-fed) with per-pair histories, post-call checks and
  recorded results; on the one task measured so far, warm-starting from
  history saved nothing.
- **Relations between assets (schema 6).** Read out of what the assets record
  by fixed rules: a run uses a template and fired on rules, a trial is derived
  from its run, a curve measures a run, a passage is part of its document, a
  rule applies to a family, a design note is supported by its evidence. A
  scan derives them for what it writes; `dkb graph build | stats | neighbors`
  make and show them. `dkb search --graph` and `graph_expand` over MCP walk
  them from the best hits (Personalized PageRank) and list what they lead to
  besides the hits, each with its path; the ranking of the hits is unchanged.
- **Design notes.** What was learned, held to verbatim quotes that are
  checked before anything is written. `dkb note add | list | show | approve |
  reject | supersede`; over MCP `dkb_record_note` records a model's note as
  `pending_review` until a person approves it. Superseded notes stay on record
  and stop taking part. Context packs and diagnoses carry the notes that take
  part.
- **Trade-offs and transfer.** `dkb pareto` / `dkb_pareto_front`: the Pareto
  front of a family's recorded points over several metrics, every point with
  its asset id. The points are the whole runs that recorded an outcome plus
  the trials with a recorded cost: on a real library the trials each hold one
  metric, and a front over two came out empty until the runs were read too.
  `dkb transfer-prior` / `dkb_transfer_prior`: the nearest recorded tasks for
  a band or substrate with no exact match, ranking-consistency weights, and a
  first-order wavelength scaling — labelled as derived on every number, to be
  checked with a solver.
- **Training sets.** `dkb export-dataset`: one row per recorded design point,
  split by whole runs or studies so no group lands in two splits, with a
  dataset card; the privacy check can refuse the whole export. `--points`
  reads trials (default), whole runs, or both.
- **MCP 2.x.** Four read-only resource templates (`dkb://asset/{id}`,
  `dkb://template/{name}/summary`, `dkb://prior/{template}`,
  `dkb://rules/{topic}`), three workflow prompts (`rf-design-kickoff`,
  `rf-debug-s-param`, `rf-post-run-review`), annotations on every tool and
  output schemas on the four most used ones.
- **Layout files.** A `gds` connector reads GDSII record by record without
  any extra: cells and references, layers and datatypes, the unit, the extent
  and the drawn coverage per top layer — computed values under `derived`, with
  their method. OASIS and exact areas come with the optional `gds` extra
  (gdstk, BSL-1.0); without it an OASIS file is registered as before.
- **Scientific PDFs through Docling.** With `[ingest] pdf_backend = "docling"`
  PDFs are read through IBM Docling (reading order, borderless tables,
  formulas as LaTeX; optional `docling` extra). It runs only when a local
  folder of model artifacts is configured and present: otherwise the default
  reader takes the file and the document says why. Nothing is downloaded.
  This backend is tested against a stand-in; it has not yet been run with the
  real package.
- **S-parameter files.** Touchstone 2.0, CITIfile and MDIF data points are
  read. Where the data allows, a curve also records its −10 dB bandwidth per
  reflection parameter, its reciprocity deviation and its largest singular
  value, under `derived.quality` with the method stated.
- **Array files.** NPY, NPZ, HDF5, MAT and Parquet files record, within a
  value budget, the count, minimum, maximum, mean and NaN count of each
  numeric array, and the first and last value of what looks like a frequency
  axis; what was skipped says why.
- **Substrate constants a person attested.** `[substrates]` in `dkb.toml`
  gives the permittivity (and thickness, if wanted) of the laminates designs
  record by name. `dkb transfer-prior` uses it per recorded substrate — the
  thickness can also be read off a name like `ro4350b_h0.508` — and leaves a
  source unscaled, saying so, where nobody stated the numbers.
- **Vector index backends.** Vectors are looked up through a pluggable index
  (`[models] vector_index`): the exact scan, `usearch` (Apache-2.0) or
  `sqlite-vec` (MIT/Apache-2.0) from the optional `ann` extra. An index file
  carries a health stamp of the vectors table and is rebuilt, never trusted,
  when they disagree. Empty (the default) stays with the exact scan up to
  200,000 vectors: measured on a real library of 31,864, the approximate graph
  was 1.75 times faster and missed 6–9% of the top ten on real questions.
- **Copies of one text (schema 7).** `dkb dedup report | mark` finds which
  assets are copies of which (an exact match of the normalised text, or a
  near match by the words two texts share within one asset kind) and picks the asset
  that stands for each group by where it sits. Once marked, search folds the
  copies behind one hit and lists the others on it, `dkb embed` gives a vector
  to the one asset that stands for them, the `near_duplicate_of` relation says
  where else a text is, and an evaluation case is answered by a copy only when
  its text is the very same. On a real library of 89,111 texts: 43,286 copies
  (21,285 exact, 22,001 near) in 9,547 groups, found in 45 s.
- **RF charts in the local page.** `dkb serve` draws S-parameter curves in dB
  with the target band, an S11 Smith chart where the file records phase, and
  the Pareto front of a template family, as inline SVG; the page loads nothing
  from outside and escapes everything a file put into it.
- **Documentation** under `docs/`, and this changelog.

### Hardening

- An adversarial suite (`tests/test_hostile.py`, 64 tests, all fixtures built
  in code) attacks every reader with hostile files: zip bombs and lying sizes,
  path traversal, empty and NUL-bearing member names, nested archives, XML
  entity expansion and billion-laughs payloads, scripts and event handlers in
  HTML and SVG, decompression bombs, private EXIF, non-numeric and huge CAD
  coordinates, encrypted and malformed PDFs, Office files with macros and
  sheets that claim a million rows, JSON and YAML bombs, recursive aliases,
  object-construction tags, trigger files that claim paths outside their
  folder, files that vanish mid-scan, and a connector that tries to write into
  the source. Each must end as a recorded failure or a truthful note, inside
  the time and size caps, with the source tree unchanged.
- What the suite found and this release fixes: one file's failure could stop a
  whole scan; the size an archive's directory claims was trusted for hashing
  and for scratch writes; a member whose hash had been skipped degraded its
  whole archive; non-numeric CAD coordinates crashed the reader; a YAML alias
  bomb was serialised before anyone looked at its size; PDF reading had no
  time budget and scanned pages were rendered without a pixel budget; macros
  in Office files went unreported; the OCR pixel budget did not apply to
  pictures given by path; `.aedtz` projects were unpacked with `extractall`.

### Fixed

- The write guard resolved names relative to the working directory, so on
  Linux a `shutil.rmtree` walking with a directory descriptor could delete
  files inside a read-only root before the guard stopped the top-level call.
  Relative names are now resolved against the descriptor, and the guard's
  error keeps its message when a caller rewrites the exception's filename.
- Archive member names are read as POSIX paths on every platform: a backslash
  is a separator, and a drive-qualified or `..`-escaping name is skipped. On
  Linux, a backslash-written parent traversal and a drive-qualified absolute
  name used to become ordinary files.
- A file that exists but cannot be read is recorded as `degraded` with the
  reason instead of failing the scan; a file that vanishes mid-scan is still
  a failure, as before.

### Changed

- With a reranker the final order gives partial word coverage and alias hits
  a bonus proportional to the reranker's confidence (a hit on every word
  keeps its absolute one), penalises registry-dump records and stand-in
  channel runs, and widens the pool when nothing in it scores 0.12. On a
  real library a 32-question set went from recall@5 0.9375 and MRR 0.7729
  to 0.9688 and 0.8198; a 22-question set over samples did not move.
- `dkb eval` reports nDCG@k, MAP and latency percentiles, takes `--diff`
  between two saved reports and `--tasks` for a design-assist task set
  (`examples/eval_design_tasks.yaml`).
- A dataset export retries the final rename of its folder: on Windows a
  virus scanner or the indexer holds a just-written file for a moment.
- `dkb graph ASSET_ID` became `dkb graph show ASSET_ID`; `dkb graph` is now a
  group with `build`, `stats`, `neighbors` and `show`.
- `dkb status` reports the relations (`edges`) and the design notes.
- CAD assets say in words what was counted ("STL 2 facets 6 points"), so that
  it can be searched for; a binary OBJ and a compressed VRML are registered,
  not read as text.
- An archive member is stale only when the connector that actually read it
  changed. Before, several connectors sharing an extension made the archive
  expand again on every scan.
- The table connector's limits (`table_max_mb`, `table_max_rows`) are ingest
  settings and part of its version stamp.
- Since the first internal commits: ranking by query-word coverage with
  stop words removed; the full-text index gained English stemming (schema
  5, older libraries are rebuilt automatically); `dkb search --min-coverage`
  replaced nothing-for-a-missing-word behaviour.

[Unreleased]: format connectors keep being added; see docs/limits.md for
known gaps.
