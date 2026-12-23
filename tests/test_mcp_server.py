from __future__ import annotations

import json
import os
import socket
import sys
import time
from pathlib import Path

import anyio
import pytest

from conftest import make_ingestor
from design_kb.config import LibraryConfig, RootConfig
from design_kb.mcp_server import INSTRUCTIONS, build_server, client_config

pytest.importorskip("mcp")

TOOLS = {
    "dkb_status", "dkb_coverage", "dkb_search", "dkb_get", "dkb_stats",
    "dkb_prior_pack", "dkb_prior_spec", "dkb_compare", "dkb_find_design", "dkb_context", "dkb_graph",
    "dkb_graph_neighbors", "dkb_scan", "dkb_diagnose", "dkb_verify_citations", "dkb_pareto_front",
    "dkb_transfer_prior", "dkb_record_note",
    "dkb_read_file", "dkb_case", "dkb_accelerate", "dkb_nearest_eval", "dkb_wave_search",
    "dkb_jacobian", "dkb_waveform_features", "dkb_consolidate_summary", "dkb_compare_curves",
    "dkb_dimensionless_analogs", "dkb_fidelity_bias", "dkb_hypergraph_impact", "dkb_antenna_patterns",
    "dkb_features", "dkb_search_explain", "dkb_browse_tree", "dkb_note_conflicts",
    "dkb_failure_radar", "dkb_em_manifold", "dkb_knowledge_gap", "dkb_design_lineage",
    "dkb_auto_dossier", "dkb_bench_diagnose", "dkb_robustness", "dkb_sparam_hygiene", "dkb_compat",
    "dkb_manifest", "dkb_discover_tools", "dkb_design_brief", "dkb_convergence", "dkb_compare_parts",
    "dkb_solver_hints", "dkb_export_targets", "dkb_diagnose_symptom",
    "dkb_hygiene_audit", "dkb_inspect_rfpack", "dkb_export_trajectories", "dkb_wave_fingerprint",
}
COMPACT_TOOLS = {
    "dkb_search", "dkb_get", "dkb_case", "dkb_accelerate",
    "dkb_wave_search", "dkb_read_file", "dkb_verify_citations",
}


@pytest.fixture
def library(tmp_path: Path, home: Path, data: Path):
    from test_rfauto_run import build_run

    build_run(data, "20261120_030000_aaaa0001", "hfss_full")
    build_run(data, "20261120_031000_aaaa0002", "fake_minimal")
    store, ingestor = make_ingestor(home)
    ingestor.scan(RootConfig(name="lake", path=data))
    store.close()
    # Register the root the way `dkb root add` would, so the scan tool can find it.
    config = LibraryConfig.load(home)
    config.roots.append(RootConfig(name="lake", path=data))
    config.save()
    return home


async def call(server, name: str, arguments: dict) -> dict:
    result = await server.call_tool(name, arguments)
    assert not result.is_error, result
    return result.structured_content


async def test_server_lists_its_tools_with_schema_and_instructions(library: Path) -> None:
    server = build_server(library, profile="full")
    tools = {tool.name: tool for tool in await server.list_tools()}
    assert set(tools) == TOOLS
    assert "design-kb" in server.instructions
    search = tools["dkb_search"]
    assert "asset_id" in search.description
    assert set(search.input_schema["properties"]) >= {"query", "kinds", "where", "root", "limit", "offset"}
    assert search.output_schema, "results come back as structured output"
    resources = await server.list_resources()
    assert sorted(str(resource.uri) for resource in resources) == [
        "dkb://coverage", "dkb://status",
    ]
    status = await server.read_resource("dkb://status")
    assert json.loads(status[0].content)["roots"][0]["name"] == "lake"


