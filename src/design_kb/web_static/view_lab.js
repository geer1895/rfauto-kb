// Loop Bench v6.2 — RF Analysis Suite (Retrieval Breakdown, Sketch-to-Design, Failure Patterns,
// Knowledge-Gap Heatmap, Design Lineage + What-If, Auto-Dossier, Part Compare,
// Solver Convergence, Models Doctor, Orchestrator Manifest, Feature Flags).
// Pure vanilla ES module: zero CDN, zero unsafe DOM sinks, zero top-level DOM access.

import { t } from './i18n.js';
import { clearEl, fmtNum, makeEl, state } from './state.js';

const SVG_NS = 'http://www.w3.org/2000/svg';

function svgEl(tag, attrs = {}, text) {
  const el = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v !== undefined && v !== null) el.setAttribute(k, String(v));
  }
  if (text !== undefined && text !== null) el.textContent = String(text);
  return el;
}

/**
 * Pure helper: convert sketched [f_ghz, s11_db] points into a bounding mask object.
 * Safe to call in Node.js unit tests without a DOM.
 */
export function sketchPointsToMask(points) {
  if (!Array.isArray(points) || points.length === 0) return null;
  const clean = [];
  for (const pair of points) {
    if (!Array.isArray(pair) || pair.length < 2) continue;
    const f = Number(pair[0]);
    const s = Number(pair[1]);
    if (!Number.isFinite(f) || !Number.isFinite(s) || f < 0) continue;
    clean.push([f, s]);
  }
  if (clean.length === 0) return null;
  clean.sort((a, b) => a[0] - b[0]);
  let fMin = clean[0][0];
  let fMax = clean[clean.length - 1][0];
  let sMin = clean[0][1];
  let sMax = clean[0][1];
  for (const [f, s] of clean) {
    if (f < fMin) fMin = f;
    if (f > fMax) fMax = f;
    if (s < sMin) sMin = s;
    if (s > sMax) sMax = s;
  }
  return {
    f_min: Number(fMin.toFixed(4)),
    f_max: Number(fMax.toFixed(4)),
    s11_max: Number(sMax.toFixed(2)),
    s11_min: Number(sMin.toFixed(2)),
    point_count: clean.length,
  };
}

/**
 * Pure helper: map a knowledge-gap heatmap cell (count, coverage_status) to a color.
 * Returns CSS hex colors with strong contrast on both Bench Dark and Lab Paper.
 */
export function heatmapCellColor(count, status) {
  const n = Number(count);
  const st = String(status || '').trim().toLowerCase();
  if (!Number.isFinite(n) || n <= 0 || st === 'empty') return '#334155';
  if (st === 'uncalibrated_low_fidelity') return '#D97706';
  if (st === 'sparse') return '#B45309';
  if (st === 'no_measured') return '#0284C7';
  if (n >= 10) return '#0D9488';
  if (n >= 5) return '#14B8A6';
  return '#2DD4BF';
}

async function fetchJson(url, options) {
  const resp = await fetch(url, options);
  let data = null;
  try {
    data = await resp.json();
  } catch {
    data = { error: `HTTP ${resp.status}` };
  }
  return { ok: resp.ok, status: resp.status, data };
}

function makeCiteButton(assetId, label, openAsset) {
  const btn = makeEl('button', 'cite-link', label || assetId);
  btn.type = 'button';
  btn.addEventListener('click', () => {
    if (openAsset && assetId) openAsset(assetId);
  });
  return btn;
}

function renderBadgeRow(container, items) {
  const row = makeEl('div', 'chips lab-badges');
  for (const [cls, text] of items) {
    row.appendChild(makeEl('span', `pill ${cls}`, text));
  }
  container.appendChild(row);
}

function renderXrayResult(container, data, openAsset) {
  clearEl(container);
  if (!data || data.error) {
    container.appendChild(makeEl('div', 'empty', (data && data.error) || t('common.none')));
    return;
  }
  const xray = data.xray || {};
  const stages = xray.stages_ms || {};
  const timingItems = Object.entries(stages)
    .filter(([, v]) => Number.isFinite(Number(v)))
    .map(([k, v]) => ['', `${k}: ${fmtNum(v, 2)} ms`]);
  if (xray.mode) timingItems.unshift(['status-pill', `mode: ${xray.mode}`]);
  const ftsStage = xray.fts_stage || data.fts_stage;
  if (ftsStage) {
    const isTurbo = ftsStage === 'stage1_high_idf' || ftsStage === 'stage2_full';
    timingItems.push([isTurbo ? 'fts-pill fts-pill-turbo' : 'fts-pill', `${t('lab.xrayFtsStage')}: ${ftsStage}`]);
  }
  if (data.demo_fallback) timingItems.push(['lab-pill-warn', 'demo_fallback']);
  renderBadgeRow(container, timingItems);

  const aliases = Array.isArray(xray.expanded_aliases) ? xray.expanded_aliases : [];
  if (aliases.length) {
    const aliasLine = makeEl('div', 'meta');
    aliasLine.textContent = `${t('lab.xrayAliases')}: ${aliases.join(', ')}`;
    container.appendChild(aliasLine);
  }

  const cands = Array.isArray(xray.candidates) ? xray.candidates : [];
  if (!cands.length) {
    container.appendChild(makeEl('div', 'empty', t('lab.xrayEmpty')));
    return;
  }

  const legend = makeEl('div', 'legend lab-legend');
  const legDefs = [
    ['lab-seg-word', 'word'],
    ['lab-seg-vec', 'vec'],
    ['lab-seg-alias', 'alias'],
    ['lab-seg-rerank', 'rerank'],
    ['lab-seg-sib', 'sib_bonus'],
    ['lab-seg-pen', 'penalty'],
  ];
  for (const [cls, lbl] of legDefs) {
    const item = makeEl('span', 'legend-item');
    item.appendChild(makeEl('span', `legend-swatch ${cls}`));
    item.appendChild(makeEl('span', '', lbl));
    legend.appendChild(item);
  }
  container.appendChild(legend);

  const list = makeEl('div', 'lab-xray-list');
  const stageBreakdown = (c) => {
    const wb = Math.max(0, Number(c.word_bonus || 0));
    const v = Math.max(0, Number(c.vec_sim || 0) * 0.35);
    const a = Math.max(0, Number(c.alias_bonus || 0));
    const r = Math.max(0, Number(c.rerank_raw || 0) * 0.25);
    const s = Math.max(0, Number(c.sib_bonus || 0));
    const p = Math.abs(Math.min(0, Number(c.weak_penalty || 0)));
    const hasHybrid = (wb + v + a + r + s + p) > 0;
    const w = hasHybrid ? wb : Math.max(0, Number(c.final_score || 0));
    return { w, v, a, r, s, p, hasHybrid };
  };
  const maxTotal = Math.max(
    0.05,
    ...cands.map((c) => {
      const b = stageBreakdown(c);
      return b.w + b.v + b.a + b.r + b.s + b.p;
    }),
  );

  for (const c of cands.slice(0, 12)) {
    const row = makeEl('div', 'lab-xray-row');
    const head = makeEl('div', 'lab-xray-head');
    head.appendChild(makeEl('span', 'lab-rank', `#${c.rank || '-'}`));
    head.appendChild(makeCiteButton(c.asset_id, c.title || c.asset_id, openAsset));
    head.appendChild(makeEl('span', 'pill', c.kind || 'asset'));
    head.appendChild(makeEl('span', 'lab-score mono', `score=${fmtNum(c.final_score, 4)}`));
    row.appendChild(head);

    const { w, v, a, r, s, p, hasHybrid } = stageBreakdown(c);

    const svgW = 520;
    const svgH = 18;
    const svg = svgEl('svg', { viewBox: `0 0 ${svgW} ${svgH}`, class: 'lab-xray-svg', role: 'img' });
    svg.appendChild(svgEl('rect', { x: 0, y: 2, width: svgW, height: 14, rx: 4, class: 'lab-bar-bg' }));
    let x = 0;
    const wordTip = hasHybrid
      ? `word=${fmtNum(c.word_bonus, 3)}`
      : `bm25_word=${fmtNum(c.final_score, 3)} cov=${fmtNum(c.word_cov, 2)}`;
    const parts = [
      ['lab-seg-word', w, wordTip],
      ['lab-seg-vec', v, `vec_sim=${fmtNum(c.vec_sim, 3)}`],
      ['lab-seg-alias', a, `alias=${fmtNum(c.alias_bonus, 3)}`],
      ['lab-seg-rerank', r, `rerank=${fmtNum(c.rerank_raw, 3)}`],
      ['lab-seg-sib', s, `sib=${fmtNum(c.sib_bonus, 3)}`],
      ['lab-seg-pen', p, `penalty=${fmtNum(c.weak_penalty, 3)}`],
    ];
    for (const [cls, val, label] of parts) {
      if (val <= 0) continue;
      const bw = Math.max(2, (val / maxTotal) * svgW);
      const rect = svgEl('rect', { x: x.toFixed(1), y: 2, width: Math.min(bw, svgW - x).toFixed(1), height: 14, class: cls });
      rect.appendChild(svgEl('title', {}, label));
      svg.appendChild(rect);
      x += bw;
      if (x >= svgW) break;
    }
    row.appendChild(svg);
    list.appendChild(row);
  }
  container.appendChild(list);
}

