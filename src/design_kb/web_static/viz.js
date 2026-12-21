// Pure RF/Smith chart math helpers + CSP-safe inline SVG visualizations.
// Safe to import in Node.js (no top-level DOM/document access).

const SVG_NS = 'http://www.w3.org/2000/svg';
const DASH_PATTERNS = ['', '6 4', '2 3', '10 4 2 4'];

const DARK_TRACE_PALETTE = ['#2DD4BF', '#4D9DFF', '#F0A868', '#3DD68C', '#A99CFA', '#FF6B7A', '#F5B942', '#73B3FF'];
const LIGHT_TRACE_PALETTE = ['#0D9488', '#1565D8', '#9A5019', '#0B6E46', '#5F47C4', '#C62839', '#8A5A00', '#2B7AE8'];

// ---------------------------------------------------------------- pure math exports

export function clampGamma(re, im, maxR = 1.0) {
  const r = Number(re);
  const i = Number(im);
  if (!Number.isFinite(r) || !Number.isFinite(i)) {
    return { re: 0, im: 0, mag: 0, clamped: true };
  }
  const mag = Math.hypot(r, i);
  if (mag > maxR && mag > 0) {
    const scale = maxR / mag;
    return { re: r * scale, im: i * scale, mag: maxR, clamped: true };
  }
  return { re: r, im: i, mag, clamped: false };
}

export function gammaToImpedance(re, im, z0 = 50) {
  const gr = Number(re);
  const gi = Number(im);
  if (!Number.isFinite(gr) || !Number.isFinite(gi)) {
    return { r: NaN, x: NaN, zReal: NaN, zImag: NaN, open: false, short: false };
  }
  const denom = (1 - gr) * (1 - gr) + gi * gi;
  if (denom < 1e-12) {
    return { r: Infinity, x: 0, zReal: Infinity, zImag: 0, open: true, short: false };
  }
  if (Math.hypot(gr + 1, gi) < 1e-12) {
    return { r: 0, x: 0, zReal: 0, zImag: 0, open: false, short: true };
  }
  const normR = (1 - gr * gr - gi * gi) / denom;
  const normX = (2 * gi) / denom;
  // Clean floating point -0
  const r = Math.abs(normR) < 1e-12 ? 0 : normR;
  const x = Math.abs(normX) < 1e-12 ? 0 : normX;
  return {
    r,
    x,
    zReal: r * z0,
    zImag: x * z0,
    open: false,
    short: false,
  };
}

export function gammaToImpedanceAdmittance(re, im, z0 = 50) {
  const gr = Number(re);
  const gi = Number(im);
  const refZ = Number(z0) > 0 && Number.isFinite(Number(z0)) ? Number(z0) : 50;
  if (!Number.isFinite(gr) || !Number.isFinite(gi)) {
    return {
      re: NaN,
      im: NaN,
      mag: NaN,
      phaseDeg: NaN,
      s11Db: null,
      rlDb: null,
      vswr: Infinity,
      r: NaN,
      x: NaN,
      zReal: NaN,
      zImag: NaN,
      g: NaN,
      b: NaN,
      yRealMs: NaN,
      yImagMs: NaN,
      open: false,
      short: false,
    };
  }
  const cleanZero = (v) => (Math.abs(v) < 1e-12 ? 0 : v);
  const mag = Math.hypot(gr, gi);
  const phaseDeg = (Math.atan2(gi, gr) * 180) / Math.PI;
  const dbVal = mag > 0 ? cleanZero(20 * Math.log10(mag)) : null;
  const rlDb = mag > 0 ? cleanZero(-dbVal) : Infinity;
  const vswr = mag >= 1 - 1e-12 ? Infinity : (1 + mag) / (1 - mag);
  const y0Ms = 1000 / refZ;

  const zDenom = (1 - gr) * (1 - gr) + gi * gi;
  const yDenom = (1 + gr) * (1 + gr) + gi * gi;
  const isOpen = zDenom < 1e-12;
  const isShort = yDenom < 1e-12;

  let r;
  let x;
  let zReal;
  let zImag;
  if (isOpen) {
    r = Infinity;
    x = 0;
    zReal = Infinity;
    zImag = 0;
  } else if (isShort) {
    r = 0;
    x = 0;
    zReal = 0;
    zImag = 0;
  } else {
    r = cleanZero((1 - gr * gr - gi * gi) / zDenom);
    x = cleanZero((2 * gi) / zDenom);
    zReal = r * refZ;
    zImag = x * refZ;
  }

  let g;
  let b;
  let yRealMs;
  let yImagMs;
  if (isShort) {
    g = Infinity;
    b = 0;
    yRealMs = Infinity;
    yImagMs = 0;
  } else if (isOpen) {
    g = 0;
    b = 0;
    yRealMs = 0;
    yImagMs = 0;
  } else {
    g = cleanZero((1 - gr * gr - gi * gi) / yDenom);
    b = cleanZero((-2 * gi) / yDenom);
    yRealMs = g * y0Ms;
    yImagMs = b * y0Ms;
  }

  return {
    re: gr,
    im: gi,
    mag,
    phaseDeg: cleanZero(phaseDeg),
    s11Db: dbVal,
    rlDb,
    vswr,
    r,
    x,
    zReal,
    zImag,
    g,
    b,
    yRealMs,
    yImagMs,
    open: isOpen,
    short: isShort,
  };
}

export function gammaToVswr(re, im) {
  const mag = Math.hypot(Number(re), Number(im));
  if (!Number.isFinite(mag)) return Infinity;
  if (mag >= 1 - 1e-12) return Infinity;
  return (1 + mag) / (1 - mag);
}

export function s11Db(re, im) {
  const mag = Math.hypot(Number(re), Number(im));
  if (!Number.isFinite(mag) || mag <= 0) return null;
  return 20 * Math.log10(mag);
}

export function s11PhaseDeg(re, im) {
  return (Math.atan2(Number(im), Number(re)) * 180) / Math.PI;
}

export function smithToScreen(re, im, cx, cy, radius) {
  return {
    x: cx + re * radius,
    y: cy - im * radius,
  };
}

export function buildPairedTrace(xs, ys) {
  const outX = [];
  const outY = [];
  const n = Math.min(Array.isArray(xs) ? xs.length : 0, Array.isArray(ys) ? ys.length : 0);
  for (let i = 0; i < n; i += 1) {
    const xv = xs[i];
    const yv = ys[i];
    if (xv === null || xv === undefined || yv === null || yv === undefined || !Number.isFinite(Number(xv)) || !Number.isFinite(Number(yv))) {
      outX.push(null);
      outY.push(null);
    } else {
      outX.push(Number(xv));
      outY.push(Number(yv));
    }
  }
  return { xs: outX, ys: outY };
}

