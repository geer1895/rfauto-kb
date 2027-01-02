"""Counterexample-first regressions for v0.16.0 UX polish and hardening."""

from __future__ import annotations

import hashlib
import json
import signal
import threading
import tomllib
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import urlopen

import pytest
from typer.testing import CliRunner

from design_kb import __version__
from design_kb.cli import app
from design_kb.config import LibraryConfig, RootConfig
from design_kb.connectors import default_registry
from design_kb.pipeline import Ingestor
from design_kb.store import SCHEMA_VERSION, Store
from design_kb.web.server import build_app

REPO_ROOT = Path(__file__).resolve().parent.parent
runner = CliRunner()


def _invoke_json(home: Path, *args: str) -> dict:
    res = runner.invoke(app, ["--home", str(home), *args], catch_exceptions=False)
    assert res.exit_code == 0, res.output
    return json.loads(res.stdout)


def test_doctor_reports_optional_extras_and_py313_ocr_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """dkb doctor reports optional extra availability and warns about OCR on Python 3.13+."""
    import design_kb.connectors as connectors_mod

    # Simulate core-only environment + Python 3.13 without breaking stdlib/pydantic version checks
    monkeypatch.setattr(connectors_mod.importlib.util, "find_spec", lambda _name: None)
    monkeypatch.setattr(
        connectors_mod,
        "sys",
        SimpleNamespace(version_info=(3, 13, 1, "final", 0)),
    )

    report = _invoke_json(tmp_path / "lib", "doctor")
    report_flag = _invoke_json(tmp_path / "lib", "doctor", "--json")
    assert report_flag["optional_extras"] == report["optional_extras"]
    assert "optional_extras" in report
    extras = report["optional_extras"]
    for key in ("docs", "ocr", "mcp", "data", "vectors", "ann", "gds", "docling"):
        assert key in extras
        assert extras[key]["installed"] is False
    assert any("rapidocr" in w.lower() or "3.13" in w for w in report.get("warnings", []))