async def test_tools_answer_from_the_same_library_the_command_line_uses(library: Path) -> None:
    from design_kb.service import search_assets
    from design_kb.store import Store

    server = build_server(library, profile="full")
    data = await call(
        server, "dkb_search",
        {"query": "谐振频率偏高", "kinds": ["design_run"], "where": ["fidelity_tier=hfss"]},
    )
    assert data["total"] == 1
    hit = data["hits"][0]
    assert hit["kind"] == "design_run" and hit["fields"]["fidelity_tier"] == "hfss"
    assert hit["files"] == [{"root": "lake", "path": "20261120_030000_aaaa0001/meta.json"}]
    assert "files" not in hit["fields"]  # the long listing stays out of a search hit

    full = await call(server, "dkb_get", {"asset_id": hit["asset_id"]})
    assert len(full["fields"]["files"]) == 8  # ...and is there when the asset is read
    assert full["files"][0]["absolute_path"].replace("\\", "/").endswith(
        "20261120_030000_aaaa0001/meta.json"
    )
    missing = await call(server, "dkb_get", {"asset_id": "nope"})
    assert "no such asset" in missing["error"]

    assert await call(server, "dkb_stats", {"by": "fidelity_tier", "kinds": ["design_run"]}) == {
        "by": "fidelity_tier", "total": 2,
        "groups": [{"value": "fake", "count": 1}, {"value": "hfss", "count": 1}],
    }
    status = await call(server, "dkb_status", {})
    assert status["files_by_status"]["claimed"] == 11 and status["roots"][0]["name"] == "lake"
    coverage = await call(server, "dkb_coverage", {})
    assert coverage["families"]["s_param"]["files"] == 2
    # Files a run claimed count at the run's level: its connector took charge of them.
    assert coverage["no_connector_yet"] == []
    bad = await call(server, "dkb_search", {"where": ["nonsense"]})
    assert "cannot parse" in bad["error"]

    # The command line sees the same thing through the same function.
    cli_view = search_assets(Store.open(library / "dkb.sqlite3"), text="谐振频率偏高", kinds=["design_run"])
    assert cli_view["total"] == 2
    assert hit["asset_id"] in {item["asset_id"] for item in cli_view["hits"]}


async def test_prior_pack_tool_ranks_real_solver_points_and_says_what_it_left_out(library: Path) -> None:
    server = build_server(library, profile="full")
    pack = await call(
        server, "dkb_prior_pack",
        {"template_family": "wilkinson_power_divider", "band_ghz": [2.3, 2.5], "substrate": "fr4"},
    )
    # The stand-in point is left out by default, and the omission is stated.
    assert [point["fidelity_tier"] for point in pack["points"]] == ["hfss"]
    assert pack["excluded"]["fake_channel"] == 1
    assert any("stand-in channel" in note for note in pack["notes"])
    assert any("fr4" in note and "rogers4350b_h0.508" in note for note in pack["notes"])
    point = pack["points"][0]
    assert point["params"] == {"f0_ghz": 2.4, "z0_ohm": 50.0, "arm_len_mm": 21.25}
    assert point["cost"] == 0.0 and point["channel"] == "hfss"
    assert point["run_id"] == "20261120_030000_aaaa0001" and point["band_ghz"] == [2.3, 2.5]
    assert point["tool_commit"] == "abc1234"  # the revision of the tool that recorded it
    assert set(pack["tool_commits"]) == {"abc1234"}
    assert sum(pack["tool_commits"].values()) == pack["n_candidates"]
    assert not any("stand-in channel come from" in note for note in pack["notes"])
    assert pack["recorded_bounds"] == {"arm_len_mm": {"low": 18.0, "high": 23.0}}
    assert pack["distribution"]["arm_len_mm"]["method"].startswith("summary statistics")
    assert pack["reference_designs"] == []  # a run without a verdict is no reference design

    smoke = await call(
        server, "dkb_prior_pack", {"template_family": "wilkinson_power_divider", "allow_fake": True}
    )
    assert [point["fidelity_tier"] for point in smoke["points"]] == ["hfss", "fake"]
    assert smoke["excluded"]["fake_channel"] == 0
    # A stand-in cost is tied to the version of the tool that produced it, and the pack says so.
    assert any("abc1234" in note and "another commit" in note for note in smoke["notes"])


