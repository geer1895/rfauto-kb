"""Wave 9+A counterexample-first tests for Mini-PC v6 audit defects (D-14, X-19, X-20, D-12).

Covers:
1. D-14 (A30/A31/A32): rfpack without contract_report.json whose accuracy_certificate.error_bars
   reports unestimated_discretization=True / partial_error_bar=True / s_param_error_bar_abs=None
   sets evidence_complete=False & blocking_reasons=['error_bar:unestimated'] and is blocked by
   is_contract_untrusted_for_prior, find-design, build_solver_hints, and build_spec_targets.
   Real-solver records with accuracy_certificate or created_by and NULL contract_verified are
   rejected by default (legacy records without certificate/created_by stay allowed).
2. X-19 (A33): strict type enforcement in audit_has_incomplete_evidence, is_contract_verified,
   is_contract_untrusted_for_prior, and store.extract_design_facet (rejecting '0', 0.0, 'false',
   None for evidence_complete; non-bool/int 0/1 for physics_verified/contract_verified; stringified
   JSON for blocking_reasons).
3. X-20 (A35): resolve_contract_credibility rejects empty results: [] without metadata.credibility_states
   (physics_verified=None, high_cred=False, blocking_reasons contains 'no_results').
4. A32: find-design and build_spec_targets emit physics_verified, evidence_complete, contract_verified
   and append 'unverified record included' warning when unverified records are explicitly included.
"""

from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path
from typing import Any

import pytest

from design_kb.contract_bridge import (
    audit_has_incomplete_evidence,
    is_contract_untrusted_for_prior,
    is_contract_verified,
    resolve_contract_credibility,
)
from design_kb.family_exchange import build_solver_hints, build_spec_targets, import_rfpack
from design_kb.finder import find_by_spec
from design_kb.store import Store, extract_design_facet


def _write_rfpack(
    path: Path,
    *,
    unestimated: bool,
    template: str = "branchline_coupler",
    include_contract_report: bool = False,
) -> None:
    lines = [
        "! Exported by rfauto-helm",
        "# GHz S RI R 50",
    ]
    for k in range(5):
        f = 1.5 + 0.75 * k
        vals = []
        for i in range(4):
            for j in range(4):
                re_v, im_v = (0.10, 0.05) if i == j else (0.60, 0.10)
                vals += [f"{re_v:.16e}", f"{im_v:.16e}"]
        lines.append(f"{f:.16e} " + " ".join(vals))
    ts = ("\n".join(lines) + "\n").encode("ascii")
    ts_sha = hashlib.sha256(ts).hexdigest()
    cert: dict[str, Any] = {
        "schema_version": "1.0",
        "case": template,
        "engine_version": "rfauto-helm 2.17.0",
        "active_plugins": ["mkl_pardiso_64"],
        "passed": True,
        "error_bars": {
            "schema_version": "zero_trust_error_bars_v1",
            "freqs_hz": [1.5e9, 2.25e9, 3e9, 3.75e9, 4.5e9],
            "discrete_amr_delta_s": None if unestimated else 0.004,
            "unestimated_discretization": unestimated,
            "solver_residual_bound": 1e-12,
            "mor_roussopoulos_bound": 0.0,
            "s_param_error_bar_abs": None if unestimated else [0.004] * 5,
            "partial_error_bar": unestimated,
        },
    }
    cert_b = json.dumps(cert).encode("utf-8")
    cert_sha = hashlib.sha256(cert_b).hexdigest()
    files = {"accuracy_certificate": "accuracy_certificate.json"}
    files_sha = {"accuracy_certificate": cert_sha}
    payloads = {"nominal.s4p": ts, "accuracy_certificate.json": cert_b}
    if include_contract_report:
        rep = {
            "overall_status": "PASS",
            "exit_code": 0,
            "forensics_clean": True,
            "metadata": {
                "credibility_states": {
                    "physics_verified": True,
                    "evidence_complete": True,
                    "spec_satisfied": True,
                    "signoff_eligible": True,
                    "blocking_reasons": [],
                }
            },
            "results": [{"rule_id": "checks.passivity", "category": "forensics", "status": "PASS"}],
        }
        rep_b = json.dumps(rep).encode("utf-8")
        files["contract_report"] = "contract_report.json"
        files_sha["contract_report"] = hashlib.sha256(rep_b).hexdigest()
        payloads["contract_report.json"] = rep_b
    man = {
        "schema_version": "1.0",
        "bundle_type": "rfauto_rfpack",
        "created_by": "rfauto-helm",
        "touchstone": "nominal.s4p",
        "touchstone_sha256": ts_sha,
        "files": files,
        "files_sha256": files_sha,
    }
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps(man))
        for k, v in payloads.items():
            zf.writestr(k, v)


