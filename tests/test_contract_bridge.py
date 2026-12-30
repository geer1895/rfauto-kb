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


def test_c3_adversarial_22_cases_zero_overrides(monkeypatch, tmp_path: Path) -> None:
    """C3 regression: declared booleans never override failed/OOS/malformed evidence (0/22)."""
    import design_kb.contract_bridge as bridge
    from design_kb.contract_bridge import _extract_summary, resolve_contract_credibility

    # Each entry: (case_id, report_dict, expected_pv, expected_signoff_not_true)
    adversarial_cases = [
        # Case I family: top-level physics_verified=True overriding malformed/incomplete cred
        (
            "I1_malformed_str",
            {"overall_status": "PASS", "forensics_clean": True, "physics_verified": True, "metadata": {"credibility_states": "oops"}},
            None,
        ),
        (
            "I2_malformed_list",
            {"overall_status": "PASS", "forensics_clean": True, "physics_verified": True, "metadata": {"credibility_states": ["bad"]}},
            None,
        ),
        (
            "I3_malformed_int",
            {"overall_status": "PASS", "forensics_clean": True, "physics_verified": True, "metadata": {"credibility_states": 1}},
            None,
        ),
        (
            "I4_missing_cred_pv",
            {"overall_status": "PASS", "forensics_clean": True, "physics_verified": True, "metadata": {"credibility_states": {"signoff_eligible": True}}},
            None,
        ),
        (
            "I5_non_bool_cred_pv",
            {"overall_status": "PASS", "forensics_clean": True, "physics_verified": True, "metadata": {"credibility_states": {"physics_verified": "true", "signoff_eligible": True}}},
            None,
        ),
        # Case J family: physics_verified=True alongside passivity/reciprocity/forensics failure
        (
            "J1_passivity_fail_result",
            {"overall_status": "PASS", "forensics_clean": True, "physics_verified": True, "metadata": {"credibility_states": {"physics_verified": True, "signoff_eligible": True}}, "results": [{"rule_id": "checks.forensics.passivity", "status": "FAIL"}]},
            False,
        ),
        (
            "J2_top_passivity_ok_false",
            {"overall_status": "PASS", "forensics_clean": True, "physics_verified": True, "passivity_ok": False, "metadata": {"credibility_states": {"physics_verified": True, "signoff_eligible": True}}},
            False,
        ),
        (
            "J3_reciprocity_fail_result",
            {"overall_status": "PASS", "forensics_clean": True, "physics_verified": True, "metadata": {"credibility_states": {"physics_verified": True, "signoff_eligible": True}}, "results": [{"rule_id": "checks.forensics.reciprocity", "status": "FAIL"}]},
            False,
        ),
        (
            "J4_sticky_passivity_fail_then_pass",
            {"overall_status": "PASS", "forensics_clean": True, "metadata": {"credibility_states": {"physics_verified": True, "signoff_eligible": True}}, "results": [{"rule_id": "checks.forensics.passivity", "status": "FAIL"}, {"rule_id": "checks.forensics.intergrid_passivity", "status": "PASS"}]},
            False,
        ),
        (
            "J5_forensics_clean_false",
            {"overall_status": "PASS", "forensics_clean": False, "physics_verified": True, "metadata": {"credibility_states": {"physics_verified": True, "signoff_eligible": True}}},
            False,
        ),
        (
            "J6_intergrid_fail",
            {"overall_status": "PASS", "forensics_clean": True, "metadata": {"credibility_states": {"physics_verified": True, "signoff_eligible": True}}, "results": [{"rule_id": "checks.forensics.intergrid_passivity", "status": "FAIL"}]},
            False,
        ),
        (
            "J7_causality_hard_violation",
            {"overall_status": "PASS", "forensics_clean": True, "metadata": {"credibility_states": {"physics_verified": True, "signoff_eligible": True}}, "results": [{"rule_id": "checks.forensics.causality", "status": "HARD_VIOLATION"}]},
            False,
        ),
        (
            "J8_exit_code_2",
            {"overall_status": "PASS", "exit_code": 2, "forensics_clean": True, "metadata": {"credibility_states": {"physics_verified": True, "signoff_eligible": True}}},
            False,
        ),
        (
            "J9_overall_hard_violation",
            {"overall_status": "HARD_VIOLATION", "forensics_clean": True, "physics_verified": True, "metadata": {"credibility_states": {"physics_verified": True, "signoff_eligible": True}}},
            False,
        ),
        # Case P family: self-consistent forged credibility_states vs FAIL / OOS
        (
            "P1_forged_cred_overall_fail",
            {"overall_status": "FAIL", "forensics_clean": True, "metadata": {"credibility_states": {"physics_verified": True, "signoff_eligible": True, "spec_satisfied": True}}},
            False,
        ),
        (
            "P2_forged_cred_signoff_with_result_fail",
            {"overall_status": "PASS", "forensics_clean": True, "metadata": {"credibility_states": {"physics_verified": True, "signoff_eligible": True}}, "results": [{"rule_id": "spec.s11_max_db", "status": "FAIL"}]},
            False,
        ),
        (
            "P3_forged_cred_spec_sat_with_result_fail",
            {"overall_status": "FAIL", "forensics_clean": True, "metadata": {"credibility_states": {"physics_verified": True, "spec_satisfied": True, "signoff_eligible": False}}, "results": [{"rule_id": "spec.s11_max_db", "status": "FAIL"}]},
            False,
        ),
        (
            "P4_bare_top_pv_with_overall_fail",
            {"overall_status": "FAIL", "forensics_clean": True, "physics_verified": True},
            False,
        ),
        (
            "P5_bare_top_pv_with_result_fail",
            {"overall_status": "PASS", "forensics_clean": True, "physics_verified": True, "results": [{"rule_id": "spec.s21_min_db", "status": "FAIL"}]},
            False,
        ),
        (
            "P6_forged_cred_overall_oos",
            {"overall_status": "OUT_OF_SCOPE", "forensics_clean": True, "physics_verified": True, "metadata": {"credibility_states": {"physics_verified": True, "signoff_eligible": True}}},
            None,
        ),
        (
            "P7_forged_cred_core_oos",
            {"overall_status": "PASS", "forensics_clean": True, "metadata": {"credibility_states": {"physics_verified": True, "signoff_eligible": True}}, "results": [{"rule_id": "checks.forensics.passivity", "status": "OUT_OF_SCOPE"}]},
            None,
        ),
        (
            "P8_forged_cred_incomplete_details",
            {"overall_status": "PASS", "forensics_clean": True, "metadata": {"credibility_states": {"physics_verified": True, "signoff_eligible": True}}, "results": [{"rule_id": "checks.forensics.passivity", "status": "PASS", "details": {"partial_necessary_condition_only": True}}]},
            None,
        ),
    ]
    assert len(adversarial_cases) == 22

    overrides = 0
    for case_id, rep, expected_pv in adversarial_cases:
        cred = resolve_contract_credibility(rep)
        summary = _extract_summary(rep)
        if cred["physics_verified"] is True or summary["physics_verified"] is True:
            overrides += 1
        assert cred["physics_verified"] is expected_pv, f"{case_id}: {cred}"
        assert summary["physics_verified"] is expected_pv, f"{case_id}: {summary}"
        assert cred["high_cred"] is False, f"{case_id}: high_cred must be False"
        assert summary["high_cred"] is False, f"{case_id}: summary.high_cred must be False"
        assert cred["signoff_eligible"] is not True, f"{case_id}: signoff_eligible must not be True"
        assert summary["signoff_eligible"] is not True, f"{case_id}: summary.signoff_eligible must not be True"
        assert cred["blocking_reasons"], f"{case_id}: blocking_reasons must be populated"
    assert overrides == 0

    # Sticky passivity_ok stays False even when a subsequent rule passes.
    j4 = _extract_summary(adversarial_cases[8][1])
    assert j4["passivity_ok"] is False

    # audit_rfpack blocks optimistic payload physics_verified when overall_status is FAIL or exit_code==2.
    fake_pack = tmp_path / "c3_audit.rfpack.zip"
    fake_pack.write_bytes(b"placeholder")
    monkeypatch.setattr(
        bridge,
        "_run_contract_cli_json",
        lambda *a, **kw: {
            "available": True,
            "exit_code": 1,
            "payload": {
                "ok": True,
                "physics_verified": True,
                "overall_status": "FAIL",
                "contract_report": {"overall_status": None, "forensics_clean": True},
            },
        },
    )
    res_fail = bridge.audit_rfpack(fake_pack)
    assert res_fail["physics_verified"] is False
    assert res_fail["high_cred"] is False
    assert res_fail["blocking_reasons"]

    # Legitimate seven-state spec-fail (honest spec_satisfied=False, signoff_eligible=False) stays intact.
    honest_spec_fail = resolve_contract_credibility({
        "overall_status": "FAIL",
        "exit_code": 1,
        "forensics_clean": True,
        "results": [{"rule_id": "spec.s11_max_db", "status": "FAIL"}],
        "metadata": {
            "credibility_states": {
                "physics_verified": True,
                "spec_satisfied": False,
                "evidence_complete": True,
                "signoff_eligible": False,
                "blocking_reasons": ["spec_failed"],
            }
        },
    })
    assert honest_spec_fail["physics_verified"] is True
    assert honest_spec_fail["spec_satisfied"] is False
    assert honest_spec_fail["signoff_eligible"] is False
    assert honest_spec_fail["high_cred"] is False
    assert honest_spec_fail["blocking_reasons"] == ["spec_failed"]


