// Loop Bench v8.0 Workbench Bootstrap: theme, i18n, shortcuts, Ctrl+K palette, views.

import { api } from './api.js';
import { initGuide, isGuideOpen, renderGlossary, renderGuide } from './guide.js';
import { applyDomTranslations, getLang, setLang, t } from './i18n.js';
import { clearEl, loadPref, makeEl, savePref, state } from './state.js';
import { initAntennaView } from './view_antenna.js';
import { initCaseView } from './view_case.js';
import { initChartsView } from './view_charts.js';
import { initDesignView } from './view_design.js';
import { initGraphView } from './view_graph.js';
import { initLabView } from './view_lab.js';
import { initSearchView } from './view_search.js';
import { initVerifyView } from './view_verify.js';

const TAB_ORDER = ['search', 'case', 'design', 'charts', 'verify', 'graph', 'antenna', 'lab'];

let chartsCtrl = null;
let searchCtrl = null;
let caseCtrl = null;
let verifyCtrl = null;
let graphCtrl = null;
let antennaCtrl = null;
let labCtrl = null;

function switchTab(name) {
  state.activeTab = name;
  document.querySelectorAll('.nav-tab').forEach((b) => {
    b.classList.toggle('active', b.getAttribute('data-tab') === name);
  });
  document.querySelectorAll('.pane').forEach((p) => {
    p.classList.toggle('active', p.id === `pane-${name}`);
  });
}

function applyTheme(theme) {
  const next = theme === 'light' ? 'light' : 'dark';
  state.theme = next;
  document.documentElement.dataset.theme = next;
  savePref('dkb-theme', next);
  document.querySelectorAll('[data-set-theme]').forEach((btn) => {
    btn.classList.toggle('active', btn.getAttribute('data-set-theme') === next);
  });
  if (chartsCtrl) chartsCtrl.redrawChartsForTheme();
  if (antennaCtrl) antennaCtrl.rerender();
  if (labCtrl) labCtrl.rerender();
}

function updateStatusText() {
  const d = state.status;
  if (!d) return;
  const statsEl = document.getElementById('stats');
  const roots = (d.roots || []).map((r) => r.name).join(', ') || '-';
  statsEl.textContent = t('status.summary', {
    files: Number(d.files || 0).toLocaleString(),
    assets: Number(d.assets || 0).toLocaleString(),
    roots,
  });
  const enc = (d.models && d.models.vector_encoder) || 'off';
  const rr = (d.models && d.models.reranker) || 'off';
  const exp = d.search && d.search.query_expansion ? 'on' : 'off';
  document.getElementById('models').textContent = `enc:${enc} | rr:${rr} | exp:${exp}`;
}

function applyLanguage(lang) {
  const next = setLang(lang);
  state.lang = next;
  document.documentElement.lang = next === 'en' ? 'en' : 'zh-CN';
  savePref('dkb-lang', next);
  document.querySelectorAll('[data-set-lang]').forEach((btn) => {
    btn.classList.toggle('active', btn.getAttribute('data-set-lang') === next);
  });
  applyDomTranslations(document);
  updateStatusText();
  renderGlossary();
  if (isGuideOpen()) renderGuide();
  if (caseCtrl) caseCtrl.rerender();
  if (chartsCtrl) chartsCtrl.redrawChartsForTheme();
  if (graphCtrl) graphCtrl.rerender();
  if (antennaCtrl) antennaCtrl.rerender();
  if (labCtrl) labCtrl.rerender();
}

async function openAsset(id) {
  state.activeAssetId = id;
  const { ok, status, data } = await api.asset(id);
  const dlg = document.getElementById('dlg');
  if (!ok || !data || data.error) {
    const msg = (data && data.error) || `HTTP ${status}`;
    document.getElementById('dlgTitle').textContent = t('common.error', { msg });
    document.getElementById('dlgSrc').textContent = `id=${id}`;
    document.getElementById('dlgText').textContent = msg;
    document.getElementById('dlgFields').textContent = '{}';
    dlg.showModal();
    return;
  }
  document.getElementById('dlgTitle').textContent = `[${data.kind}] ${data.title}`;
  const files = (data.files || []).map((f) => `${f.root}:${f.rel_path || f.path || ''}`).join(' | ');
  document.getElementById('dlgSrc').textContent = `${files}${data.locator ? ` (${data.locator})` : ''}  id=${data.asset_id}`;
  document.getElementById('dlgText').textContent = data.text || '(empty)';
  document.getElementById('dlgFields').textContent = JSON.stringify(data.fields || {}, null, 2);
  dlg.showModal();
}

function verifyCitations(citations) {
  switchTab('verify');
  if (verifyCtrl) verifyCtrl.loadAndVerify(citations);
}