def test_d14_rfpack_unestimated_error_bars_blocked_everywhere(tmp_path: Path) -> None:
    zp_unest = tmp_path / "no_amr.rfpack.zip"
    zp_ok_no_rep = tmp_path / "amr_no_rep.rfpack.zip"
    _write_rfpack(zp_unest, unestimated=True)
    _write_rfpack(zp_ok_no_rep, unestimated=False)

    store = Store.open(tmp_path / "d14.sqlite3")
    try:
        imp_u = import_rfpack(store, zp_unest)
        aid_u = str(imp_u["asset_id"])
        asset_u = store.get_asset(aid_u)
        assert asset_u is not None
        audit_u = asset_u["fields"]["contract_audit"]
        assert isinstance(audit_u, dict)
        assert audit_u["evidence_complete"] is False
        assert "error_bar:unestimated" in audit_u["blocking_reasons"]
        assert is_contract_untrusted_for_prior(asset_u["fields"]) is True

        # Even with complete error_bars, missing contract_report leaves contract_verified=None -> blocked by A31.
        imp_n = import_rfpack(store, zp_ok_no_rep)
        aid_n = str(imp_n["asset_id"])
        asset_n = store.get_asset(aid_n)
        assert asset_n is not None
        assert is_contract_verified(asset_n["fields"]) is None
        assert is_contract_untrusted_for_prior(asset_n["fields"]) is True

        # Default find-design excludes both unverified assets.
        fd_def = find_by_spec(store, f0_ghz=3.0, band_ghz=[1.5, 4.5])
        assert fd_def["hits"] == []

        # Explicit include_unverified=True includes them WITH credibility fields & warning.
        fd_inc = find_by_spec(store, f0_ghz=3.0, band_ghz=[1.5, 4.5], include_unverified=True)
        assert len(fd_inc["hits"]) == 2
        for hit in fd_inc["hits"]:
            assert "physics_verified" in hit
            assert "evidence_complete" in hit
            assert "contract_verified" in hit
        assert "unverified record included" in fd_inc.get("warnings", [])

        # build_solver_hints & build_spec_targets must also use unified N-6 gate (0 bypasses).
        hints = build_solver_hints(store, "branchline_coupler")
        assert hints["source_asset_ids"] == []
        targets = build_spec_targets(store, "branchline_coupler")
        assert targets["prior_points"] == []
    finally:
        store.close()


def test_d14_legacy_passthrough_preserved_without_cert_or_created_by() -> None:
    # Genuine legacy record lacking accuracy_certificate and created_by remains allowed.
    legacy = {"template_family": "wilk", "fidelity_tier": "hfss", "params": {"w": 1.0}, "cost": 0.2}
    assert is_contract_untrusted_for_prior(legacy) is False
    # Record with certificate or created_by and NULL contract_verified is blocked.
    with_cert = {**legacy, "accuracy_certificate": {"case": "wilk"}}
    with_creator = {**legacy, "created_by": "rfauto-helm"}
    assert is_contract_untrusted_for_prior(with_cert) is True
    assert is_contract_untrusted_for_prior(with_creator) is True


@pytest.mark.parametrize(
    "bad_audit",
    [
        {"physics_verified": True, "evidence_complete": "0"},
        {"physics_verified": True, "evidence_complete": 0.0},
        {"physics_verified": True, "evidence_complete": "false"},
        {"physics_verified": True, "evidence_complete": None},
        {"physics_verified": "false", "evidence_complete": True},
        {"physics_verified": 2, "evidence_complete": True},
        {"physics_verified": True, "evidence_complete": True, "blocking_reasons": '["error_bar:unestimated"]'},
        {"physics_verified": True, "evidence_complete": True, "blocking_reasons": {"x": 1}},
    ],
)
def test_x19_strict_type_enforcement_blocks_malformed_negative_evidence(bad_audit: dict[str, Any]) -> None:
    assert is_contract_untrusted_for_prior({"contract_audit": bad_audit}) is True
    if "evidence_complete" in bad_audit and bad_audit["evidence_complete"] is not True:
        assert audit_has_incomplete_evidence(bad_audit) is True
    if not isinstance(bad_audit.get("blocking_reasons", []), list):
        assert audit_has_incomplete_evidence(bad_audit) is True
    facet = extract_design_facet("design_run", {"template_family": "t", "contract_audit": bad_audit})
    assert facet is not None
    assert facet["contract_verified"] is None


def test_x19_top_level_malformed_contract_verified_blocked() -> None:
    for bad_cv in ("0", "false", 0.0, 2, {"v": 0}):
        assert is_contract_untrusted_for_prior({"contract_verified": bad_cv}) is True
        facet = extract_design_facet("design_run", {"template_family": "t", "contract_verified": bad_cv})
        assert facet is not None
        assert facet["contract_verified"] is None


def test_x20_empty_results_without_credibility_states_never_high_cred() -> None:
    rep = {
        "overall_status": "PASS",
        "exit_code": 0,
        "results": [],
        "physics_verified": True,
        "forensics_clean": True,
    }
    cred = resolve_contract_credibility(rep)
    assert cred["physics_verified"] is None
    assert cred["high_cred"] is False
    assert "no_results" in cred["blocking_reasons"]