function renderSketchResults(container, data, mask, openAsset) {
  clearEl(container);
  if (!data || data.error) {
    container.appendChild(makeEl('div', 'empty', (data && data.error) || t('common.none')));
    return;
  }
  const badges = [
    ['lab-pill-warn', t('lab.notSolverBadge')],
  ];
  if (mask) {
    badges.push(['', `mask: ${mask.f_min}-${mask.f_max} GHz, S11 <= ${mask.s11_max} dB (${mask.point_count} pts)`]);
  }
  renderBadgeRow(container, badges);

  const rows = Array.isArray(data.results) ? data.results : [];
  if (!rows.length) {
    container.appendChild(makeEl('div', 'empty', t('lab.sketchEmpty')));
    return;
  }
  const table = makeEl('table');
  const thead = makeEl('thead');
  const hr = makeEl('tr');
  for (const label of [t('lab.colAsset'), t('lab.colScore'), 'f_res (GHz)', 'S11 min (dB)', 'RMSE (dB)']) {
    hr.appendChild(makeEl('th', '', label));
  }
  thead.appendChild(hr);
  table.appendChild(thead);
  const tbody = makeEl('tbody');
  for (const r of rows) {
    const tr = makeEl('tr');
    const tdA = makeEl('td');
    tdA.appendChild(makeCiteButton(r.asset_id, r.title || r.asset_id, openAsset));
    tr.appendChild(tdA);
    tr.appendChild(makeEl('td', 'mono', fmtNum(r.score ?? r.coverage_ratio ?? r.similarity, 3)));
    tr.appendChild(makeEl('td', 'mono', fmtNum(r.f_res_ghz, 3)));
    tr.appendChild(makeEl('td', 'mono', fmtNum(r.s11_min_db, 2)));
    tr.appendChild(makeEl('td', 'mono', fmtNum(r.rmse_db, 2)));
    tbody.appendChild(tr);
  }
  table.appendChild(tbody);
  container.appendChild(table);
}

function renderFailureRadar(container, data, openAsset) {
  clearEl(container);
  if (!data || data.error) {
    container.appendChild(makeEl('div', 'empty', (data && data.error) || t('common.none')));
    return;
  }
  renderBadgeRow(container, [
    ['status-pill', `${t('lab.radarScanned')}: ${data.n_failures_scanned ?? 0}`],
    ['', `${t('lab.radarClusters')}: ${data.n_archetypes ?? 0}`],
    ['lab-pill-warn', t('lab.notSolverBadge')],
  ]);

  const list = Array.isArray(data.archetypes) ? data.archetypes : [];
  if (!list.length) {
    container.appendChild(makeEl('div', 'empty', t('lab.radarEmpty')));
    return;
  }
  const grid = makeEl('div', 'grid-2 lab-radar-grid');
  for (const arch of list) {
    const card = makeEl('div', 'lab-subcard');
    const head = makeEl('div', 'lab-subcard-head');
    head.appendChild(makeEl('strong', '', arch.label || arch.archetype_id));
    head.appendChild(makeEl('span', 'pill lab-pill-fail', `×${arch.count ?? 0}`));
    card.appendChild(head);

    const sigRow = makeEl('div', 'chips');
    for (const s of (arch.symptom_signature || [])) {
      sigRow.appendChild(makeEl('span', 'pill', s));
    }
    card.appendChild(sigRow);

    const ranges = arch.param_ranges && typeof arch.param_ranges === 'object'
      ? Object.entries(arch.param_ranges)
      : [];
    if (ranges.length) {
      const pr = makeEl('ul', 'compact-list mono');
      for (const [pk, stats] of ranges.slice(0, 4)) {
        pr.appendChild(makeEl('li', '', `${pk}: ${fmtNum(stats.min, 2)} .. ${fmtNum(stats.max, 2)} (med ${fmtNum(stats.median, 2)})`));
      }
      card.appendChild(pr);
    }

    const citeRow = makeEl('div', 'chips lab-cite-row');
    for (const c of (arch.citations || []).slice(0, 4)) {
      citeRow.appendChild(makeCiteButton(c.asset_id, c.asset_id, openAsset));
    }
    for (const r of (arch.linked_rules || []).slice(0, 2)) {
      citeRow.appendChild(makeCiteButton(r.asset_id, r.rule_id || r.asset_id, openAsset));
    }
    card.appendChild(citeRow);
    grid.appendChild(card);
  }
  container.appendChild(grid);
}

