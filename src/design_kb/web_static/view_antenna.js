// View 6: Antenna Polar Radiation Pattern & Frequency Scaling / Parameter Impact (Loop Bench v5.0).
// Pure math helper polarToXY is safe to import in Node.js (no top-level DOM access).

import { api } from './api.js';
import { t } from './i18n.js';
import { clearEl, fmtNum, makeEl, renderEmpty, state } from './state.js';

const SVG_NS = 'http://www.w3.org/2000/svg';

// ---------------------------------------------------------------- pure math exports

/**
 * Project a polar radiation pattern point (angleDeg, gainDb) to SVG (x, y).
 * Boresight 0 deg points straight up (12 o'clock); angles advance clockwise.
 */
export function polarToXY(angleDeg, gainDb, minDb, maxDb, cx, cy, radius) {
  const a = Number(angleDeg);
  const g = Number(gainDb);
  const lo = Number(minDb);
  const hi = Number(maxDb);
  const x0 = Number(cx);
  const y0 = Number(cy);
  const radMax = Number(radius);
  if (
    !Number.isFinite(a) ||
    !Number.isFinite(g) ||
    !Number.isFinite(lo) ||
    !Number.isFinite(hi) ||
    !Number.isFinite(x0) ||
    !Number.isFinite(y0) ||
    !Number.isFinite(radMax) ||
    radMax <= 0 ||
    hi <= lo
  ) {
    return { x: x0, y: y0, r: 0, norm: 0, clamped: true };
  }
  const clamped = g < lo || g > hi;
  const gClamped = Math.max(lo, Math.min(hi, g));
  const norm = (gClamped - lo) / (hi - lo);
  const r = norm * radMax;
  const rad = ((a - 90) * Math.PI) / 180;
  const x = x0 + r * Math.cos(rad);
  const y = y0 + r * Math.sin(rad);
  return { x, y, r, norm, clamped };
}

// ---------------------------------------------------------------- SVG helpers

function svgEl(tag, attrs = {}, text = null) {
  const el = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs)) {
    el.setAttribute(k, String(v));
  }
  if (text !== null && text !== undefined) el.textContent = String(text);
  return el;
}

function cssVar(name, fallback) {
  const raw = getComputedStyle(document.documentElement).getPropertyValue(name);
  return raw ? raw.trim() || fallback : fallback;
}

function makeCiteButton(assetId, openAsset) {
  const btn = makeEl('button', 'cite-link', assetId);
  btn.type = 'button';
  btn.addEventListener('click', () => openAsset(assetId));
  return btn;
}

function buildMiniKpi(label, val, cls = '') {
  const card = makeEl('div', 'kpi-card wf-kpi');
  card.appendChild(makeEl('div', 'kpi-label', label));
  card.appendChild(makeEl('div', `kpi-val wf-kpi-val${cls ? ' ' + cls : ''}`, val));
  return card;
}

function confidenceBadgeClass(grade) {
  if (grade === 'high') return 'badge-ok';
  if (grade === 'medium') return 'badge-warn';
  if (grade === 'low') return 'badge-undec';
  return 'badge-bad';
}

function normalizeCut(cut) {
  if (!Array.isArray(cut)) return [];
  const out = [];
  for (const pair of cut) {
    if (!Array.isArray(pair) || pair.length < 2) continue;
    const ang = Number(pair[0]);
    const val = Number(pair[1]);
    if (Number.isFinite(ang) && Number.isFinite(val)) out.push([ang, val]);
  }
  out.sort((p, q) => p[0] - q[0]);
  return out;
}

function findHpbwMarkers(cut, peakDb) {
  if (cut.length < 3 || !Number.isFinite(peakDb)) return [];
  const thresh = peakDb - 3.0;
  let peakIdx = 0;
  for (let i = 1; i < cut.length; i += 1) {
    if (cut[i][1] > cut[peakIdx][1]) peakIdx = i;
  }
  const markers = [];
  const walk = (dir) => {
    for (let i = peakIdx; i + dir >= 0 && i + dir < cut.length; i += dir) {
      const [a0, v0] = cut[i];
      const [a1, v1] = cut[i + dir];
      if (v0 >= thresh && v1 < thresh) {
        const denom = v0 - v1;
        const frac = denom > 0 ? (v0 - thresh) / denom : 0;
        markers.push([a0 + frac * (a1 - a0), thresh]);
        break;
      }
    }
  };
  walk(-1);
  walk(1);
  return markers;
}

