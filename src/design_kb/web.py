"""Minimal read-only local loopback web UI for searching, priors, diagnosis, and verification."""

from __future__ import annotations

import json
import math
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from .config import LibraryConfig
from .connectors.sparam_file import read_curve
from .context import context_pack
from .pareto import _drop_unrecorded_cost, _gather_points, compute_pareto_front
from .prior_export import parse_bound_flag
from .service import (
    compare_design_assets,
    diagnose_design_issue,
    export_prior_spec,
    find_designs_by_spec,
    prior_bounds,
    search_assets,
    verify_answer_citations,
)
from .store import Store
from .synonyms import load_library_synonyms
from .vectors import encoder_cached, reranker_cached

_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="dark light">
<title>design-kb · Local Library</title>
<style>
  /* Two complete themes driven by tokens: 墨 (dark, the default) and 纸 (paper light).
     Everything — page, cards, forms, charts, the dialog — reads these variables, so
     the switch is one attribute on <html> and a repaint of the charts. */
  :root {
    color-scheme: dark;
    --bg: #0c1117; --bg-glow: #152334;
    --card: #141c26; --card-2: #1a2432; --field: #101823;
    --ink: #e6edf5; --muted: #8fa0b3; --faint: #64788d;
    --accent: #38bdf8; --accent-hi: #62c8fb; --accent-ink: #06202e;
    --accent-soft: rgba(56, 189, 248, 0.13);
    --ok: #34d399; --ok-soft: rgba(52, 211, 153, 0.13);
    --bad: #f87171; --bad-soft: rgba(248, 113, 113, 0.13);
    --line: #24334a; --line-soft: #1b2637;
    --chart-bg: #0a0f15; --chart-grid: #233145; --chart-grid-soft: #17263a;
    --chart-ink: #8fa0b3; --chart-smith: #3d4d63;
    --chart-band: #38bdf8; --chart-warn: #f87171;
    --chart-front: #38bdf8; --chart-dim: #7f92a6; --chart-dot-stroke: #0a0f15;
    --shadow: 0 1px 2px rgba(0, 0, 0, 0.4), 0 6px 18px rgba(0, 0, 0, 0.25);
    --shadow-big: 0 12px 44px rgba(0, 0, 0, 0.5);
  }
  [data-theme="light"] {
    color-scheme: light;
    --bg: #f4f1e9; --bg-glow: #fdfcf8;
    --card: #ffffff; --card-2: #f0ede3; --field: #fbfaf5;
    --ink: #202b3a; --muted: #63717f; --faint: #98a4b3;
    --accent: #0868a8; --accent-hi: #2b8ed0; --accent-ink: #ffffff;
    --accent-soft: rgba(8, 104, 168, 0.10);
    --ok: #0e7c47; --ok-soft: rgba(14, 124, 71, 0.10);
    --bad: #c0392b; --bad-soft: rgba(192, 57, 43, 0.10);
    --line: #ded9cb; --line-soft: #e9e5da;
    --chart-bg: #ffffff; --chart-grid: #e3dfd3; --chart-grid-soft: #edeadd;
    --chart-ink: #63717f; --chart-smith: #b3ac9c;
    --chart-band: #0868a8; --chart-warn: #c0392b;
    --chart-front: #0868a8; --chart-dim: #9aa5b5; --chart-dot-stroke: #ffffff;
    --shadow: 0 1px 2px rgba(32, 43, 58, 0.05), 0 5px 16px rgba(32, 43, 58, 0.07);
    --shadow-big: 0 14px 48px rgba(32, 43, 58, 0.18);
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; line-height: 1.55;
    font-family: "Segoe UI", system-ui, -apple-system, "PingFang SC", "Microsoft YaHei", sans-serif;
    color: var(--ink);
    background-color: var(--bg);
    background-image: radial-gradient(1100px 640px at 82% -160px, var(--bg-glow), transparent);
    background-attachment: fixed;
    transition: background-color 0.25s ease, color 0.25s ease;
  }
  ::-webkit-scrollbar { width: 10px; height: 10px; }
  ::-webkit-scrollbar-thumb { background: var(--line); border-radius: 8px; }
  ::-webkit-scrollbar-thumb:hover { background: var(--faint); }
  ::-webkit-scrollbar-track { background: transparent; }
  header {
    position: sticky; top: 0; z-index: 20;
    padding: 12px 26px;
    display: flex; flex-wrap: wrap; gap: 12px; align-items: center; justify-content: space-between;
    border-bottom: 1px solid var(--line-soft);
    background: var(--bg);
    background: color-mix(in srgb, var(--bg) 78%, transparent);
    backdrop-filter: blur(10px);
  }
  .brand { display: flex; align-items: center; gap: 10px; min-width: 0; }
  .logo { width: 22px; height: 22px; color: var(--accent); flex: none; }
  header h1 { margin: 0; font-size: 17px; letter-spacing: 0.4px; display: flex; align-items: center; gap: 10px; min-width: 0; }
  .head-right { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
  .pill {
    font-size: 12px; color: var(--muted); background: var(--card);
    border: 1px solid var(--line-soft); padding: 4px 12px; border-radius: 999px;
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 60vw;
  }
  .theme-sw { display: inline-flex; gap: 2px; background: var(--card-2); border: 1px solid var(--line-soft); border-radius: 999px; padding: 3px; }
  .sw-btn {
    background: transparent; color: var(--muted); border: none; cursor: pointer;
    padding: 4px 14px; border-radius: 999px; font-size: 12px; font-weight: 600; letter-spacing: 1px;
  }
  .sw-btn:hover { color: var(--ink); }
  .sw-btn.active { background: var(--accent); color: var(--accent-ink); }
  main { max-width: 1140px; margin: 20px auto; padding: 0 22px 56px; }
  .tabs {
    display: flex; flex-wrap: wrap; gap: 4px; margin-bottom: 18px;
    background: var(--card-2); border: 1px solid var(--line-soft);
    border-radius: 12px; padding: 5px;
  }
  .tab {
    background: transparent; color: var(--muted); border: none; border-radius: 9px;
    padding: 8px 15px; cursor: pointer; font-size: 13px; font-weight: 600;
    transition: background 0.15s ease, color 0.15s ease;
  }
  .tab:hover { color: var(--ink); background: var(--accent-soft); }
  .tab.active { background: var(--accent); color: var(--accent-ink); box-shadow: var(--shadow); }
  .pane { display: none; }
  .pane.active { display: block; animation: rise 0.18s ease; }
  @keyframes rise { from { opacity: 0; transform: translateY(4px); } to { opacity: 1; transform: none; } }
  .bar { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 10px; align-items: center; }
  .chips { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 14px; }
  .chip {
    background: var(--card); color: var(--muted); border: 1px solid var(--line-soft);
    border-radius: 999px; padding: 4px 12px; font-size: 12px; cursor: pointer;
    transition: color 0.15s ease, border-color 0.15s ease;
  }
  .chip:hover { color: var(--accent); border-color: var(--accent); }
  .chip.active { color: var(--accent); border-color: var(--accent); background: var(--accent-soft); }
  input, select, textarea, button {
    font-family: inherit; font-size: 14px; border-radius: 8px;
    transition: border-color 0.15s ease, box-shadow 0.15s ease, background 0.15s ease;
  }
  input, select, textarea {
    background: var(--field); color: var(--ink); border: 1px solid var(--line);
    padding: 8px 12px;
  }
  input:focus, select:focus, textarea:focus {
    outline: none; border-color: var(--accent); box-shadow: 0 0 0 3px var(--accent-soft);
  }
  input#q, input#dq { flex: 1 1 300px; }
  textarea { width: 100%; min-height: 130px; font-family: ui-monospace, Consolas, monospace; font-size: 12px; }
  button {
    background: linear-gradient(180deg, var(--accent-hi), var(--accent));
    color: var(--accent-ink); font-weight: 600; border: none; cursor: pointer;
    padding: 8px 16px; box-shadow: var(--shadow);
  }
  button:hover { filter: brightness(1.07); }
  button:active { transform: translateY(1px); box-shadow: none; }
  button.sec { background: var(--card); color: var(--ink); border: 1px solid var(--line); box-shadow: none; }
  button.sec:hover { border-color: var(--accent); color: var(--accent); filter: none; }
  .meta { color: var(--muted); font-size: 13px; margin: 12px 0; }
  .hit {
    background: var(--card); border: 1px solid var(--line-soft); border-radius: 12px;
    padding: 14px 17px; margin-bottom: 10px; cursor: pointer; box-shadow: var(--shadow);
    transition: border-color 0.15s ease, transform 0.15s ease, background 0.25s ease;
  }
  .hit:hover { border-color: var(--accent); transform: translateY(-1px); }
  .hit-head { display: flex; flex-wrap: wrap; gap: 8px; align-items: baseline; justify-content: space-between; }
  .kind {
    font-size: 11px; text-transform: uppercase; letter-spacing: 0.4px;
    color: var(--accent); background: var(--accent-soft);
    padding: 2px 8px; border-radius: 5px;
  }
  .badge-ok { font-size: 11px; color: var(--ok); background: var(--ok-soft); padding: 2px 8px; border-radius: 5px; font-weight: 700; }
  .badge-bad { font-size: 11px; color: var(--bad); background: var(--bad-soft); padding: 2px 8px; border-radius: 5px; font-weight: 700; }
  .title { font-weight: 600; margin-left: 7px; }
  .scores { font-size: 12px; color: var(--faint); font-family: ui-monospace, Consolas, monospace; }
  .src { font-size: 12px; color: var(--muted); margin-top: 5px; word-break: break-all; }
  .snip {
    margin-top: 9px; font-size: 13px; color: var(--ink); white-space: pre-wrap;
    border-left: 3px solid var(--line); padding-left: 10px; opacity: 0.92;
  }
  .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(230px, 1fr)); gap: 12px; margin-bottom: 12px; }
  .box-card { background: var(--card); border: 1px solid var(--line-soft); border-radius: 12px; padding: 14px 16px; box-shadow: var(--shadow); }
  .box-card h4 { margin: 0 0 8px; font-size: 13px; color: var(--accent); }
  table { width: 100%; border-collapse: collapse; font-size: 13px; margin-top: 8px; }
  th { text-transform: uppercase; font-size: 11px; letter-spacing: 0.5px; color: var(--faint); border-bottom: 2px solid var(--line); }
  th, td { padding: 7px 10px; text-align: left; }
  td { border-bottom: 1px solid var(--line-soft); }
  tbody tr:hover td, tr:hover td { background: var(--accent-soft); }
  code { background: var(--card-2); border-radius: 4px; padding: 1px 6px; font-family: ui-monospace, Consolas, monospace; font-size: 12px; }
  dialog {
    background: var(--card); color: var(--ink); border: 1px solid var(--line);
    border-radius: 14px; max-width: 880px; width: 92%; max-height: 85vh; padding: 22px;
    box-shadow: var(--shadow-big);
  }
  dialog::backdrop { background: rgba(4, 8, 14, 0.66); backdrop-filter: blur(2px); }
  [data-theme="light"] dialog::backdrop { background: rgba(32, 43, 58, 0.35); }
  pre {
    background: var(--chart-bg); color: var(--ink); border: 1px solid var(--line-soft);
    border-radius: 8px; padding: 13px; overflow: auto; max-height: 36vh; font-size: 12px;
    white-space: pre-wrap; font-family: ui-monospace, Consolas, monospace;
  }
  .chart-card { background: var(--card); border: 1px solid var(--line-soft); border-radius: 12px; padding: 16px; margin-bottom: 14px; box-shadow: var(--shadow); }
  .chart-card h4 { margin: 0 0 10px; font-size: 13px; color: var(--accent); }
  .charts { display: flex; flex-wrap: wrap; gap: 14px; align-items: flex-start; }
  .charts svg { background: var(--chart-bg); border: 1px solid var(--line-soft); border-radius: 10px; }
  .legend { display: flex; flex-wrap: wrap; gap: 12px; margin: 10px 0 4px; font-size: 12px; }
  .legend span { display: inline-flex; align-items: center; gap: 6px; color: var(--muted); max-width: 100%; }
  .legend i { width: 14px; height: 3px; display: inline-block; border-radius: 2px; flex: none; }
  /* A short "what is this" card at the top of every pane: newcomers meet each
     concept with one sentence, and can open the longer explanation. */
  .concept {
    display: flex; gap: 12px; align-items: flex-start;
    background: var(--accent-soft); border: 1px solid transparent;
    border-left: 3px solid var(--accent); border-radius: 10px;
    padding: 11px 15px; margin-bottom: 14px; font-size: 13px;
  }
  .concept .c-icon {
    flex: none; width: 20px; height: 20px; margin-top: 1px; border-radius: 50%;
    background: var(--accent); color: var(--accent-ink);
    display: flex; align-items: center; justify-content: center;
    font-size: 12px; font-weight: 700; font-style: normal;
  }
  .concept-body { min-width: 0; }
  .concept-body b { color: var(--ink); }
  .concept-body .c-more { color: var(--muted); margin-top: 4px; }
  .concept summary { cursor: pointer; color: var(--muted); font-size: 12px; margin-top: 4px; width: fit-content; }
  .concept summary:hover { color: var(--accent); }
  .concept details[open] summary { margin-bottom: 4px; }
  .concept dl { margin: 6px 0 0; display: grid; grid-template-columns: max-content 1fr; gap: 3px 10px; font-size: 12px; }
  .concept dt { color: var(--accent); font-weight: 600; }
  .concept dd { margin: 0; color: var(--muted); }
  .score-key { display: flex; flex-wrap: wrap; gap: 4px 14px; margin: 8px 0 14px; font-size: 12px; color: var(--faint); }
  .score-key span { cursor: help; border-bottom: 1px dotted var(--line); }
  .empty {
    display: flex; flex-direction: column; align-items: center; gap: 10px;
    padding: 44px 20px; color: var(--muted); text-align: center;
    border: 1px dashed var(--line); border-radius: 12px; background: var(--card);
  }
  .empty svg { width: 34px; height: 34px; color: var(--faint); }
  .empty p { margin: 0; font-size: 13px; max-width: 520px; }
  .term-btn {
    background: transparent; color: var(--muted); border: 1px solid var(--line-soft);
    border-radius: 999px; padding: 4px 12px; font-size: 12px; font-weight: 600; box-shadow: none;
  }
  .term-btn:hover { color: var(--accent); border-color: var(--accent); filter: none; }
  #gloss { max-width: 760px; }
  #gloss dl { display: grid; grid-template-columns: max-content 1fr; gap: 10px 16px; font-size: 13px; }
  #gloss dt { color: var(--accent); font-weight: 600; white-space: nowrap; }
  #gloss dd { margin: 0; color: var(--muted); }
  #gloss h4 { margin: 18px 0 8px; font-size: 13px; color: var(--ink); }
  #gloss h4:first-of-type { margin-top: 0; }
