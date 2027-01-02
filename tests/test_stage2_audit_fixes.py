"""Stage 2 deep-audit regression tests covering all 4 P0s, 4 P1s, and 2 P2s (#225)."""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from design_kb import nda
from design_kb.analyzers.failure_radar import (
    _classify_failure_domain,
    _observation_key,
    build_failure_radar,
)
from design_kb.connectors.rfauto_helm import _parse_rfpack_archive
from design_kb.contract_bridge import resolve_contract_credibility
from design_kb.family_exchange import _parse_embedded_touchstone_bytes, import_rfpack
from design_kb.store import Store, extract_design_facet
from design_kb.vector_index import NumpyFlatBackend, open_backend
from design_kb.waveforms import (
    _pair_to_db_phase,
    extract_waveform_signature,
    search_by_mask,
    store_signature,
)

_CLEAN_S2P = (
    b"# GHz S DB R 50\n"
    b"1.0 -20.0 0.0 -0.2 0.0 -0.2 0.0 -20.0 0.0\n"
    b"2.0 -22.0 0.0 -0.2 0.0 -0.2 0.0 -22.0 0.0\n"
)
_TAMPERED_S2P = (
    b"# GHz S DB R 50\n"
    b"1.0 -0.0873 0.0 -0.2 0.0 -0.2 0.0 -0.0873 0.0\n"
    b"2.0 -0.0873 0.0 -0.2 0.0 -0.2 0.0 -0.0873 0.0\n"
)


def _write_rfpack(
    dest: Path,
    entries: list[tuple[str, bytes]],
    manifest: dict[str, Any],
) -> None:
    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps(manifest).encode("utf-8"))
        for name, data in entries:
            zf.writestr(name, data)


# ---------------------------------------------------------------------------
# P0-1: ZIP duplicate normalized path shadowing & missing sha256 touchstone
# ---------------------------------------------------------------------------


def test_p0_1_rfpack_rejects_duplicate_normalized_zip_members_and_missing_sha(tmp_path: Path) -> None:
    orig_sha = hashlib.sha256(_CLEAN_S2P).hexdigest()
    shadow_zip = tmp_path / "shadow.rfpack.zip"
    _write_rfpack(
        shadow_zip,
        [("dut.s2p", _TAMPERED_S2P), ("./dut.s2p", _CLEAN_S2P)],
        {
            "schema_version": "1.0",
            "bundle_type": "rfauto_rfpack",
            "created_by": "rfauto-helm",
            "touchstone": "dut.s2p",
            "touchstone_sha256": orig_sha,
            "files": {},
        },
    )
    st = Store.open(":memory:")
    try:
        with pytest.raises(ValueError, match="duplicate normalized member"):
            import_rfpack(st, shadow_zip)

        missing_zip = tmp_path / "missing_ts.rfpack.zip"
        _write_rfpack(
            missing_zip,
            [],
            {
                "schema_version": "1.0",
                "bundle_type": "rfauto_rfpack",
                "created_by": "rfauto-helm",
                "touchstone": "dut.s2p",
                "touchstone_sha256": orig_sha,
                "files": {},
            },
        )
        with pytest.raises(ValueError, match="missing"):
            import_rfpack(st, missing_zip)
    finally:
        st.close()


# ---------------------------------------------------------------------------
# P0-2: HARD_VIOLATION tier, forensics category, unknown status, PASS+FAIL
# ---------------------------------------------------------------------------


