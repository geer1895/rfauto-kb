// View 1: Worked-Case Card, Acceleration Plan, Empirical Jacobian & What-If Cockpit (Loop Bench v4.0).

import { api } from './api.js';
import { t } from './i18n.js';
import { clearEl, fmtNum, makeEl, state } from './state.js';
import { renderSensitivityChart } from './viz.js';

function roleBadgeClass(role) {
  if (role === 'active_tune') return 'badge-ok';
  if (role === 'fine_tune') return 'badge-warn';
  if (role === 'freeze_candidate') return 'badge-undec';
  return 'kind';
}

function roleLabel(role) {
  if (role === 'active_tune') return t('case.roleActive');
  if (role === 'fine_tune') return t('case.roleFine');
  if (role === 'freeze_candidate') return t('case.roleFreeze');
  return t('case.roleOther');
}

export function initCaseView({ openAsset, verifyCitations }) {
  const tplEl = document.getElementById('caseTpl');
  const bandEl = document.getElementById('caseBand');
  const subEl = document.getElementById('caseSub');
  const realEl = document.getElementById('caseRealOnly');
  const metaEl = document.getElementById('caseMeta');
  const bodyEl = document.getElementById('caseBody');
  const verifyBtn = document.getElementById('btnCaseVerify');

  function buildKpi(label, val, cls = '') {
    const card = makeEl('div', 'kpi-card');
    card.appendChild(makeEl('div', 'kpi-label', label));
    card.appendChild(makeEl('div', 'kpi-val' + (cls ? ' ' + cls : ''), val));
    return card;
  }

  function renderAll(cardData, accelData, jacData, consData) {
    clearEl(bodyEl);
    const spec = cardData.spec || {};
    const kpis = makeEl('div', 'kpi-strip');
    kpis.appendChild(buildKpi(t('case.kpiBestS11'), spec.best_observed_s11_max_db !== null && spec.best_observed_s11_max_db !== undefined ? `${fmtNum(spec.best_observed_s11_max_db, 2)} dB` : '-', 'accent'));
    kpis.appendChild(buildKpi(t('case.kpiBestS21'), spec.best_observed_s21_min_db !== null && spec.best_observed_s21_min_db !== undefined ? `${fmtNum(spec.best_observed_s21_min_db, 2)} dB` : '-', 'pass'));
    kpis.appendChild(buildKpi(t('case.kpiExamples'), String((cardData.best_examples || []).length), 'copper'));
    kpis.appendChild(buildKpi(t('case.kpiAnti'), String((cardData.anti_patterns || []).length), (cardData.anti_patterns || []).length ? 'fail' : ''));
    kpis.appendChild(buildKpi(t('case.kpiFacets'), String(accelData.n_total_facets ?? '-')));
    bodyEl.appendChild(kpis);

    // Confidence & Correlated Basins Spearman Coupling Pills
    const conf = accelData.confidence;
    const corrBasins = accelData.correlated_basins || [];
    const couplingPills = [];
    for (const cb of corrBasins) {
      for (const sp of cb.spearman_pairs || []) {
        couplingPills.push({
          basin: cb.basin_id,
          label: `${cb.basin_id}: ${sp.param_a} ↔ ${sp.param_b} ρ=${fmtNum(sp.spearman_rho, 2)}`,
          rho: Number(sp.spearman_rho) || 0,
        });
      }
    }
    if (conf || couplingPills.length) {
      const confCard = makeEl('div', 'rf-card conf-strip-card');
      confCard.appendChild(makeEl('h4', '', t('case.secCoupling')));
      const pillRow = makeEl('div', 'chips');
      if (conf) {
        if (conf.negative_transfer_warning) {
          pillRow.appendChild(makeEl('span', 'badge-bad', `⚠ ${t('case.negTransferWarn')}`));
        } else {
          pillRow.appendChild(makeEl('span', 'badge-ok', `${t('case.confOk')}: ${fmtNum(conf.prior_confidence, 2)}`));
        }
        if (conf.loso_target_retention_rate !== null && conf.loso_target_retention_rate !== undefined) {
          pillRow.appendChild(makeEl('span', 'pill', `LORO ret=${fmtNum(conf.loso_target_retention_rate, 2)}`));
        }
        if (conf.recommended_prior_weight !== null && conf.recommended_prior_weight !== undefined) {
          pillRow.appendChild(makeEl('span', 'pill', `w_prior=${fmtNum(conf.recommended_prior_weight, 2)}`));
        }
      }
      for (const cp of couplingPills.slice(0, 8)) {
        pillRow.appendChild(makeEl('span', Math.abs(cp.rho) >= 0.75 ? 'badge-warn' : 'badge-undec', cp.label));
      }
      confCard.appendChild(pillRow);
      bodyEl.appendChild(confCard);
    }

    // Row 1: Sensitivity bar chart + Dimension-Freezing Hints
    const row1 = makeEl('div', 'grid-2');
    const sensCard = makeEl('div', 'rf-card');
    sensCard.appendChild(makeEl('h4', '', t('case.secSens')));
    renderSensitivityChart(sensCard, cardData.sensitivities || [], openAsset);
    row1.appendChild(sensCard);

    const hintCard = makeEl('div', 'rf-card');
    hintCard.appendChild(makeEl('h4', '', t('case.secHints')));
    const hints = accelData.dimension_hints || [];
    if (hints.length) {
      const tbl = makeEl('table');
      const thead = makeEl('thead');
      const hr = makeEl('tr');
      ['Param', 'Role', 'Rel Imp', 'Elasticity'].forEach((h) => hr.appendChild(makeEl('th', '', h)));
      thead.appendChild(hr);
      tbl.appendChild(thead);
      const tbody = makeEl('tbody');
      for (const h of hints) {
        const tr = makeEl('tr');
        const tdP = makeEl('td');
        tdP.appendChild(makeEl('code', '', h.param));
        tr.appendChild(tdP);
        const tdR = makeEl('td');
        tdR.appendChild(makeEl('span', roleBadgeClass(h.role), roleLabel(h.role)));
        tr.appendChild(tdR);
        tr.appendChild(makeEl('td', 'num', h.relative_importance !== null && h.relative_importance !== undefined ? fmtNum(h.relative_importance, 3) : '-'));
        tr.appendChild(makeEl('td', 'num', h.elasticity !== null && h.elasticity !== undefined ? fmtNum(h.elasticity, 3) : '-'));
        tbody.appendChild(tr);
      }
      tbl.appendChild(tbody);
      hintCard.appendChild(tbl);
    } else {
      hintCard.appendChild(makeEl('div', 'src', t('common.none')));
    }
    row1.appendChild(hintCard);
    bodyEl.appendChild(row1);

    // Row 2: Best Examples
    const bestCard = makeEl('div', 'rf-card');
    bestCard.appendChild(makeEl('h4', '', t('case.secBest')));
    const bestList = cardData.best_examples || [];
    if (bestList.length) {
      for (const ex of bestList) {
        const item = makeEl('div', 'hit');
        const head = makeEl('div', 'hit-head');
        const left = makeEl('div', 'hit-left');
        if (ex.promoted) left.appendChild(makeEl('span', 'badge-ok', t('case.promoted')));
        left.appendChild(makeEl('span', 'kind', ex.fidelity_tier || ex.kind || 'run'));
        left.appendChild(makeEl('span', 'title', `${ex.run_id || ex.asset_id}  (cost=${fmtNum(ex.cost, 3)})`));
        head.appendChild(left);
        head.appendChild(makeEl('span', 'scores', `S11=${fmtNum(ex.s11_max_db, 2)} dB · S21=${fmtNum(ex.s21_min_db, 2)} dB`));
        item.appendChild(head);
        item.appendChild(makeEl('div', 'src', `id=${ex.asset_id} · ${ex.substrate || '-'} · ${ex.band || '-'}`));
        item.appendChild(makeEl('div', 'snip', JSON.stringify(ex.params || {})));
        item.addEventListener('click', () => openAsset(ex.asset_id));
        bestCard.appendChild(item);
      }
    } else {
      bestCard.appendChild(makeEl('div', 'src', t('common.none')));
    }
    bodyEl.appendChild(bestCard);

    // Row 3: Tuning Trajectories + Multi-modal Basins
    const row3 = makeEl('div', 'grid-2');
    const trajCard = makeEl('div', 'rf-card');
    trajCard.appendChild(makeEl('h4', '', t('case.secTraj')));
    const trajs = cardData.tuning_trajectories || [];
    if (trajs.length) {
      for (const tr of trajs) {
        const box = makeEl('div', 'hit');
        const head = makeEl('div', 'hit-head');
        head.appendChild(makeEl('span', 'title', `run ${tr.run_id} (${tr.n_points_sampled} pts)`));
        head.appendChild(makeEl('span', 'badge-ok', `${fmtNum(tr.cost_from, 3)} → ${fmtNum(tr.cost_to, 3)}`));
        box.appendChild(head);
        const deltas = Object.entries(tr.param_deltas || {})
          .map(([k, v]) => `${k}: ${fmtNum(v.from, 3)} → ${fmtNum(v.to, 3)} (Δ${v.delta >= 0 ? '+' : ''}${fmtNum(v.delta, 3)})`)
          .join(' | ');
        box.appendChild(makeEl('div', 'snip', deltas || '-'));
        box.addEventListener('click', () => openAsset(tr.best_asset_id));
        trajCard.appendChild(box);
      }
    } else {
      trajCard.appendChild(makeEl('div', 'src', t('common.none')));
    }
    row3.appendChild(trajCard);

    const basinCard = makeEl('div', 'rf-card');
    basinCard.appendChild(makeEl('h4', '', t('case.secBasins')));
    const basins = accelData.basins || [];
    if (basins.length) {
      for (const b of basins) {
        const box = makeEl('div', 'hit');
        const head = makeEl('div', 'hit-head');
        const left = makeEl('div', 'hit-left');
        left.appendChild(makeEl('span', 'badge-undec', b.basin_id));
        left.appendChild(makeEl('span', 'title', `${b.n_members} members`));
        head.appendChild(left);
        head.appendChild(makeEl('span', 'scores', `best cost=${fmtNum(b.best_cost, 3)}`));
        box.appendChild(head);
        box.appendChild(makeEl('div', 'snip', JSON.stringify(b.seed_params || {})));
        box.addEventListener('click', () => openAsset(b.representative_asset_id));
        basinCard.appendChild(box);
      }
    } else {
      basinCard.appendChild(makeEl('div', 'src', t('common.none')));
    }
    row3.appendChild(basinCard);
    bodyEl.appendChild(row3);

    // Row 4: Anti-Patterns & Caution Zones + Multi-Fidelity Map
    const row4 = makeEl('div', 'grid-2');
    const antiCard = makeEl('div', 'rf-card');
    antiCard.appendChild(makeEl('h4', '', t('case.secAnti')));
    const antiList = cardData.anti_patterns || [];
    const cautions = accelData.caution_zones || [];
    if (!antiList.length && !cautions.length) {
      antiCard.appendChild(makeEl('div', 'src', t('common.none')));
    } else {
      for (const ap of antiList) {
        const box = makeEl('div', 'hit');
        const head = makeEl('div', 'hit-head');
        const left = makeEl('div', 'hit-left');
        left.appendChild(makeEl('span', 'badge-bad', ap.verdict || 'fail'));
        left.appendChild(makeEl('span', 'title', `${ap.run_id || ap.asset_id}`));
        head.appendChild(left);
        head.appendChild(makeEl('span', 'scores', `cost=${fmtNum(ap.cost, 3)} · S11=${fmtNum(ap.s11_max_db, 2)} dB`));
        box.appendChild(head);
        box.appendChild(makeEl('div', 'snip', JSON.stringify(ap.params || {})));
        box.addEventListener('click', () => openAsset(ap.asset_id));
        antiCard.appendChild(box);
      }
      for (const cz of cautions) {
        antiCard.appendChild(makeEl('div', 'src', `${cz.zone_id} (${cz.n_failures} fails): ${JSON.stringify(cz.bounds || {})}`));
      }
    }
    row4.appendChild(antiCard);

    const mfCard = makeEl('div', 'rf-card');
    mfCard.appendChild(makeEl('h4', '', t('case.secFidelity')));
    const tiers = (accelData.multifidelity_map && accelData.multifidelity_map.tiers) || {};
    const tierEntries = Object.entries(tiers);
    if (tierEntries.length) {
      const tbl = makeEl('table');
      const thead = makeEl('thead');
      const hr = makeEl('tr');
      ['Tier', 'Count', 'Median S11', 'Median S21', 'Median Cost'].forEach((h) => hr.appendChild(makeEl('th', '', h)));
      thead.appendChild(hr);
      tbl.appendChild(thead);
      const tbody = makeEl('tbody');
      for (const [tier, info] of tierEntries) {
        const tr = makeEl('tr');
        tr.appendChild(makeEl('td', '', tier));
        tr.appendChild(makeEl('td', 'num', String(info.count)));
        tr.appendChild(makeEl('td', 'num', fmtNum(info.median_s11_max_db, 2)));
        tr.appendChild(makeEl('td', 'num', fmtNum(info.median_s21_min_db, 2)));
        tr.appendChild(makeEl('td', 'num', fmtNum(info.median_cost, 3)));
        tbody.appendChild(tr);
      }
      tbl.appendChild(tbody);
      mfCard.appendChild(tbl);
    } else {
      mfCard.appendChild(makeEl('div', 'src', t('common.none')));
    }
    row4.appendChild(mfCard);
    bodyEl.appendChild(row4);

    // Row 5: Empirical Jacobian Table
    const jacCard = makeEl('div', 'rf-card');
    const jacHead = makeEl('div', 'hit-head wf-head');
    jacHead.appendChild(makeEl('h4', '', t('case.secJacobian')));
    jacHead.appendChild(makeEl('span', 'badge-warn', t('case.sliderBadge')));
    jacCard.appendChild(jacHead);
    const jacEntries = (jacData && Array.isArray(jacData.entries)) ? jacData.entries : [];
    if (jacEntries.length) {
      const tbl = makeEl('table');
      const thead = makeEl('thead');
      const hr = makeEl('tr');
      ['Metric', 'Param', 'Median Slope', 'Sign Consistency', 'n_pairs', 'Step Hint', 'Citations'].forEach((h) => hr.appendChild(makeEl('th', '', h)));
      thead.appendChild(hr);
      tbl.appendChild(thead);
      const tbody = makeEl('tbody');
      for (const e of jacEntries.slice(0, 20)) {
        const tr = makeEl('tr');
        tr.appendChild(makeEl('td', '', e.metric || '-'));
        const tdP = makeEl('td');
        tdP.appendChild(makeEl('code', '', e.param || '-'));
        tr.appendChild(tdP);
        tr.appendChild(makeEl('td', 'num', fmtNum(e.median_slope, 4)));

        const tdCons = makeEl('td');
        const consVal = Math.max(0, Math.min(1, Number(e.sign_consistency) || 0));
        const consWrap = makeEl('div', 'cons-wrap');
        const track = makeEl('div', 'cons-track');
        const fill = makeEl('div', 'cons-fill ' + (consVal >= 0.75 ? 'high' : (consVal >= 0.5 ? 'mid' : 'low')));
        fill.style.width = `${Math.round(consVal * 100)}%`;
        track.appendChild(fill);
        consWrap.appendChild(track);
        consWrap.appendChild(makeEl('span', 'num cons-lbl', `${Math.round(consVal * 100)}%`));
        tdCons.appendChild(consWrap);
        tr.appendChild(tdCons);

        tr.appendChild(makeEl('td', 'num', String(e.n_pairs ?? 0)));
        tr.appendChild(makeEl('td', 'num', e.typical_step_hint !== null && e.typical_step_hint !== undefined ? fmtNum(e.typical_step_hint, 4) : '-'));

        const tdCite = makeEl('td');
        const aids = (e.asset_ids || []).slice(0, 2);
        aids.forEach((aid, idx) => {
          const btn = makeEl('button', 'cite-link', aid.slice(0, 14));
          btn.type = 'button';
          btn.title = aid;
          btn.addEventListener('click', () => openAsset(aid));
          tdCite.appendChild(btn);
          if (idx < aids.length - 1) tdCite.appendChild(document.createTextNode(' '));
        });
        if (!aids.length) tdCite.textContent = '-';
        tr.appendChild(tdCite);
        tbody.appendChild(tr);
      }
      tbl.appendChild(tbody);
      jacCard.appendChild(tbl);
    } else {
      jacCard.appendChild(makeEl('div', 'src', t('case.jacobianEmpty')));
    }
    bodyEl.appendChild(jacCard);

    // Row 5b: Consolidation Summary Strip
    if (consData && !consData.error) {
      const consCard = makeEl('div', 'rf-card');
      consCard.appendChild(makeEl('h4', '', t('case.secConsolidate')));
      const row = makeEl('div', 'chips');
      row.appendChild(makeEl('span', 'pill', `runs=${consData.n_runs ?? 0}`));
      row.appendChild(makeEl('span', 'pill', `evals=${consData.n_eval_points ?? 0}`));
      row.appendChild(makeEl('span', 'pill', `curves=${consData.n_s_params ?? 0}`));
      const ns = consData.notes_summary || {};
      row.appendChild(makeEl('span', 'badge-ok', `notes validated=${ns.validated ?? 0}`));
      if ((ns.contested || 0) > 0) {
        row.appendChild(makeEl('span', 'badge-bad', `contested=${ns.contested}`));
      }
      const rc = consData.outcome_receipts_summary || {};
      row.appendChild(makeEl('span', 'pill', `receipts ok=${rc.validated ?? 0} / ref=${rc.refuted ?? 0}`));
      const drift = consData.parameter_drift_alert || {};
      if (drift.detected) {
        row.appendChild(makeEl('span', 'badge-warn', `⚠ ${t('case.driftDetected')} (${(drift.drifts || []).length})`));
      } else {
        row.appendChild(makeEl('span', 'pill', t('case.driftNone')));
      }
      consCard.appendChild(row);
      bodyEl.appendChild(consCard);
    }

    // Row 6: Interactive "What-If" Tuning Sliders & k-NN Nearest Eval Lookup
    const knnCard = makeEl('div', 'rf-card');
    const knnHead = makeEl('div', 'hit-head wf-head');
    knnHead.appendChild(makeEl('h4', '', `${t('case.secSliders')} · ${t('case.secKnn')}`));
    knnHead.appendChild(makeEl('span', 'badge-warn', t('case.sliderBadge')));
    knnCard.appendChild(knnHead);
    knnCard.appendChild(makeEl('div', 'src', t('case.knnHint')));
    const defaultParams = (bestList[0] && bestList[0].params) ? { ...bestList[0].params } : {};
    const knnInput = makeEl('textarea');
    knnInput.rows = 3;
    knnInput.value = JSON.stringify(defaultParams);
    const knnOut = makeEl('div');

    async function runNearestEval(parsedParams) {
      clearEl(knnOut);
      knnOut.appendChild(makeEl('div', 'src', t('common.loading')));
      const { data } = await api.nearestEval({
        template: spec.template || tplEl.value,
        params: JSON.stringify(parsedParams),
        k: '5',
      });
      clearEl(knnOut);
      if (data.error) {
        knnOut.appendChild(makeEl('div', 'src', t('common.error', { msg: data.error })));
        return;
      }
      const est = data.estimate || {};
      const estLine = Object.entries(est).map(([k, v]) => `${k}=${fmtNum(v, 3)}`).join(' · ');
      const estBox = makeEl('div', 'est-callout');
      estBox.appendChild(makeEl('span', 'badge-warn', t('case.sliderBadge')));
      estBox.appendChild(makeEl('span', 'num', `  ${t('case.knnEstimate')}: ${estLine || '-'}`));
      knnOut.appendChild(estBox);

      const neighbors = data.neighbors || [];
      if (neighbors.length) {
        const tbl = makeEl('table');
        const thead = makeEl('thead');
        const hr = makeEl('tr');
        ['asset_id', 'dist', 'cost', 'S11', 'S21', 'tier'].forEach((h) => hr.appendChild(makeEl('th', '', h)));
        thead.appendChild(hr);
        tbl.appendChild(thead);
        const tbody = makeEl('tbody');
        for (const n of neighbors) {
          const tr = makeEl('tr');
          tr.appendChild(makeEl('td', '', n.asset_id));
          tr.appendChild(makeEl('td', 'num', fmtNum(n.distance, 4)));
          tr.appendChild(makeEl('td', 'num', fmtNum(n.cost, 3)));
          tr.appendChild(makeEl('td', 'num', fmtNum(n.s11_max_db, 2)));
          tr.appendChild(makeEl('td', 'num', fmtNum(n.s21_min_db, 2)));
          tr.appendChild(makeEl('td', '', n.fidelity_tier || '-'));
          tr.style.cursor = 'pointer';
          tr.addEventListener('click', () => openAsset(n.asset_id));
          tbody.appendChild(tr);
        }
        tbl.appendChild(tbody);
        knnOut.appendChild(tbl);
      }
    }

    // Build What-If sliders from acceleration parameter_ranges
    const pRanges = accelData.parameter_ranges || {};
    const hintOrder = (accelData.dimension_hints || []).map((h) => h.param).filter((p) => p && pRanges[p]);
    const sliderKeys = Array.from(new Set([...hintOrder, ...Object.keys(pRanges)])).slice(0, 6);
    let sliderTimer = null;
    const sliderState = { ...defaultParams };

    if (sliderKeys.length) {
      const sliderGrid = makeEl('div', 'slider-grid');
      for (const pk of sliderKeys) {
        const st = pRanges[pk];
        if (!st || !Number.isFinite(Number(st.min)) || !Number.isFinite(Number(st.max))) continue;
        const lo = Number(st.min);
        const hi = Number(st.max);
        if (hi <= lo) continue;
        const med = Number.isFinite(Number(sliderState[pk])) ? Number(sliderState[pk]) : Number(st.median ?? ((lo + hi) / 2));
        const clampedVal = Math.max(lo, Math.min(hi, med));
        sliderState[pk] = clampedVal;

        const box = makeEl('div', 'slider-item');
        const labelRow = makeEl('div', 'slider-label-row');
        labelRow.appendChild(makeEl('code', '', pk));
        const valEl = makeEl('span', 'num slider-val', fmtNum(clampedVal, 3));
        labelRow.appendChild(valEl);
        box.appendChild(labelRow);

        const inp = makeEl('input', 'rf-slider');
        inp.type = 'range';
        inp.min = String(lo);
        inp.max = String(hi);
        inp.step = String((hi - lo) / 100);
        inp.value = String(clampedVal);
        inp.addEventListener('input', () => {
          const nextVal = Number(inp.value);
          sliderState[pk] = nextVal;
          valEl.textContent = fmtNum(nextVal, 3);
          knnInput.value = JSON.stringify(sliderState);
          clearTimeout(sliderTimer);
          sliderTimer = setTimeout(() => runNearestEval({ ...sliderState }), 180);
        });
        box.appendChild(inp);

        const boundRow = makeEl('div', 'slider-bounds num');
        boundRow.appendChild(makeEl('span', '', fmtNum(lo, 2)));
        boundRow.appendChild(makeEl('span', '', fmtNum(hi, 2)));
        box.appendChild(boundRow);
        sliderGrid.appendChild(box);
      }
      knnCard.appendChild(sliderGrid);
      knnInput.value = JSON.stringify(sliderState);
    }

    const knnBar = makeEl('div', 'bar');
    const knnRun = makeEl('button', 'btn-primary', t('case.knnBtn'));
    knnRun.type = 'button';
    const knnPrefill = makeEl('button', 'btn-sec', t('case.knnPrefill'));
    knnPrefill.type = 'button';
    knnPrefill.addEventListener('click', () => {
      knnInput.value = JSON.stringify(defaultParams);
    });
    knnRun.addEventListener('click', () => {
      let parsed;
      try {
        parsed = JSON.parse(knnInput.value);
      } catch (err) {
        clearEl(knnOut);
        knnOut.appendChild(makeEl('div', 'src', t('common.error', { msg: err.message })));
        return;
      }
      runNearestEval(parsed);
    });
    knnCard.appendChild(knnInput);
    knnBar.appendChild(knnRun);
    knnBar.appendChild(knnPrefill);
    knnCard.appendChild(knnBar);
    knnCard.appendChild(knnOut);
    bodyEl.appendChild(knnCard);

    // Row 6: Rules & Notes
    const ruleCard = makeEl('div', 'rf-card');
    ruleCard.appendChild(makeEl('h4', '', t('case.secRules')));
    const rules = cardData.rules || [];
    const notes = cardData.notes || [];
    if (!rules.length && !notes.length) {
      ruleCard.appendChild(makeEl('div', 'src', t('common.none')));
    } else {
      for (const r of rules) {
        const box = makeEl('div', 'hit');
        box.appendChild(makeEl('div', 'title', `${r.rule_id || ''} · ${r.description || r.title}`));
        box.appendChild(makeEl('div', 'snip', r.formula || ''));
        box.addEventListener('click', () => openAsset(r.asset_id));
        ruleCard.appendChild(box);
      }
      for (const n of notes) {
        const box = makeEl('div', 'hit');
        box.appendChild(makeEl('div', 'src', `note · ${n.scope_band || '-'} · evidence=${n.evidence_count}`));
        box.appendChild(makeEl('div', 'snip', n.claim || ''));
        ruleCard.appendChild(box);
      }
    }
    bodyEl.appendChild(ruleCard);
  }

  async function loadCase(overrideTpl) {
    if (overrideTpl) tplEl.value = overrideTpl;
    const tpl = tplEl.value.trim();
    if (!tpl) {
      metaEl.textContent = t('case.metaNeedTpl');
      return;
    }
    metaEl.textContent = t('common.loading');
    const q = { template: tpl };
    if (bandEl.value.trim()) q.band = bandEl.value.trim();
    if (subEl.value.trim()) q.substrate = subEl.value.trim();
    if (realEl.checked) q.real_only = '1';
    const [caseRes, accelRes, jacRes, consRes] = await Promise.all([
      api.workedCase(q),
      api.accelerate(q),
      api.jacobian(q),
      api.consolidate(tpl),
    ]);
    if (caseRes.data.error || accelRes.data.error) {
      metaEl.textContent = t('common.error', { msg: caseRes.data.error || accelRes.data.error });
      return;
    }
    state.lastCaseData = caseRes.data;
    state.lastAccelData = accelRes.data;
    state.lastJacobianData = jacRes.ok ? jacRes.data : null;
    state.lastConsolidateData = consRes.ok ? consRes.data : null;
    state.lastCaseCitations = (caseRes.data.citations || []).map((c) => ({
      claim: c.label || c.role,
      asset_id: c.asset_id,
      quote: typeof c.quote === 'string' && c.quote.trim() ? c.quote : '',
    }));
    const missingQuotes = state.lastCaseCitations.filter((c) => !c.quote).length;
    verifyBtn.classList.toggle('hidden', state.lastCaseCitations.length === 0);
    const quoteNote = missingQuotes > 0 ? t('case.missingQuotes', { n: missingQuotes }) : '';
    metaEl.textContent = `${tpl} · ${t('common.derived')} · ${accelRes.data.good_basis || ''}${quoteNote}`;
    renderAll(caseRes.data, accelRes.data, state.lastJacobianData, state.lastConsolidateData);
  }

  document.getElementById('btnLoadCase').addEventListener('click', () => loadCase());
  verifyBtn.addEventListener('click', () => verifyCitations(state.lastCaseCitations));

  return {
    loadCase,
    rerender: () => {
      if (state.lastCaseData && state.lastAccelData) {
        renderAll(state.lastCaseData, state.lastAccelData, state.lastJacobianData, state.lastConsolidateData);
      }
    },
  };
}