</style>
<script>
// Remembered theme goes on <html> before the first paint so there is no flash.
try { document.documentElement.dataset.theme = localStorage.getItem("dkb-theme") || "dark"; } catch (e) {}
</script>
</head>
<body>
<header>
  <div class="brand">
    <svg class="logo" viewBox="0 0 24 24" aria-hidden="true">
      <path d="M2 15c2.5 0 2.5-7 5-7s2.5 7 5 7 2.5-7 5-7 2.5 7 5 7" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"/>
    </svg>
    <h1>design-kb <span class="pill" id="stats">loading...</span></h1>
  </div>
  <div class="head-right">
    <div class="pill" id="models"></div>
    <button class="term-btn" type="button" onclick="document.getElementById('gloss').showModal()">术语表</button>
    <div class="theme-sw" role="group" aria-label="界面风格">
      <button class="sw-btn" type="button" data-set-theme="dark" title="墨 · 深色（默认）">墨</button>
      <button class="sw-btn" type="button" data-set-theme="light" title="纸 · 浅色">纸</button>
    </div>
  </div>
</header>
<main>
  <div class="tabs">
    <button class="tab active" data-tab="search">检索 / Context</button>
    <button class="tab" data-tab="prior">先验范围 (Prior Pack)</button>
    <button class="tab" data-tab="diagnose">调参诊断 (Diagnose)</button>
    <button class="tab" data-tab="find">按指标找设计 (Find / Compare)</button>
    <button class="tab" data-tab="curves">S参数曲线 (Curves / Smith)</button>
    <button class="tab" data-tab="pareto">权衡 (Pareto)</button>
    <button class="tab" data-tab="verify">引文核验 (Verify)</button>
  </div>

  <section class="pane active" id="pane-search">
    <div class="concept">
      <i class="c-icon">i</i>
      <div class="concept-body">
        <b>检索：</b>用自然语言问工程问题，拿回库里的“资产”——文件被读懂后切出的可检索片段，每条都写着它来自哪个文件、哪一段。
        <details>
          <summary>这些分数和词是什么意思？</summary>
          <dl>
            <dt>资产 (asset)</dt><dd>一个文件被读懂后切出的单元：一段正文、一张表、一条设计运行、一条规则。检索和核验都以资产为单位。</dd>
            <dt>覆盖率 cov</dt><dd>你的问题里有多少个词出现在这条资产里。100% 表示每个词都命中；缺词也不会一无所获，只是排得更低。</dd>
            <dt>相似度 sim</dt><dd>向量检索给出的语义相似度（意译、跨语言也能召回），不是关键词命中。</dd>
            <dt>重排分 rr</dt><dd>重排器通读候选后的相关性打分，排序最终主要看它。</dd>
            <dt>hybrid</dt><dd>词检索与向量检索各出一份候选，再融合、重排；副本只占一个位置，其余副本列在该条命中上。</dd>
          </dl>
        </details>
      </div>
    </div>
    <div class="bar">
      <input id="q" placeholder="输入工程问题、参数或报错（支持中英文跨语言检索）..." autofocus>
      <select id="mode">
        <option value="auto">auto (hybrid)</option>
        <option value="hybrid">hybrid</option>
        <option value="vector">vector</option>
        <option value="word">word</option>
      </select>
      <input id="kind" placeholder="kind (可选)" style="width:120px">
      <input id="root" placeholder="root (可选)" style="width:120px">
      <button id="btnSearch">检索</button>
      <button id="btnCtx" class="sec">Context Pack</button>
    </div>
    <div class="chips" id="kindChips">
      <span class="chip active" data-kind="">全部</span>
      <span class="chip" data-kind="design_run">design_run</span>
      <span class="chip" data-kind="eval_point">eval_point</span>
      <span class="chip" data-kind="rule">rule</span>
      <span class="chip" data-kind="sensitivity_ranking">sensitivity_ranking</span>
      <span class="chip" data-kind="verified_design">verified_design</span>
      <span class="chip" data-kind="section">section</span>
    </div>
    <div class="meta" id="meta">输入关键词回车开始检索，或点击上方快捷筛选标签。</div>
    <div class="score-key">
      <span title="问题里的词被这条资产命中的比例">cov 词覆盖</span>
      <span title="向量检索的语义相似度">sim 语义相似</span>
      <span title="重排器的相关性打分">rr 重排分</span>
      <span title="词检索与向量检索融合">hybrid 混合检索</span>
      <span title="点击任意命中查看原文、字段与出处">点击命中可打开资产</span>
    </div>
    <div id="results"></div>
  </section>

  <section class="pane" id="pane-prior">
    <div class="concept">
      <i class="c-icon">i</i>
      <div class="concept-body">
        <b>先验范围：</b>从同一模板族的历史记录里，估计这次设计“值得在什么范围内找参数”。它只整理已记录的值，不是本库算出的设计答案。
        <details>
          <summary>模板族、IQR、allow_fake 是什么？</summary>
          <dl>
            <dt>模板族 (template_family)</dt><dd>同一类电路/器件的设计，例如所有 wilkinson_power_divider 运行归为一族；先验只在一族之内统计。</dd>
            <dt>IQR 分位数界定</dt><dd>只取中间 50% 的记录再留余量，抗离群值；minmax 是取极小极大，容易被一次异常记录撑大。</dd>
            <dt>allow_fake</dt><dd>是否把“替身通道”的运行（不接真实求解器的快速试跑）也当证据。默认关，因为它们不代表真实仿真结果。</dd>
            <dt>派生 (derived)</dt><dd>这个范围是从记录推算出来的视图，页面上会标出来；原始记录永远可追溯到具体运行。</dd>
          </dl>
        </details>
      </div>
    </div>
    <div class="bar">
      <select id="pTpl"><option value="">选择模板 (template_family)...</option></select>
      <input id="pF0" placeholder="中心频率 f0 GHz (可选)" style="width:170px">
      <input id="pSub" placeholder="基板 substrate (可选)" style="width:170px">
      <select id="pMethod">
        <option value="iqr">IQR 分位数界定 (iqr)</option>
        <option value="minmax">极值包络 (minmax)</option>
      </select>
      <label class="pill"><input type="checkbox" id="pFake" style="width:auto;margin-right:4px">allow_fake</label>
      <button id="btnPrior">获取先验包</button>
    </div>
    <div class="meta" id="pMeta">选择模板并查询历史最优点与推荐搜索范围。</div>
    <div id="pBody"></div>
  </section>

  <section class="pane" id="pane-diagnose">
    <div class="concept">
      <i class="c-icon">i</i>
      <div class="concept-body">
        <b>调参诊断：</b>描述现象（例如“S11 谐振偏高”），把库里记录的诊断规则、参数敏感度和先验范围串成一份带出处的建议。
        <details>
          <summary>规则、敏感度、引文是什么？</summary>
          <dl>
            <dt>规则 (rule)</dt><dd>知识库里一条固定写法的经验，如“检查馈电位置是否过短”；本库只转述它，不自己下判断。</dd>
            <dt>敏感度排序</dt><dd>历史记录里哪个参数对指标影响最大（derived 视图），用来决定先调谁。</dd>
            <dt>引文</dt><dd>每条建议都附一段必须在原文里逐字存在的引文；可一键跳到“引文核验”核对。</dd>
          </dl>
        </details>
      </div>
    </div>
    <div class="bar">
      <input id="dq" placeholder="描述现象或需求，例如: 2.4GHz 功分器 S11 谐振偏高...">
      <input id="dTpl" placeholder="template (可选)" style="width:160px">
      <button id="btnDiag">生成调参诊断</button>
      <button id="btnDiagVerify" class="sec" style="display:none">一键核验全部引文</button>
    </div>
    <div class="meta" id="dMeta">串联规则 (rule)、敏感度排序 (sensitivity_ranking) 与先验推荐范围。</div>
    <div id="dBody"></div>
  </section>

  <section class="pane" id="pane-verify">
    <div class="concept">
      <i class="c-icon">i</i>
      <div class="concept-body">
        <b>引文核验：</b>给一段“某条资产说过某句话”，逐字回原文核对。核验通过才说明这句话确实有出处，适合检查模型回答或笔记里的引用。
        <details>
          <summary>怎么用？</summary>
          <dl>
            <dt>单条</dt><dd>填资产 id 和引文片段，先校验一条。</dd>
            <dt>批量</dt><dd>粘贴引用列表 JSON（每条带 claim / asset_id / quote），一次核验全部。</dd>
            <dt>结果</dt><dd>VERIFIED 表示引文逐字出现在该资产原文里；FAILED 给出原因（找不到资产、文字对不上）。</dd>
          </dl>
        </details>
      </div>
    </div>
    <div class="bar">
      <input id="vId" placeholder="单个快速校验: asset_id" style="width:220px">
      <input id="vQuote" placeholder="原文 quote 片段" style="flex:1 1 240px">
      <button id="btnVerifySingle" class="sec">单条校验并填入</button>
      <button id="btnVerify">批量校验 JSON</button>
    </div>
    <textarea id="vJson" placeholder='[{"claim": "S11 rule", "asset_id": "<id>", "quote": "检查馈电位置是否过短"}]'></textarea>
    <div class="meta" id="vMeta">粘贴引用列表 JSON，点击批量校验以核对每个参数与引文的真实出处。</div>
    <div id="vBody"></div>
  </section>

  <section class="pane" id="pane-find">
    <div class="concept">
      <i class="c-icon">i</i>
      <div class="concept-body">
        <b>按指标找设计：</b>反过来查——“我要 2.3–2.5 GHz、S11 低于 −15 dB”，库里做过的哪些真实设计满足？勾选两条以上还能横向对比。
        <details>
          <summary>看哪些字段？</summary>
          <dl>
            <dt>fidelity_tier</dt><dd>这条设计的证据等级：hfss / openems 是真实求解器，fake 是替身通道。等级不同不能直接相提并论。</dd>
            <dt>margin</dt><dd>指标准则的余量（例如 S11 比门槛好多少 dB），越大越稳。</dd>
            <dt>对比</dt><dd>列出参数差异与“参数→指标”的经验趋势（pearson r 或斜率），都是从记录派生的，不是仿真结论。</dd>
          </dl>
        </details>
      </div>
    </div>
    <div class="bar">
      <input id="fBand" placeholder="频带 LOW,HIGH GHz (如 2.3,2.5)" style="width:185px">
      <input id="fS11" placeholder="S11上限 dB (如 -15)" style="width:145px">
      <input id="fS21" placeholder="S21下限 dB (如 -4)" style="width:145px">
      <input id="fSub" placeholder="基板 (如 ro4350b)" style="width:150px">
      <input id="fTpl" placeholder="模板 (可选)" style="width:160px">
      <button id="btnFind">按指标检索</button>
      <button id="btnDoCmp" class="sec" style="display:none">对比选中项</button>
    </div>
    <div class="meta" id="fMeta">输入电气指标反查满足条件的历史真实设计，勾选 2–10 项可横向对比参数差异与经验斜率。</div>
    <div id="fBody"></div>
  </section>

  <section class="pane" id="pane-curves">
    <div class="concept">
      <i class="c-icon">i</i>
      <div class="concept-body">
        <b>S 参数曲线：</b>把库里记录下来的 S 参数文件画成幅频曲线和史密斯圆图，用来直接看“这条设计到底长什么样”。
        <details>
          <summary>这些图怎么看？</summary>
          <dl>
            <dt>S 参数文件</dt><dd>Touchstone（.s2p/.s3p…）、CITIfile、MDIF 或运行目录里的 sparams.csv，扫描时就地只读解析。</dd>
            <dt>dB 幅频曲线</dt><dd>每个端口的反射/传输幅度；红色虚线是 −10 dB 参考，蓝色带是你（或记录里）给的目标频带。</dd>
            <dt>史密斯圆图</dt><dd>把复反射系数画在阻抗圆图上；只有 dB 幅度、没有相位的文件画不出来，页面会写明原因。</dd>
            <dt>虚线样式</dt><dd>同一条文件里的不同 S 参数用不同虚线区分，颜色区分文件。</dd>
          </dl>
        </details>
      </div>
    </div>
    <div class="bar">
      <button id="btnCurveList" class="sec">列出曲线资产</button>
      <input id="cBandLow" placeholder="频带下限 GHz (可选)" style="width:160px">
      <input id="cBandHigh" placeholder="频带上限 GHz (可选)" style="width:160px">
      <button id="btnDrawCurves" style="display:none">绘制选中曲线</button>
    </div>
    <div class="meta" id="cMeta">列出库中的 S 参数文件 (kind=s_param)，勾选若干条（最多取前 8 条），画出各参数的 dB 幅频曲线与 S11 史密斯圆图；频带留空时用记录里已知的目标频带。</div>
    <div id="cList"></div>
    <div id="cBody"></div>
  </section>

  <section class="pane" id="pane-pareto">
    <div class="concept">
      <i class="c-icon">i</i>
      <div class="concept-body">
        <b>权衡 (Pareto)：</b>在“两个指标都好”的前提下，看看历史记录里哪些设计已经无法再改进——这些点连起来就是前沿，其余的都被某个点全面超过。
        <details>
          <summary>怎么读这张图？</summary>
          <dl>
            <dt>前沿点</dt><dd>没有任何已记录点能在不牺牲另一个指标的情况下超过它；亮色大点。</dd>
            <dt>被支配点</dt><dd>存在另一个记录点两项都不差、至少一项更好；暗色小点，通常可以忽略。</dd>
            <dt>目标方向</dt><dd>每个指标选 min（越小越好，如插损、cost）或 max（越大越好，如隔离）。</dd>
            <dt>点击</dt><dd>点开某个点看完整资产与参数；图只画记录里真实存在、两项都有数值的点。</dd>
          </dl>
        </details>
      </div>
    </div>
    <div class="bar">
      <select id="paTpl"><option value="">选择模板 (template_family)...</option></select>
      <span class="pill">目标 1</span>
      <select id="paM1" class="pa-metric"><option value="">选择指标...</option></select>
      <select id="paD1"><option value="min">min (越小越好)</option><option value="max">max (越大越好)</option></select>
      <span class="pill">目标 2</span>
      <select id="paM2" class="pa-metric"><option value="">选择指标...</option></select>
      <select id="paD2"><option value="min">min (越小越好)</option><option value="max">max (越大越好)</option></select>
      <span class="pill">目标 3</span>
      <select id="paM3" class="pa-metric"><option value="">（可选）</option></select>
      <select id="paD3"><option value="min">min (越小越好)</option><option value="max">max (越大越好)</option></select>
      <button id="btnPareto">计算权衡前沿</button>
    </div>
    <div class="meta" id="paMeta">选择模板与至少两个目标（metric:min / metric:max，可用 cost），查看记录点之间的 Pareto 前沿；亮色点在前沿上，暗色点被支配；悬停可看参数与指标，点击打开资产后可在引文核验中核对出处。</div>
    <div id="paBody"></div>
  </section>
