from __future__ import annotations

import json
import subprocess
from pathlib import Path

from design_kb.contract_bridge import (
    audit_touchstone,
    filter_verified_assets,
    is_contract_verified,
)


def test_audit_touchstone_missing_file_returns_unverified(tmp_path: Path) -> None:
    res = audit_touchstone(tmp_path / "missing.s2p", allow_cli_fallback=False)
    assert res["available"] is False
    assert res["physics_verified"] is None


def test_audit_touchstone_cli_fallback(monkeypatch, tmp_path: Path) -> None:
    s2p = tmp_path / "sample.s2p"
    s2p.write_text("# GHz S RI R 50\n1.0 0.1 0.0 0.9 0.0 0.9 0.0 0.1 0.0\n", encoding="utf-8")

    import design_kb.contract_bridge as bridge

    monkeypatch.setattr(bridge, "_try_in_process_touchstone", lambda *a, **kw: None)
    monkeypatch.setattr(bridge.shutil, "which", lambda name: "/usr/bin/rfauto-contract")

    def fake_run(cmd, **kwargs):
        assert cmd[1] == "diagnose" and "--json" in cmd
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout=json.dumps({
                "overall_status": "FAIL",
                "forensics_clean": False,
                "results": [{"check_id": "passivity", "status": "FAIL"}],
                "metadata": {"root_causes": ["non-passive S-matrix"]},
            }),
            stderr="",
        )

    monkeypatch.setattr(bridge.subprocess, "run", fake_run)
    res = audit_touchstone(s2p)
    assert res["available"] is True
    assert res["physics_verified"] is False
    assert res["source"] == "cli"
    assert res["failed_checks"] == ["passivity"]


def test_filter_verified_assets_excludes_only_false_by_default() -> None:
    items = [
        {"id": "ok", "fields": {"contract_audit": {"physics_verified": True}}},
        {"id": "legacy", "fields": {}},
        {"id": "bad", "fields": {"contract_audit": {"physics_verified": False}}},
    ]
    assert [x["id"] for x in filter_verified_assets(items)] == ["ok", "legacy"]
    assert [x["id"] for x in filter_verified_assets(items, require_verified=True)] == ["ok"]
    assert [x["id"] for x in filter_verified_assets(items, include_unverified=True)] == [
        "ok", "legacy", "bad"
    ]
    assert is_contract_verified(items[0]) is True
    assert is_contract_verified(items[1]) is None
    assert is_contract_verified(items[2]) is False


def test_extract_summary_prefers_rule_id_over_check_id_and_name() -> None:
    from design_kb.contract_bridge import _extract_summary

    summary = _extract_summary(
        {
            "overall_status": "FAIL",
            "forensics_clean": False,
            "results": [
                {"rule_id": "RF-PASS-01", "check_id": "legacy_id", "name": "Legacy", "status": "FAIL"},
                {"check_id": "reciprocity", "name": "Reciprocity", "status": "FAIL"},
                {"name": "causality", "status": "FAIL"},
                {"status": "FAIL"},
                {"rule_id": "RF-OK-01", "status": "PASS"},
            ],
        }
    )
    assert summary["failed_checks"] == ["RF-PASS-01", "reciprocity", "causality", "unknown"]
