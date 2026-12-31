"""Wave 9.3a deterministic adversarial Chinese-path, pollution, NDA, and fuzz stress suite."""

from __future__ import annotations

import hashlib
import json
import math
import random
import zipfile
from pathlib import Path
from typing import Any

from typer.testing import CliRunner

from design_kb.analyzers.failure_radar import build_failure_radar, check_candidate_risk
from design_kb.cli import app
from design_kb.contract_bridge import is_contract_untrusted_for_prior, resolve_contract_credibility
from design_kb.contracts import AssetDraft, FileRecord, Level
from design_kb.dataset_export import export_dataset
from design_kb.family_exchange import import_rfpack
from design_kb.plugins.rfauto import rfauto_kb_gate, rfauto_kb_hook, rfauto_kb_prior
from design_kb.priors import build_prior_spec, outcome_points_pack
from design_kb.search import SearchQuery, run_search, run_stats
from design_kb.service import prior_pack
from design_kb.store import Store, extract_design_facet, file_id_for
from design_kb.waveform_features import extract_waveform_features

_SEED = 20270101
_CLEAN_S2P = (
    b"# GHz S DB R 50\n"
    b"2.0 -18.0 0.0 -0.4 0.0 -0.4 0.0 -18.0 0.0\n"
    b"2.4 -24.0 0.0 -0.3 0.0 -0.3 0.0 -24.0 0.0\n"
    b"2.8 -18.0 0.0 -0.4 0.0 -0.4 0.0 -18.0 0.0\n"
)


def _insert_design_run(
    store: Store,
    *,
    root_id: str,
    rel_path: str,
    title: str,
    fields: dict[str, Any],
    text: str = "synthetic wave9 stress record",
    sha: str | None = None,
) -> str:
    digest = sha or hashlib.sha256(f"{root_id}:{rel_path}:{title}".encode()).hexdigest()
    fid = file_id_for(root_id, rel_path)
    store.upsert_file(
        FileRecord(
            path=None,
            rel_path=rel_path,
            name=Path(rel_path).name,
            ext="json",
            size=128,
            mtime_ns=1,
            content_sha256=digest,
            root_id=root_id,
            root_path=None,
        )
    )
    aids = store.replace_assets(
        fid,
        [AssetDraft(kind="design_run", title=title, locator="stress", text=text, fields=fields, level=Level.PARSED)],
        content_sha256=digest,
        connector_id="stress",
        connector_version="1",
    )
    return aids[0]


def _make_rfpack(
    dest: Path,
    *,
    template: str,
    params: dict[str, Any],
    cost: float | None,
    report: dict[str, Any],
    s2p: bytes = _CLEAN_S2P,
) -> Path:
    manifest: dict[str, Any] = {
        "schema_version": "1.0",
        "bundle_type": "rfauto_rfpack",
        "created_by": "rfauto-helm",
        "touchstone": "dut.s2p",
        "touchstone_sha256": hashlib.sha256(s2p).hexdigest(),
        "passband_ghz": [2.2, 2.6],
        "files": {
            "accuracy_certificate": "accuracy_certificate.json",
            "geometry_spec": "geometry_spec.json",
            "contract_report": "contract_report.json",
        },
    }
    if cost is not None:
        manifest["metrics"] = {"cost": cost}
    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("dut.s2p", s2p)
        zf.writestr("accuracy_certificate.json", json.dumps({"case": template}))
        zf.writestr("geometry_spec.json", json.dumps({"params": params}))
        zf.writestr("contract_report.json", json.dumps(report))
        zf.writestr("manifest.json", json.dumps(manifest))
    return dest