function renderPolarChart(container, pattern) {
  clearEl(container);
  const eCut = normalizeCut(pattern.e_plane_cut);
  const hCut = normalizeCut(pattern.h_plane_cut);
  if (!eCut.length && !hCut.length) {
    renderEmpty(container, t('antenna.noCuts'));
    return;
  }

  const allVals = eCut.concat(hCut).map((p) => p[1]);
  const rawPeak = pattern.peak_gain_dbi !== null && pattern.peak_gain_dbi !== undefined
    ? Number(pattern.peak_gain_dbi)
    : pattern.peak_relative_db !== null && pattern.peak_relative_db !== undefined
      ? Number(pattern.peak_relative_db)
      : Math.max(...allVals);
  const maxDb = Number.isFinite(rawPeak) ? rawPeak : Math.max(...allVals);
  const minDb = maxDb - 30.0;
  const unit = pattern.gain_unit || (pattern.is_absolute_gain ? 'dBi' : 'dB');

  const size = 400;
  const cx = size / 2;
  const cy = size / 2;
  const radius = 152;

  const colBg = cssVar('--plot', '#070A10');
  const colGrid = cssVar('--grid', '#213044');
  const colRing = cssVar('--smith-ring', '#384A63');
  const colMuted = cssVar('--muted', '#93A4BA');
  const colInk = cssVar('--ink', '#E6EDF6');
  const colE = cssVar('--accent', '#2DD4BF');
  const colH = cssVar('--copper', '#F0A868');
  const colWarn = cssVar('--partial', '#F5B942');
  const colStroke = cssVar('--dot-stroke', '#070A10');

  const svg = svgEl('svg', {
    viewBox: `0 0 ${size} ${size}`,
    class: 'polar-svg',
    role: 'img',
    'aria-label': pattern.title || 'Polar Radiation Pattern',
  });
  svg.appendChild(svgEl('rect', { x: 0, y: 0, width: size, height: size, rx: 10, fill: colBg }));

  // Concentric dB rings (0, -10, -20, -30 dB relative to peak)
  for (const rel of [0, -10, -20, -30]) {
    const r = ((rel + 30) / 30) * radius;
    if (r > 0) {
      svg.appendChild(svgEl('circle', {
        cx,
        cy,
        r: r.toFixed(2),
        fill: 'none',
        stroke: rel === 0 ? colRing : colGrid,
        'stroke-width': rel === 0 ? 1.5 : 1,
        'stroke-dasharray': rel === 0 ? '' : '3 3',
      }));
    }
    if (rel >= -20) {
      const lbl = `${rel === 0 ? '0' : rel} dB (${fmtNum(maxDb + rel, 1)})`;
      svg.appendChild(svgEl('text', {
        x: cx + 4,
        y: (cy - r + 12).toFixed(1),
        fill: colMuted,
        'font-size': 9.5,
      }, lbl));
    }
  }

  // -3 dB reference ring
  const r3 = ((27) / 30) * radius;
  svg.appendChild(svgEl('circle', {
    cx,
    cy,
    r: r3.toFixed(2),
    fill: 'none',
    stroke: colWarn,
    'stroke-width': 0.9,
    'stroke-dasharray': '4 4',
    opacity: '0.65',
  }));

  // 30 deg radial spokes & labels
  for (let ang = 0; ang < 360; ang += 30) {
    const outer = polarToXY(ang, maxDb, minDb, maxDb, cx, cy, radius);
    svg.appendChild(svgEl('line', {
      x1: cx,
      y1: cy,
      x2: outer.x.toFixed(2),
      y2: outer.y.toFixed(2),
      stroke: colGrid,
      'stroke-width': ang % 90 === 0 ? 1.2 : 0.75,
    }));
    const lblPt = polarToXY(ang, maxDb, minDb, maxDb, cx, cy, radius + 20);
    const displayAng = ang > 180 ? ang - 360 : ang;
    svg.appendChild(svgEl('text', {
      x: lblPt.x.toFixed(1),
      y: (lblPt.y + 4).toFixed(1),
      fill: ang % 90 === 0 ? colInk : colMuted,
      'font-size': ang % 90 === 0 ? 11 : 9.5,
      'font-weight': ang % 90 === 0 ? '600' : '400',
      'text-anchor': 'middle',
    }, `${displayAng}°`));
  }

  const drawCut = (cut, color, dash, name) => {
    if (!cut.length) return null;
    const pts = cut.map(([a, g]) => polarToXY(a, g, minDb, maxDb, cx, cy, radius));
    const coords = pts.map((p) => `${p.x.toFixed(2)},${p.y.toFixed(2)}`).join(' ');
    const isClosed = Math.abs(cut[cut.length - 1][0] - cut[0][0]) >= 300;
    if (isClosed) {
      svg.appendChild(svgEl('polygon', {
        points: coords,
        fill: color,
        'fill-opacity': '0.10',
        stroke: color,
        'stroke-width': 2.1,
        'stroke-dasharray': dash,
      }));
    } else {
      svg.appendChild(svgEl('polyline', {
        points: coords,
        fill: 'none',
        stroke: color,
        'stroke-width': 2.1,
        'stroke-dasharray': dash,
      }));
    }
    const hpbwPts = findHpbwMarkers(cut, maxDb);
    for (const [ha, hg] of hpbwPts) {
      const hp = polarToXY(ha, hg, minDb, maxDb, cx, cy, radius);
      svg.appendChild(svgEl('circle', {
        cx: hp.x.toFixed(2),
        cy: hp.y.toFixed(2),
        r: 4,
        fill: colWarn,
        stroke: colStroke,
        'stroke-width': 1.2,
      })).appendChild(svgEl('title', {}, `${name} -3 dB @ ${fmtNum(ha, 1)}° (${fmtNum(hg, 2)} ${unit})`));
    }
    let best = cut[0];
    for (const p of cut) {
      if (p[1] > best[1]) best = p;
    }
    return best;
  };

  const ePeak = drawCut(eCut, colE, '', 'E-plane');
  const hPeak = drawCut(hCut, colH, '6 3', 'H-plane');

  // Main-lobe peak dot
  const mainPeak = (ePeak && hPeak) ? (ePeak[1] >= hPeak[1] ? ePeak : hPeak) : (ePeak || hPeak);
  if (mainPeak) {
    const mp = polarToXY(mainPeak[0], mainPeak[1], minDb, maxDb, cx, cy, radius);
    svg.appendChild(svgEl('circle', {
      cx: mp.x.toFixed(2),
      cy: mp.y.toFixed(2),
      r: 5.5,
      fill: colE,
      stroke: colStroke,
      'stroke-width': 1.8,
    })).appendChild(svgEl('title', {}, `Peak ${fmtNum(mainPeak[1], 2)} ${unit} @ ${fmtNum(mainPeak[0], 1)}°`));
  }

  // Hover marker
  const readout = makeEl('div', 'readout polar-readout', t('antenna.hoverHint'));
  const hoverDot = svgEl('circle', { r: 4.5, fill: colInk, stroke: colStroke, 'stroke-width': 1.5, visibility: 'hidden' });
  svg.appendChild(hoverDot);

  svg.addEventListener('mousemove', (evt) => {
    const rect = svg.getBoundingClientRect();
    if (!rect.width || !rect.height) return;
    const sx = ((evt.clientX - rect.left) / rect.width) * size;
    const sy = ((evt.clientY - rect.top) / rect.height) * size;
    const dx = sx - cx;
    const dy = sy - cy;
    let ang = (Math.atan2(dy, dx) * 180) / Math.PI + 90;
    while (ang > 180) ang -= 360;
    while (ang < -180) ang += 360;
    const nearest = (cut) => {
      if (!cut.length) return null;
      let best = cut[0];
      let bestDist = Infinity;
      for (const p of cut) {
        let d = Math.abs(p[0] - ang);
        if (d > 180) d = 360 - d;
        if (d < bestDist) {
          bestDist = d;
          best = p;
        }
      }
      return best;
    };
    const ne = nearest(eCut);
    const nh = nearest(hCut);
    const ref = ne || nh;
    if (ref) {
      const hp = polarToXY(ref[0], ref[1], minDb, maxDb, cx, cy, radius);
      hoverDot.setAttribute('cx', hp.x.toFixed(1));
      hoverDot.setAttribute('cy', hp.y.toFixed(1));
      hoverDot.setAttribute('visibility', 'visible');
      const eTxt = ne ? `E: ${fmtNum(ne[1], 2)} ${unit} (${fmtNum(ne[0], 0)}°)` : 'E: -';
      const hTxt = nh ? `H: ${fmtNum(nh[1], 2)} ${unit} (${fmtNum(nh[0], 0)}°)` : 'H: -';
      readout.textContent = `θ≈${fmtNum(ang, 1)}°  |  ${eTxt}  |  ${hTxt}`;
    }
  });
  svg.addEventListener('mouseleave', () => {
    hoverDot.setAttribute('visibility', 'hidden');
    readout.textContent = t('antenna.hoverHint');
  });

  const wrap = makeEl('div', 'polar-wrap');
  wrap.appendChild(svg);
  const legend = makeEl('div', 'legend');
  const addLeg = (cls, label) => {
    const item = makeEl('span', 'legend-item');
    item.appendChild(makeEl('i', `legend-dot ${cls}`));
    item.appendChild(document.createTextNode(label));
    legend.appendChild(item);
  };
  addLeg('polar-dot-e', t('antenna.legE'));
  addLeg('polar-dot-h', t('antenna.legH'));
  addLeg('polar-dot-3db', t('antenna.leg3db'));
  wrap.appendChild(legend);
  wrap.appendChild(readout);
  container.appendChild(wrap);
}