export function niceTicks(lo, hi, count = 6) {
  if (!Number.isFinite(lo) || !Number.isFinite(hi)) return [];
  if (lo === hi) return [Number(lo.toPrecision(10))];
  const span = hi - lo;
  const rawStep = span / Math.max(1, count);
  const mag = Math.pow(10, Math.floor(Math.log10(Math.abs(rawStep))));
  const err = rawStep / mag;
  const mult = err >= 7.5 ? 10 : err >= 3.5 ? 5 : err >= 1.5 ? 2 : 1;
  const step = stepClean(stepVal(mag, mult));
  const out = [];
  const start = Math.ceil(lo / step) * step;
  for (let v = start; v <= hi + step * 1e-9; v += step) {
    out.push(Number(v.toPrecision(10)));
  }
  return out.length ? out : [Number(lo.toPrecision(10))];
}

function stepVal(mag, mult) {
  return mag * mult;
}

function stepClean(v) {
  return v > 0 && Number.isFinite(v) ? v : 1;
}

export function downsamplePoints(pts, maxCount = 1200) {
  if (!Array.isArray(pts) || pts.length <= maxCount) return pts || [];
  const front = [];
  const rest = [];
  for (const pt of pts) {
    if (pt && pt.on_front) front.push(pt);
    else rest.push(pt);
  }
  const budget = Math.max(0, maxCount - front.length);
  if (budget === 0 || rest.length <= budget) return front.concat(rest.slice(0, budget));
  const stride = rest.length / budget;
  const sampled = [];
  for (let i = 0; i < budget; i += 1) {
    sampled.push(rest[Math.floor(i * stride)]);
  }
  return sampled.concat(front);
}

// ---------------------------------------------------------------- DOM helpers

function isLightTheme() {
  return typeof document !== 'undefined' && document.documentElement.dataset.theme === 'light';
}

function cssVar(name, fallback) {
  if (typeof document === 'undefined' || typeof getComputedStyle !== 'function') return fallback;
  const val = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  return val || fallback;
}

function palette() {
  return isLightTheme() ? LIGHT_TRACE_PALETTE : DARK_TRACE_PALETTE;
}

function colors() {
  return {
    plot: cssVar('--plot', '#070A10'),
    grid: cssVar('--grid', '#213044'),
    gridSoft: cssVar('--grid-soft', '#141E2D'),
    ink: cssVar('--muted', '#93A4BA'),
    ring: cssVar('--smith-ring', '#384A63'),
    vswr: cssVar('--smith-vswr', '#F5B942'),
    accent: cssVar('--accent', '#2DD4BF'),
    copper: cssVar('--copper', '#F0A868'),
    fail: cssVar('--fail', '#FF6B7A'),
    int: cssVar('--int', '#4D9DFF'),
    dotStroke: cssVar('--dot-stroke', '#070A10'),
    traces: palette(),
  };
}

function svgEl(tag, attrs) {
  const el = document.createElementNS(SVG_NS, tag);
  if (attrs) {
    for (const [k, v] of Object.entries(attrs)) {
      el.setAttribute(k, String(v));
    }
  }
  return el;
}

function svgText(parent, x, y, text, attrs) {
  const el = svgEl('text', Object.assign({ x, y, fill: colors().ink, 'font-size': '10.5' }, attrs || {}));
  el.textContent = String(text);
  parent.appendChild(el);
  return el;
}

function colorRamp(tNorm) {
  const t = Math.max(0, Math.min(1, Number(tNorm) || 0));
  const stops = [
    [0.0, [77, 157, 255]],
    [0.35, [45, 212, 191]],
    [0.7, [245, 185, 66]],
    [1.0, [255, 107, 122]],
  ];
  for (let i = 0; i < stops.length - 1; i += 1) {
    const [p0, c0] = stops[i];
    const [p1, c1] = stops[i + 1];
    if (t >= p0 && t <= p1) {
      const f = (t - p0) / (p1 - p0 || 1);
      const r = Math.round(c0[0] + (c1[0] - c0[0]) * f);
      const g = Math.round(c0[1] + (c1[1] - c0[1]) * f);
      const b = Math.round(c0[2] + (c1[2] - c0[2]) * f);
      return `rgb(${r},${g},${b})`;
    }
  }
  return '#2DD4BF';
}

function formatZ(z) {
  if (z.open) return '∞ Ω';
  if (z.short) return '0 Ω';
  const sign = z.zImag >= 0 ? '+' : '-';
  return `${z.zReal.toFixed(1)}${sign}j${Math.abs(z.zImag).toFixed(1)} Ω`;
}

function formatNormZ(z) {
  if (z.open) return '∞';
  if (z.short) return '0';
  const sign = z.x >= 0 ? '+' : '-';
  return `${z.r.toFixed(2)}${sign}j${Math.abs(z.x).toFixed(2)}`;
}

function formatYMs(y) {
  if (y.short) return '∞ mS';
  if (y.open) return '0 mS';
  const sign = y.yImagMs >= 0 ? '+' : '-';
  return `${y.yRealMs.toFixed(2)}${sign}j${Math.abs(y.yImagMs).toFixed(2)} mS`;
}

function formatComplexGamma(re, im) {
  const sign = im >= 0 ? '+' : '-';
  return `${re.toFixed(3)}${sign}j${Math.abs(im).toFixed(3)}`;
}

// ---------------------------------------------------------------- S-Parameter Magnitude Chart

