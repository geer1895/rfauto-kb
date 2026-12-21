// View 3: S-Parameters & Smith Chart, Waveform Mask Search, Pareto Front.

import { api } from './api.js';
import { t } from './i18n.js';
import { clearEl, fmtNum, makeEl, renderEmpty, state } from './state.js';
import {
  renderDeltaCurveChart,
  renderGroupDelayChart,
  renderParetoChart,
  renderSParamChart,
  renderSmithChart,
  renderTdrPeaksChart,
} from './viz.js';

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
  const btnCompare = document.getElementById('btnCompareCurves');
  const chkShowQ = document.getElementById('chkSmithQ');
  const chkShowY = document.getElementById('chkSmithY');
  const cCompare = document.getElementById('cCompare');
  const cHygiene = document.getElementById('cHygiene');
  const cWf = document.getElementById('cWf');

  function makeMiniKpi(label, val, cls = '') {
    const k = makeEl('div', 'kpi-card wf-kpi');
    k.appendChild(makeEl('div', 'kpi-label', label));
    k.appendChild(makeEl('div', 'kpi-val wf-kpi-val' + (cls ? ' ' + cls : ''), val));
    return k;
  }

  function renderWaveformFeatures(wf, plottedCurves) {
    clearEl(cWf);
    if (!wf && (!plottedCurves || !plottedCurves.length)) return;
    const card = makeEl('div', 'rf-card');
    const head = makeEl('div', 'hit-head wf-head');
    head.appendChild(makeEl('h4', '', t('curves.wfTitle')));
    head.appendChild(makeEl('span', 'badge-warn', t('curves.wfDerivedBadge')));
    card.appendChild(head);

    if (plottedCurves && plottedCurves.length > 1) {
      const pills = makeEl('div', 'chips wf-pills');
      for (const c of plottedCurves) {
        const b = makeEl('button', 'chip' + (state.lastWfAssetId === c.asset_id ? ' active' : ''), c.title || c.asset_id);
        b.type = 'button';
        b.addEventListener('click', () => {
          loadWaveformFeatures(c.asset_id, plottedCurves);
          loadSParamHygiene(c.asset_id);
        });
        pills.appendChild(b);
      }
      card.appendChild(pills);
    }

    if (!wf || wf.error) {
      card.appendChild(makeEl('div', 'src', (wf && wf.error) || t('common.none')));
      cWf.appendChild(card);
      return;
    }

    const kpis = makeEl('div', 'kpi-strip wf-kpi-strip');
    const v = (val, unit = '', d = 2) => (val !== null && val !== undefined && Number.isFinite(Number(val)) ? `${fmtNum(val, d)}${unit}` : '-');
    kpis.appendChild(makeMiniKpi('f_res', v(wf.f_res_ghz, ' GHz', 3), 'accent'));
    kpis.appendChild(makeMiniKpi('BW -10 dB', v(wf.bw_10db_ghz, ' GHz', 3)));
    kpis.appendChild(makeMiniKpi('FBW%', v(wf.fbw_10db_pct, '%', 1)));
    kpis.appendChild(makeMiniKpi('Q_L', v(wf.q_loaded, '', 1)));
    kpis.appendChild(makeMiniKpi('GD mean', v(wf.gd_mean_ns, ' ns', 3)));
    kpis.appendChild(makeMiniKpi('GD ripple', v(wf.gd_ripple_ns, ' ns', 3)));
    const imbStr = (wf.amp_imbalance_db !== null && wf.amp_imbalance_db !== undefined) || (wf.phase_imbalance_deg !== null && wf.phase_imbalance_deg !== undefined)
      ? `${v(wf.amp_imbalance_db, 'dB', 2)} / ${v(wf.phase_imbalance_deg, '°', 1)}`
      : '-';
    kpis.appendChild(makeMiniKpi('Amp/Ph imb', imbStr));
    kpis.appendChild(makeMiniKpi('Isolation', v(wf.isolation_min_db, ' dB', 1)));
    kpis.appendChild(makeMiniKpi('TDR res', v(wf.tdr_res_ps, ' ps', 1), 'copper'));
    card.appendChild(kpis);

    const grid = makeEl('div', 'grid-2');
    const gdBox = makeEl('div', 'wf-chart-box');
    gdBox.appendChild(makeEl('div', 'kpi-label', t('curves.wfGdTitle')));
    renderGroupDelayChart(gdBox, wf.gd_freqs_ghz || [], wf.gd_ns || [], { emptyText: t('curves.wfNoGd') });
    grid.appendChild(gdBox);

    const tdrBox = makeEl('div', 'wf-chart-box');
    tdrBox.appendChild(makeEl('div', 'kpi-label', t('curves.wfTdrTitle')));
    renderTdrPeaksChart(tdrBox, wf.tdr_peaks || [], { emptyText: t('curves.wfNoTdr') });
    grid.appendChild(tdrBox);
    card.appendChild(grid);

    if (Array.isArray(wf.warnings) && wf.warnings.length) {
      card.appendChild(makeEl('div', 'src', `Warnings: ${wf.warnings.join(', ')}`));
    }
    cWf.appendChild(card);
  }

  async function loadWaveformFeatures(assetId, plottedCurves) {
    state.lastWfAssetId = assetId;
    const lo = parseFloat(cBandLow.value);
    const hi = parseFloat(cBandHigh.value);
    const bandStr = Number.isFinite(lo) && Number.isFinite(hi) ? `${lo},${hi}` : '';
    const { ok, data } = await api.waveformFeatures(assetId, bandStr);
    if (!ok || !data) {
      renderWaveformFeatures({ error: (data && data.error) || 'failed' }, plottedCurves);
      return;
    }
    state.lastWfFeatures = data;
    renderWaveformFeatures(data, plottedCurves);
  }

  function renderSParamHygiene(data) {
    if (!cHygiene) return;
    clearEl(cHygiene);
    if (!data) return;
    const card = makeEl('div', 'rf-card hygiene-strip');
    const head = makeEl('div', 'hygiene-head');
    head.appendChild(makeEl('h4', '', t('curves.hygieneTitle')));
    head.appendChild(makeEl('span', 'badge-warn', t('curves.hygieneBadge')));
    if (data.source) head.appendChild(makeEl('span', 'pill', data.source));
    if (data.svd_backend) head.appendChild(makeEl('span', 'pill mono', data.svd_backend));
    card.appendChild(head);

    if (data.error) {
      card.appendChild(makeEl('div', 'src', t('common.error', { msg: data.error })));
      cHygiene.appendChild(card);
      return;
    }

    const kpis = makeEl('div', 'kpi-strip wf-kpi-strip');
    const svVal = data.max_singular_value !== null && data.max_singular_value !== undefined
      ? fmtNum(data.max_singular_value, 4)
      : t('curves.hygieneNa');
    kpis.appendChild(makeMiniKpi(t('curves.hygieneNorm'), svVal, data.exceeds_unitary_bound ? 'fail' : 'accent'));

    const recipVal = data.max_reciprocity_dev_db !== null && data.max_reciprocity_dev_db !== undefined
      ? `${fmtNum(data.max_reciprocity_dev_db, 1)} dB`
      : t('curves.hygieneNa');
    kpis.appendChild(makeMiniKpi(t('curves.hygieneRecip'), recipVal, data.asymmetric_matrix ? 'fail' : ''));

    const monoVal = data.freq_monotonic_strict === true
      ? t('curves.hygieneOk')
      : (data.freq_monotonic_strict === false ? t('curves.hygieneWarn') : t('curves.hygieneNa'));
    kpis.appendChild(makeMiniKpi(t('curves.hygieneMono'), monoVal, data.freq_monotonic_strict === false ? 'fail' : ''));

    const unitVal = data.unit_mismatch_hint ? String(data.unit_mismatch_hint) : t('curves.hygieneOk');
    kpis.appendChild(makeMiniKpi(t('curves.hygieneUnit'), unitVal, data.unit_mismatch_hint ? 'fail' : ''));

    // Holy Trinity Causality KPIs (alongside Passivity & Reciprocity)
    if (data.causality && typeof data.causality === 'object') {
      const caus = data.causality;
      if (caus.checked) {
        const preVal = caus.precursor_energy_ratio !== null && caus.precursor_energy_ratio !== undefined
          ? fmtNum(caus.precursor_energy_ratio, 6)
          : t('curves.hygieneNa');
        kpis.appendChild(makeMiniKpi(t('curves.hygienePrecursor'), preVal, caus.non_causal_flag ? 'fail' : 'accent'));

        const kkVal = caus.kk_residual !== null && caus.kk_residual !== undefined
          ? fmtNum(caus.kk_residual, 4)
          : t('curves.hygieneNa');
        kpis.appendChild(makeMiniKpi(t('curves.hygieneKkResidual'), kkVal, ''));

        const flagTxt = caus.non_causal_flag ? t('curves.hygieneCausalWarn') : t('curves.hygieneCausalOk');
        kpis.appendChild(makeMiniKpi(t('curves.hygieneCausalFlag'), flagTxt, caus.non_causal_flag ? 'fail' : 'accent'));
      } else {
        const reason = caus.skip_reason || t('curves.hygieneNa');
        kpis.appendChild(makeMiniKpi(
          t('curves.hygieneCausalFlag'),
          t('curves.hygieneCausalSkipped', { reason }),
          '',
        ));
      }
    }
    card.appendChild(kpis);

    // 4-Port Mixed-Mode strip with 12_34 / 13_24 port-map toggle
    if (data.mixed_mode && data.mixed_mode.available) {
      const mm = data.mixed_mode;
      const activeMap = mm.diff_port_map || state.lastHygienePortMap || '12_34';
      const mmHead = makeEl('div', 'hygiene-subhead');
      mmHead.appendChild(makeEl('h5', '', t('curves.hygieneMmTitle')));
      mmHead.appendChild(makeEl('span', 'pill mono', `${t('curves.hygieneMmPortMap')}: ${activeMap}`));

      const seg = makeEl('div', 'seg-group hygiene-mm-toggle');
      seg.setAttribute('role', 'group');
      seg.setAttribute('aria-label', t('curves.hygieneMmPortMap'));
      for (const mapVal of ['12_34', '13_24']) {
        const btn = makeEl('button', 'seg-btn' + (activeMap === mapVal ? ' active' : ''), mapVal);
        btn.type = 'button';
        btn.addEventListener('click', () => {
          const aid = data.asset_id || state.lastHygieneAssetId;
          if (!aid) return;
          loadSParamHygiene(aid, mapVal);
        });
        seg.appendChild(btn);
      }
      mmHead.appendChild(seg);
      card.appendChild(mmHead);

      const fmtDb = (val) => (val !== null && val !== undefined && Number.isFinite(Number(val))
        ? `${fmtNum(val, 2)} dB`
        : t('curves.hygieneNa'));
      const mmKpis = makeEl('div', 'kpi-strip wf-kpi-strip');
      mmKpis.appendChild(makeMiniKpi(t('curves.hygieneMmSdd11'), fmtDb(mm.sdd11_min_db), 'accent'));
      mmKpis.appendChild(makeMiniKpi(t('curves.hygieneMmSdd21'), fmtDb(mm.sdd21_max_db)));
      mmKpis.appendChild(makeMiniKpi(t('curves.hygieneMmSdc21'), fmtDb(mm.sdc21_max_db)));
      mmKpis.appendChild(makeMiniKpi(t('curves.hygieneMmCmrr'), fmtDb(mm.cmrr_min_db), 'copper'));
      card.appendChild(mmKpis);
    }

    const flags = Array.isArray(data.flags) ? data.flags : [];
    if (flags.length) {
      const fRow = makeEl('div', 'chips');
      for (const fl of flags) {
        fRow.appendChild(makeEl('span', 'pill hygiene-flag', String(fl)));
      }
      card.appendChild(fRow);
    }
    cHygiene.appendChild(card);
  }

  async function loadSParamHygiene(assetId, portMap) {
    if (!cHygiene || !assetId) return;
    const effMap = portMap || state.lastHygienePortMap || '12_34';
    state.lastHygieneAssetId = assetId;
    state.lastHygienePortMap = effMap;
    const { ok, data } = await api.sparamHygiene(assetId, effMap);
    if (!ok || !data) {
      state.lastHygieneData = { error: (data && data.error) || 'failed' };
    } else {
      state.lastHygieneData = data;
    }
    renderSParamHygiene(state.lastHygieneData);
  }

  function renderCompareResult(data) {
    clearEl(cCompare);
    if (!data) return;
    const card = makeEl('div', 'rf-card');
    const head = makeEl('div', 'hit-head wf-head');
    head.appendChild(makeEl('h4', '', t('curves.compareTitle')));
    head.appendChild(makeEl('span', 'badge-warn', t('curves.wfDerivedBadge')));
    card.appendChild(head);
    if (data.error) {
      card.appendChild(makeEl('div', 'src', t('common.error', { msg: data.error })));
      cCompare.appendChild(card);
      return;
    }
    const labelA = (data.a && (data.a.title || data.a.asset_id)) || 'A';
    const labelB = (data.b && (data.b.title || data.b.asset_id)) || 'B';
    card.appendChild(makeEl('div', 'src', `A: ${labelA}  vs  B: ${labelB}  (overlap ${fmtNum((data.overlap_band_ghz || [])[0], 3)}–${fmtNum((data.overlap_band_ghz || [])[1], 3)} GHz · RMSE=${fmtNum(data.s11_db_rmse, 2)} dB · corr=${fmtNum(data.s11_db_corr, 3)})`));

    const d = data.delta || {};
    const kpis = makeEl('div', 'kpi-strip wf-kpi-strip');
    const sv = (val, unit = '', dec = 2) => (val !== null && val !== undefined && Number.isFinite(Number(val)) ? `${Number(val) >= 0 ? '+' : ''}${fmtNum(val, dec)}${unit}` : '-');
    kpis.appendChild(makeMiniKpi('Δf_res', sv(d.delta_f_res_ghz, ' GHz', 3), 'accent'));
    kpis.appendChild(makeMiniKpi('ΔS11_min', sv(d.delta_s11_min_db, ' dB', 2), Math.abs(Number(d.delta_s11_min_db) || 0) >= 2 ? 'fail' : ''));
    kpis.appendChild(makeMiniKpi('ΔS21_med', sv(d.delta_s21_median_db, ' dB', 2)));
    kpis.appendChild(makeMiniKpi('TDR shift', sv(d.tdr_peak_shift_ps, ' ps', 1), 'copper'));
    card.appendChild(kpis);

    const trace = data.delta_trace;
    if (trace && Array.isArray(trace.freq_ghz) && Array.isArray(trace.delta_s11_db)) {
      renderDeltaCurveChart(card, trace.freq_ghz, trace.delta_s11_db, { emptyText: t('common.none') });
    }

    const syms = d.symptoms || [];
    if (syms.length) {
      const symBar = makeEl('div', 'chips');
      for (const s of syms) {
        symBar.appendChild(makeEl('span', 'badge-bad', s));
      }
      card.appendChild(symBar);
    }

    const rules = data.suggested_rules || [];
    if (rules.length) {
      card.appendChild(makeEl('div', 'kpi-label rule-subhead', t('curves.suggestedRules')));
      for (const r of rules) {
        const row = makeEl('div', 'hit');
        const rh = makeEl('div', 'hit-head');
        rh.appendChild(makeEl('span', 'title', r.title || r.asset_id));
        rh.appendChild(makeEl('span', 'scores', (r.matched_symptoms || []).join(', ')));
        row.appendChild(rh);
        row.addEventListener('click', () => openAsset(r.asset_id));
        card.appendChild(row);
      }
    }
    cCompare.appendChild(card);
  }

  async function doCompareCurves() {
    const ids = Array.from(document.querySelectorAll('.curve-chk:checked')).map((c) => c.value);
    if (ids.length < 2) {
      cMeta.textContent = t('curves.compareNeedTwo');
      return;
    }
    const lo = parseFloat(cBandLow.value);
    const hi = parseFloat(cBandHigh.value);
    const bandStr = Number.isFinite(lo) && Number.isFinite(hi) ? `${lo},${hi}` : '';
    cMeta.textContent = t('common.loading');
    const { ok, data } = await api.compareCurves(ids[0], ids[1], bandStr);
    if (!ok || !data) {
      renderCompareResult({ error: (data && data.error) || 'compare failed' });
      cMeta.textContent = t('common.error', { msg: (data && data.error) || 'compare failed' });
      return;
    }
    state.lastCompareCurvesData = data;
    cMeta.textContent = `Compare A vs B: RMSE=${fmtNum(data.s11_db_rmse, 2)} dB · ${((data.delta && data.delta.symptoms) || []).length} symptom(s)`;
    renderCompareResult(data);
  }

  function updateCompareBtnVisibility() {
    if (!btnCompare) return;
    const checked = document.querySelectorAll('.curve-chk:checked').length;
    btnCompare.classList.toggle('hidden', checked < 2);
  }

  function drawCurves(curves, band, notes) {
    clearEl(cBody);
    if (notes.length) {
      cBody.appendChild(makeEl('div', 'src', notes.join(' | ')));
    }
    if (!curves.length) {
      renderEmpty(cBody, t('common.none'));
      clearEl(cWf);
      if (cHygiene) clearEl(cHygiene);
      return;
    }
    const grid = makeEl('div', 'chart-grid');
    const spCard = makeEl('div', 'rf-card');
    spCard.appendChild(makeEl('h4', '', t('curves.sparamTitle')));
    renderSParamChart(spCard, curves, band, { hoverHint: t('curves.hoverHint') });
    grid.appendChild(spCard);

    const smCard = makeEl('div', 'rf-card');
    const smHead = makeEl('div', 'hit-head wf-head');
    smHead.appendChild(makeEl('h4', '', t('curves.smithTitle')));
    smCard.appendChild(smHead);
    renderSmithChart(smCard, curves, {
      hoverHint: t('curves.hoverHint'),
      emptyText: t('curves.noSmith'),
      showQ: Boolean(state.smithOptions.showQ),
      showAdmittance: Boolean(state.smithOptions.showAdmittance),
    });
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
    if (curves.length) {
      loadWaveformFeatures(curves[0].asset_id, curves);
      loadSParamHygiene(curves[0].asset_id);
    }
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
      chk.addEventListener('change', updateCompareBtnVisibility);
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
  if (btnCompare) btnCompare.addEventListener('click', doCompareCurves);
  if (chkShowQ) {
    chkShowQ.addEventListener('change', () => {
      state.smithOptions.showQ = chkShowQ.checked;
      if (state.lastCurvesData) drawCurves(state.lastCurvesData.curves, state.lastCurvesData.band, state.lastCurvesData.notes);
    });
  }
  if (chkShowY) {
    chkShowY.addEventListener('change', () => {
      state.smithOptions.showAdmittance = chkShowY.checked;
      if (state.lastCurvesData) drawCurves(state.lastCurvesData.curves, state.lastCurvesData.band, state.lastCurvesData.notes);
    });
  }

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
  const paRobustness = document.getElementById('paRobustness');
  const paBody = document.getElementById('paBody');

  function renderRobustnessStrip(data) {
    if (!paRobustness) return;
    clearEl(paRobustness);
    if (!data) return;
    const card = makeEl('div', 'rf-card rob-strip');
    const head = makeEl('div', 'rob-head');
    head.appendChild(makeEl('h4', '', t('pareto.robTitle')));
    const derivedBadge = makeEl('span', 'badge-warn', t('pareto.robDerivedBadge'));
    derivedBadge.title = data.warning || t('pareto.robTooltip');
    head.appendChild(derivedBadge);
    card.appendChild(head);

    if (data.error) {
      card.appendChild(makeEl('div', 'src', t('common.error', { msg: data.error })));
      paRobustness.appendChild(card);
      return;
    }

    const tc = data.tier_counts || {};
    const top = Array.isArray(data.designs) && data.designs.length ? data.designs[0] : null;
    const row = makeEl('div', 'chips');
    const tip = data.warning || t('pareto.robTooltip');

    if (top && top.robustness_tier) {
      const tier = String(top.robustness_tier).toLowerCase();
      const cls = tier === 'plateau'
        ? 'pill rob-badge-plateau'
        : (tier === 'moderate' ? 'pill rob-badge-moderate' : 'pill rob-badge-cliff');
      const scoreTxt = top.flatness_score !== null && top.flatness_score !== undefined
        ? ` · ${fmtNum(top.flatness_score, 2)}`
        : '';
      const badge = makeEl('span', cls, `${tier.toUpperCase()}${scoreTxt}`);
      badge.title = tip;
      row.appendChild(badge);
    }

    const pPill = makeEl('span', 'pill rob-badge-plateau', `${t('pareto.robPlateau')}: ${tc.plateau ?? 0}`);
    pPill.title = tip;
    const mPill = makeEl('span', 'pill rob-badge-moderate', `${t('pareto.robModerate')}: ${tc.moderate ?? 0}`);
    mPill.title = tip;
    const cPill = makeEl('span', 'pill rob-badge-cliff', `${t('pareto.robCliff')}: ${tc.cliff ?? 0}`);
    cPill.title = tip;
    row.appendChild(pPill);
    row.appendChild(mPill);
    row.appendChild(cPill);
    card.appendChild(row);

    if (!data.n_feasible_candidates) {
      card.appendChild(makeEl('div', 'src', t('pareto.robEmpty')));
    } else if (data.warning) {
      card.appendChild(makeEl('div', 'src', data.warning));
    }
    paRobustness.appendChild(card);
  }

  async function loadRobustness() {
    if (!paRobustness) return;
    const tpl = paTpl.value.trim();
    if (!tpl) {
      clearEl(paRobustness);
      state.lastRobustnessData = null;
      return;
    }
    const params = { template: tpl, top_k: '5' };
    if (paFake && paFake.checked) params.allow_fake = '1';
    const { ok, data } = await api.robustness(params);
    state.lastRobustnessData = ok && data ? data : { error: (data && data.error) || 'failed' };
    renderRobustnessStrip(state.lastRobustnessData);
  }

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
    loadRobustness();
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
      if (state.lastCurvesData) {
        drawCurves(state.lastCurvesData.curves, state.lastCurvesData.band, state.lastCurvesData.notes);
        if (state.lastHygieneData) renderSParamHygiene(state.lastHygieneData);
        if (state.lastWfFeatures) renderWaveformFeatures(state.lastWfFeatures, state.lastCurvesData.curves);
      }
      if (state.lastCompareCurvesData) renderCompareResult(state.lastCompareCurvesData);
      if (state.lastRobustnessData) renderRobustnessStrip(state.lastRobustnessData);
      if (state.lastParetoData) drawPareto(state.lastParetoData);
    },
  };
}