</main>
<dialog id="dlg">
  <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;">
    <strong id="dlgTitle"></strong>
    <button class="sec" onclick="document.getElementById('dlg').close()">关闭</button>
  </div>
  <div class="src" id="dlgSrc"></div>
  <h4>Text</h4>
  <pre id="dlgText"></pre>
  <h4>Fields</h4>
  <pre id="dlgFields"></pre>
</dialog>
<dialog id="gloss">
  <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:14px;">
    <strong>术语表 · Glossary</strong>
    <button class="sec" onclick="document.getElementById('gloss').close()">关闭</button>
  </div>
  <h4>库与读取</h4>
  <dl>
    <dt>资产 (asset)</dt><dd>文件被读懂后切出的可检索单元：正文段落、表格、图、一次设计运行、一条规则。检索、核验、导出都以它为单位。</dd>
    <dt>根 (root)</dt><dd>你登记给库扫描的文件夹。扫描只读，进程在扫描期间被禁止写入这些目录。</dd>
    <dt>理解层级 L0–L4</dt><dd>L0 只登记文件名；L1 格式解析；L2 调厂商工具在副本上读；L3 文档结构（标题/表/图+页码）；L4 人工核准的模型输出。</dd>
    <dt>降级 / 空</dt><dd>读不动的文件记“降级”并写明原因，不中断扫描；“空”表示连接器打开后没有任何可索引内容。</dd>
    <dt>派生 (derived)</dt><dd>由记录推算出的视图（计数、极值、区间、趋势），页面上会标注；原始记录始终可追溯。</dd>
  </dl>
  <h4>设计记录</h4>
  <dl>
    <dt>模板族</dt><dd>同一类设计（如所有 wilkinson_power_divider 运行）；先验、权衡、找设计都在一族内统计。</dd>
    <dt>设计运行 / 评估点</dt><dd>一次完整求解记录；一次运行里的单个试验点。</dd>
    <dt>证据等级 (fidelity_tier)</dt><dd>hfss/openems 等为真实求解器；fake 为替身通道。等级不同，结论不可直接混用。</dd>
    <dt>先验范围</dt><dd>从历史记录估计的推荐搜索范围，不是设计答案，也不产生物理数。</dd>
  </dl>
  <h4>检索与核对</h4>
  <dl>
    <dt>覆盖率 cov</dt><dd>问题里的词被命中多少。缺词只影响排序，不会让结果为空。</dd>
    <dt>向量相似度 sim</dt><dd>语义层面的接近程度，能召回意译与跨语言表达。</dd>
    <dt>重排分 rr</dt><dd>重排器对“这条是否真回答问题”的打分，最终排序主要依据它。</dd>
    <dt>副本折叠</dt><dd>同一份文字在库里有多份时只占一个命中位，其余副本列在该条上；不删除任何东西。</dd>
    <dt>引文核验</dt><dd>把一段引用逐字回原文核对；通过才说明该资产确实这么写过。</dd>
  </dl>
</dialog>
<script>
const $ = (id) => document.getElementById(id);
// Asset text comes from files in the user's folders and is treated as untrusted:
// every value interpolated into markup goes through esc(), and charts are built
// with createElementNS/textContent so data never lands in the markup itself.
function esc(v) {
  return String(v === null || v === undefined ? '' : v)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}