// ---- Command Palette (Ctrl+K)
function initCommandPalette() {
  const dlg = document.getElementById('cmdDlg');
  const input = document.getElementById('cmdInput');
  const listEl = document.getElementById('cmdList');
  let items = [];
  let activeIdx = 0;
  let timer = null;

  function renderList() {
    clearEl(listEl);
    items.forEach((it, i) => {
      const btn = makeEl('button', 'cmd-item' + (i === activeIdx ? ' selected' : ''));
      btn.type = 'button';
      btn.appendChild(makeEl('span', '', it.label));
      btn.appendChild(makeEl('span', 'cmd-item-sub', it.sub));
      btn.addEventListener('click', () => {
        dlg.close();
        it.action();
      });
      listEl.appendChild(btn);
    });
  }

  async function refresh(query) {
    const q = query.trim().toLowerCase();
    const viewItems = TAB_ORDER.map((tab, idx) => ({
      label: t(`tab.${tab}`),
      sub: `${t('cmd.viewsGroup')} · ${idx}`,
      action: () => switchTab(tab),
    })).filter((it) => !q || it.label.toLowerCase().includes(q));

    const tplItems = state.templates
      .filter((tpl) => !q || tpl.toLowerCase().includes(q))
      .slice(0, 8)
      .map((tpl) => ({
        label: tpl,
        sub: t('cmd.tplGroup'),
        action: () => {
          switchTab('case');
          if (caseCtrl) caseCtrl.loadCase(tpl);
        },
      }));

    items = viewItems.concat(tplItems);
    activeIdx = 0;
    renderList();

    if (q.length >= 2) {
      const { data } = await api.search({ q: query.trim(), mode: 'word', limit: '6' });
      const assetItems = (data.hits || []).map((h) => ({
        label: `[${h.kind}] ${h.title}`,
        sub: t('cmd.assetGroup'),
        action: () => openAsset(h.asset_id),
      }));
      if (dlg.open && input.value.trim().toLowerCase() === q) {
        items = viewItems.concat(tplItems, assetItems);
        activeIdx = 0;
        renderList();
      }
    }
  }

  function openPalette() {
    input.value = '';
    dlg.showModal();
    refresh('');
    input.focus();
  }

  document.getElementById('btnCmdPalette').addEventListener('click', openPalette);
  document.getElementById('cmdClose').addEventListener('click', () => dlg.close());
  input.addEventListener('input', () => {
    clearTimeout(timer);
    timer = setTimeout(() => refresh(input.value), 120);
  });
  input.addEventListener('keydown', (e) => {
    if (e.key === 'ArrowDown') {
      e.preventDefault();
      if (items.length) activeIdx = (activeIdx + 1) % items.length;
      renderList();
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      if (items.length) activeIdx = (activeIdx - 1 + items.length) % items.length;
      renderList();
    } else if (e.key === 'Enter' && items[activeIdx]) {
      e.preventDefault();
      const chosen = items[activeIdx];
      dlg.close();
      chosen.action();
    }
  });

  return { openPalette };
}

function populateTemplateSelects(templates) {
  for (const id of ['caseTpl', 'pTpl', 'paTpl', 'antDimTpl', 'antBiasTpl', 'antHgTpl', 'labTpl']) {
    const sel = document.getElementById(id);
    if (!sel) continue;
    while (sel.options.length > 1) sel.remove(1);
    for (const tpl of templates) {
      const opt = makeEl('option', '', tpl);
      opt.value = tpl;
      sel.appendChild(opt);
    }
  }
}

async function loadInitialStatus() {
  const { ok, data } = await api.status();
  if (!ok || !data) return;
  state.status = data;
  state.demoFallback = Boolean(data.demo_fallback);
  state.templates = Array.isArray(data.templates) ? data.templates : [];

  document.getElementById('demoBadge').classList.toggle('hidden', !state.demoFallback);
  document.getElementById('demoBanner').classList.toggle('hidden', !state.demoFallback);

  populateTemplateSelects(state.templates);
  updateStatusText();

  if (state.templates.length) {
    for (const id of ['caseTpl', 'pTpl', 'paTpl', 'antDimTpl', 'antBiasTpl', 'antHgTpl', 'labTpl']) {
      const el = document.getElementById(id);
      if (el) el.value = state.templates[0];
    }
    if (chartsCtrl) chartsCtrl.loadPaMetrics();
  }
  if (antennaCtrl) antennaCtrl.loadInitial();
  if (labCtrl) labCtrl.loadInitial();
}

