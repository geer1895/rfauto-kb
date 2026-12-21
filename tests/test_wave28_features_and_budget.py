"""Tests for Wave 28C: 24 feature flags, attached_libraries config, mcp_budget, and 43 MCP tools."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from unittest.mock import patch

import pytest

from design_kb.config import AttachedLibraryConfig, LibraryConfig
from design_kb.contracts import AssetDraft, FileRecord
from design_kb.features import (
    BUILTIN_FEATURES,
    FEATURE_BY_ID,
    _extra_available,
    list_features,
)
from design_kb.mcp_budget import apply_token_budget, estimate_tokens
from design_kb.mcp_content import TOOL_META
from design_kb.mcp_server import COMPACT_TOOLS, build_server
from design_kb.store import Store


def _unwrap_tool_result(result):
    if isinstance(result, dict):
        return result
    if isinstance(result, tuple) and len(result) == 2 and isinstance(result[1], dict):
        return result[1]
    if hasattr(result, "structured_content") and result.structured_content is not None:
        return result.structured_content
    if isinstance(result, list) and result and hasattr(result[0], "text"):
        return json.loads(result[0].text)
    raise AssertionError(f"unexpected tool result shape: {type(result)!r}")


# ------------------------------------------------------------ feature flags
def test_wave28_features_24_total_and_duckdb_extra() -> None:
    assert len(BUILTIN_FEATURES) == 24
    assert len(FEATURE_BY_ID) == 24

    default_on = {s.feature_id for s in BUILTIN_FEATURES if s.default_enabled}
    default_off = {s.feature_id for s in BUILTIN_FEATURES if not s.default_enabled}
    assert len(default_on) == 14
    assert len(default_off) == 10

    assert {
        "formula_normalizer",
        "robustness_atlas",
        "sparam_hygiene",
        "mcp_token_budget",
    }.issubset(default_on)
    assert {
        "multi_lib_federation",
        "duckdb_analytics",
    }.issubset(default_off)

    assert FEATURE_BY_ID["duckdb_analytics"].requires_extras == ("duckdb",)
    with patch("design_kb.features._has_module", side_effect=lambda mod: mod == "duckdb"):
        assert _extra_available("duckdb") is True
    with patch("design_kb.features._has_module", return_value=False):
        assert _extra_available("duckdb") is False

    items = list_features(env={})
    by_id = {item["feature_id"]: item for item in items}
    assert by_id["duckdb_analytics"]["category"] == "performance"
    assert by_id["multi_lib_federation"]["category"] == "federation"
    assert by_id["mcp_token_budget"]["default_enabled"] is True


# ------------------------------------------------------------ config roundtrip
def test_attached_libraries_roundtrip_preserves_onnx_provider(tmp_path: Path) -> None:
    home = tmp_path / "lib"
    cfg = LibraryConfig(home=home)
    cfg.models.onnx_provider = "dml"
    cfg.models.vector_encoder = "local-bge"
    cfg.attached_libraries = [
        AttachedLibraryConfig(name="peer_a", path=tmp_path / "peer_a", allow_nda=False, enabled=True),
        AttachedLibraryConfig(name="peer_b", path=tmp_path / "peer_b", allow_nda=True, enabled=False),
    ]
    cfg.save()

    text = cfg.path.read_text(encoding="utf-8")
    assert "[[attached_libraries]]" in text
    assert 'onnx_provider = "dml"' in text

    reloaded = LibraryConfig.load(home)
    assert reloaded.models.onnx_provider == "dml"
    assert reloaded.models.vector_encoder == "local-bge"
    assert len(reloaded.attached_libraries) == 2

    a, b = reloaded.attached_libraries
    assert a.to_dict() == {
        "name": "peer_a",
        "path": str(tmp_path / "peer_a"),
        "allow_nda": False,
        "enabled": True,
    }
    assert b.to_dict() == {
        "name": "peer_b",
        "path": str(tmp_path / "peer_b"),
        "allow_nda": True,
        "enabled": False,
    }

    bad_home = tmp_path / "bad_attached"
    bad_home.mkdir()
    (bad_home / "dkb.toml").write_text(
        '[[attached_libraries]]\nname = "x"\npath = "y"\nallow_nda = "nope"\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="allow_nda"):
        LibraryConfig.load(bad_home)


# ------------------------------------------------------------ mcp_budget
def test_estimate_tokens_cjk_vs_ascii() -> None:
    assert estimate_tokens("") == 0
    assert estimate_tokens(None) == 0
    assert estimate_tokens("a") == 1

    ascii_text = "a" * 120
    cjk_text = "微" * 120
    ascii_tok = estimate_tokens(ascii_text)
    cjk_tok = estimate_tokens(cjk_text)
    assert ascii_tok == 30
    assert cjk_tok == 80
    assert cjk_tok > ascii_tok

    assert estimate_tokens({"ok": True, "msg": "hello"}) >= 1


def test_apply_token_budget_noop_and_truncation() -> None:
    small = {"ok": True, "total": 1, "hits": [{"asset_id": "a1", "title": "Patch", "snippet": "short"}]}
    assert apply_token_budget(small, max_tokens=None) is small
    assert apply_token_budget(small, max_tokens=0) is small
    assert apply_token_budget(small, max_tokens=-5) is small
    assert apply_token_budget(small, max_tokens=500) is small
    assert "_budget" not in small

    long_text = "Microstrip patch antenna design notes. " * 25
    large = {
        "ok": True,
        "total": 12,
        "derived": True,
        "not_a_solver_result": True,
        "error": None,
        "asset_id": "root-asset",
        "title": "Summary",
        "files": [{"root": "r1", "rel_path": "docs/note.md"}],
        "citations": [{"asset_id": "c1", "quote": "S11 <= -15 dB at 2.4 GHz"}],
        "hits": [
            {
                "asset_id": f"h{i}",
                "title": f"Hit {i}",
                "snippet": long_text,
                "body": long_text,
            }
            for i in range(12)
        ],
    }

    compacted = apply_token_budget(large, max_tokens=300, cursor=0)
    # Original input must not be mutated.
    assert len(large["hits"]) == 12
    assert "_budget" not in large

    # Required schema keys and citations are preserved.
    for key in ("ok", "total", "derived", "not_a_solver_result", "error", "asset_id", "title", "files"):
        assert key in compacted and compacted[key] == large[key]
    assert compacted["citations"] == large["citations"]

    # Long text fields are trimmed <= 240 chars.
    assert compacted["hits"]
    assert len(compacted["hits"][0]["snippet"]) <= 240
    assert compacted["hits"][0]["snippet"].endswith("…")

    budget = compacted["_budget"]
    assert budget["max_tokens"] == 300
    assert budget["truncated"] is True
    assert budget["cursor"] == 0
    assert budget["omitted_items"] > 0
    assert budget["next_cursor"] == len(compacted["hits"])
    assert budget["estimated_tokens"] <= 300

    # Cursor pagination advances past the first page.
    page2 = apply_token_budget(large, max_tokens=300, cursor=budget["next_cursor"])
    assert page2["_budget"]["cursor"] == budget["next_cursor"]
    assert page2["hits"][0]["asset_id"] == f"h{budget['next_cursor']}"


# ------------------------------------------------------------ MCP surface
def test_mcp_server_43_full_7_compact_and_budget(tmp_path: Path) -> None:
    home = tmp_path / "lib"
    home.mkdir()
    root_dir = tmp_path / "docs"
    root_dir.mkdir()
    store = Store.open(home / "dkb.sqlite3")
    try:
        note_path = root_dir / "notes.md"
        note_path.write_text("# Patch antenna notes\n", encoding="utf-8")
        store.upsert_root("r1", "docs", str(root_dir), False, {})
        file_id = store.upsert_file(
            FileRecord(
                path=note_path,
                rel_path="notes.md",
                name="notes.md",
                ext="md",
                size=1000,
                mtime_ns=1_000_000_000,
                content_sha256="sha-wave28",
                root_id="r1",
                root_path=root_dir,
            )
        )
        drafts = [
            AssetDraft(
                kind="section",
                title=f"Patch Antenna Section {i}",
                locator=f"s{i}",
                text=(
                    f"Microstrip patch antenna resonance at 2.4 GHz iteration {i}. "
                    + "Detailed EM parameter tuning discussion and return loss measurements. " * 20
                ),
            )
            for i in range(15)
        ]
        store.replace_assets(
            file_id,
            drafts,
            content_sha256="sha-wave28",
            connector_id="md",
            connector_version="1",
        )
        store.commit()
    finally:
        store.close()

    async def exercise() -> None:
        compact = build_server(home, profile="compact")
        compact_tools = {t.name for t in await compact.list_tools()}
        assert len(compact_tools) == 7
        assert compact_tools == COMPACT_TOOLS
        tool_re = re.compile(r"\bdkb_[a-z_]+\b")
        for name in tool_re.findall(compact.instructions):
            assert name in COMPACT_TOOLS, f"compact instructions leaked {name}"

        full = build_server(home, profile="full")
        full_tools = {t.name for t in await full.list_tools()}
        assert len(full_tools) == 43
        assert full_tools == set(TOOL_META)
        assert {"dkb_robustness", "dkb_sparam_hygiene"}.issubset(full_tools)
        assert "dkb_robustness" in full.instructions
        assert "dkb_sparam_hygiene" in full.instructions

        # max_tokens compacts oversized dkb_search payloads.
        res = _unwrap_tool_result(
            await full.call_tool(
                "dkb_search",
                {"query": "patch antenna", "limit": 15, "max_tokens": 250},
            )
        )
        assert res["total"] >= 10
        assert "_budget" in res
        assert res["_budget"]["truncated"] is True
        assert res["_budget"]["omitted_items"] > 0
        assert res["_budget"]["next_cursor"] is not None
        assert res["_budget"]["estimated_tokens"] <= 250
        assert len(res["hits"]) < 15

        # max_tokens=None returns uncompacted payload without _budget.
        full_res = _unwrap_tool_result(
            await full.call_tool(
                "dkb_search",
                {"query": "patch antenna", "limit": 15},
            )
        )
        assert "_budget" not in full_res
        assert len(full_res["hits"]) >= 10

    asyncio.run(exercise())