const SVG_NS = 'http://www.w3.org/2000/svg';
function emptyState(box, text) {
  box.innerHTML = '';
  const el = document.createElement('div');
  el.className = 'empty';
  const svg = document.createElementNS(SVG_NS, 'svg');
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('aria-hidden', 'true');
  const path = document.createElementNS(SVG_NS, 'path');
  path.setAttribute('d', 'M4 5h16v11H9l-5 4z');
  path.setAttribute('fill', 'none');
  path.setAttribute('stroke', 'currentColor');
  path.setAttribute('stroke-width', '1.5');
  path.setAttribute('stroke-linejoin', 'round');
  svg.appendChild(path);
  const p = document.createElement('p');
  p.textContent = text;
  el.appendChild(svg);
  el.appendChild(p);
  box.appendChild(el);
}
let lastCitations = [];
// ---- theme switch (墨 dark / 纸 light), remembered across visits
const DARK_PALETTE = ['#38bdf8', '#f472b6', '#a3e635', '#fbbf24', '#c084fc', '#34d399', '#fb7185', '#60a5fa'];
const LIGHT_PALETTE = ['#0868a8', '#c22677', '#5c8a10', '#b45309', '#6d28d9', '#047857', '#be123c', '#1d4ed8'];
function currentTheme() { return document.documentElement.dataset.theme === 'light' ? 'light' : 'dark'; }
function cssVar(name, fallback) {
  const v = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  return v || fallback;
}
function chartColors() {
  const light = currentTheme() === 'light';
  return {
    bg: cssVar('--chart-bg', '#0a0f15'),
    grid: cssVar('--chart-grid', '#233145'),
    gridSoft: cssVar('--chart-grid-soft', '#17263a'),
    ink: cssVar('--chart-ink', '#8fa0b3'),
    smith: cssVar('--chart-smith', '#3d4d63'),
    band: cssVar('--chart-band', '#38bdf8'),
    warn: cssVar('--chart-warn', '#f87171'),
    front: cssVar('--chart-front', '#38bdf8'),
    dim: cssVar('--chart-dim', '#7f92a6'),
    dotStroke: cssVar('--chart-dot-stroke', '#0a0f15'),
    palette: light ? LIGHT_PALETTE : DARK_PALETTE,
  };
}
let lastCurvesData = null;   // redrawn on theme switch
let lastParetoData = null;
function redrawChartsForTheme() {
  if (lastCurvesData) drawCurveCharts(lastCurvesData.curves, lastCurvesData.band, lastCurvesData.notes);
  if (lastParetoData) drawPareto(lastParetoData.d, lastParetoData.pts);
}
function applyThemeButtons() {
  document.querySelectorAll('.sw-btn').forEach(b => b.classList.toggle('active', b.dataset.setTheme === currentTheme()));
}
function setTheme(t) {
  document.documentElement.dataset.theme = t;
  applyThemeButtons();
  try { localStorage.setItem('dkb-theme', t); } catch (e) {}
  redrawChartsForTheme();
}
document.querySelectorAll('.sw-btn').forEach(b => b.onclick = () => setTheme(b.dataset.setTheme));
applyThemeButtons();
function switchTab(name) {
  document.querySelectorAll('.tab').forEach(b => b.classList.toggle('active', b.dataset.tab === name));
  document.querySelectorAll('.pane').forEach(p => p.classList.toggle('active', p.id === 'pane-' + name));
}
document.querySelectorAll('.tab').forEach(b => b.onclick = () => switchTab(b.dataset.tab));
document.querySelectorAll('#kindChips .chip').forEach(ch => {
  ch.onclick = () => {
    document.querySelectorAll('#kindChips .chip').forEach(x => x.classList.remove('active'));
    ch.classList.add('active');
    $('kind').value = ch.dataset.kind || '';
    if ($('q').value.trim() || $('kind').value) doSearch();
  };
});
async function loadStatus() {
  const r = await fetch('/api/status');
  const d = await r.json();
  $('stats').textContent = `${d.files.toLocaleString()} files · ${d.assets.toLocaleString()} assets · ${d.roots.map(x=>x.name).join(', ')}`;
  $('models').textContent = `enc: ${d.models.vector_encoder || 'off'} | rr: ${d.models.reranker || 'off'} | exp: ${d.search?.query_expansion ? 'on' : 'off'}`;
  const sel = $('pTpl');
  const paSel = $('paTpl');
  if (Array.isArray(d.templates) && d.templates.length) {
    for (const tpl of d.templates) {
      const opt = document.createElement('option');
      opt.value = tpl; opt.textContent = tpl;
      sel.appendChild(opt);
      const paOpt = document.createElement('option');
      paOpt.value = tpl; paOpt.textContent = tpl;
      paSel.appendChild(paOpt);
    }
  }
}
function fmtScores(h) {
  const p = [];
  if (h.coverage !== null && h.coverage !== undefined) p.push(`cov ${(h.coverage*100).toFixed(0)}%`);
  if (h.similarity !== undefined) p.push(`sim ${Number(h.similarity).toFixed(3)}`);
  if (h.rerank_score !== undefined) p.push(`rr ${Number(h.rerank_score).toFixed(3)}`);
  if (h.retrieval_mode) p.push(h.retrieval_mode);
  return p.join(' · ');
}
async function openAsset(id) {
  const r = await fetch('/api/asset/' + encodeURIComponent(id));
  if (!r.ok) return;
  const a = await r.json();
  $('dlgTitle').textContent = `[${a.kind}] ${a.title}`;
  $('dlgSrc').textContent = (a.files || []).map(f => `${f.root}:${f.rel_path}`).join(' | ') + (a.locator ? `  (${a.locator})` : '') + `  id=${a.asset_id}`;
  $('dlgText').textContent = a.text || '(empty)';
  $('dlgFields').textContent = JSON.stringify(a.fields || {}, null, 2);
  $('dlg').showModal();
}
async function doSearch() {
  const q = $('q').value.trim();
  const mode = $('mode').value;
  const kind = $('kind').value.trim();
  const root = $('root').value.trim();
  const p = new URLSearchParams({q, mode, limit: '20'});
  if (kind) p.set('kind', kind);
  if (root) p.set('root', root);
  $('meta').textContent = '检索中...';
  const t0 = performance.now();
  const r = await fetch('/api/search?' + p.toString());
  const d = await r.json();
  const ms = (performance.now() - t0).toFixed(0);
  if (d.error) { $('meta').textContent = '错误: ' + d.error; return; }
  $('meta').textContent = `命中 ${(d.total||0).toLocaleString()} 条，显示 ${(d.hits||[]).length} 条（${ms} ms）`;
  const box = $('results');
  box.innerHTML = '';
  if (!(d.hits || []).length) {
    emptyState(box, '没有命中。换一个说法试试，或去掉 kind / root 筛选；新文件夹要先登记为根并扫描一次。');
    return;
  }
  for (const h of (d.hits || [])) {
    const el = document.createElement('div');
    el.className = 'hit';
    const src = (h.files || []).map(f => `${f.root}:${f.path}`).join(' | ');
    el.innerHTML = `<div class="hit-head"><div><span class="kind"></span><span class="title"></span></div><span class="scores"></span></div><div class="src"></div><div class="snip"></div>`;
    el.querySelector('.kind').textContent = h.kind;
    el.querySelector('.title').textContent = h.title;
    el.querySelector('.scores').textContent = fmtScores(h);
    el.querySelector('.src').textContent = `${src}  ${h.locator || ''}  id=${h.asset_id}`;
    el.querySelector('.snip').textContent = h.snippet || '';
    el.onclick = () => openAsset(h.asset_id);
    box.appendChild(el);
  }
}
async function doContext() {
  const q = $('q').value.trim();
  if (!q) return;
  $('meta').textContent = '生成 Context Pack 中...';
  const t0 = performance.now();
  const r = await fetch('/api/context?' + new URLSearchParams({q}).toString());
  const d = await r.json();
  const ms = (performance.now() - t0).toFixed(0);
  $('meta').textContent = `Context Pack: ${d.facets.summary} | ${d.items.length} items (${ms} ms)`;
  const box = $('results');
  box.innerHTML = '';
  for (const it of (d.items || [])) {
    const el = document.createElement('div');
    el.className = 'hit';
    const s = it.source || {};
    el.innerHTML = `<div class="hit-head"><div><span class="kind"></span><span class="title"></span></div><span class="scores"></span></div><div class="src"></div><div class="snip"></div>`;
    el.querySelector('.kind').textContent = it.kind;
    el.querySelector('.title').textContent = it.title;
    el.querySelector('.scores').textContent = `score ${it.score}`;
    el.querySelector('.src').textContent = `${s.root || '?'}:${s.path || '?'}  ${s.locator || ''}  id=${s.asset_id || ''}`;
    el.querySelector('.snip').textContent = it.text || '';
    if (s.asset_id) el.onclick = () => openAsset(s.asset_id);
    box.appendChild(el);
  }
}
async function doPrior() {
  const tpl = $('pTpl').value.trim();
  if (!tpl) { $('pMeta').textContent = '请先选择一个模板名称。'; return; }
  const p = new URLSearchParams({template: tpl, method: $('pMethod').value, top: '8'});
  if ($('pF0').value.trim()) p.set('f0', $('pF0').value.trim());
  if ($('pSub').value.trim()) p.set('substrate', $('pSub').value.trim());
  if ($('pFake').checked) p.set('allow_fake', '1');
  $('pMeta').textContent = '计算先验范围中...';
  const r = await fetch('/api/prior?' + p.toString());
  const d = await r.json();
  if (d.error) { $('pMeta').textContent = '错误: ' + d.error; return; }
  $('pMeta').textContent = `${tpl} · 命中 ${d.points.length} 个历史点 · 范围方法: ${d.bounds_meta?.method || '-'} · ${d.notes.join(' | ')}`;
  const body = $('pBody');
  body.innerHTML = '';
  const bcard = document.createElement('div');
  bcard.className = 'box-card';
  const bEntries = Object.entries(d.recommended_bounds || {});
  bcard.innerHTML = `<h4>推荐搜索范围 (recommended_bounds)</h4>` + (bEntries.length
    ? `<table><tr><th>Parameter</th><th>Low</th><th>High</th></tr>` + bEntries.map(([k, v]) => `<tr><td>${esc(k)}</td><td>${esc(v.low)}</td><td>${esc(v.high)}</td></tr>`).join('') + `</table>`
    : `<div class="src">暂无推荐区间。</div>`);
  body.appendChild(bcard);
  for (const pt of (d.points || [])) {
    const el = document.createElement('div');
    el.className = 'hit';
    el.innerHTML = `<div class="hit-head"><div><span class="kind">${esc(pt.fidelity_tier || 'unknown')}</span><span class="title">cost ${esc(pt.cost)}</span></div><span class="scores">${esc(pt.band_ghz || '')} · ${esc(pt.substrate || '')}</span></div><div class="src">run=${esc(pt.run_id || '-')} trial=${esc(pt.trial_number)} id=${esc(pt.asset_id)}</div><div class="snip">${esc(JSON.stringify(pt.params || {}))}</div>`;
    el.onclick = () => openAsset(pt.asset_id);
    body.appendChild(el);
  }
}
async function doDiagnose() {
  const q = $('dq').value.trim();
  const tpl = $('dTpl').value.trim();
  if (!q && !tpl) return;
  const p = new URLSearchParams();
  if (q) p.set('q', q);
  if (tpl) p.set('template', tpl);
  $('dMeta').textContent = '诊断分析中...';
  const r = await fetch('/api/diagnose?' + p.toString());
  const d = await r.json();
  if (d.error) { $('dMeta').textContent = '错误: ' + d.error; return; }
  lastCitations = d.citations || [];
  $('btnDiagVerify').style.display = lastCitations.length ? 'inline-block' : 'none';
  $('dMeta').textContent = `template=${d.facets.template_family || '-'} · f0=${d.facets.f0_ghz || '-'} GHz · 规则 ${(d.rules||[]).length} · 敏感度 ${(d.sensitivities||[]).length} · 引文 ${lastCitations.length}`;
  const body = $('dBody');
  body.innerHTML = '';
  const grid = document.createElement('div');
  grid.className = 'grid';
  const sCard = document.createElement('div'); sCard.className = 'box-card';
  sCard.innerHTML = `<h4>参数敏感度</h4>` + ((d.sensitivities || []).length
    ? d.sensitivities.map(s => `<div><strong>${esc(s.template)}</strong>: ${(s.ranking||[]).slice(0,4).map(x=>`${esc(x.param)}(${esc(x.score)})`).join(', ')}</div>`).join('')
    : `<div class="src">${esc((d.notes||[]).find(n=>n.includes('sensitivity')) || '无记录敏感度')}</div>`);
  const bCard = document.createElement('div'); bCard.className = 'box-card';
  const bEnt = Object.entries(d.recommended_bounds || {});
  bCard.innerHTML = `<h4>推荐范围 (${esc(d.bounds_meta?.method || '-')})</h4>` + (bEnt.length
    ? bEnt.map(([k, v]) => `<div><code>${esc(k)}</code>: [${esc(v.low)}, ${esc(v.high)}]</div>`).join('')
    : `<div class="src">未识别模板或无历史点</div>`);
  grid.appendChild(sCard); grid.appendChild(bCard);
  body.appendChild(grid);
  for (const rl of (d.rules || [])) {
    const el = document.createElement('div'); el.className = 'hit';
    el.innerHTML = `<div class="hit-head"><div><span class="kind">rule</span><span class="title">${esc(rl.id)} · ${esc(rl.description)}</span></div><span class="scores">${esc(rl.category || '')}</span></div><div class="snip">${esc(rl.formula || '')}</div><div class="src">id=${esc(rl.asset_id)}</div>`;
    el.onclick = () => openAsset(rl.asset_id);
    body.appendChild(el);
  }
}
async function runVerifyPayload(claims) {
  const r = await fetch('/api/verify', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({citations: claims}) });
  const d = await r.json();
  if (d.error) { $('vMeta').textContent = '错误: ' + d.error; return; }
  $('vMeta').textContent = `核验通过 ${d.verified}/${d.total} (失败 ${d.failed}, ratio=${d.ratio})`;
  const body = $('vBody'); body.innerHTML = '';
  for (const it of (d.items || [])) {
    const el = document.createElement('div'); el.className = 'hit';
    el.innerHTML = `<div class="hit-head"><div><span class="${it.ok ? 'badge-ok' : 'badge-bad'}">${it.ok ? 'VERIFIED' : 'FAILED'}</span><span class="title">${esc(it.claim || it.asset_id)}</span></div><span class="scores">${esc(it.matched_in || it.reason)}</span></div><div class="src">asset_id=${esc(it.asset_id)}</div><div class="snip">${esc(it.quote)}</div>`;
    if (it.asset_id) el.onclick = () => openAsset(it.asset_id);
    body.appendChild(el);
  }
}
$('btnSearch').onclick = doSearch;
$('btnCtx').onclick = doContext;
$('btnPrior').onclick = doPrior;
$('btnDiag').onclick = doDiagnose;
$('btnDiagVerify').onclick = () => {
  $('vJson').value = JSON.stringify(lastCitations, null, 2);
  switchTab('verify');
  runVerifyPayload(lastCitations);
};
$('btnVerifySingle').onclick = () => {
  const aid = $('vId').value.trim(); const quote = $('vQuote').value.trim();
  if (!aid || !quote) return;
  const arr = [{asset_id: aid, quote}];
  $('vJson').value = JSON.stringify(arr, null, 2);
  runVerifyPayload(arr);
};
$('btnVerify').onclick = () => {
  try {
    const parsed = JSON.parse($('vJson').value);
    const list = Array.isArray(parsed) ? parsed : (parsed.citations || []);
    runVerifyPayload(list);
  } catch (e) { $('vMeta').textContent = 'JSON 解析失败: ' + e; }
};
$('q').addEventListener('keydown', (e) => { if (e.key === 'Enter') doSearch(); });
$('dq').addEventListener('keydown', (e) => { if (e.key === 'Enter') doDiagnose(); });
async function doFind() {
  const p = new URLSearchParams({limit: '25'});
  if ($('fBand').value.trim()) p.set('band', $('fBand').value.trim());
  if ($('fS11').value.trim()) p.set('s11_max', $('fS11').value.trim());
  if ($('fS21').value.trim()) p.set('s21_min', $('fS21').value.trim());
  if ($('fSub').value.trim()) p.set('substrate', $('fSub').value.trim());
  if ($('fTpl').value.trim()) p.set('template', $('fTpl').value.trim());
  $('fMeta').textContent = '筛选匹配设计中...';
  const r = await fetch('/api/find?' + p.toString());
  const d = await r.json();
  if (d.error) { $('fMeta').textContent = '错误: ' + d.error; return; }
  $('fMeta').textContent = `扫描 ${d.scanned} 条，共命中 ${d.total_matches} 条（显示 ${d.hits.length} 条）`;
  const box = $('fBody'); box.innerHTML = '';
  if (!(d.hits || []).length) {
    emptyState(box, '没有满足这些指标的设计。放宽频带或指标门槛，或先确认库里已有这个模板族的真实运行。');
  }
  $('btnDoCmp').style.display = d.hits.length >= 2 ? 'inline-block' : 'none';
  for (const h of (d.hits || [])) {
    const el = document.createElement('div'); el.className = 'hit';
    const src = (h.files || []).map(f => `${f.root}:${f.path}`).join(' | ');
    el.innerHTML = `<div class="hit-head"><div><input type="checkbox" class="cmp-chk" value="${esc(h.asset_id)}" style="width:auto;margin-right:8px" onclick="event.stopPropagation()"><span class="kind">${esc(h.kind)}</span><span class="title">${esc(h.template_family || h.title)}</span></div><span class="scores">${esc(h.fidelity_tier)} · s11=${esc(h.metrics?.s11_db ?? '-')} dB · margin=${esc(h.spec_check?.s11_margin_db ?? '-')} dB</span></div><div class="src">${esc(src)}  id=${esc(h.asset_id)}</div><div class="snip">${esc(JSON.stringify(h.params || {}))}</div>`;
    el.onclick = () => openAsset(h.asset_id);
    box.appendChild(el);
  }
}
async function doCompareSelected() {
  const checked = Array.from(document.querySelectorAll('.cmp-chk:checked')).map(c => c.value);
  if (checked.length < 2) { $('fMeta').textContent = '请至少勾选 2 条记录进行对比。'; return; }
  const r = await fetch('/api/compare?' + new URLSearchParams({ids: checked.slice(0, 10).join(',')}).toString());
  const d = await r.json();
  if (d.error) { $('fMeta').textContent = '对比错误: ' + d.error; return; }
  const box = $('fBody');
  const card = document.createElement('div'); card.className = 'box-card';
  const vRows = Object.entries(d.varying_params || {}).map(([k, v]) => `<tr><td>${esc(k)}</td><td>${esc((v.values||[]).join(', '))}</td><td>Δ=${esc(v.delta ?? '-')}</td></tr>`).join('');
  const dRows = (d.empirical_deltas || []).slice(0, 5).map(x => `<div><code>${esc(x.param)} -> ${esc(x.metric)}</code>: ${esc(x.pearson_r !== undefined ? 'r=' + x.pearson_r : 'slope=' + x.slope)}</div>`).join('');
  card.innerHTML = `<h4>对比 ${esc(d.n_assets)} 项 (${esc(d.shared_template_family || 'mixed')})</h4>` + (vRows ? `<table><tr><th>差异参数</th><th>各资产值</th><th>变化</th></tr>${vRows}</table>` : '') + (dRows ? `<h4>经验趋势 (derived)</h4>${dRows}` : '');
  box.prepend(card);
}
$('btnFind').onclick = doFind;
$('btnDoCmp').onclick = doCompareSelected;

