import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';

import { DICT, setLang, t } from '../../src/design_kb/web_static/i18n.js';
import { polarToXY } from '../../src/design_kb/web_static/view_antenna.js';
import { heatmapCellColor, sketchPointsToMask } from '../../src/design_kb/web_static/view_lab.js';
import { layoutScmDagNodes } from '../../src/design_kb/web_static/view_verify.js';
import {
  buildPairedTrace,
  clampGamma,
  downsamplePoints,
  gammaToImpedance,
  gammaToImpedanceAdmittance,
  gammaToVswr,
  niceTicks,
  s11Db,
  s11PhaseDeg,
  smithToScreen,
} from '../../src/design_kb/web_static/viz.js';

test('Smith chart math: matched load (0,0) -> Z=50+0j, VSWR=1.0, screen center', () => {
  const z = gammaToImpedance(0, 0, 50);
  assert.equal(z.open, false);
  assert.equal(z.short, false);
  assert.equal(z.zReal, 50);
  assert.equal(z.zImag, 0);
  assert.equal(gammaToVswr(0, 0), 1.0);
  assert.equal(s11Db(0, 0), null);
  const pt = smithToScreen(0, 0, 190, 190, 152);
  assert.deepEqual(pt, { x: 190, y: 190 });
});

test('Smith chart math: short (-1,0) and open (1,0)', () => {
  const zs = gammaToImpedance(-1, 0, 50);
  assert.equal(zs.short, true);
  assert.equal(zs.zReal, 0);
  assert.equal(zs.zImag, 0);
  assert.equal(gammaToVswr(-1, 0), Infinity);

  const zo = gammaToImpedance(1, 0, 50);
  assert.equal(zo.open, true);
  assert.equal(zo.zReal, Infinity);
  assert.equal(gammaToVswr(1, 0), Infinity);
});

test('Smith chart math: (0.5, 0) -> VSWR=3.0 and Z=150 ohm', () => {
  const z = gammaToImpedance(0.5, 0, 50);
  assert.ok(Math.abs(z.zReal - 150) < 1e-9);
  assert.ok(Math.abs(z.zImag) < 1e-9);
  assert.ok(Math.abs(gammaToVswr(0.5, 0) - 3.0) < 1e-9);
  assert.ok(Math.abs(s11Db(0.5, 0) - (-6.0205999)) < 1e-4);
  assert.equal(s11PhaseDeg(0.5, 0), 0);
});

test('Smith chart math: clampGamma clamps points outside unit circle', () => {
  const inside = clampGamma(0.3, -0.4, 1.0);
  assert.equal(inside.clamped, false);
  assert.ok(Math.abs(inside.mag - 0.5) < 1e-9);

  const outside = clampGamma(0.9, 0.9, 1.0);
  assert.equal(outside.clamped, true);
  assert.ok(Math.abs(Math.hypot(outside.re, outside.im) - 1.0) < 1e-9);
  assert.ok(Math.abs(outside.re - outside.im) < 1e-9);
});

test('buildPairedTrace keeps xs and ys synchronized on null/non-finite', () => {
  const paired = buildPairedTrace([1, 2, 3, 4], [-10, null, -20, NaN]);
  assert.deepEqual(paired.xs, [1, null, 3, null]);
  assert.deepEqual(paired.ys, [-10, null, -20, null]);
  assert.equal(paired.xs.length, paired.ys.length);
});

test('downsamplePoints keeps every Pareto front point', () => {
  const pts = [];
  for (let i = 0; i < 2000; i += 1) {
    pts.push({ asset_id: `p${i}`, on_front: i < 5 });
  }
  const sampled = downsamplePoints(pts, 200);
  assert.ok(sampled.length <= 200);
  assert.equal(sampled.filter((p) => p.on_front).length, 5);
});

test('i18n: zh and en have identical non-empty key sets with zero bare keys', () => {
  const zhKeys = Object.keys(DICT.zh).sort();
  const enKeys = Object.keys(DICT.en).sort();
  assert.deepEqual(zhKeys, enKeys);
  assert.ok(zhKeys.length >= 60);

  for (const lang of ['zh', 'en']) {
    setLang(lang);
    for (const key of zhKeys) {
      const raw = DICT[lang][key];
      assert.equal(typeof raw, 'string', `${lang}.${key} must be a string`);
      assert.ok(raw.trim().length > 0, `${lang}.${key} must not be empty`);
      const rendered = t(key);
      assert.notEqual(rendered, key, `${lang}.${key} returned bare key`);
    }
  }
  setLang('zh');
});

