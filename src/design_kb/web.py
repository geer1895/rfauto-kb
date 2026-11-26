"""Minimal read-only local loopback web UI for searching and inspecting a library."""

from __future__ import annotations

import json
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from .config import LibraryConfig
from .context import context_pack
from .service import search_assets
from .store import Store
from .vectors import encoder_cached, reranker_cached

_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>design-kb · Local Library</title>
<style>
  :root { --bg: #0f1419; --card: #182028; --ink: #e8eef4; --muted: #93a1b0; --accent: #38bdf8; --line: #27323f; }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: system-ui, -apple-system, sans-serif; background: var(--bg); color: var(--ink); line-height: 1.5; }
  header { padding: 16px 24px; border-bottom: 1px solid var(--line); display: flex; flex-wrap: wrap; gap: 12px; align-items: center; justify-content: space-between; }
  header h1 { margin: 0; font-size: 18px; letter-spacing: 0.3px; }
  .pill { font-size: 12px; color: var(--muted); background: var(--card); border: 1px solid var(--line); padding: 4px 10px; border-radius: 999px; }
  main { max-width: 1080px; margin: 20px auto; padding: 0 20px 40px; }
  .bar { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 16px; }
  input, select, button { background: var(--card); color: var(--ink); border: 1px solid var(--line); border-radius: 6px; padding: 9px 12px; font-size: 14px; }
  input#q { flex: 1 1 320px; }
  button { background: var(--accent); color: #081018; font-weight: 600; border: none; cursor: pointer; }
  button.sec { background: var(--card); color: var(--ink); border: 1px solid var(--line); }
  .meta { color: var(--muted); font-size: 13px; margin-bottom: 12px; }
  .hit { background: var(--card); border: 1px solid var(--line); border-radius: 8px; padding: 14px 16px; margin-bottom: 10px; cursor: pointer; }
  .hit:hover { border-color: var(--accent); }
  .hit-head { display: flex; flex-wrap: wrap; gap: 8px; align-items: baseline; justify-content: space-between; }
  .kind { font-size: 11px; text-transform: uppercase; color: var(--accent); border: 1px solid var(--accent); padding: 1px 6px; border-radius: 4px; }
  .title { font-weight: 600; margin-left: 6px; }
  .scores { font-size: 12px; color: var(--muted); font-family: monospace; }
  .src { font-size: 12px; color: var(--muted); margin-top: 4px; word-break: break-all; }
  .snip { margin-top: 8px; font-size: 13px; color: #cfd8e3; white-space: pre-wrap; }
  dialog { background: var(--card); color: var(--ink); border: 1px solid var(--line); border-radius: 10px; max-width: 860px; width: 92%; max-height: 85vh; padding: 20px; }
  dialog::backdrop { background: rgba(0, 0, 0, 0.7); }
  pre { background: #0b0f14; border: 1px solid var(--line); border-radius: 6px; padding: 12px; overflow: auto; max-height: 36vh; font-size: 12px; white-space: pre-wrap; }
</style>
</head>
<body>
<header>
  <h1>design-kb <span class="pill" id="stats">loading...</span></h1>
  <div class="pill" id="models"></div>
</header>
<main>
  <div class="bar">
    <input id="q" placeholder="输入工程问题、参数或报错（支持中英文跨语言检索）..." autofocus>
    <select id="mode">
      <option value="auto">auto (hybrid)</option>
      <option value="hybrid">hybrid</option>
      <option value="vector">vector</option>
      <option value="word">word</option>
    </select>
    <input id="kind" placeholder="kind (可选)" style="width:120px">
    <input id="root" placeholder="root (可选)" style="width:120px">
    <button id="btnSearch">检索</button>
    <button id="btnCtx" class="sec">Context Pack</button>
  </div>
  <div class="meta" id="meta">输入关键词回车开始检索。</div>
  <div id="results"></div>
</main>
<dialog id="dlg">
  <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;">
    <strong id="dlgTitle"></strong>
    <button class="sec" onclick="document.getElementById('dlg').close()">关闭</button>
  </div>
  <div class="src" id="dlgSrc"></div>
  <h4>Text</h4>
  <pre id="dlgText"></pre>
  <h4>Fields</h4>
  <pre id="dlgFields"></pre>
</dialog>
<script>
const $ = (id) => document.getElementById(id);
async function loadStatus() {
  const r = await fetch('/api/status');
  const d = await r.json();
  $('stats').textContent = `${d.files.toLocaleString()} files · ${d.assets.toLocaleString()} assets · ${d.roots.map(x=>x.name).join(', ')}`;
  $('models').textContent = `enc: ${d.models.vector_encoder || 'off'} | rr: ${d.models.reranker || 'off'}`;
}
function fmtScores(h) {
  const p = [];
  if (h.coverage !== null && h.coverage !== undefined) p.push(`cov ${(h.coverage*100).toFixed(0)}%`);
  if (h.similarity !== undefined) p.push(`sim ${Number(h.similarity).toFixed(3)}`);
  if (h.rerank_score !== undefined) p.push(`rr ${Number(h.rerank_score).toFixed(3)}`);
  if (h.retrieval_mode) p.push(h.retrieval_mode);
  return p.join(' · ');
}
async function openAsset(id) {
  const r = await fetch('/api/asset/' + encodeURIComponent(id));
  if (!r.ok) return;
  const a = await r.json();
  $('dlgTitle').textContent = `[${a.kind}] ${a.title}`;
  $('dlgSrc').textContent = (a.files || []).map(f => `${f.root}:${f.rel_path}`).join(' | ') + (a.locator ? `  (${a.locator})` : '') + `  id=${a.asset_id}`;
  $('dlgText').textContent = a.text || '(empty)';
  $('dlgFields').textContent = JSON.stringify(a.fields || {}, null, 2);
  $('dlg').showModal();
}
async function doSearch() {
  const q = $('q').value.trim();
  const mode = $('mode').value;
  const kind = $('kind').value.trim();
  const root = $('root').value.trim();
  const p = new URLSearchParams({q, mode, limit: '20'});
  if (kind) p.set('kind', kind);
  if (root) p.set('root', root);
  $('meta').textContent = '检索中...';
  const t0 = performance.now();
  const r = await fetch('/api/search?' + p.toString());
  const d = await r.json();
  const ms = (performance.now() - t0).toFixed(0);
  if (d.error) { $('meta').textContent = '错误: ' + d.error; return; }
  $('meta').textContent = `命中 ${(d.total||0).toLocaleString()} 条，显示 ${(d.hits||[]).length} 条（${ms} ms）`;
  const box = $('results');
  box.innerHTML = '';
  for (const h of (d.hits || [])) {
    const el = document.createElement('div');
    el.className = 'hit';
    const src = (h.files || []).map(f => `${f.root}:${f.path}`).join(' | ');
    el.innerHTML = `<div class="hit-head"><div><span class="kind"></span><span class="title"></span></div><span class="scores"></span></div><div class="src"></div><div class="snip"></div>`;
    el.querySelector('.kind').textContent = h.kind;
    el.querySelector('.title').textContent = h.title;
    el.querySelector('.scores').textContent = fmtScores(h);
    el.querySelector('.src').textContent = `${src}  ${h.locator || ''}  id=${h.asset_id}`;
    el.querySelector('.snip').textContent = h.snippet || '';
    el.onclick = () => openAsset(h.asset_id);
    box.appendChild(el);
  }
}
async function doContext() {
  const q = $('q').value.trim();
  if (!q) return;
  $('meta').textContent = '生成 Context Pack 中...';
  const t0 = performance.now();
  const r = await fetch('/api/context?' + new URLSearchParams({q}).toString());
  const d = await r.json();
  const ms = (performance.now() - t0).toFixed(0);
  $('meta').textContent = `Context Pack: ${d.facets.summary} | ${d.items.length} items (${ms} ms)`;
  const box = $('results');
  box.innerHTML = '';
  for (const it of (d.items || [])) {
    const el = document.createElement('div');
    el.className = 'hit';
    const s = it.source || {};
    el.innerHTML = `<div class="hit-head"><div><span class="kind"></span><span class="title"></span></div><span class="scores"></span></div><div class="src"></div><div class="snip"></div>`;
    el.querySelector('.kind').textContent = it.kind;
    el.querySelector('.title').textContent = it.title;
    el.querySelector('.scores').textContent = `score ${it.score}`;
    el.querySelector('.src').textContent = `${s.root || '?'}:${s.path || '?'}  ${s.locator || ''}  id=${s.asset_id || ''}`;
    el.querySelector('.snip').textContent = it.text || '';
    if (s.asset_id) el.onclick = () => openAsset(s.asset_id);
    box.appendChild(el);
  }
}
$('btnSearch').onclick = doSearch;
$('btnCtx').onclick = doContext;
$('q').addEventListener('keydown', (e) => { if (e.key === 'Enter') doSearch(); });
loadStatus();
</script>
</body>
</html>
"""


def build_app(
    home: str | Path | None = None,
    *,
    host: str = "127.0.0.1",
    port: int = 8780,
) -> tuple[ThreadingHTTPServer, Store]:
    """Create the local HTTP web UI server and return ``(server, store)``."""
    config = LibraryConfig.load(home)
    store = Store.open(config.home / "dkb.sqlite3", threaded=True)
    lock = threading.RLock()

    def _encoder():
        spec = config.models.vector_encoder
        return encoder_cached(spec) if spec else None

    def _reranker():
        spec = config.models.reranker
        return reranker_cached(spec) if spec else None

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return  # keep terminal output clean during library browsing

        def _send_json(self, status: int, payload: Any) -> None:
            body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            if path == "/" or path == "/index.html":
                body = _HTML.encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if path == "/api/status":
                with lock:
                    data = store.status()
                data["models"] = {
                    "vector_encoder": config.models.vector_encoder,
                    "reranker": config.models.reranker,
                }
                self._send_json(HTTPStatus.OK, data)
                return

            if path == "/api/search":
                q = (qs.get("q") or [""])[0].strip() or None
                mode = (qs.get("mode") or ["auto"])[0]
                kinds = [v.strip() for v in qs.get("kind", []) if v.strip()]
                roots = [v.strip() for v in qs.get("root", []) if v.strip()]
                try:
                    limit = max(1, min(int((qs.get("limit") or ["20"])[0]), 100))
                    offset = max(0, int((qs.get("offset") or ["0"])[0]))
                except ValueError:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "limit and offset must be integers"})
                    return
                with lock:
                    try:
                        enc = _encoder() if mode != "word" else None
                        rr = _reranker() if mode not in ("word", "vector") else None
                        res = search_assets(
                            store,
                            text=q,
                            kinds=kinds or None,
                            roots=roots or None,
                            limit=limit,
                            offset=offset,
                            encoder=enc,
                            reranker=rr,
                            mode=mode,
                        )
                    except (ValueError, RuntimeError, OSError) as exc:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc), "total": 0, "hits": []})
                        return
                self._send_json(HTTPStatus.OK, res)
                return

            if path.startswith("/api/asset/"):
                aid = unquote(path[len("/api/asset/"):]).strip()
                with lock:
                    asset = store.get_asset(aid)
                if asset is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": f"no such asset: {aid}"})
                    return
                self._send_json(HTTPStatus.OK, asset)
                return

            if path == "/api/context":
                q = (qs.get("q") or [""])[0].strip()
                if not q:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "query parameter q is required"})
                    return
                allow_fake = (qs.get("allow_fake") or ["false"])[0].lower() in ("1", "true", "yes")
                try:
                    budget = max(200, min(int((qs.get("budget") or ["6000"])[0]), 50000))
                except ValueError:
                    budget = 6000
                with lock:
                    pack = context_pack(
                        store, q, budget_chars=budget, allow_fake=allow_fake,
                        encoder=_encoder(), reranker=_reranker(),
                    )
                self._send_json(HTTPStatus.OK, pack)
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"unknown endpoint: {path}"})

    server = ThreadingHTTPServer((host, int(port)), Handler)
    return server, store


def serve_http(
    home: str | Path | None = None,
    *,
    host: str = "127.0.0.1",
    port: int = 8780,
) -> None:
    """Serve the read-only local web UI until interrupted."""
    if host not in ("127.0.0.1", "localhost", "::1"):
        print(
            "warning: binding to a non-loopback address exposes every indexed file to the network.",
            flush=True,
        )
    server, store = build_app(home, host=host, port=port)
    actual_port = server.server_address[1]
    print(f"design-kb web UI listening on http://{host}:{actual_port}/", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        store.close()