// ---------------------------------------------------------------- charts (inline SVG)
const SMITH_DASHES = ['', '5 4', '2 4', '9 4 2 4'];
function svgEl(tag, attrs) {
  const el = document.createElementNS(SVG_NS, tag);
  for (const k in (attrs || {})) el.setAttribute(k, attrs[k]);
  return el;
}
function svgText(parent, x, y, s, attrs) {
  const t = svgEl('text', Object.assign({x, y, fill: chartColors().ink, 'font-size': '11'}, attrs || {}));
  t.textContent = s;
  parent.appendChild(t);
  return t;
}
// A polyline of (freq, value) pairs with nulls breaking the pen.
function svgPath(parent, xs, ys, sx, sy, attrs) {
  let d = '', pen = false;
  for (let i = 0; i < ys.length; i++) {
    const v = ys[i];
    if (v === null || v === undefined || !isFinite(v)) { pen = false; continue; }
    d += (pen ? 'L' : 'M') + sx(xs[i]).toFixed(2) + ' ' + sy(v).toFixed(2);
    pen = true;
  }
  if (!d) return null;
  const p = svgEl('path', Object.assign({d, fill: 'none', 'stroke-width': '1.6'}, attrs || {}));
  parent.appendChild(p);
  return p;
}
function niceTicks(lo, hi, count) {
  const span = hi - lo || 1;
  const step = Math.pow(10, Math.floor(Math.log10(span / count)));
  const err = span / count / step;
  const mult = err >= 7.5 ? 10 : err >= 3.5 ? 5 : err >= 1.5 ? 2 : 1;
  const use = step * mult;
  const out = [];
  for (let v = Math.ceil(lo / use) * use; v <= hi + 1e-12; v += use) out.push(v);
  return out;
}

async function listCurves() {
  $('cMeta').textContent = '检索曲线资产中...';
  const r = await fetch('/api/search?kind=s_param&mode=word&limit=50');
  const d = await r.json();
  if (d.error) { $('cMeta').textContent = '错误: ' + d.error; return; }
  const box = $('cList');
  box.innerHTML = '';
  $('cMeta').textContent = `共 ${(d.total || 0).toLocaleString()} 条曲线资产，显示 ${(d.hits || []).length} 条；勾选后点“绘制选中曲线”（最多取前 8 条）。`;
  $('btnDrawCurves').style.display = (d.hits || []).length ? 'inline-block' : 'none';
  for (const h of (d.hits || [])) {
    const el = document.createElement('div');
    el.className = 'hit';
    const f = h.fields || {};
    const info = [f.format, f.n_ports ? f.n_ports + '端口' : '', f.n_points ? f.n_points + '点' : '',
      Array.isArray(f.band_ghz) ? f.band_ghz.join('~') + 'GHz' : ''].filter(Boolean).join(' · ');
    const src = (h.files || []).map(x => `${x.root}:${x.path}`).join(' | ');
    el.innerHTML = `<div class="hit-head"><div><input type="checkbox" class="curve-chk" value="${esc(h.asset_id)}" style="width:auto;margin-right:8px" onclick="event.stopPropagation()"><span class="kind">${esc(h.kind)}</span><span class="title">${esc(h.title)}</span></div><span class="scores">${esc(info)}</span></div><div class="src">${esc(src)}  id=${esc(h.asset_id)}</div>`;
    el.onclick = () => openAsset(h.asset_id);
    box.appendChild(el);
  }
}

async function doCurves() {
  const ids = Array.from(document.querySelectorAll('.curve-chk:checked')).map(c => c.value).slice(0, 8);
  if (!ids.length) { $('cMeta').textContent = '请先勾选至少一条曲线资产。'; return; }
  $('cMeta').textContent = '读取曲线中...';
  const curves = [], notes = [];
  const answers = await Promise.all(ids.map(id => fetch('/api/curve?id=' + encodeURIComponent(id)).then(r => r.json().then(d => ({ok: r.ok, d})))));
  for (const {ok, d} of answers) {
    const name = d.title || d.asset_id || '?';
    if (!ok || d.error) { notes.push(name + ': ' + (d.error || '读取失败')); continue; }
    if (!Array.isArray(d.freq_hz) || !d.freq_hz.length) {
      notes.push(name + ': ' + (d.note || '没有可绘制的数据点'));
      continue;
    }
    curves.push(d);
    if (d.note) notes.push(name + ': ' + d.note);
  }
  $('cMeta').textContent = '绘制中...';
  const body = $('cBody');
  body.innerHTML = '';
  if (!curves.length) {
    $('cMeta').textContent = notes.join(' | ') || '没有可绘制的曲线';
    return;
  }
  const userLo = parseFloat($('cBandLow').value), userHi = parseFloat($('cBandHigh').value);
  let band = (isFinite(userLo) && isFinite(userHi) && userHi > userLo) ? [userLo, userHi] : null;
  if (!band) {
    const bands = curves.map(c => (Array.isArray(c.band_ghz) && c.band_ghz.length === 2) ? c.band_ghz : null).filter(Boolean);
    if (bands.length && bands.every(b => b[0] === bands[0][0] && b[1] === bands[0][1])) band = bands[0];
  }
  lastCurvesData = {curves, band, notes};
  drawCurveCharts(curves, band, notes);
  $('cMeta').textContent = `绘制 ${curves.length} 条曲线` +
    (band ? `，目标频带 ${band[0]}–${band[1]} GHz` : '') +
    (notes.length ? '；说明见图下' : '');
}

function drawCurveCharts(curves, band, notes) {
  const body = $('cBody');
  body.innerHTML = '';
  const wrap = document.createElement('div');
  wrap.className = 'chart-card';
  wrap.innerHTML = `<h4>S 参数 · dB 幅频曲线${band ? ' · 目标频带 ' + esc(band[0]) + '–' + esc(band[1]) + ' GHz' : ''}</h4>`;
  const charts = document.createElement('div');
  charts.className = 'charts';
  drawMagChart(charts, curves, band);
  const smithNotes = [];  // re-collected every draw so a theme switch does not duplicate them
  drawSmithChart(charts, curves, smithNotes);
  wrap.appendChild(charts);
  const palette = chartColors().palette;
  const legend = document.createElement('div');
  legend.className = 'legend';
  curves.forEach((c, i) => {
    const item = document.createElement('span');
    const swatch = document.createElement('i');
    swatch.style.background = palette[i % palette.length];
    item.appendChild(swatch);
    item.appendChild(document.createTextNode((c.title || c.asset_id) + (c.format ? ' (' + c.format + ')' : '')));
    legend.appendChild(item);
  });
  wrap.appendChild(legend);
  const allNotes = notes.concat(smithNotes);
  if (allNotes.length) {
    const noteBox = document.createElement('div');
    noteBox.className = 'snip';
    noteBox.textContent = allNotes.join('\\n');
    wrap.appendChild(noteBox);
  }
  body.appendChild(wrap);
}

function drawMagChart(container, curves, band) {
  const W = 640, H = 380, L = 52, R = 16, T = 14, B = 34;
  const cc = chartColors();
  let fMin = Infinity, fMax = -Infinity, dMin = Infinity, dMax = -Infinity;
  for (const c of curves) {
    for (const series of Object.values(c.db || {})) {
      for (const v of series) {
        if (v === null || v === undefined || !isFinite(v)) continue;
        if (v < dMin) dMin = v;
        if (v > dMax) dMax = v;
      }
    }
    for (const f of (c.freq_hz || [])) {
      const g = f / 1e9;
      if (g < fMin) fMin = g;
      if (g > fMax) fMax = g;
    }
  }
  if (!isFinite(fMin) || !isFinite(fMax) || !isFinite(dMin) || !isFinite(dMax)) return;
  const svg = svgEl('svg', {width: W, height: H, viewBox: `0 0 ${W} ${H}`, role: 'img'});
  const sx = (g) => L + (g - fMin) / ((fMax - fMin) || 1) * (W - L - R);
  const yLo = Math.max(Math.floor((dMin - 5) / 10) * 10, -160);
  const yHi = Math.min(Math.ceil((dMax + 5) / 10) * 10, 40);
  const sy = (v) => T + (yHi - v) / ((yHi - yLo) || 1) * (H - T - B);
  for (const t of niceTicks(yLo, yHi, 8)) {
    if (t < yLo || t > yHi) continue;
    svg.appendChild(svgEl('line', {x1: L, y1: sy(t), x2: W - R, y2: sy(t), stroke: cc.grid, 'stroke-width': '1'}));
    svgText(svg, L - 6, sy(t) + 4, t.toFixed(0), {'text-anchor': 'end'});
  }
  for (const t of niceTicks(fMin, fMax, 6)) {
    svg.appendChild(svgEl('line', {x1: sx(t), y1: T, x2: sx(t), y2: H - B, stroke: cc.grid, 'stroke-width': '1'}));
    svgText(svg, sx(t), H - B + 16, (+t.toFixed(3)).toString(), {'text-anchor': 'middle'});
  }
  if (band && band[1] > fMin && band[0] < fMax) {
    const x0 = sx(Math.max(band[0], fMin)), x1 = sx(Math.min(band[1], fMax));
    svg.appendChild(svgEl('rect', {x: x0, y: T, width: Math.max(x1 - x0, 1), height: H - T - B,
      fill: cc.band, opacity: '0.09'}));
    for (const bx of [band[0], band[1]]) {
      if (bx >= fMin && bx <= fMax) {
        svg.appendChild(svgEl('line', {x1: sx(bx), y1: T, x2: sx(bx), y2: H - B, stroke: cc.band,
          'stroke-width': '1', 'stroke-dasharray': '4 4'}));
      }
    }
    svgText(svg, (x0 + x1) / 2, T + 12, band[0] + '–' + band[1] + ' GHz', {'text-anchor': 'middle', fill: cc.band});
  }
  if (yLo <= -10 && yHi >= -10) {
    svg.appendChild(svgEl('line', {x1: L, y1: sy(-10), x2: W - R, y2: sy(-10), stroke: cc.warn,
      'stroke-width': '1', 'stroke-dasharray': '6 3', opacity: '0.8'}));
    svgText(svg, W - R - 4, sy(-10) - 4, '-10 dB', {'text-anchor': 'end', fill: cc.warn});
  }
  svg.appendChild(svgEl('rect', {x: L, y: T, width: W - L - R, height: H - T - B, fill: 'none', stroke: cc.grid}));
  svgText(svg, (L + W - R) / 2, H - 4, '频率 (GHz)', {'text-anchor': 'middle'});
  svgText(svg, 14, (T + H - B) / 2, 'dB', {'text-anchor': 'middle'});
  curves.forEach((c, ci) => {
    const color = cc.palette[ci % cc.palette.length];
    let pi = 0;
    const gx = (f) => sx(f / 1e9);  // the axis is GHz, the response carries Hz
    for (const [name, series] of Object.entries(c.db || {})) {
      svgPath(svg, c.freq_hz, series, gx, sy, {stroke: color, 'stroke-dasharray': SMITH_DASHES[pi % SMITH_DASHES.length]});
      pi++;
    }
  });
  container.appendChild(svg);
}

