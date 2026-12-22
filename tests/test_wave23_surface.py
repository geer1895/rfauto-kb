from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any

import anyio
import pytest
from typer.testing import CliRunner

from design_kb import service
from design_kb.cli import app
from design_kb.config import LibraryConfig, RootConfig
from design_kb.contracts import AssetDraft, FileRecord, Level
from design_kb.graph import build as build_graph
from design_kb.memory import add_note, approve_note
from design_kb.store import Store
from design_kb.vectors import encoder_cached
from design_kb.waveform_features import extract_waveform_features, upsert_waveform_features

runner = CliRunner()


def _run_cli(home: Path, *args: str, expect: int = 0):
    res = runner.invoke(app, ["--home", str(home), *args], catch_exceptions=False)
    assert res.exit_code == expect, f"cmd={args} exit={res.exit_code}\nstdout={res.stdout}\nstderr={res.stderr}"
    return res


def _write_s2p(path: Path, f_min_ghz: float = 2.0, f_max_ghz: float = 3.0, n: int = 21, dip_ghz: float = 2.45) -> None:
    lines = ["# GHZ S DB R 50"]
    for i in range(n):
        f = f_min_ghz + (f_max_ghz - f_min_ghz) * i / (n - 1)
        s11 = -3.0 - 22.0 * math.exp(-((f - dip_ghz) / 0.12) ** 2)
        s21 = -3.2 - 1.5 * ((f - dip_ghz) ** 2)
        lines.append(f"{f:.6f} {s11:.4f} -45.0 {s21:.4f} -90.0 {s21:.4f} -90.0 {s11:.4f} -45.0")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_svg_plot(path: Path) -> None:
    pts = []
    for i in range(21):
        x = 50 + i * 20
        f = 2.0 + i * 0.05
        s11 = -3.0 - 20.0 * math.exp(-((f - 2.4) / 0.12) ** 2)
        y = 50 + ((-s11) / 30.0) * 200
        pts.append(f"{x:.1f},{y:.1f}")
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 500 300" width="500" height="300">'
        f'<polyline fill="none" stroke="#0000ff" stroke-width="2" points="{" ".join(pts)}" />'
        "</svg>"
    )
    path.write_text(svg, encoding="utf-8")