def test_coverage_and_scan_distinguish_missing_extra_from_no_connector(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """L0 files awaiting [docs]/[ocr] must report missing extra, NOT 'no connector yet'."""
    import design_kb.connectors as connectors_mod
    from design_kb.connectors import office as office_mod

    data = tmp_path / "data"
    data.mkdir()
    (data / "notes.docx").write_bytes(b"fake-docx")
    (data / "mesh.vtu").write_text("vtu", encoding="utf-8")

    # Pretend python-docx / docs extras are NOT installed.
    orig_find_spec = connectors_mod.importlib.util.find_spec

    def fake_find_spec(name: str):
        if name in {"docx", "pptx", "openpyxl", "pdfplumber", "pypdfium2", "pypdf", "bs4", "PIL"}:
            return None
        return orig_find_spec(name)

    monkeypatch.setattr(connectors_mod.importlib.util, "find_spec", fake_find_spec)
    monkeypatch.setattr(office_mod, "library", lambda _name: None)

    home = tmp_path / "lib"
    assert runner.invoke(app, ["--home", str(home), "init"]).exit_code == 0
    assert runner.invoke(app, ["--home", str(home), "root", "add", "r", str(data)]).exit_code == 0

    scan_res = runner.invoke(app, ["--home", str(home), "scan", "--no-guard"], catch_exceptions=False)
    assert scan_res.exit_code == 0, scan_res.output
    assert "docs" in scan_res.output.lower()
    assert "pip install" in scan_res.output

    # Verify JSON scan payload carries missing_extra_files
    scan_json = _invoke_json(home, "scan", "--no-guard", "--force", "--json")
    assert scan_json[0]["missing_extra_files"]["count"] >= 1
    assert "docs" in scan_json[0]["missing_extra_files"]["extras"]
    assert "pip install" in scan_json[0]["missing_extra_files"]["install_hint"]

    # Coverage separates missing_extra (.docx) from no_connector_yet (.vtu)
    cov_json = _invoke_json(home, "coverage", "--json")
    assert any(item["ext"] == "docx" for item in cov_json.get("missing_extra", []))
    assert not any(item["ext"] == "docx" for item in cov_json.get("no_connector_yet", []))
    assert any(item["ext"] == "vtu" for item in cov_json.get("no_connector_yet", []))

    cov_text = runner.invoke(app, ["--home", str(home), "coverage"], catch_exceptions=False).output
    assert "missing extra" in cov_text.lower()
    assert ".docx" in cov_text
    assert "no connector yet" in cov_text.lower()
    assert ".vtu" in cov_text


def test_demo_reports_skipped_reason_when_docs_extra_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """dkb demo explicitly states why bs4/[docs] cases were skipped."""
    import design_kb.eval as eval_mod

    orig_importable = eval_mod._importable
    monkeypatch.setattr(eval_mod, "_importable", lambda name: False if name == "bs4" else orig_importable(name))

    folder = tmp_path / "demo_dir"
    lib = tmp_path / "demo_lib"
    res = runner.invoke(
        app,
        ["demo", "--folder", str(folder), "--library", str(lib)],
        catch_exceptions=False,
    )
    assert res.exit_code == 0, res.output
    assert "skipped" in res.output.lower()
    assert "docs" in res.output.lower()
    assert "pip install" in res.output


def test_siblings_do_not_pollute_fts_search_coverage(tmp_path: Path) -> None:
    """Degraded/unrelated files must NOT get coverage=1.0 from neighboring filenames."""
    data = tmp_path / "mixed"
    data.mkdir()
    (data / "bad_yaml.yaml").write_text(":\n  - [broken", encoding="utf-8")
    (data / "real_divider_doc.md").write_text(
        "# 功分器设计\n\n威尔金森功分器隔离电阻为 100 ohm。\n",
        encoding="utf-8",
    )

    home = tmp_path / "lib"
    cfg = LibraryConfig.load(home)
    home.mkdir(parents=True, exist_ok=True)
    store = Store.open(home / "dkb.sqlite3")
    try:
        root = RootConfig(name="r", path=data)
        Ingestor(store, default_registry(), home, cfg.ingest, guard=False).scan(root)
        # Sibling metadata field MUST still be preserved.
        sib_row = store.conn.execute(
            "SELECT a.fields_json FROM assets a JOIN file_assets fa ON fa.asset_id = a.asset_id "
            "JOIN files f ON f.file_id = fa.file_id WHERE f.rel_path = 'bad_yaml.yaml'"
        ).fetchone()
        assert sib_row is not None
        assert "siblings" in json.loads(sib_row[0])

        # Searching a word that appears ONLY in the neighbor's filename must NOT match bad_yaml.yaml.
        (data / "测试文档_独有词甲乙丙.txt").write_text("普通内容无特殊词。\n", encoding="utf-8")
        (data / "unrelated.bin").write_bytes(b"\x00\x01\x02\x03")
        Ingestor(store, default_registry(), home, cfg.ingest, guard=False).scan(root, force=True)

        hits = _invoke_json(home, "search", "独有词甲乙丙", "--json")["hits"]
        hit_files = [f["rel_path"] for h in hits for f in h.get("files", [])]
        assert "unrelated.bin" not in hit_files
        assert "bad_yaml.yaml" not in hit_files
    finally:
        store.close()


def test_web_favicon_does_not_404(tmp_path: Path) -> None:
    """GET /favicon.ico returns 204 or 200 image/svg+xml instead of 404."""
    home = tmp_path / "lib"
    home.mkdir()
    store = Store.open(home / "dkb.sqlite3")
    store.close()
    server, store = build_app(home, host="127.0.0.1", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        try:
            with urlopen(f"http://127.0.0.1:{port}/favicon.ico", timeout=5) as resp:
                assert resp.status in (200, 204)
                if resp.status == 200:
                    assert "svg" in (resp.headers.get("Content-Type") or "").lower()
        except HTTPError as exc:
            pytest.fail(f"/favicon.ico returned HTTP {exc.code}")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        store.close()


def test_pipeline_scan_sigint_checkpoints_wal_and_restores_handler(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SIGINT during scan stops cleanly, marks partial/interrupted, checkpoints WAL, restores handler."""
    data = tmp_path / "src"
    data.mkdir()
    for i in range(5):
        (data / f"doc_{i}.txt").write_text(f"sample document {i}\n", encoding="utf-8")

    home = tmp_path / "lib"
    home.mkdir()
    store = Store.open(home / "dkb.sqlite3")
    orig_sigint = signal.getsignal(signal.SIGINT)
    installed: dict[int, object] = {}
    orig_signal = signal.signal

    def spy_signal(sig, handler):
        if sig in (signal.SIGINT, getattr(signal, "SIGTERM", None)):
            installed[int(sig)] = handler
        return orig_signal(sig, handler)

    monkeypatch.setattr(signal, "signal", spy_signal)

    ingestor = Ingestor(store, default_registry(), home, guard=False)
    orig_process = ingestor._process
    fired = {"done": False}
    checkpoints: list[str] = []
    orig_fold = ingestor._fold_log

    def spy_fold():
        checkpoints.append("fold")
        return orig_fold()

    def stop_after_first(*args, **kwargs):
        res = orig_process(*args, **kwargs)
        if not fired["done"] and signal.SIGINT in installed:
            fired["done"] = True
            handler = installed[int(signal.SIGINT)]
            assert callable(handler)
            handler(signal.SIGINT, SimpleNamespace())
        return res

    monkeypatch.setattr(ingestor, "_process", stop_after_first)
    monkeypatch.setattr(ingestor, "_fold_log", spy_fold)

    try:
        report = ingestor.scan(RootConfig(name="r", path=data))
        assert report.interrupted is True
        assert report.complete is False
        assert report.ok == 1
        assert "fold" in checkpoints
        assert signal.getsignal(signal.SIGINT) == orig_sigint
    finally:
        store.close()


def test_v016_onboarding_version_and_invariants() -> None:
    """Four-name onboarding, v0.16.0 bump, SCHEMA==17, 2 core deps, SKILL mirror parity."""
    assert __version__ == "0.16.1"
    assert SCHEMA_VERSION == 17
    parsed = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert parsed["project"]["version"] == "0.16.1"
    assert len(parsed["project"]["dependencies"]) == 2
    assert set(parsed["project"]["dependencies"]) == {"typer>=0.12", "pyyaml>=6.0"}

    help_res = runner.invoke(app, ["--help"], catch_exceptions=False)
    assert help_res.exit_code == 0
    for token in ("rfauto-kb", "design-kb", "design_kb", "dkb"):
        assert token in help_res.output

    for readme_name in ("README.md", "README_zh.md"):
        top15 = "\n".join(
            (REPO_ROOT / readme_name).read_text(encoding="utf-8").splitlines()[:15]
        )
        for token in ("rfauto-kb", "design-kb", "design_kb", "dkb"):
            assert token in top15, f"{readme_name} top 15 lines missing {token!r}"

    skill_a = (REPO_ROOT / "skills" / "rfauto-kb" / "SKILL.md").read_bytes()
    skill_b = (REPO_ROOT / ".agents" / "skills" / "rfauto-kb" / "SKILL.md").read_bytes()
    assert b"\r\n" not in skill_a
    assert hashlib.sha256(skill_a).hexdigest() == hashlib.sha256(skill_b).hexdigest()

    mcp_doc = (REPO_ROOT / "docs" / "mcp.md").read_text(encoding="utf-8")
    for tool_name in (
        "dkb_analyze",
        "dkb_antenna_patterns",
        "dkb_compare_curves",
        "dkb_convergence",
        "dkb_export_targets",
        "dkb_hygiene_audit",
        "dkb_inspect_rfpack",
        "dkb_read_file",
        "dkb_solver_hints",
        "dkb_wave_search",
        "dkb_waveform_features",
    ):
        assert f"`{tool_name}`" in mcp_doc, f"docs/mcp.md table missing {tool_name}"


def test_status_surfaces_exact_file_duplicates_and_dedup_hint(tmp_path: Path) -> None:
    """dkb status surfaces exact_file_duplicates even before dedup mark runs."""
    data = tmp_path / "dups"
    data.mkdir()
    payload = b"S" * 4096
    (data / "copy_a.bin").write_bytes(payload)
    (data / "copy_b.bin").write_bytes(payload)

    home = tmp_path / "lib"
    assert runner.invoke(app, ["--home", str(home), "init"]).exit_code == 0
    assert runner.invoke(app, ["--home", str(home), "root", "add", "r", str(data)]).exit_code == 0
    assert runner.invoke(app, ["--home", str(home), "scan", "--no-guard"]).exit_code == 0

    st = _invoke_json(home, "status", "--json")
    assert "exact_file_duplicates" in st
    assert st["exact_file_duplicates"]["cluster_count"] == 1
    assert st["exact_file_duplicates"]["redundant_copies"] == 1

    text = runner.invoke(app, ["--home", str(home), "status"], catch_exceptions=False).output
    assert "exact file duplicates" in text.lower()
    assert "dedup" in text.lower()


def test_stats_by_template_includes_design_facets_template(tmp_path: Path) -> None:
    """dkb stats --by template falls back to design_facets.template when fields_json omits it."""
    home = tmp_path / "lib"
    home.mkdir()
    store = Store.open(home / "dkb.sqlite3")
    try:
        store.upsert_root("r", "r", str(tmp_path), False, {})
        from design_kb.contracts import AssetDraft, FileRecord, Level

        rec = FileRecord(
            path=tmp_path / "a.s2p",
            rel_path="a.s2p",
            name="a.s2p",
            ext="s2p",
            size=10,
            mtime_ns=1,
            content_sha256="sha_facet_tpl",
            root_id="r",
            root_path=tmp_path,
        )
        fid = store.upsert_file(rec)
        ids = store.replace_assets(
            fid,
            [AssetDraft(kind="s_param", title="a.s2p", locator="root", text="s param", fields={}, level=Level.PARSED)],
            content_sha256="sha_facet_tpl",
            connector_id="sparam_file",
            connector_version="1",
        )
        # Simulate facet inheritance populating design_facets.template without touching fields_json.
        store.conn.execute(
            "INSERT OR REPLACE INTO design_facets (asset_id, kind, template, updated_at) "
            "VALUES (?, 's_param', 'wilkinson_power_divider', '2027-01-01T00:00:00Z')",
            (ids[0],),
        )
        store.commit()
    finally:
        store.close()

    res = _invoke_json(home, "stats", "--by", "template", "--json")
    assert res["groups"] == [{"value": "wilkinson_power_divider", "count": 1}]
    assert res.get("value_source") == "fields_and_design_facets"


def test_hygiene_audit_passes_vna_origin_and_keeps_real_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """hygiene-audit passes origin from fidelity_tier, ignores OUT_OF_SCOPE/WARN, keeps FAIL."""
    import design_kb.contract_bridge as cb_mod
    from design_kb.contracts import AssetDraft, FileRecord, Level
    from design_kb.family_exchange import run_hygiene_audit

    data = tmp_path / "sp"
    data.mkdir()
    for name in ("vna_ok.s2p", "vna_bad.s2p", "em_sim.s2p", "unknown.s2p"):
        (data / name).write_text("! test\n# GHz S DB R 50\n1.0 -15 -3 -3 -15\n", encoding="utf-8")

    home = tmp_path / "lib"
    home.mkdir()
    store = Store.open(home / "dkb.sqlite3")
    seen_origins: dict[str, str] = {}
    try:
        store.upsert_root("r", "r", str(data), False, {})
        specs = [
            ("vna_ok.s2p", {"fidelity_tier": "vna_measurement"}, "s1"),
            ("vna_bad.s2p", {"fidelity_tier": "vna_measurement"}, "s2"),
            ("em_sim.s2p", {"fidelity_tier": "em_3d"}, "s3"),
            ("unknown.s2p", {}, "s4"),
        ]
        for fname, fields, sha in specs:
            rec = FileRecord(
                path=data / fname, rel_path=fname, name=fname, ext="s2p",
                size=(data / fname).stat().st_size, mtime_ns=1, content_sha256=sha,
                root_id="r", root_path=data,
            )
            fid = store.upsert_file(rec)
            store.replace_assets(
                fid,
                [AssetDraft(kind="s_param", title=fname, locator="root", text=fname, fields=fields, level=Level.PARSED)],
                content_sha256=sha, connector_id="sparam_file", connector_version="1",
            )
        store.commit()

        monkeypatch.setattr(cb_mod, "_resolve_contract_exe", lambda _exe=None: "fake-rf-contract")

        def fake_audit(path, *, origin="em_simulation", **_kw):
            name = Path(path).name
            seen_origins[name] = origin
            if name == "vna_ok.s2p":
                return {"available": True, "physics_verified": False, "overall_status": "OUT_OF_SCOPE"}
            if name == "vna_bad.s2p":
                return {
                    "available": True, "physics_verified": False, "overall_status": "FAIL",
                    "failed_checks": ["passivity"], "root_causes": ["real gain"],
                }
            return {"available": True, "physics_verified": True, "overall_status": "PASS"}

        monkeypatch.setattr(cb_mod, "audit_touchstone", fake_audit)
        res = run_hygiene_audit(store, check_physics=True, limit=0)

        assert seen_origins == {
            "vna_ok.s2p": "vna_measurement",
            "vna_bad.s2p": "vna_measurement",
            "em_sim.s2p": "em_simulation",
            "unknown.s2p": "auto",
        }
        # Only confirmed FAIL is reported as poison (OUT_OF_SCOPE is NOT poison).
        poison = res["poison_samples"]
        assert [p["title"] for p in poison] == ["vna_bad.s2p"]
        assert poison[0]["origin"] == "vna_measurement"
        assert poison[0]["overall_status"] == "FAIL"
        assert res["physics_audit_errors"] == []
    finally:
        store.close()


def test_in_process_touchstone_resolves_auto_and_warns_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_try_in_process_touchstone resolves origin='auto'; WARN requires detected_active=True; errors surface."""
    import sys
    import types

    import design_kb.contract_bridge as cb_mod
    from design_kb.contracts import AssetDraft, FileRecord, Level
    from design_kb.family_exchange import run_hygiene_audit

    s2p = tmp_path / "unknown_bad.s2p"
    s2p.write_text("! no signature\n# GHz S DB R 50\n1.0 -10 2 2 -10\n", encoding="utf-8")

    # Build a faithful stub of rfauto_contract that rejects origin="auto" just like real diagnose_network.
    import importlib.machinery

    pkg = types.ModuleType("rfauto_contract")
    pkg.__spec__ = importlib.machinery.ModuleSpec("rfauto_contract", loader=None)
    io_mod = types.ModuleType("rfauto_contract.io")
    ts_mod = types.ModuleType("rfauto_contract.io.touchstone")
    svc_mod = types.ModuleType("rfauto_contract.services")
    diag_mod = types.ModuleType("rfauto_contract.services.diagnosis")
    eng_mod = types.ModuleType("rfauto_contract.engine")
    batch_mod = types.ModuleType("rfauto_contract.engine.batch")

    ts_mod.load_touchstone = lambda p: {"path": str(p)}
    batch_mod.infer_origin_with_reason = lambda _p: ("em_simulation", "default_em_simulation")

    def strict_diagnose(_net, *, origin="em_simulation", **_kw):
        if origin not in ("em_simulation", "vna_measurement"):
            raise ValueError(f"Unsupported artifact origin {origin!r}")

        class _Rep:
            def model_dump(self, mode="json"):
                return {
                    "overall_status": "FAIL",
                    "forensics_clean": False,
                    "metadata": {"credibility_states": {"physics_verified": False}, "root_causes": ["non-passive"]},
                    "results": [{"rule_id": "passivity", "status": "FAIL"}],
                }

        return _Rep()

    diag_mod.diagnose_network = strict_diagnose
    for name, mod in (
        ("rfauto_contract", pkg),
        ("rfauto_contract.io", io_mod),
        ("rfauto_contract.io.touchstone", ts_mod),
        ("rfauto_contract.services", svc_mod),
        ("rfauto_contract.services.diagnosis", diag_mod),
        ("rfauto_contract.engine", eng_mod),
        ("rfauto_contract.engine.batch", batch_mod),
    ):
        monkeypatch.setitem(sys.modules, name, mod)

    resolved = cb_mod._try_in_process_touchstone(s2p, origin="auto")
    assert resolved is not None
    assert resolved["origin"] == "em_simulation"
    assert resolved["physics_verified"] is False
    assert resolved["overall_status"] == "FAIL"

    # Also verify fail-closed WARN exemption (requires detected_active=True) and physics_audit_errors surfacing.
    home = tmp_path / "lib"
    home.mkdir()
    store = Store.open(home / "dkb.sqlite3")
    try:
        store.upsert_root("r", "r", str(tmp_path), False, {})
        cases = [
            ("tampered_warn.s2p", {"contract_audit": {"physics_verified": False, "overall_status": "WARN"}}, "w1"),
            (
                "active_warn.s2p",
                {"contract_audit": {"physics_verified": False, "overall_status": "WARN", "detected_active": True}},
                "w2",
            ),
            ("err_case.s2p", {"fidelity_tier": "em_3d"}, "w3"),
        ]
        for fname, fields, sha in cases:
            f = tmp_path / fname
            f.write_text("! test\n# GHz S DB R 50\n1.0 -15 -3 -3 -15\n", encoding="utf-8")
            rec = FileRecord(
                path=f, rel_path=fname, name=fname, ext="s2p",
                size=f.stat().st_size, mtime_ns=1, content_sha256=sha,
                root_id="r", root_path=tmp_path,
            )
            fid = store.upsert_file(rec)
            store.replace_assets(
                fid,
                [AssetDraft(kind="s_param", title=fname, locator="root", text=fname, fields=fields, level=Level.PARSED)],
                content_sha256=sha, connector_id="sparam_file", connector_version="1",
            )
        store.commit()

        monkeypatch.setattr(cb_mod, "_resolve_contract_exe", lambda _exe=None: "fake-rf-contract")
        monkeypatch.setattr(
            cb_mod,
            "audit_touchstone",
            lambda p, **_kw: (
                {"available": True, "physics_verified": None, "source": "in_process_error", "reason": "boom"}
                if Path(p).name == "err_case.s2p"
                else {"available": True, "physics_verified": False, "overall_status": "WARN", "detected_active": True}
            ),
        )
        res = run_hygiene_audit(store, check_physics=True, limit=0)
        assert [p["title"] for p in res["poison_samples"]] == ["tampered_warn.s2p"]
        assert [e["title"] for e in res["physics_audit_errors"]] == ["err_case.s2p"]
    finally:
        store.close()

    for readme_name in ("README.md", "README_zh.md"):
        tail = (REPO_ROOT / readme_name).read_text(encoding="utf-8").splitlines()[-1]
        assert "v0.16.1" in tail and "v0.15.1" not in tail.split()[-1], f"{readme_name} footer stale: {tail}"