test('niceTicks handles constant lo === hi and non-finite inputs', () => {
  assert.deepEqual(niceTicks(2.4, 2.4), [2.4]);
  assert.deepEqual(niceTicks(0, 0), [0]);
  assert.deepEqual(niceTicks(NaN, 1), []);
  const ticks = niceTicks(0, 10, 5);
  assert.equal(ticks.length >= 2, true);
});

test('gammaToImpedanceAdmittance: match, short, open, inductive (0+j), interior, and NaN', () => {
  // 50 ohm match
  const m = gammaToImpedanceAdmittance(0, 0, 50);
  assert.equal(m.open, false);
  assert.equal(m.short, false);
  assert.equal(m.zReal, 50);
  assert.equal(m.zImag, 0);
  assert.equal(m.r, 1);
  assert.equal(m.x, 0);
  assert.ok(Math.abs(m.yRealMs - 20) < 1e-9);
  assert.equal(m.yImagMs, 0);
  assert.equal(m.vswr, 1);
  assert.equal(m.rlDb, Infinity);
  assert.equal(m.s11Db, null);

  // Short (-1, 0)
  const sh = gammaToImpedanceAdmittance(-1, 0, 50);
  assert.equal(sh.short, true);
  assert.equal(sh.zReal, 0);
  assert.equal(sh.yRealMs, Infinity);
  assert.equal(sh.vswr, Infinity);
  assert.equal(sh.rlDb, 0);

  // Open (1, 0)
  const op = gammaToImpedanceAdmittance(1, 0, 50);
  assert.equal(op.open, true);
  assert.equal(op.zReal, Infinity);
  assert.equal(op.yRealMs, 0);
  assert.equal(op.vswr, Infinity);
  assert.equal(op.rlDb, 0);

  // Pure inductive (0, 1) -> Z = 0 + j50 ohm, Y = 0 - j20 mS, phase = +90 deg
  const ind = gammaToImpedanceAdmittance(0, 1, 50);
  assert.equal(ind.open, false);
  assert.equal(ind.short, false);
  assert.ok(Math.abs(ind.r) < 1e-9);
  assert.ok(Math.abs(ind.x - 1) < 1e-9);
  assert.ok(Math.abs(ind.zReal) < 1e-9);
  assert.ok(Math.abs(ind.zImag - 50) < 1e-9);
  assert.ok(Math.abs(ind.g) < 1e-9);
  assert.ok(Math.abs(ind.b - (-1)) < 1e-9);
  assert.ok(Math.abs(ind.yRealMs) < 1e-9);
  assert.ok(Math.abs(ind.yImagMs - (-20)) < 1e-9);
  assert.ok(Math.abs(ind.phaseDeg - 90) < 1e-9);
  assert.ok(Math.abs(ind.rlDb) < 1e-9);

  // Interior real (0.5, 0) -> Z = 150 ohm, Y = 6.6667 mS, VSWR = 3, RL = 6.0206 dB
  const mid = gammaToImpedanceAdmittance(0.5, 0, 50);
  assert.ok(Math.abs(mid.zReal - 150) < 1e-9);
  assert.ok(Math.abs(mid.yRealMs - (20 / 3)) < 1e-9);
  assert.ok(Math.abs(mid.vswr - 3) < 1e-9);
  assert.ok(Math.abs(mid.rlDb - 6.0205999) < 1e-4);

  // Non-finite inputs
  const bad = gammaToImpedanceAdmittance(NaN, Infinity, 50);
  assert.equal(Number.isNaN(bad.zReal), true);
  assert.equal(Number.isNaN(bad.yRealMs), true);
  assert.equal(bad.s11Db, null);
});

test('i18n includes Loop Bench v4.0 keys in both zh and en', () => {
  for (const required of ['tab.graph', 'curves.toggleQ', 'curves.toggleY', 'curves.btnCompare', 'case.secJacobian', 'case.secSliders', 'modal.exploreGraph']) {
    assert.equal(Object.prototype.hasOwnProperty.call(DICT.zh, required), true, `missing zh.${required}`);
    assert.equal(Object.prototype.hasOwnProperty.call(DICT.en, required), true, `missing en.${required}`);
  }
});

