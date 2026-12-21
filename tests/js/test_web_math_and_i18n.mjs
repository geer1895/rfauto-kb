import assert from 'node:assert/strict';
import test from 'node:test';

import { DICT, setLang, t } from '../../src/design_kb/web_static/i18n.js';
import {
  buildPairedTrace,
  clampGamma,
  downsamplePoints,
  gammaToImpedance,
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
  assert.ok(ticks.length >= 2);
});
