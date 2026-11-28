from __future__ import annotations

import json
import math
import re
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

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


def _seed(store, data: Path, rel: str, drafts: list[AssetDraft]) -> None:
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


def test_curve_smith_and_pareto_views(tmp_path: Path, home: Path, data: Path) -> None:
    data.mkdir()
    (data / "runs" / "one").mkdir(parents=True)
    (data / "runs" / "one" / "divider.s2p").write_text(
        "! a divider curve\n# GHZ S RI R 50\n"
        "1.0  0.1 0.0  0.9 0.0  0.01 0.0  0.3 0.0\n"
        "2.0  0.05 -0.05  0.95 0.0  0.02 0.0  0.2 0.0\n"
        "3.0  0.03 0.01  0.92 -0.05  0.03 0.0  0.1 0.0\n",
        encoding="utf-8",
    )
    (data / "runs" / "two").mkdir(parents=True)
    (data / "runs" / "two" / "dbonly.s2p").write_text(
        "# GHZ S DB R 50\n1.0 -20 0 -0.92 10 -40 20 -10.6 0\n2.0 -26 -30 -1.2 5 -34 15 -14 0\n",
        encoding="utf-8",
    )
    (data / "runs" / "three").mkdir(parents=True)
    (data / "runs" / "three" / "sparams.csv").write_text(
        "freq_hz,re_S11,im_S11,re_S21,im_S21\n"
        "2e9,0.1,0.0,0.9,0.0\n2.1e9,0.2,0.0,0.8,0.0\n2.2e9,0.0,0.0,0.5,0.0\n",
        encoding="utf-8",
    )
    (data / "runs" / "four").mkdir(parents=True)
    (data / "runs" / "four" / "lost.s2p").write_text(
        "# GHZ S RI R 50\n1.0 0.1 0 0.9 0 0.01 0 0.3 0\n", encoding="utf-8"
    )
    store, ingestor = make_ingestor(home)
    ingestor.scan(RootConfig(name="docs", path=data))

    def run_draft(run_id: str, params: dict, outcome: dict, cost: float) -> AssetDraft:
        return AssetDraft(
            kind="design_run",
            title=f"hairpin_filter {run_id}",
            locator="run",
            text=f"hairpin_filter {run_id}",
            fields={
                "run_id": run_id,
                "template_family": "hairpin_filter",
                "fidelity_tier": "openems",
                "channel": "openems",
                "cost": cost,
                "params": params,
                "outcome": outcome,
            },
        )

    # run_a is the best recorded il, run_c the best recorded s11; run_d strictly
    # dominates run_b, so the front is {a, c, d} and b and e are the dimmed tail.
    _seed(store, data, "knowledge/runs_a.json", [run_draft("run_a", {"w_mm": 0.5}, {"s11_db": -15.0, "il_db": -2.0}, 0.5)])
    _seed(store, data, "knowledge/runs_b.json", [run_draft("run_b", {"w_mm": 0.8}, {"s11_db": -22.0, "il_db": -1.2}, 0.9)])
    _seed(store, data, "knowledge/runs_c.json", [run_draft("run_c", {"w_mm": 1.2}, {"s11_db": -30.0, "il_db": -0.5}, 2.0)])
    _seed(store, data, "knowledge/runs_d.json", [run_draft("run_d", {"w_mm": 1.0}, {"s11_db": -26.0, "il_db": -1.5}, 1.2)])
    _seed(
        store,
        data,
        "knowledge/point_e.json",
        [
            AssetDraft(
                kind="eval_point",
                title="hairpin_filter trial 1",
                locator="trial 1",
                text="trial 1",
                fields={
                    "run_id": "run_a",
                    "template_family": "hairpin_filter",
                    "fidelity_tier": "openems",
                    "channel": "openems",
                    "trial_number": 1,
                    "cost": 0.2,
                    "params": {"w_mm": 0.65},
                    "metrics": {"s11_db": -18.0, "il_db": -0.9},
                },
            )
        ],
    )
    # A title that is markup: the JSON API sends it back as recorded; the page must never run it.
    _seed(
        store,
        data,
        "knowledge/hostile.json",
        [
            AssetDraft(
                kind="rule",
                title="<script>alert(1)</script>",
                locator="rules.XSS",
                text="hostile title <script>alert(1)</script>",
                fields={"id": "XSS", "description": "<script>alert(1)</script>", "formula": "1"},
            )
        ],
    )
    # A curve whose recorded source sits inside an archive: metadata only, unreadable from here.
    _seed(
        store,
        data,
        "bundle.zip#inner/curve.s2p",
        [
            AssetDraft(
                kind="s_param",
                title="archived curve",
                locator="root",
                text="archived curve",
                fields={"file": "curve.s2p", "format": "RI", "n_ports": 2},
            )
        ],
    )

    curve_ids = {
        row["rel_path"]: row["asset_id"]
        for row in store.conn.execute(
            "SELECT a.asset_id, f.rel_path FROM assets a "
            "JOIN file_assets fa ON fa.asset_id = a.asset_id "
            "JOIN files f ON f.file_id = fa.file_id WHERE a.kind = 's_param'"
        )
    }
    rid = curve_ids["runs/one/divider.s2p"]
    did = curve_ids["runs/two/dbonly.s2p"]
    cid = curve_ids["runs/three/sparams.csv"]
    lost_id = curve_ids["runs/four/lost.s2p"]
    archive_id = curve_ids["bundle.zip#inner/curve.s2p"]
    run_ids = {
        row[0]: row[1]
        for row in store.conn.execute(
            "SELECT json_extract(fields_json, '$.run_id'), asset_id FROM assets WHERE kind = 'design_run'"
        )
    }
    hostile_id = store.conn.execute("SELECT asset_id FROM assets WHERE kind = 'rule'").fetchone()[0]
    eval_id = store.conn.execute("SELECT asset_id FROM assets WHERE kind = 'eval_point'").fetchone()[0]

    store.commit()
    store.close()
    (data / "runs" / "four" / "lost.s2p").unlink()  # the source vanished after the scan
    cfg = LibraryConfig(home=home, roots=[RootConfig(name="docs", path=data)])
    cfg.save()

    server, srv_store = build_app(home, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"

        # ---- the page itself: every tab, no external reference, escaped markup
        code, ctype, html = _get(f"{base}/")
        assert code == 200 and "text/html" in ctype
        for label in ("检索 / Context", "先验范围", "调参诊断", "按指标找设计",
                      "S参数曲线 (Curves / Smith)", "权衡 (Pareto)", "引文核验"):
            assert label in html
        assert 'id="pane-curves"' in html and 'id="pane-pareto"' in html
        # two complete themes (墨 dark default, 纸 light) with a remembered switch
        assert 'data-theme="light"' in html and "dkb-theme" in html
        assert html.count("data-set-theme") == 2
        assert not re.search(r"(src|href)\s*=\s*[\"']?\s*(https?:)?//", html)
        assert "<link" not in html and "@import" not in html and "url(" not in html
        assert not re.search(r"<script[^>]+src", html)
        script = re.search(r"<script>(.*)</script>", html, re.S).group(1)
        for m in re.finditer(r"\.innerHTML\s*=", script):
            end = script.find(";", m.start())
            seg = script[m.start(): end if end != -1 else len(script)]
            assert "${" not in seg or "esc(" in seg, f"unescaped innerHTML near {seg[:100]!r}"

        # ---- a hostile title comes back from the JSON API as sent (the API is JSON)
        code, _, raw = _get(f"{base}/api/asset/{hostile_id}")
        assert code == 200 and json.loads(raw)["title"] == "<script>alert(1)</script>"

        # ---- /api/curve on a Touchstone RI file
        code, _, raw = _get(f"{base}/api/curve?id={rid}")
        curve = json.loads(raw)
        assert code == 200 and curve["asset_id"] == rid and curve["format"] == "RI"
        assert "NaN" not in raw and "Infinity" not in raw
        assert curve["freq_hz"] == [1e9, 2e9, 3e9]
        assert curve["db"]["S11"][0] == pytest.approx(-20.0)
        assert curve["db"]["S11"][1] == pytest.approx(10 * math.log10(0.05 ** 2 + 0.05 ** 2), abs=1e-3)
        assert curve["db"]["S21"][1] == pytest.approx(20 * math.log10(0.95), abs=1e-3)
        assert curve["s11"] == [[0.1, 0.0], [0.05, -0.05], [0.03, 0.01]]
        assert curve["band_ghz"] is None  # nothing recorded, and the run lookup finds none

        # ---- a dB-only file: series yes, complex S11 no, with the reason
        code, _, raw = _get(f"{base}/api/curve?id={did}")
        curve = json.loads(raw)
        assert code == 200 and curve["format"] == "DB"
        assert "NaN" not in raw and "Infinity" not in raw
        assert curve["s11"] is None
        assert curve["db"]["S11"] == [-20.0, -26.0]
        assert "without phase" in curve["note"] and "Smith" in curve["note"]

        # ---- the run-folder CSV layout, with a recorded zero magnitude kept as null dB
        code, _, raw = _get(f"{base}/api/curve?id={cid}")
        curve = json.loads(raw)
        assert code == 200 and curve["freq_hz"] == [2e9, 2.1e9, 2.2e9]
        assert "NaN" not in raw and "Infinity" not in raw
        assert curve["s11"] == [[0.1, 0.0], [0.2, 0.0], [0.0, 0.0]]
        assert curve["db"]["S11"][2] is None and "exactly 0" in curve["note"]
        assert curve["db"]["S21"][0] == pytest.approx(20 * math.log10(0.9), abs=1e-3)

        # ---- a vanished source file, an archive member, and non-curve ids
        code, _, raw = _get(f"{base}/api/curve?id={lost_id}")
        curve = json.loads(raw)
        assert code == 200 and curve["freq_hz"] == [] and curve["db"] == {} and "not found" in curve["note"]
        code, _, raw = _get(f"{base}/api/curve?id={archive_id}")
        curve = json.loads(raw)
        assert code == 200 and curve["freq_hz"] == [] and "archive" in curve["note"]
        code, _, _ = _get(f"{base}/api/curve?id={hostile_id}")
        assert code == 404  # a rule asset is not a curve: 404, documented
        code, _, _ = _get(f"{base}/api/curve?id=does-not-exist")
        assert code == 404
        code, _, _ = _get(f"{base}/api/curve")
        assert code == 400

        # ---- /api/pareto: the front keeps asset ids, dominated points stay dimmable
        code, _, raw = _get(
            f"{base}/api/pareto?template=hairpin_filter&objective=il_db:min&objective=s11_db:min"
        )
        res = json.loads(raw)
        assert code == 200 and res["derived"] is True
        assert res["objectives"] == [{"metric": "il_db", "direction": "min"},
                                     {"metric": "s11_db", "direction": "min"}]
        assert res["n_points"] == 5 and res["n_excluded"] == 0
        front_ids = {pt["asset_id"] for pt in res["front"]}
        assert front_ids == {run_ids["run_a"], run_ids["run_c"], run_ids["run_d"]}
        plot = res["plot_points"]
        assert len(plot) == 5
        assert front_ids == {pt["asset_id"] for pt in plot if pt["on_front"]}
        assert {pt["asset_id"] for pt in plot if not pt["on_front"]} == {run_ids["run_b"], eval_id}
        best = next(pt for pt in plot if pt["asset_id"] == run_ids["run_c"])
        assert best["x"] == -0.5 and best["y"] == -30.0 and best["params"] == {"w_mm": 1.2}

        code, _, _ = _get(f"{base}/api/pareto?template=hairpin_filter&objective=il_db:min")
        assert code == 400  # fewer than two objectives
        code, _, _ = _get(f"{base}/api/pareto?template=hairpin_filter")
        assert code == 400
        code, _, _ = _get(
            f"{base}/api/pareto?template=hairpin_filter&objective=il_db:min&objective=s11_db:side"
        )
        assert code == 400  # a direction that is neither min nor max
        code, _, _ = _get(
            f"{base}/api/pareto?template=hairpin_filter&objective=il_db:min&objective=il_db:max"
        )
        assert code == 400  # the same metric twice

        # ---- /api/pareto-metrics: what the family's points actually record
        code, _, raw = _get(f"{base}/api/pareto-metrics?template=hairpin_filter")
        mres = json.loads(raw)
        assert code == 200 and mres["template"] == "hairpin_filter" and mres["n_points"] == 5
        listed = {m["metric"]: m["n_points"] for m in mres["metrics"]}
        assert all(listed.get(key) == value for key, value in {"s11_db": 5, "il_db": 5, "cost": 5}.items())
    finally:
        server.shutdown()
        server.server_close()
        srv_store.close()
