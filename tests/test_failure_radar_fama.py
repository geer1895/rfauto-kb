"""Tests for FAMA forgetting decay, timeout decoupling, Gold-5 dedup, and NDA safety."""

from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace

from design_kb.analyzers.failure_radar import build_failure_radar, check_candidate_risk


def _make_memory_store() -> SimpleNamespace:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE roots (
            id INTEGER PRIMARY KEY,
            name TEXT DEFAULT 'pub',
            path TEXT DEFAULT '',
            nda INTEGER DEFAULT 0
        );
        CREATE TABLE files (
            file_id TEXT PRIMARY KEY,
            root_id INTEGER,
            rel_path TEXT DEFAULT ''
        );
        CREATE TABLE file_assets (
            file_id TEXT,
            asset_id TEXT
        );
        CREATE TABLE assets (
            asset_id TEXT PRIMARY KEY,
            rel_path TEXT DEFAULT '',
            kind TEXT DEFAULT '',
            title TEXT DEFAULT '',
            fields_json TEXT DEFAULT '{}',
            tags_json TEXT DEFAULT '[]',
            text TEXT DEFAULT '',
            sensitivity TEXT DEFAULT 'public'
        );
        CREATE TABLE design_facets (
            asset_id TEXT PRIMARY KEY,
            kind TEXT DEFAULT 'design',
            template TEXT DEFAULT '',
            run_id TEXT DEFAULT '',
            band TEXT DEFAULT '',
            substrate TEXT DEFAULT '',
            f_min_ghz REAL,
            f_max_ghz REAL,
            s11_max_db REAL,
            s11_min_db REAL,
            s21_min_db REAL,
            feasible INTEGER,
            solver TEXT DEFAULT '',
            fidelity_tier TEXT DEFAULT '',
            status TEXT DEFAULT '',
            contract_verified INTEGER,
            n_ports INTEGER DEFAULT 2,
            params_json TEXT DEFAULT '{}'
        );
        """
    )
    return SimpleNamespace(conn=conn)


def test_fama_timeout_decoupled_to_operational_advisories() -> None:
    st = _make_memory_store()
    st.conn.execute(
        "INSERT INTO design_facets (asset_id, template, solver, status, feasible, contract_verified, params_json) "
        "VALUES ('t1', 'microstrip_bpf', 'hfss', 'timeout', 0, NULL, ?)",
        (json.dumps({"w_mm": 1.5, "l_mm": 12.0}),),
    )
    radar = build_failure_radar(st)  # type: ignore[arg-type]
    assert radar["n_archetypes"] == 0
    assert radar["n_operational_advisories"] == 1
    assert radar["operational_advisories"][0]["failure_domain"] == "execution_confounder"
    assert radar["operational_advisories"][0]["physical_risk_weight"] == 0.0

    risk = check_candidate_risk(st, template="microstrip_bpf", params={"w_mm": 1.5, "l_mm": 12.0})  # type: ignore[arg-type]
    assert risk["overall_risk"] == "none"
    assert risk["warnings"] == []


def test_fama_forgetting_decay_by_higher_fidelity_passes() -> None:
    st = _make_memory_store()
    p_json = json.dumps({"w_mm": 1.2, "l_mm": 10.0})
    st.conn.execute(
        "INSERT INTO design_facets (asset_id, template, solver, fidelity_tier, status, feasible, s11_max_db, contract_verified, params_json) "
        "VALUES ('f1', 'microstrip_bpf', 'openems', 'l1', 'failed', 0, -4.0, 1, ?)",
        (p_json,),
    )
    r_before = build_failure_radar(st)  # type: ignore[arg-type]
    assert r_before["archetypes"][0]["epistemic_state"] == "active"
    assert r_before["archetypes"][0]["decay_factor"] == 1.0

    # Add two distinct higher-fidelity passing observations (HFSS + VNA)
    st.conn.execute(
        "INSERT INTO design_facets (asset_id, template, run_id, solver, fidelity_tier, status, feasible, contract_verified, params_json) "
        "VALUES ('p1', 'microstrip_bpf', 'r_hfss', 'hfss', 'l3', 'ok', 1, 1, ?)",
        (p_json,),
    )
    st.conn.execute(
        "INSERT INTO design_facets (asset_id, template, run_id, solver, fidelity_tier, status, feasible, contract_verified, params_json) "
        "VALUES ('p2', 'microstrip_bpf', 'r_vna', 'vna', 'l4', 'ok', 1, 1, ?)",
        (p_json,),
    )
    r_after = build_failure_radar(st)  # type: ignore[arg-type]
    arch = r_after["archetypes"][0]
    assert arch["n_refuting_passes"] == 2
    assert arch["decay_factor"] < 0.30
    assert arch["epistemic_state"] == "refuted"

    cand_risk = check_candidate_risk(st, template="microstrip_bpf", params={"w_mm": 1.2, "l_mm": 10.0})  # type: ignore[arg-type]
    assert not cand_risk["warnings"] or cand_risk["warnings"][0]["score_eff"] < 0.2


def test_fama_gold5_duplicate_observation_dedup() -> None:
    st = _make_memory_store()
    p_json = json.dumps({"gap_mm": 0.35})
    for i in range(5):
        st.conn.execute(
            "INSERT INTO design_facets (asset_id, template, run_id, solver, status, feasible, s11_max_db, contract_verified, params_json) "
            "VALUES (?, 'patch', 'same_run', 'openems', 'failed', 0, -3.0, 1, ?)",
            (f"dup_{i}", p_json),
        )
    radar = build_failure_radar(st)  # type: ignore[arg-type]
    assert radar["n_failures_scanned"] == 5
    assert radar["n_unique_failures"] == 1
    assert radar["n_duplicates_deduped"] == 4
    assert radar["archetypes"][0]["count"] == 1


def test_fama_nda_pass_never_leaks_or_refutes(monkeypatch: object) -> None:
    st = _make_memory_store()
    p_json = json.dumps({"w_mm": 1.0})
    st.conn.execute(
        "INSERT INTO design_facets (asset_id, template, solver, status, feasible, s11_max_db, contract_verified, params_json) "
        "VALUES ('pub_f', 'bpf', 'openems', 'failed', 0, -4.0, 1, ?)",
        (p_json,),
    )
    st.conn.execute(
        "INSERT INTO design_facets (asset_id, template, solver, fidelity_tier, status, feasible, contract_verified, params_json) "
        "VALUES ('nda_p', 'bpf', 'vna', 'l4', 'ok', 1, 1, ?)",
        (p_json,),
    )
    import design_kb.analyzers.failure_radar as fr_mod

    monkeypatch.setattr(fr_mod, "nda_asset_ids", lambda _store: {"nda_p"})  # type: ignore[attr-defined]
    radar = build_failure_radar(st)  # type: ignore[arg-type]
    assert radar["archetypes"][0]["n_refuting_passes"] == 0
    assert radar["archetypes"][0]["epistemic_state"] == "active"


def test_wave_a_k1_k2_k3_seven_state_cache_nonsat_and_band_aware() -> None:
    import time

    from design_kb.analyzers.failure_radar import clear_failure_radar_cache
    from design_kb.contracts import AssetDraft, FileRecord, Level
    from design_kb.store import Store, file_id_for

    clear_failure_radar_cache()

    # (a) A-K1: OUT_OF_SCOPE / partial-mask row skipped (0 Passivity/Contract Fail).
    st1 = Store.open(":memory:")
    try:
        st1.upsert_root("pub", "pub", "pub", False, {})
        fid_oos = file_id_for("pub", "oos.json")
        st1.upsert_file(
            FileRecord(
                path=None, rel_path="oos.json", name="oos.json", ext="json",
                size=10, mtime_ns=1, content_sha256="sha_oos", root_id="pub", root_path=None,
            )
        )
        st1.replace_assets(
            fid_oos,
            [
                AssetDraft(
                    kind="design_run",
                    title="partial_mask_oos",
                    locator="rfpack",
                    text="partial measured mask",
                    fields={
                        "template_family": "wilkinson",
                        "params": {"w_mm": 1.2, "l_mm": 10.0},
                        "contract_audit": {
                            "physics_verified": False,
                            "evidence_complete": False,
                            "overall_status": "OUT_OF_SCOPE",
                            "blocking_reasons": ["partial_measured_mask"],
                        },
                    },
                    level=Level.PARSED,
                )
            ],
            content_sha256="sha_oos",
            connector_id="test",
            connector_version="1",
        )
        st1.commit()
        rad_oos = build_failure_radar(st1)
        assert rad_oos["n_evidence_incomplete_skipped"] == 1
        assert rad_oos["n_archetypes"] == 0
        assert rad_oos["archetypes"] == []
    finally:
        st1.close()

    # (b) A-K2: Cache invalidation on insert + >10x speedup & <5ms repeated check_candidate_risk().
    st2 = Store.open(":memory:")
    try:
        st2.upsert_root("pub", "pub", "pub", False, {})
        for i in range(120):
            fid = file_id_for("pub", f"f_{i}.json")
            st2.upsert_file(
                FileRecord(
                    path=None, rel_path=f"f_{i}.json", name=f"f_{i}.json", ext="json",
                    size=10, mtime_ns=i + 1, content_sha256=f"sha_f_{i}", root_id="pub", root_path=None,
                )
            )
            st2.replace_assets(
                fid,
                [
                    AssetDraft(
                        kind="design_run",
                        title=f"fail_{i}",
                        locator="rfpack",
                        text=f"poor return loss {i}",
                        fields={
                            "template_family": "bpf_perf",
                            "band_ghz": [2.3, 2.5],
                            "params": {"gap_mm": 0.20 + (i % 5) * 0.01, "w_mm": 1.0 + (i % 3) * 0.02},
                            "s11_max_db": -3.0,
                            "verdict": "FAIL",
                            "feasible": False,
                            "status": "failed",
                            "fidelity_tier": "helm",
                        },
                        level=Level.PARSED,
                    )
                ],
                content_sha256=f"sha_f_{i}",
                connector_id="test",
                connector_version="1",
            )
        st2.commit()

        clear_failure_radar_cache()
        t0 = time.perf_counter()
        first = check_candidate_risk(st2, template="bpf_perf", params={"gap_mm": 0.22, "w_mm": 1.02})
        cold_ms = (time.perf_counter() - t0) * 1000.0
        assert "risk_score" in first and first["risk_score"] > 0.0

        t1 = time.perf_counter()
        for _ in range(10):
            warm = check_candidate_risk(st2, template="bpf_perf", params={"gap_mm": 0.22, "w_mm": 1.02})
        warm_ms = ((time.perf_counter() - t1) * 1000.0) / 10.0
        assert warm["risk_score"] == first["risk_score"]
        assert warm_ms < 5.0 or (cold_ms / max(warm_ms, 1e-6)) >= 10.0

        # Inserting a brand-new record immediately invalidates cache.
        fid_new = file_id_for("pub", "f_new.json")
        st2.upsert_file(
            FileRecord(
                path=None, rel_path="f_new.json", name="f_new.json", ext="json",
                size=10, mtime_ns=999, content_sha256="sha_f_new", root_id="pub", root_path=None,
            )
        )
        st2.replace_assets(
            fid_new,
            [
                AssetDraft(
                    kind="design_run",
                    title="fail_new",
                    locator="rfpack",
                    text="new failure",
                    fields={
                        "template_family": "other_tpl",
                        "params": {"gap_mm": 0.5, "w_mm": 1.5},
                        "s21_min_db": -12.0,
                        "verdict": "FAIL",
                        "feasible": False,
                        "status": "failed",
                        "fidelity_tier": "helm",
                    },
                    level=Level.PARSED,
                )
            ],
            content_sha256="sha_f_new",
            connector_id="test",
            connector_version="1",
        )
        st2.commit()
        r_after = check_candidate_risk(st2, template="other_tpl", params={"gap_mm": 0.5, "w_mm": 1.5})
        assert r_after["risk_score"] > 0.0
    finally:
        st2.close()

    # (c) A-K3 non-saturation on 24-point mixed archive + (d) band-aware separation.
    st3 = Store.open(":memory:")
    try:
        st3.upsert_root("pub", "pub", "pub", False, {})
        # Tight failure core near (gap=0.22, w=1.00) + 1 far outlier at (0.85, 2.10)
        fail_pts = [(0.20 + (i % 5) * 0.01, 0.98 + (i % 4) * 0.015) for i in range(11)] + [(0.85, 2.10)]
        ok_pts = [(0.55 + (i % 4) * 0.03, 1.55 + (i % 3) * 0.05) for i in range(12)]
        idx = 0
        for pts, ok in ((fail_pts, False), (ok_pts, True)):
            for gap, w in pts:
                idx += 1
                fid = file_id_for("pub", f"m_{idx}.json")
                st3.upsert_file(
                    FileRecord(
                        path=None, rel_path=f"m_{idx}.json", name=f"m_{idx}.json", ext="json",
                        size=10, mtime_ns=idx, content_sha256=f"sha_m_{idx}", root_id="pub", root_path=None,
                    )
                )
                st3.replace_assets(
                    fid,
                    [
                        AssetDraft(
                            kind="design_run",
                            title=f"m_{idx}",
                            locator="rfpack",
                            text="mixed archive sample",
                            fields={
                                "template_family": "coupled_filter",
                                "band_ghz": [2.3, 2.5],
                                "params": {"gap_mm": gap, "w_mm": w},
                                "s11_max_db": -22.0 if ok else -4.0,
                                "verdict": "PASS" if ok else "FAIL",
                                "feasible": ok,
                                "status": "ok" if ok else "failed",
                                "fidelity_tier": "helm",
                            },
                            level=Level.PARSED,
                        )
                    ],
                    content_sha256=f"sha_m_{idx}",
                    connector_id="test",
                    connector_version="1",
                )
        st3.commit()

        probe_bad = check_candidate_risk(
            st3, template="coupled_filter", params={"gap_mm": 0.225, "w_mm": 1.005}, band_ghz=(2.3, 2.5)
        )
        probe_good = check_candidate_risk(
            st3, template="coupled_filter", params={"gap_mm": 0.60, "w_mm": 1.60}, band_ghz=(2.3, 2.5)
        )
        probe_other_band = check_candidate_risk(
            st3, template="coupled_filter", params={"gap_mm": 0.225, "w_mm": 1.005}, band_ghz=(5.5, 6.0)
        )
        assert probe_bad["risk_score"] >= 0.40
        assert probe_bad["overall_risk"] in ("moderate", "high")
        assert probe_good["risk_score"] < 0.15
        assert probe_good["overall_risk"] == "none"
        assert probe_good["warnings"] == []
        assert probe_other_band["risk_score"] == 0.0
        assert probe_other_band["overall_risk"] == "none"
    finally:
        st3.close()
        clear_failure_radar_cache()


def test_wave_a_audit_p1_confirmed_failure_with_incomplete_evidence_and_p2_band_len(tmp_path: object) -> None:
    import hashlib
    import zipfile
    from pathlib import Path

    import pytest

    from design_kb.analyzers.failure_radar import clear_failure_radar_cache
    from design_kb.contracts import AssetDraft, FileRecord, Level
    from design_kb.family_exchange import import_rfpack
    from design_kb.store import Store, file_id_for

    clear_failure_radar_cache()
    base = Path(str(tmp_path))

    def _write_rfpack(name: str, s2p: bytes, report: dict[str, object]) -> Path:
        dest = base / name
        files_map = {
            "accuracy_certificate": "accuracy_certificate.json",
            "geometry_spec": "geometry_spec.json",
            "contract_report": "contract_report.json",
        }
        manifest = {
            "schema_version": "1.0",
            "bundle_type": "rfauto_rfpack",
            "created_by": "rfauto-helm",
            "touchstone": "dut.s2p",
            "touchstone_sha256": hashlib.sha256(s2p).hexdigest(),
            "files": files_map,
        }
        with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("dut.s2p", s2p)
            zf.writestr("accuracy_certificate.json", json.dumps({"case": "audit_tpl"}))
            zf.writestr("geometry_spec.json", json.dumps({"params": {"w_mm": 1.2, "l_mm": 10.0}}))
            zf.writestr("contract_report.json", json.dumps(report))
            zf.writestr("manifest.json", json.dumps(manifest))
        return dest

    bad_s2p = (
        b"# GHz S DB R 50\n"
        b"2.0 -2.0 0.0 -18.0 0.0 -18.0 0.0 -2.0 0.0\n"
        b"3.0 -2.5 0.0 -18.5 0.0 -18.5 0.0 -2.5 0.0\n"
    )
    clean_s2p = (
        b"# GHz S DB R 50\n"
        b"2.0 -20.0 0.0 -0.2 0.0 -0.2 0.0 -20.0 0.0\n"
        b"3.0 -22.0 0.0 -0.2 0.0 -0.2 0.0 -22.0 0.0\n"
    )

    # 1. E2E import_rfpack: FAIL + spec_satisfied=False + partial_measured_mask -> KEEP real RF failure, NO passivity_or_contract_fail.
    st_fail = Store.open(":memory:")
    try:
        p_fail = _write_rfpack(
            "fail_partial.rfpack.zip",
            bad_s2p,
            {
                "overall_status": "FAIL",
                "exit_code": 1,
                "metadata": {
                    "credibility_states": {
                        "spec_satisfied": False,
                        "evidence_complete": False,
                        "physics_verified": None,
                        "blocking_reasons": ["partial_measured_mask"],
                    }
                },
                "results": [
                    {"rule": "spec.s21_min", "status": "FAIL", "margin": -15.0, "limit_db": -3.0},
                    {"rule": "core_rf.passivity", "status": "OUT_OF_SCOPE"},
                ],
            },
        )
        import_rfpack(st_fail, p_fail)
        rad = build_failure_radar(st_fail)
        assert rad["n_evidence_incomplete_skipped"] == 0
        assert rad["n_archetypes"] == 1
        arch = rad["archetypes"][0]
        assert "passivity_or_contract_fail" not in arch["symptom_signature"]
        assert "excessive_insertion_loss" in arch["symptom_signature"]
        assert arch["failure_domain"] == "physical_spec"
    finally:
        st_fail.close()

    # 2. E2E import_rfpack: pure OUT_OF_SCOPE (cv=0, spec_satisfied=None, clean S-params) -> STILL SKIPPED.
    st_oos = Store.open(":memory:")
    try:
        p_oos = _write_rfpack(
            "pure_oos.rfpack.zip",
            clean_s2p,
            {
                "overall_status": "OUT_OF_SCOPE",
                "exit_code": 0,
                "metadata": {
                    "credibility_states": {
                        "spec_satisfied": None,
                        "evidence_complete": False,
                        "physics_verified": False,
                        "blocking_reasons": ["partial_measured_mask"],
                    }
                },
                "results": [{"rule": "core_rf.passivity", "status": "OUT_OF_SCOPE"}],
            },
        )
        import_rfpack(st_oos, p_oos)
        rad_oos = build_failure_radar(st_oos)
        assert rad_oos["n_evidence_incomplete_skipped"] == 1
        assert rad_oos["n_archetypes"] == 0
    finally:
        st_oos.close()

    # 3. DB rows: (a) failed run + OUT_OF_SCOPE audit, (b) overall_status=FAIL + overall_status_failed + partial mask,
    #    (c) confirmed passivity_failed + partial mask -> physics_axiom.
    st_db = Store.open(":memory:")
    try:
        st_db.upsert_root("pub", "pub", "pub", False, {})
        cases = [
            (
                "db_failed_oos.json",
                {
                    "template_family": "t_a",
                    "params": {"w_mm": 1.0},
                    "feasible": False,
                    "status": "failed",
                    "s21_min_db": -20.0,
                    "s11_max_db": -1.0,
                    "contract_verified": False,
                    "contract_audit": {
                        "overall_status": "OUT_OF_SCOPE",
                        "evidence_complete": False,
                        "blocking_reasons": ["partial_measured_mask"],
                    },
                },
            ),
            (
                "db_fail_no_metrics.json",
                {
                    "template_family": "t_b",
                    "params": {"w_mm": 1.5},
                    "verdict": "FAIL",
                    "contract_verified": False,
                    "contract_audit": {
                        "overall_status": "FAIL",
                        "evidence_complete": False,
                        "blocking_reasons": ["overall_status_failed", "partial_measured_mask"],
                    },
                },
            ),
            (
                "db_confirmed_passivity.json",
                {
                    "template_family": "t_c",
                    "params": {"w_mm": 2.0},
                    "contract_verified": False,
                    "contract_audit": {
                        "overall_status": "HARD_VIOLATION",
                        "evidence_complete": False,
                        "blocking_reasons": ["passivity_failed", "partial_measured_mask"],
                    },
                },
            ),
        ]
        for idx, (rel, fields) in enumerate(cases):
            fid = file_id_for("pub", rel)
            st_db.upsert_file(
                FileRecord(
                    path=None, rel_path=rel, name=rel, ext="json",
                    size=10, mtime_ns=idx + 1, content_sha256=f"sha_{idx}", root_id="pub", root_path=None,
                )
            )
            st_db.replace_assets(
                fid,
                [
                    AssetDraft(
                        kind="design_run",
                        title=rel,
                        locator="rfpack",
                        text="partial passivity mask",
                        fields=fields,
                        level=Level.PARSED,
                    )
                ],
                content_sha256=f"sha_{idx}",
                connector_id="test",
                connector_version="1",
            )
        st_db.commit()
        rad_db = build_failure_radar(st_db)
        assert rad_db["n_evidence_incomplete_skipped"] == 0
        by_tpl = {a["templates"][0]: a for a in rad_db["archetypes"] if a["templates"]}
        assert "t_a" in by_tpl and "t_b" in by_tpl and "t_c" in by_tpl
        assert "excessive_insertion_loss" in by_tpl["t_a"]["symptom_signature"]
        assert "poor_return_loss" in by_tpl["t_a"]["symptom_signature"]
        assert "passivity_or_contract_fail" not in by_tpl["t_a"]["symptom_signature"]
        assert by_tpl["t_a"]["failure_domain"] == "physical_spec"
        assert "spec_margin_fail" in by_tpl["t_b"]["symptom_signature"]
        assert "passivity_or_contract_fail" not in by_tpl["t_b"]["symptom_signature"]
        assert by_tpl["t_b"]["failure_domain"] == "physical_spec"
        assert "passivity_or_contract_fail" in by_tpl["t_c"]["symptom_signature"]
        assert by_tpl["t_c"]["failure_domain"] == "physics_axiom"

        # 4. P2: _normalize_band_ghz rejects len != 2 (no silent truncation).
        with pytest.raises(ValueError, match="2-element"):
            build_failure_radar(st_db, band_ghz=(1.0, 2.0, 3.0))  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="2-element"):
            check_candidate_risk(st_db, template="t_a", params={"w_mm": 1.0}, band_ghz=(1.0,))  # type: ignore[arg-type]
    finally:
        st_db.close()
        clear_failure_radar_cache()


def test_mission_c_v5_oos_spec_satisfied_false_and_df_band_precedence(tmp_path: object) -> None:
    import hashlib
    import zipfile
    from pathlib import Path

    from design_kb.analyzers.failure_radar import clear_failure_radar_cache
    from design_kb.family_exchange import import_rfpack
    from design_kb.store import Store

    clear_failure_radar_cache()
    base = Path(str(tmp_path))

    # 1. Live Mission C v5 counterexample: partial-mask OUT_OF_SCOPE rfpack with
    #    spec_satisfied=False, evidence_complete=False, physics_verified=False,
    #    and wideband stopband S-params (2-12 GHz) must be SKIPPED.
    wb_s2p = (
        b"# GHz S DB R 50\n"
        b"2.0 -0.1 0.0 -55.0 0.0 -55.0 0.0 -0.1 0.0\n"
        b"7.5 -20.0 0.0 -0.5 0.0 -0.5 0.0 -20.0 0.0\n"
        b"12.0 -0.1 0.0 -55.0 0.0 -55.0 0.0 -0.1 0.0\n"
    )
    oos_zip = base / "fr_oos_blocked.rfpack.zip"
    manifest = {
        "schema_version": "1.0",
        "bundle_type": "rfauto_rfpack",
        "created_by": "rfauto-helm",
        "touchstone": "dut.s2p",
        "touchstone_sha256": hashlib.sha256(wb_s2p).hexdigest(),
        "files": {
            "accuracy_certificate": "accuracy_certificate.json",
            "geometry_spec": "geometry_spec.json",
            "contract_report": "contract_report.json",
        },
    }
    report = {
        "overall_status": "OUT_OF_SCOPE",
        "exit_code": 1,
        "metadata": {
            "credibility_states": {
                "overall_status": "OUT_OF_SCOPE",
                "physics_verified": False,
                "evidence_complete": False,
                "spec_satisfied": False,
                "blocking_reasons": [
                    "partial_measured_mask:passivity_necessary_only",
                    "partial_passivity_not_proven",
                ],
            }
        },
        "results": [{"rule": "core_rf.passivity", "status": "OUT_OF_SCOPE"}],
    }
    with zipfile.ZipFile(oos_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("dut.s2p", wb_s2p)
        zf.writestr("accuracy_certificate.json", json.dumps({"case": "coupled_filter"}))
        zf.writestr("geometry_spec.json", json.dumps({"params": {"w_mm": 1.0, "gap_mm": 0.2}}))
        zf.writestr("contract_report.json", json.dumps(report))
        zf.writestr("manifest.json", json.dumps(manifest))

    st_oos = Store.open(":memory:")
    try:
        import_rfpack(st_oos, oos_zip)
        rad_oos = build_failure_radar(st_oos, template="coupled_filter")
        assert rad_oos["n_evidence_incomplete_skipped"] == 1
        assert rad_oos["n_archetypes"] == 0
    finally:
        st_oos.close()

    # 2. Live Mission C v5 counterexample: df.band="6.5-9.0 GHz" (plus ".." / "to" / MHz variants)
    #    takes precedence over full Touchstone sweep span f_min_ghz=2.0, f_max_ghz=12.0.
    st_band = _make_memory_store()
    for aid, band_str in (
        ("b_dash", "6.5-9.0 GHz"),
        ("b_dots", "6.5..9.0 GHz"),
        ("b_to", "6.5 to 9.0 GHz"),
        ("b_mhz", "6500-9000 MHz"),
    ):
        st_band.conn.execute(
            "INSERT INTO design_facets "
            "(asset_id, template, run_id, f_min_ghz, f_max_ghz, band, solver, status, feasible, s11_max_db, contract_verified, params_json) "
            "VALUES (?, 'coupled_filter', ?, 2.0, 12.0, ?, 'helm', 'failed', 0, -4.0, 1, ?)",
            (aid, f"run_{aid}", band_str, json.dumps({"gap_mm": 0.22, "w_mm": 1.0})),
        )
    st_band.conn.commit()

    in_band = check_candidate_risk(
        st_band, template="coupled_filter", params={"gap_mm": 0.22, "w_mm": 1.0}, band_ghz=(7.0, 8.0)
    )
    far_band = check_candidate_risk(
        st_band, template="coupled_filter", params={"gap_mm": 0.22, "w_mm": 1.0}, band_ghz=(2.0, 3.0)
    )
    assert in_band["risk_score"] > 0.0
    assert in_band["warnings"]
    assert far_band["risk_score"] == 0.0
    assert far_band["overall_risk"] == "none"
    assert far_band["warnings"] == []
    rad_in = build_failure_radar(st_band, template="coupled_filter", band_ghz=(7.0, 8.0))
    assert rad_in["n_unique_failures"] == 4
    clear_failure_radar_cache()


def test_import_rfpack_populates_spec_band_without_inventing_from_sweep(tmp_path: object) -> None:
    import hashlib
    import zipfile
    from pathlib import Path

    from design_kb.analyzers.failure_radar import clear_failure_radar_cache
    from design_kb.family_exchange import import_rfpack
    from design_kb.store import Store

    clear_failure_radar_cache()
    base = Path(str(tmp_path))
    wb_s2p = (
        b"# GHz S DB R 50\n"
        b"2.0 -0.1 0.0 -55.0 0.0 -55.0 0.0 -0.1 0.0\n"
        b"7.5 -4.0 0.0 -8.0 0.0 -8.0 0.0 -4.0 0.0\n"
        b"12.0 -0.1 0.0 -55.0 0.0 -55.0 0.0 -0.1 0.0\n"
    )

    def _build_pack(name: str, *, manifest_extra: dict[str, object] | None = None, report_results: list[dict[str, object]] | None = None) -> Path:
        dest = base / name
        manifest: dict[str, object] = {
            "schema_version": "1.0",
            "bundle_type": "rfauto_rfpack",
            "created_by": "rfauto-helm",
            "touchstone": "dut.s2p",
            "touchstone_sha256": hashlib.sha256(wb_s2p).hexdigest(),
            "files": {
                "accuracy_certificate": "accuracy_certificate.json",
                "geometry_spec": "geometry_spec.json",
                "contract_report": "contract_report.json",
            },
        }
        if manifest_extra:
            manifest.update(manifest_extra)
        report = {
            "overall_status": "FAIL",
            "exit_code": 1,
            "metadata": {
                "credibility_states": {
                    "physics_verified": True,
                    "evidence_complete": True,
                    "spec_satisfied": False,
                    "signoff_eligible": False,
                    "blocking_reasons": [],
                }
            },
            "results": report_results or [{"rule_id": "spec.s21_min", "category": "spec", "status": "FAIL", "margin": -5.0}],
        }
        with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("dut.s2p", wb_s2p)
            zf.writestr("accuracy_certificate.json", json.dumps({"case": "coupled_filter"}))
            zf.writestr("geometry_spec.json", json.dumps({"params": {"w_mm": 1.0, "gap_mm": 0.22}}))
            zf.writestr("contract_report.json", json.dumps(report))
            zf.writestr("manifest.json", json.dumps(manifest))
        return dest

    # 1. Explicit manifest passband_ghz with 2-12 GHz Touchstone sweep
    st1 = Store.open(":memory:")
    try:
        import_rfpack(st1, _build_pack("with_manifest_band.rfpack.zip", manifest_extra={"passband_ghz": [6.5, 9.0]}))
        row = st1.conn.execute("SELECT band, f_min_ghz, f_max_ghz FROM design_facets").fetchone()
        assert row["band"] == "6.5-9 GHz"
        assert row["f_min_ghz"] == 2.0 and row["f_max_ghz"] == 12.0

        in_band = check_candidate_risk(
            st1, template="coupled_filter", params={"w_mm": 1.0, "gap_mm": 0.22}, band_ghz=(7.0, 8.0)
        )
        far_band = check_candidate_risk(
            st1, template="coupled_filter", params={"w_mm": 1.0, "gap_mm": 0.22}, band_ghz=(2.0, 3.0)
        )
        assert in_band["risk_score"] > 0.0 and in_band["warnings"]
        assert far_band["risk_score"] == 0.0 and far_band["overall_risk"] == "none" and far_band["warnings"] == []
    finally:
        st1.close()

    # 2. Explicit contract_report rule band_hz (no manifest band)
    st2 = Store.open(":memory:")
    try:
        import_rfpack(
            st2,
            _build_pack(
                "with_rule_band.rfpack.zip",
                report_results=[
                    {
                        "rule_id": "spec.s21_min",
                        "category": "spec",
                        "status": "FAIL",
                        "margin": -5.0,
                        "details": {"freq_range_hz": [6.5e9, 9.0e9]},
                    }
                ],
            ),
        )
        row2 = st2.conn.execute("SELECT band FROM design_facets").fetchone()
        assert row2["band"] == "6.5-9 GHz"
        far2 = check_candidate_risk(
            st2, template="coupled_filter", params={"w_mm": 1.0, "gap_mm": 0.22}, band_ghz=(2.0, 3.0)
        )
        assert far2["risk_score"] == 0.0
    finally:
        st2.close()

    # 3. No declared spec band -> df.band stays empty "" (never invented from sweep span)
    st3 = Store.open(":memory:")
    try:
        import_rfpack(st3, _build_pack("no_band.rfpack.zip"))
        row3 = st3.conn.execute("SELECT band, f_min_ghz, f_max_ghz FROM design_facets").fetchone()
        assert row3["band"] == ""
        assert row3["f_min_ghz"] == 2.0 and row3["f_max_ghz"] == 12.0
    finally:
        st3.close()
        clear_failure_radar_cache()
