// View 5: Interactive SVG Provenance Graph Explorer (1-2 hop subgraph).

import { api } from './api.js';
import { t } from './i18n.js';
import { clearEl, makeEl, renderEmpty, state } from './state.js';
import { renderGraphSvg } from './viz.js';

export function initGraphView({ openAsset }) {
  const seedEl = document.getElementById('graphSeed');
  const hopsEl = document.getElementById('graphHops');
  const metaEl = document.getElementById('graphMeta');
  const bodyEl = document.getElementById('graphBody');
  const btnLoad = document.getElementById('btnGraphLoad');
  const btnOpenCenter = document.getElementById('btnGraphOpenCenter');

  function renderGraph(data) {
    clearEl(bodyEl);
    const nodes = data.nodes || [];
    const edges = data.edges || [];
    if (!nodes.length) {
      renderEmpty(bodyEl, t('graph.empty'));
      return;
    }

    const svgCard = makeEl('div', 'rf-card');
    renderGraphSvg(svgCard, data, {
      onRecenter: (nextId) => loadGraph(nextId),
      onOpenAsset: (id) => openAsset(id),
      emptyText: t('graph.empty'),
    });

    // Kind color legend
    const legend = makeEl('div', 'legend');
    const kinds = Array.from(new Set(nodes.map((n) => n.kind || 'unknown'))).sort();
    for (const k of kinds) {
      const item = makeEl('span', 'legend-item');
      const dot = makeEl('i', `legend-dot graph-kind-${k}`);
      item.appendChild(dot);
      item.appendChild(document.createTextNode(k));
      legend.appendChild(item);
    }
    svgCard.appendChild(legend);
    bodyEl.appendChild(svgCard);

    // Reachable node list for quick scanning & click-to-recenter
    const listCard = makeEl('div', 'rf-card');
    listCard.appendChild(makeEl('h4', '', `${t('graph.nodesTitle')} (${nodes.length} · ${edges.length} edges)`));
    const tbl = makeEl('table');
    const thead = makeEl('thead');
    const hr = makeEl('tr');
    ['hop', 'kind', 'title', 'asset_id', 'why'].forEach((h) => hr.appendChild(makeEl('th', '', h)));
    thead.appendChild(hr);
    tbl.appendChild(thead);
    const tbody = makeEl('tbody');
    for (const n of nodes) {
      const tr = makeEl('tr', n.id === data.center ? 'graph-row-center' : '');
      tr.appendChild(makeEl('td', 'num', String(n.hops ?? 0)));
      const tdK = makeEl('td');
      tdK.appendChild(makeEl('span', 'kind', n.kind || 'unknown'));
      tr.appendChild(tdK);
      tr.appendChild(makeEl('td', '', n.title || n.id));
      const tdId = makeEl('td');
      tdId.appendChild(makeEl('code', '', n.id));
      tr.appendChild(tdId);
      tr.appendChild(makeEl('td', 'src', n.why || ''));
      tr.style.cursor = 'pointer';
      tr.addEventListener('click', () => {
        if (n.id === data.center) openAsset(n.id);
        else loadGraph(n.id);
      });
      tbody.appendChild(tr);
    }
    tbl.appendChild(tbody);
    listCard.appendChild(tbl);
    bodyEl.appendChild(listCard);
  }

  async function loadGraph(overrideId) {
    const id = String(overrideId !== undefined ? overrideId : (seedEl.value || '')).trim();
    if (!id) {
      metaEl.textContent = t('graph.metaIdle');
      return;
    }
    seedEl.value = id;
    const hops = Number(hopsEl.value) === 1 ? 1 : 2;
    metaEl.textContent = t('common.loading');
    const { ok, status, data } = await api.graph(id, hops, 80);
    if (!ok || !data || data.error) {
      metaEl.textContent = t('common.error', { msg: (data && data.error) || `HTTP ${status}` });
      clearEl(bodyEl);
      renderEmpty(bodyEl, (data && data.error) || t('graph.empty'));
      btnOpenCenter.classList.add('hidden');
      return;
    }
    state.lastGraphData = data;
    metaEl.textContent = `${data.center} · ${(data.nodes || []).length} nodes · ${(data.edges || []).length} edges · ${hops} hop(s)`;
    btnOpenCenter.classList.toggle('hidden', !data.center || String(data.center).startsWith('note:'));
    renderGraph(data);
  }

  if (btnLoad) btnLoad.addEventListener('click', () => loadGraph());
  if (seedEl) {
    seedEl.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') loadGraph();
    });
  }
  if (hopsEl) {
    hopsEl.addEventListener('change', () => {
      if (seedEl.value.trim()) loadGraph();
    });
  }
  if (btnOpenCenter) {
    btnOpenCenter.addEventListener('click', () => {
      if (state.lastGraphData && state.lastGraphData.center) {
        openAsset(state.lastGraphData.center);
      }
    });
  }

  return {
    loadGraph,
    rerender: () => {
      if (state.lastGraphData) renderGraph(state.lastGraphData);
    },
  };
}
