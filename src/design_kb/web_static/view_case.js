// View 1: Worked-Case Card & Acceleration Plan (Loop Bench v3.1 centerpiece).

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

  function renderAll(cardData, accelData) {
    clearEl(bodyEl);
    const spec = cardData.spec || {};
    const kpis = makeEl('div', 'kpi-strip');
    kpis.appendChild(buildKpi(t('case.kpiBestS11'), spec.best_observed_s11_max_db !== null && spec.best_observed_s11_max_db !== undefined ? `${fmtNum(spec.best_observed_s11_max_db, 2)} dB` : '-', 'accent'));
    kpis.appendChild(buildKpi(t('case.kpiBestS21'), spec.best_observed_s21_min_db !== null && spec.best_observed_s21_min_db !== undefined ? `${fmtNum(spec.best_observed_s21_min_db, 2)} dB` : '-', 'pass'));
    kpis.appendChild(buildKpi(t('case.kpiExamples'), String((cardData.best_examples || []).length), 'copper'));
    kpis.appendChild(buildKpi(t('case.kpiAnti'), String((cardData.anti_patterns || []).length), (cardData.anti_patterns || []).length ? 'fail' : ''));
    kpis.appendChild(buildKpi(t('case.kpiFacets'), String(accelData.n_total_facets ?? '-')));
    bodyEl.appendChild(kpis);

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

    // Row 5: Interactive k-NN Nearest Eval Lookup
    const knnCard = makeEl('div', 'rf-card');
    knnCard.appendChild(makeEl('h4', '', t('case.secKnn')));
    knnCard.appendChild(makeEl('div', 'src', t('case.knnHint')));
    const defaultParams = (bestList[0] && bestList[0].params) ? bestList[0].params : {};
    const knnBar = makeEl('div', 'bar');
    const knnInput = makeEl('textarea');
    knnInput.rows = 3;
    knnInput.value = JSON.stringify(defaultParams);
    const knnRun = makeEl('button', 'btn-primary', t('case.knnBtn'));
    knnRun.type = 'button';
    const knnPrefill = makeEl('button', 'btn-sec', t('case.knnPrefill'));
    knnPrefill.type = 'button';
    const knnOut = makeEl('div');
    knnPrefill.addEventListener('click', () => {
      knnInput.value = JSON.stringify(defaultParams);
    });
    knnRun.addEventListener('click', async () => {
      let parsed;
      try {
        parsed = JSON.parse(knnInput.value);
      } catch (err) {
        clearEl(knnOut);
        knnOut.appendChild(makeEl('div', 'src', t('common.error', { msg: err.message })));
        return;
      }
      clearEl(knnOut);
      knnOut.appendChild(makeEl('div', 'src', t('common.loading')));
      const { data } = await api.nearestEval({
        template: spec.template || tplEl.value,
        params: JSON.stringify(parsed),
        k: '5',
      });
      clearEl(knnOut);
      if (data.error) {
        knnOut.appendChild(makeEl('div', 'src', t('common.error', { msg: data.error })));
        return;
      }
      const est = data.estimate || {};
      const estLine = Object.entries(est).map(([k, v]) => `${k}=${fmtNum(v, 3)}`).join(' · ');
      knnOut.appendChild(makeEl('div', 'meta', `${t('case.knnEstimate')}: ${estLine || '-'}`));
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
          tr.addEventListener('click', () => openAsset(n.asset_id));
          tbody.appendChild(tr);
        }
        tbl.appendChild(tbody);
        knnOut.appendChild(tbl);
      }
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
    const [caseRes, accelRes] = await Promise.all([api.workedCase(q), api.accelerate(q)]);
    if (caseRes.data.error || accelRes.data.error) {
      metaEl.textContent = t('common.error', { msg: caseRes.data.error || accelRes.data.error });
      return;
    }
    state.lastCaseData = caseRes.data;
    state.lastAccelData = accelRes.data;
    state.lastCaseCitations = (caseRes.data.citations || []).map((c) => ({
      claim: c.label || c.role,
      asset_id: c.asset_id,
      quote: typeof c.quote === 'string' && c.quote.trim() ? c.quote : '',
    }));
    const missingQuotes = state.lastCaseCitations.filter((c) => !c.quote).length;
    verifyBtn.classList.toggle('hidden', state.lastCaseCitations.length === 0);
    const quoteNote = missingQuotes > 0 ? t('case.missingQuotes', { n: missingQuotes }) : '';
    metaEl.textContent = `${tpl} · ${t('common.derived')} · ${accelRes.data.good_basis || ''}${quoteNote}`;
    renderAll(caseRes.data, accelRes.data);
  }

  document.getElementById('btnLoadCase').addEventListener('click', () => loadCase());
  verifyBtn.addEventListener('click', () => verifyCitations(state.lastCaseCitations));

  return {
    loadCase,
    rerender: () => {
      if (state.lastCaseData && state.lastAccelData) renderAll(state.lastCaseData, state.lastAccelData);
    },
  };
}
