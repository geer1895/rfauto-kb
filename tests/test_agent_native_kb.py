"""Regression tests for Operation Agent-Native Polish (rfauto-kb v0.6.0)."""

from __future__ import annotations

import re
import subprocess
import sys
import tomllib
from pathlib import Path

from typer.testing import CliRunner

from design_kb.cli import app
from design_kb.compat import _OPTIONAL_PY_MODULES
from design_kb.features import _EXTRA_MODULES, BUILTIN_FEATURES

_ROOT = Path(__file__).resolve().parent.parent


def test_python_m_design_kb_help() -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "design_kb", "--help"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "design-kb" in proc.stdout.lower()


def test_scan_uninitialized_home_exits_2_without_creating_db(tmp_path: Path) -> None:
    uninit = tmp_path / "fresh_uninitialized"
    runner = CliRunner()
    res = runner.invoke(app, ["--home", str(uninit), "scan"])
    assert res.exit_code == 2
    assert not (uninit / "dkb.sqlite3").exists()
    assert "no initialized library" in (res.output or "").lower()


def test_no_dead_duckdb_analytics_metadata() -> None:
    pp = tomllib.loads((_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert "analytics" not in pp["project"]["optional-dependencies"]
    assert pp["project"]["dependencies"] == ["typer>=0.12", "pyyaml>=6.0"]
    assert "duckdb" not in _OPTIONAL_PY_MODULES
    assert "duckdb" not in _EXTRA_MODULES
    for name in ("README.md", "README_zh.md"):
        txt = (_ROOT / name).read_text(encoding="utf-8").lower()
        assert "duckdb" not in txt, f"stale duckdb reference in {name}"
        assert "[analytics]" not in txt, f"stale [analytics] reference in {name}"
        assert "schema v11" not in txt, f"stale Schema v11 reference in {name}"
        assert "54 full" not in txt and "full 54" not in txt, f"stale 54-tool count in {name}"


def test_readme_feature_flags_match_builtin_features() -> None:
    expected = {spec.feature_id: spec.default_enabled for spec in BUILTIN_FEATURES}
    assert len(expected) == 30
    assert sum(expected.values()) == 20
    assert sum(not v for v in expected.values()) == 10

    row_re = re.compile(r"^\|\s*`([a-z0-9_]+)`\s*\|\s*[a-z_]+\s*\|\s*(\*\*ON\*\*|OFF|\*\*开启\*\*|关闭)\s*\|")
    for fname, on_tok in (("README.md", "**ON**"), ("README_zh.md", "**开启**")):
        found: dict[str, bool] = {}
        for line in (_ROOT / fname).read_text(encoding="utf-8").splitlines():
            m = row_re.match(line.strip())
            if m:
                found[m.group(1)] = m.group(2) == on_tok
        assert found == expected, f"feature flag table mismatch in {fname}"


def test_agents_md_and_skill_mirrors_clean() -> None:
    skill_a = (_ROOT / "skills" / "rfauto-kb" / "SKILL.md").read_bytes()
    skill_b = (_ROOT / ".agents" / "skills" / "rfauto-kb" / "SKILL.md").read_bytes()
    assert skill_a == skill_b

    agents = (_ROOT / "AGENTS.md").read_text(encoding="utf-8")
    in_bash = False
    dim_lines = 0
    for line in agents.splitlines():
        s = line.strip()
        if s.startswith("```bash"):
            in_bash = True
            continue
        if in_bash and s == "```":
            in_bash = False
            continue
        if in_bash:
            assert not s.startswith("- `"), f"markdown bullet inside bash block: {line}"
            if "dimensionless " in s:
                dim_lines += 1
    assert dim_lines == 1, f"expected 1 dimensionless line in AGENTS.md bash block, got {dim_lines}"
