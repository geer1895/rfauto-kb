// View 0: Search & Context Pack.

import { api } from './api.js';
import { t } from './i18n.js';
import { clearEl, makeEl, renderEmpty } from './state.js';

function fmtScores(h) {
  const parts = [];
  if (h.coverage !== null && h.coverage !== undefined) parts.push(`cov ${(h.coverage * 100).toFixed(0)}%`);
  if (h.similarity !== undefined) parts.push(`sim ${Number(h.similarity).toFixed(3)}`);
  if (h.rerank_score !== undefined) parts.push(`rr ${Number(h.rerank_score).toFixed(3)}`);
  if (h.retrieval_mode) parts.push(h.retrieval_mode);
  return parts.join(' · ');
}

export function initSearchView({ openAsset }) {
  const qEl = document.getElementById('q');
  const modeEl = document.getElementById('mode');
  const kindEl = document.getElementById('kind');
  const rootEl = document.getElementById('root');
  const fedEl = document.getElementById('chkFederated');
  const metaEl = document.getElementById('meta');
  const resEl = document.getElementById('results');

  async function doSearch() {
    const params = { q: qEl.value.trim(), mode: modeEl.value, limit: '20' };
    if (kindEl.value.trim()) params.kind = kindEl.value.trim();
    if (rootEl.value.trim()) params.root = rootEl.value.trim();
    if (fedEl && fedEl.checked) params.federated = '1';
    metaEl.textContent = t('common.loading');
    const t0 = performance.now();
    const { data } = await api.search(params);
    const ms = (performance.now() - t0).toFixed(0);
    if (data.error) {
      metaEl.textContent = t('common.error', { msg: data.error });
      return;
    }
    const hits = data.hits || [];
    const stageSuffix = data.fts_stage ? ` · ${t('search.ftsStage')}: ${data.fts_stage}` : '';
    const fedSuffix = data.federated ? ` · ${t('search.federated')}` : '';
    metaEl.textContent = t('search.metaHits', { total: (data.total || 0).toLocaleString(), shown: hits.length, ms }) + stageSuffix + fedSuffix;
    clearEl(resEl);
    if (!hits.length) {
      renderEmpty(resEl, t('search.empty'));
      return;
    }
    for (const h of hits) {
      const card = makeEl('div', 'hit');
      const head = makeEl('div', 'hit-head');
      const left = makeEl('div', 'hit-left');
      left.appendChild(makeEl('span', 'kind', h.kind));
      if (data.federated || h.library_alias) {
        const isPrimary = !h.library_alias || h.library_alias === 'primary';
        const libLabel = isPrimary ? t('search.libPrimary') : h.library_alias;
        left.appendChild(makeEl('span', isPrimary ? 'pill lib-pill' : 'pill lib-pill lib-pill-attached', libLabel));
      }
      left.appendChild(makeEl('span', 'title', h.title));
      head.appendChild(left);
      head.appendChild(makeEl('span', 'scores', fmtScores(h)));
      card.appendChild(head);
      const src = (h.files || []).map((f) => `${f.root}:${f.path}`).join(' | ');
      card.appendChild(makeEl('div', 'src', `${src}  ${h.locator || ''}  id=${h.asset_id}`));
      card.appendChild(makeEl('div', 'snip', h.snippet || ''));
      card.addEventListener('click', () => openAsset(h.asset_id));
      resEl.appendChild(card);
    }
  }

  async function doContext() {
    const q = qEl.value.trim();
    if (!q) {
      metaEl.textContent = t('search.metaNeedQuery');
      return;
    }
    metaEl.textContent = t('common.loading');
    const t0 = performance.now();
    const { data } = await api.context(q);
    const ms = (performance.now() - t0).toFixed(0);
    if (data.error) {
      metaEl.textContent = t('common.error', { msg: data.error });
      return;
    }
    const items = data.items || [];
    metaEl.textContent = t('search.metaContext', {
      summary: (data.facets && data.facets.summary) || '-',
      count: items.length,
      ms,
    });
    clearEl(resEl);
    if (!items.length) {
      renderEmpty(resEl, t('search.empty'));
      return;
    }
    for (const it of items) {
      const s = it.source || {};
      const card = makeEl('div', 'hit');
      const head = makeEl('div', 'hit-head');
      const left = makeEl('div', 'hit-left');
      left.appendChild(makeEl('span', 'kind', it.kind));
      left.appendChild(makeEl('span', 'title', it.title));
      head.appendChild(left);
      head.appendChild(makeEl('span', 'scores', `score ${it.score}`));
      card.appendChild(head);
      card.appendChild(makeEl('div', 'src', `${s.root || '?'}:${s.path || '?'}  ${s.locator || ''}  id=${s.asset_id || ''}`));
      card.appendChild(makeEl('div', 'snip', it.text || ''));
      if (s.asset_id) card.addEventListener('click', () => openAsset(s.asset_id));
      resEl.appendChild(card);
    }
  }

  document.getElementById('btnSearch').addEventListener('click', doSearch);
  document.getElementById('btnCtx').addEventListener('click', doContext);
  qEl.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') doSearch();
  });

  document.querySelectorAll('#kindChips .chip').forEach((chip) => {
    chip.addEventListener('click', () => {
      document.querySelectorAll('#kindChips .chip').forEach((c) => c.classList.remove('active'));
      chip.classList.add('active');
      kindEl.value = chip.getAttribute('data-kind') || '';
      if (qEl.value.trim() || kindEl.value) doSearch();
    });
  });

  return { doSearch };
}
