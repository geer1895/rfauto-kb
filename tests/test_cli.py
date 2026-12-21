from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from conftest import build_tree
from design_kb.cli import app

runner = CliRunner()


def run(home: Path, *args: str, expect: int = 0):
    result = runner.invoke(app, ["--home", str(home), *args], catch_exceptions=False)
    assert result.exit_code == expect, result.output
    return result


def _json(result) -> object:
    # stdout only: log lines go to stderr and would not be valid JSON
    return json.loads(result.stdout if hasattr(result, "stdout") else result.output)


def test_init_creates_library_and_config(tmp_path: Path) -> None:
    home = tmp_path / "lib"
    run(home, "init")
    assert (home / "dkb.sqlite3").is_file()
    assert (home / "dkb.toml").is_file()
    run(home, "init")  # idempotent


def test_doctor_reports_a_working_sqlite(tmp_path: Path) -> None:
    report = _json(run(tmp_path / "lib", "doctor"))
    assert report["fts5"] is True
    assert {plugin["id"] for plugin in report["connectors"]} >= {"text", "zip", "catalog"}


def test_informational_commands_leave_a_missing_library_missing(tmp_path: Path) -> None:
    home = tmp_path / "not-yet"
    report = _json(run(home, "doctor"))
    assert report["fts5"] is True
    assert not home.exists()  # no library folder, no logs/ beside a default home


def test_full_workflow(tmp_path: Path, data: Path) -> None:
    home = tmp_path / "lib"
    build_tree(data)
    run(home, "init")
    run(home, "root", "add", "demo", str(data), "--exclude", "skipme.*")
    assert [root["name"] for root in _json(run(home, "root", "list", "--json"))] == ["demo"]

    reports = _json(run(home, "scan", "--json"))
    assert reports[0]["ok"] == 11 and reports[0]["degraded"] == 1
    again = _json(run(home, "scan", "demo", "--json"))
    assert again["skipped"] == 13 and again["missing"] == 0

    status = _json(run(home, "status", "--json"))
    assert status["files"] == 13 and status["files_by_status"]["ok"] == 11

    coverage = _json(run(home, "coverage", "--json"))
    assert coverage["families"]["document"]["by_status"]["empty"] == 1
    assert coverage["per_extension"]["vtu"]["max_level"] == 0
    text = run(home, "coverage").output
    assert "no connector yet" in text and ".vtu" in text

    found = _json(run(home, "search", "功分器", "--json"))
    assert found["total"] >= 1
    assert "功分器" in run(home, "search", "功分器").output

    asset_id = found["hits"][0]["asset_id"]
    asset = _json(run(home, "get", asset_id, "--json"))
    assert asset["files"][0]["rel_path"] == "2G4_wilkinson_v3/design.md"

    filtered = _json(run(home, "search", "--kind", "section", "--where", "ordinal>=2", "--json"))
    assert filtered["total"] == 2

    grouped = _json(run(home, "stats", "--kind", "section", "--by", "ext", "--json"))
    assert grouped["groups"] == [{"value": "md", "count": 4}, {"value": "txt", "count": 2}]
    assert "total" in run(home, "stats", "--kind", "section", "--by", "ext").output
    run(home, "stats", "--kind", "section", "--by", "ext", "--where", "broken", expect=2)

    run(home, "root", "remove", "demo")
    assert _json(run(home, "status", "--json"))["files"] == 0
    assert _json(run(home, "root", "list", "--json")) == []


def test_bad_where_exits_with_code_two(tmp_path: Path) -> None:
    run(tmp_path / "lib", "init")
    run(tmp_path / "lib", "search", "--where", "nonsense", expect=2)


def test_config_round_trips_through_disk(tmp_path: Path, data: Path) -> None:
    from design_kb.config import LibraryConfig, RootConfig

    home = tmp_path / "lib"
    home.mkdir()
    config = LibraryConfig.load(home)
    config.roots.append(
        RootConfig(name="资料", path=data / "文件夹", exclude=["*.tmp", "秘密/**"], nda=True)
    )
    config.connectors_disabled = ["text"]
    config.save()
    loaded = LibraryConfig.load(home)
    assert loaded.roots[0].name == "资料"
    assert loaded.roots[0].path == data / "文件夹"
    assert loaded.roots[0].exclude == ["*.tmp", "秘密/**"] and loaded.roots[0].nda
    assert loaded.connectors_disabled == ["text"]