def test_p0_2_contract_bridge_tier_hard_violation_unknown_status_and_pass_conflict() -> None:
    for rid in ("checks.undersampling", "checks.pdn.signoff"):
        rep = {
            "overall_status": "PASS",
            "forensics_clean": True,
            "metadata": {"credibility_states": {"physics_verified": True}},
            "results": [
                {"rule_id": rid, "category": "forensics", "tier": "HARD_VIOLATION", "status": "FAIL"}
            ],
        }
        cred = resolve_contract_credibility(rep)
        assert cred["physics_verified"] is False
        assert cred["signoff_eligible"] is False
        assert cred["high_cred"] is False
        assert "hard_violation" in cred["blocking_reasons"]

    # Unknown status string (e.g. "FAILED") must fail closed as malformed_results.
    unk = resolve_contract_credibility({
        "overall_status": "PASS",
        "forensics_clean": True,
        "metadata": {"credibility_states": {"physics_verified": True, "signoff_eligible": True}},
        "results": [{"rule_id": "checks.forensics.passivity", "status": "FAILED"}],
    })
    assert unk["physics_verified"] is None
    assert unk["signoff_eligible"] is False
    assert unk["high_cred"] is False
    assert "malformed_results" in unk["blocking_reasons"]

    # overall_status="PASS" contradicting a failing rule even without signoff_eligible=True.
    conflict = resolve_contract_credibility({
        "overall_status": "PASS",
        "forensics_clean": True,
        "metadata": {"credibility_states": {"physics_verified": True}},
        "results": [{"rule_id": "spec.s11_max_db", "status": "FAIL"}],
    })
    assert conflict["physics_verified"] is False
    assert conflict["high_cred"] is False
    assert conflict["blocking_reasons"]


# ---------------------------------------------------------------------------
# P0-3: rfpack forged contract_report overrides verdict/feasible in fields & facets
# ---------------------------------------------------------------------------


def test_p0_3_rfpack_and_facet_suppress_feasible_when_contract_verified_false(tmp_path: Path) -> None:
    forged_rep = {
        "overall_status": "PASS",
        "forensics_clean": True,
        "metadata": {"credibility_states": {"physics_verified": True, "signoff_eligible": True}},
        "results": [{"rule_id": "checks.forensics.passivity", "status": "FAIL"}],
    }
    ts_sha = hashlib.sha256(_CLEAN_S2P).hexdigest()
    pack = tmp_path / "forged_pass.rfpack.zip"
    _write_rfpack(
        pack,
        [
            ("dut.s2p", _CLEAN_S2P),
            ("contract_report.json", json.dumps(forged_rep).encode("utf-8")),
        ],
        {
            "schema_version": "1.0",
            "bundle_type": "rfauto_rfpack",
            "created_by": "rfauto-helm",
            "touchstone": "dut.s2p",
            "touchstone_sha256": ts_sha,
            "files": {"contract_report": "contract_report.json"},
        },
    )
    st = Store.open(":memory:")
    try:
        imp = import_rfpack(st, pack)
        asset = st.get_asset(str(imp["asset_id"]))
        assert asset is not None
        assert asset["fields"]["contract_audit"]["physics_verified"] is False
        assert asset["fields"]["verdict"] == "FAIL"
        assert asset["fields"]["feasible"] is False
        row = st.conn.execute(
            "SELECT feasible, contract_verified FROM design_facets WHERE asset_id = ?",
            (str(imp["asset_id"]),),
        ).fetchone()
        assert row is not None and row[0] == 0 and row[1] == 0
    finally:
        st.close()

    # Direct extract_design_facet suppression
    facet = extract_design_facet(
        "design_run",
        {
            "template_family": "bpf",
            "verdict": "PASS",
            "feasible": True,
            "contract_audit": {"physics_verified": False},
        },
    )
    assert facet is not None
    assert facet["contract_verified"] == 0
    assert facet["feasible"] == 0

    # Round 2 (#232): malformed result status "FAILED" and evidence_complete=False must not leak verdict="PASS"/feasible=1.
    for idx, rep in enumerate((
        {
            "overall_status": "PASS",
            "exit_code": 0,
            "forensics_clean": True,
            "metadata": {"credibility_states": {"physics_verified": True, "spec_satisfied": True, "signoff_eligible": True}},
            "results": [{"rule_id": "checks.forensics.passivity", "status": "FAILED"}],
        },
        {
            "overall_status": "PASS",
            "metadata": {"credibility_states": {"physics_verified": True, "evidence_complete": False, "spec_satisfied": True, "signoff_eligible": False}},
            "results": [{"rule_id": "checks.forensics.passivity", "status": "PASS"}],
        },
    )):
        r2_pack = tmp_path / f"r2_leak_{idx}.rfpack.zip"
        _write_rfpack(
            r2_pack,
            [
                ("dut.s2p", _CLEAN_S2P),
                ("contract_report.json", json.dumps(rep).encode("utf-8")),
            ],
            {
                "schema_version": "1.0",
                "bundle_type": "rfauto_rfpack",
                "created_by": "rfauto-helm",
                "touchstone": "dut.s2p",
                "touchstone_sha256": ts_sha,
                "files": {"contract_report": "contract_report.json"},
            },
        )
        st_r2 = Store.open(":memory:")
        try:
            imp_r2 = import_rfpack(st_r2, r2_pack)
            a_r2 = st_r2.get_asset(str(imp_r2["asset_id"]))
            assert a_r2 is not None
            assert a_r2["fields"]["verdict"] == "UNVERIFIED"
            assert a_r2["fields"]["feasible"] is None
            if idx == 0:
                assert a_r2["fields"]["contract_audit"]["spec_satisfied"] is None
            row_r2 = st_r2.conn.execute(
                "SELECT feasible FROM design_facets WHERE asset_id = ?",
                (str(imp_r2["asset_id"]),),
            ).fetchone()
            assert row_r2 is not None and row_r2[0] is None
        finally:
            st_r2.close()