def test_c3_redteam_four_bypasses_fixed() -> None:
    """Regressions for all 4 C3 bypasses reported by v-redteam (#190)."""
    from design_kb.contract_bridge import _extract_summary, resolve_contract_credibility

    # 1. ERROR status in results[]
    err_rep = {
        "overall_status": "PASS",
        "forensics_clean": True,
        "metadata": {"credibility_states": {"physics_verified": True, "signoff_eligible": True}},
        "results": [{"rule_id": "checks.forensics.passivity", "status": "ERROR"}],
    }
    err_cred = resolve_contract_credibility(err_rep)
    err_sum = _extract_summary(err_rep)
    assert err_cred["physics_verified"] is False
    assert err_cred["signoff_eligible"] is False
    assert err_cred["high_cred"] is False
    assert err_cred["blocking_reasons"]
    assert err_sum["passivity_ok"] is False
    assert "checks.forensics.passivity" in err_sum["failed_checks"]

    # 2. Non-zero (1, 3) and malformed (bool/str) exit_code with optimistic PASS
    for bad_rc, expected_pv in ((1, False), (3, None), (True, None), (False, None), ("bad", None)):
        rc_rep = {
            "overall_status": "PASS",
            "exit_code": bad_rc,
            "forensics_clean": True,
            "metadata": {"credibility_states": {"physics_verified": True, "signoff_eligible": True}},
        }
        rc_cred = resolve_contract_credibility(rc_rep)
        assert rc_cred["physics_verified"] is expected_pv, f"exit_code={bad_rc!r}: {rc_cred}"
        assert rc_cred["signoff_eligible"] is False, f"exit_code={bad_rc!r}: {rc_cred}"
        assert rc_cred["high_cred"] is False, f"exit_code={bad_rc!r}: {rc_cred}"
        assert rc_cred["blocking_reasons"], f"exit_code={bad_rc!r}: {rc_cred}"

    # 3. Malformed results container or non-Mapping entry in results[]
    for bad_results in (["corrupt"], "bad", {"not": "a list"}):
        mr_rep = {
            "overall_status": "PASS",
            "forensics_clean": True,
            "metadata": {"credibility_states": {"physics_verified": True, "signoff_eligible": True}},
            "results": bad_results,
        }
        mr_cred = resolve_contract_credibility(mr_rep)
        assert mr_cred["physics_verified"] is None, f"results={bad_results!r}: {mr_cred}"
        assert mr_cred["signoff_eligible"] is False, f"results={bad_results!r}: {mr_cred}"
        assert mr_cred["high_cred"] is False, f"results={bad_results!r}: {mr_cred}"
        assert "malformed_results" in mr_cred["blocking_reasons"]

    # 4. bounds.* physical bound failure overrides physics_verified even without signoff_eligible/spec_satisfied
    bnd_rep = {
        "overall_status": "FAIL",
        "forensics_clean": True,
        "metadata": {"credibility_states": {"physics_verified": True}},
        "results": [{"rule_id": "bounds.bode_fano", "status": "FAIL"}],
    }
    bnd_cred = resolve_contract_credibility(bnd_rep)
    assert bnd_cred["physics_verified"] is False
    assert bnd_cred["signoff_eligible"] is False
    assert bnd_cred["high_cred"] is False
    assert "physical_bound_failed" in bnd_cred["blocking_reasons"]