function smithGamma(re, im) {
  const den = (re + 1) * (re + 1) + im * im;
  if (!isFinite(den) || den === 0) return null;
  return [((re - 1) * (re + 1) + im * im) / den, (2 * im) / den];
}

function drawSmithChart(container, curves, notes) {
  const S = 380, C = S / 2, R = S / 2 - 24;
  const cc = chartColors();
  const svg = svgEl('svg', {width: S, height: S, viewBox: `0 0 ${S} ${S}`, role: 'img'});
  const sx = (re) => C + re * R;
  const sy = (im) => C - im * R;
  const clipArc = (cx, cy, rad, color) => {
    const pts = [];
    for (let i = 0; i <= 120; i++) {
      const th = i / 120 * 2 * Math.PI;
      const x = cx + rad * Math.cos(th), y = cy + rad * Math.sin(th);
      if (Math.hypot(x, y) <= 1 + 1e-9) pts.push([x, y]);
    }
    if (pts.length < 2) return;
    const d = pts.map((p, i) => (i ? 'L' : 'M') + sx(p[0]).toFixed(2) + ' ' + sy(p[1]).toFixed(2)).join('');
    svg.appendChild(svgEl('path', {d, fill: 'none', stroke: color, 'stroke-width': '0.7'}));
  };
  svg.appendChild(svgEl('circle', {cx: C, cy: C, r: R, fill: 'none', stroke: cc.smith, 'stroke-width': '1.2'}));
  svg.appendChild(svgEl('line', {x1: C - R, y1: C, x2: C + R, y2: C, stroke: cc.grid, 'stroke-width': '0.8'}));
  for (const r of [0.2, 0.5, 1, 2, 5]) clipArc(r / (1 + r), 0, 1 / (1 + r), cc.gridSoft);
  for (const x of [0.2, 0.5, 1, 2, 5]) for (const sign of [1, -1]) clipArc(1, sign / x, 1 / x, cc.gridSoft);
  svgText(svg, C, S - 6, '史密斯圆图 · S11（归一化阻抗，向源 50 Ω 视角）', {'text-anchor': 'middle', 'font-size': '11'});
  const drawn = [];
  curves.forEach((c, ci) => {
    const s11 = c.s11;
    if (!Array.isArray(s11) || !s11.length) return;
    const color = cc.palette[ci % cc.palette.length];
    const xs = [], ys = [];
    for (const pair of s11) {
      const g = smithGamma(pair[0], pair[1]);
      if (!g) { ys.push(null); continue; }
      const mag = Math.hypot(g[0], g[1]);
      const k = mag > 1 ? 1 / mag : 1;  // outside the unit circle: pulled back onto it for drawing
      xs.push(g[0] * k);
      ys.push(g[1] * k);
    }
    const path = svgPath(svg, xs, ys, sx, sy, {stroke: color, 'stroke-width': '1.6'});
    if (path) drawn.push([c, color]);
  });
  container.appendChild(svg);
  const missing = curves.filter(c => !Array.isArray(c.s11) || !c.s11.length);
  for (const c of missing) {
    notes.push((c.title || c.asset_id) + ': 史密斯圆图未绘制——该文件只有 dB 幅度、没有相位（' + (c.note || 'format DB') + '）');
  }
  if (drawn.length) {
    const legend = document.createElement('div');
    legend.className = 'legend';
    for (const [c, color] of drawn) {
      const item = document.createElement('span');
      const swatch = document.createElement('i');
      swatch.style.background = color;
      item.appendChild(swatch);
      item.appendChild(document.createTextNode(c.title || c.asset_id));
      legend.appendChild(item);
    }
    container.appendChild(legend);
  }
}

async function loadPaMetrics() {
  const tpl = $('paTpl').value.trim();
  for (const sel of document.querySelectorAll('.pa-metric')) {
    const blank = sel.options[0] ? sel.options[0].textContent : '';
    sel.innerHTML = `<option value="">${esc(blank)}</option>`;
  }
  if (!tpl) { $('paMeta').textContent = '请先选择模板。'; return; }
  const r = await fetch('/api/pareto-metrics?template=' + encodeURIComponent(tpl));
  const d = await r.json();
  if (d.error) { $('paMeta').textContent = '错误: ' + d.error; return; }
  $('paMeta').textContent = `模板 ${tpl} 共 ${(d.n_points || 0).toLocaleString()} 个记录点，实际记录过的指标 ${((d.metrics || []).length)} 个。`;
  for (const m of (d.metrics || [])) {
    for (const sel of document.querySelectorAll('.pa-metric')) {
      const opt = document.createElement('option');
      opt.value = m.metric;
      opt.textContent = `${m.metric}（${m.n_points} 点）`;
      sel.appendChild(opt);
    }
  }
}

async function doPareto() {
  const tpl = $('paTpl').value.trim();
  if (!tpl) { $('paMeta').textContent = '请先选择模板。'; return; }
  const objs = [];
  for (const i of [1, 2, 3]) {
    const m = $('paM' + i).value.trim();
    if (m) objs.push(m + ':' + $('paD' + i).value);
  }
  if (objs.length < 2) { $('paMeta').textContent = '请至少选择两个目标（metric:min 或 metric:max）。'; return; }
  const names = objs.map(o => o.split(':')[0]);
  if (new Set(names).size !== names.length) { $('paMeta').textContent = '两个目标不能是同一个指标。'; return; }
  const p = new URLSearchParams({template: tpl});
  for (const o of objs) p.append('objective', o);
  $('paMeta').textContent = '计算 Pareto 前沿中...';
  const r = await fetch('/api/pareto?' + p.toString());
  const d = await r.json();
  if (!r.ok || d.error) { $('paMeta').textContent = '错误: ' + d.error; return; }
  const pts = (d.plot_points || []).filter(pt => isFinite(pt.x) && isFinite(pt.y) && pt.x !== null && pt.y !== null);
  const onFront = pts.filter(pt => pt.on_front).length;
  $('paMeta').textContent = `模板 ${d.template} · 参与分析 ${d.n_points} 点 · 前沿 ${onFront} 点 · 排除 ${d.n_excluded} 点` +
    ((d.notes || []).length ? ' · ' + d.notes.join(' | ') : '');
  lastParetoData = {d, pts};
  drawPareto(d, pts);
}

function drawPareto(d, pts) {
  const objX = d.objectives[0], objY = d.objectives[1];
  const cc = chartColors();
  const body = $('paBody');
  body.innerHTML = '';
  if (!pts.length) {
    body.innerHTML = '';
    const empty = document.createElement('div');
    empty.className = 'meta';
    empty.textContent = '没有可绘制的点：没有一个记录点同时带有这两个目标的数值。';
    body.appendChild(empty);
    return;
  }
  const wrap = document.createElement('div');
  wrap.className = 'chart-card';
  wrap.innerHTML = `<h4>Pareto 前沿 · ${esc(objX.metric)} (${objX.direction}) × ${esc(objY.metric)} (${objY.direction})</h4>`;
  const W = 640, H = 420, L = 62, R = 20, T = 18, B = 40;
  const xs = pts.map(pt => pt.x), ys = pts.map(pt => pt.y);
  const xLo = Math.min(...xs), xHi = Math.max(...xs);
  const yLo = Math.min(...ys), yHi = Math.max(...ys);
  const padX = (xHi - xLo) * 0.06 || Math.abs(xHi) * 0.05 || 1;
  const padY = (yHi - yLo) * 0.06 || Math.abs(yHi) * 0.05 || 1;
  const domX = [xLo - padX, xHi + padX], domY = [yLo - padY, yHi + padY];
  const svg = svgEl('svg', {width: W, height: H, viewBox: `0 0 ${W} ${H}`, role: 'img'});
  const sx = (v) => L + (v - domX[0]) / (domX[1] - domX[0]) * (W - L - R);
  const sy = (v) => T + (domY[1] - v) / (domY[1] - domY[0]) * (H - T - B);
  for (const t of niceTicks(domY[0], domY[1], 7)) {
    svg.appendChild(svgEl('line', {x1: L, y1: sy(t), x2: W - R, y2: sy(t), stroke: cc.grid}));
    svgText(svg, L - 8, sy(t) + 4, (+t.toPrecision(6)).toString(), {'text-anchor': 'end'});
  }
  for (const t of niceTicks(domX[0], domX[1], 7)) {
    svg.appendChild(svgEl('line', {x1: sx(t), y1: T, x2: sx(t), y2: H - B, stroke: cc.grid}));
    svgText(svg, sx(t), H - B + 16, (+t.toPrecision(6)).toString(), {'text-anchor': 'middle'});
  }
  svg.appendChild(svgEl('rect', {x: L, y: T, width: W - L - R, height: H - T - B, fill: 'none', stroke: cc.grid}));
  svgText(svg, (L + W - R) / 2, H - 4, `${objX.metric}（${objX.direction === 'min' ? 'min，越小越好' : 'max，越大越好'}）`, {'text-anchor': 'middle'});
  const yMid = (T + H - B) / 2;
  svgText(svg, 14, yMid, `${objY.metric}（${objY.direction === 'min' ? 'min，越小越好' : 'max，越大越好'}）`,
    {'text-anchor': 'middle', transform: `rotate(-90 14 ${yMid})`});
  for (const pt of pts) {
    const title = svgEl('title');
    title.textContent = `${pt.asset_id}\nrank ${pt.rank}\n参数: ${JSON.stringify(pt.params || {})}\n指标: ${JSON.stringify(pt.metrics || {})}` +
      (pt.cost !== null && pt.cost !== undefined ? `\ncost: ${pt.cost}` : '');
    const dot = svgEl('circle', {
      cx: sx(pt.x).toFixed(2), cy: sy(pt.y).toFixed(2), r: pt.on_front ? 6 : 4.5,
      fill: pt.on_front ? cc.front : cc.dim, opacity: pt.on_front ? '0.95' : '0.38',
      stroke: pt.on_front ? cc.dotStroke : 'none', 'stroke-width': '1',
    });
    dot.appendChild(title);
    dot.style.cursor = 'pointer';
    dot.addEventListener('click', () => openAsset(pt.asset_id));
    svg.appendChild(dot);
  }
  wrap.appendChild(svg);
  const legend = document.createElement('div');
  legend.className = 'legend';
  const front = document.createElement('span');
  const swF = document.createElement('i'); swF.style.background = cc.front; swF.style.height = '9px'; swF.style.width = '9px'; swF.style.borderRadius = '50%';
  front.appendChild(swF); front.appendChild(document.createTextNode('前沿点（点击打开资产，可在引文核验中核对出处）'));
  const dim = document.createElement('span');
  const swD = document.createElement('i'); swD.style.background = cc.dim; swD.style.height = '7px'; swD.style.width = '7px'; swD.style.borderRadius = '50%'; swD.style.opacity = '0.4';
  dim.appendChild(swD); dim.appendChild(document.createTextNode('被支配的点'));
  legend.appendChild(front); legend.appendChild(dim);
  wrap.appendChild(legend);
  const sum = d.summary || {};
  if (sum.per_objective && Object.keys(sum.per_objective).length) {
    const lines = [];
    for (const [name, st] of Object.entries(sum.per_objective)) {
      lines.push(`${name} [${st.direction}] 前沿范围: ${st.min} … ${st.max}`);
    }
    for (const t of (sum.tradeoffs || [])) {
      lines.push(`权衡 ${t.objectives.join(' × ')}: ${t.bend || '-'}`);
    }
    const note = document.createElement('div');
    note.className = 'src';
    note.textContent = '前沿范围与权衡形态为记录值的派生视图: ' + lines.join('；');
    wrap.appendChild(note);
  }
  body.appendChild(wrap);
}

