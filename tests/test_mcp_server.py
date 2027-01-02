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

from design_kb.mcp_server import COMPACT_TOOLS

TOOLS = {
    "dkb_search", "dkb_get", "dkb_context", "dkb_find_design", "dkb_compare",
    "dkb_verify_citations", "dkb_status", "dkb_stats", "dkb_coverage", "dkb_scan",
    "dkb_read_file", "dkb_wave_search", "dkb_waveform_features", "dkb_compare_curves",
    "dkb_antenna_patterns", "dkb_prior_pack", "dkb_prior_spec", "dkb_transfer_prior",
    "dkb_pareto_front", "dkb_diagnose", "dkb_record_note", "dkb_graph",
    "dkb_graph_neighbors", "dkb_hygiene_audit", "dkb_convergence",
    "dkb_inspect_rfpack", "dkb_solver_hints", "dkb_export_targets", "dkb_analyze",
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
    assert "dkb_search" in INSTRUCTIONS and "dkb_wave_search" in INSTRUCTIONS and "dkb_verify_citations" in INSTRUCTIONS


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




async def test_a_real_client_can_talk_to_the_server_over_stdio(library: Path) -> None:
    """End to end through the SDK's own client, with the process started the way
    an agent's host would start it."""
    from mcp.client.session import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    parameters = StdioServerParameters(
        command=sys.executable,
        args=["-B", "-m", "design_kb", "mcp", "--home", str(library), "--profile", "full"],
        env={
            "PYTHONUTF8": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
        },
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