function renderKnowledgeGap(container, data, openAsset) {
  clearEl(container);
  if (!data || data.error) {
    container.appendChild(makeEl('div', 'empty', (data && data.error) || t('common.none')));
    return;
  }
  renderBadgeRow(container, [
    ['status-pill', `facets: ${data.n_real_facets ?? 0}`],
    ['', `sparse < ${data.sparse_threshold ?? 5}`],
    ['lab-pill-warn', t('lab.notSolverBadge')],
  ]);

  const bands = Array.isArray(data.bands) ? data.bands : [];
  const subs = Array.isArray(data.substrates) ? data.substrates : [];
  const matrix = Array.isArray(data.coverage_matrix) ? data.coverage_matrix : [];
  const cellMap = new Map();
  for (const row of matrix) {
    const key = `${row.band}||${row.substrate}`;
    const prev = cellMap.get(key);
    if (!prev || Number(row.total_real || 0) > Number(prev.total_real || 0)) {
      cellMap.set(key, row);
    }
  }

  if (bands.length && subs.length) {
    const cellW = 104;
    const cellH = 42;
    const padL = 96;
    const padT = 30;
    const svgW = padL + subs.length * cellW + 16;
    const svgH = padT + bands.length * cellH + 16;
    const svg = svgEl('svg', { viewBox: `0 0 ${svgW} ${svgH}`, class: 'lab-heatmap-svg', role: 'img' });

    subs.forEach((sub, j) => {
      svg.appendChild(svgEl('text', {
        x: padL + j * cellW + cellW / 2,
        y: padT - 10,
        'text-anchor': 'middle',
        class: 'lab-hm-label',
      }, sub));
    });
    bands.forEach((band, i) => {
      svg.appendChild(svgEl('text', {
        x: padL - 8,
        y: padT + i * cellH + cellH / 2 + 4,
        'text-anchor': 'end',
        class: 'lab-hm-label',
      }, band));
      subs.forEach((sub, j) => {
        const entry = cellMap.get(`${band}||${sub}`) || { total_real: 0, coverage_status: 'empty' };
        const count = Number(entry.total_real || 0);
        const status = entry.coverage_status || (count > 0 ? 'covered' : 'empty');
        const fill = heatmapCellColor(count, status);
        const rx = padL + j * cellW + 3;
        const ry = padT + i * cellH + 3;
        const rect = svgEl('rect', {
          x: rx,
          y: ry,
          width: cellW - 6,
          height: cellH - 6,
          rx: 6,
          fill,
          class: 'lab-hm-cell',
        });
        rect.appendChild(svgEl('title', {}, `${band} × ${sub}: ${count} (${status})`));
        svg.appendChild(rect);
        svg.appendChild(svgEl('text', {
          x: rx + (cellW - 6) / 2,
          y: ry + (cellH - 6) / 2 + 4,
          'text-anchor': 'middle',
          class: 'lab-hm-val',
        }, count > 0 ? `${count}` : '0'));
      });
    });
    container.appendChild(svg);
  } else {
    container.appendChild(makeEl('div', 'empty', t('lab.gapEmpty')));
  }

  const leg = makeEl('div', 'legend lab-legend');
  for (const [color, label] of [
    [heatmapCellColor(12, 'covered'), 'covered (≥10)'],
    [heatmapCellColor(6, 'no_measured'), 'no_measured'],
    [heatmapCellColor(3, 'uncalibrated_low_fidelity'), 'uncalibrated'],
    [heatmapCellColor(2, 'sparse'), 'sparse'],
    [heatmapCellColor(0, 'empty'), 'empty'],
  ]) {
    const it = makeEl('span', 'legend-item');
    const dot = svgEl('svg', { width: 12, height: 12, viewBox: '0 0 12 12' });
    dot.appendChild(svgEl('rect', { x: 1, y: 1, width: 10, height: 10, rx: 2, fill: color }));
    it.appendChild(dot);
    it.appendChild(makeEl('span', '', label));
    leg.appendChild(it);
  }
  container.appendChild(leg);

  const anchors = Array.isArray(data.recommended_anchors) ? data.recommended_anchors : [];
  if (anchors.length) {
    container.appendChild(makeEl('h5', 'rule-subhead', t('lab.gapAnchors')));
    const ul = makeEl('ul', 'compact-list');
    for (const a of anchors.slice(0, 6)) {
      const li = makeEl('li');
      li.appendChild(makeEl('span', 'pill', `#${a.rank} ${a.gap_type}`));
      li.appendChild(makeEl('span', '', ` ${a.rationale || ''}`));
      for (const aid of (a.asset_ids || []).slice(0, 2)) {
        li.appendChild(makeEl('span', '', ' '));
        li.appendChild(makeCiteButton(aid, aid, openAsset));
      }
      ul.appendChild(li);
    }
    container.appendChild(ul);
  }
}

function renderLineage(container, data, activeIdx, onScrub, openAsset) {
  clearEl(container);
  if (!data || data.error) {
    container.appendChild(makeEl('div', 'empty', (data && data.error) || t('common.none')));
    return;
  }
  const milestones = Array.isArray(data.milestones) ? data.milestones : [];
  if (!milestones.length) {
    container.appendChild(makeEl('div', 'empty', t('lab.lineageEmpty')));
    return;
  }
  const idx = Math.max(0, Math.min(activeIdx, milestones.length - 1));
  const cur = milestones[idx];

  const scrubWrap = makeEl('div', 'lab-scrub-wrap');
  const range = makeEl('input', 'rf-slider');
  range.type = 'range';
  range.min = '0';
  range.max = String(milestones.length - 1);
  range.step = '1';
  range.value = String(idx);
  range.addEventListener('input', () => onScrub(Number(range.value)));
  scrubWrap.appendChild(range);

  const track = makeEl('div', 'lab-timeline-strip');
  milestones.forEach((m, i) => {
    const dot = makeEl('button', `lab-ms-btn${i === idx ? ' active' : ''}${m.stage === 'failure' || m.status === 'fail' ? ' fail' : ''}`, `${i + 1}`);
    dot.type = 'button';
    dot.title = `${m.timestamp || ''} · ${m.title || m.asset_id}`;
    dot.addEventListener('click', () => onScrub(i));
    track.appendChild(dot);
  });
  scrubWrap.appendChild(track);
  container.appendChild(scrubWrap);

  const card = makeEl('div', 'lab-subcard');
  const head = makeEl('div', 'lab-subcard-head');
  head.appendChild(makeEl('strong', '', cur.title || cur.asset_id));
  head.appendChild(makeEl('span', 'pill', `${cur.stage || cur.kind} · ${cur.fidelity_tier || cur.solver || '-'}`));
  card.appendChild(head);

  const meta = makeEl('div', 'meta mono');
  meta.textContent = `${cur.timestamp || '-'}  |  S11=${fmtNum(cur.s11_max_db, 2)} dB  |  S21=${fmtNum(cur.s21_min_db, 2)} dB  |  cost=${fmtNum(cur.cost, 3)}`;
  card.appendChild(meta);

  if (cur.params && Object.keys(cur.params).length) {
    card.appendChild(makeEl('div', 'meta mono', `params: ${JSON.stringify(cur.params)}`));
  }
  const cRow = makeEl('div', 'chips');
  cRow.appendChild(makeCiteButton(cur.asset_id, cur.asset_id, openAsset));
  card.appendChild(cRow);
  container.appendChild(card);

  if (data.what_if) {
    const wi = data.what_if;
    const wiCard = makeEl('div', 'est-callout');
    wiCard.appendChild(makeEl('span', 'pill lab-pill-warn', t('lab.whatIfBadge')));
    const deltas = wi.predicted_metric_deltas && typeof wi.predicted_metric_deltas === 'object'
      ? Object.entries(wi.predicted_metric_deltas).map(([k, v]) => `Δ${k}=${Number(v) >= 0 ? '+' : ''}${fmtNum(v, 3)}`).join(', ')
      : (wi.reason || '-');
    wiCard.appendChild(makeEl('span', 'mono', ` ${deltas}`));
    if (wi.uncertainty_note) {
      wiCard.appendChild(makeEl('div', 'meta', wi.uncertainty_note));
    }
    container.appendChild(wiCard);
  }
}