export function renderSParamChart(container, curves, band, opts = {}) {
  const cc = colors();
  const W = 720;
  const H = 360;
  const L = 52;
  const R = 18;
  const T = 18;
  const B = 38;

  const allFreqs = [];
  const allVals = [];
  for (const c of curves) {
    const fGhz = (c.freq_hz || []).map((f) => f / 1e9);
    for (const f of fGhz) if (Number.isFinite(f)) allFreqs.push(f);
    for (const vals of Object.values(c.db || {})) {
      for (const v of vals) {
        if (v !== null && v !== undefined && Number.isFinite(Number(v))) allVals.push(Number(v));
      }
    }
  }
  if (!allFreqs.length || !allVals.length) {
    container.textContent = opts.emptyText || 'No S-parameter points';
    return;
  }

  const fLo = Math.min(...allFreqs);
  const fHi = Math.max(...allFreqs);
  let yLo = Math.min(-25, Math.floor(Math.min(...allVals) / 5) * 5);
  let yHi = Math.max(0, Math.ceil(Math.max(...allVals) / 5) * 5);
  if (yHi - yLo < 10) {
    yLo -= 5;
    yHi += 5;
  }

  const sx = (f) => L + ((f - fLo) / (fHi - fLo || 1)) * (W - L - R);
  const sy = (v) => T + ((yHi - v) / (yHi - yLo || 1)) * (H - T - B);

  const wrap = document.createElement('div');
  wrap.className = 'plot-wrap';
  const svg = svgEl('svg', { viewBox: `0 0 ${W} ${H}`, role: 'img' });

  // Target band highlight
  if (Array.isArray(band) && band.length === 2) {
    const bx0 = Math.max(L, sx(Math.min(band[0], band[1])));
    const bx1 = Math.min(W - R, sx(Math.max(band[0], band[1])));
    if (bx1 > bx0) {
      svg.appendChild(svgEl('rect', {
        x: bx0.toFixed(1),
        y: T,
        width: (bx1 - bx0).toFixed(1),
        height: H - T - B,
        fill: cc.int,
        opacity: '0.10',
      }));
    }
  }

  for (const tick of niceTicks(yLo, yHi, 7)) {
    const py = sy(tick);
    svg.appendChild(svgEl('line', { x1: L, y1: py, x2: W - R, y2: py, stroke: cc.grid, 'stroke-width': '1' }));
    svgText(svg, L - 8, py + 4, String(tick), { 'text-anchor': 'end' });
  }
  for (const tick of niceTicks(fLo, fHi, 7)) {
    const px = sx(tick);
    svg.appendChild(svgEl('line', { x1: px, y1: T, x2: px, y2: H - B, stroke: cc.gridSoft, 'stroke-width': '1' }));
    svgText(svg, px, H - B + 16, (+tick.toPrecision(4)).toString(), { 'text-anchor': 'middle' });
  }

  // -10 dB dashed reference
  if (-10 >= yLo && -10 <= yHi) {
    const ry = sy(-10);
    svg.appendChild(svgEl('line', {
      x1: L, y1: ry, x2: W - R, y2: ry,
      stroke: cc.fail, 'stroke-width': '1.2', 'stroke-dasharray': '5 4', opacity: '0.85',
    }));
    svgText(svg, W - R - 4, ry - 4, '-10 dB', { fill: cc.fail, 'text-anchor': 'end', 'font-size': '10' });
  }

  svg.appendChild(svgEl('rect', { x: L, y: T, width: W - L - R, height: H - T - B, fill: 'none', stroke: cc.grid }));
  svgText(svg, (L + W - R) / 2, H - 6, 'Frequency (GHz)', { 'text-anchor': 'middle' });
  svgText(svg, 15, (T + H - B) / 2, 'dB', { 'text-anchor': 'middle', transform: `rotate(-90 15 ${(T + H - B) / 2})` });

  const legend = document.createElement('div');
  legend.className = 'legend';
  const traceMeta = [];

  curves.forEach((curve, ci) => {
    const col = cc.traces[ci % cc.traces.length];
    const freqs = (curve.freq_hz || []).map((f) => f / 1e9);
    const paramNames = Object.keys(curve.db || {}).sort();
    paramNames.forEach((pname, pi) => {
      const paired = buildPairedTrace(freqs, curve.db[pname]);
      let d = '';
      let pen = false;
      for (let i = 0; i < paired.xs.length; i += 1) {
        if (paired.xs[i] === null || paired.ys[i] === null) {
          pen = false;
          continue;
        }
        d += (pen ? 'L' : 'M') + sx(paired.xs[i]).toFixed(2) + ' ' + sy(paired.ys[i]).toFixed(2);
        pen = true;
      }
      if (d) {
        const dash = DASH_PATTERNS[pi % DASH_PATTERNS.length];
        svg.appendChild(svgEl('path', {
          d,
          fill: 'none',
          stroke: col,
          'stroke-width': pi === 0 ? '2' : '1.6',
          'stroke-dasharray': dash || 'none',
        }));
      }
      traceMeta.push({ label: `${curve.title || curve.asset_id} · ${pname}`, xs: paired.xs, ys: paired.ys, color: col });

      const item = document.createElement('span');
      item.className = 'legend-item';
      const sw = document.createElement('i');
      sw.className = 'legend-swatch';
      sw.style.background = col;
      item.appendChild(sw);
      item.appendChild(document.createTextNode(`${curve.title || curve.asset_id} ${pname}`));
      legend.appendChild(item);
    });
  });

  // Crosshair line + readout
  const cross = svgEl('line', {
    x1: L, y1: T, x2: L, y2: H - B,
    stroke: cc.accent, 'stroke-width': '1', 'stroke-dasharray': '3 3', opacity: '0',
  });
  svg.appendChild(cross);

  const readout = document.createElement('div');
  readout.className = 'readout';
  readout.textContent = opts.hoverHint || 'f: — GHz';

  svg.addEventListener('mousemove', (ev) => {
    const rect = svg.getBoundingClientRect();
    if (!rect.width || !rect.height) return;
    const xSvg = ((ev.clientX - rect.left) / rect.width) * W;
    if (xSvg < L || xSvg > W - R) {
      cross.setAttribute('opacity', '0');
      return;
    }
    const fTarget = fLo + ((xSvg - L) / (W - L - R)) * (fHi - fLo);
    cross.setAttribute('x1', xSvg.toFixed(1));
    cross.setAttribute('x2', xSvg.toFixed(1));
    cross.setAttribute('opacity', '0.7');
    const parts = [`f=${fTarget.toFixed(3)} GHz`];
    for (const tm of traceMeta.slice(0, 6)) {
      let bestIdx = -1;
      let bestDist = Infinity;
      for (let i = 0; i < tm.xs.length; i += 1) {
        if (tm.xs[i] === null || tm.ys[i] === null) continue;
        const d = Math.abs(tm.xs[i] - fTarget);
        if (d < bestDist) {
          bestDist = d;
          bestIdx = i;
        }
      }
      if (bestIdx >= 0) {
        parts.push(`${tm.label.split(' · ')[1]}: ${tm.ys[bestIdx].toFixed(2)} dB`);
      }
    }
    readout.textContent = parts.join('  |  ');
  });
  svg.addEventListener('mouseleave', () => {
    cross.setAttribute('opacity', '0');
  });

  wrap.appendChild(svg);
  wrap.appendChild(readout);
  wrap.appendChild(legend);
  container.appendChild(wrap);
}

// ---------------------------------------------------------------- Smith Chart (direct Gamma = S11)

