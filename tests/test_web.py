from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

from conftest import make_ingestor
from design_kb.config import LibraryConfig, RootConfig
from design_kb.web import build_app


def _get(url: str) -> tuple[int, str, str]:
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            return resp.status, resp.headers.get("Content-Type", ""), resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers.get("Content-Type", ""), exc.read().decode("utf-8")


def test_local_web_ui_serves_status_search_asset_and_context(tmp_path: Path, home: Path, data: Path) -> None:
    data.mkdir()
    (data / "guide.md").write_text("# Wilkinson Guide\nThe arm length is 20.5 mm on RO4350B.\n", encoding="utf-8")
    store, ingestor = make_ingestor(home)
    ingestor.scan(RootConfig(name="docs", path=data))
    store.close()
    cfg = LibraryConfig(home=home, roots=[RootConfig(name="docs", path=data)])
    cfg.save()

    server, srv_store = build_app(home, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        code, ctype, html = _get(f"{base}/")
        assert code == 200 and "text/html" in ctype and "design-kb" in html

        code, _, raw_status = _get(f"{base}/api/status")
        status = json.loads(raw_status)
        assert code == 200 and status["files"] == 1 and status["assets"] >= 1

        code, _, raw_search = _get(f"{base}/api/search?q=20.5&mode=word")
        found = json.loads(raw_search)
        assert code == 200 and found["total"] >= 1
        aid = found["hits"][0]["asset_id"]

        code, _, raw_asset = _get(f"{base}/api/asset/{aid}")
        assert code == 200 and "20.5 mm" in json.loads(raw_asset)["text"]

        code, _, _ = _get(f"{base}/api/asset/does-not-exist")
        assert code == 404

        code, _, raw_ctx = _get(f"{base}/api/context?q=Wilkinson")
        ctx = json.loads(raw_ctx)
        assert code == 200 and "items" in ctx
    finally:
        server.shutdown()
        server.server_close()
        srv_store.close()
