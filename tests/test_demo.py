"""The demo end to end: sample files, library creation, and smoke retrieval."""

from __future__ import annotations

from pathlib import Path

from typer.testing import CliRunner

from design_kb.cli import app
from design_kb.config import LibraryConfig
from design_kb.demo import run_demo


def test_demo_runs_and_passes_smoke_checks(tmp_path: Path) -> None:
    folder = tmp_path / "demo-src"
    home = tmp_path / "demo-lib"
    cfg = LibraryConfig.load(home)
    result = run_demo(cfg, folder, k=5, min_recall=0.9)
    assert result["passed"] is True
    assert result["files_written"] > 0
    assert result["evaluation"]["recall_at_k"] is not None
    assert result["evaluation"]["recall_at_k"] >= 0.9


def test_demo_cli_json(tmp_path: Path) -> None:
    runner = CliRunner()
    res = runner.invoke(
        app,
        ["demo", "--folder", str(tmp_path / "d"), "--library", str(tmp_path / "lib"), "--json"],
    )
    assert res.exit_code == 0, res.output
    assert '"passed": true' in res.output.lower()
