"""Minimal read-only local loopback web UI for searching, priors, diagnosis, and verification."""

from __future__ import annotations

import json
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from .config import LibraryConfig
from .context import context_pack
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
<title>design-kb · Local Library</title>
<style>
  :root { --bg: #0f1419; --card: #182028; --ink: #e8eef4; --muted: #93a1b0; --accent: #38bdf8; --ok: #22c55e; --bad: #ef4444; --line: #27323f; }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: system-ui, -apple-system, sans-serif; background: var(--bg); color: var(--ink); line-height: 1.5; }
  header { padding: 14px 24px; border-bottom: 1px solid var(--line); display: flex; flex-wrap: wrap; gap: 12px; align-items: center; justify-content: space-between; }
  header h1 { margin: 0; font-size: 18px; letter-spacing: 0.3px; }
  .pill { font-size: 12px; color: var(--muted); background: var(--card); border: 1px solid var(--line); padding: 4px 10px; border-radius: 999px; }
  main { max-width: 1120px; margin: 18px auto; padding: 0 20px 48px; }
  .tabs { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 14px; border-bottom: 1px solid var(--line); padding-bottom: 10px; }
  .tab { background: var(--card); color: var(--muted); border: 1px solid var(--line); border-radius: 6px; padding: 7px 14px; cursor: pointer; font-size: 13px; font-weight: 600; }
  .tab.active { background: var(--accent); color: #081018; border-color: var(--accent); }
  .pane { display: none; }
  .pane.active { display: block; }
  .bar { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 10px; align-items: center; }
  .chips { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 12px; }
  .chip { background: var(--card); color: var(--muted); border: 1px solid var(--line); border-radius: 999px; padding: 3px 10px; font-size: 12px; cursor: pointer; }
  .chip.active, .chip:hover { color: var(--accent); border-color: var(--accent); }
  input, select, textarea, button { background: var(--card); color: var(--ink); border: 1px solid var(--line); border-radius: 6px; padding: 8px 11px; font-size: 14px; }
  input#q, input#dq { flex: 1 1 300px; }
  textarea { width: 100%; min-height: 130px; font-family: monospace; font-size: 12px; }
  button { background: var(--accent); color: #081018; font-weight: 600; border: none; cursor: pointer; }
  button.sec { background: var(--card); color: var(--ink); border: 1px solid var(--line); }
  .meta { color: var(--muted); font-size: 13px; margin: 10px 0 12px; }
  .hit { background: var(--card); border: 1px solid var(--line); border-radius: 8px; padding: 13px 16px; margin-bottom: 10px; cursor: pointer; }
  .hit:hover { border-color: var(--accent); }
  .hit-head { display: flex; flex-wrap: wrap; gap: 8px; align-items: baseline; justify-content: space-between; }
  .kind { font-size: 11px; text-transform: uppercase; color: var(--accent); border: 1px solid var(--accent); padding: 1px 6px; border-radius: 4px; }
  .badge-ok { font-size: 11px; color: var(--ok); border: 1px solid var(--ok); padding: 1px 6px; border-radius: 4px; }
  .badge-bad { font-size: 11px; color: var(--bad); border: 1px solid var(--bad); padding: 1px 6px; border-radius: 4px; }
  .title { font-weight: 600; margin-left: 6px; }
  .scores { font-size: 12px; color: var(--muted); font-family: monospace; }
  .src { font-size: 12px; color: var(--muted); margin-top: 4px; word-break: break-all; }
  .snip { margin-top: 8px; font-size: 13px; color: #cfd8e3; white-space: pre-wrap; }
  .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 10px; margin-bottom: 12px; }
  .box-card { background: var(--card); border: 1px solid var(--line); border-radius: 8px; padding: 12px; }
  .box-card h4 { margin: 0 0 6px; font-size: 13px; color: var(--accent); }
  table { width: 100%; border-collapse: collapse; font-size: 13px; margin-top: 8px; }
  th, td { border-bottom: 1px solid var(--line); padding: 6px 8px; text-align: left; }
  dialog { background: var(--card); color: var(--ink); border: 1px solid var(--line); border-radius: 10px; max-width: 860px; width: 92%; max-height: 85vh; padding: 20px; }
  dialog::backdrop { background: rgba(0, 0, 0, 0.7); }
  pre { background: #0b0f14; border: 1px solid var(--line); border-radius: 6px; padding: 12px; overflow: auto; max-height: 36vh; font-size: 12px; white-space: pre-wrap; }
</style>
</head>
<body>
<header>
  <h1>design-kb <span class="pill" id="stats">loading...</span></h1>
  <div class="pill" id="models"></div>
</header>
<main>
  <div class="tabs">
    <button class="tab active" data-tab="search">检索 / Context</button>
    <button class="tab" data-tab="prior">先验范围 (Prior Pack)</button>
    <button class="tab" data-tab="diagnose">调参诊断 (Diagnose)</button>
    <button class="tab" data-tab="find">按指标找设计 (Find / Compare)</button>
    <button class="tab" data-tab="verify">引文核验 (Verify)</button>
  </div>

  <section class="pane active" id="pane-search">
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
    <div id="results"></div>
  </section>

  <section class="pane" id="pane-prior">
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
<script>
const $ = (id) => document.getElementById(id);
let lastCitations = [];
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
  if (Array.isArray(d.templates) && d.templates.length) {
    for (const tpl of d.templates) {
      const opt = document.createElement('option');
      opt.value = tpl; opt.textContent = tpl;
      sel.appendChild(opt);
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
    ? `<table><tr><th>Parameter</th><th>Low</th><th>High</th></tr>` + bEntries.map(([k, v]) => `<tr><td>${k}</td><td>${v.low}</td><td>${v.high}</td></tr>`).join('') + `</table>`
    : `<div class="src">暂无推荐区间。</div>`);
  body.appendChild(bcard);
  for (const pt of (d.points || [])) {
    const el = document.createElement('div');
    el.className = 'hit';
    el.innerHTML = `<div class="hit-head"><div><span class="kind">${pt.fidelity_tier || 'unknown'}</span><span class="title">cost ${pt.cost}</span></div><span class="scores">${pt.band_ghz || ''} · ${pt.substrate || ''}</span></div><div class="src">run=${pt.run_id || '-'} trial=${pt.trial_number} id=${pt.asset_id}</div><div class="snip">${JSON.stringify(pt.params || {})}</div>`;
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
    ? d.sensitivities.map(s => `<div><strong>${s.template}</strong>: ${(s.ranking||[]).slice(0,4).map(x=>`${x.param}(${x.score})`).join(', ')}</div>`).join('')
    : `<div class="src">${(d.notes||[]).find(n=>n.includes('sensitivity')) || '无记录敏感度'}</div>`);
  const bCard = document.createElement('div'); bCard.className = 'box-card';
  const bEnt = Object.entries(d.recommended_bounds || {});
  bCard.innerHTML = `<h4>推荐范围 (${d.bounds_meta?.method || '-'})</h4>` + (bEnt.length
    ? bEnt.map(([k, v]) => `<div><code>${k}</code>: [${v.low}, ${v.high}]</div>`).join('')
    : `<div class="src">未识别模板或无历史点</div>`);
  grid.appendChild(sCard); grid.appendChild(bCard);
  body.appendChild(grid);
  for (const rl of (d.rules || [])) {
    const el = document.createElement('div'); el.className = 'hit';
    el.innerHTML = `<div class="hit-head"><div><span class="kind">rule</span><span class="title">${rl.id} · ${rl.description}</span></div><span class="scores">${rl.category || ''}</span></div><div class="snip">${rl.formula || ''}</div><div class="src">id=${rl.asset_id}</div>`;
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
    el.innerHTML = `<div class="hit-head"><div><span class="${it.ok ? 'badge-ok' : 'badge-bad'}">${it.ok ? 'VERIFIED' : 'FAILED'}</span><span class="title">${it.claim || it.asset_id}</span></div><span class="scores">${it.matched_in || it.reason}</span></div><div class="src">asset_id=${it.asset_id}</div><div class="snip">${it.quote}</div>`;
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
  $('btnDoCmp').style.display = d.hits.length >= 2 ? 'inline-block' : 'none';
  for (const h of (d.hits || [])) {
    const el = document.createElement('div'); el.className = 'hit';
    const src = (h.files || []).map(f => `${f.root}:${f.path}`).join(' | ');
    el.innerHTML = `<div class="hit-head"><div><input type="checkbox" class="cmp-chk" value="${h.asset_id}" style="width:auto;margin-right:8px" onclick="event.stopPropagation()"><span class="kind">${h.kind}</span><span class="title">${h.template_family || h.title}</span></div><span class="scores">${h.fidelity_tier} · s11=${h.metrics?.s11_db ?? '-'} dB · margin=${h.spec_check?.s11_margin_db ?? '-'} dB</span></div><div class="src">${src}  id=${h.asset_id}</div><div class="snip">${JSON.stringify(h.params || {})}</div>`;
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
  const vRows = Object.entries(d.varying_params || {}).map(([k, v]) => `<tr><td>${k}</td><td>${(v.values||[]).join(', ')}</td><td>Δ=${v.delta ?? '-'}</td></tr>`).join('');
  const dRows = (d.empirical_deltas || []).slice(0, 5).map(x => `<div><code>${x.param} -> ${x.metric}</code>: ${x.pearson_r !== undefined ? 'r=' + x.pearson_r : 'slope=' + x.slope}</div>`).join('');
  card.innerHTML = `<h4>对比 ${d.n_assets} 项 (${d.shared_template_family || 'mixed'})</h4>` + (vRows ? `<table><tr><th>差异参数</th><th>各资产值</th><th>变化</th></tr>${vRows}</table>` : '') + (dRows ? `<h4>经验趋势 (derived)</h4>${dRows}` : '');
  box.prepend(card);
}
$('btnFind').onclick = doFind;
$('btnDoCmp').onclick = doCompareSelected;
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
