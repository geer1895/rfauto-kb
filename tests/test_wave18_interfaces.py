from __future__ import annotations

import json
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
from design_kb.daemon import start_daemon
from design_kb.graph import build as build_graph
from design_kb.memory import add_note, approve_note
from design_kb.store import Store

runner = CliRunner()


def _run_cli(home: Path, *args: str, expect: int = 0):
    res = runner.invoke(app, ["--home", str(home), *args], catch_exceptions=False)
    assert res.exit_code == expect, f"cmd={args} exit={res.exit_code}\nstdout={res.stdout}\nstderr={res.stderr}"
    return res


def _seed_library(home: Path, root_dir: Path) -> dict[str, Any]:
    root_dir.mkdir(parents=True, exist_ok=True)
    doc_file = root_dir / "wpd_report.md"
    doc_file.write_text("# Wilkinson Report\n\nOverview of 2.4 GHz design.\n", encoding="utf-8")
    ant_file = root_dir / "patch.ffd"
    ant_file.write_text("# synthetic antenna pattern\n", encoding="utf-8")

    cfg = LibraryConfig.load(home)
    cfg.roots.append(RootConfig(name="lab", path=root_dir))
    cfg.save()

    store = Store.open(home / "dkb.sqlite3")
    store.upsert_root("lab", "lab", str(root_dir), False, {})
    fid_doc = store.upsert_file(
        FileRecord(
            path=doc_file,
            rel_path="wpd_report.md",
            name="wpd_report.md",
            ext="md",
            size=doc_file.stat().st_size,
            mtime_ns=doc_file.stat().st_mtime_ns,
            content_sha256="sha_doc_18",
            root_id="lab",
            root_path=root_dir,
        )
    )
    fid_ant = store.upsert_file(
        FileRecord(
            path=ant_file,
            rel_path="patch.ffd",
            name="patch.ffd",
            ext="ffd",
            size=ant_file.stat().st_size,
            mtime_ns=ant_file.stat().st_mtime_ns,
            content_sha256="sha_ant_18",
            root_id="lab",
            root_path=root_dir,
        )
    )

    def _put(fid: str, draft: AssetDraft, sha: str) -> str:
        return store.add_asset(fid, draft, connector_id="test", connector_version="1", content_sha256=sha)

    tpl = "wilkinson_power_divider"

    # Document + short section for context backfill
    _put(
        fid_doc,
        AssetDraft(
            kind="document",
            title="Wilkinson 2.4GHz Study",
            locator="root",
            text="Broadband Wilkinson divider on Rogers RO4350B laminate.",
            method="test",
            level=Level.PARSED,
        ),
        "doc_root",
    )
    short_sec = _put(
        fid_doc,
        AssetDraft(
            kind="section",
            title="Summary Table",
            locator="s3",
            text="arm_len_mm = 19.2, s11 = -22 dB",
            method="test",
            level=Level.PARSED,
        ),
        "sec_short",
    )

    # Runs across two substrates and two fidelity tiers (hfss & openems) + one fake
    run_hfss = _put(
        fid_doc,
        AssetDraft(
            kind="design_run",
            title="WPD HFSS RO4350B",
            locator="run_1",
            text="wilkinson hfss ro4350b 2.4GHz",
            method="test",
            level=Level.PARSED,
            fields={
                "run_id": "run_hfss_ro4350b",
                "template_family": tpl,
                "band_ghz": [2.3, 2.5],
                "substrate": "ro4350b",
                "solver": "hfss",
                "channel": "hfss",
                "fidelity_tier": "hfss",
                "params": {"arm_len_mm": 18.5, "width_mm": 1.2},
                "cost": 0.45,
                "verdict": "PASS",
                "s11_max_db": -18.5,
                "s21_min_db": -3.3,
                "contract_audit": {"physics_verified": True},
            },
        ),
        "run_hfss_ro4350b",
    )
    _put(
        fid_doc,
        AssetDraft(
            kind="design_run",
            title="WPD HFSS RO4350B 2",
            locator="run_2",
            text="wilkinson hfss ro4350b run 2",
            method="test",
            level=Level.PARSED,
            fields={
                "run_id": "run_hfss_ro4350b_2",
                "template_family": tpl,
                "band_ghz": [2.3, 2.5],
                "substrate": "ro4350b",
                "solver": "hfss",
                "channel": "hfss",
                "fidelity_tier": "hfss",
                "params": {"arm_len_mm": 19.0, "width_mm": 1.15},
                "cost": 0.35,
                "verdict": "PASS",
                "s11_max_db": -20.0,
                "s21_min_db": -3.2,
                "contract_audit": {"physics_verified": True},
            },
        ),
        "run_hfss_ro4350b_2",
    )
    _put(
        fid_doc,
        AssetDraft(
            kind="design_run",
            title="WPD openEMS FR4",
            locator="run_3",
            text="wilkinson openems fr4 2.4GHz",
            method="test",
            level=Level.PARSED,
            fields={
                "run_id": "run_openems_fr4",
                "template_family": tpl,
                "band_ghz": [2.3, 2.5],
                "substrate": "fr4",
                "solver": "openems",
                "channel": "openems",
                "fidelity_tier": "openems",
                "params": {"arm_len_mm": 17.2, "width_mm": 2.9},
                "cost": 0.85,
                "verdict": "FAIL",
                "failure_cluster": "high_s11",
                "s11_max_db": -11.0,
                "s21_min_db": -3.9,
                "contract_audit": {"physics_verified": True},
            },
        ),
        "run_openems_fr4",
    )
    _put(
        fid_doc,
        AssetDraft(
            kind="design_run",
            title="WPD openEMS FR4 2",
            locator="run_4",
            text="wilkinson openems fr4 run 2",
            method="test",
            level=Level.PARSED,
            fields={
                "run_id": "run_openems_fr4_2",
                "template_family": tpl,
                "band_ghz": [2.3, 2.5],
                "substrate": "fr4",
                "solver": "openems",
                "channel": "openems",
                "fidelity_tier": "openems",
                "params": {"arm_len_mm": 17.5, "width_mm": 3.0},
                "cost": 0.90,
                "verdict": "FAIL",
                "failure_cluster": "high_s11",
                "s11_max_db": -10.5,
                "s21_min_db": -4.0,
                "contract_audit": {"physics_verified": True},
            },
        ),
        "run_openems_fr4_2",
    )
    _put(
        fid_doc,
        AssetDraft(
            kind="design_run",
            title="WPD fake stand-in",
            locator="run_fake",
            text="wilkinson fake run",
            method="test",
            level=Level.PARSED,
            fields={
                "run_id": "run_fake",
                "template_family": tpl,
                "band_ghz": [2.3, 2.5],
                "substrate": "ro4350b",
                "solver": "fake",
                "channel": "fake",
                "fidelity_tier": "fake",
                "params": {"arm_len_mm": 21.0, "width_mm": 1.0},
                "cost": 0.05,
                "verdict": "PASS",
                "s11_max_db": -25.0,
            },
        ),
        "run_fake",
    )

    # Rule & approved note for pack round-trip
    rule_id = _put(
        fid_doc,
        AssetDraft(
            kind="rule",
            title="Quarter-wave arm tuning rule",
            locator="rules.R101",
            text="Widen quarter-wave arm on thicker substrate to keep impedance near 70.7 ohm.",
            method="test",
            level=Level.PARSED,
            fields={
                "id": "R101",
                "category": "impedance",
                "template_family": tpl,
                "applicable_models": [tpl],
            },
        ),
        "rule_r101",
    )
    note = add_note(
        store,
        "RO4350B Wilkinson runs showed lower S11 than FR-4.",
        [{"asset_id": run_hfss, "quote": "wilkinson hfss ro4350b"}],
        scope_template=tpl,
        scope_band="2.3-2.5",
    )
    approve_note(store, note["note_id"])

    # Antenna pattern asset with full cuts and RF metrics
    ant_id = _put(
        fid_ant,
        AssetDraft(
            kind="antenna_pattern",
            title="patch.ffd",
            locator="root",
            text="patch.ffd HFSS_FFD 2.45 GHz peak gain 7.2 dBi HPBW-E 68 deg HPBW-H 74 deg",
            method="deterministic",
            level=Level.PARSED,
            tags=["antenna", "antenna_pattern", "ffd"],
            fields={
                "format": "hfss_ffd",
                "frequency_hz": 2.45e9,
                "n_points": 36,
                "peak_gain_dbi": 7.2,
                "hpbw_e_deg": 68.0,
                "hpbw_h_deg": 74.0,
                "front_to_back_db": 18.5,
                "sll_db": -14.2,
                "xpd_db": 22.1,
                "e_plane_cut": [{"theta_deg": -90, "gain_dbi": -5.0}, {"theta_deg": 0, "gain_dbi": 7.2}],
                "h_plane_cut": [{"theta_deg": -90, "gain_dbi": -4.0}, {"theta_deg": 0, "gain_dbi": 7.2}],
                "derived": True,
                "not_a_solver_result": True,
            },
        ),
        "ant_patch_1",
    )

    store.rebuild_design_facets()
    build_graph(store)
    store.commit()
    store.close()
    return {
        "template": tpl,
        "run_hfss": run_hfss,
        "rule_id": rule_id,
        "note_id": note["note_id"],
        "short_sec": short_sec,
        "ant_id": ant_id,
    }


