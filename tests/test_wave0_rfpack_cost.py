"""Wave 0 tests for import_rfpack -> design_facets.cost extraction and prior_pack()."""

from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path
from typing import Any

import pytest

from design_kb.family_exchange import import_rfpack
from design_kb.service import prior_pack
from design_kb.store import Store, extract_design_facet

_SAMPLE_S2P = (
    b"# GHz S DB R 50\n"
    b"2.0 -20.0 0.0 -0.2 0.0 -0.2 0.0 -20.0 0.0\n"
    b"3.0 -22.0 0.0 -0.2 0.0 -0.2 0.0 -22.0 0.0\n"
)


def _make_bundle(
    dest: Path,
    *,
    template: str = "w0_bpf",
    params: dict[str, Any] | None = None,
    contract_report: dict[str, Any] | None = None,
    manifest_extra: dict[str, Any] | None = None,
    cert_extra: dict[str, Any] | None = None,
) -> Path:
    ts_sha = hashlib.sha256(_SAMPLE_S2P).hexdigest()
    files_map: dict[str, str] = {}
    payloads: dict[str, bytes] = {"dut.s2p": _SAMPLE_S2P}

    cert: dict[str, Any] = {"case": template}
    if cert_extra:
        cert.update(cert_extra)
    files_map["accuracy_certificate"] = "accuracy_certificate.json"
    payloads["accuracy_certificate.json"] = json.dumps(cert).encode("utf-8")

    if params is not None:
        files_map["geometry_spec"] = "geometry_spec.json"
        payloads["geometry_spec.json"] = json.dumps({"params": params}).encode("utf-8")

    if contract_report is not None:
        files_map["contract_report"] = "contract_report.json"
        payloads["contract_report.json"] = json.dumps(contract_report, allow_nan=True).encode("utf-8")

    manifest: dict[str, Any] = {
        "schema_version": "1.0",
        "bundle_type": "rfauto_rfpack",
        "created_by": "rfauto-helm",
        "touchstone": "dut.s2p",
        "touchstone_sha256": ts_sha,
        "files": files_map,
    }
    if manifest_extra:
        manifest.update(manifest_extra)
    payloads["manifest.json"] = json.dumps(manifest).encode("utf-8")

    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in sorted(payloads.items()):
            zf.writestr(name, data)
    return dest