test('polarToXY maps boresight, cardinals, clamping, and non-finite inputs', () => {
  // Boresight 0 deg at max gain -> straight up (200, 50)
  const top = polarToXY(0, 6.8, -23.2, 6.8, 200, 200, 150);
  assert.ok(Math.abs(top.x - 200) < 1e-9);
  assert.ok(Math.abs(top.y - 50) < 1e-9);
  assert.equal(top.clamped, false);

  // +90 deg at max gain -> right (350, 200)
  const right = polarToXY(90, 6.8, -23.2, 6.8, 200, 200, 150);
  assert.ok(Math.abs(right.x - 350) < 1e-9);
  assert.ok(Math.abs(right.y - 200) < 1e-9);

  // 180 deg at max gain -> bottom (200, 350)
  const bottom = polarToXY(180, 6.8, -23.2, 6.8, 200, 200, 150);
  assert.ok(Math.abs(bottom.x - 200) < 1e-9);
  assert.ok(Math.abs(bottom.y - 350) < 1e-9);

  // -90 deg at half range -> left (125, 200)
  const left = polarToXY(-90, -15, -30, 0, 200, 200, 150);
  assert.ok(Math.abs(left.x - 125) < 1e-9);
  assert.ok(Math.abs(left.y - 200) < 1e-9);
  assert.equal(left.norm, 0.5);

  // Below minDb clamps to center
  const low = polarToXY(45, -99, -30, 0, 200, 200, 150);
  assert.equal(low.clamped, true);
  assert.equal(low.r, 0);
  assert.equal(low.x, 200);
  assert.equal(low.y, 200);

  // Non-finite input safely returns center clamped
  const bad = polarToXY(NaN, 0, -30, 0, 200, 200, 150);
  assert.equal(bad.clamped, true);
  assert.equal(bad.r, 0);
});

test('i18n includes Loop Bench v5.0 keys in both zh and en', () => {
  const required = [
    'tab.antenna',
    'antenna.secPolar',
    'antenna.kpiPeak',
    'antenna.kpiHpbw',
    'antenna.kpiFtb',
    'antenna.kpiSll',
    'antenna.kpiXpd',
    'dim.title',
    'dim.solverCheckBadge',
    'bias.title',
    'hg.title',
    'perf.dbSize',
    'perf.hyperedges',
    'perf.backend',
  ];
  for (const key of required) {
    assert.equal(Object.prototype.hasOwnProperty.call(DICT.zh, key), true, `missing zh.${key}`);
    assert.equal(Object.prototype.hasOwnProperty.call(DICT.en, key), true, `missing en.${key}`);
  }
});

test('sketchPointsToMask computes bounds, handles unsorted and invalid inputs', () => {
  assert.equal(sketchPointsToMask([]), null);
  assert.equal(sketchPointsToMask([['bad', NaN], [-1, -10]]), null);

  const mask = sketchPointsToMask([
    [2.6, -8.5],
    [2.2, -12.0],
    [2.4, -26.4],
    [2.5, -18.2],
  ]);
  assert.ok(mask !== null);
  assert.equal(mask.f_min, 2.2);
  assert.equal(mask.f_max, 2.6);
  assert.equal(mask.s11_max, -8.5);
  assert.equal(mask.s11_min, -26.4);
  assert.equal(mask.point_count, 4);

  const single = sketchPointsToMask([[3.5, -15.0]]);
  assert.equal(single.f_min, 3.5);
  assert.equal(single.f_max, 3.5);
  assert.equal(single.s11_max, -15.0);
  assert.equal(single.point_count, 1);
});

test('heatmapCellColor maps empty, sparse, uncalibrated, and covered states deterministically', () => {
  assert.equal(heatmapCellColor(0, 'empty'), '#334155');
  assert.equal(heatmapCellColor(0, 'covered'), '#334155');
  assert.equal(heatmapCellColor(3, 'uncalibrated_low_fidelity'), '#D97706');
  assert.equal(heatmapCellColor(2, 'sparse'), '#B45309');
  assert.equal(heatmapCellColor(6, 'no_measured'), '#0284C7');
  assert.equal(heatmapCellColor(12, 'covered'), '#0D9488');
  assert.equal(heatmapCellColor(7, 'covered'), '#14B8A6');
  assert.equal(heatmapCellColor(3, 'covered'), '#2DD4BF');
  assert.notEqual(heatmapCellColor(0, 'empty'), heatmapCellColor(12, 'covered'));
});

test('i18n includes Loop Bench v6.0 keys in both zh and en', () => {
  const required = [
    'tab.lab',
    'lab.conceptTitle',
    'lab.secXray',
    'lab.secSketch',
    'lab.notSolverBadge',
    'lab.secRadar',
    'lab.secGap',
    'lab.secLineage',
    'lab.whatIfBadge',
    'lab.secDossier',
    'lab.dossierCert',
    'lab.secConflicts',
    'lab.secFeatures',
    'lab.featGroupOn',
    'lab.featGroupOff',
  ];
  for (const key of required) {
    assert.equal(Object.prototype.hasOwnProperty.call(DICT.zh, key), true, `missing zh.${key}`);
    assert.equal(Object.prototype.hasOwnProperty.call(DICT.en, key), true, `missing en.${key}`);
  }
});