// ---------------------------------------------------------------- main view init

export function initAntennaView({ openAsset }) {
  const perfBody = document.getElementById('perfStrip');
  const antSel = document.getElementById('antSelect');
  const btnAntRefresh = document.getElementById('btnAntRefresh');
  const antMeta = document.getElementById('antMeta');
  const antKpis = document.getElementById('antKpis');
  const antChart = document.getElementById('antChart');

  const dimTpl = document.getElementById('antDimTpl');
  const dimF0 = document.getElementById('antDimF0');
  const dimEr = document.getElementById('antDimEr');
  const dimH = document.getElementById('antDimH');
  const dimFake = document.getElementById('antDimFake');
  const btnDim = document.getElementById('btnAntDim');
  const dimBody = document.getElementById('antDimBody');

  const biasTpl = document.getElementById('antBiasTpl');
  const biasFake = document.getElementById('antBiasFake');
  const btnBias = document.getElementById('btnAntBias');
  const biasBody = document.getElementById('antBiasBody');

  const hgTpl = document.getElementById('antHgTpl');
  const hgFromSub = document.getElementById('antHgFromSub');
  const hgToSub = document.getElementById('antHgToSub');
  const hgFromBand = document.getElementById('antHgFromBand');
  const hgToBand = document.getElementById('antHgToBand');
  const hgFromSolver = document.getElementById('antHgFromSolver');
  const hgToSolver = document.getElementById('antHgToSolver');
  const hgFake = document.getElementById('antHgFake');
  const btnHg = document.getElementById('btnAntHg');
  const hgBody = document.getElementById('antHgBody');

  function renderPerf(data) {
    if (!perfBody) return;
    clearEl(perfBody);
    if (!data || data.error) {
      perfBody.appendChild(makeEl('span', 'pill', t('common.none')));
      return;
    }
    const c = data.counts || {};
    const dbMb = Number(data.db_bytes || 0) / (1024 * 1024);
    const items = [
      [t('perf.dbSize'), `${dbMb.toFixed(2)} MB`],
      [t('perf.assets'), Number(c.assets || 0).toLocaleString()],
      [t('perf.vectors'), Number(c.asset_vectors || 0).toLocaleString()],
      [t('perf.facets'), Number(c.design_facets || 0).toLocaleString()],
      [t('perf.waveforms'), `${c.waveform_signatures || 0}/${c.waveform_features || 0}`],
      [t('perf.hyperedges'), Number(c.hyperedges || 0).toLocaleString()],
      [t('perf.cache'), Number(c.inference_cache || 0).toLocaleString()],
      [t('perf.antennas'), Number(c.antenna_patterns || 0).toLocaleString()],
      [t('perf.backend'), data.vector_index || 'auto'],
    ];
    for (const [label, val] of items) {
      const chip = makeEl('div', 'perf-chip');
      chip.appendChild(makeEl('span', 'perf-lbl', label));
      chip.appendChild(makeEl('span', 'perf-val num', val));
      perfBody.appendChild(chip);
    }
  }

  function renderAntennaDetail(detail) {
    clearEl(antKpis);
    if (!detail || detail.error) {
      renderEmpty(antChart, (detail && detail.error) || t('antenna.empty'));
      return;
    }
    const unit = detail.gain_unit || (detail.is_absolute_gain ? 'dBi' : 'dB');
    const pkVal = detail.peak_gain_dbi !== null && detail.peak_gain_dbi !== undefined
      ? `${fmtNum(detail.peak_gain_dbi, 2)} ${unit}`
      : detail.peak_relative_db !== null && detail.peak_relative_db !== undefined
        ? `${fmtNum(detail.peak_relative_db, 2)} ${unit}`
        : '-';
    const hpbwVal = (detail.hpbw_e_deg !== null && detail.hpbw_e_deg !== undefined) || (detail.hpbw_h_deg !== null && detail.hpbw_h_deg !== undefined)
      ? `${fmtNum(detail.hpbw_e_deg, 1)}° / ${fmtNum(detail.hpbw_h_deg, 1)}°`
      : '-';
    antKpis.appendChild(buildMiniKpi(t('antenna.kpiPeak'), pkVal, 'accent'));
    antKpis.appendChild(buildMiniKpi(t('antenna.kpiHpbw'), hpbwVal, 'copper'));
    antKpis.appendChild(buildMiniKpi(t('antenna.kpiFtb'), detail.front_to_back_db !== null && detail.front_to_back_db !== undefined ? `${fmtNum(detail.front_to_back_db, 1)} dB` : '-', 'pass'));
    antKpis.appendChild(buildMiniKpi(t('antenna.kpiSll'), detail.sll_db !== null && detail.sll_db !== undefined ? `${fmtNum(detail.sll_db, 1)} dB` : '-'));
    antKpis.appendChild(buildMiniKpi(t('antenna.kpiXpd'), detail.xpd_db !== null && detail.xpd_db !== undefined ? `${fmtNum(detail.xpd_db, 1)} dB` : '-'));

    renderPolarChart(antChart, detail);
  }

  function renderDimensionless(data) {
    clearEl(dimBody);
    if (!data || data.error) {
      renderEmpty(dimBody, (data && data.error) || t('common.none'));
      return;
    }
    const bar = makeEl('div', 'chips wf-pills');
    bar.appendChild(makeEl('span', 'badge-warn', t('dim.solverCheckBadge')));
    const q = data.query || data.target;
    if (q) {
      const f0v = q.target_f0_ghz ?? q.f0_ghz;
      const erv = q.target_er ?? q.er;
      const lgv = q.target_lambda_g_mm ?? q.lambda_g_mm;
      bar.appendChild(makeEl('span', 'pill num', `f0=${fmtNum(f0v, 3)} GHz · εr=${fmtNum(erv, 2)} · λg=${fmtNum(lgv, 2)} mm`));
    }
    dimBody.appendChild(bar);

    const ranges = data.projected_starting_ranges || {};
    const rKeys = Object.keys(ranges).sort();
    if (rKeys.length) {
      const tbl = makeEl('table');
      const thead = makeEl('thead');
      const hr = makeEl('tr');
      [t('dim.colParam'), t('dim.colBasis'), t('dim.colMin'), t('dim.colMed'), t('dim.colMax'), t('dim.colCitations')].forEach((h) => hr.appendChild(makeEl('th', '', h)));
      thead.appendChild(hr);
      tbl.appendChild(thead);
      const tbody = makeEl('tbody');
      for (const pk of rKeys) {
        const info = ranges[pk];
        const tr = makeEl('tr');
        tr.appendChild(makeEl('td', '', pk));
        tr.appendChild(makeEl('td', 'src', info.basis || '-'));
        tr.appendChild(makeEl('td', 'num', fmtNum(info.min_mm, 3)));
        tr.appendChild(makeEl('td', 'num', fmtNum(info.median_mm, 3)));
        tr.appendChild(makeEl('td', 'num', fmtNum(info.max_mm, 3)));
        const tdC = makeEl('td');
        for (const aid of (info.asset_ids || []).slice(0, 4)) {
          tdC.appendChild(makeCiteButton(aid, openAsset));
          tdC.appendChild(document.createTextNode(' '));
        }
        tr.appendChild(tdC);
        tbody.appendChild(tr);
      }
      tbl.appendChild(tbody);
      dimBody.appendChild(tbl);
    } else {
      renderEmpty(dimBody, t('dim.empty'));
    }

    if (data.warning) {
      dimBody.appendChild(makeEl('p', 'src rule-subhead', data.warning));
    }
  }

  function renderFidelityBias(data) {
    clearEl(biasBody);
    if (!data || data.error) {
      renderEmpty(biasBody, (data && data.error) || t('common.none'));
      return;
    }
    const pairs = data.pairs || [];
    if (!pairs.length) {
      renderEmpty(biasBody, t('bias.empty'));
      return;
    }
    const tbl = makeEl('table');
    const thead = makeEl('thead');
    const hr = makeEl('tr');
    [t('bias.colPair'), t('bias.colMetric'), t('bias.colFrom'), t('bias.colTo'), t('bias.colShift'), t('bias.colConf')].forEach((h) => hr.appendChild(makeEl('th', '', h)));
    thead.appendChild(hr);
    tbl.appendChild(thead);
    const tbody = makeEl('tbody');
    for (const pair of pairs) {
      const mKeys = Object.keys(pair.metric_shifts || {});
      for (const mName of mKeys) {
        const s = pair.metric_shifts[mName];
        const tr = makeEl('tr');
        tr.appendChild(makeEl('td', '', `${pair.from_tier} → ${pair.to_tier}`));
        tr.appendChild(makeEl('td', 'src', mName));
        tr.appendChild(makeEl('td', 'num', fmtNum(s.from_median, 3)));
        tr.appendChild(makeEl('td', 'num', fmtNum(s.to_median, 3)));
        const shiftVal = Number(s.shift);
        const shiftTxt = Number.isFinite(shiftVal) ? `${shiftVal > 0 ? '+' : ''}${fmtNum(shiftVal, 3)}` : '-';
        tr.appendChild(makeEl('td', 'num', shiftTxt));
        const tdC = makeEl('td');
        tdC.appendChild(makeEl('span', confidenceBadgeClass(s.confidence || pair.confidence), s.confidence || pair.confidence || '-'));
        tr.appendChild(tdC);
        tbody.appendChild(tr);
      }
    }
    tbl.appendChild(tbody);
    biasBody.appendChild(tbl);

    const hints = [];
    for (const p of pairs) {
      for (const h of p.pre_compensation_hints || []) hints.push(h);
    }
    if (hints.length) {
      biasBody.appendChild(makeEl('h5', 'rule-subhead', t('bias.hintsTitle')));
      const ul = makeEl('ul', 'compact-list');
      for (const h of hints.slice(0, 6)) {
        ul.appendChild(makeEl('li', 'src', `${h.metric}: ${h.rationale || ''}`));
      }
      biasBody.appendChild(ul);
    }
  }

  function renderHypergraphImpact(data) {
    clearEl(hgBody);
    if (!data || data.error) {
      renderEmpty(hgBody, (data && data.error) || t('common.none'));
      return;
    }
    const ca = data.cohort_a || {};
    const cb = data.cohort_b || {};
    const info = makeEl('div', 'chips wf-pills');
    info.appendChild(makeEl('span', 'pill num', `A: ${ca.count || 0} pts (${ca.hyperedges || 0} edges)`));
    info.appendChild(makeEl('span', 'pill num', `B: ${cb.count || 0} pts (${cb.hyperedges || 0} edges)`));
    info.appendChild(makeEl('span', 'badge-warn', t('dim.solverCheckBadge')));
    hgBody.appendChild(info);

    const md = data.metric_deltas || {};
    const mKeys = Object.keys(md);
    if (mKeys.length) {
      const tbl = makeEl('table');
      const thead = makeEl('thead');
      const hr = makeEl('tr');
      [t('hg.colMetric'), t('hg.colFrom'), t('hg.colTo'), t('hg.colDelta')].forEach((h) => hr.appendChild(makeEl('th', '', h)));
      thead.appendChild(hr);
      tbl.appendChild(thead);
      const tbody = makeEl('tbody');
      for (const m of mKeys) {
        const d = md[m];
        const tr = makeEl('tr');
        tr.appendChild(makeEl('td', '', m));
        tr.appendChild(makeEl('td', 'num', fmtNum(d.from, 3)));
        tr.appendChild(makeEl('td', 'num', fmtNum(d.to, 3)));
        const dv = Number(d.delta);
        const dt = Number.isFinite(dv) ? `${dv > 0 ? '+' : ''}${fmtNum(dv, 3)}` : '-';
        tr.appendChild(makeEl('td', 'num', dt));
        tbody.appendChild(tr);
      }
      tbl.appendChild(tbody);
      hgBody.appendChild(tbl);
    }

    const clusters = data.failure_cluster_deltas || [];
    if (clusters.length) {
      hgBody.appendChild(makeEl('h5', 'rule-subhead', t('hg.clustersTitle')));
      const row = makeEl('div', 'chips');
      for (const cl of clusters) {
        const cls = cl.direction === 'increasing' ? 'badge-bad' : (cl.direction === 'decreasing' ? 'badge-ok' : 'pill');
        row.appendChild(makeEl('span', cls, `${cl.cluster}: ${cl.count_a} → ${cl.count_b} (${cl.delta >= 0 ? '+' : ''}${cl.delta})`));
      }
      hgBody.appendChild(row);
    }

    const newRules = data.newly_triggered_rules || [];
    if (newRules.length) {
      hgBody.appendChild(makeEl('h5', 'rule-subhead', t('hg.newRulesTitle')));
      const row = makeEl('div', 'chips');
      for (const rid of newRules) row.appendChild(makeCiteButton(rid, openAsset));
      hgBody.appendChild(row);
    }

    const allCites = (data.citations && data.citations.all) || [];
    if (allCites.length) {
      hgBody.appendChild(makeEl('h5', 'rule-subhead', t('hg.citationsTitle')));
      const row = makeEl('div', 'chips');
      for (const aid of allCites.slice(0, 12)) row.appendChild(makeCiteButton(aid, openAsset));
      hgBody.appendChild(row);
    }
  }

  async function loadPerfStats() {
    const { ok, data } = await api.perfStats();
    if (!ok || !data) return;
    state.lastPerfStats = data;
    renderPerf(data);
  }

  async function loadAntennaList() {
    if (antMeta) antMeta.textContent = t('common.loading');
    const { ok, status, data } = await api.antennaPatterns();
    if (!ok || !data || data.error) {
      if (antMeta) antMeta.textContent = t('common.error', { msg: (data && data.error) || `HTTP ${status}` });
      return;
    }
    const patterns = data.patterns || [];
    state.lastAntennaList = patterns;
    clearEl(antSel);
    if (!patterns.length) {
      const opt = makeEl('option', '', t('antenna.empty'));
      opt.value = '';
      antSel.appendChild(opt);
      if (antMeta) antMeta.textContent = t('antenna.empty');
      clearEl(antKpis);
      renderEmpty(antChart, t('antenna.empty'));
      return;
    }
    for (const p of patterns) {
      const opt = makeEl('option', '', `${p.title || p.asset_id} (${p.asset_id})`);
      opt.value = p.asset_id;
      antSel.appendChild(opt);
    }
    if (antMeta) antMeta.textContent = `${patterns.length} pattern(s)`;
    await loadAntennaDetail(patterns[0].asset_id);
  }

  async function loadAntennaDetail(assetId) {
    if (!assetId) return;
    const { ok, status, data } = await api.antennaPatterns(assetId);
    if (!ok || !data || data.error) {
      if (antMeta) antMeta.textContent = t('common.error', { msg: (data && data.error) || `HTTP ${status}` });
      clearEl(antKpis);
      renderEmpty(antChart, (data && data.error) || t('antenna.empty'));
      return;
    }
    state.lastAntennaDetail = data;
    renderAntennaDetail(data);
  }

  async function runDimensionless() {
    const f0 = String(dimF0.value || '').trim();
    const er = String(dimEr.value || '').trim();
    if (!f0 || !er) {
      renderEmpty(dimBody, t('dim.needInputs'));
      return;
    }
    const params = { f0_ghz: f0, er };
    if (dimTpl.value) params.template = dimTpl.value;
    if (String(dimH.value || '').trim()) params.h_mm = String(dimH.value).trim();
    if (dimFake && dimFake.checked) params.allow_fake = '1';
    const { ok, status, data } = await api.dimensionless(params);
    if (!ok || !data || data.error) {
      renderEmpty(dimBody, (data && data.error) || `HTTP ${status}`);
      return;
    }
    state.lastDimensionless = data;
    renderDimensionless(data);
  }

  async function runFidelityBias() {
    const tpl = String(biasTpl.value || '').trim();
    if (!tpl) {
      renderEmpty(biasBody, t('common.selectTemplate'));
      return;
    }
    const params = { template: tpl };
    if (biasFake && biasFake.checked) params.allow_fake = '1';
    const { ok, status, data } = await api.fidelityBias(params);
    if (!ok || !data || data.error) {
      renderEmpty(biasBody, (data && data.error) || `HTTP ${status}`);
      return;
    }
    state.lastFidelityBias = data;
    renderFidelityBias(data);
  }

  async function runHypergraphImpact() {
    const tpl = String(hgTpl.value || '').trim();
    if (!tpl) {
      renderEmpty(hgBody, t('common.selectTemplate'));
      return;
    }
    const params = { template: tpl };
    if (hgFromSub.value.trim()) params.from_substrate = hgFromSub.value.trim();
    if (hgToSub.value.trim()) params.to_substrate = hgToSub.value.trim();
    if (hgFromBand.value.trim()) params.from_band = hgFromBand.value.trim();
    if (hgToBand.value.trim()) params.to_band = hgToBand.value.trim();
    if (hgFromSolver.value.trim()) params.from_solver = hgFromSolver.value.trim();
    if (hgToSolver.value.trim()) params.to_solver = hgToSolver.value.trim();
    if (hgFake && hgFake.checked) params.allow_fake = '1';
    const { ok, status, data } = await api.hypergraphImpact(params);
    if (!ok || !data || data.error) {
      renderEmpty(hgBody, (data && data.error) || `HTTP ${status}`);
      return;
    }
    state.lastHypergraphImpact = data;
    renderHypergraphImpact(data);
  }

  if (btnAntRefresh) btnAntRefresh.addEventListener('click', loadAntennaList);
  if (antSel) antSel.addEventListener('change', () => loadAntennaDetail(antSel.value));
  if (btnDim) btnDim.addEventListener('click', runDimensionless);
  if (btnBias) btnBias.addEventListener('click', runFidelityBias);
  if (btnHg) btnHg.addEventListener('click', runHypergraphImpact);

  return {
    loadInitial: () => {
      loadPerfStats();
      loadAntennaList();
    },
    loadPerfStats,
    rerender: () => {
      if (state.lastPerfStats) renderPerf(state.lastPerfStats);
      if (state.lastAntennaDetail) renderAntennaDetail(state.lastAntennaDetail);
      if (state.lastDimensionless) renderDimensionless(state.lastDimensionless);
      if (state.lastFidelityBias) renderFidelityBias(state.lastFidelityBias);
      if (state.lastHypergraphImpact) renderHypergraphImpact(state.lastHypergraphImpact);
    },
  };
}
