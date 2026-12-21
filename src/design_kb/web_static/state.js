// Centralized workbench state and safe localStorage persistence.

export const state = {
  theme: 'dark',
  lang: 'zh',
  activeTab: 'search',
  activeDesignSub: 'prior',
  activeChartSub: 'curves',
  demoFallback: false,
  status: null,
  templates: [],
  lastCitations: [],
  lastCaseCitations: [],
  lastCurvesData: null,
  lastParetoData: null,
  lastCaseData: null,
  lastAccelData: null,
  lastJacobianData: null,
  lastConsolidateData: null,
  lastCompareCurvesData: null,
  lastHygieneData: null,
  lastHygieneAssetId: null,
  lastHygienePortMap: '12_34',
  lastRobustnessData: null,
  lastWfFeatures: null,
  lastWfAssetId: null,
  lastGraphData: null,
  lastAntennaList: null,
  lastAntennaDetail: null,
  lastDimensionless: null,
  lastFidelityBias: null,
  lastHypergraphImpact: null,
  lastPerfStats: null,
  activeAssetId: null,
  smithOptions: { showQ: false, showAdmittance: false },
};

export function loadPref(key, fallback) {
  try {
    const val = localStorage.getItem(key);
    return val || fallback;
  } catch {
    return fallback;
  }
}

export function savePref(key, value) {
  try {
    localStorage.setItem(key, value);
  } catch {
    // ignore storage errors in restricted contexts
  }
}

export function esc(value) {
  return String(value === null || value === undefined ? '' : value)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

export function fmtNum(value, digits = 3) {
  if (value === null || value === undefined || typeof value === 'boolean') return '-';
  const num = Number(value);
  if (!Number.isFinite(num)) return '-';
  return Number.isInteger(num) ? String(num) : num.toFixed(digits);
}

export function clearEl(el) {
  while (el.firstChild) el.removeChild(el.firstChild);
}

export function makeEl(tag, className, text) {
  const el = document.createElement(tag);
  if (className) el.className = className;
  if (text !== undefined && text !== null) el.textContent = String(text);
  return el;
}

export function renderEmpty(container, message) {
  clearEl(container);
  const box = makeEl('div', 'empty');
  box.textContent = message;
  container.appendChild(box);
}
