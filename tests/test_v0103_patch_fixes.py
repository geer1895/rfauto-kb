"""Regression tests for rfauto-kb (design-kb) v0.10.3 bugfix-only patch release.

All test fixtures use 100% synthetic anonymous data.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import threading
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from design_kb import __version__
from design_kb.bitemporal import _coerce_predicate_item
from design_kb.cli import app
from design_kb.config import LibraryConfig, RootConfig
from design_kb.connectors.archive import _decode_zip_member_name
from design_kb.connectors.office import convert as office_convert
from design_kb.eval import load_cases
from design_kb.family_exchange import export_rfpack, run_hygiene_audit
from design_kb.federation import _coerce_spec
from design_kb.federation import _open_readonly_store as fed_open_ro
from design_kb.finder import compare_s_param_curves
from design_kb.pack import inspect_pack
from design_kb.plugins.rfauto import _open_readonly_store as plugin_open_ro
from design_kb.store import SCHEMA_VERSION, Store
from design_kb.waveforms import (
    _clean_phase_only_series,
    _linear_resample,
    extract_waveform_signature,
    index_waveform_from_touchstone,
    search_by_curve,
)
from design_kb.web.server import _known_templates, _locate_curve_file, build_app


def _write_s2p(
    path: Path,
    freqs_ghz: list[float],
    s11_db_deg: list[tuple[float, float]],
    s21_db_deg: list[tuple[float, float]],
) -> None:
    lines = ["# GHz S DB R 50"]
    for f, (m11, a11), (m21, a21) in zip(freqs_ghz, s11_db_deg, s21_db_deg, strict=True):
        lines.append(f"{f:.6f} {m11:.4f} {a11:.4f} {m21:.4f} {a21:.4f} {m21:.4f} {a21:.4f} {m11:.4f} {a11:.4f}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_s5p(path: Path, s31_db: float, s11_db: float = -18.0, s21_db: float = -3.0) -> None:
    """Write a minimal valid Touchstone 1.0 5-port DB file (25 entries per frequency point)."""
    lines = ["# GHz S DB R 50"]
    for f in (2.0, 2.2, 2.4, 2.6, 2.8, 3.0):
        vals: list[tuple[float, float]] = []
        for i in range(1, 6):
            for j in range(1, 6):
                if i == j:
                    vals.append((s11_db - 0.5 * abs(f - 2.5), -15.0 * (f - 2.0)))
                elif (i, j) in ((2, 1), (1, 2)):
                    vals.append((s21_db, -30.0 * (f - 2.0)))
                elif (i, j) in ((3, 1), (1, 3)):
                    vals.append((s31_db, -20.0 * (f - 2.0)))
                else:
                    vals.append((-25.0, 0.0))
        row_tokens = [f"{f:.6f}"]
        for idx, (mag_db, ang_deg) in enumerate(vals):
            row_tokens.append(f"{mag_db:.4f} {ang_deg:.4f}")
            if (idx + 1) % 4 == 0 and idx + 1 < len(vals):
                lines.append(" ".join(row_tokens))
                row_tokens = []
        if row_tokens:
            lines.append(" ".join(row_tokens))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _register_file_asset(
    store: Store,
    root_id: str,
    rel_path: str,
    file_path: Path,
    *,
    asset_id: str,
    kind: str = "s_param",
    title: str = "Synthetic asset",
    fields: dict[str, Any] | None = None,
) -> None:
    sha = hashlib.sha256(file_path.read_bytes()).hexdigest()
    file_id = f"file_{asset_id}"
    ext = file_path.suffix.lstrip(".").lower()
    store.conn.execute(
        "INSERT OR REPLACE INTO files "
        "(file_id, root_id, rel_path, name, ext, size, mtime_ns, content_sha256, status, level, scanned_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'ok', 2, '2026-12-27T00:00:00+00:00')",
        (file_id, root_id, rel_path, file_path.name, ext, file_path.stat().st_size, 0, sha),
    )
    store.conn.execute(
        "INSERT OR REPLACE INTO assets "
        "(asset_id, kind, title, locator, text, fields_json, tags_json, level, method, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, '[]', 2, 'rule', '2026-12-27T00:00:00+00:00')",
        (asset_id, kind, title, f"file:{rel_path}", title, json.dumps(fields or {})),
    )
    store.conn.execute(
        "INSERT OR REPLACE INTO file_assets (file_id, asset_id, ordinal) VALUES (?, ?, 0)",
        (file_id, asset_id),
    )
    store.commit()


def _make_rfpack_zip(dest: Path) -> None:
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "bundle_type": "rfauto_rfpack",
        "created_by": "synth-test",
        "created_at": "2026-12-27T00:00:00+00:00",
        "files": {},
    }
    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps(manifest))


# ------------------------------------------------------------------ Version
def test_v0103_version_and_schema_invariant() -> None:
    assert __version__ == "0.10.4"
    assert SCHEMA_VERSION == 15


# ------------------------------------------------------------------ KB-01 & KB-02
def test_kb01_self_query_zero_rmse_and_non_monotonic_resample(tmp_path: Path) -> None:
    # Pure-Python _linear_resample handles non-monotonic target_xs.
    xs = [1.0, 2.0, 3.0, 4.0]
    ys = [10.0, 20.0, 30.0, 40.0]
    vals = _linear_resample(xs, ys, [3.5, 1.5, 2.5], np=None)
    assert math.isclose(vals[0], 35.0, abs_tol=1e-9)
    assert math.isclose(vals[1], 15.0, abs_tol=1e-9)
    assert math.isclose(vals[2], 25.0, abs_tol=1e-9)

    # Anti-phase duplicate cancellation still works via _clean_complex_series.
    sig_cancel = extract_waveform_signature(
        [1e9, 2e9, 2e9, 3e9],
        s11_db=[-6.0, 0.0, 0.0, -6.0],
        s11_phase_rad=[0.0, 0.0, math.pi, 0.0],
        n_bins=5,
    )
    assert sig_cancel is not None
    assert sig_cancel["s11_db"][2] < -100.0

    # Self-query with rapidly varying phase achieves rmse_db <= 1e-5 and score == 1.0.
    pub = tmp_path / "pub"
    pub.mkdir()
    s2p = pub / "rapid_phase.s2p"
    freqs = [1.0, 2.0, 3.0, 4.0, 5.0]
    s11 = [(-3.0, 0.0), (-15.0, 170.0), (-4.0, -170.0), (-20.0, 15.0), (-5.0, -120.0)]
    s21 = [(-10.0, 0.0), (-1.5, -60.0), (-1.0, -120.0), (-2.0, -180.0), (-12.0, 120.0)]
    _write_s2p(s2p, freqs, s11, s21)
    sha = hashlib.sha256(s2p.read_bytes()).hexdigest()

    store = Store.open(tmp_path / "dkb.sqlite3")
    try:
        root_id = "root_pub"
        store.upsert_root(root_id, "pub", str(pub), False, {})
        _register_file_asset(store, root_id, "rapid_phase.s2p", s2p, asset_id="a_self")
        assert index_waveform_from_touchstone(store, "a_self", s2p)

        from design_kb.waveforms import load_touchstone_curves

        curves = load_touchstone_curves(s2p)
        hits = search_by_curve(
            store,
            curves["freqs_hz"],
            s11_db=curves["s11_db"],
            s21_db=curves["s21_db"],
            s11_phase_rad=curves["s11_phase_rad"],
            phase_aware=True,
            query_sha256=sha,
            query_path=s2p,
            exact_rerank=True,
            limit=5,
        )
        assert hits
        top = hits[0]
        assert top["asset_id"] == "a_self"
        assert top["rmse_db"] <= 1e-5
        assert top["score"] == 1.0
        assert top["exact_file_match"] is True
        assert top["reranked_exact"] is True

        # Signature-only self-query also achieves rmse_db <= 1e-5 and score == 1.0.
        sig_hits = search_by_curve(
            store,
            curves["freqs_hz"],
            s11_db=curves["s11_db"],
            s21_db=curves["s21_db"],
            s11_phase_rad=curves["s11_phase_rad"],
            phase_aware=True,
            exact_rerank=False,
            limit=5,
        )
        assert sig_hits
        assert sig_hits[0]["rmse_db"] <= 1e-5
        assert sig_hits[0]["score"] == 1.0
    finally:
        store.close()


def test_kb01_s5p_channel_disclosure_and_exact_rerank(tmp_path: Path) -> None:
    pub = tmp_path / "pub"
    pub.mkdir()
    q_file = pub / "net_match.s5p"
    alt_file = pub / "net_diff_s31.s5p"
    gone_file = pub / "net_gone.s5p"
    _write_s5p(q_file, s31_db=-10.0)
    _write_s5p(alt_file, s31_db=-30.0)  # S11/S21 identical, S31 differs by 20 dB
    _write_s5p(gone_file, s31_db=-12.0)

    store = Store.open(tmp_path / "dkb.sqlite3")
    try:
        root_id = "root_pub"
        store.upsert_root(root_id, "pub", str(pub), False, {})
        for aid, p in (("a_match", q_file), ("a_diff", alt_file), ("a_gone", gone_file)):
            _register_file_asset(store, root_id, p.name, p, asset_id=aid)
            assert index_waveform_from_touchstone(store, aid, p)
        gone_file.unlink()

        from design_kb.waveforms import load_touchstone_curves

        curves = load_touchstone_curves(q_file)

        # Signature-only must disclose partial channel coverage for 5-port networks.
        sig_hits = search_by_curve(
            store,
            curves["freqs_hz"],
            s11_db=curves["s11_db"],
            s21_db=curves["s21_db"],
            exact_rerank=False,
            limit=5,
        )
        assert len(sig_hits) == 3
        for hit in sig_hits:
            assert hit["channels_total"] == 25
            assert hit["channels_omitted_count"] == 23
            assert hit["partial_channel_coverage"] is True
            assert "partial_channel_coverage_warning" in hit

        # Exact rerank separates S31 by 20 dB and falls back cleanly for missing file.
        exact_hits = search_by_curve(
            store,
            curves["freqs_hz"],
            s11_db=curves["s11_db"],
            s21_db=curves["s21_db"],
            query_path=q_file,
            exact_rerank=True,
            limit=5,
        )
        by_id = {h["asset_id"]: h for h in exact_hits}
        assert exact_hits[0]["asset_id"] == "a_match"
        assert by_id["a_match"]["reranked_exact"] is True
        assert by_id["a_match"]["partial_channel_coverage"] is False
        assert by_id["a_match"]["channel_rmse_db"]["s31"] <= 1e-4
        assert by_id["a_diff"]["reranked_exact"] is True
        assert abs(by_id["a_diff"]["channel_rmse_db"]["s31"] - 20.0) < 0.1
        assert by_id["a_match"]["score"] > by_id["a_diff"]["score"]
        assert by_id["a_gone"]["reranked_exact"] is False
        assert "partial_channel_coverage_warning" in by_id["a_gone"]

        # Channel-restricted rerank on s31 works.
        ch_hits = search_by_curve(
            store,
            curves["freqs_hz"],
            s11_db=curves["s11_db"],
            s21_db=curves["s21_db"],
            query_path=q_file,
            channels=["S(3,1)"],
            exact_rerank=True,
            limit=5,
        )
        assert ch_hits[0]["asset_id"] == "a_match"
        assert ch_hits[0]["channels_compared"] == ["s31"]
        assert ch_hits[0]["partial_channel_coverage"] is False
    finally:
        store.close()


def test_kb02_phase_aware_exact_rerank_and_cli_options(tmp_path: Path) -> None:
    # Circular mean dedup handles +/-180 wrap cleanly.
    cleaned = _clean_phase_only_series([1e9, 2e9, 2e9, 3e9], [0.0, math.pi - 0.05, -math.pi + 0.05, 0.0])
    assert cleaned is not None
    assert abs(abs(cleaned[1][1]) - math.pi) < 0.1

    home = tmp_path / "lib"
    pub = tmp_path / "pub"
    pub.mkdir()
    in_phase = pub / "in_phase.s2p"
    anti_phase = pub / "anti_phase.s2p"
    freqs = [2.0, 2.5, 3.0, 3.5]
    _write_s2p(
        in_phase,
        freqs,
        [(-12.0, 10.0), (-18.0, 20.0), (-16.0, 30.0), (-10.0, 40.0)],
        [(-1.0, -20.0), (-0.8, -40.0), (-1.1, -60.0), (-2.0, -80.0)],
    )
    _write_s2p(
        anti_phase,
        freqs,
        [(-12.0, 190.0), (-18.0, 200.0), (-16.0, 210.0), (-10.0, 220.0)],
        [(-1.0, 160.0), (-0.8, 140.0), (-1.1, 120.0), (-2.0, 100.0)],
    )
    cfg = LibraryConfig(home=home, roots=[RootConfig(name="pub", path=pub, nda=False)])
    cfg.save()
    store = Store.open(home / "dkb.sqlite3")
    try:
        rid = "root_pub"
        store.upsert_root(rid, "pub", str(pub), False, {})
        _register_file_asset(store, rid, in_phase.name, in_phase, asset_id="a_in")
        _register_file_asset(store, rid, anti_phase.name, anti_phase, asset_id="a_anti")
        assert index_waveform_from_touchstone(store, "a_in", in_phase)
        assert index_waveform_from_touchstone(store, "a_anti", anti_phase)
    finally:
        store.close()

    runner = CliRunner()
    res = runner.invoke(
        app,
        [
            "wave-search",
            "--home",
            str(home),
            "--curve-file",
            str(in_phase),
            "--phase-aware",
            "--channels",
            "s11,s21",
            "--exact-rerank",
        ],
    )
    assert res.exit_code == 0, res.output
    assert "score=None" not in res.output
    assert "a_in" in res.output
    assert res.output.index("a_in") < res.output.index("a_anti")


# ------------------------------------------------------------------ NDA Leaks
def test_v0103_nda_leaks_closed_across_family_mcp_web(tmp_path: Path) -> None:
    home = tmp_path / "lib"
    pub = tmp_path / "pub"
    nda = tmp_path / "secret_nda"
    pub.mkdir()
    nda.mkdir()
    pub_s2p = pub / "pub.s2p"
    nda_s2p = nda / "secret_canary.s2p"
    _write_s2p(pub_s2p, [1.0, 2.0, 3.0], [(-15.0, 0.0)] * 3, [(-1.0, 0.0)] * 3)
    _write_s2p(nda_s2p, [1.0, 2.0, 3.0], [(-15.0, 0.0)] * 3, [(-1.0, 0.0)] * 3)
    pub_zip = pub / "public.rfpack.zip"
    nda_zip = nda / "secret_canary.rfpack.zip"
    _make_rfpack_zip(pub_zip)
    _make_rfpack_zip(nda_zip)

    cfg = LibraryConfig(
        home=home,
        roots=[
            RootConfig(name="pub", path=pub, nda=False),
            RootConfig(name="secret_root", path=nda, nda=True),
        ],
    )
    cfg.save()
    store = Store.open(home / "dkb.sqlite3")
    try:
        pub_rid = "root_pub"
        nda_rid = "root_secret"
        store.upsert_root(pub_rid, "pub", str(pub), False, {})
        store.upsert_root(nda_rid, "secret_root", str(nda), True, {})
        _register_file_asset(
            store,
            pub_rid,
            "pub.s2p",
            pub_s2p,
            asset_id="a_pub",
            kind="design_run",
            title="Public run",
            fields={"template_family": "public_tpl"},
        )
        _register_file_asset(
            store,
            nda_rid,
            "secret_canary.s2p",
            nda_s2p,
            asset_id="a_nda",
            kind="design_run",
            title="Canary secret run",
            fields={"template_family": "canary_secret_tpl"},
        )

        # 1. export_rfpack fails closed on NDA asset_id.
        with pytest.raises(FileNotFoundError):
            export_rfpack(store, "a_nda", tmp_path / "out.rfpack.zip")

        # 2. run_hygiene_audit(check_physics=True) never touches NDA asset.
        hygiene = run_hygiene_audit(store, check_physics=True)
        assert "a_nda" not in json.dumps(hygiene)
        assert "secret_canary" not in json.dumps(hygiene)

        # 3. _known_templates excludes NDA templates.
        tpls = _known_templates(store)
        assert "public_tpl" in tpls
        assert "canary_secret_tpl" not in tpls

        # 4. Store.status(exclude_nda=True) hides NDA root & counts, default keeps them.
        full_st = store.status()
        assert len(full_st["roots"]) == 2
        assert full_st["assets"] == 2
        pub_st = store.status(exclude_nda=True)
        assert len(pub_st["roots"]) == 1
        assert pub_st["nda_roots_excluded"] == 1
        assert pub_st["assets"] == 1
        assert pub_st["files"] == 1
        assert "secret_root" not in json.dumps(pub_st)
    finally:
        store.close()

    # 5. MCP dkb_inspect_rfpack refuses NDA .rfpack.zip & outside-root path, dkb_status hides NDA.
    mcp_mod = pytest.importorskip("design_kb.mcp_server")
    server = mcp_mod.build_server(home, profile="full")

    def _tool_text(res: Any) -> str:
        sc = getattr(res, "structured_content", None)
        if sc is not None:
            return json.dumps(sc, ensure_ascii=False, default=str)
        content = getattr(res, "content", res)
        parts = [getattr(c, "text", str(c)) for c in content] if isinstance(content, (list, tuple)) else [str(content)]
        return "\n".join(parts)

    async def _check_mcp() -> None:
        bad_txt = _tool_text(await server.call_tool("dkb_inspect_rfpack", {"zip_path": str(nda_zip)}))
        bad_obj = json.loads(bad_txt)
        assert bad_obj.get("ok") is False
        assert "outside registered roots" in str(bad_obj.get("error", ""))
        assert bad_obj.get("manifest") is None

        ok_txt = _tool_text(await server.call_tool("dkb_inspect_rfpack", {"zip_path": str(pub_zip)}))
        assert json.loads(ok_txt).get("ok") is True

        st_txt = _tool_text(await server.call_tool("dkb_status", {}))
        st_obj = json.loads(st_txt)
        assert "secret_root" not in st_txt
        assert st_obj.get("nda_roots_excluded") == 1

    asyncio.run(_check_mcp())

    # 6. Web server /api/status, POST /api/rfpack/inspect, and standalone GET /api/wave-search.
    srv, web_store = build_app(home, host="127.0.0.1", port=0)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{srv.server_port}"
    try:
        with urllib.request.urlopen(f"{base}/api/status", timeout=10) as resp:
            api_st = json.loads(resp.read().decode("utf-8"))
        assert api_st["nda_roots_excluded"] == 1
        assert "secret_root" not in json.dumps(api_st)
        assert "canary_secret_tpl" not in json.dumps(api_st)

        # Standalone Smith-chart query without f_min/f_max succeeds (200).
        with urllib.request.urlopen(f"{base}/api/wave-search?gamma_re=0.2&gamma_im=-0.1&gamma_radius=0.5", timeout=10) as resp:
            assert resp.status == 200
            ws_data = json.loads(resp.read().decode("utf-8"))
            assert "results" in ws_data

        # POST /api/rfpack/inspect rejects NDA zip path with 403.
        req_nda = urllib.request.Request(
            f"{base}/api/rfpack/inspect",
            data=json.dumps({"path": str(nda_zip)}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req_nda, timeout=10)
        assert exc_info.value.code == 403

        # POST /api/rfpack/inspect allows public registered zip path.
        req_pub = urllib.request.Request(
            f"{base}/api/rfpack/inspect",
            data=json.dumps({"path": str(pub_zip)}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req_pub, timeout=10) as resp:
            assert resp.status == 200
    finally:
        srv.shutdown()
        srv.server_close()
        web_store.close()


# ------------------------------------------------------------------ bool(str) & readonly
def test_v0103_strict_bool_coercion_and_readonly_store(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="must be a boolean"):
        RootConfig.from_dict({"name": "r", "path": str(tmp_path), "nda": "false"})
    with pytest.raises(ValueError, match="must be a boolean"):
        _coerce_spec({"name": "peer", "path": str(tmp_path), "allow_nda": "false"})
    with pytest.raises(ValueError, match="must be a boolean"):
        _coerce_spec({"name": "peer", "path": str(tmp_path), "enabled": "false"})
    with pytest.raises(ValueError, match="must be a boolean"):
        _coerce_predicate_item({"param": "s11", "expr": "<= -10 dB", "nda": "false"}, 0)

    bad_eval = tmp_path / "eval.yaml"
    bad_eval.write_text('- query: "test"\n  unanswerable: "false"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="must be a boolean"):
        load_cases(bad_eval)

    bad_pack = tmp_path / "bad.dkbpack.zip"
    with zipfile.ZipFile(bad_pack, "w") as zf:
        zf.writestr("manifest.json", json.dumps({"schema": "design-kb-pack/1", "nda_attestation": "false"}))
        zf.writestr("assets.jsonl", "")
    with pytest.raises(ValueError, match="must be a boolean"):
        inspect_pack(bad_pack)

    db_path = tmp_path / "dkb.sqlite3"
    s0 = Store.open(db_path)
    s0.close()
    fs = fed_open_ro(db_path)
    ps = plugin_open_ro(db_path)
    try:
        assert fs.readonly is True
        assert ps.readonly is True
    finally:
        fs.close()
        ps.close()


# ------------------------------------------------------------------ Numeric & Path Fixes
def test_v0103_finder_s21_nan_cp437_zip_hash_filename_and_office_ascii(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. finder.compare_curves filters NaN in s21.
    a = tmp_path / "a.s2p"
    b = tmp_path / "b.s2p"
    a.write_text("# GHz S DB R 50\n1 -10 0 -1 0 -1 0 -10 0\n2 -12 0 NaN 0 NaN 0 -12 0\n3 -14 0 -2 0 -2 0 -14 0\n", encoding="utf-8")
    b.write_text("# GHz S DB R 50\n1 -10 0 -1 0 -1 0 -10 0\n2 -12 0 -1.5 0 -1.5 0 -12 0\n3 -14 0 -2 0 -2 0 -14 0\n", encoding="utf-8")
    cmp_res = compare_s_param_curves(a, b)
    assert "s21_db_rmse" in cmp_res and math.isfinite(cmp_res["s21_db_rmse"])

    # 2. CP437-wrapped GB18030 ZIP member name decoding when flag 0x800 is unset.
    cn_name = "测试/滤波器.s2p"
    info_gb = zipfile.ZipInfo(cn_name.encode("gb18030").decode("cp437"))
    info_gb.flag_bits = 0
    assert _decode_zip_member_name(info_gb) == cn_name

    # 3. Literal '#' in curve filename is still located on disk when container is None.
    root_dir = tmp_path / "root"
    root_dir.mkdir()
    sharp = root_dir / "run#1.s2p"
    _write_s2p(sharp, [1.0, 2.0], [(-10.0, 0.0)] * 2, [(-1.0, 0.0)] * 2)
    cfg = LibraryConfig(home=tmp_path, roots=[RootConfig(name="r", path=root_dir)])
    asset = {"fields": {}, "files": [{"root": "r", "rel_path": "run#1.s2p", "container": None}]}
    found, _label, _reason = _locate_curve_file(cfg, asset)
    assert found == sharp

    # 4. office.convert uses ASCII temp filename doc.<ext> for LibreOffice.
    cn_doc = tmp_path / "中文测试报告.doc"
    cn_doc.write_bytes(b"synthetic-doc")
    seen_args: list[str] = []

    class _FakeProc:
        def __init__(self, cmd: list[str], **_kw: Any) -> None:
            seen_args.extend(cmd)
            outdir = Path(cmd[cmd.index("--outdir") + 1])
            src = Path(cmd[-1])
            (outdir / f"{src.stem}.docx").write_bytes(b"fake-docx")

        def communicate(self, timeout: int = 0) -> tuple[bytes, bytes]:
            return b"", b""

    monkeypatch.setattr("design_kb.connectors.office.subprocess.Popen", _FakeProc)
    out_path = office_convert(cn_doc, tmp_path / "work", "docx", "soffice")
    assert out_path.name == "doc.docx"
    assert Path(seen_args[-1]).name == "doc.doc"
