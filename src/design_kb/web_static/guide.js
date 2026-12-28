// Interactive 6-step Spotlight Walkthrough and 12-term Bilingual Glossary.

import { t } from './i18n.js';
import { clearEl, makeEl } from './state.js';

let stepIndex = 0;
let active = false;
let callbacks = {};
let resizeTimer = null;

function stepSpecs() {
  return [
    {
      titleKey: 'guide.s1Title',
      bodyKey: 'guide.s1Body',
      tab: 'search',
      target: '#pane-search .toolbar-card',
      tryAction: () => callbacks.trySearch?.(),
    },
    {
      titleKey: 'guide.s2Title',
      bodyKey: 'guide.s2Body',
      tab: 'design',
      target: '#pane-design .sub-tabs',
      tryAction: () => callbacks.tryDesign?.(),
    },
    {
      titleKey: 'guide.s3Title',
      bodyKey: 'guide.s3Body',
      tab: 'charts',
      target: '#pane-charts .sub-tabs',
      tryAction: () => callbacks.tryCurves?.(),
    },
    {
      titleKey: 'guide.s4Title',
      bodyKey: 'guide.s4Body',
      tab: 'graph',
      target: '#pane-graph .toolbar-card',
      tryAction: () => callbacks.tryGraph?.(),
    },
    {
      titleKey: 'guide.s5Title',
      bodyKey: 'guide.s5Body',
      tab: 'lab',
      target: '#pane-lab .toolbar-card',
      tryAction: () => callbacks.tryLab?.(),
    },
    {
      titleKey: 'guide.s6Title',
      bodyKey: 'guide.s6Body',
      tab: null,
      target: '.head-controls',
      tryAction: () => callbacks.tryGlossary?.(),
    },
  ];
}

function positionSpotlight(spec) {
  const ring = document.getElementById('guideRing');
  const card = document.getElementById('guideCard');
  if (!ring || !card) return;

  const targetEl = spec.target ? document.querySelector(spec.target) : null;
  const vw = window.innerWidth;
  const vh = window.innerHeight;
  const pad = 6;

  if (!targetEl) {
    ring.classList.add('hidden');
    card.style.left = `${Math.max(16, (vw - Math.min(440, vw - 32)) / 2)}px`;
    card.style.top = `${Math.max(24, vh * 0.25)}px`;
    return;
  }

  targetEl.scrollIntoView({ behavior: 'auto', block: 'nearest' });
  const rect = targetEl.getBoundingClientRect();
  const visible = rect.width > 0 && rect.height > 0;
  if (!visible) {
    ring.classList.add('hidden');
    card.style.left = `${Math.max(16, (vw - Math.min(440, vw - 32)) / 2)}px`;
    card.style.top = `${Math.max(24, vh * 0.25)}px`;
    return;
  }

  ring.classList.remove('hidden');
  const rx = Math.max(4, rect.left - pad);
  const ry = Math.max(4, rect.top - pad);
  const rw = Math.min(vw - rx - 4, rect.width + pad * 2);
  const rh = Math.min(vh - ry - 4, rect.height + pad * 2);
  ring.style.left = `${rx}px`;
  ring.style.top = `${ry}px`;
  ring.style.width = `${Math.max(24, rw)}px`;
  ring.style.height = `${Math.max(24, rh)}px`;

  const cw = Math.min(440, vw - 24);
  const ch = card.offsetHeight || 220;
  let left = rect.left;
  if (left + cw > vw - 12) left = vw - cw - 12;
  if (left < 12) left = 12;

  let top = rect.bottom + 14;
  if (top + ch > vh - 12) {
    const above = rect.top - ch - 14;
    top = above >= 12 ? above : Math.max(12, vh - ch - 12);
  }
  card.style.width = `${cw}px`;
  card.style.left = `${left}px`;
  card.style.top = `${top}px`;
}

export function isGuideOpen() {
  return active;
}

export function closeGuide() {
  active = false;
  const layer = document.getElementById('guideLayer');
  if (layer) layer.classList.add('hidden');
}