export function renderSmithChart(container, curves, opts = {}) {
  const cc = colors();
  const size = 380;
  const cx = size / 2;
  const cy = size / 2;
  const R = 152;
  const clipId = 'smith-clip-' + Math.random().toString(36).slice(2, 8);

  const smithCurves = curves.filter((c) => Array.isArray(c.s11) && c.s11.length);
  if (!smithCurves.length) {
    const empty = document.createElement('div');
    empty.className = 'empty';
    empty.textContent = opts.emptyText || 'No complex S11 data';
    container.appendChild(empty);
    return;
  }

  const wrap = document.createElement('div');
  wrap.className = 'plot-wrap';
  const svg = svgEl('svg', { viewBox: `0 0 ${size} ${size}`, role: 'img' });

  const defs = svgEl('defs');
  const clip = svgEl('clipPath', { id: clipId });
  clip.appendChild(svgEl('circle', { cx, cy, r: R }));
  defs.appendChild(clip);
  svg.appendChild(defs);

  // Unit circle background
  svg.appendChild(svgEl('circle', { cx, cy, r: R, fill: cc.plot, stroke: cc.ring, 'stroke-width': '1.6' }));

  const gridG = svgEl('g', { 'clip-path': `url(#${clipId})` });
  // Real axis
  gridG.appendChild(svgEl('line', { x1: cx - R, y1: cy, x2: cx + R, y2: cy, stroke: cc.ring, 'stroke-width': '1' }));

  // Constant resistance circles: r = 0.2, 0.5, 1, 2, 5
  for (const rVal of [0.2, 0.5, 1, 2, 5]) {
    const cr = R / (rVal + 1);
    const gx = cx + (rVal / (rVal + 1)) * R;
    gridG.appendChild(svgEl('circle', {
      cx: gx.toFixed(2), cy, r: cr.toFixed(2),
      fill: 'none', stroke: rVal === 1 ? cc.ring : cc.grid, 'stroke-width': rVal === 1 ? '1.2' : '0.9',
    }));
    svgText(gridG, gx - cr + 3, cy - 3, String(rVal), { 'font-size': '9.5', fill: cc.ink });
  }

  // Constant reactance arcs: +/- 0.2, 0.5, 1, 2, 5
  for (const xAbs of [0.2, 0.5, 1, 2, 5]) {
    const cr = R / xAbs;
    for (const sign of [1, -1]) {
      const gx = cx + R;
      const gy = cy - sign * (R / xAbs);
      gridG.appendChild(svgEl('circle', {
        cx: gx.toFixed(2), cy: gy.toFixed(2), r: cr.toFixed(2),
        fill: 'none', stroke: cc.grid, 'stroke-width': '0.9',
      }));
    }
  }

  // Admittance grid overlay (mirrored impedance grid across origin)
  if (opts.showAdmittance) {
    const admColor = cssVar('--undec', '#A99CFA');
    for (const gVal of [0.2, 0.5, 1, 2, 5]) {
      const cr = R / (gVal + 1);
      const gx = cx - (gVal / (gVal + 1)) * R;
      gridG.appendChild(svgEl('circle', {
        cx: gx.toFixed(2), cy, r: cr.toFixed(2),
        fill: 'none', stroke: admColor, 'stroke-width': gVal === 1 ? '1.0' : '0.75',
        'stroke-dasharray': '4 3', opacity: '0.45',
      }));
    }
    for (const bAbs of [0.2, 0.5, 1, 2, 5]) {
      const cr = R / bAbs;
      for (const sign of [1, -1]) {
        const gx = cx - R;
        const gy = cy - sign * (R / bAbs);
        gridG.appendChild(svgEl('circle', {
          cx: gx.toFixed(2), cy: gy.toFixed(2), r: cr.toFixed(2),
          fill: 'none', stroke: admColor, 'stroke-width': '0.7',
          'stroke-dasharray': '4 3', opacity: '0.35',
        }));
      }
    }
  }

  // Constant-Q circles: Q = 1, 2, 5 (center (0, ±1/Q), radius sqrt(1 + 1/Q^2))
  if (opts.showQ) {
    const qColor = cssVar('--accent', '#2DD4BF');
    for (const qVal of [1, 2, 5]) {
      const rq = Math.hypot(1, 1 / qVal) * R;
      const qOff = (1 / qVal) * R;
      for (const sign of [1, -1]) {
        gridG.appendChild(svgEl('circle', {
          cx, cy: (cy - sign * qOff).toFixed(2), r: rq.toFixed(2),
          fill: 'none', stroke: qColor, 'stroke-width': '1',
          'stroke-dasharray': '6 3', opacity: '0.55',
        }));
      }
      const labelY = cy - (Math.hypot(1, 1 / qVal) - 1 / qVal) * R;
      svgText(gridG, cx + 3, labelY - 3, `Q=${qVal}`, {
        'font-size': '9', fill: qColor, opacity: '0.9',
      });
    }
  }

  // VSWR reference circles: 1.5, 2, 3
  for (const vswr of [1.5, 2, 3]) {
    const rho = (vswr - 1) / (vswr + 1);
    gridG.appendChild(svgEl('circle', {
      cx, cy, r: (rho * R).toFixed(2),
      fill: 'none', stroke: cc.vswr, 'stroke-width': '1',
      'stroke-dasharray': vswr === 2 ? '5 3' : '3 3', opacity: '0.65',
    }));
    svgText(gridG, cx + 2, cy - rho * R - 3, `VSWR ${vswr}`, {
      'font-size': '9', fill: cc.vswr, opacity: '0.9',
    });
  }
  svg.appendChild(gridG);

  // Outer unit circle stroke on top for crispness
  svg.appendChild(svgEl('circle', { cx, cy, r: R, fill: 'none', stroke: cc.ring, 'stroke-width': '1.6' }));

  // Origin 50 Ohm match marker
  svg.appendChild(svgEl('circle', { cx, cy, r: '3', fill: cc.accent, opacity: '0.8' }));
  svgText(svg, cx + 5, cy + 12, '50Ω', { 'font-size': '9.5', fill: cc.accent });

  const hoverMarker = svgEl('circle', {
    cx, cy, r: '5', fill: 'none', stroke: cc.copper, 'stroke-width': '2', opacity: '0',
  });

  const readout = document.createElement('div');
  readout.className = 'readout';
  readout.textContent = opts.hoverHint || 'f / |S11| / phase / Z / VSWR';

  const legend = document.createElement('div');
  legend.className = 'legend';
  const hitPoints = [];

  smithCurves.forEach((curve, ci) => {
    const col = cc.traces[ci % cc.traces.length];
    const freqs = curve.freq_hz || [];
    const s11 = curve.s11 || [];
    // Keep xs and ys strictly synchronized on null / non-finite entries!
    const rawRe = s11.map((p) => (Array.isArray(p) ? p[0] : null));
    const rawIm = s11.map((p) => (Array.isArray(p) ? p[1] : null));
    const paired = buildPairedTrace(rawRe, rawIm);

    let d = '';
    let pen = false;
    for (let i = 0; i < paired.xs.length; i += 1) {
      if (paired.xs[i] === null || paired.ys[i] === null) {
        pen = false;
        continue;
      }
      const g = clampGamma(paired.xs[i], paired.ys[i], 1.0);
      const pt = smithToScreen(g.re, g.im, cx, cy, R);
      d += (pen ? 'L' : 'M') + pt.x.toFixed(2) + ' ' + pt.y.toFixed(2);
      pen = true;
      hitPoints.push({
        x: pt.x,
        y: pt.y,
        re: g.re,
        im: g.im,
        clamped: g.clamped,
        fGhz: freqs[i] != null && freqs[i] !== '' && Number.isFinite(Number(freqs[i])) ? Number(freqs[i]) / 1e9 : NaN,
        title: curve.title || curve.asset_id,
      });
    }
    if (d) {
      svg.appendChild(svgEl('path', { d, fill: 'none', stroke: col, 'stroke-width': '2' }));
    }

    const item = document.createElement('span');
    item.className = 'legend-item';
    const dot = document.createElement('i');
    dot.className = 'legend-dot';
    dot.style.background = col;
    item.appendChild(dot);
    item.appendChild(document.createTextNode(curve.title || curve.asset_id));
    legend.appendChild(item);
  });

  svg.appendChild(hoverMarker);

  svg.addEventListener('mousemove', (ev) => {
    const rect = svg.getBoundingClientRect();
    if (!rect.width || !rect.height) return;
    const mx = ((ev.clientX - rect.left) / rect.width) * size;
    const my = ((ev.clientY - rect.top) / rect.height) * size;
    let best = null;
    let bestD = 22;
    for (const hp of hitPoints) {
      const dist = Math.hypot(hp.x - mx, hp.y - my);
      if (dist < bestD) {
        bestD = dist;
        best = hp;
      }
    }
    if (!best) {
      hoverMarker.setAttribute('opacity', '0');
      return;
    }
    hoverMarker.setAttribute('cx', best.x.toFixed(1));
    hoverMarker.setAttribute('cy', best.y.toFixed(1));
    hoverMarker.setAttribute('opacity', '1');
    const za = gammaToImpedanceAdmittance(best.re, best.im, 50);
    const fStr = Number.isFinite(best.fGhz) ? `${best.fGhz.toFixed(3)} GHz` : '—';
    const rlStr = za.rlDb === Infinity ? '∞ dB' : (Number.isFinite(za.rlDb) ? `${za.rlDb.toFixed(2)} dB` : '—');
    const vswrStr = Number.isFinite(za.vswr) ? za.vswr.toFixed(2) : '∞';
    const clampedTag = best.clamped ? ' (clamped)' : '';
    readout.textContent =
      `${fStr} | Γ=${formatComplexGamma(best.re, best.im)} | z=${formatNormZ(za)} | Z=${formatZ(za)} | Y=${formatYMs(za)} | VSWR=${vswrStr} | RL=${rlStr} | ∠${za.phaseDeg.toFixed(1)}°${clampedTag}`;
  });
  svg.addEventListener('mouseleave', () => {
    hoverMarker.setAttribute('opacity', '0');
  });

  wrap.appendChild(svg);
  wrap.appendChild(readout);
  wrap.appendChild(legend);
  container.appendChild(wrap);
}

