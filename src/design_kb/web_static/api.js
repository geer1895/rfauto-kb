// Thin API client for all design-kb local HTTP endpoints.

async function requestJson(url, options) {
  const resp = await fetch(url, options);
  let data = null;
  try {
    data = await resp.json();
  } catch {
    data = { error: `HTTP ${resp.status}` };
  }
  return { ok: resp.ok, status: resp.status, data };
}

export const api = {
  status: () => requestJson('/api/status'),
  demoStatus: () => requestJson('/api/demo-status'),
  search: (params) => requestJson('/api/search?' + new URLSearchParams(params).toString()),
  asset: (id) => requestJson('/api/asset/' + encodeURIComponent(id)),
  context: (q) => requestJson('/api/context?' + new URLSearchParams({ q }).toString()),
  prior: (params) => requestJson('/api/prior?' + new URLSearchParams(params).toString()),
  priorSpec: (params) => requestJson('/api/prior-spec?' + new URLSearchParams(params).toString()),
  diagnose: (params) => requestJson('/api/diagnose?' + new URLSearchParams(params).toString()),
  find: (params) => requestJson('/api/find?' + new URLSearchParams(params).toString()),
  compare: (ids) => requestJson('/api/compare?' + new URLSearchParams({ ids: ids.join(',') }).toString()),
  curve: (id) => requestJson('/api/curve?' + new URLSearchParams({ id }).toString()),
  paretoMetrics: (template, allowFake = false) => {
    const qs = new URLSearchParams({ template });
    if (allowFake) qs.set('allow_fake', '1');
    return requestJson('/api/pareto-metrics?' + qs.toString());
  },
  pareto: (qs) => requestJson('/api/pareto?' + qs.toString()),
  workedCase: (params) => requestJson('/api/case?' + new URLSearchParams(params).toString()),
  accelerate: (params) => requestJson('/api/accelerate?' + new URLSearchParams(params).toString()),
  nearestEval: (params) => requestJson('/api/nearest-eval?' + new URLSearchParams(params).toString()),
  waveSearch: (params) => requestJson('/api/wave-search?' + new URLSearchParams(params).toString()),
  waveformFeatures: (assetId, band) => {
    const qs = new URLSearchParams({ asset_id: assetId });
    if (band) qs.set('band', band);
    return requestJson('/api/waveform-features?' + qs.toString());
  },
  compareCurves: (a, b, band) => {
    const qs = new URLSearchParams({ a, b });
    if (band) qs.set('band', band);
    return requestJson('/api/compare-curves?' + qs.toString());
  },
  jacobian: (params) => requestJson('/api/jacobian?' + new URLSearchParams(params).toString()),
  consolidate: (template) => {
    const qs = template ? '?' + new URLSearchParams({ template }).toString() : '';
    return requestJson('/api/consolidate' + qs);
  },
  graph: (assetId, hops = 2, limit = 80) =>
    requestJson('/api/graph/' + encodeURIComponent(assetId) + '?' + new URLSearchParams({ hops: String(hops), limit: String(limit) }).toString()),
  verify: (citations) =>
    requestJson('/api/verify', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ citations }),
    }),
};