def test_service_wave18_wrappers_end_to_end(tmp_path: Path) -> None:
    home = tmp_path / "lib"
    meta = _seed_library(home, tmp_path / "root")
    store = Store.open(home / "dkb.sqlite3")
    try:
        # 1 & 2: dimensionless rebuild + search
        dim_re = service.rebuild_dimensionless(store)
        assert dim_re["scanned"] >= 4 and dim_re["updated"] >= 4
        dim = service.dimensionless_analogs(
            store,
            template=meta["template"],
            target_f0_ghz=5.8,
            target_er=3.55,
            target_h_mm=0.508,
            top_k=5,
        )
        assert dim["schema"] == "dkb.dimensionless.v1"
        assert dim["derived"] is True and dim["not_a_solver_result"] is True
        assert dim["returned_count"] >= 1
        assert "arm_len_mm" in dim["projected_starting_ranges"]

        # 3: fidelity bias profile
        fb = service.fidelity_bias_profile(store, meta["template"])
        assert fb["schema"] == "dkb.fidelity_bias.v1"
        assert fb["derived"] is True and fb["excluded_fake"] == 1
        assert "hfss" in fb["tier_summaries"] and "openems" in fb["tier_summaries"]
        assert fb["pairs"]

        # 4 & 5: hypergraph rebuild + counterfactual impact
        hg_re = service.rebuild_hypergraph(store)
        assert hg_re["facets_scanned"] >= 4 and hg_re["hyperedges"] >= 2
        imp = service.hypergraph_impact(
            store,
            meta["template"],
            from_substrate="ro4350b",
            to_substrate="fr4",
        )
        assert imp["schema"] == "dkb.hypergraph.v1"
        assert imp["cohort_a"]["count"] == 2 and imp["cohort_b"]["count"] == 2
        assert imp["failure_cluster_deltas"]

        # 6, 7 & 8: pack export / inspect / import round-trip
        pack_path = tmp_path / "out" / "rf_knowledge.dkbpack"
        exported = service.export_knowledge_pack(store, pack_path, templates=[meta["template"]])
        assert pack_path.is_file() and exported["schema"] == "dkb.pack.v1"
        assert exported["counts"]["rules"] >= 1 and exported["counts"]["notes"] >= 1

        inspected = service.inspect_knowledge_pack(pack_path)
        assert inspected["valid"] is True and inspected["errors"] == []

        target_home = tmp_path / "target_lib"
        target_store = Store.open(target_home / "dkb.sqlite3")
        try:
            dry = service.import_knowledge_pack(target_store, pack_path, dry_run=True)
            assert dry["dry_run"] is True and dry["rules_imported"] >= 1 and dry["notes_imported"] >= 1
            live = service.import_knowledge_pack(target_store, pack_path, dry_run=False)
            assert live["rules_imported"] == dry["rules_imported"] and live["notes_imported"] == dry["notes_imported"]
            again = service.import_knowledge_pack(target_store, pack_path, dry_run=False)
            assert again["rules_imported"] == 0 and again["notes_imported"] == 0
        finally:
            target_store.close()

        # 9: context backfill
        ctx_re = service.backfill_context(store, max_text_chars=450)
        assert ctx_re["scanned"] >= 1 and ctx_re["updated"] >= 1
        sec = store.get_asset(meta["short_sec"])
        assert sec is not None and sec["fields"].get("context_preamble")

        # 10: antenna patterns (list, single full, missing)
        ant_list = service.antenna_patterns(store, limit=10)
        assert ant_list["total"] == 1 and len(ant_list["patterns"]) == 1
        p_sum = ant_list["patterns"][0]
        assert p_sum["asset_id"] == meta["ant_id"] and p_sum["peak_gain_dbi"] == 7.2
        assert "e_plane_cut" not in p_sum

        ant_one = service.antenna_patterns(store, asset_id=meta["ant_id"])
        assert ant_one["found"] is True and ant_one["total"] == 1
        full_fields = ant_one["fields"]
        for key in (
            "e_plane_cut",
            "h_plane_cut",
            "peak_gain_dbi",
            "hpbw_e_deg",
            "hpbw_h_deg",
            "front_to_back_db",
            "sll_db",
            "xpd_db",
        ):
            assert key in full_fields

        ant_miss = service.antenna_patterns(store, asset_id="no_such_antenna")
        assert ant_miss["found"] is False and ant_miss["total"] == 0
    finally:
        store.close()