// ---------------------------------------------------------------- Pareto Front Chart (supports 3rd objective color ramp)

export function renderParetoChart(container, data, onOpenAsset, opts = {}) {
  const cc = colors();
  const isFiniteVal = (v) => v != null && v !== '' && Number.isFinite(Number(v));
  const rawPts = (data.plot_points || []).filter(
    (p) => p && isFiniteVal(p.x) && isFiniteVal(p.y),
  );
  if (!rawPts.length) {
    const empty = document.createElement('div');
    empty.className = 'empty';
    empty.textContent = opts.emptyText || 'No Pareto points';
    container.appendChild(empty);
    return;
  }

  const pts = downsamplePoints(rawPts, 1200);
  const objX = (data.objectives && data.objectives[0]) || { metric: 'x', direction: 'min' };
  const objY = (data.objectives && data.objectives[1]) || { metric: 'y', direction: 'min' };
  const objZ = (data.objectives && data.objectives[2]) || null;
  const zVals = objZ ? pts.filter((p) => isFiniteVal(p.z)).map((p) => Number(p.z)) : [];
  const hasZ = Boolean(objZ && zVals.length >= 1);
  const zLo = hasZ ? Math.min(...zVals) : 0;
  const zHi = hasZ ? Math.max(...zVals) : 1;

  const W = 740;
  const H = 390;
  const L = 58;
  const R = 20;
  const T = 18;
  const B = 42;
  const xs = pts.map((p) => Number(p.x));
  const ys = pts.map((p) => Number(p.y));
  const xLo = Math.min(...xs);
  const xHi = Math.max(...xs);
  const yLo = Math.min(...ys);
  const yHi = Math.max(...ys);
  const padX = (xHi - xLo) * 0.07 || 1;
  const padY = (yHi - yLo) * 0.07 || 1;
  const dX = [xLo - padX, xHi + padX];
  const dY = [yLo - padY, yHi + padY];
  const sx = (v) => L + ((v - dX[0]) / (dX[1] - dX[0])) * (W - L - R);
  const sy = (v) => T + ((dY[1] - v) / (dY[1] - dY[0])) * (H - T - B);

  const wrap = document.createElement('div');
  wrap.className = 'plot-wrap';
  const svg = svgEl('svg', { viewBox: `0 0 ${W} ${H}`, role: 'img' });

  for (const t of niceTicks(dY[0], dY[1], 7)) {
    const py = sy(t);
    svg.appendChild(svgEl('line', { x1: L, y1: py, x2: W - R, y2: py, stroke: cc.grid }));
    svgText(svg, L - 8, py + 4, (+t.toPrecision(5)).toString(), { 'text-anchor': 'end' });
  }
  for (const t of niceTicks(dX[0], dX[1], 7)) {
    const px = sx(t);
    svg.appendChild(svgEl('line', { x1: px, y1: T, x2: px, y2: H - B, stroke: cc.gridSoft }));
    svgText(svg, px, H - B + 16, (+t.toPrecision(5)).toString(), { 'text-anchor': 'middle' });
  }

  svg.appendChild(svgEl('rect', { x: L, y: T, width: W - L - R, height: H - T - B, fill: 'none', stroke: cc.grid }));
  svgText(svg, (L + W - R) / 2, H - 7, `${objX.metric} (${objX.direction})`, { 'text-anchor': 'middle' });
  const yMid = (T + H - B) / 2;
  svgText(svg, 15, yMid, `${objY.metric} (${objY.direction})`, {
    'text-anchor': 'middle', transform: `rotate(-90 15 ${yMid})`,
  });

  // Connect sorted front points only for 2-objective or monotone non-dominated projection.
  const frontSorted = pts.filter((p) => p.on_front).sort((a, b) => Number(a.x) - Number(b.x));
  let isMonotone = true;
  if (frontSorted.length >= 3) {
    let dir = 0;
    for (let i = 1; i < frontSorted.length; i += 1) {
      const dy = Number(frontSorted[i].y) - Number(frontSorted[i - 1].y);
      if (Math.abs(dy) <= 1e-12) continue;
      const stepDir = dy > 0 ? 1 : -1;
      if (dir === 0) dir = stepDir;
      else if (stepDir !== dir) {
        isMonotone = false;
        break;
      }
    }
  }
  if (!hasZ && isMonotone && frontSorted.length >= 2) {
    let fd = '';
    frontSorted.forEach((p, i) => {
      fd += (i === 0 ? 'M' : 'L') + sx(Number(p.x)).toFixed(2) + ' ' + sy(Number(p.y)).toFixed(2);
    });
    svg.appendChild(svgEl('path', {
      d: fd, fill: 'none', stroke: cc.accent, 'stroke-width': '1.4', 'stroke-dasharray': '4 3', opacity: '0.7',
    }));
  }

  const readout = document.createElement('div');
  readout.className = 'readout';
  readout.textContent = opts.sampledNote || `${pts.length} points`;

  for (const pt of pts) {
    let fill = pt.on_front ? cc.accent : cc.ink;
    if (hasZ && isFiniteVal(pt.z)) {
      const zn = zHi > zLo ? (Number(pt.z) - zLo) / (zHi - zLo) : 0.5;
      fill = colorRamp(zn);
    }
    const dot = svgEl('circle', {
      cx: sx(Number(pt.x)).toFixed(2),
      cy: sy(Number(pt.y)).toFixed(2),
      r: pt.on_front ? '6' : '4',
      fill,
      opacity: pt.on_front ? '0.96' : '0.42',
      stroke: pt.on_front ? cc.dotStroke : 'none',
      'stroke-width': '1.4',
    });
    dot.style.cursor = 'pointer';
    dot.addEventListener('mouseenter', () => {
      const zTxt = hasZ && isFiniteVal(pt.z) ? ` | ${objZ.metric}=${Number(pt.z).toFixed(3)}` : '';
      readout.textContent = `${pt.asset_id} | rank ${pt.rank}${pt.on_front ? ' ★' : ''} | ${objX.metric}=${Number(pt.x).toFixed(3)} | ${objY.metric}=${Number(pt.y).toFixed(3)}${zTxt}`;
    });
    dot.addEventListener('click', () => {
      if (typeof onOpenAsset === 'function') onOpenAsset(pt.asset_id);
    });
    svg.appendChild(dot);
  }

  wrap.appendChild(svg);
  wrap.appendChild(readout);

  if (hasZ) {
    const bar = document.createElement('div');
    bar.className = 'colorbar';
    const lo = document.createElement('span');
    lo.textContent = `${objZ.metric}: ${zLo.toFixed(3)}`;
    const grad = document.createElement('span');
    grad.className = 'colorbar-grad';
    const hi = document.createElement('span');
    hi.textContent = zHi.toFixed(3);
    bar.appendChild(lo);
    bar.appendChild(grad);
    bar.appendChild(hi);
    wrap.appendChild(bar);
  }

  const legend = document.createElement('div');
  legend.className = 'legend';
  const lf = document.createElement('span');
  lf.className = 'legend-item';
  const df = document.createElement('i');
  df.className = 'legend-dot';
  df.style.background = cc.accent;
  lf.appendChild(df);
  lf.appendChild(document.createTextNode(opts.frontLegend || 'Front'));
  const ld = document.createElement('span');
  ld.className = 'legend-item';
  const dd = document.createElement('i');
  dd.className = 'legend-dot';
  dd.style.background = cc.ink;
  dd.style.opacity = '0.45';
  ld.appendChild(dd);
  ld.appendChild(document.createTextNode(opts.domLegend || 'Dominated'));
  legend.appendChild(lf);
  legend.appendChild(ld);
  wrap.appendChild(legend);

  container.appendChild(wrap);
}

