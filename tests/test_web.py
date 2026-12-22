from __future__ import annotations

import http.client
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
from design_kb.waveforms import extract_waveform_signature, store_signature
from design_kb.web import build_app
from design_kb.web.server import _sanitize_json

_EXPECTED_CSP = "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'"
_STATIC_DIR = Path(__file__).resolve().parent.parent / "src" / "design_kb" / "web_static"


def _get(url: str) -> tuple[int, dict[str, str], str]:
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            return resp.status, dict(resp.headers.items()), resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers.items()), exc.read().decode("utf-8")


def _post(url: str, payload: object) -> tuple[int, dict[str, str], str]:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, dict(resp.headers.items()), resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers.items()), exc.read().decode("utf-8")


def _assert_security_headers(headers: dict[str, str]) -> None:
    low = {k.lower(): v for k, v in headers.items()}
    assert low.get("content-security-policy") == _EXPECTED_CSP
    assert low.get("x-content-type-options") == "nosniff"
    assert low.get("x-frame-options") == "DENY"
    assert low.get("referrer-policy") == "no-referrer"
    assert low.get("cache-control") == "no-store"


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


def test_sanitize_json_replaces_non_finite_floats() -> None:
    dirty = {"a": math.nan, "b": math.inf, "c": -math.inf, "d": [1.5, math.nan, {"e": math.inf}]}
    clean = _sanitize_json(dirty)
    raw = json.dumps(clean, allow_nan=False)
    assert json.loads(raw) == {"a": None, "b": None, "c": None, "d": [1.5, None, {"e": None}]}


def test_static_assets_csp_and_zero_external_refs() -> None:
    html = (_STATIC_DIR / "index.html").read_text(encoding="utf-8")
    assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", html, re.I), "inline <script> forbidden"
    assert not re.search(r"\bon[a-z]+\s*=", html, re.I), "inline event attribute forbidden"
    assert not re.search(r"\bstyle\s*=", html, re.I), "inline style attribute forbidden"

    for path in sorted(_STATIC_DIR.iterdir()):
        text = path.read_text(encoding="utf-8")
        # The W3C SVG XML namespace URI is mandatory for createElementNS and never fetched.
        scrubbed = text.replace("http://www.w3.org/2000/svg", "")
        assert "http://" not in scrubbed and "https://" not in scrubbed, f"external URL found in {path.name}"
        assert "@import" not in text, f"@import found in {path.name}"
        assert not re.search(r"\beval\s*\(|new\s+Function\s*\(", text), f"dynamic eval found in {path.name}"
        assert not re.search(r"\b(innerHTML|outerHTML|document\.write)\b", text), f"unsafe DOM sink in {path.name}"
        if path.suffix in (".css", ".js"):
            assert not re.search(r"""(?:src|href)\s*=\s*["']\s*//""", text), f"protocol-relative ref in {path.name}"


