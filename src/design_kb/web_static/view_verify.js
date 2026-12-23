// View 4: Citation Verification.

import { api } from './api.js';
import { t } from './i18n.js';
import { clearEl, makeEl, renderEmpty } from './state.js';

export function initVerifyView({ openAsset }) {
  const idEl = document.getElementById('vId');
  const quoteEl = document.getElementById('vQuote');
  const jsonEl = document.getElementById('vJson');
  const metaEl = document.getElementById('vMeta');
  const bodyEl = document.getElementById('vBody');

  async function runVerify(claims) {
    metaEl.textContent = t('common.loading');
    const { data } = await api.verify(claims);
    if (data.error) {
      metaEl.textContent = t('common.error', { msg: data.error });
      return;
    }
    metaEl.textContent = t('verify.summary', {
      ok: data.verified,
      total: data.total,
      fail: data.failed,
      ratio: data.ratio,
    });
    clearEl(bodyEl);
    const items = data.items || [];
    if (!items.length) {
      renderEmpty(bodyEl, t('common.none'));
      return;
    }
    for (const it of items) {
      const card = makeEl('div', 'hit');
      const head = makeEl('div', 'hit-head');
      const left = makeEl('div', 'hit-left');
      left.appendChild(makeEl('span', it.ok ? 'badge-ok' : 'badge-bad', it.ok ? 'VERIFIED' : 'FAILED'));
      left.appendChild(makeEl('span', 'title', it.claim || it.asset_id));
      head.appendChild(left);
      head.appendChild(makeEl('span', 'scores', it.matched_in || it.reason || ''));
      card.appendChild(head);
      card.appendChild(makeEl('div', 'src', `asset_id=${it.asset_id || '-'}`));
      card.appendChild(makeEl('div', 'snip', it.quote || ''));
      if (it.asset_id) card.addEventListener('click', () => openAsset(it.asset_id));
      bodyEl.appendChild(card);
    }
  }

  document.getElementById('btnVerifySingle').addEventListener('click', () => {
    const aid = idEl.value.trim();
    const quote = quoteEl.value.trim();
    if (!aid || !quote) return;
    const arr = [{ asset_id: aid, quote }];
    jsonEl.value = JSON.stringify(arr, null, 2);
    runVerify(arr);
  });

  document.getElementById('btnVerify').addEventListener('click', () => {
    try {
      const parsed = JSON.parse(jsonEl.value);
      const list = Array.isArray(parsed) ? parsed : (parsed.citations || []);
      runVerify(list);
    } catch (err) {
      metaEl.textContent = t('verify.badJson', { msg: err.message || String(err) });
    }
  });

  function loadAndVerify(citations) {
    jsonEl.value = JSON.stringify(citations || [], null, 2);
    runVerify(citations || []);
  }

  const trajFormatEl = document.getElementById('vTrajFormat');
  const trajTplEl = document.getElementById('vTrajTpl');
  const trajVerifiedEl = document.getElementById('vTrajVerified');
  const trajMetaEl = document.getElementById('vTrajMeta');
  const trajBodyEl = document.getElementById('vTrajBody');
  const trajBtnEl = document.getElementById('btnTrajPreview');

  async function runTrajPreview() {
    if (!trajMetaEl || !trajBodyEl) return;
    trajMetaEl.textContent = t('common.loading');
    const params = {
      format: trajFormatEl ? trajFormatEl.value : 'sft',
      verified_only: trajVerifiedEl && !trajVerifiedEl.checked ? '0' : '1',
      limit: '10',
    };
    const tpl = trajTplEl ? trajTplEl.value.trim() : '';
    if (tpl) params.template = tpl;
    const { ok, data } = await api.trajectoriesPreview(params);
    if (!ok || data.error) {
      trajMetaEl.textContent = t('common.error', { msg: data.error || 'preview failed' });
      clearEl(trajBodyEl);
      return;
    }
    trajMetaEl.textContent = t('verify.trajSummary', {
      fmt: (data.format || 'sft').toUpperCase(),
      emitted: data.emitted || 0,
      nda: data.excluded_nda || 0,
      unver: data.excluded_unverified || 0,
      refuted: data.excluded_refuted || 0,
    });
    clearEl(trajBodyEl);
    const records = data.records || [];
    if (!records.length) {
      renderEmpty(trajBodyEl, t('common.none'));
      return;
    }
    for (const rec of records) {
      const card = makeEl('div', 'hit');
      const head = makeEl('div', 'hit-head');
      const left = makeEl('div', 'hit-left');
      const badge = data.format === 'dpo'
        ? (rec.rejection_reason || 'DPO')
        : (data.format === 'grpo' || data.format === 'rlvr'
          ? `${rec.difficulty_tier || 'easy'} (n=${rec.group_size || 0})`
          : (rec.verification_basis || []).join(', '));
      left.appendChild(makeEl('span', 'badge-ok', badge || 'DERIVED'));
      left.appendChild(makeEl('span', 'title', rec.template_family || '-'));
      head.appendChild(left);
      const meta = rec.margin_delta !== undefined && rec.margin_delta !== null
        ? `Δ=${rec.margin_delta}`
        : (data.format === 'grpo' || data.format === 'rlvr'
          ? `mean_r=${rec.mean_reward ?? 0}`
          : ((rec.source_asset_ids || []).slice(0, 3).join(', ')));
      head.appendChild(makeEl('span', 'scores', meta));
      card.appendChild(head);
      const preview = data.format === 'dpo'
        ? `${rec.prompt || ''}\n---\nCHOSEN: ${rec.chosen || ''}\n---\nREJECTED: ${rec.rejected || ''}`
        : (data.format === 'grpo' || data.format === 'rlvr'
          ? `${rec.prompt || ''}\n---\nROLLOUTS: ${(rec.rollouts || []).map((r) => `r=${r.reward}, A=${r.group_advantage}, exit=${r.exit_code}`).join(' | ')}`
          : ((rec.messages || [])[2]?.content || ''));
      card.appendChild(makeEl('div', 'snip', preview));
      const firstId = (rec.source_asset_ids || [])[0];
      if (firstId) card.addEventListener('click', () => openAsset(firstId));
      trajBodyEl.appendChild(card);
    }
  }

  if (trajBtnEl) {
    trajBtnEl.addEventListener('click', runTrajPreview);
  }

  const SVG_NS = 'http://www.w3.org/2000/svg';
  const svgEl = (tag, attrs) => {
    const el = document.createElementNS(SVG_NS, tag);
    for (const [k, v] of Object.entries(attrs || {})) el.setAttribute(k, String(v));
    return el;
  };

  const causalSymEl = document.getElementById('vCausalSym');
  const causalTplEl = document.getElementById('vCausalTpl');
  const causalMetaEl = document.getElementById('vCausalMeta');
  const causalChartEl = document.getElementById('vCausalChart');
  const causalBtnEl = document.getElementById('btnCausalLoad');

  async function runCausalGraph() {
    if (!causalMetaEl || !causalChartEl) return;
    causalMetaEl.textContent = t('common.loading');
    const params = { limit: '10' };
    if (causalSymEl && causalSymEl.value.trim()) params.symptom = causalSymEl.value.trim();
    if (causalTplEl && causalTplEl.value.trim()) params.template = causalTplEl.value.trim();
    const { ok, data } = await api.causalGraph(params);
    if (!ok || data.error) {
      causalMetaEl.textContent = t('common.error', { msg: data.error || 'load failed' });
      clearEl(causalChartEl);
      return;
    }
    const edges = data.edges || [];
    causalMetaEl.textContent = t('verify.causalSummary', {
      n: edges.length,
      nda: data.n_nda_excluded_assets || 0,
      mode: data.demo ? 'DEMO' : 'LIVE',
    });
    clearEl(causalChartEl);
    if (!edges.length) {
      renderEmpty(causalChartEl, t('common.none'));
      return;
    }
    const rowH = 34;
    const width = 520;
    const height = Math.max(96, edges.length * rowH + 28);
    const svg = svgEl('svg', { viewBox: `0 0 ${width} ${height}`, width: '100%', role: 'img', 'aria-label': 'Causal Remediation Graph Wilson LCB' });
    svg.style.maxWidth = '100%';
    svg.style.height = 'auto';
    svg.appendChild(svgEl('rect', { x: 0, y: 0, width, height, fill: 'var(--bg-elevated, transparent)', rx: 6 }));
    edges.forEach((edge, i) => {
      const y = 14 + i * rowH;
      const lcb = Math.max(0, Math.min(1, Number(edge.wilson_lcb || 0)));
      const label = `${edge.action_key || '-'} (${edge.n_validated || 0}/${edge.n_total || 0})`;
      const lbl = svgEl('text', { x: 8, y: y + 16, fill: 'var(--text, currentColor)', 'font-size': 11 });
      lbl.textContent = label.slice(0, 32);
      svg.appendChild(lbl);
      const barX = 210;
      const barW = 240;
      svg.appendChild(svgEl('rect', { x: barX, y: y + 5, width: barW, height: 14, fill: 'var(--border, #444)', opacity: 0.35, rx: 3 }));
      const fillColor = lcb >= 0.45 ? 'var(--ok, #22c55e)' : (lcb >= 0.2 ? 'var(--accent, #38bdf8)' : 'var(--warn, #f59e0b)');
      svg.appendChild(svgEl('rect', { x: barX, y: y + 5, width: Math.max(2, barW * lcb), height: 14, fill: fillColor, rx: 3 }));
      const valTxt = svgEl('text', { x: barX + barW + 8, y: y + 16, fill: 'var(--text-muted, currentColor)', 'font-size': 11 });
      valTxt.textContent = lcb.toFixed(3);
      svg.appendChild(valTxt);
    });
    causalChartEl.appendChild(svg);
  }

  const couplingOrderEl = document.getElementById('vCouplingOrder');
  const couplingMetaEl = document.getElementById('vCouplingMeta');
  const couplingChartEl = document.getElementById('vCouplingChart');
  const couplingBtnEl = document.getElementById('btnCouplingLoad');

  async function runCouplingCompare() {
    if (!couplingMetaEl || !couplingChartEl) return;
    couplingMetaEl.textContent = t('common.loading');
    const order = couplingOrderEl ? couplingOrderEl.value : '2';
    const { ok, data } = await api.couplingCompare({ order });
    if (!ok || data.error) {
      couplingMetaEl.textContent = t('common.error', { msg: data.error || 'load failed' });
      clearEl(couplingChartEl);
      return;
    }
    const cm = data.matrix_a || {};
    const m = cm.m_matrix || [];
    const vf = data.loewner_vf || {};
    const sim = (data.comparison || {}).similarity;
    couplingMetaEl.textContent = t('verify.couplingSummary', {
      order: cm.order || order,
      rmse: cm.reconstruction_rmse_db ?? '-',
      sim: sim ?? '-',
      poles: (vf.poles_hz || []).length,
    });
    clearEl(couplingChartEl);
    if (!m.length) {
      renderEmpty(couplingChartEl, t('common.none'));
      return;
    }
    const dim = m.length;
    const cell = dim <= 4 ? 46 : 36;
    const pad = 28;
    const size = pad + dim * cell + 16;
    const svg = svgEl('svg', { viewBox: `0 0 ${size} ${size}`, width: '100%', role: 'img', 'aria-label': 'N+2 Coupling Matrix Heatmap' });
    svg.style.maxWidth = `${Math.max(240, size)}px`;
    svg.style.height = 'auto';
    const maxAbs = Math.max(1e-6, ...m.flat().map((v) => Math.abs(Number(v) || 0)));
    const names = ['S', ...Array.from({ length: dim - 2 }, (_, k) => `R${k + 1}`), 'L'];
    for (let i = 0; i < dim; i++) {
      const rl = svgEl('text', { x: 4, y: pad + i * cell + cell * 0.6, fill: 'var(--text-muted, currentColor)', 'font-size': 10 });
      rl.textContent = names[i];
      svg.appendChild(rl);
      const cl = svgEl('text', { x: pad + i * cell + cell * 0.5, y: 16, 'text-anchor': 'middle', fill: 'var(--text-muted, currentColor)', 'font-size': 10 });
      cl.textContent = names[i];
      svg.appendChild(cl);
      for (let j = 0; j < dim; j++) {
        const val = Number(m[i][j]) || 0;
        const mag = Math.min(1, Math.abs(val) / maxAbs);
        const col = val < 0 ? 'var(--warn, #f59e0b)' : 'var(--accent, #38bdf8)';
        svg.appendChild(svgEl('rect', {
          x: pad + j * cell + 1,
          y: pad + i * cell + 1,
          width: cell - 2,
          height: cell - 2,
          rx: 4,
          fill: mag > 0.01 ? col : 'var(--border, #444)',
          opacity: mag > 0.01 ? (0.18 + 0.72 * mag).toFixed(2) : '0.18',
        }));
        const vt = svgEl('text', {
          x: pad + j * cell + cell * 0.5,
          y: pad + i * cell + cell * 0.58,
          'text-anchor': 'middle',
          fill: 'var(--text, currentColor)',
          'font-size': 9,
        });
        vt.textContent = Math.abs(val) < 0.005 ? '0' : val.toFixed(2);
        svg.appendChild(vt);
      }
    }
    couplingChartEl.appendChild(svg);
  }

  if (causalBtnEl) causalBtnEl.addEventListener('click', runCausalGraph);
  if (couplingBtnEl) couplingBtnEl.addEventListener('click', runCouplingCompare);
  runCausalGraph();
  runCouplingCompare();

  const boundsMetaEl = document.getElementById('vBoundsMeta');
  const boundsChartEl = document.getElementById('vBoundsChart');
  const boundsBtnEl = document.getElementById('btnBoundsLoad');

  async function runBoundsCoverage() {
    if (!boundsMetaEl || !boundsChartEl) return;
    boundsMetaEl.textContent = t('common.loading');
    const { ok, data } = await api.boundsCoverage();
    if (!ok || data.error) {
      boundsMetaEl.textContent = t('common.error', { msg: data.error || 'load failed' });
      clearEl(boundsChartEl);
      return;
    }
    const rules = data.rules || [];
    const total = data.total_rules || rules.length || 62;
    const covered = data.covered_count || 0;
    const pct = total > 0 ? ((covered / total) * 100).toFixed(1) : '0.0';
    boundsMetaEl.textContent = t('verify.boundsSummary', {
      covered,
      total,
      pct,
      nda: data.n_nda_excluded_assets || 0,
      mode: data.demo ? 'DEMO' : 'LIVE',
    });
    clearEl(boundsChartEl);
    if (!rules.length) {
      renderEmpty(boundsChartEl, t('common.none'));
      return;
    }
    const cols = 11;
    const cellW = 42;
    const cellH = 28;
    const gap = 4;
    const rows = Math.ceil(rules.length / cols);
    const width = cols * (cellW + gap) + 12;
    const height = rows * (cellH + gap) + 12;
    const svg = svgEl('svg', { viewBox: `0 0 ${width} ${height}`, width: '100%', role: 'img', 'aria-label': 'B1-B62 Coverage Heatmap' });
    svg.style.maxWidth = '100%';
    svg.style.height = 'auto';
    rules.forEach((rule, idx) => {
      const r = Math.floor(idx / cols);
      const c = idx % cols;
      const x = 6 + c * (cellW + gap);
      const y = 6 + r * (cellH + gap);
      const st = rule.status || 'uncovered';
      const fill = st === 'covered_verified'
        ? 'var(--ok, #22c55e)'
        : (st === 'covered_unverified' ? 'var(--warn, #f59e0b)' : 'var(--border, #444)');
      const opacity = st === 'uncovered' ? '0.28' : '0.82';
      const rect = svgEl('rect', { x, y, width: cellW, height: cellH, rx: 4, fill, opacity });
      const title = svgEl('title', {});
      title.textContent = `${rule.b_code} (${rule.pack}): assets=${rule.asset_count}, verified=${rule.verified_count}`;
      rect.appendChild(title);
      svg.appendChild(rect);
      const txt = svgEl('text', {
        x: x + cellW / 2,
        y: y + cellH / 2 + 4,
        'text-anchor': 'middle',
        fill: st === 'uncovered' ? 'var(--text-muted, currentColor)' : '#0f172a',
        'font-size': 10,
      });
      txt.textContent = rule.b_code;
      svg.appendChild(txt);
    });
    boundsChartEl.appendChild(svg);
  }

  const privacyMetaEl = document.getElementById('vPrivacyMeta');
  const privacyChartEl = document.getElementById('vPrivacyChart');
  const privacyBtnEl = document.getElementById('btnPrivacyLoad');

  async function runPrivacyLedger() {
    if (!privacyMetaEl || !privacyChartEl) return;
    privacyMetaEl.textContent = t('common.loading');
    const { ok, data } = await api.privacyLedger();
    if (!ok || data.error) {
      privacyMetaEl.textContent = t('common.error', { msg: data.error || 'load failed' });
      clearEl(privacyChartEl);
      return;
    }
    const epsMax = Math.max(1e-9, Number(data.epsilon_budget || 0));
    const epsUsed = Math.max(0, Number(data.epsilon_spent || 0));
    const dltMax = Math.max(1e-18, Number(data.delta_budget || 0));
    const dltUsed = Math.max(0, Number(data.delta_spent || 0));
    privacyMetaEl.textContent = t('verify.privacySummary', {
      eps_used: epsUsed.toFixed(2),
      eps_max: epsMax.toFixed(2),
      dlt_used: dltUsed.toExponential(1),
      dlt_max: dltMax.toExponential(1),
      kmin: data.k_min_policy || 5,
      exports: data.n_exports || 0,
      mode: data.demo ? 'DEMO' : 'LIVE',
    });
    clearEl(privacyChartEl);
    const width = 460;
    const height = 86;
    const svg = svgEl('svg', { viewBox: `0 0 ${width} ${height}`, width: '100%', role: 'img', 'aria-label': 'DP Privacy Budget Ledger' });
    svg.style.maxWidth = '100%';
    svg.style.height = 'auto';
    const bars = [
      { label: 'ε (epsilon)', ratio: Math.min(1, epsUsed / epsMax), text: `${epsUsed.toFixed(2)} / ${epsMax.toFixed(2)}` },
      { label: 'δ (delta)', ratio: Math.min(1, dltUsed / dltMax), text: `${dltUsed.toExponential(1)} / ${dltMax.toExponential(1)}` },
    ];
    bars.forEach((b, i) => {
      const y = 14 + i * 36;
      const lbl = svgEl('text', { x: 8, y: y + 14, fill: 'var(--text, currentColor)', 'font-size': 11 });
      lbl.textContent = b.label;
      svg.appendChild(lbl);
      const bx = 98;
      const bw = 230;
      svg.appendChild(svgEl('rect', { x: bx, y: y + 3, width: bw, height: 16, rx: 4, fill: 'var(--border, #444)', opacity: 0.35 }));
      const fill = b.ratio >= 0.9 ? 'var(--bad, #ef4444)' : (b.ratio >= 0.65 ? 'var(--warn, #f59e0b)' : 'var(--ok, #22c55e)');
      svg.appendChild(svgEl('rect', { x: bx, y: y + 3, width: Math.max(2, bw * b.ratio), height: 16, rx: 4, fill }));
      const vt = svgEl('text', { x: bx + bw + 10, y: y + 14, fill: 'var(--text-muted, currentColor)', 'font-size': 11 });
      vt.textContent = b.text;
      svg.appendChild(vt);
    });
    privacyChartEl.appendChild(svg);
  }

  if (boundsBtnEl) boundsBtnEl.addEventListener('click', runBoundsCoverage);
  if (privacyBtnEl) privacyBtnEl.addEventListener('click', runPrivacyLedger);
  runBoundsCoverage();
  runPrivacyLedger();

  return { runVerify, loadAndVerify, runTrajPreview, runCausalGraph, runCouplingCompare, runBoundsCoverage, runPrivacyLedger };
}