def test_cli_package_exports_and_session_close(tmp_path: Path) -> None:
    from design_kb.cli import EMBED_KINDS, Session, main
    from design_kb.cli import app as cli_app

    assert cli_app is app and callable(main) and "section" in EMBED_KINDS
    session = Session(home=tmp_path / "lib", quiet=True, verbose=False)
    assert session._store is None
    store = session.store()
    assert store is not None and session._store is store
    session.close()
    assert session._store is None
    session.close()  # idempotent


def test_eval_json_returns_exit_code_one_for_all_three_modes(tmp_path: Path) -> None:
    from design_kb.contracts import AssetDraft, FileRecord
    from design_kb.store import Store

    home = tmp_path / "lib"
    docs = tmp_path / "docs"
    docs.mkdir(parents=True)
    (docs / "a.md").write_text("alpha beta", encoding="utf-8")
    store = Store.open(home / "dkb.sqlite3")
    store.upsert_root("docs", "docs", str(docs), False, {})
    fid = store.upsert_file(
        FileRecord(
            path=docs / "a.md", rel_path="a.md", name="a.md", ext="md",
            size=10, mtime_ns=1, content_sha256="a" * 64, root_id="docs", root_path=docs,
        )
    )
    store.replace_assets(
        fid, [AssetDraft(kind="section", title="s", locator="s1", text="alpha beta")],
        content_sha256="a" * 64, connector_id="test", connector_version="1",
    )
    store.close()

    # --set --json below min_recall
    bad_set = tmp_path / "set.yaml"
    bad_set.write_text('- query: "nonexistentzzz"\n  expect: {file: "nope.md"}\n', encoding="utf-8-sig")
    res_set = run(home, "eval", "--set", str(bad_set), "--min-recall", "0.9", "--json", expect=1)
    assert _json(res_set)["recall_at_k"] == 0.0

    # --tasks --json with failing task
    bad_tasks = tmp_path / "tasks.yaml"
    bad_tasks.write_text(
        "tasks:\n"
        "  - id: fail-me\n"
        "    tool: find_designs_by_spec\n"
        "    inputs: {}\n"
        "    expect: {min_matches: 1, template_family: missing_family}\n",
        encoding="utf-8-sig",
    )
    res_tasks = run(home, "eval", "--tasks", str(bad_tasks), "--json", expect=1)
    assert _json(res_tasks)["passed"] == 0

    # --diff --json with recall regression (and UTF-8 BOM tolerance)
    base = tmp_path / "base.json"
    curr = tmp_path / "curr.json"
    base.write_text(
        json.dumps({"k": 5, "recall_at_k": 1.0, "mrr": 1.0, "results": [
            {"number": 1, "query": "q1", "status": "passed", "rank": 1}
        ]}),
        encoding="utf-8-sig",
    )
    curr.write_text(
        json.dumps({"k": 5, "recall_at_k": 0.0, "mrr": 0.0, "results": [
            {"number": 1, "query": "q1", "status": "failed", "rank": None}
        ]}),
        encoding="utf-8-sig",
    )
    res_diff = run(home, "eval", "--diff", str(base), str(curr), "--json", expect=1)
    assert _json(res_diff)["recall_down"] is True


def test_embed_and_similar_encoder_priority(tmp_path: Path, data: Path, monkeypatch) -> None:
    from design_kb.config import LibraryConfig

    home = tmp_path / "lib"
    build_tree(data)
    run(home, "init")
    run(home, "root", "add", "demo", str(data))
    run(home, "scan", "demo")

    cfg = LibraryConfig.load(home)
    cfg.models.vector_encoder = "config-sentinel"
    cfg.save()

    seen: list[str] = []

    class FakeEncoder:
        def __init__(self, spec: str) -> None:
            self.name = f"fake:{spec}"
            self.dim = 4

        def encode(self, texts):
            return [[1.0, 0.0, 0.0, 0.0] for _ in texts]

    def fake_encoder_cached(spec: str):
        seen.append(f"cached:{spec}")
        return FakeEncoder(spec)

    def fake_encoder_from(spec: str):
        seen.append(f"from:{spec}")
        return FakeEncoder(spec)

    import design_kb.vectors as vectors_mod

    monkeypatch.setattr(vectors_mod, "encoder_cached", fake_encoder_cached)
    monkeypatch.setattr(vectors_mod, "encoder_from", fake_encoder_from)

    run(home, "embed", "--limit", "1")
    run(home, "embed", "--encoder", "cli-override", "--limit", "1")
    run(home, "similar", "divider")
    run(home, "similar", "divider", "--encoder", "cli-override-2")

    assert seen == [
        "cached:config-sentinel",
        "cached:cli-override",
        "from:config-sentinel",
        "from:cli-override-2",
    ]