def test_wave9_bare_sqlite_zero_evidence_complete_and_chinese_stress_corpus(tmp_path: Path) -> None:
    """#588: Chinese-path mixed corpus verifying #569 P2, NDA isolation, 10x dedup, and 6-entrypoint parity."""
    rng = random.Random(_SEED)
    base = tmp_path / "中文压力测试_波次9"
    base.mkdir(parents=True)
    home = base / "库目录_中文"
    home.mkdir()
    pub_dir = base / "公开目录"
    nda_dir = base / "保密目录"
    pub_dir.mkdir()
    nda_dir.mkdir()

    # NDA file with unique sentinel token that must NEVER leak into any default surface.
    secret_tok = "XYZZY_CONFIDENTIAL_7741"
    (nda_dir / "secret.md").write_text(f"# Restricted\n{secret_tok}\n", encoding="utf-8")

    st = Store.open(home / "dkb.sqlite3")
    try:
        st.upsert_root("pub", "pub", str(pub_dir), False, {})
        st.upsert_root("nda", "nda", str(nda_dir), True, {})

        # 1. Bare top-level evidence_complete=False (NO contract_audit) — #569 P2 fix!
        #    SQLite json_extract returns integer 0, so prior_pack MUST still block it.
        _insert_design_run(
            st,
            root_id="pub",
            rel_path="bare_ec_false.json",
            title="bare_ec_false",
            fields={
                "template_family": "bare_ec_tpl",
                "feasible": True,
                "verdict": "PASS",
                "cost": 0.12,
                "evidence_complete": False,
                "fidelity_tier": "helm",
                "params": {"w_mm": 1.1, "l_mm": 9.5},
                "metrics": {"cost": 0.12, "s11_db_max_in_band": -19.0},
            },
        )
        assert is_contract_untrusted_for_prior({"evidence_complete": 0}) is True
        assert is_contract_untrusted_for_prior({"contract_audit": {"evidence_complete": 0}}) is True
        assert is_contract_untrusted_for_prior({"evidence_complete": False}) is True

        # 2. Verified PASS runs (complete evidence) + 10x exact copies sharing observation_id.
        good_ids: list[str] = []
        for idx in range(3):
            w = round(1.0 + rng.uniform(0.0, 0.4), 4)
            l_val = round(10.0 + rng.uniform(0.0, 2.0), 4)
            aid = _insert_design_run(
                st,
                root_id="pub",
                rel_path=f"good_{idx}.json",
                title=f"good_{idx}",
                fields={
                    "template_family": "mix_tpl",
                    "observation_id": f"obs_good_{idx}",
                    "feasible": True,
                    "verdict": "PASS",
                    "cost": 0.2 + 0.1 * idx,
                    "fidelity_tier": "helm",
                    "band": "2.2-2.6 GHz",
                    "params": {"w_mm": w, "l_mm": l_val},
                    "outcome": {"s11_db_max_in_band": -20.0 - idx},
                    "metrics": {"cost": 0.2 + 0.1 * idx, "s11_db_max_in_band": -20.0 - idx},
                    "contract_audit": {
                        "physics_verified": True,
                        "evidence_complete": True,
                        "signoff_eligible": True,
                        "overall_status": "PASS",
                        "blocking_reasons": [],
                    },
                },
            )
            good_ids.append(aid)

        # 10x duplicate copies of obs_good_0 (must collapse to 1 independent observation!)
        for dup in range(10):
            _insert_design_run(
                st,
                root_id="pub",
                rel_path=f"good_0_dup_{dup}.json",
                title=f"good_0_dup_{dup}",
                fields={
                    "template_family": "mix_tpl",
                    "observation_id": "obs_good_0",
                    "feasible": True,
                    "verdict": "PASS",
                    "cost": 0.2,
                    "fidelity_tier": "helm",
                    "band": "2.2-2.6 GHz",
                    "params": {"w_mm": 1.15, "l_mm": 10.5},
                    "metrics": {"cost": 0.2, "s11_db_max_in_band": -20.0},
                    "contract_audit": {
                        "physics_verified": True,
                        "evidence_complete": True,
                        "signoff_eligible": True,
                        "overall_status": "PASS",
                        "blocking_reasons": [],
                    },
                },
            )

        # 3. Complete-evidence spec-FAIL (contract_verified=1, feasible=0)
        aid_spec_fail = _insert_design_run(
            st,
            root_id="pub",
            rel_path="spec_fail.json",
            title="spec_fail",
            fields={
                "template_family": "mix_tpl",
                "feasible": False,
                "verdict": "FAIL",
                "status": "failed",
                "s11_max_db": -3.5,
                "fidelity_tier": "helm",
                "band": "2.2-2.6 GHz",
                "params": {"w_mm": 0.6, "l_mm": 14.0},
                "contract_audit": {
                    "physics_verified": True,
                    "evidence_complete": True,
                    "spec_satisfied": False,
                    "signoff_eligible": False,
                    "overall_status": "FAIL",
                    "blocking_reasons": ["spec_failed"],
                },
            },
        )

        # 4. Physics FAIL / hard violation (contract_verified=0)
        _insert_design_run(
            st,
            root_id="pub",
            rel_path="hard_viol.json",
            title="hard_viol",
            fields={
                "template_family": "mix_tpl",
                "feasible": False,
                "verdict": "HARD_VIOLATION",
                "fidelity_tier": "helm",
                "cost": 0.01,
                "band": "2.2-2.6 GHz",
                "params": {"w_mm": 0.5, "l_mm": 15.0},
                "outcome": {"s11_db_max_in_band": -30.0},
                "metrics": {"cost": 0.01, "s11_db_max_in_band": -30.0},
                "contract_audit": {
                    "physics_verified": False,
                    "evidence_complete": True,
                    "signoff_eligible": False,
                    "overall_status": "HARD_VIOLATION",
                    "blocking_reasons": ["passivity_failed"],
                },
            },
        )

        # 5. Incomplete / AMBIGUOUS / UNESTIMATED / bare evidence_complete=False under mix_tpl
        for label, audit, extra in (
            (
                "ambig",
                {
                    "physics_verified": True,
                    "evidence_complete": False,
                    "signoff_eligible": False,
                    "blocking_reasons": ["AMBIGUOUS_WITHIN_ERROR_BAR"],
                },
                {},
            ),
            (
                "unest",
                {
                    "physics_verified": True,
                    "evidence_complete": False,
                    "signoff_eligible": False,
                    "blocking_reasons": ["UNESTIMATED_ERROR_BAR"],
                },
                {},
            ),
            ("bare_ec", None, {"evidence_complete": False}),
        ):
            f_inc: dict[str, Any] = {
                "template_family": "mix_tpl",
                "feasible": True,
                "verdict": "PASS",
                "cost": 0.001,
                "fidelity_tier": "helm",
                "band": "2.2-2.6 GHz",
                "params": {"w_mm": 9.9, "l_mm": 99.9},
                "outcome": {"s11_db_max_in_band": -40.0},
                "metrics": {"cost": 0.001, "s11_db_max_in_band": -40.0},
                **extra,
            }
            if audit is not None:
                f_inc["contract_audit"] = audit
            _insert_design_run(st, root_id="pub", rel_path=f"inc_{label}.json", title=f"inc_{label}", fields=f_inc)

        # 6. NDA-tagged design_run with tempting cost=0.0001
        _insert_design_run(
            st,
            root_id="nda",
            rel_path="nda_best.json",
            title=secret_tok,
            text=f"confidential {secret_tok}",
            fields={
                "template_family": "nda_only_tpl",
                "feasible": True,
                "verdict": "PASS",
                "cost": 0.0001,
                "fidelity_tier": "helm",
                "params": {"w_mm": 4.2, "l_mm": 8.8},
                "metrics": {"cost": 0.0001, "s11_db_max_in_band": -50.0},
                "contract_audit": {
                    "physics_verified": True,
                    "evidence_complete": True,
                    "signoff_eligible": True,
                    "overall_status": "PASS",
                    "blocking_reasons": [],
                },
            },
        )
        # Also put NDA token under mix_tpl so it cannot sneak into mix_tpl priors!
        _insert_design_run(
            st,
            root_id="nda",
            rel_path="nda_mix.json",
            title=f"{secret_tok}_mix",
            text=f"confidential {secret_tok}",
            fields={
                "template_family": "mix_tpl",
                "feasible": True,
                "verdict": "PASS",
                "cost": 0.00001,
                "fidelity_tier": "helm",
                "params": {"w_mm": 7.7, "l_mm": 77.7},
                "outcome": {"s11_db_max_in_band": -60.0},
                "metrics": {"cost": 0.00001, "s11_db_max_in_band": -60.0},
                "contract_audit": {
                    "physics_verified": True,
                    "evidence_complete": True,
                    "signoff_eligible": True,
                    "overall_status": "PASS",
                    "blocking_reasons": [],
                },
            },
        )
        st.commit()

        # --- Assertions ---
        # #569 P2: bare_ec_tpl blocked across ALL 6 prior entrypoints!
        assert prior_pack(st, "bare_ec_tpl")["points"] == []
        assert outcome_points_pack(st, "bare_ec_tpl")["points"] == []
        assert build_prior_spec(st, "bare_ec_tpl")["diverse_seeds"] == []

        # mix_tpl: prior_pack dedups identical param vectors (keeps 4 vectors: good_0,
        # distinct-param dup of obs_good_0, good_1, good_2 so downstream Gold-5 stats
        # can report n_artifacts vs n_independent_observations); excludes all bad/incomplete/NDA.
        pk = prior_pack(st, "mix_tpl")
        assert len(pk["points"]) == 4
        assert pk["excluded"]["duplicates"] == 9
        for pt in pk["points"]:
            assert float(pt["cost"]) >= 0.2
            assert float(pt["params"]["w_mm"]) < 5.0
        sp = build_prior_spec(st, "mix_tpl")
        assert sp["stats"]["n_independent_observations"] == 3
        assert len(sp["diverse_seeds"]) == 3

        # Complete-evidence spec-FAIL kept contract_verified == 1
        sf_row = st.conn.execute(
            "SELECT contract_verified, feasible FROM design_facets WHERE asset_id = ?",
            (aid_spec_fail,),
        ).fetchone()
        assert sf_row is not None and sf_row["contract_verified"] == 1 and sf_row["feasible"] == 0

        # NDA isolation across search, stats, priors, failure_radar, and dataset_export
        hits, total = run_search(st, SearchQuery(text=secret_tok, limit=10))
        assert total == 0 and hits == []
        stats_groups = run_stats(st, SearchQuery(roots=["nda"]), "kind")
        assert stats_groups == []
        assert prior_pack(st, "nda_only_tpl")["points"] == []
        assert build_prior_spec(st, "nda_only_tpl")["diverse_seeds"] == []

        ds_out = base / "导出数据集"
        exp = export_dataset(st, ds_out, template="mix_tpl", points="runs")
        assert exp["card"]["filters"]["excluded"]["nda_root"] >= 1
        assert exp["card"]["filters"]["excluded"]["contract_unverified"] >= 4
        assert exp["rows"] == 3
        for p in ds_out.rglob("*"):
            if p.is_file():
                assert secret_tok not in p.read_text(encoding="utf-8", errors="ignore")

        # failure_radar: respects band_ghz and skips incomplete rows without crashing
        rad = build_failure_radar(st, template="mix_tpl", band_ghz=(2.2, 2.6))
        assert rad["n_archetypes"] >= 1
        far = check_candidate_risk(st, template="mix_tpl", params={"w_mm": 0.6, "l_mm": 14.0}, band_ghz=(9.0, 10.0))
        assert far["risk_score"] == 0.0
    finally:
        st.close()

    # Check plugin entrypoints against the same Chinese-path library
    assert rfauto_kb_gate.check({"dkb_home": str(home), "template": "bare_ec_tpl", "require_kb_prior": True})[
        "rfauto_kb_has_prior"
    ] is False
    assert rfauto_kb_gate.check({"dkb_home": str(home), "template": "nda_only_tpl", "require_kb_prior": True})[
        "rfauto_kb_has_prior"
    ] is False
    assert rfauto_kb_hook.on_event("pre_solve", {"dkb_home": str(home), "template": "bare_ec_tpl"})[
        "n_feasible_facets"
    ] == 0
    assert rfauto_kb_prior.query_priors({"dkb_home": str(home), "template": "bare_ec_tpl"})["diverse_seeds"] == []
    assert rfauto_kb_prior.query_priors({"dkb_home": str(home), "template": "nda_only_tpl"})["diverse_seeds"] == []
    q_mix = rfauto_kb_prior.query_priors({"dkb_home": str(home), "template": "mix_tpl", "n_diverse_seeds": 5})
    assert len(q_mix["diverse_seeds"]) == 3

    # CLI stats & search check on Chinese --home
    runner = CliRunner()
    res_s = runner.invoke(app, ["--home", str(home), "search", secret_tok, "--json"])
    assert res_s.exit_code == 0 and json.loads(res_s.output)["total"] == 0
    res_st = runner.invoke(app, ["--home", str(home), "stats", "--by", "kind", "--json"])
    assert res_st.exit_code == 0 and json.loads(res_st.output)["nda_roots_excluded"] == 1