function renderDossier(container, data, fmtMode, onToggleFmt) {
  clearEl(container);
  if (!data || data.error) {
    container.appendChild(makeEl('div', 'empty', (data && data.error) || t('common.none')));
    return;
  }
  const cert = data.citation_certificate || {};
  const allOk = Boolean(cert.all_ok);
  const badges = [
    [allOk ? 'lab-pill-ok' : 'lab-pill-fail', `${t('lab.dossierCert')}: ${cert.verified ?? 0}/${cert.total ?? 0}`],
    ['lab-pill-warn', t('lab.notSolverBadge')],
  ];
  renderBadgeRow(container, badges);

  const bar = makeEl('div', 'bar compact-bar');
  const btnMd = makeEl('button', fmtMode === 'md' ? 'btn-primary' : 'btn-sec', 'Markdown');
  btnMd.type = 'button';
  btnMd.addEventListener('click', () => onToggleFmt('md'));
  const btnTex = makeEl('button', fmtMode === 'tex' ? 'btn-primary' : 'btn-sec', 'LaTeX');
  btnTex.type = 'button';
  btnTex.addEventListener('click', () => onToggleFmt('tex'));
  const btnCopy = makeEl('button', 'btn-sec', t('lab.dossierCopy'));
  btnCopy.type = 'button';
  const content = fmtMode === 'tex' ? (data.latex_tables || '') : (data.markdown || '');
  btnCopy.addEventListener('click', async () => {
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(content);
      }
      btnCopy.textContent = t('lab.dossierCopied');
      setTimeout(() => { btnCopy.textContent = t('lab.dossierCopy'); }, 1400);
    } catch {
      btnCopy.textContent = t('lab.dossierCopyFail');
    }
  });
  bar.appendChild(btnMd);
  bar.appendChild(btnTex);
  bar.appendChild(btnCopy);
  container.appendChild(bar);

  const pre = makeEl('pre', 'lab-dossier-pre', content || t('common.none'));
  container.appendChild(pre);
}

function renderConflicts(container, data) {
  clearEl(container);
  const list = data && Array.isArray(data.conflicts) ? data.conflicts : [];
  if (!list.length) {
    container.appendChild(makeEl('div', 'meta', t('lab.conflictsNone')));
    return;
  }
  for (const c of list) {
    const card = makeEl('div', 'lab-subcard');
    const head = makeEl('div', 'lab-subcard-head');
    head.appendChild(makeEl('strong', '', `${c.older_fidelity_tier || '?'} → ${c.newer_fidelity_tier || '?'}`));
    head.appendChild(makeEl('span', 'pill lab-pill-warn', c.suggested_action || 'human_review'));
    card.appendChild(head);
    card.appendChild(makeEl('div', 'meta', `${c.older_note_id}: ${c.older_claim || ''}`));
    card.appendChild(makeEl('div', 'meta', `${c.newer_note_id}: ${c.newer_claim || ''}`));
    container.appendChild(card);
  }
}

function renderModelsDoctor(container, data) {
  clearEl(container);
  if (!data || data.error) {
    container.appendChild(makeEl('div', 'empty', (data && data.error) || t('common.none')));
    return;
  }
  const badges = [];
  if (data.fallback) badges.push(['lab-pill-warn', t('lab.doctorFallback')]);
  const ort = data.onnxruntime && typeof data.onnxruntime === 'object' ? data.onnxruntime : {};
  const ortOk = Boolean(ort.installed);
  const ortLabel = ortOk && ort.version ? `onnxruntime ${ort.version}` : `onnxruntime: ${ortOk ? t('lab.doctorReady') : t('lab.doctorMissing')}`;
  badges.push([ortOk ? 'lab-pill-ok' : '', ortLabel]);
  if (ort.configured_provider) badges.push(['', `EP: ${ort.configured_provider}`]);
  const duckOk = Boolean(data.duckdb_available);
  const duckBadge = duckOk
    ? (data.duckdb_version ? `duckdb ${data.duckdb_version}` : `duckdb: ${t('lab.doctorReady')}`)
    : `duckdb: ${t('lab.doctorMissing')}`;
  badges.push([duckOk ? 'lab-pill-ok' : '', duckBadge]);
  renderBadgeRow(container, badges);

  const grid = makeEl('div', 'doc-grid');

  const epCard = makeEl('div', 'lab-subcard');
  epCard.appendChild(makeEl('strong', '', t('lab.doctorEps')));
  const providers = Array.isArray(ort.available_providers) ? ort.available_providers : [];
  const epRow = makeEl('div', 'chips lab-cite-row');
  if (providers.length) {
    for (const ep of providers) {
      epRow.appendChild(makeEl('span', 'pill mono lab-pill-ok', String(ep)));
    }
  } else {
    epRow.appendChild(makeEl('span', 'meta', t('common.none')));
  }
  epCard.appendChild(epRow);
  grid.appendChild(epCard);

  const fmtModel = (val) => {
    if (!val) return 'off';
    if (typeof val === 'string') return val;
    if (val.configured) return val.spec || 'configured';
    return 'off';
  };
  const mCard = makeEl('div', 'lab-subcard');
  mCard.appendChild(makeEl('strong', '', t('lab.doctorModels')));
  const mList = makeEl('ul', 'compact-list mono');
  mList.appendChild(makeEl('li', '', `encoder: ${fmtModel(data.vector_encoder)}`));
  mList.appendChild(makeEl('li', '', `reranker: ${fmtModel(data.reranker)}`));
  mCard.appendChild(mList);
  grid.appendChild(mCard);

  const pCard = makeEl('div', 'lab-subcard');
  pCard.appendChild(makeEl('strong', '', t('lab.doctorParsers')));
  const parsers = data.parsers && typeof data.parsers === 'object' ? data.parsers : {};
  const pEntries = Object.entries(parsers);
  const pRow = makeEl('div', 'chips lab-cite-row');
  if (pEntries.length) {
    for (const [name, info] of pEntries) {
      const ready = typeof info === 'boolean' ? info : Boolean(info && (info.available || info.installed || info.ready));
      pRow.appendChild(makeEl('span', ready ? 'pill mono lab-pill-ok' : 'pill mono', `${name}: ${ready ? t('lab.doctorReady') : t('lab.doctorMissing')}`));
    }
  } else {
    pRow.appendChild(makeEl('span', 'meta', t('common.none')));
  }
  pCard.appendChild(pRow);
  grid.appendChild(pCard);

  const dCard = makeEl('div', 'lab-subcard');
  dCard.appendChild(makeEl('strong', '', t('lab.doctorDuckdb')));
  const dStatus = duckOk
    ? t('lab.doctorDuckdbReady', { ver: data.duckdb_version || '?' })
    : t('lab.doctorDuckdbMissing');
  const dRow = makeEl('div', 'chips lab-cite-row');
  dRow.appendChild(makeEl('span', duckOk ? 'pill mono lab-pill-ok' : 'pill mono', dStatus));
  dCard.appendChild(dRow);
  grid.appendChild(dCard);

  container.appendChild(grid);
}

