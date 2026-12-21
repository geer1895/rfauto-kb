// Interactive 3-step Quick Guide modal and Glossary renderer.

import { t } from './i18n.js';
import { clearEl, makeEl } from './state.js';

let stepIndex = 0;

function steps() {
  return [
    { title: t('guide.s1Title'), body: t('guide.s1Body') },
    { title: t('guide.s2Title'), body: t('guide.s2Body') },
    { title: t('guide.s3Title'), body: t('guide.s3Body') },
  ];
}

export function renderGuide() {
  const list = steps();
  const stepsEl = document.getElementById('guideSteps');
  const bodyEl = document.getElementById('guideBody');
  const progEl = document.getElementById('guideProgress');
  const prevBtn = document.getElementById('guidePrev');
  const nextBtn = document.getElementById('guideNext');
  if (!stepsEl || !bodyEl) return;

  clearEl(stepsEl);
  list.forEach((s, i) => {
    const pill = makeEl('button', 'guide-step-pill' + (i === stepIndex ? ' active' : ''), s.title);
    pill.type = 'button';
    pill.addEventListener('click', () => {
      stepIndex = i;
      renderGuide();
    });
    stepsEl.appendChild(pill);
  });

  clearEl(bodyEl);
  const cur = list[stepIndex];
  bodyEl.appendChild(makeEl('h4', '', cur.title));
  bodyEl.appendChild(makeEl('p', '', cur.body));

  if (progEl) progEl.textContent = t('guide.stepLabel', { cur: stepIndex + 1, total: list.length });
  if (prevBtn) prevBtn.disabled = stepIndex === 0;
  if (nextBtn) nextBtn.textContent = stepIndex === list.length - 1 ? t('guide.done') : t('guide.next');
}

export function initGuide() {
  const dlg = document.getElementById('guideDlg');
  const openBtn = document.getElementById('btnGuide');
  const closeBtn = document.getElementById('guideClose');
  const prevBtn = document.getElementById('guidePrev');
  const nextBtn = document.getElementById('guideNext');
  if (openBtn && dlg) {
    openBtn.addEventListener('click', () => {
      stepIndex = 0;
      renderGuide();
      dlg.showModal();
    });
  }
  if (closeBtn && dlg) closeBtn.addEventListener('click', () => dlg.close());
  if (prevBtn) {
    prevBtn.addEventListener('click', () => {
      if (stepIndex > 0) {
        stepIndex -= 1;
        renderGuide();
      }
    });
  }
  if (nextBtn && dlg) {
    nextBtn.addEventListener('click', () => {
      if (stepIndex < 2) {
        stepIndex += 1;
        renderGuide();
      } else {
        dlg.close();
      }
    });
  }
}

export function renderGlossary() {
  const body = document.getElementById('glossBody');
  if (!body) return;
  clearEl(body);
  const dl = makeEl('dl');
  for (let i = 1; i <= 6; i += 1) {
    dl.appendChild(makeEl('dt', '', t(`gloss.item${i}Term`)));
    dl.appendChild(makeEl('dd', '', t(`gloss.item${i}Def`)));
  }
  body.appendChild(dl);
}
