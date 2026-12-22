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
        : (rec.verification_basis || []).join(', ');
      left.appendChild(makeEl('span', 'badge-ok', badge || 'DERIVED'));
      left.appendChild(makeEl('span', 'title', rec.template_family || '-'));
      head.appendChild(left);
      const meta = rec.margin_delta !== undefined && rec.margin_delta !== null
        ? `Δ=${rec.margin_delta}`
        : ((rec.source_asset_ids || []).slice(0, 3).join(', '));
      head.appendChild(makeEl('span', 'scores', meta));
      card.appendChild(head);
      const preview = data.format === 'dpo'
        ? `${rec.prompt || ''}\n---\nCHOSEN: ${rec.chosen || ''}\n---\nREJECTED: ${rec.rejected || ''}`
        : ((rec.messages || [])[2]?.content || '');
      card.appendChild(makeEl('div', 'snip', preview));
      const firstId = (rec.source_asset_ids || [])[0];
      if (firstId) card.addEventListener('click', () => openAsset(firstId));
      trajBodyEl.appendChild(card);
    }
  }

  if (trajBtnEl) {
    trajBtnEl.addEventListener('click', runTrajPreview);
  }

  return { runVerify, loadAndVerify, runTrajPreview };
}
