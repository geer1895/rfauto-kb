"""Repository-level RFAuto family boundary, packaging, and hygiene checks."""

from __future__ import annotations

import ast
import re
import tomllib
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src" / "design_kb"

_PYPI_RE = re.compile(r"pip\s+install\s+[\"']?design-kb\b", re.IGNORECASE)
_BANNED_WORDS = ("赋能", "一站式", "全链路", "无缝衔接")
_BANNED_WORDS_EN = re.compile(r"\b(Empower|Empowering|Seamless|Seamlessly|All-in-one)\b", re.IGNORECASE)
_CDN_RE = re.compile(r"""(?:src|href)\s*=\s*["']?\s*(?:https?:)?//""", re.IGNORECASE)


def test_zero_rfauto_imports_in_package() -> None:
    offenders: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "rfauto" or alias.name.startswith("rfauto."):
                        offenders.append(f"{path.relative_to(ROOT)}:{node.lineno}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                if node.module == "rfauto" or node.module.startswith("rfauto."):
                    offenders.append(f"{path.relative_to(ROOT)}:{node.lineno}: from {node.module}")
    assert not offenders, "forbidden rfauto imports:\n" + "\n".join(offenders)


def test_pyproject_is_valid_toml_and_exports_family_entry_points() -> None:
    raw = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    parsed = tomllib.loads(raw)
    assert parsed["project"]["name"] == "design-kb"
    assert parsed["project"]["license"] == "Apache-2.0"
    eps = parsed["project"]["entry-points"]
    assert eps["rfauto.hooks"]["kb"] == "design_kb.plugins.rfauto:rfauto_kb_hook"
    assert eps["rfauto.candidate_gates"]["rfauto_kb"] == "design_kb.plugins.rfauto:rfauto_kb_gate"
    assert "urls" in parsed["project"]
    sdist_inc = set(parsed["tool"]["hatch"]["build"]["targets"]["sdist"]["include"])
    for req in ("src", "tests", "docs", "examples", "assets", "skills", "README_zh.md", "AGENTS.md"):
        assert req in sdist_inc, f"missing from sdist.include: {req}"


def test_skills_mirror_is_identical() -> None:
    primary = ROOT / "skills" / "rfauto-kb" / "SKILL.md"
    mirror = ROOT / ".agents" / "skills" / "rfauto-kb" / "SKILL.md"
    assert primary.is_file(), "skills/rfauto-kb/SKILL.md missing"
    assert mirror.is_file(), ".agents/skills/rfauto-kb/SKILL.md missing"
    assert primary.read_text(encoding="utf-8") == mirror.read_text(encoding="utf-8")


def test_assets_svgs_present_and_valid_xml() -> None:
    expected = {
        "rfauto-ecosystem-dark.svg",
        "rfauto-ecosystem-light.svg",
        "rfauto-ecosystem-zh-dark.svg",
        "rfauto-ecosystem-zh-light.svg",
    }
    assets_dir = ROOT / "assets"
    found = {p.name for p in assets_dir.glob("*.svg")}
    assert expected <= found, f"missing SVGs: {expected - found}"
    for name in sorted(expected):
        ET.parse(assets_dir / name)


def test_no_pypi_install_strings_or_banned_words_in_public_docs() -> None:
    targets = [ROOT / "README.md", ROOT / "README_zh.md", ROOT / "AGENTS.md", *sorted((ROOT / "docs").glob("*.md"))]
    offenders: list[str] = []
    for path in targets:
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        if _PYPI_RE.search(text):
            offenders.append(f"{path.relative_to(ROOT)}: PyPI install command")
        for word in _BANNED_WORDS:
            if word in text:
                offenders.append(f"{path.relative_to(ROOT)}: banned word {word!r}")
        m = _BANNED_WORDS_EN.search(text)
        if m:
            offenders.append(f"{path.relative_to(ROOT)}: banned word {m.group(0)!r}")
    assert not offenders, "\n".join(offenders)


def test_web_static_has_zero_cdn_references() -> None:
    static_dir = SRC / "web_static"
    if not static_dir.is_dir():
        return
    offenders: list[str] = []
    for path in sorted(static_dir.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in (".html", ".css", ".js", ".mjs", ".svg"):
            continue
        text = path.read_text(encoding="utf-8")
        if _CDN_RE.search(text):
            offenders.append(str(path.relative_to(ROOT)))
    assert not offenders, f"CDN references found in: {offenders}"


def test_docs_and_governance_files_encoding_hygiene() -> None:
    targets = [
        ROOT / "README.md", ROOT / "README_zh.md", ROOT / "AGENTS.md",
        ROOT / "CONTRIBUTING.md", ROOT / "SECURITY.md", ROOT / "THIRD_PARTY_LICENSES.md",
        ROOT / "CHANGELOG.md", ROOT / "pyproject.toml",
        ROOT / ".github" / "workflows" / "ci.yml",
        ROOT / "skills" / "rfauto-kb" / "SKILL.md",
        ROOT / ".agents" / "skills" / "rfauto-kb" / "SKILL.md",
        *sorted((ROOT / "docs").glob("*.md")),
    ]
    bad: list[str] = []
    for path in targets:
        if not path.is_file():
            continue
        raw = path.read_bytes()
        rel = str(path.relative_to(ROOT))
        if raw.startswith(b"\xef\xbb\xbf"):
            bad.append(f"{rel}: UTF-8 BOM")
        if b"\r\n" in raw or b"\r" in raw:
            bad.append(f"{rel}: non-LF line ending")
        text = raw.decode("utf-8")
        if "\ufffd" in text:
            bad.append(f"{rel}: replacement char U+FFFD")
        if text and not text.endswith("\n"):
            bad.append(f"{rel}: missing trailing LF")
        for lineno, line in enumerate(text.splitlines(), 1):
            if line.endswith((" ", "\t")):
                bad.append(f"{rel}:{lineno}: trailing whitespace")
                break
            if any(ord(ch) < 32 and ch != "\t" for ch in line):
                bad.append(f"{rel}:{lineno}: control character")
                break
    assert not bad, "\n".join(bad)
