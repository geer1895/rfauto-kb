// View 2: Design Workbench (Prior Bounds, Diagnose, Find / Compare).

import { api } from './api.js';
import { t } from './i18n.js';
import { clearEl, fmtNum, makeEl, renderEmpty, state } from './state.js';

export function initDesignView({ openAsset, verifyCitations }) {
  // Sub-tabs
  document.querySelectorAll('[data-subtab]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const target = btn.getAttribute('data-subtab');
      state.activeDesignSub = target;
      document.querySelectorAll('[data-subtab]').forEach((b) => b.classList.toggle('active', b === btn));
      document.querySelectorAll('#pane-design .sub-pane').forEach((p) => {
        p.classList.toggle('active', p.id === `subpane-${target}`);
      });
    });
  });

  // ---- Prior Bounds
  const pTpl = document.getElementById('pTpl');
  const pF0 = document.getElementById('pF0');
  const pSub = document.getElementById('pSub');
  const pMethod = document.getElementById('pMethod');
  const pFake = document.getElementById('pFake');
  const pMeta = document.getElementById('pMeta');
  const pBody = document.getElementById('pBody');

  function priorParams() {
    const p = { template: pTpl.value.trim(), method: pMethod.value };
    if (pF0.value.trim()) p.f0 = pF0.value.trim();
    if (pSub.value.trim()) p.substrate = pSub.value.trim();
    if (pFake.checked) p.allow_fake = '1';
    return p;
  }

  async function doPrior() {
    const p = priorParams();
    if (!p.template) {
      pMeta.textContent = t('prior.metaNeedTpl');
      return;
    }
    p.top = '8';
    pMeta.textContent = t('common.loading');
    const { data } = await api.prior(p);
    if (data.error) {
      pMeta.textContent = t('common.error', { msg: data.error });
      return;
    }
    const pts = data.points || [];
    pMeta.textContent = `${p.template} · ${pts.length} pts · ${(data.bounds_meta && data.bounds_meta.method) || '-'}`;
    clearEl(pBody);

    const bCard = makeEl('div', 'rf-card');
    bCard.appendChild(makeEl('h4', '', t('prior.recommended')));
    const entries = Object.entries(data.recommended_bounds || {});
    if (entries.length) {
      const tbl = makeEl('table');
      const thead = makeEl('thead');
      const hr = makeEl('tr');
      ['Parameter', 'Low', 'High'].forEach((h) => hr.appendChild(makeEl('th', '', h)));
      thead.appendChild(hr);
      tbl.appendChild(thead);
      const tbody = makeEl('tbody');
      for (const [k, v] of entries) {
        const tr = makeEl('tr');
        const tdK = makeEl('td');
        tdK.appendChild(makeEl('code', '', k));
        tr.appendChild(tdK);
        tr.appendChild(makeEl('td', 'num', fmtNum(v.low, 4)));
        tr.appendChild(makeEl('td', 'num', fmtNum(v.high, 4)));
        tbody.appendChild(tr);
      }
      tbl.appendChild(tbody);
      bCard.appendChild(tbl);
    } else {
      bCard.appendChild(makeEl('div', 'src', t('prior.empty')));
    }
    pBody.appendChild(bCard);

    for (const pt of pts) {
      const el = makeEl('div', 'hit');
      const head = makeEl('div', 'hit-head');
      const left = makeEl('div', 'hit-left');
      left.appendChild(makeEl('span', 'kind', pt.fidelity_tier || 'unknown'));
      left.appendChild(makeEl('span', 'title', `cost ${fmtNum(pt.cost, 4)}`));
      head.appendChild(left);
      head.appendChild(makeEl('span', 'scores', `${pt.band_ghz || ''} · ${pt.substrate || ''}`));
      el.appendChild(head);
      el.appendChild(makeEl('div', 'src', `run=${pt.run_id || '-'} trial=${pt.trial_number ?? '-'} id=${pt.asset_id}`));
      el.appendChild(makeEl('div', 'snip', JSON.stringify(pt.params || {})));
      el.addEventListener('click', () => openAsset(pt.asset_id));
      pBody.appendChild(el);
    }
  }

  async function doPriorSpec() {
    const p = priorParams();
    if (!p.template) {
      pMeta.textContent = t('prior.metaNeedTpl');
      return;
    }
    const { data } = await api.priorSpec(p);
    if (data.error) {
      pMeta.textContent = t('common.error', { msg: data.error });
      return;
    }
    pBody.querySelectorAll('.prior-spec-card').forEach((n) => n.remove());
    const card = makeEl('div', 'rf-card prior-spec-card');
    card.appendChild(makeEl('h4', '', t('prior.specTitle')));
    const pre = makeEl('pre', '', JSON.stringify(data, null, 2));
    card.appendChild(pre);
    pBody.prepend(card);
  }

  document.getElementById('btnPrior').addEventListener('click', doPrior);
  document.getElementById('btnPriorSpec').addEventListener('click', doPriorSpec);

  // ---- Diagnose
  const dq = document.getElementById('dq');
  const dTpl = document.getElementById('dTpl');
  const dMeta = document.getElementById('dMeta');
  const dBody = document.getElementById('dBody');
  const dVerifyBtn = document.getElementById('btnDiagVerify');

  async function doDiagnose() {
    const q = dq.value.trim();
    const tpl = dTpl.value.trim();
    if (!q && !tpl) {
      dMeta.textContent = t('diag.metaNeedInput');
      return;
    }
    const p = {};
    if (q) p.q = q;
    if (tpl) p.template = tpl;
    dMeta.textContent = t('common.loading');
    const { data } = await api.diagnose(p);
    if (data.error) {
      dMeta.textContent = t('common.error', { msg: data.error });
      return;
    }
    state.lastCitations = data.citations || [];
    dVerifyBtn.classList.toggle('hidden', state.lastCitations.length === 0);
    dMeta.textContent = `template=${(data.facets && data.facets.template_family) || '-'} · rules ${(data.rules || []).length} · citations ${state.lastCitations.length}`;
    clearEl(dBody);

    const grid = makeEl('div', 'grid-2');
    const sCard = makeEl('div', 'rf-card');
    sCard.appendChild(makeEl('h4', '', t('diag.sensTitle')));
    const sens = data.sensitivities || [];
    if (sens.length) {
      for (const s of sens) {
        const line = (s.ranking || []).slice(0, 5).map((x) => `${x.param}(${fmtNum(x.score, 3)})`).join(', ');
        sCard.appendChild(makeEl('div', '', `${s.template}: ${line}`));
      }
    } else {
      sCard.appendChild(makeEl('div', 'src', t('common.none')));
    }
    const bCard = makeEl('div', 'rf-card');
    bCard.appendChild(makeEl('h4', '', t('diag.boundsTitle')));
    const bEnt = Object.entries(data.recommended_bounds || {});
    if (bEnt.length) {
      for (const [k, v] of bEnt) {
        const line = makeEl('div');
        line.appendChild(makeEl('code', '', k));
        line.appendChild(document.createTextNode(`: [${fmtNum(v.low, 4)}, ${fmtNum(v.high, 4)}]`));
        bCard.appendChild(line);
      }
    } else {
      bCard.appendChild(makeEl('div', 'src', t('common.none')));
    }
    grid.appendChild(sCard);
    grid.appendChild(bCard);
    dBody.appendChild(grid);

    for (const rl of data.rules || []) {
      const el = makeEl('div', 'hit');
      const head = makeEl('div', 'hit-head');
      const left = makeEl('div', 'hit-left');
      left.appendChild(makeEl('span', 'kind', 'rule'));
      left.appendChild(makeEl('span', 'title', `${rl.id || ''} · ${rl.description || ''}`));
      head.appendChild(left);
      head.appendChild(makeEl('span', 'scores', rl.category || ''));
      el.appendChild(head);
      el.appendChild(makeEl('div', 'snip', rl.formula || ''));
      el.appendChild(makeEl('div', 'src', `id=${rl.asset_id}`));
      el.addEventListener('click', () => openAsset(rl.asset_id));
      dBody.appendChild(el);
    }

    const passages = data.passages || [];
    if (passages.length) {
      const pCard = makeEl('div', 'rf-card');
      pCard.appendChild(makeEl('h4', '', t('diag.passagesTitle')));
      for (const ps of passages) {
        const box = makeEl('div', 'hit');
        const src = ps.source || {};
        const aid = ps.asset_id || src.asset_id || '';
        box.appendChild(makeEl('div', 'title', ps.title || aid || 'passage'));
        if (src.root || src.path) {
          box.appendChild(makeEl('div', 'src', `${src.root || '?'}:${src.path || '?'}  id=${aid}`));
        } else if (aid) {
          box.appendChild(makeEl('div', 'src', `id=${aid}`));
        }
        box.appendChild(makeEl('div', 'snip', ps.text || ps.snippet || ''));
        if (aid) box.addEventListener('click', () => openAsset(aid));
        pCard.appendChild(box);
      }
      dBody.appendChild(pCard);
    }

    const designNotes = data.design_notes || [];
    if (designNotes.length) {
      const dnCard = makeEl('div', 'rf-card');
      dnCard.appendChild(makeEl('h4', '', t('diag.notesTitle')));
      for (const dn of designNotes) {
        const box = makeEl('div', 'hit');
        const noteAid = dn.asset_id || (dn.note_id ? `note:${dn.note_id}` : '');
        box.appendChild(makeEl('div', 'src', `${noteAid} · ${dn.scope_band || '-'}`));
        box.appendChild(makeEl('div', 'snip', dn.claim || dn.text || ''));
        if (noteAid) box.addEventListener('click', () => openAsset(noteAid));
        dnCard.appendChild(box);
      }
      dBody.appendChild(dnCard);
    }

    const related = data.related || [];
    if (related.length) {
      const rCard = makeEl('div', 'rf-card');
      rCard.appendChild(makeEl('h4', '', t('diag.relatedTitle')));
      for (const rel of related) {
        const box = makeEl('div', 'hit');
        const aid = rel.asset_id || rel.id || '';
        box.appendChild(makeEl('div', 'title', `[${rel.kind || 'asset'}] ${rel.title || aid}`));
        if (rel.why || aid) {
          box.appendChild(makeEl('div', 'src', `${rel.why || ''}  id=${aid}`.trim()));
        }
        if (aid) box.addEventListener('click', () => openAsset(aid));
        rCard.appendChild(box);
      }
      dBody.appendChild(rCard);
    }

    const sysNotes = data.notes || [];
    if (sysNotes.length) {
      const nCard = makeEl('div', 'rf-card');
      nCard.appendChild(makeEl('h4', '', t('diag.sysNotesTitle')));
      for (const noteText of sysNotes) {
        nCard.appendChild(makeEl('div', 'src', String(noteText)));
      }
      dBody.appendChild(nCard);
    }
  }

  document.getElementById('btnDiag').addEventListener('click', doDiagnose);
  dq.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') doDiagnose();
  });
  dVerifyBtn.addEventListener('click', () => verifyCitations(state.lastCitations));

  // ---- Find / Compare
  const fBand = document.getElementById('fBand');
  const fS11 = document.getElementById('fS11');
  const fS21 = document.getElementById('fS21');
  const fSub = document.getElementById('fSub');
  const fTpl = document.getElementById('fTpl');
  const fMeta = document.getElementById('fMeta');
  const fBody = document.getElementById('fBody');
  const btnCmp = document.getElementById('btnDoCmp');

  async function doFind() {
    const p = { limit: '25' };
    if (fBand.value.trim()) p.band = fBand.value.trim();
    if (fS11.value.trim()) p.s11_max = fS11.value.trim();
    if (fS21.value.trim()) p.s21_min = fS21.value.trim();
    if (fSub.value.trim()) p.substrate = fSub.value.trim();
    if (fTpl.value.trim()) p.template = fTpl.value.trim();
    fMeta.textContent = t('common.loading');
    const { data } = await api.find(p);
    if (data.error) {
      fMeta.textContent = t('common.error', { msg: data.error });
      return;
    }
    const hits = data.hits || [];
    fMeta.textContent = `scanned ${data.scanned} · matched ${data.total_matches} · shown ${hits.length}`;
    clearEl(fBody);
    btnCmp.classList.toggle('hidden', hits.length < 2);
    if (!hits.length) {
      renderEmpty(fBody, t('find.empty'));
      return;
    }
    for (const h of hits) {
      const el = makeEl('div', 'hit');
      const head = makeEl('div', 'hit-head');
      const left = makeEl('div', 'hit-left');
      const chk = makeEl('input', 'chk-inline cmp-chk');
      chk.type = 'checkbox';
      chk.value = h.asset_id;
      chk.addEventListener('click', (e) => e.stopPropagation());
      left.appendChild(chk);
      left.appendChild(makeEl('span', 'kind', h.kind));
      left.appendChild(makeEl('span', 'title', h.template_family || h.title));
      head.appendChild(left);
      const s11v = h.metrics && h.metrics.s11_db !== undefined ? fmtNum(h.metrics.s11_db, 2) : '-';
      const margin = h.spec_check && h.spec_check.s11_margin_db !== undefined ? fmtNum(h.spec_check.s11_margin_db, 2) : '-';
      head.appendChild(makeEl('span', 'scores', `${h.fidelity_tier || '-'} · s11=${s11v} dB · margin=${margin} dB`));
      el.appendChild(head);
      const src = (h.files || []).map((f) => `${f.root}:${f.path}`).join(' | ');
      el.appendChild(makeEl('div', 'src', `${src}  id=${h.asset_id}`));
      el.appendChild(makeEl('div', 'snip', JSON.stringify(h.params || {})));
      el.addEventListener('click', () => openAsset(h.asset_id));
      fBody.appendChild(el);
    }
  }

  async function doCompare() {
    const ids = Array.from(document.querySelectorAll('.cmp-chk:checked')).map((c) => c.value);
    if (ids.length < 2) {
      fMeta.textContent = t('find.needTwo');
      return;
    }
    const { data } = await api.compare(ids.slice(0, 10));
    if (data.error) {
      fMeta.textContent = t('common.error', { msg: data.error });
      return;
    }
    fBody.querySelectorAll('.compare-result-card').forEach((n) => n.remove());
    const card = makeEl('div', 'rf-card compare-result-card');
    card.appendChild(makeEl('h4', '', t('find.cmpTitle', { n: data.n_assets, tpl: data.shared_template_family || 'mixed' })));
    const vp = Object.entries(data.varying_params || {});
    if (vp.length) {
      const tbl = makeEl('table');
      const thead = makeEl('thead');
      const hr = makeEl('tr');
      ['Param', 'Values', 'Delta'].forEach((h) => hr.appendChild(makeEl('th', '', h)));
      thead.appendChild(hr);
      tbl.appendChild(thead);
      const tbody = makeEl('tbody');
      for (const [k, v] of vp) {
        const tr = makeEl('tr');
        tr.appendChild(makeEl('td', '', k));
        tr.appendChild(makeEl('td', 'num', (v.values || []).join(', ')));
        tr.appendChild(makeEl('td', 'num', fmtNum(v.delta, 4)));
        tbody.appendChild(tr);
      }
      tbl.appendChild(tbody);
      card.appendChild(tbl);
    }
    const trends = data.empirical_deltas || [];
    if (trends.length) {
      card.appendChild(makeEl('h4', '', t('find.cmpTrends')));
      for (const x of trends.slice(0, 6)) {
        const val = x.pearson_r !== undefined ? `r=${fmtNum(x.pearson_r, 3)}` : `slope=${fmtNum(x.slope, 3)}`;
        card.appendChild(makeEl('div', 'src', `${x.param} → ${x.metric}: ${val}`));
      }
    }
    fBody.prepend(card);
  }

  document.getElementById('btnFind').addEventListener('click', doFind);
  btnCmp.addEventListener('click', doCompare);
}