def test_empty_library_activates_demo_fallback(tmp_path: Path, home: Path) -> None:
    store, _ingestor = make_ingestor(home)
    store.commit()
    store.close()
    LibraryConfig(home=home, roots=[]).save()

    server, srv_store = build_app(home, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        code, headers, raw = _get(f"{base}/api/demo-status")
        _assert_security_headers(headers)
        ds = json.loads(raw)
        assert code == 200 and ds["demo_fallback"] is True and ds["assets"] == 0

        code, _, raw = _get(f"{base}/api/status")
        st = json.loads(raw)
        assert code == 200 and st["demo_fallback"] is True and "wilkinson_power_divider" in st["templates"]
        assert st.get("ui_version") == "7.0"

        code, _, raw = _get(f"{base}/api/case?template=wilkinson_power_divider")
        card = json.loads(raw)
        assert code == 200 and card["demo_fallback"] is True and card["best_examples"]

        code, _, raw = _get(f"{base}/api/accelerate?template=wilkinson_power_divider")
        plan = json.loads(raw)
        assert code == 200 and plan["demo_fallback"] is True and plan["basins"]

        code, _, raw = _get(f"{base}/api/nearest-eval?template=wilkinson_power_divider&arm_len_mm=19.9")
        knn = json.loads(raw)
        assert code == 200 and knn["demo_fallback"] is True and knn["neighbors"]

        code, _, raw = _get(f"{base}/api/wave-search?f_min=2.3&f_max=2.5&s11_max=-15")
        ws = json.loads(raw)
        assert code == 200 and ws["demo_fallback"] is True and ws["results"]

        code, _, raw = _get(f"{base}/api/curve?id=demo-curve-wpd-24")
        cv = json.loads(raw)
        assert code == 200 and cv["demo_fallback"] is True and cv["s11"]

        code, _, raw = _get(f"{base}/api/pareto?template=wilkinson_power_divider&objective=s11_db:min&objective=il_db:max&objective=cost:min")
        pa = json.loads(raw)
        assert code == 200 and pa["demo_fallback"] is True and pa["plot_points"][0]["z"] is not None

        code, _, raw = _post(
            f"{base}/api/verify",
            {"citations": [{"claim": "r1", "asset_id": "demo-rule-r001", "quote": "lambda_g/4"}]},
        )
        ver = json.loads(raw)
        assert code == 200 and ver["verified"] == 1

        # Wave 13B v4.0 endpoints in demo fallback mode
        code, hdrs, raw = _get(f"{base}/api/waveform-features?asset_id=demo-curve-wpd-24")
        _assert_security_headers(hdrs)
        wf = json.loads(raw)
        assert code == 200 and wf["demo_fallback"] is True and wf["derived"] is True and wf["not_a_solver_result"] is True
        assert wf["f_res_ghz"] == 2.4 and wf["gd_freqs_ghz"] and wf["tdr_peaks"]

        code, _, _ = _get(f"{base}/api/waveform-features?asset_id=missing-demo-curve")
        assert code == 404

        code, hdrs, raw = _get(f"{base}/api/compare-curves?a=demo-curve-wpd-24&b=demo-curve-wpd-24-meas&band=2.2,2.7")
        _assert_security_headers(hdrs)
        cmp_d = json.loads(raw)
        assert code == 200 and cmp_d["demo_fallback"] is True and cmp_d["delta"]["symptoms"]
        assert cmp_d["suggested_rules"] and cmp_d["delta_trace"]["delta_s11_db"]
        # Zero dangling IDs in suggested_rules
        for sr in cmp_d["suggested_rules"]:
            rc, _, _ = _get(f"{base}/api/asset/{sr['asset_id']}")
            assert rc == 200, f"dangling demo rule {sr['asset_id']}"

        code, hdrs, raw = _get(f"{base}/api/jacobian?template=wilkinson_power_divider")
        _assert_security_headers(hdrs)
        jac = json.loads(raw)
        assert code == 200 and jac["demo_fallback"] is True and jac["entries"]
        for entry in jac["entries"]:
            for aid in entry["asset_ids"]:
                rc, _, _ = _get(f"{base}/api/asset/{aid}")
                assert rc == 200, f"dangling demo jacobian cite {aid}"

        code, hdrs, raw = _get(f"{base}/api/consolidate?template=wilkinson_power_divider")
        _assert_security_headers(hdrs)
        cons = json.loads(raw)
        assert code == 200 and cons["demo_fallback"] is True and cons["n_runs"] >= 1

        code, _, raw = _get(f"{base}/api/consolidate")
        cons_lib = json.loads(raw)
        assert code == 200 and cons_lib["demo_fallback"] is True and cons_lib["templates"]

        code, hdrs, raw = _get(f"{base}/api/graph/demo-run-wpd-01?hops=2")
        _assert_security_headers(hdrs)
        gr = json.loads(raw)
        assert code == 200 and gr["demo_fallback"] is True and gr["center"] == "demo-run-wpd-01"
        assert gr["nodes"] and gr["edges"]
        node_ids = {n["id"] for n in gr["nodes"]}
        for edge in gr["edges"]:
            assert edge["src"] in node_ids and edge["dst"] in node_ids

        # Wave 18B v5.0 endpoints in demo fallback mode
        code, hdrs, raw = _get(f"{base}/api/dimensionless?template=wilkinson_power_divider&f0_ghz=5.8&er=3.55&h_mm=0.508")
        _assert_security_headers(hdrs)
        dim = json.loads(raw)
        assert code == 200 and dim["demo_fallback"] is True and dim["derived"] is True
        assert dim["not_a_solver_result"] is True and dim["projected_starting_ranges"]
        for aid in dim["citations"]:
            assert _get(f"{base}/api/asset/{aid}")[0] == 200

        code, _, _ = _get(f"{base}/api/dimensionless?f0_ghz=0&er=3.55")
        assert code == 400

        code, hdrs, raw = _get(f"{base}/api/fidelity-bias?template=wilkinson_power_divider")
        _assert_security_headers(hdrs)
        fb = json.loads(raw)
        assert code == 200 and fb["demo_fallback"] is True and fb["pairs"]

        code, _, _ = _get(f"{base}/api/fidelity-bias")
        assert code == 400

        code, hdrs, raw = _get(
            f"{base}/api/hypergraph/impact?template=wilkinson_power_divider&from_substrate=ro4350b&to_substrate=fr4"
        )
        _assert_security_headers(hdrs)
        hg = json.loads(raw)
        assert code == 200 and hg["demo_fallback"] is True and hg["metric_deltas"]
        assert hg["failure_cluster_deltas"] and hg["newly_triggered_rules"]

        code, _, _ = _get(f"{base}/api/hypergraph/impact")
        assert code == 400

        code, hdrs, raw = _get(f"{base}/api/antenna-patterns")
        _assert_security_headers(hdrs)
        ap_list = json.loads(raw)
        assert code == 200 and ap_list["demo_fallback"] is True and ap_list["count"] == 1
        assert ap_list["patterns"][0]["asset_id"] == "demo-ant-patch-24"

        code, hdrs, raw = _get(f"{base}/api/antenna-patterns?asset_id=demo-ant-patch-24")
        _assert_security_headers(hdrs)
        ap = json.loads(raw)
        assert code == 200 and ap["peak_gain_dbi"] == 6.8 and ap["hpbw_e_deg"] == 72.0
        assert ap["hpbw_h_deg"] == 84.0 and ap["front_to_back_db"] == 18.5
        assert ap["sll_db"] == -14.2 and ap["xpd_db"] == 22.0
        assert len(ap["e_plane_cut"]) == 73 and len(ap["h_plane_cut"]) == 73

        code, _, _ = _get(f"{base}/api/antenna-patterns?asset_id=missing-ant")
        assert code == 404

        code, hdrs, raw = _get(f"{base}/api/perf-stats")
        _assert_security_headers(hdrs)
        ps = json.loads(raw)
        assert code == 200 and ps["demo_fallback"] is True and ps["ui_version"] == "6.2"
        assert ps["counts"]["antenna_patterns"] == 1 and "hyperedges" in ps["counts"]

        # Wave 29B v6.1 endpoints in demo fallback mode
        code, hdrs, raw = _get(f"{base}/api/robustness?template=wilkinson_power_divider&top_k=5")
        _assert_security_headers(hdrs)
        rob = json.loads(raw)
        assert code == 200 and rob["demo_fallback"] is True and rob["derived"] is True
        assert rob["not_a_solver_result"] is True and rob["tier_counts"]["plateau"] >= 1
        assert rob["designs"][0]["robustness_tier"] == "plateau"

        code, _, _ = _get(f"{base}/api/robustness")
        assert code == 400

        code, _, _ = _get(f"{base}/api/robustness?template=wilkinson_power_divider&metric=bad;drop")
        assert code == 400

        code, hdrs, raw = _get(f"{base}/api/sparam-hygiene?asset_id=demo-curve-wpd-24")
        _assert_security_headers(hdrs)
        hyg = json.loads(raw)
        assert code == 200 and hyg["demo_fallback"] is True and hyg["is_health_verdict"] is False
        assert hyg["derived"] is True and hyg["not_a_solver_result"] is True
        assert hyg["max_singular_value"] is not None

        code, _, _ = _get(f"{base}/api/sparam-hygiene?path=secret.s2p")
        assert code == 400

        code, _, _ = _get(f"{base}/api/sparam-hygiene?asset_id=missing-curve")
        assert code == 404

        code, _, _ = _get(f"{base}/api/sparam-hygiene?asset_id=demo-curve-wpd-24&port_map=invalid")
        assert code == 400

        code, hdrs, raw = _get(f"{base}/api/models-doctor")
        _assert_security_headers(hdrs)
        doc = json.loads(raw)
        assert code == 200 and isinstance(doc, dict)
        assert "onnxruntime" in doc and "available_providers" in doc["onnxruntime"]
        assert "parsers" in doc and isinstance(doc["parsers"], dict)
        assert isinstance(doc.get("duckdb_available"), bool)
        assert doc.get("duckdb_version") is None or isinstance(doc.get("duckdb_version"), str)

        # Wave 35A v6.2 endpoints (empty / demo library)
        code, hdrs, raw = _get(f"{base}/api/manifest")
        _assert_security_headers(hdrs)
        man = json.loads(raw)
        assert code == 200 and man["derived"] is True and man["not_a_solver_result"] is True
        assert man["features"]["total"] == 31

        code, _, _ = _get(f"{base}/api/compare-parts")
        assert code == 400

        code, _, _ = _get(f"{base}/api/convergence?solver=bogus")
        assert code == 400

        code, _, _ = _get(f"{base}/api/graph/does-not-exist")
        assert code == 404

        code, hdrs, raw = _get(f"{base}/static/view_graph.js")
        _assert_security_headers(hdrs)
        assert code == 200 and "renderGraphSvg" in raw
    finally:
        server.shutdown()
        server.server_close()
        srv_store.close()


def test_local_web_ui_serves_search_prior_diagnose_verify_and_case(
    tmp_path: Path, home: Path, data: Path
) -> None:
    data.mkdir()
    (data / "guide.md").write_text("# Wilkinson Guide\nThe arm length is 20.5 mm on RO4350B.\n", encoding="utf-8")
    store, ingestor = make_ingestor(home)
    ingestor.scan(RootConfig(name="docs", path=data))

    _seed(
        store,
        data,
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
        store,
        data,
        "knowledge/sens.json",
        [
            AssetDraft(
                kind="sensitivity_ranking",
                title="wpd sensitivity",
                locator="sens",
                text="arm_len_mm elasticity 0.85",
                fields={
                    "template": "wilkinson_power_divider",
                    "method": "elasticity",
                    "target_quantity": "s11_max_db",
                    "ranking": [{"param": "arm_len_mm", "score": 0.85, "elasticity": 0.85}],
                },
            )
        ],
    )
    _seed(
        store,
        data,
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
                    "params": {"arm_len_mm": 20.5},
                    "outcome": {"s11_db": -20.0, "s21_db": -3.1},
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
                    "metrics": {"s11_db": -20.0, "s21_db": -3.1},
                },
            ),
        ],
    )
    store.rebuild_design_facets()
    sig = extract_waveform_signature(
        [2.0e9, 2.3e9, 2.4e9, 2.5e9, 2.8e9],
        s11_db=[-8.0, -18.0, -24.0, -19.0, -9.0],
        s21_db=[-4.2, -3.2, -3.1, -3.2, -4.1],
    )
    assert sig is not None
    store_signature(store, "sig-test-01", sig)
    store.commit()
    store.close()
    LibraryConfig(home=home, roots=[RootConfig(name="docs", path=data)]).save()

    server, srv_store = build_app(home, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        code, headers, html = _get(f"{base}/")
        _assert_security_headers(headers)
        assert code == 200 and "text/html" in headers.get("Content-Type", "")
        for label in ("检索与上下文", "案例与加速", "历史先验范围", "调参诊断", "引文核验", "来源与关联", "天线与缩放", "高级分析"):
            assert label in html
        assert 'id="qsCard"' in html
        assert 'id="guideLayer"' in html
        assert 'class="term-tip"' in html

        code, headers, js = _get(f"{base}/static/viz.js")
        _assert_security_headers(headers)
        assert code == 200 and "gammaToImpedance" in js

        code, headers, _ = _get(f"{base}/static/../web/server.py")
        _assert_security_headers(headers)
        assert code == 404

        code, _, raw_status = _get(f"{base}/api/status")
        status = json.loads(raw_status)
        assert code == 200 and status["demo_fallback"] is False and status["files"] == 4
        assert "wilkinson_power_divider" in status["templates"]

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

        code, _, raw_ver = _post(f"{base}/api/verify", {"citations": diag["citations"]})
        ver = json.loads(raw_ver)
        assert code == 200 and ver["verified"] >= 1 and ver["failed"] == 0

        bad_code, _, _ = _post(f"{base}/api/verify", {"citations": "bad"})
        assert bad_code == 400

        # 16 MiB+ Content-Length must return 413 Payload Too Large
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.putrequest("POST", "/api/verify")
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Content-Length", str(17 * 1024 * 1024))
            conn.endheaders()
            resp = conn.getresponse()
            assert resp.status == 413
            resp.read()
        finally:
            conn.close()

        c_ps, _, raw_ps = _get(f"{base}/api/prior-spec?template=wilkinson_power_divider&method=iqr")
        assert c_ps == 200 and json.loads(raw_ps)["derived"] is True

        c_fd, _, raw_fd = _get(f"{base}/api/find?band=2.3,2.5&substrate=ro4350b")
        fd = json.loads(raw_fd)
        assert c_fd == 200 and fd["total_matches"] >= 1

        run_hits = json.loads(_get(f"{base}/api/search?kind=design_run&mode=word")[2])["hits"]
        pt_hits = json.loads(_get(f"{base}/api/search?kind=eval_point&mode=word")[2])["hits"]
        c_cmp, _, raw_cmp = _get(f"{base}/api/compare?ids={run_hits[0]['asset_id']},{pt_hits[0]['asset_id']}")
        assert c_cmp == 200 and json.loads(raw_cmp)["n_assets"] == 2

        # New endpoints on populated library
        c_case, _, raw_case = _get(f"{base}/api/case?template=wilkinson_power_divider")
        card = json.loads(raw_case)
        assert c_case == 200 and card["schema"] == "dkb.worked_case.v1" and card["derived"] is True

        c_acc, _, raw_acc = _get(f"{base}/api/accelerate?template=wilkinson_power_divider")
        acc = json.loads(raw_acc)
        assert c_acc == 200 and acc["schema"] == "dkb.acceleration_plan.v1" and acc["derived"] is True

        c_knn, _, raw_knn = _get(f"{base}/api/nearest-eval?template=wilkinson_power_divider&arm_len_mm=20.4")
        knn = json.loads(raw_knn)
        assert c_knn == 200 and knn["schema"] == "dkb.nearest_eval.v1" and knn["neighbors"]

        c_ws, _, raw_ws = _get(f"{base}/api/wave-search?f_min=2.3&f_max=2.5&s11_max=-15")
        ws = json.loads(raw_ws)
        assert c_ws == 200 and ws["results"] and ws["results"][0]["asset_id"] == "sig-test-01"
        assert ws["results"][0]["satisfied"] is True
    finally:
        server.shutdown()
        server.server_close()
        srv_store.close()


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
    (data / "runs" / "four" / "lost.s2p").unlink()
    LibraryConfig(home=home, roots=[RootConfig(name="docs", path=data)]).save()

    server, srv_store = build_app(home, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"

        code, headers, html = _get(f"{base}/")
        _assert_security_headers(headers)
        assert code == 200 and 'data-set-theme="dark"' in html and 'data-set-theme="light"' in html
        assert 'data-set-lang="zh"' in html and 'data-set-lang="en"' in html

        code, _, raw = _get(f"{base}/api/asset/{hostile_id}")
        assert code == 200 and json.loads(raw)["title"] == "<script>alert(1)</script>"

        code, _, raw = _get(f"{base}/api/curve?id={rid}")
        curve = json.loads(raw)
        assert code == 200 and curve["asset_id"] == rid and curve["format"] == "RI"
        assert "NaN" not in raw and "Infinity" not in raw
        assert curve["freq_hz"] == [1e9, 2e9, 3e9]
        assert curve["db"]["S11"][0] == pytest.approx(-20.0)
        assert curve["s11"] == [[0.1, 0.0], [0.05, -0.05], [0.03, 0.01]]

        # DB format preserves complex phase from Wave 1B read_curve
        code, _, raw = _get(f"{base}/api/curve?id={did}")
        curve = json.loads(raw)
        assert code == 200 and curve["format"] == "DB"
        assert curve["s11"] is not None and len(curve["s11"]) == 2
        assert curve["db"]["S11"] == pytest.approx([-20.0, -26.0], abs=1e-4)

        code, _, raw = _get(f"{base}/api/curve?id={cid}")
        curve = json.loads(raw)
        assert code == 200 and curve["freq_hz"] == [2e9, 2.1e9, 2.2e9]
        assert curve["db"]["S11"][2] is None and "exactly 0" in curve["note"]

        code, _, raw = _get(f"{base}/api/curve?id={lost_id}")
        assert code == 200 and "not found" in json.loads(raw)["note"]
        code, _, raw = _get(f"{base}/api/curve?id={archive_id}")
        assert code == 200 and "archive" in json.loads(raw)["note"]
        assert _get(f"{base}/api/curve?id={hostile_id}")[0] == 404
        assert _get(f"{base}/api/curve?id=does-not-exist")[0] == 404
        assert _get(f"{base}/api/curve")[0] == 400

        # Strict 2-objective Pareto check
        code, _, raw = _get(
            f"{base}/api/pareto?template=hairpin_filter&objective=il_db:min&objective=s11_db:min"
        )
        res2 = json.loads(raw)
        assert code == 200 and res2["derived"] is True and res2["n_points"] == 5 and res2["n_excluded"] == 0
        assert {pt["asset_id"] for pt in res2["front"]} == {run_ids["run_a"], run_ids["run_c"], run_ids["run_d"]}
        assert {pt["asset_id"] for pt in res2["plot_points"] if not pt["on_front"]} == {run_ids["run_b"], eval_id}

        # 3-objective Pareto check includes z color-mapping field
        code, _, raw = _get(
            f"{base}/api/pareto?template=hairpin_filter&objective=il_db:min&objective=s11_db:min&objective=cost:min"
        )
        res3 = json.loads(raw)
        assert code == 200 and res3["derived"] is True and res3["n_points"] == 5
        assert {run_ids["run_a"], run_ids["run_c"], run_ids["run_d"], eval_id}.issubset(
            {pt["asset_id"] for pt in res3["front"]}
        )
        assert all(pt["z"] is not None for pt in res3["plot_points"])

        # Bad Pareto queries return 400
        assert _get(f"{base}/api/pareto?template=hairpin_filter&objective=il_db:min")[0] == 400
        assert _get(f"{base}/api/pareto?template=hairpin_filter")[0] == 400
        assert _get(f"{base}/api/pareto?template=hairpin_filter&objective=il_db:min&objective=s11_db:side")[0] == 400
        assert _get(f"{base}/api/pareto?template=hairpin_filter&objective=il_db:min&objective=il_db:max")[0] == 400

        code, _, raw = _get(f"{base}/api/pareto-metrics?template=hairpin_filter")
        mres = json.loads(raw)
        assert code == 200 and mres["template"] == "hairpin_filter" and mres["n_points"] == 5
    finally:
        server.shutdown()
        server.server_close()
        srv_store.close()


def test_wave8c_web_and_demo_fixes(home: Path, data: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from design_kb.memory import add_note
    from design_kb.web import demo_fallback
    from design_kb.web import server as web_server

    # 1. demo_pareto has no dangling IDs; demo_worked_case citations verify verbatim.
    pa = demo_fallback.demo_pareto("wilkinson_power_divider", [("s11_db", "min"), ("il_db", "max")])
    for pt in pa["plot_points"]:
        assert demo_fallback.demo_get_asset(pt["asset_id"]) is not None
    case = demo_fallback.demo_worked_case()
    ver = demo_fallback.demo_verify(case["citations"])
    assert ver["failed"] == 0 and ver["verified"] == len(case["citations"])

    # 2. _curve_payload keeps valid channels when another channel has [None, None].
    store, _ingestor = make_ingestor(home)
    store.upsert_root("docs", "docs", str(data), False, {})
    _seed(
        store,
        data,
        "runs/partial/p.s2p",
        [AssetDraft(kind="s_param", title="partial", locator="root", text="partial", fields={"format": "RI"})],
    )
    sp_id = store.conn.execute("SELECT asset_id FROM assets WHERE kind = 's_param'").fetchone()[0]
    (data / "runs" / "partial" / "p.s2p").write_text("# GHZ S RI R 50\n2.4 0.1 0.0 0.7 0.0\n", encoding="utf-8")
    _seed(
        store,
        data,
        "runs/doc/d.md",
        [AssetDraft(kind="section", title="doc", locator="s1", text="arm_len_mm is 19.8 mm")],
    )
    sec_id = store.conn.execute("SELECT asset_id FROM assets WHERE kind = 'section'").fetchone()[0]
    note = add_note(store, "Keep arm_len_mm at 19.8 mm.", [{"asset_id": sec_id, "quote": "arm_len_mm is 19.8 mm"}])
    store.commit()
    store.close()
    cfg = LibraryConfig(home=home, roots=[RootConfig(name="docs", path=data)])
    cfg.save()

    monkeypatch.setattr(
        web_server,
        "read_curve",
        lambda *_a, **_kw: {
            "format": "RI",
            "n_points_file": 2,
            "freq_hz": [1e9, 2e9],
            "s": {"11": [[0.1, 0.0], [None, None]], "21": [[0.7, 0.0], [0.5, 0.0]]},
        },
    )
    lock = threading.RLock()
    from design_kb.store import Store

    st = Store.open(home / "dkb.sqlite3", threaded=True)
    try:
        code, payload = web_server._curve_payload(st, lock, cfg, sp_id)
        assert code == 200
        assert payload["freq_hz"] == [1e9, 2e9]
        assert payload["db"]["S11"][1] is None
        assert payload["db"]["S21"][1] == pytest.approx(20.0 * math.log10(0.5))
        assert payload["s11"] == [[0.1, 0.0], None]
    finally:
        st.close()

    # 3. /api/asset/note:<id> returns 200 and strict band validation returns 400.
    server, srv_store = build_app(home, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"
        code, _, raw = _get(f"{base}/api/asset/note:{note['note_id']}")
        assert code == 200 and json.loads(raw)["kind"] == "design_note"

        for ep in (
            "/api/prior?template=t&band=nan,2.5",
            "/api/prior?template=t&band=2.3,inf",
            "/api/prior?template=t&band=2.3",
            "/api/prior-spec?template=t&band=2.3,2.4,2.5",
            "/api/find?band=nan,inf",
            "/api/diagnose?q=test&band=2.3",
        ):
            code, _, _ = _get(f"{base}{ep}")
            assert code == 400, ep

        code, _, raw = _get(f"{base}/api/diagnose?q=test&band=2.3,2.5&fidelity=openems")
        assert code == 200 and "facets" in json.loads(raw)
    finally:
        server.shutdown()
        server.server_close()
        srv_store.close()


def _write_synth_s2p(path: Path, f_res_ghz: float, depth: float = 0.05) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["# GHZ S RI R 50"]
    for i in range(41):
        f = 2.0 + i * 0.02
        det = (f - f_res_ghz) / 0.25
        mag = min(0.88, math.hypot(det, depth) / math.hypot(det, 1.0))
        ang = -math.pi * (f - 2.0) * 1.1
        s11_r = mag * math.cos(ang)
        s11_i = mag * math.sin(ang)
        s21_mag = max(0.3, 0.707 * math.sqrt(max(0.1, 1.0 - 0.4 * mag * mag)))
        s21_ang = -math.pi * (f - 2.0) * 0.7
        s21_r = s21_mag * math.cos(s21_ang)
        s21_i = s21_mag * math.sin(s21_ang)
        lines.append(f"{f:.4f} {s11_r:.5f} {s11_i:.5f} {s21_r:.5f} {s21_i:.5f} {s21_r:.5f} {s21_i:.5f} {s11_r:.5f} {s11_i:.5f}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_v4_endpoints_on_real_seeded_store(tmp_path: Path, home: Path, data: Path) -> None:
    from design_kb import graph as graph_mod

    data.mkdir(exist_ok=True)
    s2p_a = data / "runs" / "r1" / "sim.s2p"
    s2p_b = data / "runs" / "r1" / "meas.s2p"
    _write_synth_s2p(s2p_a, 2.40, depth=0.04)
    _write_synth_s2p(s2p_b, 2.48, depth=0.14)

    store, _ingestor = make_ingestor(home)
    store.upsert_root("docs", "docs", str(data), False, {})

    _seed(
        store,
        data,
        "runs/r1/sim.s2p",
        [
            AssetDraft(
                kind="s_param",
                title="sim.s2p",
                locator="root",
                text="sim curve",
                fields={
                    "run_id": "run_v4",
                    "file": "sim.s2p",
                    "format": "RI",
                    "n_ports": 2,
                    "band_ghz": [2.2, 2.6],
                    "template_family": "wilkinson_power_divider",
                },
            )
        ],
    )
    _seed(
        store,
        data,
        "runs/r1/meas.s2p",
        [
            AssetDraft(
                kind="s_param",
                title="meas.s2p",
                locator="root",
                text="meas curve",
                fields={
                    "run_id": "run_v4",
                    "file": "meas.s2p",
                    "format": "RI",
                    "n_ports": 2,
                    "band_ghz": [2.2, 2.6],
                    "template_family": "wilkinson_power_divider",
                },
            )
        ],
    )
    _seed(
        store,
        data,
        "rules/r.yaml",
        [
            AssetDraft(
                kind="rule",
                title="rule R100 · resonance shift",
                locator="R100",
                text="resonance shifted high freq return loss arm length",
                fields={
                    "id": "R100",
                    "category": "diagnosis",
                    "description": "resonance shifted high",
                    "formula": "increase arm_len_mm",
                    "applicable_models": ["wilkinson_power_divider"],
                },
            )
        ],
    )
    _seed(
        store,
        data,
        "runs/r1/meta.json",
        [
            AssetDraft(
                kind="design_run",
                title="wilkinson run_v4",
                locator="run",
                text="run_v4",
                fields={
                    "run_id": "run_v4",
                    "template_family": "wilkinson_power_divider",
                    "fidelity_tier": "openems",
                    "substrate": "ro4350b",
                    "band_ghz": [2.2, 2.6],
                    "cost": 0.15,
                    "params": {"arm_len_mm": 19.8, "w_arm_mm": 1.18},
                    "outcome": {"s11_db": -25.0, "s21_db": -3.1},
                },
            ),
            AssetDraft(
                kind="eval_point",
                title="trial 1",
                locator="t1",
                text="t1",
                fields={
                    "run_id": "run_v4",
                    "template_family": "wilkinson_power_divider",
                    "fidelity_tier": "openems",
                    "substrate": "ro4350b",
                    "band_ghz": [2.2, 2.6],
                    "cost": 0.30,
                    "params": {"arm_len_mm": 19.5, "w_arm_mm": 1.18},
                    "metrics": {"s11_max_db": -16.0, "s21_min_db": -3.3, "f_res_ghz": 2.48},
                },
            ),
            AssetDraft(
                kind="eval_point",
                title="trial 2",
                locator="t2",
                text="t2",
                fields={
                    "run_id": "run_v4",
                    "template_family": "wilkinson_power_divider",
                    "fidelity_tier": "openems",
                    "substrate": "ro4350b",
                    "band_ghz": [2.2, 2.6],
                    "cost": 0.15,
                    "params": {"arm_len_mm": 19.8, "w_arm_mm": 1.18},
                    "metrics": {"s11_max_db": -25.0, "s21_min_db": -3.1, "f_res_ghz": 2.40},
                },
            ),
        ],
    )
    # Restore actual Touchstone bytes after _seed writes placeholder text.
    _write_synth_s2p(s2p_a, 2.40, depth=0.04)
    _write_synth_s2p(s2p_b, 2.48, depth=0.14)

    store.rebuild_design_facets()
    graph_mod.build(store)
    sim_id = store.conn.execute("SELECT asset_id FROM assets WHERE title = 'sim.s2p'").fetchone()[0]
    meas_id = store.conn.execute("SELECT asset_id FROM assets WHERE title = 'meas.s2p'").fetchone()[0]
    run_id = store.conn.execute("SELECT asset_id FROM assets WHERE kind = 'design_run'").fetchone()[0]
    store.commit()
    store.close()
    LibraryConfig(home=home, roots=[RootConfig(name="docs", path=data)]).save()

    server, srv_store = build_app(home, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"

        # 1. /api/waveform-features (live compute fallback when unindexed)
        code, hdrs, raw = _get(f"{base}/api/waveform-features?asset_id={sim_id}")
        _assert_security_headers(hdrs)
        wf = json.loads(raw)
        assert code == 200 and wf["derived"] is True and wf["not_a_solver_result"] is True
        assert wf["persisted"] is False and wf["available"] is True
        assert wf["f_res_ghz"] == pytest.approx(2.40, abs=0.03)
        assert wf["gd_freqs_ghz"] and wf["tdr_peaks"]

        code, _, _ = _get(f"{base}/api/waveform-features?asset_id=no-such-id")
        assert code == 404

        code, _, _ = _get(f"{base}/api/waveform-features")
        assert code == 400

        # 2. /api/compare-curves
        code, hdrs, raw = _get(f"{base}/api/compare-curves?a={sim_id}&b={meas_id}&band=2.0,2.8")
        _assert_security_headers(hdrs)
        cmp_d = json.loads(raw)
        assert code == 200 and cmp_d["derived"] is True
        assert cmp_d["delta"]["delta_f_res_ghz"] > 0.04
        assert "resonant_freq_shifted_up" in cmp_d["delta"]["symptoms"]
        assert cmp_d["suggested_rules"]
        assert cmp_d["delta_trace"]["delta_s11_db"]

        # 3. /api/jacobian
        code, hdrs, raw = _get(f"{base}/api/jacobian?template=wilkinson_power_divider")
        _assert_security_headers(hdrs)
        jac = json.loads(raw)
        assert code == 200 and jac["derived"] is True and jac["entries"]
        assert any(e["param"] == "arm_len_mm" for e in jac["entries"])

        # 4. /api/consolidate (both template & library mode)
        code, hdrs, raw = _get(f"{base}/api/consolidate?template=wilkinson_power_divider")
        _assert_security_headers(hdrs)
        cons = json.loads(raw)
        assert code == 200 and cons["derived"] is True and cons["n_runs"] == 1

        code, _, raw = _get(f"{base}/api/consolidate")
        cons_lib = json.loads(raw)
        assert code == 200 and cons_lib["n_templates"] >= 1

        # 5. /api/graph/<asset_id>
        code, hdrs, raw = _get(f"{base}/api/graph/{run_id}?hops=2")
        _assert_security_headers(hdrs)
        gr = json.loads(raw)
        assert code == 200 and gr["center"] == run_id and gr["hops"] == 2
        node_ids = {n["id"] for n in gr["nodes"]}
        assert sim_id in node_ids and meas_id in node_ids
        assert gr["edges"]

        code, _, _ = _get(f"{base}/api/graph/missing-node-id")
        assert code == 404
    finally:
        server.shutdown()
        server.server_close()
        srv_store.close()


def test_v5_endpoints_on_real_seeded_store(tmp_path: Path, home: Path, data: Path) -> None:
    from design_kb import graph as graph_mod
    from design_kb import hypergraph as hypergraph_mod

    data.mkdir()
    store, _ingestor = make_ingestor(home)
    _seed(
        store,
        data,
        "runs/v5/meta.json",
        [
            AssetDraft(
                kind="design_run",
                title="wpd ro4350b openems",
                locator="r1",
                text="wpd ro4350b openems",
                fields={
                    "run_id": "v5_r1",
                    "template_family": "wilkinson_power_divider",
                    "fidelity_tier": "openems",
                    "solver": "openems",
                    "substrate": "ro4350b",
                    "er": 3.66,
                    "h_mm": 0.508,
                    "band_ghz": [2.2, 2.6],
                    "verdict": "PASS",
                    "feasible": True,
                    "cost": 0.15,
                    "params": {"arm_len_mm": 19.8, "w_arm_mm": 1.18},
                    "outcome": {"s11_max_db": -24.0, "s21_min_db": -3.1, "f_res_ghz": 2.4},
                },
            ),
            AssetDraft(
                kind="design_run",
                title="wpd fr4 hfss",
                locator="r2",
                text="wpd fr4 hfss",
                fields={
                    "run_id": "v5_r2",
                    "template_family": "wilkinson_power_divider",
                    "fidelity_tier": "hfss",
                    "solver": "hfss",
                    "substrate": "fr4",
                    "er": 4.4,
                    "h_mm": 1.6,
                    "band_ghz": [2.2, 2.6],
                    "verdict": "FAIL",
                    "feasible": False,
                    "cost": 0.45,
                    "params": {"arm_len_mm": 17.5, "w_arm_mm": 3.0},
                    "outcome": {"s11_max_db": -11.0, "s21_min_db": -3.8, "f_res_ghz": 2.25},
                },
            ),
        ],
    )
    _seed(
        store,
        data,
        "ant/patch.pat",
        [
            AssetDraft(
                kind="antenna_pattern",
                title="patch_real.pat",
                locator="root",
                text="patch antenna 2.4 GHz peak gain 7.1 dBi",
                fields={
                    "format": "ASCII far-field (.pat)",
                    "frequency_hz": 2.4e9,
                    "n_points": 6,
                    "gain_unit": "dBi",
                    "is_absolute_gain": True,
                    "peak_gain_dbi": 7.1,
                    "hpbw_e_deg": 68.0,
                    "hpbw_h_deg": 80.0,
                    "front_to_back_db": 19.2,
                    "sll_db": -15.0,
                    "xpd_db": 24.0,
                    "e_plane_cut": [[-90.0, -5.0], [0.0, 7.1], [90.0, -5.0]],
                    "h_plane_cut": [[-90.0, -3.5], [0.0, 7.1], [90.0, -3.5]],
                    "derived": True,
                    "not_a_solver_result": True,
                },
            )
        ],
    )
    store.rebuild_design_facets()
    graph_mod.build(store)
    hypergraph_mod.rebuild_hypergraph(store)
    ant_id = store.conn.execute("SELECT asset_id FROM assets WHERE kind = 'antenna_pattern'").fetchone()[0]
    store.commit()
    store.close()
    LibraryConfig(home=home, roots=[RootConfig(name="docs", path=data)]).save()

    server, srv_store = build_app(home, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"

        code, hdrs, raw = _get(f"{base}/api/dimensionless?template=wilkinson_power_divider&f0_ghz=5.8&er=3.55&h_mm=0.508")
        _assert_security_headers(hdrs)
        dim = json.loads(raw)
        assert code == 200 and dim["derived"] is True and dim["returned_count"] >= 1
        assert dim["projected_starting_ranges"] and dim["citations"]

        code, hdrs, raw = _get(f"{base}/api/fidelity-bias?template=wilkinson_power_divider")
        _assert_security_headers(hdrs)
        fb = json.loads(raw)
        assert code == 200 and fb["derived"] is True and fb["pairs"]

        code, hdrs, raw = _get(
            f"{base}/api/hypergraph/impact?template=wilkinson_power_divider&from_substrate=ro4350b&to_substrate=fr4"
        )
        _assert_security_headers(hdrs)
        hg = json.loads(raw)
        assert code == 200 and hg["derived"] is True and hg["cohort_a"]["count"] == 1 and hg["cohort_b"]["count"] == 1

        code, hdrs, raw = _get(f"{base}/api/antenna-patterns")
        _assert_security_headers(hdrs)
        alist = json.loads(raw)
        assert code == 200 and alist["count"] == 1 and alist["patterns"][0]["asset_id"] == ant_id

        code, hdrs, raw = _get(f"{base}/api/antenna-patterns?asset_id={ant_id}")
        _assert_security_headers(hdrs)
        adet = json.loads(raw)
        assert code == 200 and adet["peak_gain_dbi"] == 7.1 and len(adet["e_plane_cut"]) == 3

        code, hdrs, raw = _get(f"{base}/api/perf-stats")
        _assert_security_headers(hdrs)
        ps = json.loads(raw)
        assert code == 200 and ps["demo_fallback"] is False and ps["db_bytes"] > 0
        assert ps["counts"]["antenna_patterns"] == 1 and ps["counts"]["hyperedges"] >= 2
        assert ps["ui_version"] == "7.0" and ps["schema_version"] == 13
    finally:
        server.shutdown()
        server.server_close()
        srv_store.close()


def test_v61_robustness_sparam_hygiene_models_doctor_and_federated_search(
    tmp_path: Path, home: Path, data: Path
) -> None:
    data.mkdir()
    s2p_path = data / "dut.s2p"
    s2p_path.write_text(
        "# GHz S MA R 50\n"
        "2.0 0.25 10 0.85 -40 0.85 -40 0.25 12\n"
        "2.4 0.08 5  0.94 -60 0.94 -60 0.08 8\n"
        "2.8 0.22 -10 0.86 -80 0.86 -80 0.22 -8\n",
        encoding="utf-8",
    )
    store, ingestor = make_ingestor(home)
    ingestor.scan(RootConfig(name="docs", path=data))

    def _run_draft(run_id: str, arm_len: float, s11: float, feasible: bool) -> AssetDraft:
        return AssetDraft(
            kind="design_run",
            title=f"Run {run_id}",
            text=f"wilkinson run {run_id} arm_len={arm_len} s11={s11}",
            fields={
                "run_id": run_id,
                "template_family": "wilkinson_power_divider",
                "fidelity_tier": "hfss",
                "feasible": feasible,
                "params": {"arm_len_mm": arm_len, "r_iso_ohm": 100.0},
                "metrics": {"s11_max_db": s11, "s21_min_db": -3.2},
            },
        )

    _seed(
        store,
        data,
        "knowledge/rob_runs.json",
        [
            _run_draft("r1", 19.5, -24.0, True),
            _run_draft("r2", 19.6, -23.5, True),
            _run_draft("r3", 19.7, -23.8, True),
            _run_draft("r4", 20.0, -24.1, True),
        ],
    )
    store.rebuild_design_facets()
    sparam_id = store.conn.execute("SELECT asset_id FROM assets WHERE kind = 's_param'").fetchone()[0]
    store.commit()
    store.close()

    # Build a second read-only attached library for federated search verification.
    att_home = tmp_path / "attached_lib"
    att_data = tmp_path / "attached_data"
    att_home.mkdir()
    att_data.mkdir()
    (att_data / "att_note.md").write_text(
        "# Attached Wilkinson Note\nwilkinson federated antenna matching study\n",
        encoding="utf-8",
    )
    att_store, att_ing = make_ingestor(att_home)
    att_ing.scan(RootConfig(name="ext", path=att_data))
    att_store.commit()
    att_store.close()

    from design_kb.config import AttachedLibraryConfig

    LibraryConfig(
        home=home,
        roots=[RootConfig(name="docs", path=data)],
        features={"multi_lib_federation": True},
        attached_libraries=[AttachedLibraryConfig(name="extlib", path=att_home, allow_nda=False, enabled=True)],
    ).save()

    server, srv_store = build_app(home, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"

        code, hdrs, raw = _get(f"{base}/api/robustness?template=wilkinson_power_divider&radius_pct=0.08&top_k=4")
        _assert_security_headers(hdrs)
        rob = json.loads(raw)
        assert code == 200 and rob["derived"] is True and rob["not_a_solver_result"] is True
        assert rob["n_feasible_candidates"] == 4 and rob["designs"][0]["robustness_tier"] == "plateau"

        code, hdrs, raw = _get(f"{base}/api/sparam-hygiene?asset_id={sparam_id}")
        _assert_security_headers(hdrs)
        hyg = json.loads(raw)
        assert code == 200 and hyg["is_health_verdict"] is False and hyg["source"] == "file"
        assert hyg["n_ports"] == 2 and hyg["n_points"] == 3 and hyg["freq_monotonic_strict"] is True
        assert hyg["max_singular_value"] is not None

        code, _, _ = _get(f"{base}/api/sparam-hygiene?asset_id=no-such-asset")
        assert code == 404

        code, _, _ = _get(f"{base}/api/sparam-hygiene?asset_id={sparam_id}&file=dut.s2p")
        assert code == 400

        code, hdrs, raw = _get(f"{base}/api/models-doctor")
        _assert_security_headers(hdrs)
        doc = json.loads(raw)
        assert code == 200 and isinstance(doc, dict)

        code, hdrs, raw = _get(f"{base}/api/search?q=wilkinson&mode=word&federated=1")
        _assert_security_headers(hdrs)
        fed = json.loads(raw)
        assert code == 200 and fed["federated"] is True
        aliases = {h.get("library_alias") for h in fed["hits"]}
        assert "primary" in aliases and "extlib" in aliases
    finally:
        server.shutdown()
        server.server_close()
        srv_store.close()


def test_v62_manifest_compare_parts_convergence_port_map_and_duckdb(
    tmp_path: Path, home: Path, data: Path
) -> None:
    data.mkdir()
    # 4-port symmetric Touchstone file for mixed-mode port_map & causality check.
    s4p_lines = ["# GHz S RI R 50"]
    for idx in range(8):
        f = 1.0 + idx * 0.5
        row = []
        for r in range(4):
            for c in range(4):
                if r == c:
                    row.append("0.05 0.00")
                elif (r, c) in ((0, 1), (1, 0), (2, 3), (3, 2)):
                    row.append("0.80 -0.10")
                else:
                    row.append("0.02 0.01")
        s4p_lines.append(f"{f:.2f} " + " ".join(row))
    (data / "diffpair.s4p").write_text("\n".join(s4p_lines) + "\n", encoding="utf-8")

    store, ingestor = make_ingestor(home)
    ingestor.scan(RootConfig(name="docs", path=data))

    _seed(
        store,
        data,
        "knowledge/v62_seed.json",
        [
            AssetDraft(
                kind="section",
                title="RO4350B laminate datasheet",
                text="RO4350B: Dk=3.48 Df=0.0037 thickness=0.508 mm\n",
                fields={"substrate": "RO4350B"},
            ),
            AssetDraft(
                kind="section",
                title="FR4 laminate datasheet",
                text="FR4: Dk=4.40 Df=0.020\n",
                fields={"substrate": "FR4"},
            ),
            AssetDraft(
                kind="section",
                title="hfss_solver_convergence.log",
                text=(
                    "Pass 1 | # Tet: 1200 | Max Mag. Delta S: 0.095\n"
                    "Pass 2 | # Tet: 2400 | Max Mag. Delta S: 0.012\n"
                    "Target Delta S = 0.02\n"
                    "Adaptive solution converged.\n"
                ),
            ),
            AssetDraft(
                kind="section",
                title="openems_fdtd.log",
                text=(
                    "openEMS FDTD simulation\n"
                    "End criteria: -50 dB\n"
                    "Timestep: 1000 | Energy: 1.0 (0.0 dB)\n"
                    "Timestep: 2000 | Energy: 0.1 (-10.0 dB)\n"
                    "Timestep: 3000 | Energy: 0.05 (-13.0 dB)\n"
                    "Max. number of timesteps was reached before the end-criteria was reached.\n"
                ),
            ),
        ],
    )
    sparam_id = store.conn.execute("SELECT asset_id FROM assets WHERE kind = 's_param'").fetchone()[0]
    store.commit()
    store.close()
    LibraryConfig(home=home, roots=[RootConfig(name="docs", path=data)]).save()

    server, srv_store = build_app(home, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"

        # 1) /api/manifest
        code, hdrs, raw = _get(f"{base}/api/manifest")
        _assert_security_headers(hdrs)
        man = json.loads(raw)
        assert code == 200 and man["derived"] is True and man["not_a_solver_result"] is True
        assert man["features"]["total"] == 31
        assert man["features"]["default_on"] == 20
        assert man["features"]["default_off"] == 11
        assert man["mcp"]["full_tool_count"] >= man["mcp"]["compact_tool_count"]
        assert len(man["mcp"]["tools"]) == man["mcp"]["full_tool_count"]

        code, _, raw = _get(f"{base}/api/manifest?include_tools=0")
        man_min = json.loads(raw)
        assert code == 200 and man_min["mcp"]["tools"] == []

        # 2) /api/compare-parts
        code, _, _ = _get(f"{base}/api/compare-parts")
        assert code == 400
        code, _, _ = _get(f"{base}/api/compare-parts?names=,,,")
        assert code == 400

        code, hdrs, raw = _get(f"{base}/api/compare-parts?names=RO4350B,FR4&metrics=dk,df,nf_db")
        _assert_security_headers(hdrs)
        cmp_res = json.loads(raw)
        assert code == 200 and cmp_res["derived"] is True and cmp_res["not_a_solver_result"] is True
        assert cmp_res["parts"] == ["RO4350B", "FR4"]
        assert cmp_res["matrix"]["dk"]["RO4350B"]["value"] == pytest.approx(3.48)
        assert cmp_res["matrix"]["dk"]["FR4"]["value"] == pytest.approx(4.40)
        assert cmp_res["matrix"]["nf_db"]["RO4350B"] is None
        assert cmp_res["matrix"]["nf_db"]["FR4"] is None

        # 3) /api/convergence
        code, _, _ = _get(f"{base}/api/convergence?solver=cst")
        assert code == 400
        code, _, _ = _get(f"{base}/api/convergence?limit=notanint")
        assert code == 400

        code, hdrs, raw = _get(f"{base}/api/convergence?solver=auto&limit=100")
        _assert_security_headers(hdrs)
        conv = json.loads(raw)
        assert code == 200 and conv["derived"] is True and conv["not_a_solver_result"] is True
        assert conv["total_parsed"] >= 2
        assert conv["converged_count"] >= 1
        assert conv["records"]

        code, _, raw = _get(f"{base}/api/convergence?solver=hfss&limit=50")
        conv_hfss = json.loads(raw)
        assert code == 200 and conv_hfss["converged_count"] >= 1
        assert all(r["solver_detected"] == "hfss" for r in conv_hfss["records"])

        # 4) /api/sparam-hygiene?port_map=13_24 + 400 invalid
        code, _, _ = _get(f"{base}/api/sparam-hygiene?asset_id={sparam_id}&port_map=99_00")
        assert code == 400

        code, hdrs, raw = _get(f"{base}/api/sparam-hygiene?asset_id={sparam_id}&port_map=13_24")
        _assert_security_headers(hdrs)
        hyg = json.loads(raw)
        assert code == 200 and hyg["derived"] is True and hyg["not_a_solver_result"] is True
        assert "causality" in hyg and isinstance(hyg["causality"], dict)
        assert hyg["mixed_mode"]["available"] is True
        assert hyg["mixed_mode"]["diff_port_map"] == "13_24"

        # 5) /api/models-doctor DuckDB fields
        code, hdrs, raw = _get(f"{base}/api/models-doctor")
        _assert_security_headers(hdrs)
        doc = json.loads(raw)
        assert code == 200
        assert isinstance(doc["duckdb_available"], bool)
        assert doc["duckdb_version"] is None or isinstance(doc["duckdb_version"], str)
    finally:
        server.shutdown()
        server.server_close()
        srv_store.close()


def test_wave37c_web_parity_hardening(
    tmp_path: Path, home: Path, data: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from design_kb.config import AttachedLibraryConfig, ModelSettings
    from design_kb.waveform_features import upsert_waveform_features

    # ---- Part A: Empty-library demo_fallback for compare-parts, convergence, sparam-hygiene ----
    empty_home = tmp_path / "empty_lib"
    empty_home.mkdir()
    e_store, _ = make_ingestor(empty_home)
    e_store.commit()
    e_store.close()
    LibraryConfig(home=empty_home, roots=[]).save()

    e_server, e_srv_store = build_app(empty_home, host="127.0.0.1", port=0)
    e_port = e_server.server_address[1]
    e_thread = threading.Thread(target=e_server.serve_forever, daemon=True)
    e_thread.start()
    try:
        ebase = f"http://127.0.0.1:{e_port}"

        # 400 validation MUST still fire on empty library
        code, _, _ = _get(f"{ebase}/api/compare-parts")
        assert code == 400
        code, _, _ = _get(f"{ebase}/api/compare-parts?names=,,,")
        assert code == 400
        code, _, _ = _get(f"{ebase}/api/convergence?solver=cst")
        assert code == 400
        code, _, _ = _get(f"{ebase}/api/convergence?limit=abc")
        assert code == 400

        # demo_compare_parts: known part populated, unknown part strictly None
        code, hdrs, raw = _get(f"{ebase}/api/compare-parts?names=RO4350B,UNKNOWN_X&metrics=dk,df,nf_db")
        _assert_security_headers(hdrs)
        dcmp = json.loads(raw)
        assert code == 200
        assert dcmp["demo_fallback"] is True and dcmp["derived"] is True and dcmp["not_a_solver_result"] is True
        assert dcmp["parts"] == ["RO4350B", "UNKNOWN_X"]
        assert dcmp["matrix"]["dk"]["RO4350B"]["value"] == pytest.approx(3.48)
        assert dcmp["matrix"]["dk"]["UNKNOWN_X"] is None
        assert dcmp["matrix"]["df"]["UNKNOWN_X"] is None
        assert dcmp["matrix"]["nf_db"]["RO4350B"] is None
        assert dcmp["coverage"]["UNKNOWN_X"]["matched_assets"] == 0
        assert dcmp["coverage"]["UNKNOWN_X"]["populated_metrics"] == 0

        # demo_convergence: auto + solver filtering
        code, hdrs, raw = _get(f"{ebase}/api/convergence?solver=auto")
        _assert_security_headers(hdrs)
        dconv = json.loads(raw)
        assert code == 200
        assert dconv["demo_fallback"] is True and dconv["derived"] is True and dconv["not_a_solver_result"] is True
        assert dconv["total_parsed"] >= 2
        assert dconv["converged_count"] >= 1
        assert dconv["energy_trapped_count"] >= 1
        assert {r["solver_detected"] for r in dconv["records"]} >= {"hfss", "openems"}

        code, _, raw = _get(f"{ebase}/api/convergence?solver=hfss")
        dconv_hfss = json.loads(raw)
        assert code == 200 and dconv_hfss["records"]
        assert all(r["solver_detected"] == "hfss" for r in dconv_hfss["records"])

        code, _, raw = _get(f"{ebase}/api/convergence?solver=openems")
        dconv_oe = json.loads(raw)
        assert code == 200 and dconv_oe["records"]
        assert all(r["solver_detected"] == "openems" for r in dconv_oe["records"])

        # demo_sparam_hygiene consistency with demo_curve_payload (.s2p, n_ports=2, port_pair="S21")
        code, hdrs, raw = _get(f"{ebase}/api/sparam-hygiene?asset_id=demo-curve-wpd-24")
        _assert_security_headers(hdrs)
        dhyg = json.loads(raw)
        assert code == 200
        assert dhyg["n_ports"] == 2
        assert dhyg["rel_path"].endswith(".s2p")
        assert dhyg["causality"]["port_pair"] == "S21"
    finally:
        e_server.shutdown()
        e_server.server_close()
        e_srv_store.close()

    # ---- Part B: Federated files[].path, /api/asset?library=, sketch enrichment, lock release, onnx_provider ----
    data.mkdir(exist_ok=True)
    s2p_path = data / "sketch_dut.s2p"
    s2p_path.write_text(
        "# GHz S DB R 50\n"
        "2.0 -6.0 0 -1.2 -30 -1.2 -30 -6.0 0\n"
        "2.4 -24.0 0 -0.4 -60 -0.4 -60 -24.0 0\n"
        "2.8 -6.5 0 -1.1 -90 -1.1 -90 -6.5 0\n",
        encoding="utf-8",
    )
    store, ingestor = make_ingestor(home)
    ingestor.scan(RootConfig(name="docs", path=data))
    _seed(
        store,
        data,
        "notes/primary_wilk.md",
        [
            AssetDraft(
                kind="section",
                title="Primary Wilkinson Study",
                text="wilkinson power divider impedance matching 2.4 GHz primary library",
            )
        ],
    )
    sparam_row = store.conn.execute("SELECT asset_id FROM assets WHERE kind = 's_param'").fetchone()
    sparam_id = str(sparam_row[0])
    sig = extract_waveform_signature(
        [2.0e9, 2.3e9, 2.4e9, 2.5e9, 2.8e9],
        s11_db=[-6.0, -18.0, -24.0, -19.0, -6.5],
        s21_db=[-1.2, -0.5, -0.4, -0.5, -1.1],
    )
    assert sig is not None
    store_signature(store, sparam_id, sig)
    upsert_waveform_features(
        store,
        sparam_id,
        {"f_res_ghz": 2.41, "s11_min_db": -24.0},
    )
    store.commit()
    store.close()

    # Attached library with one public root and one NDA root
    att_home = tmp_path / "w37c_att_lib"
    att_pub = tmp_path / "w37c_att_pub"
    att_nda = tmp_path / "w37c_att_nda"
    att_home.mkdir()
    att_pub.mkdir()
    att_nda.mkdir()
    (att_pub / "ext_wilk.md").write_text(
        "# External Wilkinson Note\nwilkinson federated antenna matching study\n",
        encoding="utf-8",
    )
    (att_nda / "secret_wilk.md").write_text(
        "# Secret NDA Wilkinson\nwilkinson confidential proprietary study\n",
        encoding="utf-8",
    )
    att_store, att_ing = make_ingestor(att_home)
    att_ing.scan(RootConfig(name="extpub", path=att_pub, nda=False))
    att_ing.scan(RootConfig(name="extnda", path=att_nda, nda=True))
    att_nda_id = str(
        att_store.conn.execute(
            "SELECT asset_id FROM assets WHERE title LIKE '%Secret NDA%'"
        ).fetchone()[0]
    )
    att_store.commit()
    att_store.close()

    # Track onnx_provider passthrough in _encoder / _reranker
    seen_calls: list[tuple[str, str, str]] = []

    def _fake_encoder_cached(spec: str, provider: str = ""):
        seen_calls.append(("encoder", spec, provider))
        return None

    def _fake_reranker_cached(spec: str, provider: str = ""):
        seen_calls.append(("reranker", spec, provider))
        return None

    monkeypatch.setattr("design_kb.web.server.encoder_cached", _fake_encoder_cached)
    monkeypatch.setattr("design_kb.web.server.reranker_cached", _fake_reranker_cached)

    LibraryConfig(
        home=home,
        roots=[RootConfig(name="docs", path=data)],
        models=ModelSettings(
            vector_encoder="fake-enc-dir",
            reranker="fake-rr-dir",
            onnx_provider="dml",
        ),
        features={"multi_lib_federation": True},
        attached_libraries=[
            AttachedLibraryConfig(name="extlib", path=att_home, allow_nda=False, enabled=True)
        ],
    ).save()

    server, srv_store = build_app(home, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{port}"

        # 1) Federated search normalized files[].path + onnx_provider passthrough
        code, hdrs, raw = _get(f"{base}/api/search?q=wilkinson&mode=auto&federated=1")
        _assert_security_headers(hdrs)
        fed = json.loads(raw)
        assert code == 200, f"unexpected error: {fed}"
        assert fed["federated"] is True
        assert ("encoder", "fake-enc-dir", "dml") in seen_calls
        assert ("reranker", "fake-rr-dir", "dml") in seen_calls
        ext_hits = [h for h in fed["hits"] if h.get("library_alias") == "extlib"]
        assert ext_hits, "expected at least one hit from attached library extlib"
        for hit in fed["hits"]:
            assert hit.get("library_alias") in ("primary", "extlib")
            assert hit.get("library_role") in ("primary", "attached")
            for f_entry in hit.get("files") or []:
                assert f_entry.get("root")
                assert f_entry.get("path")
                assert f_entry.get("rel_path") == f_entry.get("path")

        # 2) /api/asset/<aid>?library=<alias>: 200 for attached, 404 for unknown alias, 404 for NDA when allow_nda=False
        ext_aid = ext_hits[0]["asset_id"]
        code, hdrs, raw = _get(f"{base}/api/asset/{ext_aid}?library=extlib")
        _assert_security_headers(hdrs)
        att_asset = json.loads(raw)
        assert code == 200
        assert att_asset["asset_id"] == ext_aid
        assert att_asset["library_alias"] == "extlib"
        assert att_asset["library_role"] == "attached"

        code, _, _ = _get(f"{base}/api/asset/{ext_aid}?library=no_such_lib")
        assert code == 404

        code, _, _ = _get(f"{base}/api/asset/{att_nda_id}?library=extlib")
        assert code == 404

        # 3) Real-library sketch-search enrichment (curve mode + mask mode)
        code, hdrs, raw = _post(
            f"{base}/api/waveforms/sketch-search",
            {"points": [[2.0, -6.0], [2.4, -24.0], [2.8, -6.5]], "limit": 5},
        )
        _assert_security_headers(hdrs)
        sk_curve = json.loads(raw)
        assert code == 200 and sk_curve["results"]
        hit_c = next(r for r in sk_curve["results"] if r["asset_id"] == sparam_id)
        assert hit_c.get("title")
        assert hit_c["f_res_ghz"] == pytest.approx(2.41)
        assert hit_c["s11_min_db"] == pytest.approx(-24.0)
        assert hit_c["score"] is not None

        code, hdrs, raw = _post(
            f"{base}/api/waveforms/sketch-search",
            {"masks": [{"f_min": 2.3, "f_max": 2.5, "s11_max": -10.0}], "limit": 5},
        )
        _assert_security_headers(hdrs)
        sk_mask = json.loads(raw)
        assert code == 200 and sk_mask["results"]
        hit_m = next(r for r in sk_mask["results"] if r["asset_id"] == sparam_id)
        assert hit_m.get("title")
        assert hit_m["f_res_ghz"] == pytest.approx(2.41)
        assert hit_m["s11_min_db"] == pytest.approx(-24.0)
        assert hit_m["score"] == pytest.approx(hit_m["coverage_ratio"])

        # 4) /api/sparam-hygiene runs inspect_sparam_file outside SQLite lock
        import design_kb.sparam_hygiene as hyg_mod

        orig_inspect = hyg_mod.inspect_sparam_file
        status_during_hygiene: list[int] = []

        def _wrapped_inspect(path_arg: Path, **kwargs):
            s_code, _, _ = _get(f"{base}/api/status")
            status_during_hygiene.append(s_code)
            return orig_inspect(path_arg, **kwargs)

        monkeypatch.setattr(hyg_mod, "inspect_sparam_file", _wrapped_inspect)
        code, hdrs, raw = _get(f"{base}/api/sparam-hygiene?asset_id={sparam_id}")
        _assert_security_headers(hdrs)
        hyg_res = json.loads(raw)
        assert code == 200 and hyg_res["source"] == "file" and hyg_res["n_ports"] == 2
        assert status_during_hygiene == [200]
    finally:
        server.shutdown()
        server.server_close()
        srv_store.close()