function renderPartCompare(container, data, openAsset) {
  clearEl(container);
  if (!data) return;
  if (data.error) {
    container.appendChild(makeEl('div', 'empty', t('common.error', { msg: data.error })));
    return;
  }
  const parts = Array.isArray(data.parts) ? data.parts : [];
  const metrics = Array.isArray(data.metrics) ? data.metrics : [];
  const matrix = data.matrix && typeof data.matrix === 'object' ? data.matrix : {};
  const coverage = data.coverage && typeof data.coverage === 'object' ? data.coverage : {};

  renderBadgeRow(container, [
    ['lab-pill-warn', t('lab.notSolverBadge')],
    ['status-pill', `parts: ${parts.length}`],
    ['', `metrics: ${metrics.length}`],
  ]);

  if (parts.length) {
    const covText = parts
      .map((p) => {
        const c = coverage[p] || {};
        return `${p}: ${c.populated_metrics ?? 0}/${metrics.length} (${c.matched_assets ?? 0} assets)`;
      })
      .join(' · ');
    container.appendChild(makeEl('div', 'meta mono', t('lab.partCompareCoverage', { parts: covText })));
  }

  if (!parts.length || !metrics.length) {
    container.appendChild(makeEl('div', 'empty', t('lab.partCompareEmpty')));
    return;
  }

  const table = makeEl('table', 'lab-compare-table');
  const thead = makeEl('thead');
  const hr = makeEl('tr');
  hr.appendChild(makeEl('th', '', t('lab.partCompareColMetric')));
  for (const p of parts) hr.appendChild(makeEl('th', '', p));
  thead.appendChild(hr);
  table.appendChild(thead);

  const tbody = makeEl('tbody');
  for (const m of metrics) {
    const tr = makeEl('tr');
    tr.appendChild(makeEl('td', 'mono', m));
    const row = matrix[m] && typeof matrix[m] === 'object' ? matrix[m] : {};
    for (const p of parts) {
      const cell = row[p];
      if (!cell || cell.value === null || cell.value === undefined) {
        tr.appendChild(makeEl('td', 'lab-cell-missing mono', '—'));
        continue;
      }
      const td = makeEl('td', cell.conflict ? 'lab-cell-conflict' : '');
      const unitStr = cell.unit ? ` ${cell.unit}` : '';
      td.appendChild(makeEl('span', 'mono', `${fmtNum(cell.value, 4)}${unitStr}`));
      if (cell.conflict) {
        td.appendChild(document.createTextNode(' '));
        td.appendChild(makeEl('span', 'pill lab-pill-warn', t('lab.partCompareConflict')));
      }
      if (cell.asset_id) {
        td.appendChild(document.createTextNode(' '));
        td.appendChild(makeCiteButton(cell.asset_id, cell.title || cell.asset_id, openAsset));
      }
      tr.appendChild(td);
    }
    tbody.appendChild(tr);
  }
  table.appendChild(tbody);
  container.appendChild(table);
}

function renderConvergence(container, data, openAsset) {
  clearEl(container);
  if (!data || data.error) {
    container.appendChild(makeEl('div', 'empty', (data && data.error) || t('common.none')));
    return;
  }
  renderBadgeRow(container, [
    ['lab-pill-warn', t('lab.notSolverBadge')],
    ['status-pill', `${t('lab.convTotalParsed')}: ${data.total_parsed ?? 0}`],
    ['lab-pill-ok', `${t('lab.convConverged')}: ${data.converged_count ?? 0}`],
    [Number(data.energy_trapped_count || 0) > 0 ? 'lab-pill-warn' : '', `${t('lab.convEnergyTrapped')}: ${data.energy_trapped_count ?? 0}`],
    [Number(data.diverged_count || 0) > 0 ? 'lab-pill-fail' : '', `${t('lab.convDiverged')}: ${data.diverged_count ?? 0}`],
  ]);

  const records = Array.isArray(data.records) ? data.records : [];
  if (!records.length) {
    container.appendChild(makeEl('div', 'empty', t('lab.convEmpty')));
    return;
  }

  const table = makeEl('table', 'lab-conv-table');
  const thead = makeEl('thead');
  const hr = makeEl('tr');
  for (const h of [
    t('lab.convColAsset'),
    t('lab.convColSolver'),
    t('lab.convColStatus'),
    t('lab.convColDetail'),
    t('lab.convColFlags'),
  ]) {
    hr.appendChild(makeEl('th', '', h));
  }
  thead.appendChild(hr);
  table.appendChild(thead);

  const tbody = makeEl('tbody');
  for (const r of records.slice(0, 40)) {
    const tr = makeEl('tr');
    const tdA = makeEl('td');
    tdA.appendChild(makeCiteButton(r.asset_id, r.title || r.asset_id, openAsset));
    tr.appendChild(tdA);
    tr.appendChild(makeEl('td', 'mono', r.solver_detected || '-'));

    const tdSt = makeEl('td');
    if (r.converged === true) {
      tdSt.appendChild(makeEl('span', 'pill lab-pill-ok', t('lab.convConverged')));
    } else if (r.converged === false) {
      tdSt.appendChild(makeEl('span', 'pill lab-pill-fail', t('lab.convNonConverged')));
    } else {
      tdSt.appendChild(makeEl('span', 'pill', t('lab.convUnknown')));
    }
    tr.appendChild(tdSt);

    const detailParts = [];
    if (r.final_delta_s !== null && r.final_delta_s !== undefined) detailParts.push(`ΔS=${fmtNum(r.final_delta_s, 5)}`);
    if (r.final_energy_db !== null && r.final_energy_db !== undefined) detailParts.push(`E=${fmtNum(r.final_energy_db, 1)} dB`);
    tr.appendChild(makeEl('td', 'mono', detailParts.length ? detailParts.join(' · ') : '—'));

    const tdF = makeEl('td');
    const flags = Array.isArray(r.flags) ? r.flags : [];
    if (flags.length) {
      for (const fl of flags) {
        tdF.appendChild(makeEl('span', 'pill mono hygiene-flag', String(fl)));
        tdF.appendChild(document.createTextNode(' '));
      }
    } else {
      tdF.textContent = '—';
    }
    tr.appendChild(tdF);
    tbody.appendChild(tr);
  }
  table.appendChild(tbody);
  container.appendChild(table);
}