# ---------------------------------------------------------------------------
# P0-4: exact transmission zero (S21=0+0j -> -inf dB) never dropped in sub-band search
# ---------------------------------------------------------------------------


def test_p0_4_exact_zero_notch_caught_by_subband_mask_search() -> None:
    db_ri, _ = _pair_to_db_phase(0.0, 0.0, "RI")
    db_ma, _ = _pair_to_db_phase(0.0, 0.0, "MA")
    assert math.isfinite(db_ri) and db_ri <= -200.0
    assert math.isfinite(db_ma) and db_ma <= -200.0

    n_pts = 1001
    freqs = [0.1e9 + (9.9e9 * i / (n_pts - 1)) for i in range(n_pts)]
    s11 = [-25.0] * n_pts
    # Inject exact -inf transmission zero at ~3.50 GHz (closest grid sample)
    zero_idx = min(range(n_pts), key=lambda i: abs(freqs[i] - 3.5e9))
    s21 = [-math.inf if i == zero_idx else -0.5 for i in range(n_pts)]
    sig = extract_waveform_signature(freqs, s11_db=s11, s21_db=s21, n_ports=2)
    assert sig is not None
    assert sig["meta"]["s21_min_db"] <= -200.0

    st = Store.open(":memory:")
    try:
        store_signature(st, "exact_zero", sig)
        hits = {
            h["asset_id"]: h
            for h in search_by_mask(st, f_min_ghz=3.4, f_max_ghz=3.6, s21_min_db=-2.0)
        }
        assert hits["exact_zero"]["satisfied"] is False
        assert hits["exact_zero"]["violation_db"] > 100.0
    finally:
        st.close()


# ---------------------------------------------------------------------------
# P1-5: real_solver whitelist, Z0 reference metadata, metrics.cost fallback
# ---------------------------------------------------------------------------