def test_wave0_verified_rfpack_explicit_and_derived_cost_enter_prior_pack(tmp_path: Path) -> None:
    st = Store.open(":memory:")
    try:
        # 1. Explicit cost=0.0 preserved
        p_exp0 = _make_bundle(
            tmp_path / "exp0.rfpack.zip",
            params={"w_mm": 1.0, "l_mm": 10.0},
            manifest_extra={"metrics": {"cost": 0.0}},
            contract_report={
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
                "results": [
                    {"rule_id": "checks.forensics.passivity", "category": "forensics", "status": "PASS"},
                    {"rule_id": "spec.s11_max_db", "category": "spec", "status": "PASS", "margin": 2.0},
                ],
            },
        )
        imp0 = import_rfpack(st, p_exp0)
        row0 = st.conn.execute("SELECT cost, contract_verified FROM design_facets WHERE asset_id = ?", (imp0["asset_id"],)).fetchone()
        assert row0 is not None and row0[0] == 0.0 and row0[1] == 1
        a0 = st.get_asset(str(imp0["asset_id"]))
        assert a0 is not None and a0["fields"]["cost_derived"] is False
        assert a0["fields"]["cost_source"] == "explicit"

        # 2. No explicit cost -> derived deterministically from worst signed spec margin (+1.75 -> cost -1.75)
        p_der = _make_bundle(
            tmp_path / "derived.rfpack.zip",
            params={"w_mm": 1.2, "l_mm": 11.0},
            contract_report={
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
                "results": [
                    {"rule_id": "checks.forensics.passivity", "category": "forensics", "status": "PASS"},
                    {"rule_id": "spec.s11_max_db", "category": "spec", "status": "PASS", "margin": 4.25},
                    {"rule_id": "spec.s21_min_db", "category": "spec", "status": "PASS", "margin": 1.75},
                ],
            },
        )
        imp_d = import_rfpack(st, p_der)
        row_d = st.conn.execute("SELECT cost, contract_verified FROM design_facets WHERE asset_id = ?", (imp_d["asset_id"],)).fetchone()
        assert row_d is not None and row_d[0] == pytest.approx(-1.75) and row_d[1] == 1
        ad = st.get_asset(str(imp_d["asset_id"]))
        assert ad is not None
        assert ad["fields"]["cost_derived"] is True
        assert ad["fields"]["derived"] is True
        assert ad["fields"]["cost_source"] == "derived_from_contract_worst_margin"
        assert ad["fields"]["worst_spec_margin_db"] == pytest.approx(1.75)

        # 3. Explicit cost preferred over derived margin
        p_both = _make_bundle(
            tmp_path / "both.rfpack.zip",
            params={"w_mm": 1.4, "l_mm": 12.0},
            manifest_extra={"cost": 2.5},
            contract_report={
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
                "results": [
                    {"rule_id": "spec.s11_max_db", "category": "spec", "status": "PASS", "margin": 9.0},
                ],
            },
        )
        imp_b = import_rfpack(st, p_both)
        row_b = st.conn.execute("SELECT cost FROM design_facets WHERE asset_id = ?", (imp_b["asset_id"],)).fetchone()
        assert row_b is not None and row_b[0] == pytest.approx(2.5)

        # 4. Honest physics-verified spec-FAIL derives positive cost (+3.2) and ranks behind passing (-1.75)
        p_sf = _make_bundle(
            tmp_path / "spec_fail.rfpack.zip",
            params={"w_mm": 0.8, "l_mm": 9.0},
            contract_report={
                "overall_status": "FAIL",
                "exit_code": 1,
                "forensics_clean": True,
                "metadata": {
                    "credibility_states": {
                        "physics_verified": True,
                        "evidence_complete": True,
                        "spec_satisfied": False,
                        "signoff_eligible": False,
                        "blocking_reasons": ["spec_failed"],
                    }
                },
                "results": [
                    {"rule_id": "checks.forensics.passivity", "category": "forensics", "status": "PASS"},
                    {"rule_id": "spec.s11_max_db", "category": "spec", "status": "FAIL", "margin": -3.2},
                ],
            },
        )
        imp_sf = import_rfpack(st, p_sf)
        row_sf = st.conn.execute("SELECT cost FROM design_facets WHERE asset_id = ?", (imp_sf["asset_id"],)).fetchone()
        assert row_sf is not None and row_sf[0] == pytest.approx(3.2)

        pack = prior_pack(st, "w0_bpf", top_k=10)
        assert pack["excluded"]["no_cost"] == 0
        assert len(pack["points"]) == 4
        costs = [pt["cost"] for pt in pack["points"]]
        assert costs == sorted(costs)
        der_pt = next(pt for pt in pack["points"] if pt["asset_id"] == imp_d["asset_id"])
        assert der_pt["cost_derived"] is True
        assert der_pt["derived"] is True
        assert der_pt["cost_source"] == "derived_from_contract_worst_margin"
    finally:
        st.close()


