// View 3: S-Parameters & Smith Chart, Waveform Mask Search, Pareto Front.

import { api } from './api.js';
import { t } from './i18n.js';
import { clearEl, fmtNum, makeEl, renderEmpty, state } from './state.js';
import { renderParetoChart, renderSParamChart, renderSmithChart } from './viz.js';

export function initChartsView({ openAsset }) {
  function setChartSubtab(target) {
    state.activeChartSub = target;
    document.querySelectorAll('[data-charttab]').forEach((b) => {
      b.classList.toggle('active', b.getAttribute('data-charttab') === target);
    });
    document.querySelectorAll('#pane-charts .sub-pane').forEach((p) => {
      p.classList.toggle('active', p.id === `subpane-${target}`);
    });
  }

  document.querySelectorAll('[data-charttab]').forEach((btn) => {
    btn.addEventListener('click', () => setChartSubtab(btn.getAttribute('data-charttab')));
  });

  // ---- Curves & Smith
  const cMeta = document.getElementById('cMeta');
  const cList = document.getElementById('cList');
  const cBody = document.getElementById('cBody');
  const cBandLow = document.getElementById('cBandLow');
  const cBandHigh = document.getElementById('cBandHigh');
  const btnDraw = document.getElementById('btnDrawCurves');

  function drawCurves(curves, band, notes) {
    clearEl(cBody);
    if (notes.length) {
      cBody.appendChild(makeEl('div', 'src', notes.join(' | ')));
    }
    if (!curves.length) {
      renderEmpty(cBody, t('common.none'));
      return;
    }
    const grid = makeEl('div', 'chart-grid');
    const spCard = makeEl('div', 'rf-card');
    spCard.appendChild(makeEl('h4', '', t('curves.sparamTitle')));
    renderSParamChart(spCard, curves, band, { hoverHint: t('curves.hoverHint') });
    grid.appendChild(spCard);

    const smCard = makeEl('div', 'rf-card');
    smCard.appendChild(makeEl('h4', '', t('curves.smithTitle')));
    renderSmithChart(smCard, curves, { hoverHint: t('curves.hoverHint'), emptyText: t('curves.noSmith') });
    grid.appendChild(smCard);

    cBody.appendChild(grid);
  }

  async function plotCurveIds(ids) {
    const clean = ids.slice(0, 8);
    if (!clean.length) {
      cMeta.textContent = t('curves.needOne');
      return;
    }
    cMeta.textContent = t('common.loading');
    const responses = await Promise.all(clean.map((id) => api.curve(id)));
    const curves = [];
    const notes = [];
    for (const { ok, data } of responses) {
      const name = (data && (data.title || data.asset_id)) || '?';
      if (!ok || (data && data.error)) {
        notes.push(`${name}: ${(data && data.error) || 'failed'}`);
        continue;
      }
      if (!Array.isArray(data.freq_hz) || !data.freq_hz.length) {
        notes.push(`${name}: ${data.note || 'no points'}`);
        continue;
      }
      curves.push(data);
      if (data.note) notes.push(`${name}: ${data.note}`);
    }
    const lo = parseFloat(cBandLow.value);
    const hi = parseFloat(cBandHigh.value);
    const band = Number.isFinite(lo) && Number.isFinite(hi) ? [lo, hi] : (curves.find((c) => c.band_ghz)?.band_ghz || null);
    state.lastCurvesData = { curves, band, notes };
    cMeta.textContent = `${curves.length} curve(s) plotted`;
    drawCurves(curves, band, notes);
  }

  async function listCurves() {
    cMeta.textContent = t('common.loading');
    const { data } = await api.search({ kind: 's_param', mode: 'word', limit: '50' });
    if (data.error) {
      cMeta.textContent = t('common.error', { msg: data.error });
      return;
    }
    clearEl(cList);
    const hits = data.hits || [];
    btnDraw.classList.toggle('hidden', hits.length === 0);
    cMeta.textContent = `${(data.total || 0).toLocaleString()} curves · showing ${hits.length}`;
    for (const h of hits) {
      const el = makeEl('div', 'hit');
      const head = makeEl('div', 'hit-head');
      const left = makeEl('div', 'hit-left');
      const chk = makeEl('input', 'chk-inline curve-chk');
      chk.type = 'checkbox';
      chk.value = h.asset_id;
      chk.addEventListener('click', (e) => e.stopPropagation());
      left.appendChild(chk);
      left.appendChild(makeEl('span', 'kind', h.kind));
      left.appendChild(makeEl('span', 'title', h.title));
      head.appendChild(left);
      const f = h.fields || {};
      const info = [f.format, f.n_ports ? `${f.n_ports}P` : '', f.n_points ? `${f.n_points} pts` : ''].filter(Boolean).join(' · ');
      head.appendChild(makeEl('span', 'scores', info));
      el.appendChild(head);
      const src = (h.files || []).map((x) => `${x.root}:${x.path}`).join(' | ');
      el.appendChild(makeEl('div', 'src', `${src}  id=${h.asset_id}`));
      el.addEventListener('click', () => openAsset(h.asset_id));
      cList.appendChild(el);
    }
  }

  document.getElementById('btnCurveList').addEventListener('click', listCurves);
  btnDraw.addEventListener('click', () => {
    const ids = Array.from(document.querySelectorAll('.curve-chk:checked')).map((c) => c.value);
    plotCurveIds(ids);
  });

  // ---- Waveform Mask Search
  const wFmin = document.getElementById('wFmin');
  const wFmax = document.getElementById('wFmax');
  const wS11 = document.getElementById('wS11');
  const wS21 = document.getElementById('wS21');
  const wPorts = document.getElementById('wPorts');
  const wMeta = document.getElementById('wMeta');
  const wBody = document.getElementById('wBody');

  async function doWaveSearch() {
    const p = { f_min: wFmin.value.trim(), f_max: wFmax.value.trim() };
    if (wS11.value.trim()) p.s11_max = wS11.value.trim();
    if (wS21.value.trim()) p.s21_min = wS21.value.trim();
    if (wPorts.value.trim()) p.ports = wPorts.value.trim();
    wMeta.textContent = t('common.loading');
    const { data } = await api.waveSearch(p);
    if (data.error) {
      wMeta.textContent = t('common.error', { msg: data.error });
      return;
    }
    const rows = data.results || [];
    wMeta.textContent = `${rows.length} waveform match(es)`;
    clearEl(wBody);
    if (!rows.length) {
      renderEmpty(wBody, t('wave.empty'));
      return;
    }
    for (const r of rows) {
      const el = makeEl('div', 'hit');
      const head = makeEl('div', 'hit-head');
      const left = makeEl('div', 'hit-left');
      left.appendChild(makeEl('span', r.satisfied ? 'badge-ok' : 'badge-bad', r.satisfied ? t('wave.pass') : t('wave.fail')));
      left.appendChild(makeEl('span', 'kind', `${r.n_ports}P`));
      left.appendChild(makeEl('span', 'title', r.asset_id));
      head.appendChild(left);
      head.appendChild(makeEl('span', 'scores', `${fmtNum(r.f_min_ghz, 2)}–${fmtNum(r.f_max_ghz, 2)} GHz · viol=${fmtNum(r.violation_db, 2)} dB · margin=${fmtNum(r.margin_db, 2)} dB`));
      el.appendChild(head);
      const bar = makeEl('div', 'bar');
      const btnPlot = makeEl('button', 'btn-sec', t('wave.plotBtn'));
      btnPlot.type = 'button';
      btnPlot.addEventListener('click', (e) => {
        e.stopPropagation();
        setChartSubtab('curves');
        plotCurveIds([r.asset_id]);
      });
      bar.appendChild(btnPlot);
      el.appendChild(bar);
      el.addEventListener('click', () => openAsset(r.asset_id));
      wBody.appendChild(el);
    }
  }

  document.getElementById('btnWaveSearch').addEventListener('click', doWaveSearch);

  // ---- Pareto Front
  const paTpl = document.getElementById('paTpl');
  const paM1 = document.getElementById('paM1');
  const paM2 = document.getElementById('paM2');
  const paM3 = document.getElementById('paM3');
  const paD1 = document.getElementById('paD1');
  const paD2 = document.getElementById('paD2');
  const paD3 = document.getElementById('paD3');
  const paFake = document.getElementById('paFake');
  const paMeta = document.getElementById('paMeta');
  const paBody = document.getElementById('paBody');

  function clearPaMetrics() {
    for (const sel of [paM1, paM2, paM3]) {
      clearEl(sel);
      const placeholder = makeEl('option', '', sel === paM3 ? '-' : '...');
      placeholder.value = '';
      sel.appendChild(placeholder);
    }
  }

  function drawPareto(data) {
    clearEl(paBody);
    const card = makeEl('div', 'rf-card');
    const total = (data.plot_points || []).length;
    const sampledNote = total > 1200 ? t('pareto.sampled', { shown: 1200, total }) : `${total} points`;
    renderParetoChart(card, data, openAsset, {
      frontLegend: t('pareto.frontLegend'),
      domLegend: t('pareto.domLegend'),
      sampledNote,
      emptyText: t('common.none'),
    });
    const sum = data.summary || {};
    if (sum.per_objective && Object.keys(sum.per_objective).length) {
      const notes = Object.entries(sum.per_objective).map(
        ([k, st]) => `${k} [${st.direction}]: ${fmtNum(st.min, 3)} … ${fmtNum(st.max, 3)}`,
      );
      card.appendChild(makeEl('div', 'src', notes.join('  |  ')));
    }
    paBody.appendChild(card);
  }

  async function loadPaMetrics() {
    const tpl = paTpl.value.trim();
    if (!tpl) {
      clearPaMetrics();
      return;
    }
    const allowFake = Boolean(paFake && paFake.checked);
    const { ok, data } = await api.paretoMetrics(tpl, allowFake);
    if (!ok || !data || data.error) {
      clearPaMetrics();
      paMeta.textContent = t('common.error', { msg: (data && data.error) || 'failed to load metrics' });
      return;
    }
    const metrics = data.metrics || [];
    for (const sel of [paM1, paM2, paM3]) {
      clearEl(sel);
      sel.appendChild(makeEl('option', '', sel === paM3 ? '-' : '...'));
      sel.firstChild.value = '';
      for (const m of metrics) {
        const opt = makeEl('option', '', `${m.metric} (${m.n_points})`);
        opt.value = m.metric;
        sel.appendChild(opt);
      }
    }
    if (metrics.length >= 1) paM1.value = metrics[0].metric;
    if (metrics.length >= 2) paM2.value = metrics[1].metric;
    if (metrics.length >= 3) paM3.value = metrics[2].metric;
  }

  async function doPareto() {
    const tpl = paTpl.value.trim();
    if (!tpl || !paM1.value || !paM2.value || paM1.value === paM2.value) {
      paMeta.textContent = t('pareto.needTwo');
      return;
    }
    const qs = new URLSearchParams({ template: tpl });
    if (paFake && paFake.checked) qs.append('allow_fake', '1');
    qs.append('objective', `${paM1.value}:${paD1.value}`);
    qs.append('objective', `${paM2.value}:${paD2.value}`);
    if (paM3.value && paM3.value !== paM1.value && paM3.value !== paM2.value) {
      qs.append('objective', `${paM3.value}:${paD3.value}`);
    }
    paMeta.textContent = t('common.loading');
    const { data } = await api.pareto(qs);
    if (data.error) {
      paMeta.textContent = t('common.error', { msg: data.error });
      return;
    }
    state.lastParetoData = data;
    paMeta.textContent = `${tpl} · ${(data.front || []).length} front / ${data.n_points} total`;
    drawPareto(data);
  }

  paTpl.addEventListener('change', loadPaMetrics);
  if (paFake) paFake.addEventListener('change', loadPaMetrics);
  document.getElementById('btnPareto').addEventListener('click', doPareto);

  return {
    loadPaMetrics,
    redrawChartsForTheme: () => {
      if (state.lastCurvesData) drawCurves(state.lastCurvesData.curves, state.lastCurvesData.band, state.lastCurvesData.notes);
      if (state.lastParetoData) drawPareto(state.lastParetoData);
    },
  };
}