def _seed_wave23_library(home: Path, root_dir: Path) -> dict[str, Any]:
    root_dir.mkdir(parents=True, exist_ok=True)
    s2p_path = root_dir / "wpd.s2p"
    doc_path = root_dir / "notes.md"
    svg_path = root_dir / "s11_plot.svg"
    _write_s2p(s2p_path, dip_ghz=2.40)
    doc_path.write_text("# Design Guide\n\n## Tuning\n\narm_len_mm controls resonance frequency at 2.4 GHz.\n", encoding="utf-8")
    _write_svg_plot(svg_path)

    cfg = LibraryConfig.load(home)
    cfg.roots.append(RootConfig(name="lab", path=root_dir))
    cfg.save()

    store = Store.open(home / "dkb.sqlite3")
    store.upsert_root("lab", "lab", str(root_dir), False, {})

    fid_s2p = store.upsert_file(
        FileRecord(
            path=s2p_path, rel_path="wpd.s2p", name="wpd.s2p", ext="s2p",
            size=s2p_path.stat().st_size, mtime_ns=s2p_path.stat().st_mtime_ns,
            content_sha256="sha_s2p", root_id="lab", root_path=root_dir,
        )
    )
    fid_doc = store.upsert_file(
        FileRecord(
            path=doc_path, rel_path="notes.md", name="notes.md", ext="md",
            size=doc_path.stat().st_size, mtime_ns=doc_path.stat().st_mtime_ns,
            content_sha256="sha_doc", root_id="lab", root_path=root_dir,
        )
    )

    tpl = "wilkinson_power_divider"
    run_id = store.add_asset(
        fid_s2p,
        AssetDraft(
            kind="design_run",
            title="WPD run 1",
            text="wilkinson power divider 2.4 GHz rogers4350b pass",
            method="test",
            level=Level.PARSED,
            fields={
                "run_id": "run_01",
                "template_family": tpl,
                "band_ghz": [2.3, 2.5],
                "substrate": "rogers4350b",
                "er": 3.66,
                "h_mm": 0.508,
                "channel": "hfss",
                "fidelity_tier": "hfss",
                "params": {"arm_len_mm": 19.0, "w_mm": 1.5},
                "cost": 0.35,
                "verdict": "pass",
                "contract_audit": {"physics_verified": True},
            },
        ),
        connector_id="test",
        connector_version="1",
        content_sha256="run_01",
    )

    for idx, (arm, w, cost, verdict) in enumerate([
        (18.0, 1.5, 0.80, "fail"),
        (19.0, 1.5, 0.25, "pass"),
        (20.0, 1.5, 0.45, "pass"),
        (19.0, 1.2, 0.30, "pass"),
        (17.2, 1.1, 1.40, "fail"),
    ]):
        store.add_asset(
            fid_s2p,
            AssetDraft(
                kind="eval_point",
                title=f"WPD pt {idx}",
                text=f"wilkinson eval {idx} arm_len_mm={arm}",
                method="test",
                level=Level.PARSED,
                fields={
                    "run_id": "run_01",
                    "template_family": tpl,
                    "trial_number": idx,
                    "params": {"arm_len_mm": arm, "w_mm": w},
                    "cost": cost,
                    "channel": "hfss",
                    "fidelity_tier": "hfss",
                    "band_ghz": [2.3, 2.5],
                    "substrate": "rogers4350b",
                    "er": 3.66,
                    "h_mm": 0.508,
                    "verdict": verdict,
                    "s11_min_db": -22.0 if verdict == "pass" else -7.5,
                    "s21_min_db": -3.4 if verdict == "pass" else -6.2,
                    "contract_audit": {"physics_verified": True},
                },
            ),
            connector_id="test",
            connector_version="1",
            content_sha256=f"pt_{idx}",
        )

    store.add_asset(
        fid_s2p,
        AssetDraft(
            kind="rule",
            title="Resonance shift rule",
            text="increase arm_len_mm to lower resonance frequency",
            method="test",
            level=Level.PARSED,
            fields={
                "id": "R-SHIFT",
                "category": "resonance",
                "description": "Increase quarter-wave arm length when resonance sits too high",
                "applicable_models": [tpl],
            },
        ),
        connector_id="test",
        connector_version="1",
        content_sha256="rule_1",
    )

    store.add_asset(
        fid_doc,
        AssetDraft(
            kind="section",
            title="Tuning",
            text="arm_len_mm controls resonance frequency at 2.4 GHz on rogers4350b.",
            method="test",
            level=Level.PARSED,
            locator="sec:1.1",
            fields={"heading_path": "Design Guide > Tuning"},
        ),
        connector_id="test",
        connector_version="1",
        content_sha256="sec_1",
    )
    store.add_asset(
        fid_doc,
        AssetDraft(
            kind="section",
            title="Summary",
            text="Increase arm_len_mm to shift resonance down toward 2.4 GHz.",
            method="test",
            level=Level.PARSED,
            locator="sec:1.2",
            fields={"heading_path": "Design Guide > Summary"},
        ),
        connector_id="test",
        connector_version="1",
        content_sha256="sec_2",
    )

    sp_id = store.add_asset(
        fid_s2p,
        AssetDraft(
            kind="s_param",
            title="wpd.s2p",
            text="s-parameter sweep 2.4 GHz",
            method="test",
            level=Level.PARSED,
            fields={"n_ports": 2, "run_id": "run_01", "template_family": tpl, "f_min_hz": 2e9, "f_max_hz": 3e9},
        ),
        connector_id="test",
        connector_version="1",
        content_sha256="sp_1",
    )
    freqs_hz = [2.0e9 + i * 50e6 for i in range(21)]
    s11_c = [complex(10 ** ((-3.0 - 22.0 * math.exp(-((f / 1e9 - 2.40) / 0.12) ** 2)) / 20.0), 0.0) for f in freqs_hz]
    s21_c = [complex(0.7, -0.1 * i / 20.0) for i in range(21)]
    feats = extract_waveform_features(freqs_hz, {"s11": s11_c, "s21": s21_c}, n_ports=2)
    upsert_waveform_features(store, sp_id, feats)

    n1 = add_note(store, "increase arm_len_mm improves matching at 2.4 GHz", [{"asset_id": run_id, "quote": "wilkinson power divider 2.4 GHz"}], scope_template=tpl, scope_band="2.3-2.5")
    approve_note(store, n1["note_id"])
    n2 = add_note(store, "decrease arm_len_mm improves matching at 2.4 GHz", [{"asset_id": run_id, "quote": "wilkinson power divider 2.4 GHz"}], scope_template=tpl, scope_band="2.3-2.5")
    approve_note(store, n2["note_id"])

    store.rebuild_design_facets()
    build_graph(store)
    store.commit()
    store.close()
    return {
        "template": tpl,
        "run_asset_id": run_id,
        "fid_doc": fid_doc,
        "doc_path": doc_path,
        "s2p_path": s2p_path,
        "svg_path": svg_path,
        "sp_id": sp_id,
    }