function bootstrap() {
  const savedTheme = loadPref('dkb-theme', 'dark');
  const savedLang = loadPref('dkb-lang', getLang());

  searchCtrl = initSearchView({ openAsset });
  caseCtrl = initCaseView({ openAsset, verifyCitations });
  initDesignView({ openAsset, verifyCitations });
  chartsCtrl = initChartsView({ openAsset });
  verifyCtrl = initVerifyView({ openAsset });
  graphCtrl = initGraphView({ openAsset });
  antennaCtrl = initAntennaView({ openAsset });
  labCtrl = initLabView({ openAsset });

  function runSampleSearch() {
    switchTab('search');
    const qEl = document.getElementById('q');
    if (qEl) qEl.value = 'isolation resistor';
    if (searchCtrl) searchCtrl.doSearch();
  }
  function runSampleCase() {
    switchTab('case');
    const tpl = state.templates[0] || 'wilkinson_power_divider';
    if (caseCtrl) caseCtrl.loadCase(tpl);
  }
  function runSampleCurves() {
    switchTab('charts');
    document.querySelector('[data-charttab="curves"]')?.click();
    document.getElementById('btnCurveList')?.click();
  }
  function wireModalDialog(dlg, closeBtn) {
    if (!dlg) return;
    if (closeBtn) {
      closeBtn.addEventListener('click', (e) => {
        e.preventDefault();
        e.stopPropagation();
        if (dlg.open) dlg.close();
      });
    }
    dlg.addEventListener('click', (e) => {
      if (!dlg.open || e.target !== dlg) return;
      const rect = dlg.getBoundingClientRect();
      const inside = (
        e.clientX >= rect.left
        && e.clientX <= rect.right
        && e.clientY >= rect.top
        && e.clientY <= rect.bottom
      );
      if (!inside) {
        e.preventDefault();
        e.stopPropagation();
        dlg.close();
      }
    });
    dlg.addEventListener('close', () => {
      if (document.activeElement && dlg.contains(document.activeElement)) {
        document.activeElement.blur();
      }
    });
  }

  function openGlossaryModal() {
    const guideLayer = document.getElementById('guideLayer');
    if (guideLayer && !guideLayer.classList.contains('hidden')) {
      guideLayer.classList.add('hidden');
    }
    renderGlossary();
    const gloss = document.getElementById('gloss');
    if (gloss && !gloss.open) gloss.showModal();
  }

  document.getElementById('qsTrySearch')?.addEventListener('click', runSampleSearch);
  document.getElementById('qsTryCase')?.addEventListener('click', runSampleCase);
  document.getElementById('qsTryCurves')?.addEventListener('click', runSampleCurves);
  document.getElementById('qsTryGraph')?.addEventListener('click', () => switchTab('graph'));

  initGuide({
    switchTab,
    trySearch: runSampleSearch,
    tryCase: runSampleCase,
    tryCurves: runSampleCurves,
    tryGraph: () => switchTab('graph'),
    tryLab: () => switchTab('lab'),
    tryGlossary: openGlossaryModal,
  });
  const palette = initCommandPalette();

  document.querySelectorAll('.nav-tab').forEach((btn) => {
    btn.addEventListener('click', () => switchTab(btn.getAttribute('data-tab')));
  });
  document.querySelectorAll('[data-set-theme]').forEach((btn) => {
    btn.addEventListener('click', () => applyTheme(btn.getAttribute('data-set-theme')));
  });
  document.querySelectorAll('[data-set-lang]').forEach((btn) => {
    btn.addEventListener('click', () => applyLanguage(btn.getAttribute('data-set-lang')));
  });

  wireModalDialog(document.getElementById('dlg'), document.getElementById('dlgClose'));
  wireModalDialog(document.getElementById('cmdDlg'), document.getElementById('cmdClose'));
  wireModalDialog(document.getElementById('gloss'), document.getElementById('glossClose'));
  const dlgGraphBtn = document.getElementById('dlgExploreGraph');
  if (dlgGraphBtn) {
    dlgGraphBtn.addEventListener('click', () => {
      const aid = state.activeAssetId;
      document.getElementById('dlg').close();
      if (aid) {
        switchTab('graph');
        if (graphCtrl) graphCtrl.loadGraph(aid);
      }
    });
  }
  document.getElementById('btnGloss').addEventListener('click', (e) => {
    e.preventDefault();
    e.stopPropagation();
    openGlossaryModal();
  });

  // Global keyboard shortcuts: 0-7 switch views, t toggles theme, Ctrl+K opens palette
  document.addEventListener('keydown', (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
      e.preventDefault();
      palette.openPalette();
      return;
    }
    if (isGuideOpen()) return;
    const tag = (e.target && e.target.tagName) ? e.target.tagName.toLowerCase() : '';
    const typing = tag === 'input' || tag === 'textarea' || tag === 'select';
    if (typing || e.ctrlKey || e.metaKey || e.altKey) return;
    if (e.key >= '0' && e.key <= '7') {
      const idx = Number(e.key);
      if (TAB_ORDER[idx]) switchTab(TAB_ORDER[idx]);
    } else if (e.key.toLowerCase() === 't') {
      applyTheme(state.theme === 'dark' ? 'light' : 'dark');
    }
  });

  applyTheme(savedTheme);
  applyLanguage(savedLang);
  loadInitialStatus();
}

bootstrap();