def test_cli_wave18_commands(tmp_path: Path) -> None:
    home = tmp_path / "lib"
    meta = _seed_library(home, tmp_path / "root")

    # rebuild-context
    rc = json.loads(_run_cli(home, "rebuild-context", "--max-chars", "450").stdout)
    assert rc["updated"] >= 1

    # rebuild-hypergraph
    rh = json.loads(_run_cli(home, "rebuild-hypergraph").stdout)
    assert rh["hyperedges"] >= 2

    # rebuild-index (flat works with zero vectors and no optional deps)
    ri = json.loads(_run_cli(home, "rebuild-index", "--backend", "flat", "--encoder", "hashing").stdout)
    assert ri["backend"] == "flat" and ri["encoder"] == "hashing"

    # dimensionless (JSON & human)
    dim = json.loads(
        _run_cli(
            home,
            "dimensionless",
            meta["template"],
            "--f0",
            "5.8",
            "--er",
            "3.55",
            "--h-mm",
            "0.508",
            "--top-k",
            "5",
        ).stdout
    )
    assert dim["derived"] is True and dim["returned_count"] >= 1
    _run_cli(home, "dimensionless", meta["template"], "--f0", "5.8", "--er", "3.55", "--no-json")

    # fidelity-bias (JSON & human)
    fb = json.loads(_run_cli(home, "fidelity-bias", meta["template"]).stdout)
    assert fb["schema"] == "dkb.fidelity_bias.v1" and fb["pairs"]
    _run_cli(home, "fidelity-bias", meta["template"], "--no-json")

    # hypergraph impact (JSON & human)
    imp = json.loads(
        _run_cli(
            home,
            "hypergraph",
            "impact",
            meta["template"],
            "--from-substrate",
            "ro4350b",
            "--to-substrate",
            "fr4",
        ).stdout
    )
    assert imp["cohort_a"]["count"] == 2 and imp["cohort_b"]["count"] == 2
    _run_cli(
        home,
        "hypergraph",
        "impact",
        meta["template"],
        "--from-substrate",
        "ro4350b",
        "--to-substrate",
        "fr4",
        "--no-json",
    )

    # pack export / inspect / import
    pack_path = tmp_path / "cli_pack.dkbpack"
    exp = json.loads(_run_cli(home, "pack", "export", str(pack_path), "--template", meta["template"]).stdout)
    assert exp["counts"]["rules"] >= 1
    insp = json.loads(_run_cli(home, "pack", "inspect", str(pack_path)).stdout)
    assert insp["valid"] is True

    import_home = tmp_path / "import_lib"
    dry = json.loads(_run_cli(import_home, "pack", "import", str(pack_path), "--dry-run").stdout)
    assert dry["dry_run"] is True and dry["rules_imported"] >= 1
    live = json.loads(_run_cli(import_home, "pack", "import", str(pack_path)).stdout)
    assert live["rules_imported"] >= 1

    # antenna (list, single, missing)
    ant_list = json.loads(_run_cli(home, "antenna", "--limit", "10").stdout)
    assert ant_list["total"] == 1
    ant_one = json.loads(_run_cli(home, "antenna", meta["ant_id"]).stdout)
    assert ant_one["found"] is True and "e_plane_cut" in ant_one["fields"]
    _run_cli(home, "antenna", meta["ant_id"], "--no-json")
    _run_cli(home, "antenna", "missing_ant", expect=1)

    # daemon status & stop when not running
    st = json.loads(_run_cli(home, "daemon", "status", "--json").stdout)
    assert st["running"] is False
    stp = json.loads(_run_cli(home, "daemon", "stop", "--json").stdout)
    assert stp["stopped"] is False

    # search --daemon falls back cleanly when daemon is unreachable
    fb_search = json.loads(_run_cli(home, "search", "wilkinson", "--daemon", "--json").stdout)
    assert fb_search["total"] >= 1

    # search --daemon routes through a live daemon when running
    handle = start_daemon(home, port=0, preload_models=False)
    try:
        live_st = json.loads(_run_cli(home, "daemon", "status", "--json").stdout)
        assert live_st["running"] is True and live_st["port"] == handle.port
        d_search = json.loads(_run_cli(home, "search", "wilkinson", "--daemon", "--json").stdout)
        assert d_search["total"] == fb_search["total"]
        assert handle.state.queries_served >= 1
    finally:
        handle.stop()