def _unwrap_tool_result(result: Any) -> dict[str, Any]:
    if isinstance(result, dict):
        return result
    if isinstance(result, tuple) and len(result) == 2 and isinstance(result[1], dict):
        return result[1]
    if hasattr(result, "structured_content") and isinstance(result.structured_content, dict):
        return result.structured_content
    if hasattr(result, "structuredContent") and isinstance(result.structuredContent, dict):
        return result.structuredContent
    blocks = result[0] if isinstance(result, tuple) else result
    for block in blocks:
        text = getattr(block, "text", None)
        if text:
            return json.loads(text)
    raise AssertionError(f"unexpected tool result: {result!r}")


def test_wave23_service_wrappers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_home_dir = tmp_path / "no_user_home"
    monkeypatch.setenv("HOME", str(fake_home_dir))
    monkeypatch.setenv("USERPROFILE", str(fake_home_dir))

    home = tmp_path / "lib"
    meta = _seed_wave23_library(home, tmp_path / "root")
    cfg = LibraryConfig.load(home)
    store = Store.open(home / "dkb.sqlite3")
    try:
        feats = service.list_features_status(cfg)
        assert isinstance(feats, list) and len(feats) >= 10

        exp = service.explain_search_query(store, "wilkinson", mode="word")
        assert "hits" in exp and "total" in exp and "xray" in exp

        tree = service.browse_document_tree(store, file_id=meta["fid_doc"])
        assert tree.get("files")

        drill = service.drill_down_tree(store, file_id=meta["fid_doc"], locator="sec:1.1")
        assert isinstance(drill, dict)

        conflicts = service.detect_note_conflicts_service(store, template=meta["template"])
        assert isinstance(conflicts, dict) and "conflicts" in conflicts

        radar = service.failure_radar_report(store, template=meta["template"])
        assert isinstance(radar, dict) and "archetypes" in radar

        risk = service.check_candidate_risk_service(
            store, template=meta["template"], params={"arm_len_mm": 17.2, "w_mm": 1.1}
        )
        assert isinstance(risk, dict)

        manifold = service.em_manifold_search(
            store, target_features={"f0_ghz": 2.4, "er": 3.66, "s11_min_db": -20.0}
        )
        assert isinstance(manifold, dict) and "analogs" in manifold

        gap = service.knowledge_gap_report(store, template=meta["template"])
        assert isinstance(gap, dict) and "gaps" in gap and "recommended_anchors" in gap

        lin = service.design_lineage_timeline(store, meta["template"])
        assert isinstance(lin, dict) and "milestones" in lin

        wi = service.what_if_preview_service(
            store, meta["template"], base_params={"arm_len_mm": 19.0, "w_mm": 1.5}, deltas={"arm_len_mm": 0.5}
        )
        assert wi.get("derived") is True and wi.get("not_a_solver_result") is True

        dos = service.auto_dossier_export(store, meta["template"], out_dir=tmp_path / "dossier_out")
        assert dos.get("derived") is True and dos.get("written_files")

        bd = service.bench_diagnose_service(
            store, template=meta["template"], symptom="resonance high", vna_image_path=meta["svg_path"], touchstone_path=meta["s2p_path"]
        )
        assert bd.get("derived") is True and bd.get("not_a_solver_result") is True

        dig = service.digitize_plot_and_search(
            store, meta["svg_path"], f_min_ghz=2.0, f_max_ghz=3.0, y_min_db=-30.0, y_max_db=0.0, param="S11"
        )
        assert dig["derived"] is True and len(dig["digitized"]["freqs_ghz"]) >= 2

        vis = service.visual_page_search(store, "wilkinson resonance")
        assert isinstance(vis, dict) and "hits" in vis

        enc = encoder_cached("hashing")
        lc = service.late_chunk_embed(store, enc, dry_run=True)
        assert isinstance(lc, dict)

        sp = service.sparse_embed(store, enc, limit=5)
        assert isinstance(sp, dict)
    finally:
        store.close()

    assert not (fake_home_dir / ".design-kb").exists()