test('i18n includes Loop Bench v6.2 keys and updated 31-feature copy in both zh and en', () => {
  const required = [
    'search.federated',
    'search.libPrimary',
    'search.ftsStage',
    'curves.hygieneTitle',
    'curves.hygieneBadge',
    'curves.hygieneNorm',
    'curves.hygieneRecip',
    'curves.hygieneMono',
    'curves.hygieneUnit',
    'curves.hygieneCausalityTitle',
    'curves.hygienePrecursor',
    'curves.hygieneKkResidual',
    'curves.hygieneCausalFlag',
    'curves.hygieneCausalOk',
    'curves.hygieneCausalWarn',
    'curves.hygieneCausalSkipped',
    'curves.hygieneMmTitle',
    'curves.hygieneMmPortMap',
    'curves.hygieneMmSdd11',
    'curves.hygieneMmSdd21',
    'curves.hygieneMmSdc21',
    'curves.hygieneMmCmrr',
    'pareto.robTitle',
    'pareto.robDerivedBadge',
    'pareto.robPlateau',
    'pareto.robModerate',
    'pareto.robCliff',
    'lab.xrayFtsStage',
    'lab.secModelsDoctor',
    'lab.btnModelsDoctor',
    'lab.doctorEps',
    'lab.doctorParsers',
    'lab.doctorDuckdb',
    'lab.doctorDuckdbReady',
    'lab.doctorDuckdbMissing',
    'lab.secPartCompare',
    'lab.btnPartCompare',
    'lab.partCompareEmpty',
    'lab.partCompareNeedNames',
    'lab.secConvergence',
    'lab.btnConvergence',
    'lab.convTotalParsed',
    'lab.convConverged',
    'lab.convEnergyTrapped',
    'lab.convDiverged',
    'lab.secManifest',
    'lab.btnManifestLoad',
    'lab.btnManifestCopy',
    'lab.manifestVer',
    'lab.manifestFeatures',
    'lab.manifestMcpFull',
    'lab.manifestMcpCompact',
  ];
  for (const key of required) {
    assert.equal(Object.prototype.hasOwnProperty.call(DICT.zh, key), true, `missing zh.${key}`);
    assert.equal(Object.prototype.hasOwnProperty.call(DICT.en, key), true, `missing en.${key}`);
  }
  assert.match(DICT.zh['guide.title'], /v6\.2/);
  assert.match(DICT.en['guide.title'], /v6\.2/);
  assert.match(DICT.zh['lab.conceptTitle'], /v6\.2/);
  assert.match(DICT.en['lab.conceptTitle'], /v6\.2/);
  assert.match(DICT.zh['lab.secFeatures'], /31/);
  assert.match(DICT.en['lab.secFeatures'], /31/);
  assert.match(DICT.en['curves.hygieneNorm'], /σ/);
});

test('i18n Wave 1: 6-step spotlight, 3-step quickstart, 14-term glossary, tooltips, and de-AI terms', () => {
  const required = [
    'guide.tryIt', 'guide.skip', 'guide.escHint',
    'qs.summary', 'qs.s1Title', 'qs.s1Desc', 'qs.s1Btn',
    'qs.s2Title', 'qs.s2Desc', 'qs.s2Btn',
    'qs.s3Title', 'qs.s3Desc', 'qs.s3BtnCurves', 'qs.s3BtnGraph',
    'tip.hybrid', 'tip.federated', 'tip.caseSummary', 'tip.priorBounds',
    'tip.waveMask', 'tip.provenance', 'tip.dimensionless', 'tip.paramImpact',
    'tip.retrievalBreakdown', 'tip.failurePatterns', 'tip.versionHistory',
    'tip.conflictCheck', 'tip.derived', 'tip.trajectories', 'tip.digitizedDraft',
    'verify.trajTitle', 'verify.trajBtnPreview', 'verify.trajSummary',
  ];
  for (let i = 1; i <= 6; i += 1) {
    required.push(`guide.s${i}Title`, `guide.s${i}Body`);
  }
  for (let i = 1; i <= 14; i += 1) {
    required.push(`gloss.item${i}Term`, `gloss.item${i}Def`);
  }
  for (const key of required) {
    assert.equal(Object.prototype.hasOwnProperty.call(DICT.zh, key), true, `missing zh.${key}`);
    assert.equal(Object.prototype.hasOwnProperty.call(DICT.en, key), true, `missing en.${key}`);
  }

  const banned = /赋能|一站式|全链路|颠覆|无缝|驾驶舱|外脑|时间机|血缘|超图|反事实|神谕|预言|X-Ray|雷达|盆地|热图|Worked-Case|Context Pack|Prior Pack|离线沉淀|双时态|证据锁定|Holy Trinity|Empower|Seamless|All-in-one|Time-Machine|Cockpit/i;
  for (const lang of ['zh', 'en']) {
    for (const [key, val] of Object.entries(DICT[lang])) {
      assert.equal(banned.test(val), false, `banned/coined term in ${lang}.${key}: ${val}`);
    }
  }
});

