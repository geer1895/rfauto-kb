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
  asset: (id, library) => {
    const qs = library && library !== 'primary'
      ? '?' + new URLSearchParams({ library }).toString()
      : '';
    return requestJson('/api/asset/' + encodeURIComponent(id) + qs);
  },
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
  dimensionless: (params) => requestJson('/api/dimensionless?' + new URLSearchParams(params).toString()),
  fidelityBias: (params) => requestJson('/api/fidelity-bias?' + new URLSearchParams(params).toString()),
  hypergraphImpact: (params) => requestJson('/api/hypergraph/impact?' + new URLSearchParams(params).toString()),
  antennaPatterns: (assetId) => {
    const qs = assetId ? '?' + new URLSearchParams({ asset_id: assetId }).toString() : '';
    return requestJson('/api/antenna-patterns' + qs);
  },
  perfStats: () => requestJson('/api/perf-stats'),
  robustness: (params) => requestJson('/api/robustness?' + new URLSearchParams(params).toString()),
  sparamHygiene: (assetId, portMap) => {
    const qs = new URLSearchParams({ asset_id: assetId });
    if (portMap) qs.set('port_map', portMap);
    return requestJson('/api/sparam-hygiene?' + qs.toString());
  },
  modelsDoctor: () => requestJson('/api/models-doctor'),
  manifest: (includeTools = true) => {
    const qs = includeTools ? '' : '?include_tools=0';
    return requestJson('/api/manifest' + qs);
  },
  compareParts: (names, metrics) => {
    const qs = new URLSearchParams({ names });
    if (metrics) qs.set('metrics', metrics);
    return requestJson('/api/compare-parts?' + qs.toString());
  },
  convergence: (solver = 'auto', limit = 100) => {
    const qs = new URLSearchParams({ solver, limit: String(limit) });
    return requestJson('/api/convergence?' + qs.toString());
  },
  verify: (citations) =>
    requestJson('/api/verify', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ citations }),
    }),
  trajectoriesPreview: (params) =>
    requestJson('/api/trajectories/preview?' + new URLSearchParams(params).toString()),
  causalGraph: (params) =>
    requestJson('/api/causal/graph?' + new URLSearchParams(params || {}).toString()),
  couplingCompare: (params) =>
    requestJson('/api/waveform/coupling-compare?' + new URLSearchParams(params || {}).toString()),
  boundsCoverage: () => requestJson('/api/bounds-coverage'),
  privacyLedger: () => requestJson('/api/privacy-ledger'),
  scmCounterfactual: (params) => {
    const body = params || {};
    return requestJson('/api/causal/scm-counterfactual', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
  },
  paperGraph: () => requestJson('/api/papers/graph'),
  selfplayReview: (params) => {
    const qs = new URLSearchParams(params || {}).toString();
    return requestJson('/api/selfplay/review' + (qs ? `?${qs}` : ''));
  },
};