async def test_context_and_graph_tools_answer_a_design_question_with_origins(library: Path) -> None:
    server = build_server(library, profile="full")
    pack = await call(server, "dkb_context", {"query": "wilkinson @2.4GHz HFSS", "budget_chars": 2000})
    assert pack["facets"]["template"] == "wilkinson_power_divider" and pack["facets"]["real_only"] is True
    kinds = [item["kind"] for item in pack["items"]]
    assert "design_run" in kinds and "point" in kinds  # the library holds an HFSS Wilkinson run with trials
    run = next(item for item in pack["items"] if item["kind"] == "design_run")
    assert run["source"]["root"] == "lake" and run["source"]["path"].endswith("meta.json")
    assert run["fields"]["fidelity_tier"] == "hfss"
    assert sum(len(item["text"]) for item in pack["items"]) <= 2000

    graph = await call(server, "dkb_graph", {"asset_id": run["source"]["asset_id"], "hops": 2})
    assert graph["center"]["kind"] == "design_run"
    # Its S-parameter file and its family are linked; the stand-in run of the family too at two hops.
    assert {edge["relation"] for edge in graph["edges"]} >= {"same_file", "of_family", "same_family"}
    assert any(node["kind"] == "template_family" for node in graph["nodes"])
    missing = await call(server, "dkb_graph", {"asset_id": "nope"})
    assert "no such asset" in missing["error"] and missing["nodes"] == []


async def test_scan_tool_is_read_only_unless_asked(library: Path) -> None:
    server = build_server(library, profile="full")
    every = await call(server, "dkb_scan", {})
    assert len(every["scans"]) == 1  # every root: one object, never a bare list
    dry = await call(server, "dkb_scan", {"root": "lake"})
    assert dry["root"] == "lake"
    assert dry["dry_run"] is True and dry["would_process"] == 0 and dry["skipped"] == 13
    live = await call(server, "dkb_scan", {"root": "lake", "dry_run": False})
    assert live["guarded"] is True and live["ok"] == 0 and live["missing"] == 0
    unknown = await call(server, "dkb_scan", {"root": "elsewhere"})
    assert "unknown root" in unknown["error"] and unknown["roots"] == ["lake"]


async def test_verify_citations_tool_checks_quotes_and_fields(library: Path) -> None:
    server = build_server(library, profile="full")
    hits = await call(server, "dkb_search", {"query": "wilkinson", "kinds": ["design_run"], "where": ["fidelity_tier=hfss"]})
    run_id = hits["hits"][0]["asset_id"]
    res = await call(
        server,
        "dkb_verify_citations",
        {
            "citations": [
                {"claim": "substrate", "asset_id": run_id, "quote": "rogers4350b_h0.508", "expected_path": "meta.json"},
                {"claim": "forged value", "asset_id": run_id, "quote": "999.999"},
            ]
        },
    )
    assert res["total"] == 2 and res["verified"] == 1 and res["failed"] == 1
    assert res["items"][0]["ok"] is True and res["items"][1]["ok"] is False


async def test_diagnose_tool_returns_rules_and_verifiable_citations(library: Path) -> None:
    server = build_server(library, profile="full")
    res = await call(server, "dkb_diagnose", {"query": "2.4GHz wilkinson", "allow_fake": False})
    assert res["facets"]["template_family"] == "wilkinson_power_divider"
    assert res["recommended_bounds"]
    assert res["citations"]
    ver = await call(server, "dkb_verify_citations", {"citations": res["citations"]})
    assert ver["failed"] == 0 and ver["verified"] == ver["total"]


async def test_prior_spec_tool_returns_pibo_priors_and_drift_guard(library: Path) -> None:
    server = build_server(library, profile="full")
    res = await call(
        server,
        "dkb_prior_spec",
        {"template_family": "wilkinson_power_divider", "target_bounds": {"series_w_mm": [0.55, 0.75]}},
    )
    assert res["derived"] is True and res["pibo_priors"]
    assert res["drift_guard"]["safe_to_tighten"] is False


async def test_compare_tool_compares_runs(library: Path) -> None:
    server = build_server(library, profile="full")
    hits = await call(server, "dkb_search", {"kinds": ["design_run"], "limit": 3})
    ids = [h["asset_id"] for h in hits["hits"][:2]]
    assert len(ids) == 2
    res = await call(server, "dkb_compare", {"asset_ids": ids})
    assert res["n_assets"] == 2 and len(res["items"]) == 2
    ver = await call(server, "dkb_verify_citations", {"citations": res["citations"]})
    assert ver["failed"] == 0


async def test_find_design_tool_matches_specs(library: Path) -> None:
    server = build_server(library, profile="full")
    res = await call(server, "dkb_find_design", {"band_ghz": [2.3, 2.5], "allow_fake": False})
    assert res["total_matches"] >= 1
    assert all(h["fidelity_tier"] != "fake" for h in res["hits"])