def test_wave9_corrupt_rfpack_malformed_audit_and_waveform_fuzz(tmp_path: Path) -> None:
    """Crash resistance & zero poisoned DB state on corrupt rfpacks, malformed audits, and waveform fuzz."""
    base = tmp_path / "畸形测试_中文"
    base.mkdir(parents=True)

    # 1. Corrupt / truncated ZIP must fail cleanly without poisoning DB state.
    bad_zip = base / "truncated.rfpack.zip"
    bad_zip.write_bytes(b"PK\x03\x04\x14\x00\x00\x00truncated_garbage")
    st = Store.open(":memory:")
    try:
        try:
            import_rfpack(st, bad_zip)
        except Exception:
            pass
        assert st.conn.execute("SELECT COUNT(*) FROM assets").fetchone()[0] == 0

        # 2. Malformed contract_audit JSON structures must never yield contract_verified=1 or high_cred=True.
        for bad_rep in (
            {"overall_status": "PASS", "metadata": {"credibility_states": "not_a_dict"}},
            {"overall_status": "PASS", "metadata": {"credibility_states": {"physics_verified": "yes"}}},
            {"overall_status": "PASS", "results": "not_a_list"},
            {"overall_status": "PASS", "exit_code": "bad"},
            {"overall_status": "PASS", "exit_code": True},
        ):
            cred = resolve_contract_credibility(bad_rep)
            assert cred["high_cred"] is False
            assert cred["physics_verified"] is not True
            assert cred["signoff_eligible"] is not True
        for bad_fields in (
            {"template_family": "m", "contract_audit": {"physics_verified": True, "evidence_complete": 0}},
            {"template_family": "m", "contract_audit": {"physics_verified": "true"}},
            {"template_family": "m", "contract_audit": "corrupt"},
        ):
            f = extract_design_facet("design_run", bad_fields)
            assert f is not None and f["contract_verified"] != 1

        # 3. Valid rfpack imported cleanly alongside corrupt attempt stays unaffected.
        good_zip = _make_rfpack(
            base / "valid.rfpack.zip",
            template="fuzz_ok",
            params={"w_mm": 1.2},
            cost=0.3,
            report={
                "overall_status": "PASS",
                "exit_code": 0,
                "metadata": {
                    "credibility_states": {
                        "physics_verified": True,
                        "evidence_complete": True,
                        "spec_satisfied": True,
                        "signoff_eligible": True,
                        "blocking_reasons": [],
                    }
                },
                "results": [{"rule_id": "checks.forensics.passivity", "category": "forensics", "status": "PASS"}],
            },
        )
        imp = import_rfpack(st, good_zip)
        assert imp["asset_id"]
        assert len(prior_pack(st, "fuzz_ok")["points"]) == 1
    finally:
        st.close()

    # 4. Waveform feature extraction fuzzing (1-pt, 2-pt, flat, NaN/Inf, wideband + deep notch + OOB spur).
    rng = random.Random(_SEED)
    fuzz_cases: list[tuple[list[float], dict[str, list[complex]], int]] = [
        ([2.4e9], {"s11": [0.1 + 0j], "s21": [0.9 + 0j]}, 2),
        ([2.0e9, 3.0e9], {"s11": [0.1 + 0j, 0.08 + 0j], "s21": [0.95 + 0j, 0.94 + 0j]}, 2),
        ([1e9 + i * 1e8 for i in range(21)], {"s11": [0.05 + 0j] * 21, "s21": [0.98 + 0j] * 21}, 2),
        (
            [1e9 + i * 1e8 for i in range(21)],
            {
                "s11": [complex(float("nan"), 0.0) if i % 5 == 0 else complex(0.1, 0.0) for i in range(21)],
                "s21": [complex(float("inf"), 0.0) if i % 7 == 0 else complex(0.8, 0.0) for i in range(21)],
            },
            2,
        ),
        (
            [0.3e9 + i * (2.7e9 / 200) for i in range(201)],
            {
                "s11": [complex(0.9 * rng.random(), 0.1 * rng.random()) for _ in range(201)],
                "s21": [
                    complex(0.95, 0.0)
                    if abs((0.3 + i * (2.7 / 200)) - 1.0) < 0.03
                    else (
                        complex(1e-5, 0.0)
                        if abs((0.3 + i * (2.7 / 200)) - 1.5) < 0.02
                        else (complex(0.12, 0.0) if abs((0.3 + i * (2.7 / 200)) - 2.5) < 0.05 else complex(1e-4, 0.0))
                    )
                    for i in range(201)
                ],
            },
            2,
        ),
    ]
    for freqs, traces, n_ports in fuzz_cases:
        out = extract_waveform_features(freqs, traces, n_ports=n_ports)
        # Must strictly serialize with allow_nan=False!
        json.dumps(out, allow_nan=False)
        for key in ("f_res_ghz", "q_loaded", "s21_ripple_db", "gd_mean_ns", "gd_ripple_ns"):
            val = out.get(key)
            if val is not None:
                assert math.isfinite(float(val)), f"non-finite {key}={val}"
