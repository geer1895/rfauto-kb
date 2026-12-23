"""The MCP surface: resources, prompts, and the tool contract metadata."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from conftest import make_ingestor
from design_kb.config import LibraryConfig, RootConfig
from design_kb.contracts import AssetDraft
from design_kb.store import Store

pytest.importorskip("mcp")

TOOLS = {
    "dkb_status", "dkb_coverage", "dkb_search", "dkb_get", "dkb_stats",
    "dkb_prior_pack", "dkb_prior_spec", "dkb_compare", "dkb_find_design", "dkb_context",
    "dkb_graph", "dkb_graph_neighbors", "dkb_scan", "dkb_diagnose", "dkb_verify_citations",
    "dkb_pareto_front", "dkb_transfer_prior", "dkb_record_note",
    "dkb_read_file", "dkb_case", "dkb_accelerate", "dkb_nearest_eval", "dkb_wave_search",
    "dkb_jacobian", "dkb_waveform_features", "dkb_consolidate_summary", "dkb_compare_curves",
    "dkb_dimensionless_analogs", "dkb_fidelity_bias", "dkb_hypergraph_impact", "dkb_antenna_patterns",
    "dkb_features", "dkb_search_explain", "dkb_browse_tree", "dkb_note_conflicts",
    "dkb_failure_radar", "dkb_em_manifold", "dkb_knowledge_gap", "dkb_design_lineage",
    "dkb_auto_dossier", "dkb_bench_diagnose", "dkb_robustness", "dkb_sparam_hygiene",
    "dkb_compat",
    "dkb_manifest", "dkb_discover_tools", "dkb_design_brief", "dkb_convergence", "dkb_compare_parts",
    "dkb_solver_hints", "dkb_export_targets", "dkb_diagnose_symptom",
    "dkb_hygiene_audit", "dkb_inspect_rfpack", "dkb_export_trajectories", "dkb_wave_fingerprint",
}
SCHEMAD_TOOLS = {
    "dkb_search", "dkb_get", "dkb_context", "dkb_prior_pack",
    "dkb_read_file", "dkb_case", "dkb_accelerate", "dkb_nearest_eval", "dkb_wave_search",
    "dkb_jacobian", "dkb_waveform_features", "dkb_consolidate_summary", "dkb_compare_curves",
    "dkb_dimensionless_analogs", "dkb_fidelity_bias", "dkb_hypergraph_impact", "dkb_antenna_patterns",
    "dkb_robustness", "dkb_sparam_hygiene", "dkb_compat",
    "dkb_manifest", "dkb_discover_tools", "dkb_design_brief", "dkb_convergence", "dkb_compare_parts",
    "dkb_solver_hints", "dkb_export_targets", "dkb_diagnose_symptom",
    "dkb_hygiene_audit", "dkb_inspect_rfpack", "dkb_export_trajectories", "dkb_wave_fingerprint",
}


def _asset_id(store: Store, locator: str) -> str:
    return store.conn.execute(
        "SELECT asset_id FROM assets WHERE locator = ? ORDER BY rowid LIMIT 1", (locator,)
    ).fetchone()[0]


@pytest.fixture
def library(tmp_path: Path, home: Path, data: Path) -> Path:
    """Runs through build_run, plus a template card, two rules, a sensitivity ranking and a note."""
    from design_kb.memory import add_note
    from test_rfauto_run import build_run

    build_run(data, "20261120_030000_aaaa0001", "hfss_full")
    build_run(data, "20261120_031000_aaaa0002", "fake_minimal")
    store, ingestor = make_ingestor(home)
    ingestor.scan(RootConfig(name="lake", path=data))
    root_id = store.conn.execute("SELECT id FROM roots WHERE name = 'lake'").fetchone()[0]
    # The knowledge ledger as a recorded file, so its assets name where they came from.
    store.conn.execute(
        "INSERT INTO files (file_id, root_id, rel_path, name, ext, size, mtime_ns, status, scanned_at) "
        "VALUES ('knowledge', ?, 'rf-knowledge/rules.yaml', 'rules.yaml', 'yaml', 1, 1, 'ok', 'now')",
        (root_id,),
    )
    ids = store.replace_assets(
        "knowledge",
        [
            AssetDraft(
                kind="template", title="template wilkinson_power_divider", locator="root",
                text="wilkinson_power_divider quarter-wave stubs, 2.4 GHz",
                fields={"template": "wilkinson_power_divider", "f0_ghz": 2.4, "n_ports": 3,
                        "params": ["f0_ghz", "z0_ohm", "arm_len_mm"]},
            ),
            AssetDraft(
                kind="rule", title="rule R002 · S11 resonance high", locator="rules.R002",
                text="R002 resonance S11 resonance frequency is high: widen the arm.",
                fields={"id": "R002", "category": "resonance",
                        "description": "S11 resonance frequency is high",
                        "hint": "widen the quarter-wave arm",
                        "applicable_models": ["wilkinson_power_divider"]},
            ),
            AssetDraft(
                kind="rule", title="rule R010 · feed too narrow", locator="rules.R010",
                text="R010 feed line width: a feed that is too narrow raises the input impedance.",
                fields={"id": "R010", "category": "impedance",
                        "description": "feed line too narrow", "applicable_models": ["all"]},
            ),
            AssetDraft(
                kind="sensitivity_ranking", title="sensitivity · wilkinson_power_divider",
                locator="templates.wilkinson_power_divider",
                text="arm_len_mm dominates the resonance",
                fields={"template": "wilkinson_power_divider", "method": "sobol",
                        "target_quantity": "s11_db_max_in_band",
                        "ranking": [{"param": "arm_len_mm", "share": 0.61},
                                    {"param": "z0_ohm", "share": 0.22}]},
            ),
        ],
        content_sha256="knowledge", connector_id="knowledge", connector_version="1",
    )
    add_note(
        store, "The arm length dominates the resonance of the Wilkinson divider.",
        [{"asset_id": ids[3], "quote": "arm_len_mm"}],
        scope_template="wilkinson_power_divider", scope_band="2.3-2.5",
    )
    store.close()
    config = LibraryConfig.load(home)
    config.roots.append(RootConfig(name="lake", path=data))
    config.save()
    return home


@pytest.fixture
def seeded_store(library: Path) -> Store:
    # threaded=True: the SDK runs sync resource handlers on a worker thread.
    return Store.open(library / "dkb.sqlite3", threaded=True)


def _scratch_server(store: Store):
    from design_kb.mcp_content import register
    from design_kb.mcp_server import _load_mcp

    server = _load_mcp()(name="design-kb-content-test", version="0")
    register(server, store)
    return server


def _text(contents) -> str:
    return contents[0].content


async def test_the_four_resources_exist_and_answer_with_sources(library, seeded_store) -> None:
    template_id = _asset_id(seeded_store, "root")
    sensitivity_id = _asset_id(seeded_store, "templates.wilkinson_power_divider")
    run_asset = seeded_store.conn.execute(
        "SELECT asset_id FROM assets WHERE kind = 'design_run' LIMIT 1"
    ).fetchone()[0]

    server = _scratch_server(seeded_store)
    templates = {str(item.uri_template) for item in await server.list_resource_templates()}
    assert templates == {
        "dkb://asset/{asset_id}", "dkb://template/{name}/summary",
        "dkb://prior/{template}", "dkb://rules/{topic}",
    }
    assert [str(item.uri) for item in await server.list_resources()] == []  # all four are templates

    asset = json.loads(_text(await server.read_resource(f"dkb://asset/{run_asset}")))
    assert asset["asset_id"] == run_asset and asset["fields"]["fidelity_tier"] == "hfss"
    assert any("meta.json" in item["rel_path"] for item in asset["files"])

    card = _text(await server.read_resource("dkb://template/wilkinson_power_divider/summary"))
    assert f"## Capability card ({template_id})" in card
    assert "arm_len_mm" in card  # the recorded sensitivity, by parameter
    assert sensitivity_id in card
    assert "recorded search bounds" in card  # the bounds the hfss run wrote down
    assert "R002" in card  # the rule that applies to the family
    assert "The arm length dominates the resonance" in card  # the approved note
    assert "lake:rf-knowledge/rules.yaml" in card  # the file the knowledge assets came from
    assert "meta.json" in card  # the file the prior points came from

    prior = json.loads(_text(await server.read_resource("dkb://prior/wilkinson_power_divider")))
    assert prior["request"]["template_family"] == "wilkinson_power_divider"
    assert prior["points"] and prior["points"][0]["fidelity_tier"] == "hfss"
    assert prior["recorded_bounds"] == {"arm_len_mm": {"low": 18.0, "high": 23.0}}

    rules = _text(await server.read_resource("dkb://rules/resonance"))
    assert "R002" in rules and "lake:rf-knowledge/rules.yaml" in rules
    assert "R010" not in rules  # a different category, not matched by this topic

    seeded_store.close()


async def test_a_missing_id_or_topic_answers_with_a_message_never_a_crash(library, seeded_store) -> None:
    server = _scratch_server(seeded_store)
    asset = json.loads(_text(await server.read_resource("dkb://asset/nope")))
    assert "no such asset" in asset["error"]
    card = _text(await server.read_resource("dkb://template/unknown_family/summary"))
    assert "No template family matching" in card and "wilkinson_power_divider" in card
    prior = json.loads(_text(await server.read_resource("dkb://prior/unknown_family")))
    assert "no template family" in prior["error"]
    rules = _text(await server.read_resource("dkb://rules/nothing-matches-this"))
    assert "No recorded rule matches" in rules and "resonance" in rules  # the categories on record
    seeded_store.close()


async def test_the_prompts_render_with_their_arguments(library, seeded_store) -> None:
    server = _scratch_server(seeded_store)
    prompts = {item.name: item for item in await server.list_prompts()}
    assert set(prompts) == {"rf-design-kickoff", "rf-debug-s-param", "rf-post-run-review"}
    assert {arg.name for arg in prompts["rf-design-kickoff"].arguments} == {"template", "band", "substrate"}
    assert {arg.name for arg in prompts["rf-debug-s-param"].arguments} == {"symptom", "template"}
    assert {arg.name for arg in prompts["rf-post-run-review"].arguments} == {"asset_id"}

    kickoff = await server.get_prompt("rf-design-kickoff", {
        "template": "wilkinson_power_divider", "band": "2.3-2.5 GHz", "substrate": "rogers4350b",
    })
    text = kickoff.messages[0].content.text
    assert "wilkinson_power_divider" in text and "2.3-2.5 GHz" in text
    assert "dkb://template/wilkinson_power_divider/summary" in text
    assert "dkb_verify_citations" in text and "dkb_prior_pack" in text
    assert "dkb_record_note" in text
    assert "2 run(s)" in text  # a live fact from this library

    debug = await server.get_prompt("rf-debug-s-param", {
        "symptom": "S11 resonance is high", "template": "wilkinson_power_divider",
    })
    assert "dkb_diagnose" in debug.messages[0].content.text
    assert "wilkinson_power_divider" in debug.messages[0].content.text

    review = await server.get_prompt("rf-post-run-review", {"asset_id": "20261120_030000_aaaa0001"})
    assert "20261120_030000_aaaa0001" in review.messages[0].content.text
    assert "dkb_record_note" in review.messages[0].content.text
    seeded_store.close()


async def test_tool_meta_covers_exactly_the_tools_of_the_server(library: Path) -> None:
    from design_kb.mcp_content import TOOL_META, apply_tool_meta
    from design_kb.mcp_server import build_server

    assert set(TOOL_META) == TOOLS
    server = build_server(library, profile="full")  # the server applies the metadata itself, before any tools/list
    registered = {tool.name: tool for tool in server._tool_manager.list_tools()}
    assert set(registered) == TOOLS
    assert set(apply_tool_meta(server)) == TOOLS  # and applying it again changes nothing
    listed = {tool.name: tool for tool in await server.list_tools()}
    scan = listed["dkb_scan"]
    assert scan.annotations.read_only_hint is False and scan.annotations.destructive_hint is False
    assert scan.annotations.idempotent_hint is True  # safe to repeat; writes only into the library
    read_file = listed["dkb_read_file"]
    assert read_file.annotations.read_only_hint is False and read_file.annotations.destructive_hint is False
    assert read_file.annotations.idempotent_hint is True  # safe to repeat on demand
    note = listed["dkb_record_note"]
    assert note.annotations.read_only_hint is False and note.annotations.destructive_hint is False
    assert note.annotations.idempotent_hint is False  # recorded twice is two notes
    for name in TOOLS - {"dkb_scan", "dkb_record_note", "dkb_read_file", "dkb_hygiene_audit", "dkb_export_trajectories"}:
        assert listed[name].annotations.read_only_hint is True, name
        assert listed[name].annotations.destructive_hint is False, name
    for name in SCHEMAD_TOOLS:
        assert listed[name].output_schema, name
        assert listed[name].output_schema.get("title") == f"{name} result", name
        assert listed[name].output_schema.get("required"), name
    for name in TOOLS - SCHEMAD_TOOLS:
        # The SDK derives a bare object schema from the dict return type; ours is the strict one.
        assert "required" not in (listed[name].output_schema or {}), name

    compact = build_server(library, profile="compact")
    assert len(apply_tool_meta(compact)) == 7


async def test_every_output_schema_validates_a_real_result_and_rejects_a_broken_one(
    library: Path, seeded_store,
) -> None:
    from design_kb.mcp_content import apply_tool_meta, validate_result
    from design_kb.mcp_server import build_server

    run_asset = seeded_store.conn.execute(
        "SELECT asset_id FROM assets WHERE kind = 'design_run' LIMIT 1"
    ).fetchone()[0]
    arguments = {
        "dkb_search": {"query": "wilkinson", "kinds": ["design_run"], "limit": 3},
        "dkb_get": {"asset_id": run_asset},
        "dkb_context": {"query": "wilkinson @2.4GHz HFSS", "budget_chars": 2000},
        "dkb_prior_pack": {"template_family": "wilkinson_power_divider"},
        "dkb_read_file": {"root": "unknown_root", "rel_path": "a.md"},
        "dkb_case": {"template": "wilkinson_power_divider"},
        "dkb_accelerate": {"template": "wilkinson_power_divider"},
        "dkb_nearest_eval": {"template": "wilkinson_power_divider", "params": {"arm_len_mm": 21.0}},
        "dkb_wave_search": {"f_min_ghz": 2.0, "f_max_ghz": 3.0},
        "dkb_jacobian": {"template": "wilkinson_power_divider"},
        "dkb_waveform_features": {"asset_id": run_asset},
        "dkb_consolidate_summary": {"template": "wilkinson_power_divider"},
        "dkb_compare_curves": {"path_a": "missing_a.s2p", "path_b": "missing_b.s2p"},
        "dkb_dimensionless_analogs": {
            "template": "wilkinson_power_divider",
            "target_f0_ghz": 5.8,
            "target_er": 3.55,
            "target_h_mm": 0.508,
        },
        "dkb_fidelity_bias": {"template": "wilkinson_power_divider"},
        "dkb_hypergraph_impact": {"template": "wilkinson_power_divider"},
        "dkb_antenna_patterns": {"limit": 10},
        "dkb_robustness": {"template": "wilkinson_power_divider"},
        "dkb_sparam_hygiene": {"asset_id": run_asset},
        "dkb_compat": {"folder": str(library)},
        "dkb_manifest": {"include_tools": True},
        "dkb_discover_tools": {"query": "convergence", "max_results": 5},
        "dkb_design_brief": {"template": "wilkinson_power_divider"},
        "dkb_convergence": {"solver": "auto", "limit": 50},
        "dkb_compare_parts": {"names": ["RO4350B", "FR4"]},
        "dkb_solver_hints": {"template": "wilkinson_power_divider"},
        "dkb_export_targets": {"template": "wilkinson_power_divider"},
        "dkb_diagnose_symptom": {"symptom": "passivity"},
        "dkb_hygiene_audit": {"check_physics": False, "quarantine": False},
        "dkb_inspect_rfpack": {"zip_path": str(library / "missing.rfpack.zip")},
        "dkb_export_trajectories": {"out_path": str(library / "trajectories_schema_test.jsonl"), "format": "sft"},
        "dkb_wave_fingerprint": {"target": "missing_asset_id"},
    }
    assert set(arguments) == SCHEMAD_TOOLS

    server = build_server(library, profile="full")
    apply_tool_meta(server)
    for name, call in arguments.items():
        result = await server.call_tool(name, call)
        assert not result.is_error, result
        structured = result.structured_content
        assert structured is not None, name
        assert validate_result(name, structured) == [], (name, structured)

        broken = dict(structured)
        if name == "dkb_search":
            broken["total"] = "not a number"
        elif name == "dkb_get":
            del broken["asset_id"]
        elif name == "dkb_context":
            del broken["facets"]
        elif name == "dkb_prior_pack":
            del broken["points"]
        else:
            del broken["ok"]
        problems = validate_result(name, broken)
        assert problems, name

        # The error answers of the same tool satisfy the schema too.
        if name == "dkb_search":
            failed = await server.call_tool(name, {"where": ["nonsense"]})
            assert "cannot parse" in failed.structured_content["error"]
            assert validate_result(name, failed.structured_content) == []
    seeded_store.close()


async def test_register_acquires_lock_for_resources_and_prompt(library, seeded_store) -> None:
    from design_kb.mcp_content import register
    from design_kb.mcp_server import _load_mcp

    class SpyLock:
        def __init__(self) -> None:
            self.enters = 0
            self.exits = 0

        def __enter__(self):
            self.enters += 1
            return self

        def __exit__(self, *_args):
            self.exits += 1

    spy = SpyLock()
    server = _load_mcp()(name="lock-test", version="0")
    register(server, seeded_store, lock=spy)

    run_asset = seeded_store.conn.execute(
        "SELECT asset_id FROM assets WHERE kind = 'design_run' LIMIT 1"
    ).fetchone()[0]
    await server.read_resource(f"dkb://asset/{run_asset}")
    await server.read_resource("dkb://template/wilkinson_power_divider/summary")
    await server.read_resource("dkb://prior/wilkinson_power_divider")
    await server.read_resource("dkb://rules/resonance")
    await server.get_prompt("rf-design-kickoff", {"template": "wilkinson_power_divider"})
    assert spy.enters == 5 and spy.exits == 5
    seeded_store.close()


def test_resource_links_are_shaped_like_the_sdk_content_block(seeded_store) -> None:
    from mcp_types import ResourceLink

    from design_kb.mcp_content import resource_links
    from design_kb.search import SearchQuery, hybrid_search

    hits, _total = hybrid_search(seeded_store, SearchQuery(text="wilkinson", kinds=["design_run"]))
    assert hits
    links = resource_links(seeded_store, hits)
    assert 1 <= len(links) <= 5
    for link in links:
        block = ResourceLink.model_validate(link)
        assert block.type == "resource_link"
        assert block.uri.startswith("dkb://asset/")
        assert block.name and "description" in link
    assert len(resource_links(seeded_store, hits, limit=1)) == 1
    ghost = [{"asset_id": "no-such-asset", "title": "ghost", "snippet": "not in the library"}]
    assert resource_links(seeded_store, ghost) == []
    seeded_store.close()


def test_the_content_builders_work_without_a_server(seeded_store) -> None:
    from design_kb.mcp_content import (
        annotations_for,
        output_schema_for,
        rules_resource,
        template_summary,
        validate_result,
    )

    assert "recorded search bounds" in template_summary(seeded_store, "wilkinson_power_divider")
    assert "R002" in rules_resource(seeded_store, "resonance")
    assert output_schema_for("dkb_stats") is None
    schema = output_schema_for("dkb_search")
    assert schema and schema["required"] == ["total", "hits"]
    assert validate_result("dkb_search", {"total": 1, "hits": []}) == []
    assert validate_result("dkb_search", {"hits": []})  # total missing
    assert annotations_for("dkb_scan").read_only_hint is False
    assert annotations_for("nope") is None
    seeded_store.close()


def test_resolve_template_prefers_exact_over_prefix(tmp_path: Path) -> None:
    from design_kb.mcp_content import _resolve_template

    store = Store.open(tmp_path / "tpl.sqlite3")
    store.upsert_root("r", "r", str(tmp_path), False, {})
    store.conn.execute(
        "INSERT INTO files (file_id, root_id, rel_path, name, ext, size, mtime_ns, status, scanned_at) "
        "VALUES ('f1', 'r', 'a.json', 'a.json', 'json', 1, 1, 'ok', 'now')"
    )
    store.replace_assets(
        "f1",
        [
            AssetDraft(kind="design_run", title="long", locator="1", fields={"template_family": "patch_array"}),
            AssetDraft(kind="design_run", title="exact", locator="2", fields={"template_family": "patch"}),
        ],
        content_sha256="f1",
        connector_id="t",
        connector_version="1",
    )
    assert _resolve_template(store, "patch") == "patch"
    store.close()