test('i18n includes Loop Bench v7.0 causal graph and coupling matrix keys in both zh and en', () => {
  const required = [
    'verify.causalTitle',
    'verify.causalBtnLoad',
    'verify.causalMetaIdle',
    'verify.causalSummary',
    'verify.couplingTitle',
    'verify.couplingBtnLoad',
    'verify.couplingMetaIdle',
    'verify.couplingSummary',
    'tip.wilsonLcb',
    'tip.couplingMatrix',
  ];
  for (const key of required) {
    assert.equal(Object.prototype.hasOwnProperty.call(DICT.zh, key), true, `missing zh.${key}`);
    assert.equal(Object.prototype.hasOwnProperty.call(DICT.en, key), true, `missing en.${key}`);
  }
});

test('i18n includes Loop Bench v8.0 SCM, paper graph, and self-play review keys in both zh and en', () => {
  const required = [
    'verify.scmTitle',
    'verify.scmBtnRun',
    'verify.scmMetaIdle',
    'verify.scmSummary',
    'verify.paperTitle',
    'verify.paperBtnLoad',
    'verify.paperMetaIdle',
    'verify.paperSummary',
    'verify.selfplayTitle',
    'verify.selfplayBtnLoad',
    'verify.selfplayMetaIdle',
    'verify.selfplaySummary',
    'tip.scmDo',
    'tip.paperGraph',
    'tip.selfplayReview',
  ];
  for (const key of required) {
    assert.equal(Object.prototype.hasOwnProperty.call(DICT.zh, key), true, `missing zh.${key}`);
    assert.equal(Object.prototype.hasOwnProperty.call(DICT.en, key), true, `missing en.${key}`);
  }
});

test('layoutScmDagNodes renders 100% of mixed int/string/null tier nodes (W17 blank-SVG regression)', () => {
  const nodes = [
    { id: 'arm_len_mm', tier: 0 },
    { id: 'er_eff', tier: 0, tier_name: 'stackup' },
    { id: 'w_arm_mm', tier: null },
    { id: 'il_db', tier: 1 },
    { id: 's11_db', tier: null },
    { id: 'margin_db', tier: 'spec_margin' },
  ];
  const edges = [
    { src: 'arm_len_mm', dst: 's11_db' },
    { src: 'w_arm_mm', dst: 's11_db' },
    { src: 'w_arm_mm', dst: 'il_db' },
    { src: 's11_db', dst: 'margin_db' },
    { src: 'il_db', dst: 'margin_db' },
  ];
  const { positions, columns } = layoutScmDagNodes(nodes, edges, 480, 180);
  assert.equal(positions.size, nodes.length, 'every node must receive coordinates even when tier is null');
  assert.equal(columns.length >= 2, true);
  for (const n of nodes) {
    const p = positions.get(n.id);
    assert.ok(p, `missing position for ${n.id}`);
    assert.equal(Number.isFinite(p.x), true);
    assert.equal(Number.isFinite(p.y), true);
  }
  // Confirm edges resolve cleanly to non-null endpoints.
  for (const e of edges) {
    assert.ok(positions.get(e.src) && positions.get(e.dst));
  }
});

test('modal dialogs enforce :not([open]) guard and backdrop close/stopPropagation', () => {
  const css = fs.readFileSync(new URL('../../src/design_kb/web_static/app.css', import.meta.url), 'utf8');
  const js = fs.readFileSync(new URL('../../src/design_kb/web_static/app.js', import.meta.url), 'utf8');
  assert.match(css, /dialog\.modal:not\(\[open\]\)\s*\{[^}]*display:\s*none\s*!important[^}]*pointer-events:\s*none\s*!important/s);
  assert.equal(js.includes('function wireModalDialog('), true);
  assert.equal(js.includes('getBoundingClientRect()'), true);
  assert.equal(js.includes('e.stopPropagation()'), true);
  assert.match(js, /wireModalDialog\(document\.getElementById\('gloss'\),\s*document\.getElementById\('glossClose'\)\)/);
});