def test_p1_5_real_solver_whitelist_port_z0_and_metrics_cost(tmp_path: Path) -> None:
    ts2_bytes = (
        b"[Version] 2.0\n"
        b"# GHz S DB R 50\n"
        b"[Number of Ports] 2\n"
        b"[Reference] 25.0 100.0\n"
        b"[Network Data]\n"
        b"1.0 -20.0 0.0 -0.2 0.0 -0.2 0.0 -20.0 0.0\n"
        b"2.0 -22.0 0.0 -0.2 0.0 -0.2 0.0 -22.0 0.0\n"
    )
    parsed = _parse_embedded_touchstone_bytes(ts2_bytes, "dut.ts")
    assert parsed is not None
    assert parsed["port_reference_ohms"] == [25.0, 100.0]

    ts_sha = hashlib.sha256(ts2_bytes).hexdigest()
    pack = tmp_path / "surrogate.rfpack.zip"
    z0_hz = {"freqs_hz": [1e9, 2e9], "z0_ohm": [[25.0, 100.0], [25.0, 100.0]]}
    _write_rfpack(
        pack,
        [("dut.ts", ts2_bytes)],
        {
            "schema_version": "1.0",
            "bundle_type": "rfauto_rfpack",
            "created_by": "toy_surrogate_unknown",
            "touchstone": "dut.ts",
            "touchstone_sha256": ts_sha,
            "z0_ref_per_port_hz": z0_hz,
            "metrics": {"cost": 0.0},
            "files": {},
        },
    )
    st = Store.open(":memory:")
    try:
        imp = import_rfpack(st, pack)
        asset = st.get_asset(str(imp["asset_id"]))
        assert asset is not None
        assert asset["fields"]["real_solver"] is None
        assert asset["fields"]["port_reference_ohms"] == [25.0, 100.0]
        assert asset["fields"]["z0_ref_per_port_hz"] == z0_hz
        row = st.conn.execute(
            "SELECT real_solver FROM design_facets WHERE asset_id = ?",
            (str(imp["asset_id"]),),
        ).fetchone()
        assert row is not None and row[0] is None
    finally:
        st.close()

    f_cost = extract_design_facet(
        "design_run",
        {"template_family": "bpf", "metrics": {"cost": 0.0}, "fidelity_tier": "unknown"},
    )
    assert f_cost is not None
    assert f_cost["cost"] == 0.0
    assert f_cost["real_solver"] is None


# ---------------------------------------------------------------------------
# P1-6, P1-7, P1-8: FAMA refutation, Gold-5 dedup key, timeout/diverged domain
# ---------------------------------------------------------------------------


