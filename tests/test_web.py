from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

from conftest import make_ingestor
from design_kb.config import LibraryConfig, RootConfig
from design_kb.contracts import AssetDraft, FileRecord
from design_kb.web import build_app


def _get(url: str) -> tuple[int, str, str]:
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            return resp.status, resp.headers.get("Content-Type", ""), resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers.get("Content-Type", ""), exc.read().decode("utf-8")


def _post(url: str, payload: object) -> tuple[int, str]:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8")


def test_local_web_ui_serves_search_prior_diagnose_and_verify(tmp_path: Path, home: Path, data: Path) -> None:
    data.mkdir()
    (data / "guide.md").write_text("# Wilkinson Guide\nThe arm length is 20.5 mm on RO4350B.\n", encoding="utf-8")
    store, ingestor = make_ingestor(home)
    ingestor.scan(RootConfig(name="docs", path=data))

    def _seed(rel: str, drafts: list[AssetDraft]) -> None:
        p = data / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("# seeded\n", encoding="utf-8")
        fid = store.upsert_file(
            FileRecord(
                path=p,
                rel_path=rel,
                name=p.name,
                ext=p.suffix.lstrip("."),
                size=10,
                mtime_ns=1,
                content_sha256=rel.ljust(64, "0")[:64],
                root_id="docs",
                root_path=data,
            )
        )
        store.replace_assets(
            fid, drafts, content_sha256=rel.ljust(64, "0")[:64], connector_id="test", connector_version="1"
        )

    _seed(
        "knowledge/rules.yaml",
        [
            AssetDraft(
                kind="rule",
                title="rule R002 · S11 谐振频率偏高",
                locator="rules.R002",
                text="R002\ndiagnosis\nS11 谐振频率偏高\n检查馈电位置是否过短\nwilkinson_power_divider",
                fields={
                    "id": "R002",
                    "category": "diagnosis",
                    "description": "S11 谐振频率偏高",
                    "formula": "检查馈电位置是否过短",
                    "applicable_models": ["wilkinson_power_divider"],
                },
            )
        ],
    )
    _seed(
        "runs/run_w1/meta.json",
        [
            AssetDraft(
                kind="design_run",
                title="wilkinson_power_divider openems",
                locator="run",
                text="wilkinson_power_divider openems 2.4 GHz ro4350b",
                fields={
                    "run_id": "run_w1",
                    "template_family": "wilkinson_power_divider",
                    "fidelity_tier": "openems",
                    "channel": "openems",
                    "band_ghz": [2.3, 2.5],
                    "substrate": "ro4350b",
                    "cost": 0.25,
                    "bounds": {"arm_len_mm": {"low": 18.0, "high": 23.0}},
                },
            ),
            AssetDraft(
                kind="eval_point",
                title="trial 1",
                locator="trial 1",
                text="trial 1 cost 0.25",
                fields={
                    "run_id": "run_w1",
                    "template_family": "wilkinson_power_divider",
                    "fidelity_tier": "openems",
                    "channel": "openems",
                    "band_ghz": [2.3, 2.5],
                    "substrate": "ro4350b",
                    "trial_number": 1,
                    "cost": 0.25,
                    "params": {"arm_len_mm": 20.5},
                },
            ),
        ],
    )
    store.commit()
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
        assert code == 200 and "text/html" in ctype and "先验范围" in html and "调参诊断" in html

        code, _, raw_status = _get(f"{base}/api/status")
        status = json.loads(raw_status)
        assert code == 200 and status["files"] == 3 and "wilkinson_power_divider" in status["templates"]

        code, _, raw_search = _get(f"{base}/api/search?q=20.5&mode=word")
        found = json.loads(raw_search)
        assert code == 200 and found["total"] >= 1
        aid = found["hits"][0]["asset_id"]

        code, _, raw_asset = _get(f"{base}/api/asset/{aid}")
        assert code == 200 and "20.5" in json.loads(raw_asset)["text"]

        code, _, _ = _get(f"{base}/api/asset/does-not-exist")
        assert code == 404

        code, _, raw_ctx = _get(f"{base}/api/context?q=Wilkinson")
        assert code == 200 and "items" in json.loads(raw_ctx)

        code, _, raw_prior = _get(f"{base}/api/prior?template=wilkinson_power_divider&method=iqr")
        prior = json.loads(raw_prior)
        assert code == 200 and prior["recommended_bounds"]["arm_len_mm"]["low"] <= 20.5

        code, _, raw_diag = _get(f"{base}/api/diagnose?q=wilkinson%20S11%20%E8%B0%90%E6%8C%AF%E5%81%8F%E9%AB%98")
        diag = json.loads(raw_diag)
        assert code == 200 and diag["rules"] and diag["citations"]

        code, raw_ver = _post(f"{base}/api/verify", {"citations": diag["citations"]})
        ver = json.loads(raw_ver)
        assert code == 200 and ver["verified"] >= 1 and ver["failed"] == 0

        bad_code, _ = _post(f"{base}/api/verify", {"citations": "bad"})
        assert bad_code == 400

        c_ps, _, raw_ps = _get(f"{base}/api/prior-spec?template=wilkinson_power_divider&method=iqr")
        assert c_ps == 200 and json.loads(raw_ps)["derived"] is True

        c_fd, _, raw_fd = _get(f"{base}/api/find?band=2.3,2.5&substrate=ro4350b")
        fd = json.loads(raw_fd)
        assert c_fd == 200 and fd["total_matches"] >= 1

        run_hits = json.loads(_get(f"{base}/api/search?kind=design_run&mode=word")[2])["hits"]
        pt_hits = json.loads(_get(f"{base}/api/search?kind=eval_point&mode=word")[2])["hits"]
        c_cmp, _, raw_cmp = _get(f"{base}/api/compare?ids={run_hits[0]['asset_id']},{pt_hits[0]['asset_id']}")
        assert c_cmp == 200 and json.loads(raw_cmp)["n_assets"] == 2
    finally:
        server.shutdown()
        server.server_close()
        srv_store.close()
