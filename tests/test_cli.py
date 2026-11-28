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