function renderManifest(container, data) {
  clearEl(container);
  if (!data || data.error) {
    container.appendChild(makeEl('div', 'empty', (data && data.error) || t('common.none')));
    return;
  }
  const feat = data.features && typeof data.features === 'object' ? data.features : {};
  const mcp = data.mcp && typeof data.mcp === 'object' ? data.mcp : {};
  renderBadgeRow(container, [
    ['status-pill', `${t('lab.manifestVer')}: ${data.version ?? '-'}`],
    ['', `${t('lab.manifestFeatures')}: ${feat.total ?? '-'}`],
    ['lab-pill-ok', `${t('lab.manifestMcpFull')}: ${mcp.full_tool_count ?? '-'}`],
    ['', `${t('lab.manifestMcpCompact')}: ${mcp.compact_tool_count ?? '-'}`],
  ]);
  const pre = makeEl('pre', 'lab-manifest-pre', JSON.stringify(data, null, 2));
  container.appendChild(pre);
}

function renderFeatureMatrix(container, data) {
  clearEl(container);
  if (!data || data.error) {
    container.appendChild(makeEl('div', 'empty', (data && data.error) || t('common.none')));
    return;
  }
  const features = Array.isArray(data.features) ? data.features : [];
  renderBadgeRow(container, [
    ['status-pill', `${t('lab.featTotal')}: ${data.count ?? features.length}`],
    ['lab-pill-ok', `${t('lab.featOn')}: ${data.enabled_count ?? 0}`],
    ['', `${t('lab.featDefOn')}: ${data.default_on ?? 0}`],
    ['', `${t('lab.featDefOff')}: ${data.default_off ?? 0}`],
  ]);

  const groups = [
    [t('lab.featGroupOn'), features.filter((f) => f.default_enabled)],
    [t('lab.featGroupOff'), features.filter((f) => !f.default_enabled)],
  ];
  const lang = state.lang === 'en' ? 'en' : 'zh';
  for (const [title, items] of groups) {
    if (!items.length) continue;
    container.appendChild(makeEl('h5', 'rule-subhead', `${title} (${items.length})`));
    const table = makeEl('table');
    const thead = makeEl('thead');
    const hr = makeEl('tr');
    for (const h of [t('lab.featId'), t('lab.featStatus'), t('lab.featCategory'), t('lab.featExtras'), t('lab.featDesc'), 'CLI']) {
      hr.appendChild(makeEl('th', '', h));
    }
    thead.appendChild(hr);
    table.appendChild(thead);
    const tbody = makeEl('tbody');
    for (const f of items) {
      const tr = makeEl('tr');
      tr.appendChild(makeEl('td', 'mono', f.feature_id));
      const tdSt = makeEl('td');
      tdSt.appendChild(makeEl('span', f.enabled ? 'pill lab-pill-ok' : 'pill', f.enabled ? 'ON' : 'OFF'));
      if (f.source && f.source !== 'default') {
        tdSt.appendChild(document.createTextNode(' '));
        tdSt.appendChild(makeEl('span', 'pill mono', f.source));
      }
      tr.appendChild(tdSt);
      tr.appendChild(makeEl('td', '', f.category || '-'));
      const missing = Array.isArray(f.missing_extras) ? f.missing_extras : [];
      tr.appendChild(makeEl('td', 'mono', missing.length ? `missing: ${missing.join(', ')}` : (f.available ? 'ready' : '-')));
      tr.appendChild(makeEl('td', '', lang === 'en' ? (f.description_en || '') : (f.description_zh || f.description_en || '')));
      const action = f.enabled ? 'disable' : 'enable';
      tr.appendChild(makeEl('td', 'mono', `dkb features ${action} ${f.feature_id}`));
      tbody.appendChild(tr);
    }
    table.appendChild(tbody);
    container.appendChild(table);
  }
}