def test_read_command_and_error_handling(tmp_path: Path, data: Path) -> None:
    home = tmp_path / "lib"
    build_tree(data)
    (data / "dummy.aedt").write_text("$begin 'AnsoftProject'\n$end 'AnsoftProject'\n", encoding="utf-8")
    run(home, "init")
    run(home, "root", "add", "demo", str(data), "--exclude", "skipme.*")

    first = run(home, "read", "demo", "2G4_wilkinson_v3/design.md")
    assert "demo:2G4_wilkinson_v3/design.md -> ok (L" in first.output and "asset(s)" in first.output
    second = run(home, "read", "demo", "2G4_wilkinson_v3/design.md")
    assert "[cached]" in second.output
    as_json = _json(run(home, "read", "demo", "2G4_wilkinson_v3/design.md", "--json"))
    assert as_json["cached"] is True and as_json["root"] == "demo"

    run(home, "read", "unknown_root", "a.md", expect=2)
    run(home, "read", "demo", "does_not_exist.md", expect=2)
    run(home, "read", "demo", "skipme.txt", expect=2)
    run(home, "read", "demo", "../escape.md", expect=2)
    run(home, "read", "demo", "dummy.aedt", "--allow-aedt", expect=2)


def test_design_and_waveform_cli_commands(tmp_path: Path, data: Path) -> None:
    from test_rfauto_run import build_run

    home = tmp_path / "lib"
    build_run(data, "20261120_030000_aaaa0001", "hfss_full")
    sp_csv = data / "sample_curve.csv"
    sp_csv.write_text(
        "freq_ghz,db_S11,db_S21\n"
        "2.0,-8.0,-1.5\n"
        "2.4,-20.0,-0.4\n"
        "2.8,-9.0,-1.2\n",
        encoding="utf-8",
    )
    run(home, "init")
    run(home, "root", "add", "lake", str(data))
    run(home, "scan", "lake")

    facets = _json(run(home, "rebuild-facets", "--json"))
    assert facets["facets_written"] >= 1

    card = _json(run(home, "case", "wilkinson_power_divider", "--band", "2.3-2.5", "--json"))
    assert card["schema"] == "dkb.worked_case.v1"

    plan = _json(run(home, "accelerate", "wilkinson_power_divider", "--real-only", "--json"))
    assert plan["schema"] == "dkb.acceleration_plan.v1"

    knn = _json(run(home, "nearest-eval", "wilkinson_power_divider", "arm_len_mm=21.0", "-k", "2", "--json"))
    assert knn["schema"] == "dkb.nearest_eval.v1"
    run(home, "nearest-eval", "wilkinson_power_divider", "badparam", expect=2)

    wf = _json(run(home, "rebuild-waveforms", "--json"))
    assert set(wf) == {"scanned", "indexed", "skipped", "failed"}

    mask_res = _json(run(home, "wave-search", "--f-min", "2.0", "--f-max", "3.0", "--s11-max", "-10", "--json"))
    assert mask_res["mode"] == "mask" and isinstance(mask_res["hits"], list)

    curve_res = _json(run(home, "wave-search", "--curve-file", str(sp_csv), "--kind", "similar", "--json"))
    assert curve_res["mode"] == "curve" and isinstance(curve_res["hits"], list)

    run(home, "wave-search", expect=2)


def test_mcp_cli_profile_option(tmp_path: Path) -> None:
    home = tmp_path / "lib"
    cfg = _json(run(home, "mcp", "--profile", "compact", "--print-config"))
    assert "--profile" in cfg["mcpServers"]["design-kb"]["args"]
    assert "compact" in cfg["mcpServers"]["design-kb"]["args"]
    run(home, "mcp", "--profile", "invalid", "--print-config", expect=2)