async def test_graph_tool_leads_from_an_asset_along_the_relations(library: Path) -> None:
    server = build_server(library, profile="full")
    hits = await call(server, "dkb_search", {"kinds": ["design_run"], "limit": 1})
    run = hits["hits"][0]["asset_id"]
    around = await call(server, "dkb_graph_neighbors", {"asset_ids": [run], "hops": 1})
    assert around["nodes"][0] == {"id": run, "kind": "design_run", "title": around["nodes"][0]["title"],
                                  "hops": 0, "why": "seed", "path": []}
    reached = [node for node in around["nodes"] if node["hops"] == 1]
    assert reached and all(node["why"].startswith("via ") for node in reached)
    assert around["edges"] and all({"src", "dst", "rel", "weight", "source_method"} <= set(edge)
                                   for edge in around["edges"])
    assert await call(server, "dkb_graph_neighbors", {"asset_ids": ["no-such-asset"]}) == {
        "nodes": [{"id": "no-such-asset", "kind": "unknown", "title": "", "hops": 0, "why": "seed", "path": []}],
        "edges": [], "notes": []}


async def test_trade_off_and_transfer_tools_say_that_they_are_derived(library: Path) -> None:
    server = build_server(library, profile="full")
    hits = await call(server, "dkb_search", {"kinds": ["design_run"], "limit": 3})
    run = next(h for h in hits["hits"] if h["fields"].get("fidelity_tier") != "fake")
    family, metric = run["fields"]["template_family"], sorted(run["fields"]["outcome"])[0]

    front = await call(server, "dkb_pareto_front", {
        "template_family": family,
        "objectives": [{"metric": "cost", "direction": "min"}, {"metric": metric, "direction": "min"}]})
    assert front["derived"] is True and front["derived_method"] and front["n_points"] >= 1
    assert all(record["asset_id"] for record in front["front"]) and front["summary"]["n_front"] == len(front["front"])
    refused = await call(server, "dkb_pareto_front", {
        "template_family": family, "objectives": [{"metric": "cost", "direction": "min"}]})
    assert "error" in refused and refused["front"] == []  # one objective is not a trade-off

    moved = await call(server, "dkb_transfer_prior", {"template_family": family, "band_ghz": [5.7, 5.9]})
    scaled = moved["scaled_bounds"]
    assert scaled["derived"] is True and scaled["cross_task_transfer"] is True
    assert scaled["derived_method"] == "first_order_guided_wavelength_scaling"
    assert scaled["warnings"] and scaled["f_target_ghz"] == 5.8 and isinstance(moved["sources"], list)


async def test_a_note_a_model_records_is_checked_and_waits_for_a_person(library: Path) -> None:
    server = build_server(library, profile="full")
    hits = await call(server, "dkb_search", {"kinds": ["design_run"], "limit": 1})
    run = hits["hits"][0]["asset_id"]
    asset = await call(server, "dkb_get", {"asset_id": run})
    family = asset["fields"]["template_family"]
    quote = " ".join(asset["text"].split())[:24]  # a piece of the run's own text, word for word

    held = await call(server, "dkb_record_note", {
        "claim": "The divider was matched at 2.4 GHz.", "evidence": [{"asset_id": run, "quote": quote}],
        "scope_template": family, "model": "a-model"})
    assert held["status"] == "pending_review" and held["origin"] == "model" and held["model"] == "a-model"
    assert held["evidence"][0]["asset_id"] == run and held["evidence"][0]["in_library"] is True
    refused = await call(server, "dkb_record_note", {
        "claim": "Invented.", "evidence": [{"asset_id": run, "quote": "words that are in no run at all"}]})
    assert "error" in refused and refused["verification"]["failed"] == 1 and refused["note_id"] is None

    shown = await call(server, "dkb_get", {"asset_id": f"note:{held['note_id']}"})
    assert shown["kind"] == "design_note" and shown["claim"] == "The divider was matched at 2.4 GHz."
    # While it waits it takes no part: nothing in the library links to it yet.
    around = await call(server, "dkb_graph_neighbors", {"asset_ids": [run], "hops": 1})
    assert not any(edge["src"].startswith("note:") for edge in around["edges"])

    linked = await call(server, "dkb_search", {"query": "wilkinson", "graph_expand": True, "limit": 12})
    assert isinstance(linked["total"], int) and "hits" in linked and isinstance(linked["linked"], list)
    plain = await call(server, "dkb_search", {"query": "wilkinson", "limit": 12})
    assert [hit["asset_id"] for hit in plain["hits"]] == [hit["asset_id"] for hit in linked["hits"]]
    assert plain["linked"] == []  # off unless asked for, and then the hits are the same