export function initLabView({ openAsset }) {
  let sketchPoints = [];
  let drawing = false;
  let lineageData = null;
  let lineageIdx = 0;
  let dossierData = null;
  let dossierMode = 'md';
  let lastXray = null;
  let lastSketch = null;
  let lastSketchMask = null;
  let lastRadar = null;
  let lastGap = null;
  let lastConflicts = null;
  let lastFeatures = null;
  let lastModelsDoctor = null;
  let lastPartCompare = null;
  let lastConvergence = null;
  let lastManifest = null;

  const tplSel = document.getElementById('labTpl');
  const xrayInput = document.getElementById('labXrayQ');
  const xrayBody = document.getElementById('labXrayBody');
  const sketchSvg = document.getElementById('labSketchSvg');
  const sketchBody = document.getElementById('labSketchBody');
  const radarBody = document.getElementById('labRadarBody');
  const gapBody = document.getElementById('labGapBody');
  const lineageBody = document.getElementById('labLineageBody');
  const deltaKeyEl = document.getElementById('labDeltaKey');
  const deltaValEl = document.getElementById('labDeltaVal');
  const dossierBody = document.getElementById('labDossierBody');
  const conflictsBody = document.getElementById('labConflictsBody');
  const featuresBody = document.getElementById('labFeaturesBody');
  const modelsDoctorBody = document.getElementById('labModelsDoctorBody');
  const partNamesInput = document.getElementById('labPartNames');
  const partMetricsInput = document.getElementById('labPartMetrics');
  const comparePartsBody = document.getElementById('labComparePartsBody');
  const convSolverSel = document.getElementById('labConvSolver');
  const convBody = document.getElementById('labConvBody');
  const manifestDetails = document.getElementById('labManifestDetails');
  const manifestBody = document.getElementById('labManifestBody');
  const btnManifestCopy = document.getElementById('btnLabManifestCopy');

  function getTemplate() {
    return (tplSel && tplSel.value) || (state.templates && state.templates[0]) || 'wilkinson_power_divider';
  }

  // ---- Sketch SVG Canvas (0..6 GHz x -40..0 dB) ----
  const SK_W = 560;
  const SK_H = 190;
  const SK_PAD = { l: 42, r: 16, t: 14, b: 28 };
  const F_MIN = 0.5;
  const F_MAX = 6.0;
  const S_MIN = -40;
  const S_MAX = 0;

  function drawSketchCanvas() {
    if (!sketchSvg) return;
    clearEl(sketchSvg);
    const pw = SK_W - SK_PAD.l - SK_PAD.r;
    const ph = SK_H - SK_PAD.t - SK_PAD.b;
    sketchSvg.setAttribute('viewBox', `0 0 ${SK_W} ${SK_H}`);
    sketchSvg.appendChild(svgEl('rect', { x: SK_PAD.l, y: SK_PAD.t, width: pw, height: ph, class: 'lab-sketch-bg' }));
    for (let db = -40; db <= 0; db += 10) {
      const y = SK_PAD.t + ((S_MAX - db) / (S_MAX - S_MIN)) * ph;
      sketchSvg.appendChild(svgEl('line', { x1: SK_PAD.l, y1: y, x2: SK_PAD.l + pw, y2: y, class: 'lab-sketch-grid' }));
      sketchSvg.appendChild(svgEl('text', { x: SK_PAD.l - 6, y: y + 4, 'text-anchor': 'end', class: 'lab-hm-label' }, `${db}`));
    }
    for (let f = 1; f <= 6; f += 1) {
      const x = SK_PAD.l + ((f - F_MIN) / (F_MAX - F_MIN)) * pw;
      sketchSvg.appendChild(svgEl('line', { x1: x, y1: SK_PAD.t, x2: x, y2: SK_PAD.t + ph, class: 'lab-sketch-grid' }));
      sketchSvg.appendChild(svgEl('text', { x, y: SK_H - 8, 'text-anchor': 'middle', class: 'lab-hm-label' }, `${f} GHz`));
    }
    if (sketchPoints.length >= 2) {
      const d = sketchPoints
        .map(([f, s], i) => {
          const x = SK_PAD.l + ((f - F_MIN) / (F_MAX - F_MIN)) * pw;
          const y = SK_PAD.t + ((S_MAX - s) / (S_MAX - S_MIN)) * ph;
          return `${i === 0 ? 'M' : 'L'}${x.toFixed(1)},${y.toFixed(1)}`;
        })
        .join(' ');
      sketchSvg.appendChild(svgEl('path', { d, class: 'lab-sketch-path', fill: 'none' }));
    }
    for (const [f, s] of sketchPoints) {
      const x = SK_PAD.l + ((f - F_MIN) / (F_MAX - F_MIN)) * pw;
      const y = SK_PAD.t + ((S_MAX - s) / (S_MAX - S_MIN)) * ph;
      sketchSvg.appendChild(svgEl('circle', { cx: x.toFixed(1), cy: y.toFixed(1), r: 2.5, class: 'lab-sketch-dot' }));
    }
  }

  function pointerToData(evt) {
    const rect = sketchSvg.getBoundingClientRect();
    const scaleX = SK_W / Math.max(1, rect.width);
    const scaleY = SK_H / Math.max(1, rect.height);
    const sx = (evt.clientX - rect.left) * scaleX;
    const sy = (evt.clientY - rect.top) * scaleY;
    const pw = SK_W - SK_PAD.l - SK_PAD.r;
    const ph = SK_H - SK_PAD.t - SK_PAD.b;
    const f = F_MIN + Math.max(0, Math.min(1, (sx - SK_PAD.l) / pw)) * (F_MAX - F_MIN);
    const s = S_MAX - Math.max(0, Math.min(1, (sy - SK_PAD.t) / ph)) * (S_MAX - S_MIN);
    return [Number(f.toFixed(3)), Number(s.toFixed(2))];
  }

  function addSketchPoint(pt) {
    const last = sketchPoints[sketchPoints.length - 1];
    if (last && Math.hypot(pt[0] - last[0], (pt[1] - last[1]) / 10) < 0.06) return;
    if (sketchPoints.length < 180) {
      sketchPoints.push(pt);
      drawSketchCanvas();
    }
  }

  if (sketchSvg) {
    sketchSvg.addEventListener('pointerdown', (e) => {
      drawing = true;
      if (sketchSvg.setPointerCapture) sketchSvg.setPointerCapture(e.pointerId);
      addSketchPoint(pointerToData(e));
    });
    sketchSvg.addEventListener('pointermove', (e) => {
      if (!drawing) return;
      addSketchPoint(pointerToData(e));
    });
    const endDraw = () => { drawing = false; };
    sketchSvg.addEventListener('pointerup', endDraw);
    sketchSvg.addEventListener('pointercancel', endDraw);
    drawSketchCanvas();
  }

  async function runXray() {
    const q = (xrayInput?.value || '').trim() || 'wilkinson isolation resistor';
    const { data } = await fetchJson(`/api/search/explain?${new URLSearchParams({ q }).toString()}`);
    lastXray = data;
    if (xrayBody) renderXrayResult(xrayBody, data, openAsset);
  }

  async function runSketchSearch() {
    const pts = sketchPoints.length >= 2
      ? sketchPoints
      : [[2.1, -6], [2.3, -15], [2.4, -24], [2.5, -16], [2.7, -7]];
    const mask = sketchPointsToMask(pts);
    const payload = { points: pts, masks: mask ? [{ f_min: mask.f_min, f_max: mask.f_max, s11_max: mask.s11_max }] : [] };
    const { data } = await fetchJson('/api/waveforms/sketch-search', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    lastSketch = data;
    lastSketchMask = mask;
    if (sketchBody) renderSketchResults(sketchBody, data, mask, openAsset);
  }

  async function loadRadarAndGap() {
    const tpl = getTemplate();
    const [rRes, gRes] = await Promise.all([
      fetchJson(`/api/failure-radar?${new URLSearchParams({ template: tpl }).toString()}`),
      fetchJson(`/api/knowledge-gap?${new URLSearchParams({ template: tpl }).toString()}`),
    ]);
    lastRadar = rRes.data;
    lastGap = gRes.data;
    if (radarBody) renderFailureRadar(radarBody, lastRadar, openAsset);
    if (gapBody) renderKnowledgeGap(gapBody, lastGap, openAsset);
  }

  async function loadLineage() {
    const tpl = getTemplate();
    const qs = new URLSearchParams({ template: tpl });
    const dk = (deltaKeyEl?.value || '').trim();
    const dv = (deltaValEl?.value || '').trim();
    if (dk && dv !== '') {
      qs.set('delta_key', dk);
      qs.set('delta_val', dv);
    }
    const { data } = await fetchJson(`/api/lineage?${qs.toString()}`);
    lineageData = data;
    lineageIdx = Math.max(0, ((data && data.milestones) || []).length - 1);
    rerenderLineage();
  }

  function rerenderLineage() {
    if (!lineageBody || !lineageData) return;
    renderLineage(lineageBody, lineageData, lineageIdx, (nextIdx) => {
      lineageIdx = nextIdx;
      rerenderLineage();
    }, openAsset);
  }

  async function loadDossierAndConflicts() {
    const tpl = getTemplate();
    const [dRes, cRes] = await Promise.all([
      fetchJson(`/api/dossier?${new URLSearchParams({ template: tpl }).toString()}`),
      fetchJson(`/api/note-conflicts?${new URLSearchParams({ template: tpl }).toString()}`),
    ]);
    dossierData = dRes.data;
    lastConflicts = cRes.data;
    rerenderDossier();
    if (conflictsBody) renderConflicts(conflictsBody, lastConflicts);
  }

  function rerenderDossier() {
    if (!dossierBody || !dossierData) return;
    renderDossier(dossierBody, dossierData, dossierMode, (nextMode) => {
      dossierMode = nextMode;
      rerenderDossier();
    });
  }

  async function loadFeatures() {
    const { data } = await fetchJson('/api/features');
    lastFeatures = data;
    if (featuresBody) renderFeatureMatrix(featuresBody, lastFeatures);
  }

  async function loadModelsDoctor() {
    const { data } = await fetchJson('/api/models-doctor');
    lastModelsDoctor = data;
    if (modelsDoctorBody) renderModelsDoctor(modelsDoctorBody, lastModelsDoctor);
  }

  async function runCompareParts() {
    if (!comparePartsBody) return;
    const names = (partNamesInput?.value || '').trim();
    if (!names) {
      lastPartCompare = null;
      clearEl(comparePartsBody);
      comparePartsBody.appendChild(makeEl('div', 'meta', t('lab.partCompareNeedNames')));
      return;
    }
    const qs = new URLSearchParams({ names });
    const metrics = (partMetricsInput?.value || '').trim();
    if (metrics) qs.set('metrics', metrics);
    const { data } = await fetchJson(`/api/compare-parts?${qs.toString()}`);
    lastPartCompare = data;
    renderPartCompare(comparePartsBody, lastPartCompare, openAsset);
  }

  async function loadConvergence() {
    if (!convBody) return;
    const solver = (convSolverSel?.value || 'auto').trim() || 'auto';
    const qs = new URLSearchParams({ solver, limit: '100' });
    const { data } = await fetchJson(`/api/convergence?${qs.toString()}`);
    lastConvergence = data;
    renderConvergence(convBody, lastConvergence, openAsset);
  }

  async function loadManifest() {
    if (!manifestBody) return;
    const { data } = await fetchJson('/api/manifest');
    lastManifest = data;
    renderManifest(manifestBody, lastManifest);
  }

  async function loadAll() {
    await Promise.all([
      runXray(),
      loadRadarAndGap(),
      loadLineage(),
      loadDossierAndConflicts(),
      loadConvergence(),
      loadModelsDoctor(),
      loadFeatures(),
    ]);
  }

  document.getElementById('btnLabXray')?.addEventListener('click', runXray);
  xrayInput?.addEventListener('keydown', (e) => { if (e.key === 'Enter') runXray(); });
  document.getElementById('btnLabSketchSearch')?.addEventListener('click', runSketchSearch);
  document.getElementById('btnLabSketchClear')?.addEventListener('click', () => {
    sketchPoints = [];
    lastSketch = null;
    lastSketchMask = null;
    drawSketchCanvas();
    if (sketchBody) clearEl(sketchBody);
  });
  document.getElementById('btnLabRefreshAll')?.addEventListener('click', loadAll);
  document.getElementById('btnLabLineage')?.addEventListener('click', loadLineage);
  document.getElementById('btnLabDossier')?.addEventListener('click', loadDossierAndConflicts);
  document.getElementById('btnLabModelsDoctor')?.addEventListener('click', loadModelsDoctor);
  document.getElementById('btnLabFeatures')?.addEventListener('click', loadFeatures);
  document.getElementById('btnLabCompareParts')?.addEventListener('click', runCompareParts);
  partNamesInput?.addEventListener('keydown', (e) => { if (e.key === 'Enter') runCompareParts(); });
  partMetricsInput?.addEventListener('keydown', (e) => { if (e.key === 'Enter') runCompareParts(); });
  document.getElementById('btnLabConv')?.addEventListener('click', loadConvergence);
  convSolverSel?.addEventListener('change', loadConvergence);
  document.getElementById('btnLabManifest')?.addEventListener('click', loadManifest);
  manifestDetails?.addEventListener('toggle', () => {
    if (manifestDetails.open && !lastManifest) loadManifest();
  });
  btnManifestCopy?.addEventListener('click', async () => {
    if (!lastManifest) await loadManifest();
    const content = lastManifest ? JSON.stringify(lastManifest, null, 2) : '';
    if (!content) return;
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(content);
      }
      btnManifestCopy.textContent = t('lab.manifestCopied');
      setTimeout(() => { btnManifestCopy.textContent = t('lab.btnManifestCopy'); }, 1400);
    } catch {
      btnManifestCopy.textContent = t('lab.manifestCopyFail');
    }
  });

  return {
    loadInitial: loadAll,
    rerender() {
      drawSketchCanvas();
      if (lastXray && xrayBody) renderXrayResult(xrayBody, lastXray, openAsset);
      if (lastSketch && sketchBody) renderSketchResults(sketchBody, lastSketch, lastSketchMask, openAsset);
      if (lastRadar && radarBody) renderFailureRadar(radarBody, lastRadar, openAsset);
      if (lastGap && gapBody) renderKnowledgeGap(gapBody, lastGap, openAsset);
      if (lineageData) rerenderLineage();
      if (dossierData) rerenderDossier();
      if (lastConflicts && conflictsBody) renderConflicts(conflictsBody, lastConflicts);
      if (lastPartCompare && comparePartsBody) renderPartCompare(comparePartsBody, lastPartCompare, openAsset);
      if (lastConvergence && convBody) renderConvergence(convBody, lastConvergence, openAsset);
      if (lastModelsDoctor && modelsDoctorBody) renderModelsDoctor(modelsDoctorBody, lastModelsDoctor);
      if (lastManifest && manifestBody) renderManifest(manifestBody, lastManifest);
      if (lastFeatures && featuresBody) renderFeatureMatrix(featuresBody, lastFeatures);
    },
  };
}