// ---------------------------------------------------------------- Sensitivity Horizontal Bar Chart

export function renderSensitivityChart(container, items, onOpenAsset) {
  if (!Array.isArray(items) || !items.length) {
    const none = document.createElement('div');
    none.className = 'src';
    none.textContent = '-';
    container.appendChild(none);
    return;
  }
  const maxAbs = Math.max(...items.map((x) => Math.abs(Number(x.abs_score ?? x.score) || 0)), 1e-12);
  const list = document.createElement('div');
  list.className = 'sens-list';
  for (const item of items) {
    const raw = Number(item.score ?? item.abs_score) || 0;
    const pct = Math.max(4, Math.min(100, (Math.abs(raw) / maxAbs) * 100));
    const row = document.createElement('div');
    row.className = 'sens-row';
    const name = document.createElement('span');
    name.className = 'sens-name';
    name.textContent = item.param || '-';
    const track = document.createElement('div');
    track.className = 'sens-track';
    const fill = document.createElement('div');
    fill.className = 'sens-fill ' + (raw >= 0 ? 'pos' : 'neg');
    fill.style.width = `${pct.toFixed(1)}%`;
    track.appendChild(fill);
    const val = document.createElement('span');
    val.className = 'bar-val';
    val.textContent = (raw >= 0 ? '+' : '') + raw.toFixed(3);
    row.appendChild(name);
    row.appendChild(track);
    row.appendChild(val);
    if (item.asset_id && typeof onOpenAsset === 'function') {
      row.addEventListener('click', () => onOpenAsset(item.asset_id));
    }
    list.appendChild(row);
  }
  container.appendChild(list);
}

// ---------------------------------------------------------------- Delta S11 Differential Chart (Sim-vs-Meas)

export function renderDeltaCurveChart(container, freqsGhz, deltaDb, opts = {}) {
  const cc = colors();
  const paired = buildPairedTrace(freqsGhz, deltaDb);
  const validF = [];
  const validD = [];
  for (let i = 0; i < paired.xs.length; i += 1) {
    if (paired.xs[i] !== null && paired.ys[i] !== null) {
      validF.push(paired.xs[i]);
      validD.push(paired.ys[i]);
    }
  }
  if (!validF.length) {
    container.appendChild(Object.assign(document.createElement('div'), { className: 'src', textContent: opts.emptyText || '-' }));
    return;
  }
  const W = 680;
  const H = 200;
  const L = 52;
  const R = 16;
  const T = 14;
  const B = 34;
  const fLo = Math.min(...validF);
  const fHi = Math.max(...validF);
  const absMax = Math.max(2, Math.ceil(Math.max(...validD.map(Math.abs))));
  const yLo = -absMax;
  const yHi = absMax;
  const sx = (f) => L + ((f - fLo) / (fHi - fLo || 1)) * (W - L - R);
  const sy = (v) => T + ((yHi - v) / (yHi - yLo || 1)) * (H - T - B);

  const wrap = document.createElement('div');
  wrap.className = 'plot-wrap';
  const svg = svgEl('svg', { viewBox: `0 0 ${W} ${H}`, role: 'img' });
  for (const tick of niceTicks(yLo, yHi, 5)) {
    const py = sy(tick);
    svg.appendChild(svgEl('line', {
      x1: L, y1: py, x2: W - R, y2: py,
      stroke: tick === 0 ? cc.ring : cc.grid,
      'stroke-dasharray': tick === 0 ? '4 3' : 'none',
    }));
    svgText(svg, L - 8, py + 4, (tick > 0 ? '+' : '') + String(tick), { 'text-anchor': 'end' });
  }
  for (const tick of niceTicks(fLo, fHi, 6)) {
    const px = sx(tick);
    svg.appendChild(svgEl('line', { x1: px, y1: T, x2: px, y2: H - B, stroke: cc.gridSoft }));
    svgText(svg, px, H - B + 15, (+tick.toPrecision(4)).toString(), { 'text-anchor': 'middle' });
  }
  svg.appendChild(svgEl('rect', { x: L, y: T, width: W - L - R, height: H - T - B, fill: 'none', stroke: cc.grid }));
  let d = '';
  let pen = false;
  for (let i = 0; i < paired.xs.length; i += 1) {
    if (paired.xs[i] === null || paired.ys[i] === null) {
      pen = false;
      continue;
    }
    d += (pen ? 'L' : 'M') + sx(paired.xs[i]).toFixed(2) + ' ' + sy(paired.ys[i]).toFixed(2);
    pen = true;
  }
  if (d) {
    svg.appendChild(svgEl('path', { d, fill: 'none', stroke: cc.copper, 'stroke-width': '2' }));
  }
  svgText(svg, (L + W - R) / 2, H - 5, 'Frequency (GHz)', { 'text-anchor': 'middle' });
  svgText(svg, 15, (T + H - B) / 2, 'ΔS11 (dB)', { 'text-anchor': 'middle', transform: `rotate(-90 15 ${(T + H - B) / 2})` });
  wrap.appendChild(svg);
  container.appendChild(wrap);
}