def test_client_registration_snippet() -> None:
    stdio = client_config(Path("/somewhere/lib"))
    assert stdio == {"mcpServers": {"design-kb": {
        "command": "dkb", "args": ["mcp", "--home", str(Path("/somewhere/lib"))],
    }}}
    full = client_config(Path("/somewhere/lib"), profile="full")
    assert full == {"mcpServers": {"design-kb": {
        "command": "dkb", "args": ["mcp", "--home", str(Path("/somewhere/lib")), "--profile", "full"],
    }}}
    assert client_config(transport="http", port=9000)["mcpServers"]["design-kb"] == {
        "url": "http://127.0.0.1:9000/mcp",
    }
    assert INSTRUCTIONS.startswith("design-kb is a local knowledge base")
    assert ".aedt" in INSTRUCTIONS
    assert "dkb_case" in INSTRUCTIONS and "dkb_accelerate" in INSTRUCTIONS and "dkb_wave_search" in INSTRUCTIONS
    assert "tool_timeout_sec" in INSTRUCTIONS


async def test_compact_profile_exposes_seven_core_tools_and_new_features(library: Path, data: Path) -> None:
    server = build_server(library, profile="compact")
    tools = {tool.name: tool for tool in await server.list_tools()}
    assert set(tools) == COMPACT_TOOLS and len(tools) == 7

    with pytest.raises(ValueError, match="unsupported MCP profile"):
        build_server(library, profile="unknown")

    found = await call(server, "dkb_search", {"query": "wilkinson", "kinds": ["design_run"], "limit": 5})
    assert found["total"] == 2
    assert isinstance(found["resource_links"], list) and 1 <= len(found["resource_links"]) <= 5
    assert found["resource_links"][0]["type"] == "resource_link"

    asset_id = found["hits"][0]["asset_id"]
    page1 = await call(server, "dkb_get", {"asset_id": asset_id, "max_chars": 10, "offset": 0})
    assert page1["text_offset"] == 0 and len(page1["text"]) <= 10
    assert page1["text_total_chars"] >= len(page1["text"])
    if page1["text_total_chars"] > 10:
        assert page1["text_truncated"] is True and page1["text_next_offset"] == 10
        page2 = await call(server, "dkb_get", {"asset_id": asset_id, "max_chars": 10, "offset": 10})
        assert page2["text_offset"] == 10

    case = await call(server, "dkb_case", {"template": "wilkinson_power_divider"})
    assert case["ok"] is True and case["schema"] == "dkb.worked_case.v1"

    accel = await call(server, "dkb_accelerate", {"template": "wilkinson_power_divider"})
    assert accel["ok"] is True and accel["schema"] == "dkb.acceleration_plan.v1"

    wf = await call(server, "dkb_wave_search", {"f_min_ghz": 2.0, "f_max_ghz": 3.0})
    assert wf["ok"] is True and wf["mode"] == "mask" and isinstance(wf["hits"], list)
    wf_bad = await call(server, "dkb_wave_search", {})
    assert wf_bad["ok"] is False and "error" in wf_bad and wf_bad["hits"] == []

    # Single-file read: success and policy/path error contract
    note_file = data / "extra_note.md"
    note_file.write_text("# Extra\n\nOn-demand note for MCP test.\n", encoding="utf-8")
    read_ok = await call(server, "dkb_read_file", {"root": "lake", "rel_path": "extra_note.md"})
    assert read_ok["ok"] is True and read_ok["status"] == "ok"
    read_err = await call(server, "dkb_read_file", {"root": "nope", "rel_path": "a.md"})
    assert read_err["ok"] is False and "error" in read_err


