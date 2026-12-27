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

    # 1. Honest empty-library helper returns no fabricated data.
    empty_msg = demo_fallback.empty_library_payload()
    assert empty_msg["empty"] is True and empty_msg["demo_fallback"] is False
    assert empty_msg["results"] == [] and empty_msg["total"] == 0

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