def test_mcp_wave18_profiles_and_new_tools(tmp_path: Path) -> None:
    pytest.importorskip("mcp")
    from design_kb.mcp_content import TOOL_META, validate_result
    from design_kb.mcp_server import COMPACT_TOOLS, build_server

    home = tmp_path / "lib"
    meta = _seed_library(home, tmp_path / "root")
    store = Store.open(home / "dkb.sqlite3")
    service.rebuild_hypergraph(store)
    store.close()

    async def exercise() -> None:
        compact = build_server(home, profile="compact")
        compact_tools = {t.name: t for t in await compact.list_tools()}
        assert len(compact_tools) == 7
        assert set(compact_tools) == COMPACT_TOOLS
        tool_re = re.compile(r"\bdkb_[a-z_]+\b")
        for name in tool_re.findall(compact.instructions):
            assert name in COMPACT_TOOLS, f"compact instructions leaked {name}"

        full = build_server(home, profile="full")
        full_tools = {t.name: t for t in await full.list_tools()}
        assert len(full_tools) == 56
        assert set(full_tools) == set(TOOL_META)
        new_tools = {
            "dkb_dimensionless_analogs",
            "dkb_fidelity_bias",
            "dkb_hypergraph_impact",
            "dkb_antenna_patterns",
        }
        assert new_tools.issubset(full_tools)
        for name in new_tools:
            assert name in full.instructions

        dim = _unwrap_tool_result(
            await full.call_tool(
                "dkb_dimensionless_analogs",
                {"template": meta["template"], "target_f0_ghz": 5.8, "target_er": 3.55, "target_h_mm": 0.508},
            )
        )
        assert dim["ok"] is True and dim["returned_count"] >= 1
        assert validate_result("dkb_dimensionless_analogs", dim) == []

        fb = _unwrap_tool_result(await full.call_tool("dkb_fidelity_bias", {"template": meta["template"]}))
        assert fb["ok"] is True and fb["pairs"]
        assert validate_result("dkb_fidelity_bias", fb) == []

        imp = _unwrap_tool_result(
            await full.call_tool(
                "dkb_hypergraph_impact",
                {"template": meta["template"], "from_substrate": "ro4350b", "to_substrate": "fr4"},
            )
        )
        assert imp["ok"] is True and imp["cohort_a"]["count"] == 2
        assert validate_result("dkb_hypergraph_impact", imp) == []

        ant_list = _unwrap_tool_result(await full.call_tool("dkb_antenna_patterns", {"limit": 10}))
        assert ant_list["ok"] is True and ant_list["total"] == 1
        assert validate_result("dkb_antenna_patterns", ant_list) == []

        ant_one = _unwrap_tool_result(await full.call_tool("dkb_antenna_patterns", {"asset_id": meta["ant_id"]}))
        assert ant_one["ok"] is True and ant_one["found"] is True and "e_plane_cut" in ant_one["fields"]
        assert validate_result("dkb_antenna_patterns", ant_one) == []

    anyio.run(exercise)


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