async def test_full_profile_nearest_eval_and_pareto_default_limit(library: Path, monkeypatch) -> None:
    server = build_server(library, profile="full")
    nn = await call(server, "dkb_nearest_eval", {"template": "wilkinson_power_divider", "params": {"arm_len_mm": 21.0}})
    assert nn["ok"] is True and nn["schema"] == "dkb.nearest_eval.v1"
    nn_bad = await call(server, "dkb_nearest_eval", {"template": "", "params": {"arm_len_mm": 21.0}})
    assert nn_bad["ok"] is False and "error" in nn_bad

    captured: dict[str, object] = {}
    import design_kb.pareto as pareto_mod

    orig = pareto_mod.compute_pareto_front

    def spy(*args, **kwargs):
        captured["limit"] = kwargs.get("limit")
        return orig(*args, **kwargs)

    monkeypatch.setattr(pareto_mod, "compute_pareto_front", spy)
    await call(server, "dkb_pareto_front", {
        "template_family": "wilkinson_power_divider",
        "objectives": [{"metric": "cost", "direction": "min"}, {"metric": "arm_len_mm", "direction": "min"}],
    })
    assert captured["limit"] == 50


async def test_a_real_client_can_talk_to_the_server_over_stdio(library: Path) -> None:
    """End to end through the SDK's own client, with the process started the way
    an agent's host would start it."""
    from mcp.client.session import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    parameters = StdioServerParameters(
        command=sys.executable,
        args=["-m", "design_kb", "mcp", "--home", str(library), "--profile", "full"],
        env={"PYTHONUTF8": "1", "SYSTEMROOT": os.environ.get("SYSTEMROOT", "")},
    )
    async with stdio_client(parameters) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            listed = await session.list_tools()
            assert {tool.name for tool in listed.tools} == TOOLS
            result = await session.call_tool(
                "dkb_search", {"query": "wilkinson", "kinds": ["design_run"], "limit": 5}
            )
            assert result.structured_content["total"] == 2
            assert len(result.structured_content["hits"]) == 2
            assert json.loads(result.content[0].text)["total"] == 2  # also delivered as JSON text
            pack = await session.call_tool(
                "dkb_prior_pack", {"template_family": "wilkinson_power_divider"}
            )
            assert pack.structured_content["points"][0]["fidelity_tier"] == "hfss"