// ---------------------------------------------------------------- Group Delay Mini-Chart (ns vs GHz)

export function renderGroupDelayChart(container, freqsGhz, gdNs, opts = {}) {
  const cc = colors();
  const paired = buildPairedTrace(freqsGhz, gdNs);
  const validF = [];
  const validG = [];
  for (let i = 0; i < paired.xs.length; i += 1) {
    if (paired.xs[i] !== null && paired.ys[i] !== null) {
      validF.push(paired.xs[i]);
      validG.push(paired.ys[i]);
    }
  }
  if (!validF.length) {
    const empty = document.createElement('div');
    empty.className = 'src';
    empty.textContent = opts.emptyText || 'No group delay data';
    container.appendChild(empty);
    return;
  }
  const W = 440;
  const H = 190;
  const L = 48;
  const R = 14;
  const T = 14;
  const B = 32;
  const fLo = Math.min(...validF);
  const fHi = Math.max(...validF);
  let yLo = Math.min(...validG);
  let yHi = Math.max(...validG);
  const pad = Math.max(0.05, (yHi - yLo) * 0.15);
  yLo -= pad;
  yHi += pad;
  const sx = (f) => L + ((f - fLo) / (fHi - fLo || 1)) * (W - L - R);
  const sy = (v) => T + ((yHi - v) / (yHi - yLo || 1)) * (H - T - B);

  const wrap = document.createElement('div');
  wrap.className = 'plot-wrap';
  const svg = svgEl('svg', { viewBox: `0 0 ${W} ${H}`, role: 'img' });
  for (const tick of niceTicks(yLo, yHi, 4)) {
    const py = sy(tick);
    svg.appendChild(svgEl('line', { x1: L, y1: py, x2: W - R, y2: py, stroke: cc.grid }));
    svgText(svg, L - 6, py + 4, (+tick.toPrecision(3)).toString(), { 'text-anchor': 'end', 'font-size': '9.5' });
  }
  for (const tick of niceTicks(fLo, fHi, 5)) {
    const px = sx(tick);
    svg.appendChild(svgEl('line', { x1: px, y1: T, x2: px, y2: H - B, stroke: cc.gridSoft }));
    svgText(svg, px, H - B + 14, (+tick.toPrecision(3)).toString(), { 'text-anchor': 'middle', 'font-size': '9.5' });
  }
  svg.appendChild(svgEl('rect', { x: L, y: T, width: W - L - R, height: H - T - B, fill: 'none', stroke: cc.grid }));
  let d = '';
  let pen = false;
  for (let i = 0; i < paired.xs.length; i += 1) {
    if (paired.xs[i] === null || paired.ys[i] === null) {
      pen = false;
      continue;
    }
    d += (pen ? 'L' : 'M') + sx(paired.xs[i]).toFixed(2) + ' ' + sy(paired.ys[i]).toFixed(2);
    pen = true;
  }
  if (d) {
    svg.appendChild(svgEl('path', { d, fill: 'none', stroke: cc.accent, 'stroke-width': '2' }));
  }
  svgText(svg, (L + W - R) / 2, H - 5, 'GHz', { 'text-anchor': 'middle', 'font-size': '9.5' });
  svgText(svg, 13, (T + H - B) / 2, 'GD (ns)', { 'text-anchor': 'middle', 'font-size': '9.5', transform: `rotate(-90 13 ${(T + H - B) / 2})` });
  wrap.appendChild(svg);
  container.appendChild(wrap);
}

// ---------------------------------------------------------------- TDR Peaks Mini-Chart (delay ps vs |h|)

export function renderTdrPeaksChart(container, peaks, opts = {}) {
  const cc = colors();
  const valid = (Array.isArray(peaks) ? peaks : []).filter(
    (p) => p && Number.isFinite(Number(p.delay_ps)) && Number.isFinite(Number(p.amplitude)),
  );
  if (!valid.length) {
    const empty = document.createElement('div');
    empty.className = 'src';
    empty.textContent = opts.emptyText || 'No TDR peaks';
    container.appendChild(empty);
    return;
  }
  const W = 440;
  const H = 190;
  const L = 48;
  const R = 16;
  const T = 18;
  const B = 32;
  const dHi = Math.max(100, Math.max(...valid.map((p) => Number(p.delay_ps))) * 1.18);
  const aHi = Math.max(0.1, Math.max(...valid.map((p) => Number(p.amplitude))) * 1.25);
  const sx = (d) => L + (d / (dHi || 1)) * (W - L - R);
  const sy = (a) => T + ((aHi - a) / (aHi || 1)) * (H - T - B);

  const wrap = document.createElement('div');
  wrap.className = 'plot-wrap';
  const svg = svgEl('svg', { viewBox: `0 0 ${W} ${H}`, role: 'img' });
  for (const tick of niceTicks(0, aHi, 4)) {
    const py = sy(tick);
    svg.appendChild(svgEl('line', { x1: L, y1: py, x2: W - R, y2: py, stroke: cc.grid }));
    svgText(svg, L - 6, py + 4, (+tick.toPrecision(2)).toString(), { 'text-anchor': 'end', 'font-size': '9.5' });
  }
  for (const tick of niceTicks(0, dHi, 5)) {
    const px = sx(tick);
    svg.appendChild(svgEl('line', { x1: px, y1: T, x2: px, y2: H - B, stroke: cc.gridSoft }));
    svgText(svg, px, H - B + 14, String(Math.round(tick)), { 'text-anchor': 'middle', 'font-size': '9.5' });
  }
  svg.appendChild(svgEl('rect', { x: L, y: T, width: W - L - R, height: H - T - B, fill: 'none', stroke: cc.grid }));

  const baseY = sy(0);
  for (const p of valid) {
    const px = sx(Number(p.delay_ps));
    const py = sy(Number(p.amplitude));
    svg.appendChild(svgEl('line', {
      x1: px.toFixed(1), y1: baseY.toFixed(1), x2: px.toFixed(1), y2: py.toFixed(1),
      stroke: cc.copper, 'stroke-width': '4', 'stroke-linecap': 'round',
    }));
    svg.appendChild(svgEl('circle', {
      cx: px.toFixed(1), cy: py.toFixed(1), r: '4', fill: cc.accent, stroke: cc.dotStroke, 'stroke-width': '1.2',
    }));
    svgText(svg, px, py - 7, `${Number(p.delay_ps).toFixed(0)}ps`, { 'text-anchor': 'middle', 'font-size': '9', fill: cc.copper });
  }

  svgText(svg, (L + W - R) / 2, H - 5, 'Delay (ps)', { 'text-anchor': 'middle', 'font-size': '9.5' });
  svgText(svg, 13, (T + H - B) / 2, '|Γ(t)|', { 'text-anchor': 'middle', 'font-size': '9.5', transform: `rotate(-90 13 ${(T + H - B) / 2})` });
  wrap.appendChild(svg);
  container.appendChild(wrap);
}

