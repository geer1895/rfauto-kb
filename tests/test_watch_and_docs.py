"""Regression tests for `dkb watch` flags (--root, --embed, guard=True) and doc Python snippets."""

from __future__ import annotations

import ast
import importlib
import re
from pathlib import Path

import pytest
from typer.testing import CliRunner

from design_kb.cli import app
from design_kb.config import LibraryConfig
from design_kb.watcher import LibraryWatcher

runner = CliRunner()
ROOT = Path(__file__).resolve().parent.parent


def _init_two_roots(tmp_path: Path) -> tuple[Path, Path, Path]:
    home = tmp_path / "lib"
    r1 = tmp_path / "r1"
    r2 = tmp_path / "r2"
    r1.mkdir()
    r2.mkdir()
    (r1 / "a.md").write_text("# Root 1\nWilkinson divider at 2.4 GHz\n", encoding="utf-8")
    (r2 / "b.md").write_text("# Root 2\nBranchline coupler at 5.8 GHz\n", encoding="utf-8")
    res = runner.invoke(app, ["--home", str(home), "init"])
    assert res.exit_code == 0, res.output
    assert runner.invoke(app, ["--home", str(home), "root", "add", "r1", str(r1)]).exit_code == 0
    assert runner.invoke(app, ["--home", str(home), "root", "add", "r2", str(r2)]).exit_code == 0
    return home, r1, r2


def test_watch_root_filter_and_unknown_root_exit_2(tmp_path: Path) -> None:
    home, _r1, _r2 = _init_two_roots(tmp_path)
    res_bad = runner.invoke(app, ["--home", str(home), "watch", "--once", "--root", "missing"])
    assert res_bad.exit_code == 2

    res_ok = runner.invoke(
        app, ["--home", str(home), "watch", "--once", "--root", "r1", "--json"]
    )
    assert res_ok.exit_code == 0, res_ok.output
    assert "a.md" in res_ok.output
    assert "b.md" not in res_ok.output


def test_watch_passes_guard_root_and_embed_to_watcher(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home, _r1, _r2 = _init_two_roots(tmp_path)
    captured: dict[str, object] = {}

    class _SpyWatcher:
        backend = "polling"

        def __init__(self, cfg, **kwargs) -> None:  # type: ignore[no-untyped-def]
            captured.update(kwargs)

        def run_once(self) -> list[dict[str, object]]:
            return []

    monkeypatch.setattr("design_kb.watcher.LibraryWatcher", _SpyWatcher)
    res = runner.invoke(
        app,
        ["--home", str(home), "watch", "--once", "--root", "r1", "--embed", "--json"],
    )
    assert res.exit_code == 0, res.output
    assert captured["guard"] is True
    assert captured["root_name"] == "r1"
    assert captured["embed"] is True


def test_library_watcher_embed_flag_runs_incrementally(tmp_path: Path) -> None:
    home, _r1, _r2 = _init_two_roots(tmp_path)
    cfg = LibraryConfig.load(home)
    watcher = LibraryWatcher(cfg, root_name="r1", embed=True, guard=True)
    events = watcher.run_once()
    assert any(ev.get("event") == "added" and ev.get("rel_path") == "a.md" for ev in events)
    assert not any(ev.get("rel_path") == "b.md" for ev in events)
    assert any(ev.get("event") == "embedded" and int(ev.get("count", 0)) >= 1 for ev in events)


def test_agents_and_readme_python_imports_resolve() -> None:
    fence_re = re.compile(r"```(?:python|py)\s*\n(.*?)```", re.DOTALL)
    broken: list[str] = []
    for name in ("AGENTS.md", "README.md", "README_zh.md"):
        path = ROOT / name
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        for match in fence_re.finditer(text):
            code = match.group(1)
            if "design_kb" not in code:
                continue
            tree = ast.parse(code)
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("design_kb"):
                    mod = importlib.import_module(node.module)
                    for alias in node.names:
                        if alias.name != "*" and not hasattr(mod, alias.name):
                            broken.append(f"{name}: from {node.module} import {alias.name}")
    assert not broken, "\n".join(broken)


def test_cli_analyze_does_not_require_click(tmp_path: Path) -> None:
    analyze_py = ROOT / "src" / "design_kb" / "cli" / "analyze.py"
    source = analyze_py.read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert all(alias.name.split(".")[0] != "click" for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert (node.module or "").split(".")[0] != "click"

    home = tmp_path / "lib"
    assert runner.invoke(app, ["--home", str(home), "init"]).exit_code == 0
    res = runner.invoke(
        app,
        ["--home", str(home), "analyze", "run", "worked_case", "--template", "wilkinson_power_divider", "--json"],
    )
    assert res.exit_code == 0, res.output