async def test_the_streamable_http_transport_serves_the_same_tools(library: Path) -> None:
    """The transport web front ends and remote agents connect to."""
    import subprocess

    from mcp.client.session import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server_process = subprocess.Popen(
        [sys.executable, "-m", "design_kb", "mcp", "--home", str(library),
         "--transport", "http", "--port", str(port), "--profile", "full"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 40
        while True:
            try:
                async with streamable_http_client(f"http://127.0.0.1:{port}/mcp") as (reader, writer):
                    async with ClientSession(reader, writer) as session:
                        hello = await session.initialize()
                        assert hello.server_info.name == "design-kb"
                        listed = await session.list_tools()
                        assert {tool.name for tool in listed.tools} == TOOLS
                        status = await session.call_tool("dkb_status", {})
                        assert status.structured_content["assets_by_kind"]["design_run"] == 2
                break
            except (OSError, Exception) as exc:  # noqa: B014  the server is still starting
                if time.monotonic() > deadline:
                    raise RuntimeError(f"MCP HTTP server never answered: {exc!r}") from exc
                await anyio.sleep(0.5)
    finally:
        server_process.kill()
        server_process.wait()


def _rpc(text: str) -> dict:
    """A Streamable HTTP answer is JSON, or server-sent events whose data lines hold the JSON."""
    text = text.strip()
    if text.startswith("{"):
        return json.loads(text)
    data = [line[5:].strip() for line in text.splitlines() if line.startswith("data:")]
    assert data, text[:200]
    return json.loads(data[-1])


def test_a_plain_json_rpc_client_gets_the_same_answers_over_http(library: Path) -> None:
    """What a web front end does: POST JSON-RPC to /mcp, with no client library behind it."""
    import subprocess
    import urllib.request

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    url = f"http://127.0.0.1:{port}/mcp"
    server_process = subprocess.Popen(
        [sys.executable, "-m", "design_kb", "mcp", "--home", str(library),
         "--transport", "http", "--port", str(port), "--profile", "full"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )

    def post(payload: dict, session: str | None = None) -> tuple[int, str | None, str]:
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        if session:
            headers["Mcp-Session-Id"] = session
        request = urllib.request.Request(url, json.dumps(payload).encode("utf-8"), headers, method="POST")
        with urllib.request.urlopen(request, timeout=20) as response:
            return response.status, response.headers.get("Mcp-Session-Id"), response.read().decode("utf-8")

    try:
        deadline = time.monotonic() + 40
        while True:
            try:
                status, session, body = post({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                    "protocolVersion": "2025-06-18", "capabilities": {},
                    "clientInfo": {"name": "a-web-front-end", "version": "0"}}})
                break
            except OSError as exc:
                if time.monotonic() > deadline:
                    raise RuntimeError(f"MCP HTTP server never answered: {exc!r}") from exc
                time.sleep(0.5)
        hello = _rpc(body)
        assert status == 200 and hello["result"]["serverInfo"]["name"] == "design-kb"
        assert session  # the session the server hands out, to be sent back from now on
        post({"jsonrpc": "2.0", "method": "notifications/initialized"}, session)
        _status, _session, body = post({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, session)
        assert {tool["name"] for tool in _rpc(body)["result"]["tools"]} == TOOLS
        _status, _session, body = post({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
            "name": "dkb_search", "arguments": {"query": "谐振频率偏高", "kinds": ["design_run"]}}}, session)
        result = _rpc(body)["result"]
        assert result["structuredContent"]["total"] == 2 and result["isError"] is False
        _status, _session, body = post({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {
            "name": "dkb_context", "arguments": {"query": "wilkinson @2.4GHz HFSS"}}}, session)
        assert _rpc(body)["result"]["structuredContent"]["facets"]["template"] == "wilkinson_power_divider"
    finally:
        server_process.kill()
        server_process.wait()


async def test_wave8c_mcp_pagination_errors_and_compact_surface(library: Path) -> None:
    import re

    from design_kb.memory import add_note
    from design_kb.store import Store

    store = Store.open(library / "dkb.sqlite3")
    try:
        run_id = store.conn.execute("SELECT asset_id FROM assets WHERE kind = 'design_run' LIMIT 1").fetchone()[0]
        note = add_note(
            store,
            "A" * 40 + "B" * 40,
            [{"asset_id": run_id, "quote": "wilkinson_power_divider"}],
        )
        store.commit()
    finally:
        store.close()

    full = build_server(library, profile="full")
    # Note pagination + max_chars=0 guard
    p1 = await call(full, "dkb_get", {"asset_id": f"note:{note['note_id']}", "max_chars": 20, "offset": 0})
    assert p1["text_truncated"] is True and p1["text_next_offset"] == 20 and len(p1["claim"]) == 20
    p_zero = await call(full, "dkb_get", {"asset_id": f"note:{note['note_id']}", "max_chars": 0, "offset": 0})
    assert p_zero["text"] == "" and p_zero["text_next_offset"] is None

    # dkb_diagnose catches ValueError cleanly
    bad_diag = await call(full, "dkb_diagnose", {"query": "wilkinson", "bounds_method": "bogus_method"})
    assert "error" in bad_diag and bad_diag["rules"] == []

    # Compact profile must only mention tools in COMPACT_TOOLS across instructions, dkb_get doc, and prompts.
    compact = build_server(library, profile="compact")
    tool_re = re.compile(r"\bdkb_[a-z_]+\b")
    for name in tool_re.findall(compact.instructions):
        assert name in COMPACT_TOOLS, f"compact instructions mention {name}"
    compact_tools = {t.name: t for t in await compact.list_tools()}
    assert set(compact_tools) == COMPACT_TOOLS
    for name in tool_re.findall(compact_tools["dkb_get"].description or ""):
        assert name in COMPACT_TOOLS, f"compact dkb_get doc mentions {name}"

    for prompt_name, args in (
        ("rf-design-kickoff", {"template": "wilkinson_power_divider"}),
        ("rf-debug-s-param", {"symptom": "S11 high", "template": "wilkinson_power_divider"}),
        ("rf-post-run-review", {"asset_id": run_id}),
    ):
        rendered = await compact.get_prompt(prompt_name, args)
        text = rendered.messages[0].content.text
        for name in tool_re.findall(text):
            assert name in COMPACT_TOOLS, f"compact prompt {prompt_name} mentions {name}"
