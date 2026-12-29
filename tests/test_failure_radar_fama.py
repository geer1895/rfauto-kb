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