$('btnCurveList').onclick = listCurves;
$('btnDrawCurves').onclick = doCurves;
$('paTpl').onchange = loadPaMetrics;
$('btnPareto').onclick = doPareto;
loadStatus();
</script>
</body>
</html>
"""


def _known_templates(store: Store) -> list[str]:
    names: set[str] = set()
    for row in store.conn.execute(
        "SELECT fields_json FROM assets WHERE kind IN ('design_run', 'sensitivity_ranking')"
    ):
        fields = json.loads(row["fields_json"] or "{}")
        for key in ("template_family", "template"):
            val = fields.get(key)
            if isinstance(val, str) and val.strip():
                names.add(val.strip())
    return sorted(names)


def _parse_float(raw: str | None) -> float | None:
    if raw is None or not raw.strip():
        return None
    return float(raw.strip())


_MAX_CURVE_POINTS = 500  # points per curve the page draws; read_curve downsamples to this


def _band_of(fields: dict[str, Any]) -> list[float] | None:
    """The recorded target band of an asset as [low, high] GHz; None when none is recorded."""
    for key in ("band_ghz", "freq_range_ghz"):
        value = fields.get(key)
        if isinstance(value, (list, tuple)) and len(value) == 2:
            try:
                low, high = float(value[0]), float(value[1])
            except (TypeError, ValueError):
                continue
            if math.isfinite(low) and math.isfinite(high):
                return [min(low, high), max(low, high)]
    return None


def _locate_curve_file(config: LibraryConfig, asset: dict[str, Any]) -> tuple[Path | None, str, str]:
    """Find a curve's source file on disk: (path, a display label, why None).

    The library stores metadata only. A per-file curve asset is attached to the
    curve file itself; a run's curve asset is attached to the run's ``meta.json``
    and names its own file under ``fields.file``, one level under the recorded
    entry. A ``rel_path`` holding ``#`` is a member inside an archive and cannot
    be read from here.
    """
    fields = asset.get("fields") or {}
    rel_file = str(fields.get("file") or "").strip()
    named = Path(rel_file) if rel_file else None
    if named is not None and (named.is_absolute() or ".." in named.parts):
        named = None  # a record that does not name a path under its folder: not followed
    first_label = ""
    archive = False
    for entry in asset.get("files") or []:
        root_name = str(entry.get("root") or "")
        rel_path = str(entry.get("rel_path") or "")
        if not first_label:
            first_label = f"{root_name}:{rel_path}"
        root = config.root(root_name)
        if root is None or not rel_path:
            continue
        if "#" in rel_path:
            archive = True
            continue
        base = Path(root.path) / rel_path
        candidates = []
        if named is not None:
            candidates.append(base.parent / named)
            if base.name == named.name:  # the entry is the curve itself
                candidates.append(base)
        else:
            candidates.append(base)
        for candidate in candidates:
            if candidate.is_file():
                shown = candidate.relative_to(Path(root.path)).as_posix()
                return candidate, f"{root_name}:{shown}", ""
    if archive:
        return None, first_label, "the source file is a member of an archive and cannot be read from the web page"
    return None, first_label, "the source file was not found on disk under the recorded root"


def _curve_payload(store: Store, config: LibraryConfig, asset_id: str) -> tuple[int, dict[str, Any]]:
    """The /api/curve answer: (status, body).

    Every recorded reflection and transmission parameter comes back as a dB
    series over the recorded frequencies, downsampled to at most
    ``_MAX_CURVE_POINTS`` points, plus the complex S11 where the file records a
    phase (RI or MA). JSON has no infinity, so a magnitude recorded as exactly
    0 is returned as null and said so. A file that is missing, unreadable or in
    a format that cannot be parsed is an answer with a note and empty series,
    never a 500.
    """
    asset = store.get_asset(asset_id)
    if asset is None:
        return HTTPStatus.NOT_FOUND, {"error": f"no such asset: {asset_id}"}
    if asset.get("kind") != "s_param":
        return HTTPStatus.NOT_FOUND, {
            "error": f"asset {asset_id} is a {asset.get('kind')!r} record, not an S-parameter curve"
        }
    fields = asset.get("fields") or {}
    path, file_label, why = _locate_curve_file(config, asset)
    band = _band_of(fields)
    if band is None and fields.get("run_id"):
        row = store.conn.execute(
            "SELECT fields_json FROM assets WHERE kind = 'design_run' "
            "AND json_extract(fields_json, '$.run_id') = ? LIMIT 1",
            (str(fields["run_id"]),),
        ).fetchone()
        if row is not None:
            band = _band_of(json.loads(row[0] or "{}"))
    out: dict[str, Any] = {
        "asset_id": asset_id, "title": asset.get("title"), "file": file_label,
        "format": None, "freq_hz": [], "db": {}, "s11": None, "band_ghz": band, "note": why,
    }
    if path is None:
        return HTTPStatus.OK, out
    try:
        curve = read_curve(path, max_points=_MAX_CURVE_POINTS)
    except (OSError, ValueError) as exc:
        out["note"] = f"the curve file could not be read as S-parameters: {exc}"
        return HTTPStatus.OK, out

    data_format = curve["format"]
    names = sorted(curve["s"])  # "11", "21", ...
    axis = curve["freq_hz"]
    points: list[tuple[float, dict[str, float | None], list[float] | None]] = []
    skipped = 0
    for index, frequency in enumerate(axis):
        frequency = float(frequency)
        if not math.isfinite(frequency):
            skipped += 1
            continue
        row: dict[str, float | None] = {}
        s11_pair: list[float] | None = None
        usable = True
        for name in names:
            pair = curve["s"][name][index]
            if data_format == "DB":
                value = pair[0]
                row[name] = float(value) if isinstance(value, (int, float)) and math.isfinite(value) else None
                continue
            try:
                re_part, im_part = float(pair[0]), float(pair[1])
            except (TypeError, ValueError):
                usable = False
                break
            if not (math.isfinite(re_part) and math.isfinite(im_part)):
                usable = False
                break
            square = re_part * re_part + im_part * im_part
            row[name] = 10.0 * math.log10(square) if square > 0.0 else None
            if name == "11":
                s11_pair = [re_part, im_part]
        if not usable:
            skipped += 1
            continue
        points.append((frequency, row, s11_pair))

    notes: list[str] = []
    if why:
        notes.append(why)
    read_total = int(curve.get("n_points_file") or 0)
    if points and read_total > len(points):
        notes.append(
            f"the sweep holds {read_total} points; {len(points)} are drawn, evenly spaced with the ends kept"
        )
    if skipped:
        notes.append(f"{skipped} point(s) were skipped: a non-finite frequency or pair")
    if any(triple[1][name] is None for triple in points for name in names):
        notes.append("a magnitude recorded as exactly 0 has no finite dB: it is drawn as null, not a clamped number")
    has_phase = data_format in ("RI", "MA")
    if data_format == "DB":
        notes.append("the file records magnitudes in dB without phase, so S11 cannot be drawn on a Smith chart")
    elif not any(triple[2] is not None for triple in points):
        notes.append("no S11 pair is recorded in this file, so there is nothing to draw on a Smith chart")
    out.update({
        "format": data_format,
        "freq_hz": [triple[0] for triple in points],
        "db": {f"S{name}": [triple[1][name] for triple in points] for name in names},
        "s11": [triple[2] for triple in points] if has_phase and any(
            triple[2] is not None for triple in points) else None,
        "note": "; ".join(notes),
    })
    return HTTPStatus.OK, out


def _parse_objective(raw: str) -> tuple[str, str]:
    """An objective flag ``metric:min`` or ``metric:max``; the direction defaults to min."""
    name, separator, direction = raw.strip().rpartition(":")
    if not separator:
        name, direction = raw.strip(), "min"
    else:
        name, direction = name.strip(), direction.strip().lower()
    if not name:
        raise ValueError(f"an objective needs a metric name, got {raw!r}")
    if direction not in ("min", "max"):
        raise ValueError(f"the objective direction must be min or max, got {direction!r}")
    return name, direction


def _recorded_metric(record: dict[str, Any], name: str) -> float | None:
    """A recorded value of one metric for a joined asset: metrics, outcome, or the cost."""
    for container in (record.get("metrics"), record.get("outcome")):
        if isinstance(container, dict):
            value = container.get(name)
            if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
                return float(value)
    if name == "cost":
        value = record.get("cost")
        if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
            return float(value)
    return None


def _pareto_plot_points(store: Store, ranked: list[dict[str, Any]],
                        objectives: list[tuple[str, str]]) -> list[dict[str, Any]]:
    """Join the compact ranking with each point's recorded values, so the page can
    draw the whole ranking and not only the front (whose points already carry
    everything). Values are read back from the same fields the analysis read
    them from: ``metrics``, ``outcome``, and ``cost`` beside them."""
    ids = [pt["asset_id"] for pt in ranked if pt.get("asset_id")]
    recorded: dict[str, dict[str, Any]] = {}
    for start in range(0, len(ids), 400):
        chunk = ids[start:start + 400]
        marks = ",".join("?" * len(chunk))
        for row in store.conn.execute(
            "SELECT asset_id, "
            "json_extract(fields_json, '$.params'), json_extract(fields_json, '$.metrics'), "
            "json_extract(fields_json, '$.outcome'), json_extract(fields_json, '$.cost') "
            f"FROM assets WHERE asset_id IN ({marks})",
            chunk,
        ):
            recorded[row[0]] = {
                "params": json.loads(row[1]) if row[1] else None,
                "metrics": json.loads(row[2]) if row[2] else None,
                "outcome": json.loads(row[3]) if row[3] else None,
                "cost": row[4],
            }
    plot: list[dict[str, Any]] = []
    for pt in ranked:
        record = recorded.get(pt.get("asset_id"))
        if record is None:
            continue
        metrics = record["metrics"] if isinstance(record["metrics"], dict) else record["outcome"]
        plot.append({
            "asset_id": pt.get("asset_id"), "run_id": pt.get("run_id"),
            "rank": pt.get("rank"), "on_front": pt.get("on_front"),
            "params": record["params"], "metrics": metrics, "cost": record["cost"],
            "x": _recorded_metric(record, objectives[0][0]),
            "y": _recorded_metric(record, objectives[1][0]),
        })
    return plot


def _pareto_metrics(store: Store, template: str, *, allow_fake: bool) -> dict[str, Any]:
    """The metrics a family's points actually record, so the UI can offer them.

    Same gather the front is computed from: whole runs with their ``outcome``,
    plus the trials and other records the cost prior is built from. A run that
    never recorded a cost is not counted as cost 0 here either.
    """
    points, _fake_excluded = _gather_points(store, template, real_only=not allow_fake, limit=None)
    _drop_unrecorded_cost(store, points)
    counts: dict[str, int] = {}
    for pt in points:
        names: set[str] = set()
        metrics = pt.get("metrics")
        if isinstance(metrics, dict):
            names.update(str(key) for key, value in metrics.items() if isinstance(value, (int, float)))
        if isinstance(pt.get("cost"), (int, float)) and not isinstance(pt.get("cost"), bool):
            names.add("cost")
        for name in names:
            counts[name] = counts.get(name, 0) + 1
    return {
        "template": template,
        "n_points": len(points),
        "metrics": [
            {"metric": name, "n_points": counts[name]}
            for name in sorted(counts, key=lambda item: (-counts[item], item))
        ],
    }


def build_app(
    home: str | Path | None = None,
    *,
    host: str = "127.0.0.1",
    port: int = 8780,
) -> tuple[ThreadingHTTPServer, Store]:
    """Create the local HTTP web UI server and return ``(server, store)``."""
    config = LibraryConfig.load(home)
    store = Store.open(config.home / "dkb.sqlite3", threaded=True)
    lock = threading.RLock()

    def _encoder():
        spec = config.models.vector_encoder
        return encoder_cached(spec) if spec else None

    def _reranker():
        spec = config.models.reranker
        return reranker_cached(spec) if spec else None

    def _synonyms():
        return load_library_synonyms(config) if config.search.query_expansion else ()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return  # keep terminal output clean during library browsing

        def _send_json(self, status: int, payload: Any) -> None:
            body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            if path == "/" or path == "/index.html":
                body = _HTML.encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if path == "/api/status":
                with lock:
                    data = store.status()
                    data["templates"] = _known_templates(store)
                data["models"] = {
                    "vector_encoder": config.models.vector_encoder,
                    "reranker": config.models.reranker,
                }
                data["search"] = {
                    "query_expansion": config.search.query_expansion,
                    "synonyms_file": bool(config.search.synonyms_file),
                }
                self._send_json(HTTPStatus.OK, data)
                return

            if path == "/api/search":
                q = (qs.get("q") or [""])[0].strip() or None
                mode = (qs.get("mode") or ["auto"])[0]
                kinds = [v.strip() for v in qs.get("kind", []) if v.strip()]
                roots = [v.strip() for v in qs.get("root", []) if v.strip()]
                expand_param = (qs.get("expand") or [""])[0].strip().lower()
                use_expand = (
                    expand_param in ("1", "true", "yes")
                    if expand_param
                    else config.search.query_expansion
                )
                try:
                    limit = max(1, min(int((qs.get("limit") or ["20"])[0]), 100))
                    offset = max(0, int((qs.get("offset") or ["0"])[0]))
                except ValueError:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "limit and offset must be integers"})
                    return
                with lock:
                    try:
                        enc = _encoder() if mode != "word" else None
                        rr = _reranker() if mode not in ("word", "vector") else None
                        extra = _synonyms() if use_expand else ()
                        res = search_assets(
                            store,
                            text=q,
                            kinds=kinds or None,
                            roots=roots or None,
                            limit=limit,
                            offset=offset,
                            encoder=enc,
                            reranker=rr,
                            mode=mode,
                            expand=use_expand,
                            extra_synonyms=extra,
                        )
                    except (ValueError, RuntimeError, OSError) as exc:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc), "total": 0, "hits": []})
                        return
                self._send_json(HTTPStatus.OK, res)
                return

            if path.startswith("/api/asset/"):
                aid = unquote(path[len("/api/asset/"):]).strip()
                with lock:
                    asset = store.get_asset(aid)
                if asset is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": f"no such asset: {aid}"})
                    return
                self._send_json(HTTPStatus.OK, asset)
                return

            if path == "/api/context":
                q = (qs.get("q") or [""])[0].strip()
                if not q:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "query parameter q is required"})
                    return
                allow_fake = (qs.get("allow_fake") or ["false"])[0].lower() in ("1", "true", "yes")
                try:
                    budget = max(200, min(int((qs.get("budget") or ["6000"])[0]), 50000))
                except ValueError:
                    budget = 6000
                with lock:
                    pack = context_pack(
                        store, q, budget_chars=budget, allow_fake=allow_fake,
                        encoder=_encoder(), reranker=_reranker(),
                    )
                self._send_json(HTTPStatus.OK, pack)
                return

            if path == "/api/prior":
                template = (qs.get("template") or [""])[0].strip()
                if not template:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "template parameter is required"})
                    return
                allow_fake = (qs.get("allow_fake") or ["false"])[0].lower() in ("1", "true", "yes")
                method = (qs.get("method") or ["iqr"])[0].strip() or "iqr"
                substrate = (qs.get("substrate") or [""])[0].strip() or None
                fidelity = (qs.get("fidelity") or [""])[0].strip() or None
                try:
                    f0 = _parse_float((qs.get("f0") or [""])[0])
                    top = max(1, min(int((qs.get("top") or ["5"])[0]), 50))
                    raw_band = (qs.get("band") or [""])[0].strip()
                    band = [float(x) for x in raw_band.split(",") if x.strip()] if raw_band else None
                    with lock:
                        res = prior_bounds(
                            store,
                            template,
                            band_ghz=band,
                            f0_ghz=f0,
                            substrate=substrate,
                            top_k=top,
                            fidelity=fidelity,
                            allow_fake=allow_fake,
                            method=method,
                        )
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/diagnose":
                q = (qs.get("q") or [""])[0].strip()
                template = (qs.get("template") or [""])[0].strip() or None
                symptom = (qs.get("symptom") or [""])[0].strip()
                if not (q or template or symptom):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "provide q, template, or symptom"})
                    return
                allow_fake = (qs.get("allow_fake") or ["false"])[0].lower() in ("1", "true", "yes")
                method = (qs.get("method") or ["iqr"])[0].strip() or "iqr"
                substrate = (qs.get("substrate") or [""])[0].strip() or None
                try:
                    f0 = _parse_float((qs.get("f0") or [""])[0])
                    top = max(1, min(int((qs.get("top") or ["5"])[0]), 25))
                    with lock:
                        res = diagnose_design_issue(
                            store,
                            query=q,
                            template_family=template,
                            symptom=symptom,
                            f0_ghz=f0,
                            substrate=substrate,
                            top_k=top,
                            allow_fake=allow_fake,
                            bounds_method=method,
                            encoder=_encoder(),
                            reranker=_reranker(),
                            expand=config.search.query_expansion,
                            extra_synonyms=_synonyms(),
                        )
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/prior-spec":
                template = (qs.get("template") or [""])[0].strip()
                if not template:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "template parameter is required"})
                    return
                allow_fake = (qs.get("allow_fake") or ["false"])[0].lower() in ("1", "true", "yes")
                method = (qs.get("method") or ["iqr"])[0].strip() or "iqr"
                substrate = (qs.get("substrate") or [""])[0].strip() or None
                fidelity = (qs.get("fidelity") or [""])[0].strip() or None
                try:
                    f0 = _parse_float((qs.get("f0") or [""])[0])
                    seeds = max(0, min(int((qs.get("seeds") or ["3"])[0]), 20))
                    raw_band = (qs.get("band") or [""])[0].strip()
                    band = [float(x) for x in raw_band.split(",") if x.strip()] if raw_band else None
                    t_bounds = dict(parse_bound_flag(item) for item in qs.get("target_bound", []) if item.strip())
                    with lock:
                        res = export_prior_spec(
                            store,
                            template,
                            target_bounds=t_bounds or None,
                            band_ghz=band,
                            f0_ghz=f0,
                            substrate=substrate,
                            fidelity=fidelity,
                            allow_fake=allow_fake,
                            method=method,
                            n_diverse_seeds=seeds,
                        )
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/compare":
                raw_ids = list(qs.get("id", []))
                for csv_ids in qs.get("ids", []):
                    raw_ids.extend(part.strip() for part in csv_ids.split(",") if part.strip())
                try:
                    with lock:
                        res = compare_design_assets(store, raw_ids)
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/find":
                allow_fake = (qs.get("allow_fake") or ["false"])[0].lower() in ("1", "true", "yes")
                substrate = (qs.get("substrate") or [""])[0].strip() or None
                template = (qs.get("template") or [""])[0].strip() or None
                fidelity = (qs.get("fidelity") or [""])[0].strip() or None
                try:
                    f0 = _parse_float((qs.get("f0") or [""])[0])
                    s11_max = _parse_float((qs.get("s11_max") or [""])[0])
                    s21_min = _parse_float((qs.get("s21_min") or [""])[0])
                    ports_raw = (qs.get("ports") or [""])[0].strip()
                    ports = int(ports_raw) if ports_raw else None
                    limit = max(1, min(int((qs.get("limit") or ["20"])[0]), 100))
                    raw_band = (qs.get("band") or [""])[0].strip()
                    band = [float(x) for x in raw_band.split(",") if x.strip()] if raw_band else None
                    with lock:
                        res = find_designs_by_spec(
                            store,
                            f0_ghz=f0,
                            band_ghz=band,
                            s11_max_db=s11_max,
                            s21_min_db=s21_min,
                            n_ports=ports,
                            substrate=substrate,
                            template_family=template,
                            fidelity=fidelity,
                            allow_fake=allow_fake,
                            limit=limit,
                        )
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/curve":
                asset_id = (qs.get("id") or [""])[0].strip()
                if not asset_id:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "id parameter is required"})
                    return
                with lock:
                    try:
                        status, payload = _curve_payload(store, config, asset_id)
                    except Exception as exc:  # noqa: BLE001 a drawing aid must answer, never 500
                        status = HTTPStatus.OK
                        payload = {
                            "asset_id": asset_id, "title": None, "file": None, "format": None,
                            "freq_hz": [], "db": {}, "s11": None, "band_ghz": None,
                            "note": f"the curve could not be prepared: {exc}",
                        }
                self._send_json(status, payload)
                return

            if path == "/api/pareto":
                template = (qs.get("template") or [""])[0].strip()
                if not template:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "template parameter is required"})
                    return
                try:
                    objectives = [_parse_objective(raw) for raw in qs.get("objective", []) if raw.strip()]
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                if len(objectives) < 2:
                    self._send_json(HTTPStatus.BAD_REQUEST, {
                        "error": "at least two objectives are needed, each given as objective=metric:min "
                                 "or objective=metric:max",
                    })
                    return
                if len({name for name, _direction in objectives}) != len(objectives):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "the same metric was given twice"})
                    return
                allow_fake = (qs.get("allow_fake") or ["false"])[0].lower() in ("1", "true", "yes")
                raw_limit = (qs.get("limit") or [""])[0].strip()
                try:
                    limit = max(1, min(int(raw_limit), 20000)) if raw_limit else None
                except ValueError:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "limit must be an integer"})
                    return
                parsed = [{"metric": name, "direction": direction} for name, direction in objectives]
                with lock:
                    try:
                        res = compute_pareto_front(store, template, parsed, real_only=not allow_fake, limit=limit)
                        # The whole ranking with each point's recorded values, so the page can
                        # draw the dimmed tail and not only the front.
                        res["plot_points"] = _pareto_plot_points(store, res["ranks"], objectives)
                    except ValueError as exc:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                        return
                self._send_json(HTTPStatus.OK, res)
                return

            if path == "/api/pareto-metrics":
                template = (qs.get("template") or [""])[0].strip()
                if not template:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "template parameter is required"})
                    return
                allow_fake = (qs.get("allow_fake") or ["false"])[0].lower() in ("1", "true", "yes")
                with lock:
                    res = _pareto_metrics(store, template, allow_fake=allow_fake)
                self._send_json(HTTPStatus.OK, res)
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"unknown endpoint: {path}"})

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path != "/api/verify":
                self._send_json(HTTPStatus.NOT_FOUND, {"error": f"unknown endpoint: {parsed.path}"})
                return
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid Content-Length"})
                return
            if length <= 0 or length > 1_048_576:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "request body must be 1..1048576 bytes"})
                return
            try:
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"invalid JSON: {exc}"})
                return
            claims = payload if isinstance(payload, list) else payload.get("citations") if isinstance(payload, dict) else None
            if not isinstance(claims, list):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "expected a JSON list or {'citations': [...]}"})
                return
            with lock:
                report = verify_answer_citations(store, claims)
            self._send_json(HTTPStatus.OK, report)

    server = ThreadingHTTPServer((host, int(port)), Handler)
    return server, store


def serve_http(
    home: str | Path | None = None,
    *,
    host: str = "127.0.0.1",
    port: int = 8780,
) -> None:
    """Serve the read-only local web UI until interrupted."""
    if host not in ("127.0.0.1", "localhost", "::1"):
        print(
            "warning: binding to a non-loopback address exposes every indexed file to the network.",
            flush=True,
        )
    server, store = build_app(home, host=host, port=port)
    actual_port = server.server_address[1]
    print(f"design-kb web UI listening on http://{host}:{actual_port}/", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        store.close()