export function renderGuide() {
  const layer = document.getElementById('guideLayer');
  if (!layer || !active) return;

  const specs = stepSpecs();
  if (stepIndex < 0) stepIndex = 0;
  if (stepIndex >= specs.length) stepIndex = specs.length - 1;
  const cur = specs[stepIndex];

  if (cur.tab && typeof callbacks.switchTab === 'function') {
    callbacks.switchTab(cur.tab);
  }

  const titleEl = document.getElementById('guideTitle');
  const bodyEl = document.getElementById('guideBody');
  const progEl = document.getElementById('guideProgress');
  const barEl = document.getElementById('guideProgressBar');
  const dotsEl = document.getElementById('guideDots');
  const prevBtn = document.getElementById('guidePrev');
  const nextBtn = document.getElementById('guideNext');
  const tryBtn = document.getElementById('guideTry');
  const skipBtn = document.getElementById('guideSkip');
  const escEl = document.getElementById('guideEscHint');

  if (titleEl) titleEl.textContent = t(cur.titleKey);
  if (bodyEl) bodyEl.textContent = t(cur.bodyKey);
  if (progEl) progEl.textContent = t('guide.stepLabel', { cur: stepIndex + 1, total: specs.length });
  if (barEl) barEl.style.width = `${Math.round(((stepIndex + 1) / specs.length) * 100)}%`;
  if (prevBtn) {
    prevBtn.textContent = t('guide.prev');
    prevBtn.disabled = stepIndex === 0;
  }
  if (nextBtn) {
    nextBtn.textContent = stepIndex === specs.length - 1 ? t('guide.done') : t('guide.next');
  }
  if (tryBtn) tryBtn.textContent = t('guide.tryIt');
  if (skipBtn) skipBtn.textContent = t('guide.skip');
  if (escEl) escEl.textContent = t('guide.escHint');

  if (dotsEl) {
    clearEl(dotsEl);
    specs.forEach((_, idx) => {
      const dot = makeEl('button', 'guide-dot' + (idx === stepIndex ? ' active' : (idx < stepIndex ? ' done' : '')));
      dot.type = 'button';
      dot.setAttribute('aria-label', t('guide.stepLabel', { cur: idx + 1, total: specs.length }));
      dot.addEventListener('click', () => {
        stepIndex = idx;
        renderGuide();
      });
      dotsEl.appendChild(dot);
    });
  }

  requestAnimationFrame(() => positionSpotlight(cur));
}

export function openGuide(startIndex = 0) {
  stepIndex = Math.max(0, Math.min(startIndex, stepSpecs().length - 1));
  active = true;
  const layer = document.getElementById('guideLayer');
  if (layer) layer.classList.remove('hidden');
  renderGuide();
}

export function initGuide(opts = {}) {
  callbacks = opts;
  const openBtn = document.getElementById('btnGuide');
  const closeBtn = document.getElementById('guideClose');
  const skipBtn = document.getElementById('guideSkip');
  const prevBtn = document.getElementById('guidePrev');
  const nextBtn = document.getElementById('guideNext');
  const tryBtn = document.getElementById('guideTry');
  const backdrop = document.getElementById('guideBackdrop');

  if (openBtn) openBtn.addEventListener('click', () => openGuide(0));
  if (closeBtn) closeBtn.addEventListener('click', closeGuide);
  if (skipBtn) skipBtn.addEventListener('click', closeGuide);
  if (backdrop) backdrop.addEventListener('click', closeGuide);

  if (prevBtn) {
    prevBtn.addEventListener('click', () => {
      if (stepIndex > 0) {
        stepIndex -= 1;
        renderGuide();
      }
    });
  }
  if (nextBtn) {
    nextBtn.addEventListener('click', () => {
      const specs = stepSpecs();
      if (stepIndex < specs.length - 1) {
        stepIndex += 1;
        renderGuide();
      } else {
        closeGuide();
      }
    });
  }
  if (tryBtn) {
    tryBtn.addEventListener('click', () => {
      const cur = stepSpecs()[stepIndex];
      closeGuide();
      if (cur && typeof cur.tryAction === 'function') {
        cur.tryAction();
      }
    });
  }

  document.addEventListener('keydown', (e) => {
    if (!active) return;
    if (e.key === 'Escape') {
      e.preventDefault();
      closeGuide();
    } else if (e.key === 'ArrowRight') {
      e.preventDefault();
      const specs = stepSpecs();
      if (stepIndex < specs.length - 1) {
        stepIndex += 1;
        renderGuide();
      } else {
        closeGuide();
      }
    } else if (e.key === 'ArrowLeft') {
      e.preventDefault();
      if (stepIndex > 0) {
        stepIndex -= 1;
        renderGuide();
      }
    }
  });

  window.addEventListener('resize', () => {
    if (!active) return;
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(() => {
      const cur = stepSpecs()[stepIndex];
      if (cur) positionSpotlight(cur);
    }, 60);
  });
}

export function renderGlossary() {
  const body = document.getElementById('glossBody');
  if (!body) return;
  clearEl(body);
  const dl = makeEl('dl');
  for (let i = 1; i <= 14; i += 1) {
    dl.appendChild(makeEl('dt', '', t(`gloss.item${i}Term`)));
    dl.appendChild(makeEl('dd', '', t(`gloss.item${i}Def`)));
  }
  body.appendChild(dl);
}