def test_wave23_cli_smoke(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_home_dir = tmp_path / "no_user_home"
    monkeypatch.setenv("HOME", str(fake_home_dir))
    monkeypatch.setenv("USERPROFILE", str(fake_home_dir))
    monkeypatch.setenv("DKB_TEST_SIGN_KEY", "super-secret-hmac-key")

    home = tmp_path / "lib"
    meta = _seed_wave23_library(home, tmp_path / "root")

    # features list / enable / disable
    fl = json.loads(_run_cli(home, "features", "list", "--json").stdout)
    assert isinstance(fl, list) and any(x["feature_id"] == "plot_digitizer" for x in fl)
    fe = json.loads(_run_cli(home, "features", "enable", "plot_digitizer", "--json").stdout)
    assert fe["enabled"] is True
    fd = json.loads(_run_cli(home, "features", "disable", "plot_digitizer", "--json").stdout)
    assert fd["enabled"] is False
    _run_cli(home, "features", "enable", "nonexistent_feature_xyz", expect=2)

    # search --explain
    se = json.loads(_run_cli(home, "search", "wilkinson", "--mode", "word", "--explain", "--json").stdout)
    assert "xray" in se and se["total"] >= 1
    _run_cli(home, "search", "wilkinson", "--mode", "word", "--explain")

    # tree (browse / drill / raptor)
    tr = json.loads(_run_cli(home, "tree", meta["fid_doc"], "--json").stdout)
    assert tr.get("files")
    tr_loc = json.loads(_run_cli(home, "tree", meta["fid_doc"], "--locator", "sec:1.1", "--json").stdout)
    assert isinstance(tr_loc, dict)
    tr_rap = json.loads(_run_cli(home, "tree", meta["fid_doc"], "--raptor", "--json").stdout)
    assert isinstance(tr_rap, dict)

    # note conflicts
    nc = json.loads(_run_cli(home, "note", "conflicts", "--template", meta["template"], "--json").stdout)
    assert "conflicts" in nc

    # radar
    rad = json.loads(_run_cli(home, "radar", "--template", meta["template"], "--json").stdout)
    assert "archetypes" in rad
    _run_cli(home, "radar", "--template", meta["template"])

    # em-manifold
    em = json.loads(_run_cli(home, "em-manifold", "--f0", "2.4", "--er", "3.66", "--s11", "-20", "--json").stdout)
    assert "analogs" in em

    # knowledge-gap
    kg = json.loads(_run_cli(home, "knowledge-gap", "--template", meta["template"], "--json").stdout)
    assert "gaps" in kg and "recommended_anchors" in kg
    _run_cli(home, "knowledge-gap", "--template", meta["template"])

    # lineage + what-if
    lin = json.loads(
        _run_cli(
            home, "lineage", meta["template"],
            "--base", "arm_len_mm=19.0", "--base", "w_mm=1.5",
            "--what-if", "arm_len_mm=0.5", "--json",
        ).stdout
    )
    assert "milestones" in lin and "what_if" in lin
    _run_cli(home, "lineage", meta["template"])

    # dossier
    dos = json.loads(
        _run_cli(home, "dossier", meta["template"], "--out-dir", str(tmp_path / "cli_dossier"), "--json").stdout
    )
    assert dos.get("derived") is True and dos.get("written_files")

    # digitize
    dig = json.loads(
        _run_cli(
            home, "digitize", str(meta["svg_path"]),
            "--f-min", "2.0", "--f-max", "3.0", "--y-min", "-30", "--y-max", "0",
            "--param", "S11", "--search", "--json",
        ).stdout
    )
    assert "digitized" in dig and "search" in dig

    # visual-index search
    vi = json.loads(_run_cli(home, "visual-index", "search", "wilkinson", "--json").stdout)
    assert "hits" in vi

    # bench-diagnose
    bd = json.loads(
        _run_cli(
            home, "bench-diagnose", "--template", meta["template"],
            "--symptom", "resonance high", "--vna-image", str(meta["svg_path"]),
            "--touchstone", str(meta["s2p_path"]), "--json",
        ).stdout
    )
    assert bd.get("derived") is True

    # pack export / verify / import --merge-policy
    pack_file = tmp_path / "signed.dkbpack"
    exp = json.loads(
        _run_cli(
            home, "pack", "export", str(pack_file),
            "--template", meta["template"],
            "--sign-key-env", "DKB_TEST_SIGN_KEY",
            "--publisher", "unit-test",
            "--no-nda-attestation",
            "--json",
        ).stdout
    )
    assert pack_file.is_file() and exp.get("bytes", 0) > 0

    ver = json.loads(
        _run_cli(home, "pack", "verify", str(pack_file), "--sign-key-env", "DKB_TEST_SIGN_KEY", "--json").stdout
    )
    assert ver.get("valid") is True

    imp = json.loads(
        _run_cli(
            home, "pack", "import", str(pack_file),
            "--dry-run", "--merge-policy", "prefer_higher_fidelity", "--json",
        ).stdout
    )
    assert imp.get("dry_run") is True

    _run_cli(home, "pack", "import", str(pack_file), "--merge-policy", "bad_policy", expect=2)

    assert not (fake_home_dir / ".design-kb").exists()


def test_wave23_mcp_surface(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("mcp")
    from design_kb.mcp_server import COMPACT_TOOLS, build_server

    fake_home_dir = tmp_path / "no_user_home"
    monkeypatch.setenv("HOME", str(fake_home_dir))
    monkeypatch.setenv("USERPROFILE", str(fake_home_dir))

    home = tmp_path / "lib"
    meta = _seed_wave23_library(home, tmp_path / "root")

    async def exercise() -> None:
        compact = build_server(home, profile="compact")
        compact_tools = {t.name: t for t in await compact.list_tools()}
        assert len(compact_tools) == 7
        assert set(compact_tools) == COMPACT_TOOLS

        full = build_server(home, profile="full")
        full_tools = {t.name: t for t in await full.list_tools()}
        assert len(full_tools) == 55

        expected_new = {
            "dkb_features",
            "dkb_search_explain",
            "dkb_browse_tree",
            "dkb_note_conflicts",
            "dkb_failure_radar",
            "dkb_em_manifold",
            "dkb_knowledge_gap",
            "dkb_design_lineage",
            "dkb_auto_dossier",
            "dkb_bench_diagnose",
        }
        assert expected_new.issubset(full_tools)
        tool_re = re.compile(r"\bdkb_[a-z_]+\b")
        for name in expected_new:
            assert name in full.instructions
        for name in tool_re.findall(compact.instructions):
            assert name in COMPACT_TOOLS

        f_res = _unwrap_tool_result(await full.call_tool("dkb_features", {}))
        assert f_res["ok"] is True and f_res["total"] >= 10

        sx_res = _unwrap_tool_result(await full.call_tool("dkb_search_explain", {"query": "wilkinson", "mode": "word"}))
        assert sx_res["ok"] is True and "xray" in sx_res

        tr_res = _unwrap_tool_result(await full.call_tool("dkb_browse_tree", {"file_id": meta["fid_doc"]}))
        assert tr_res["ok"] is True

        nc_res = _unwrap_tool_result(await full.call_tool("dkb_note_conflicts", {"template": meta["template"]}))
        assert nc_res["ok"] is True

        fr_res = _unwrap_tool_result(await full.call_tool("dkb_failure_radar", {"template": meta["template"]}))
        assert fr_res["ok"] is True

        em_res = _unwrap_tool_result(
            await full.call_tool("dkb_em_manifold", {"target_features": {"f0_ghz": 2.4, "er": 3.66}})
        )
        assert em_res["ok"] is True

        kg_res = _unwrap_tool_result(await full.call_tool("dkb_knowledge_gap", {"template": meta["template"]}))
        assert kg_res["ok"] is True

        ln_res = _unwrap_tool_result(await full.call_tool("dkb_design_lineage", {"template": meta["template"]}))
        assert ln_res["ok"] is True

        ds_res = _unwrap_tool_result(await full.call_tool("dkb_auto_dossier", {"template": meta["template"]}))
        assert ds_res["ok"] is True and ds_res.get("derived") is True

        bd_res = _unwrap_tool_result(
            await full.call_tool(
                "dkb_bench_diagnose",
                {"template": meta["template"], "symptom": "resonance high", "touchstone_path": "wpd.s2p"},
            )
        )
        assert bd_res["ok"] is True and bd_res.get("derived") is True

        bd_evil = _unwrap_tool_result(
            await full.call_tool("dkb_bench_diagnose", {"touchstone_path": "../outside.s2p"})
        )
        assert bd_evil["ok"] is False

    anyio.run(exercise)
    assert not (fake_home_dir / ".design-kb").exists()