@pytest.mark.parametrize(
    "case_id,manifest_extra,contract_report",
    [
        (
            "overall_oos",
            {"cost": 0.0},
            {
                "overall_status": "OUT_OF_SCOPE",
                "forensics_clean": True,
                "metadata": {"credibility_states": {"physics_verified": True, "evidence_complete": True}},
                "results": [{"rule_id": "spec.s11", "category": "spec", "status": "PASS", "margin": 5.0}],
            },
        ),
        (
            "partial_mask_incomplete",
            {"metrics": {"cost": 0.0}},
            {
                "overall_status": "PASS",
                "forensics_clean": True,
                "metadata": {"credibility_states": {"physics_verified": True, "evidence_complete": False, "spec_satisfied": True, "signoff_eligible": False}},
                "results": [{"rule_id": "spec.s11", "category": "spec", "status": "PASS", "margin": 5.0}],
            },
        ),
        (
            "forensics_fail",
            {"cost": 0.0},
            {
                "overall_status": "PASS",
                "forensics_clean": True,
                "metadata": {"credibility_states": {"physics_verified": True, "evidence_complete": True}},
                "results": [
                    {"rule_id": "checks.forensics.passivity", "category": "forensics", "status": "FAIL"},
                    {"rule_id": "spec.s11", "category": "spec", "status": "PASS", "margin": 5.0},
                ],
            },
        ),
        (
            "missing_cred_states",
            None,
            {
                "overall_status": "PASS",
                "forensics_clean": True,
                "results": [{"rule_id": "spec.s11", "category": "spec", "status": "PASS", "margin": 5.0}],
            },
        ),
        (
            "no_spec_results",
            None,
            {
                "overall_status": "PASS",
                "forensics_clean": True,
                "metadata": {"credibility_states": {"physics_verified": True, "evidence_complete": True, "signoff_eligible": True}},
                "results": [{"rule_id": "checks.forensics.passivity", "category": "forensics", "status": "PASS"}],
            },
        ),
        (
            "missing_spec_margin",
            None,
            {
                "overall_status": "PASS",
                "forensics_clean": True,
                "metadata": {"credibility_states": {"physics_verified": True, "evidence_complete": True}},
                "results": [{"rule_id": "spec.s11", "category": "spec", "status": "PASS", "margin": None}],
            },
        ),
        (
            "nan_spec_margin",
            None,
            {
                "overall_status": "PASS",
                "forensics_clean": True,
                "metadata": {"credibility_states": {"physics_verified": True, "evidence_complete": True}},
                "results": [{"rule_id": "spec.s11", "category": "spec", "status": "PASS", "margin": float("nan")}],
            },
        ),
        (
            "inf_spec_margin",
            None,
            {
                "overall_status": "PASS",
                "forensics_clean": True,
                "metadata": {"credibility_states": {"physics_verified": True, "evidence_complete": True}},
                "results": [{"rule_id": "spec.s11", "category": "spec", "status": "PASS", "margin": float("inf")}],
            },
        ),
        (
            "bool_spec_margin",
            None,
            {
                "overall_status": "PASS",
                "forensics_clean": True,
                "metadata": {"credibility_states": {"physics_verified": True, "evidence_complete": True}},
                "results": [{"rule_id": "spec.s11", "category": "spec", "status": "PASS", "margin": True}],
            },
        ),
        (
            "one_spec_oos",
            None,
            {
                "overall_status": "PASS",
                "forensics_clean": True,
                "metadata": {"credibility_states": {"physics_verified": True, "evidence_complete": True}},
                "results": [
                    {"rule_id": "spec.s11", "category": "spec", "status": "PASS", "margin": 5.0},
                    {"rule_id": "spec.s21", "category": "spec", "status": "OUT_OF_SCOPE", "margin": 1.0},
                ],
            },
        ),
    ],
)
def test_wave0_unverified_or_incomplete_rfpack_never_populates_cost(
    tmp_path: Path,
    case_id: str,
    manifest_extra: dict[str, Any] | None,
    contract_report: dict[str, Any],
) -> None:
    st = Store.open(":memory:")
    try:
        bundle = _make_bundle(
            tmp_path / f"{case_id}.rfpack.zip",
            template=f"blocked_{case_id}",
            params={"w_mm": 1.1},
            manifest_extra=manifest_extra,
            contract_report=contract_report,
        )
        imp = import_rfpack(st, bundle)
        row = st.conn.execute(
            "SELECT cost FROM design_facets WHERE asset_id = ?",
            (str(imp["asset_id"]),),
        ).fetchone()
        assert row is not None and row[0] is None, f"{case_id}: expected cost=None, got {row}"
        pack = prior_pack(st, f"blocked_{case_id}")
        assert pack["points"] == [], f"{case_id}: must not enter prior_pack points"
    finally:
        st.close()


def test_wave0_extract_design_facet_blocks_derived_cost_when_unverified() -> None:
    f_bad = extract_design_facet(
        "design_run",
        {
            "template_family": "bpf",
            "cost": -2.0,
            "cost_derived": True,
            "contract_audit": {"physics_verified": True, "evidence_complete": False},
        },
    )
    assert f_bad is not None and f_bad["cost"] is None

    f_zero = extract_design_facet(
        "design_run",
        {
            "template_family": "bpf",
            "cost": -2.0,
            "contract_audit": {"physics_verified": False},
        },
    )
    assert f_zero is not None and f_zero["cost"] is None and f_zero["feasible"] == 0
