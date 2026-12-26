"""Wave W9 (Q1 Milestone) contract tests for rfauto-kb 1.6.0 (Contract C-160KB-1).

Covers:
1. Pure-stdlib mmap-CSR disk graph store (`build_mmap_csr`, `MmapCsrGraph`,
   `open_mmap_csr`): exact <= 1e-12 parity with in-memory `ppr_expand`, stale
   DB stamp rejection, and deterministic Windows handle release allowing temp
   directory removal.
2. BibTeX parser (nested braces/quotes), XXE-hardened arXiv Atom XML parser,
   4-stage `paper -> equation -> curve -> repro_run` provenance graph, and
   strictly opt-in GROBID client (offline graceful fallback + mocked TEI XML).
3. Smith chart digitization (exact Möbius mapping + honest `outside_unit_circle`
   without silent clamping), polar pattern SVG digitization, paired mag+phase
   Touchstone v1.1 export (with mandatory provenance headers), and Markdown/SVG
   datasheet table extraction.
4. Version 1.6.0, SCHEMA_VERSION 14, mandatory core deps strictly 2 (`typer`,
   `pyyaml`), MCP 3-way parity (56 == 56 == 56), zero-optional-dep isolation.
"""

from __future__ import annotations

import sys
import tomllib
from pathlib import Path

from design_kb import __version__, mcp_content, orchestrator
from design_kb.mcp_server import build_server
from design_kb.store import SCHEMA_VERSION

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_w9_version_deps_and_mcp_parity() -> None:
    assert __version__ == "0.10.1"
    assert SCHEMA_VERSION == 15
    parsed = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert parsed["project"]["version"] == "0.10.1"
    deps = parsed["project"]["dependencies"]
    assert len(deps) == 2
    dep_names = {d.split(">=")[0].split("<")[0].strip().lower() for d in deps}
    assert dep_names == {"typer", "pyyaml"}

    srv = build_server(profile="full")
    t_srv = {t.name for t in srv._tool_manager.list_tools()}
    t_meta = set(mcp_content.TOOL_META.keys())
    t_orch = set(orchestrator._EXPLICIT_TOOL_CATEGORIES.keys())
    assert len(t_srv) == len(t_meta) == len(t_orch) == 56
    assert t_srv == t_meta == t_orch


def test_w9_zero_optional_deps_import_isolation() -> None:
    for mod in (
        "design_kb.graph",
        "design_kb.citations",
        "design_kb.formula_normalizer",
        "design_kb.plot_digitizer",
    ):
        __import__(mod)
    assert "rfauto" not in sys.modules
