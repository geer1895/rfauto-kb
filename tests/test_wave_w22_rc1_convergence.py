"""Wave W22 (Q6 Convergence) RC1 guard tests for rfauto-kb 3.0.0rc1 (Contract C-300KB-RC1).

Verifies:
1. Version ``3.0.0rc1`` across ``__init__.py`` and ``pyproject.toml``.
2. Locked invariants: ``SCHEMA_VERSION == 15``, mandatory core deps strictly 2
   (``typer``, ``pyyaml``), and MCP 3-way parity (``56 == 56 == 56``).
3. All 8 refreshed ``assets/*.svg`` files exist, parse as valid XML, contain
   zero external URLs, and the 4 ecosystem SVGs match the exact §30 SHA-256s.
4. Dual ``SKILL.md`` mirrors are byte-identical.
5. ``docs/privacy.md`` covers the ``.rfkb-pack v4`` security whitepaper, and
   ``docs/TECHNICAL_OVERVIEW{,_zh}.md`` reflect ``Schema v15`` & ``Loop Bench v8.0``
   with zero banned terms or Windows drive-letter literals.
"""

from __future__ import annotations

import hashlib
import re
import tomllib
import xml.etree.ElementTree as ET
from pathlib import Path

from design_kb import __version__, mcp_content, orchestrator
from design_kb.mcp_server import build_server
from design_kb.store import SCHEMA_VERSION

REPO_ROOT = Path(__file__).resolve().parent.parent

_EXPECTED_ECOSYSTEM_SHA256 = {
    "rfauto-ecosystem-light.svg": "a444035ce98604921ec73c6a322337ad3b103d634f9bede500f37bbef2bcfa48",
    "rfauto-ecosystem-dark.svg": "3a846cf61896b6fa5dd6c678473c70e9035b153cba5d71eef2b56116aee9831d",
    "rfauto-ecosystem-zh-light.svg": "d597e5cf7cb97fa3e1f034f60e6e9fc3ed9693e27b4f5f1a6274822e5860cbc9",
    "rfauto-ecosystem-zh-dark.svg": "e68517bda6987bc58db2a5fedc482ac5c80a8793bcbf6ac783e804feb1e2b9f8",
}
_EXPECTED_ARCH_SVGS = (
    "kb-architecture-light.svg",
    "kb-architecture-dark.svg",
    "kb-architecture-zh-light.svg",
    "kb-architecture-zh-dark.svg",
)


def test_w22_rc1_version_schema_deps_and_mcp_parity() -> None:
    assert __version__ == "3.0.0rc1"
    assert SCHEMA_VERSION == 15
    parsed = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert parsed["project"]["version"] == "3.0.0rc1"
    deps = parsed["project"]["dependencies"]
    assert len(deps) == 2
    assert {d.split(">=")[0].split("<")[0].strip().lower() for d in deps} == {"typer", "pyyaml"}

    srv = build_server()
    t_srv = {t.name for t in srv._tool_manager.list_tools()}
    assert len(t_srv) == len(mcp_content.TOOL_META) == len(orchestrator._EXPLICIT_TOOL_CATEGORIES) == 56
    assert t_srv == set(mcp_content.TOOL_META.keys()) == set(orchestrator._EXPLICIT_TOOL_CATEGORIES.keys())


def test_w22_eight_svgs_valid_zero_ext_urls_and_exact_sha256() -> None:
    assets_dir = REPO_ROOT / "assets"
    for name, expected_sha in _EXPECTED_ECOSYSTEM_SHA256.items():
        p = assets_dir / name
        assert p.is_file(), f"missing {name}"
        raw = p.read_bytes()
        assert hashlib.sha256(raw).hexdigest() == expected_sha, f"SHA-256 mismatch for {name}"
        txt = raw.decode("utf-8")
        cleaned = txt.replace('xmlns="http://www.w3.org/2000/svg"', "")
        assert "http://" not in cleaned and "https://" not in cleaned
        ET.fromstring(txt)

    for name in _EXPECTED_ARCH_SVGS:
        p = assets_dir / name
        assert p.is_file(), f"missing {name}"
        txt = p.read_text(encoding="utf-8")
        cleaned = txt.replace('xmlns="http://www.w3.org/2000/svg"', "")
        assert "http://" not in cleaned and "https://" not in cleaned
        ET.fromstring(txt)


def test_w22_docs_skill_mirrors_whitepaper_and_hygiene() -> None:
    s1 = (REPO_ROOT / "skills" / "rfauto-kb" / "SKILL.md").read_bytes()
    s2 = (REPO_ROOT / ".agents" / "skills" / "rfauto-kb" / "SKILL.md").read_bytes()
    assert s1 == s2

    privacy_txt = (REPO_ROOT / "docs" / "privacy.md").read_text(encoding="utf-8")
    for token in (
        ".rfkb-pack v4",
        "k_min >= 5",
        "PrivacyBudgetLedger",
        "Ed25519",
        "zip-slip",
        "roots.nda = 1",
        "0 bytes written",
    ):
        assert token in privacy_txt, f"missing {token!r} in docs/privacy.md"

    drive_re = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:\\")
    for rel in (
        "docs/TECHNICAL_OVERVIEW.md",
        "docs/TECHNICAL_OVERVIEW_zh.md",
        "docs/architecture.md",
        "docs/privacy.md",
        "AGENTS.md",
        "README.md",
        "README_zh.md",
        "llms.txt",
    ):
        txt = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert "oscilloscope" not in txt.lower(), f"banned term in {rel}"
        assert "热图" not in txt, f"banned term in {rel}"
        assert drive_re.search(txt) is None, f"Windows drive literal in {rel}"

    for rel in ("docs/TECHNICAL_OVERVIEW.md", "docs/TECHNICAL_OVERVIEW_zh.md"):
        txt = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert "Schema v15" in txt and "Loop Bench v8.0" in txt and "v3.0.0rc1" in txt