// ---------------------------------------------------------------- Radial/Layered Provenance Graph SVG

const GRAPH_NODE_COLOR_MAP = {
  design_run: '--accent',
  eval_point: '--int',
  design_point: '--int',
  s_param: '--copper',
  rule: '--pass',
  sensitivity_ranking: '--partial',
  design_note: '--undec',
  template: '--muted',
  document: '--muted',
};

export function renderGraphSvg(container, data, { onRecenter, onOpenAsset, emptyText } = {}) {
  const cc = colors();
  const nodes = Array.isArray(data && data.nodes) ? data.nodes : [];
  const edges = Array.isArray(data && data.edges) ? data.edges : [];
  if (!nodes.length) {
    const empty = document.createElement('div');
    empty.className = 'empty';
    empty.textContent = emptyText || 'No provenance graph nodes';
    container.appendChild(empty);
    return;
  }

  const W = 820;
  const H = 460;
  const cx = W / 2;
  const cy = H / 2;
  const centerId = data.center || nodes[0].id;

  const hop0 = [];
  const hop1 = [];
  const hop2 = [];
  for (const n of nodes) {
    if (n.id === centerId || n.hops === 0) hop0.push(n);
    else if (n.hops === 1) hop1.push(n);
    else hop2.push(n);
  }

  const pos = new Map();
  hop0.forEach((n) => pos.set(n.id, { x: cx, y: cy }));
  const placeRing = (arr, rx, ry, angleOffset = -Math.PI / 2) => {
    const m = arr.length;
    if (!m) return;
    arr.forEach((n, i) => {
      const ang = angleOffset + (2 * Math.PI * i) / m;
      pos.set(n.id, { x: cx + rx * Math.cos(ang), y: cy + ry * Math.sin(ang) });
    });
  };
  placeRing(hop1, 165, 118);
  placeRing(hop2, 330, 185, -Math.PI / 2 + 0.25);

  const wrap = document.createElement('div');
  wrap.className = 'plot-wrap';
  const svg = svgEl('svg', { viewBox: `0 0 ${W} ${H}`, role: 'img' });

  // Soft guide rings
  if (hop1.length) svg.appendChild(svgEl('ellipse', { cx, cy, rx: 165, ry: 118, fill: 'none', stroke: cc.gridSoft, 'stroke-dasharray': '4 4' }));
  if (hop2.length) svg.appendChild(svgEl('ellipse', { cx, cy, rx: 330, ry: 185, fill: 'none', stroke: cc.gridSoft, 'stroke-dasharray': '4 4' }));

  const readout = document.createElement('div');
  readout.className = 'readout';
  readout.textContent = `${nodes.length} nodes · ${edges.length} edges · center=${centerId}`;

  const edgeEls = [];
  for (const e of edges) {
    const p0 = pos.get(e.src);
    const p1 = pos.get(e.dst);
    if (!p0 || !p1) continue;
    const line = svgEl('line', {
      x1: p0.x.toFixed(1), y1: p0.y.toFixed(1), x2: p1.x.toFixed(1), y2: p1.y.toFixed(1),
      stroke: cc.ring, 'stroke-width': '1.2', opacity: '0.72',
    });
    const mx = (p0.x + p1.x) / 2;
    const my = (p0.y + p1.y) / 2;
    const lbl = svgText(svg, mx, my - 3, e.rel, {
      'text-anchor': 'middle', 'font-size': '8.5', fill: cc.ink, opacity: '0.72',
    });
    svg.insertBefore(line, lbl);
    edgeEls.push({ e, line, lbl });
  }

  const nodeColor = (kind) => cssVar(GRAPH_NODE_COLOR_MAP[kind] || '--muted', cc.ink);

  for (const n of nodes) {
    const p = pos.get(n.id);
    if (!p) continue;
    const isCenter = n.id === centerId;
    const fill = nodeColor(n.kind);
    const g = svgEl('g');
    g.style.cursor = 'pointer';
    const r = isCenter ? 18 : (n.hops === 1 ? 13 : 10);
    g.appendChild(svgEl('circle', {
      cx: p.x.toFixed(1), cy: p.y.toFixed(1), r,
      fill, stroke: isCenter ? cc.copper : cc.dotStroke, 'stroke-width': isCenter ? '2.8' : '1.6',
      opacity: '0.94',
    }));
    const shortTitle = String(n.title || n.id).slice(0, 18);
    svgText(g, p.x, p.y + r + 11, shortTitle, {
      'text-anchor': 'middle', 'font-size': isCenter ? '10' : '9', fill: cssVar('--ink', '#E6EDF6'),
    });
    g.addEventListener('mouseenter', () => {
      readout.textContent = `[${n.kind}] ${n.title || n.id} (${n.id}) · hop ${n.hops ?? 0} · ${n.why || ''}`;
      for (const item of edgeEls) {
        const hit = item.e.src === n.id || item.e.dst === n.id;
        item.line.setAttribute('stroke', hit ? cc.accent : cc.ring);
        item.line.setAttribute('stroke-width', hit ? '2.1' : '1.0');
        item.line.setAttribute('opacity', hit ? '1' : '0.25');
        item.lbl.setAttribute('opacity', hit ? '1' : '0.2');
      }
    });
    g.addEventListener('mouseleave', () => {
      for (const item of edgeEls) {
        item.line.setAttribute('stroke', cc.ring);
        item.line.setAttribute('stroke-width', '1.2');
        item.line.setAttribute('opacity', '0.72');
        item.lbl.setAttribute('opacity', '0.72');
      }
    });
    g.addEventListener('click', () => {
      if (isCenter && typeof onOpenAsset === 'function') onOpenAsset(n.id);
      else if (typeof onRecenter === 'function') onRecenter(n.id);
    });
    svg.appendChild(g);
  }

  wrap.appendChild(svg);
  wrap.appendChild(readout);
  container.appendChild(wrap);
}