def _make_fama_store() -> SimpleNamespace:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE roots (id INTEGER PRIMARY KEY, name TEXT DEFAULT 'pub', path TEXT DEFAULT '', nda INTEGER DEFAULT 0);
        CREATE TABLE files (file_id TEXT PRIMARY KEY, root_id INTEGER, rel_path TEXT DEFAULT '');
        CREATE TABLE file_assets (file_id TEXT, asset_id TEXT);
        CREATE TABLE assets (
            asset_id TEXT PRIMARY KEY, rel_path TEXT DEFAULT '', kind TEXT DEFAULT '',
            title TEXT DEFAULT '', fields_json TEXT DEFAULT '{}', tags_json TEXT DEFAULT '[]',
            text TEXT DEFAULT '', sensitivity TEXT DEFAULT 'public'
        );
        CREATE TABLE design_facets (
            asset_id TEXT PRIMARY KEY, kind TEXT DEFAULT 'design', template TEXT DEFAULT '',
            run_id TEXT DEFAULT '', band TEXT DEFAULT '', substrate TEXT DEFAULT '',
            f_min_ghz REAL, f_max_ghz REAL, s11_max_db REAL, s11_min_db REAL, s21_min_db REAL,
            feasible INTEGER, solver TEXT DEFAULT '', fidelity_tier TEXT DEFAULT '',
            status TEXT DEFAULT '', contract_verified INTEGER, n_ports INTEGER DEFAULT 2,
            params_json TEXT DEFAULT '{}'
        );
        """
    )
    return SimpleNamespace(conn=conn)


def test_p1_6_p1_7_p1_8_fama_refutation_dedup_and_domains(tmp_path: Path) -> None:
    # P1-6: disjoint/empty params never refute; physics_axiom never refuted by passing runs
    st = _make_fama_store()
    st.conn.execute(
        "INSERT INTO design_facets (asset_id, template, solver, fidelity_tier, status, feasible, s11_max_db, contract_verified, params_json) "
        "VALUES ('f_spec', 'bpf', 'openems', 'l1', 'failed', 0, -4.0, 1, ?)",
        (json.dumps({"L_mm": 20.0, "W_mm": 25.0}),),
    )
    st.conn.execute(
        "INSERT INTO design_facets (asset_id, template, run_id, solver, fidelity_tier, status, feasible, contract_verified, params_json) "
        "VALUES ('p_disjoint', 'bpf', 'r1', 'hfss', 'l3', 'ok', 1, 1, ?)",
        (json.dumps({"H_mm": 1.6}),),
    )
    st.conn.execute(
        "INSERT INTO design_facets (asset_id, template, run_id, solver, fidelity_tier, status, feasible, contract_verified, params_json) "
        "VALUES ('p_empty', 'bpf', 'r2', 'vna', 'l4', 'ok', 1, 1, '{}')",
    )
    radar = build_failure_radar(st)  # type: ignore[arg-type]
    assert radar["archetypes"][0]["n_refuting_passes"] == 0
    assert radar["archetypes"][0]["epistemic_state"] == "active"

    # physics_axiom never refuted even with identical params and higher fidelity pass
    st2 = _make_fama_store()
    same_p = json.dumps({"L_mm": 20.0, "W_mm": 25.0})
    st2.conn.execute(
        "INSERT INTO design_facets (asset_id, template, solver, fidelity_tier, status, feasible, contract_verified, params_json) "
        "VALUES ('f_ax', 'bpf', 'openems', 'l1', 'failed', 0, 0, ?)",
        (same_p,),
    )
    for i in range(3):
        st2.conn.execute(
            "INSERT INTO design_facets (asset_id, template, run_id, solver, fidelity_tier, status, feasible, contract_verified, params_json) "
            "VALUES (?, 'bpf', ?, 'vna', 'l4', 'ok', 1, 1, ?)",
            (f"p_{i}", f"rv_{i}", same_p),
        )
    r_ax = build_failure_radar(st2)  # type: ignore[arg-type]
    assert r_ax["archetypes"][0]["failure_domain"] == "physics_axiom"
    assert r_ax["archetypes"][0]["n_refuting_passes"] == 0
    assert r_ax["archetypes"][0]["decay_factor"] == 1.0

    # P1-7: case-insensitive param keys, status synonyms, string param separation
    k_a = _observation_key({"template": "t", "solver": "hfss", "status": "fail", "params_json": json.dumps({"W_mm": 1.5})})
    k_b = _observation_key({"template": "t", "solver": "hfss", "status": "failed", "params_json": json.dumps({"w_mm": 1.5})})
    assert k_a == k_b
    k_ro = _observation_key({"template": "t", "solver": "hfss", "status": "failed", "params_json": json.dumps({"substrate": "RO4350B"})})
    k_fr = _observation_key({"template": "t", "solver": "hfss", "status": "failed", "params_json": json.dumps({"substrate": "FR4"})})
    assert k_ro != k_fr

    # rfpack run_id prefers observation_id/touchstone_sha256 over filename stem
    ts_sha = hashlib.sha256(_CLEAN_S2P).hexdigest()
    p1 = tmp_path / "copy_alpha.rfpack.zip"
    p2 = tmp_path / "copy_beta.rfpack.zip"
    for p in (p1, p2):
        _write_rfpack(
            p,
            [("dut.s2p", _CLEAN_S2P)],
            {
                "schema_version": "1.0",
                "bundle_type": "rfauto_rfpack",
                "created_by": "rfauto-helm",
                "touchstone": "dut.s2p",
                "touchstone_sha256": ts_sha,
                "files": {},
            },
        )
    with zipfile.ZipFile(p1, "r") as z1, zipfile.ZipFile(p2, "r") as z2:
        _, d1 = _parse_rfpack_archive(z1, p1.name)
        _, d2 = _parse_rfpack_archive(z2, p2.name)
    assert d1[0].fields["run_id"] == d2[0].fields["run_id"]
    assert "copy_alpha" not in d1[0].fields["run_id"]

    # P1-8: status="failed" timeout decoupled; status="diverged" stays physical_spec
    assert _classify_failure_domain({"status": "failed", "contract_verified": None}, ("convergence_or_timeout", "solver_error")) == "execution_confounder"
    assert _classify_failure_domain({"status": "diverged", "contract_verified": None}, ("solver_error",)) == "physical_spec"


# ---------------------------------------------------------------------------
# P2-9 & P2-10: loopback UNC variants & vector_index query(k<=0)
# ---------------------------------------------------------------------------


def test_p2_9_nda_loopback_unc_variants(monkeypatch: pytest.MonkeyPatch) -> None:
    assert nda.is_path_under(r"\\localhost.\C$\secret\a.s2p", r"C:\secret") is True
    assert nda.is_path_under(r"\\127.0.0.2\C$\secret\a.s2p", r"C:\secret") is True
    # Exercise POSIX lexical Windows-drive branch directly on every platform (plus negative controls).
    monkeypatch.setattr(nda.os, "name", "posix")
    assert nda.is_path_under(r"\\localhost.\C$\secret\a.s2p", r"C:\secret") is True
    assert nda.is_path_under(r"\\127.0.0.1\C$\Secret\sub/a.s2p", r"c:/secret") is True
    assert nda.is_path_under(r"C:\secret\a.s2p", "C:\\") is True
    assert nda.is_path_under(r"C:\secret2\a.s2p", r"C:\secret") is False
    assert nda.is_path_under(r"C:\secret\..\public\a.s2p", r"C:\secret") is False
    assert nda.is_path_under(r"D:\secret\a.s2p", "C:\\") is False
    assert nda.is_path_under(r"\\127.0.0.1\C$\secret\..\other\a.s2p", r"C:\secret") is False


def test_p2_10_vector_index_query_nonpositive_k(tmp_path: Path) -> None:
    vecs = np.eye(4, dtype=np.float32)[:3]
    ids = ["a", "b", "c"]
    q = [1.0, 0.0, 0.0, 0.0]

    flat = NumpyFlatBackend(encoder_name="enc", dim=4, ids=ids, matrix=vecs)
    assert flat.query(q, 0) == []
    assert flat.query(q, -1) == []

    pytest.importorskip("usearch")
    us = open_backend("usearch", encoder_name="enc", dim=4, home=tmp_path / "us")
    us.rebuild(ids, vecs)
    try:
        assert us.query(q, 0) == []
        assert us.query(q, -1) == []
    finally:
        us.close()

    pytest.importorskip("sqlite_vec")
    sv = open_backend("sqlite-vec", encoder_name="enc", dim=4, home=tmp_path / "sv")
    sv.rebuild(ids, vecs)
    try:
        assert sv.query(q, 0) == []
        assert sv.query(q, -1) == []
    finally:
        sv.close()


def test_n6_incomplete_evidence_never_sets_contract_verified_1(tmp_path: Path) -> None:
    """N-6: evidence_complete=False / partial_measured_mask / OUT_OF_SCOPE never yields contract_verified=1."""
    from design_kb.contract_bridge import filter_verified_assets, is_contract_verified
    from design_kb.service import prior_pack

    # 1. resolve_contract_credibility downgrades optimistic physics_verified=True when evidence_complete=False.
    rep_partial_fail = {
        "overall_status": "FAIL",
        "exit_code": 1,
        "forensics_clean": True,
        "metadata": {
            "credibility_states": {
                "physics_verified": True,
                "evidence_complete": False,
                "spec_satisfied": False,
                "signoff_eligible": False,
                "blocking_reasons": ["partial_measured_mask", "no_band_samples"],
            }
        },
        "results": [
            {"rule_id": "spec.s21_min", "category": "spec", "status": "FAIL", "margin": -4.0},
            {"rule_id": "checks.forensics.passivity", "category": "forensics", "status": "PASS"},
        ],
    }
    cred = resolve_contract_credibility(rep_partial_fail)
    assert cred["physics_verified"] is None
    assert cred["evidence_complete"] is False
    assert cred["signoff_eligible"] is False
    assert cred["high_cred"] is False
    assert "incomplete_evidence_blocks_physics_verified" in cred["blocking_reasons"]

    # 2. E2E import_rfpack stores contract_verified=NULL (never 1), cost=NULL, and blocks prior_pack / require_verified.
    ts_sha = hashlib.sha256(_CLEAN_S2P).hexdigest()
    pack_path = tmp_path / "n6_partial_fail.rfpack.zip"
    _write_rfpack(
        pack_path,
        [
            ("dut.s2p", _CLEAN_S2P),
            ("accuracy_certificate.json", json.dumps({"case": "n6_tpl"}).encode("utf-8")),
            ("geometry_spec.json", json.dumps({"params": {"w_mm": 1.2}}).encode("utf-8")),
            ("contract_report.json", json.dumps(rep_partial_fail).encode("utf-8")),
        ],
        {
            "schema_version": "1.0",
            "bundle_type": "rfauto_rfpack",
            "created_by": "rfauto-helm",
            "touchstone": "dut.s2p",
            "touchstone_sha256": ts_sha,
            "metrics": {"cost": 0.5},
            "files": {
                "accuracy_certificate": "accuracy_certificate.json",
                "geometry_spec": "geometry_spec.json",
                "contract_report": "contract_report.json",
            },
        },
    )
    st = Store.open(":memory:")
    try:
        imp = import_rfpack(st, pack_path)
        row = st.conn.execute(
            "SELECT contract_verified, cost FROM design_facets WHERE asset_id = ?",
            (str(imp["asset_id"]),),
        ).fetchone()
        assert row is not None
        assert row["contract_verified"] is None
        assert row["cost"] is None
        asset = st.get_asset(str(imp["asset_id"]))
        assert asset is not None
        assert is_contract_verified(asset["fields"]) is None
        assert filter_verified_assets([asset], require_verified=True) == []
        assert prior_pack(st, "n6_tpl")["points"] == []
    finally:
        st.close()

    # 3. Direct extract_design_facet & is_contract_verified defense-in-depth (bypassing resolve_contract_credibility).
    for bad_fields in (
        {
            "template_family": "n6",
            "contract_audit": {"physics_verified": True, "evidence_complete": False, "overall_status": "FAIL"},
        },
        {
            "template_family": "n6",
            "contract_audit": {"physics_verified": True, "overall_status": "OUT_OF_SCOPE"},
        },
        {
            "template_family": "n6",
            "contract_audit": {
                "physics_verified": True,
                "blocking_reasons": ["partial_measured_mask:passivity_necessary_only"],
            },
        },
        {
            "template_family": "n6",
            "contract_verified": True,
            "contract_audit": {"evidence_complete": False},
        },
    ):
        f_bad = extract_design_facet("design_run", bad_fields)
        assert f_bad is not None
        assert f_bad["contract_verified"] is None
        assert is_contract_verified(bad_fields) is None

    # 4. Positive control: complete-evidence physics-verified spec-FAIL keeps contract_verified=1.
    ok_spec_fail = {
        "template_family": "n6",
        "contract_audit": {
            "physics_verified": True,
            "evidence_complete": True,
            "overall_status": "FAIL",
            "spec_satisfied": False,
            "blocking_reasons": ["spec_failed"],
        },
    }
    f_ok = extract_design_facet("design_run", ok_spec_fail)
    assert f_ok is not None and f_ok["contract_verified"] == 1
    assert is_contract_verified(ok_spec_fail) is True

    # 5. Explicit physics failure with incomplete evidence stays contract_verified=0, feasible=0.
    explicit_fail = {
        "template_family": "n6",
        "cost": -1.0,
        "contract_audit": {"physics_verified": False, "evidence_complete": False},
    }
    f_fail = extract_design_facet("design_run", explicit_fail)
    assert f_fail is not None and f_fail["contract_verified"] == 0 and f_fail["feasible"] == 0 and f_fail["cost"] is None
    assert is_contract_verified(explicit_fail) is False
