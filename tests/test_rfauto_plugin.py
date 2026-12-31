from __future__ import annotations

import sqlite3
import tomllib
from pathlib import Path
from unittest.mock import patch

from design_kb.config import LibraryConfig, RootConfig
from design_kb.contracts import AssetDraft
from design_kb.plugins import RfAutoKbPrior, rfauto_kb_gate, rfauto_kb_hook, rfauto_kb_prior
from design_kb.store import Store


def test_hook_and_gate_are_preinstantiated_stateless_singletons() -> None:
    assert rfauto_kb_hook.name == "kb"
    assert callable(rfauto_kb_hook.on_event)
    assert rfauto_kb_gate.name == "rfauto_kb"
    assert callable(rfauto_kb_gate.check)
    assert callable(rfauto_kb_gate)
    assert isinstance(rfauto_kb_prior, RfAutoKbPrior)
    assert rfauto_kb_prior.name == "rfauto-kb"
    assert callable(rfauto_kb_prior.query_priors)

    pyproject = tomllib.loads(
        (Path(__file__).resolve().parent.parent / "pyproject.toml").read_text(encoding="utf-8")
    )
    assert (
        pyproject["project"]["entry-points"]["rfauto.priors"]["rfauto-kb"]
        == "design_kb.plugins.rfauto:rfauto_kb_prior"
    )


def test_hook_and_gate_skip_safely_without_configured_library(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.delenv("DKB_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "fakehome"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "fakehome"))

    res = rfauto_kb_hook.on_event("pre_solve", {"template": "wilkinson_power_divider"})
    assert res["ok"] is True and res["skipped"] is True

    gate_res = rfauto_kb_gate.check({"template": "wilkinson_power_divider"})
    assert gate_res == {"rfauto_kb_applicable": True}
    assert all(type(v) is bool for v in gate_res.values())

    prior_res = rfauto_kb_prior.query_priors({"template": "wilkinson_power_divider"})
    assert prior_res["skipped"] is True
    assert prior_res["reason"] == "no_library_configured"
    assert prior_res["recorded_bounds"] == {}
    assert prior_res["diverse_seeds"] == []
    assert prior_res["pibo_prior_density"] is None
    assert prior_res["derived"] is True
    assert prior_res["not_a_solver_result"] is True
    assert not (tmp_path / "fakehome" / ".design-kb").exists()


def test_hook_pre_solve_and_outcome_receipt_and_gate_with_library(tmp_path: Path) -> None:
    home = tmp_path / "lib"
    data = tmp_path / "data"
    data.mkdir()
    store = Store.open(home / "dkb.sqlite3")
    ids = store.replace_assets(
        "f1",
        [
            AssetDraft(
                kind="design_run",
                title="wilkinson run 1",
                locator="run",
                text="good run",
                fields={
                    "template_family": "wilkinson_power_divider",
                    "band_ghz": [2.3, 2.5],
                    "substrate": "rogers4350b",
                    "verdict": "PASS",
                    "cost": 0.42,
                    "metrics_recorded": {"s11_db_max_in_band": -22.5},
                },
            )
        ],
        content_sha256="h1",
        connector_id="rfauto_run",
        connector_version="1",
    )
    store.add_note(
        "Keep resistor close to junction.",
        [(ids[0], "good run")],
        scope_template="wilkinson_power_divider",
        scope_band="2.3-2.5",
    )
    store.commit()
    store.close()
    cfg = LibraryConfig(home=home, roots=[RootConfig(name="demo", path=data)])
    cfg.save()

    pre = rfauto_kb_hook.on_event(
        "pre_solve",
        {
            "dkb_home": str(home),
            "template": "wilkinson_power_divider",
            "band": "2.3-2.5",
            "substrate": "rogers4350b",
        },
    )
    assert pre["ok"] is True and pre["skipped"] is False
    assert pre["n_feasible_facets"] == 1
    assert len(pre["approved_notes"]) == 1

    post = rfauto_kb_hook.on_event(
        "run_completed",
        {
            "dkb_home": str(home),
            "outcome_receipt": {
                "prior_asset_id": ids[0],
                "outcome_asset_id": "run:new_01",
                "validated": True,
            },
        },
    )
    assert post["outcome_receipt"]["recorded"] is True
    assert post["outcome_receipt"]["rel"] == "validated_by"

    gate_ok = rfauto_kb_gate.check(
        {"dkb_home": str(home), "template": "wilkinson_power_divider"}
    )
    assert gate_ok == {"rfauto_kb_applicable": True, "rfauto_kb_has_prior": True}
    assert all(type(v) is bool for v in gate_ok.values())

    gate_bad = rfauto_kb_gate.check(
        {
            "dkb_home": str(home),
            "template": "wilkinson_power_divider",
            "contract_audit": {"physics_verified": False},
        }
    )
    assert gate_bad["rfauto_kb_physics_verified"] is False
    assert all(type(v) is bool for v in gate_bad.values())


def test_hook_and_gate_support_model_type_and_cold_start_policy(tmp_path: Path) -> None:
    home = tmp_path / "lib"
    data = tmp_path / "data"
    data.mkdir()
    store = Store.open(home / "dkb.sqlite3")
    store.replace_assets(
        "f1",
        [
            AssetDraft(
                kind="design_run",
                title="wilkinson run 1",
                locator="run",
                text="good run",
                fields={
                    "template_family": "wilkinson_power_divider",
                    "band_ghz": [2.3, 2.5],
                    "substrate": "rogers4350b",
                    "verdict": "PASS",
                    "cost": 0.42,
                    "metrics_recorded": {"s11_db_max_in_band": -22.5},
                },
            )
        ],
        content_sha256="h1",
        connector_id="rfauto_run",
        connector_version="1",
    )
    store.commit()
    store.close()
    LibraryConfig(home=home, roots=[RootConfig(name="demo", path=data)]).save()

    pre = rfauto_kb_hook.on_event(
        "pre_solve",
        {"dkb_home": str(home), "model_type": "wilkinson_power_divider"},
    )
    assert pre["ok"] is True and pre["skipped"] is False
    assert pre["template"] == "wilkinson_power_divider"
    assert pre["n_feasible_facets"] == 1

    gate_known = rfauto_kb_gate.check(
        {"dkb_home": str(home), "model_type": "wilkinson_power_divider"}
    )
    assert gate_known == {"rfauto_kb_applicable": True, "rfauto_kb_has_prior": True}
    assert all(type(v) is bool for v in gate_known.values())

    gate_cold = rfauto_kb_gate.check(
        {"dkb_home": str(home), "model_type": "brand_new_unseen_filter"}
    )
    assert gate_cold == {"rfauto_kb_applicable": True, "rfauto_kb_cold_start_allowed": True}
    assert all(type(v) is bool for v in gate_cold.values())

    gate_strict = rfauto_kb_gate.check(
        {
            "dkb_home": str(home),
            "model_type": "brand_new_unseen_filter",
            "require_kb_prior": True,
        }
    )
    assert gate_strict == {"rfauto_kb_applicable": True, "rfauto_kb_has_prior": False}
    assert all(type(v) is bool for v in gate_strict.values())

    class bool_:
        def __init__(self, val: bool) -> None:
            self._v = val

        def __bool__(self) -> bool:
            return self._v

    gate_unverified = rfauto_kb_gate.check(
        {
            "dkb_home": str(home),
            "model_type": "brand_new_unseen_filter",
            "physics_verified": bool_(False),
        }
    )
    assert gate_unverified == {
        "rfauto_kb_applicable": True,
        "rfauto_kb_physics_verified": False,
    }
    assert all(type(v) is bool for v in gate_unverified.values())


def test_prior_plugin_queries_seeded_library_readonly(tmp_path: Path) -> None:
    home = tmp_path / "lib"
    data = tmp_path / "data"
    data.mkdir()
    store = Store.open(home / "dkb.sqlite3")
    drafts = []
    for idx, (arm_len, gap_mm, cost, s11) in enumerate(
        [(18.5, 0.4, 0.30, -24.0), (20.0, 0.5, 0.25, -26.0), (21.5, 0.6, 0.45, -20.0), (22.5, 0.7, 0.60, -18.0)],
        start=1,
    ):
        drafts.append(
            AssetDraft(
                kind="design_run",
                title=f"wilkinson run {idx}",
                locator=f"run_{idx}",
                text=f"cost: {cost}",
                fields={
                    "run_id": f"run_{idx}",
                    "template_family": "wilkinson_power_divider",
                    "fidelity_tier": "hfss",
                    "real_solver": True,
                    "band_ghz": [2.3, 2.5],
                    "substrate": "rogers4350b",
                    "verdict": "PASS",
                    "cost": cost,
                    "params": {"arm_len_mm": arm_len, "gap_mm": gap_mm},
                    "outcome": {"s11_db_max_in_band": s11},
                    "bounds": {
                        "arm_len_mm": {"low": 16.0, "high": 25.0},
                        "gap_mm": {"low": 0.2, "high": 1.0},
                    },
                },
            )
        )
    store.replace_assets("f1", drafts, content_sha256="h1", connector_id="rfauto_run", connector_version="4")
    store.commit()
    store.close()
    LibraryConfig(home=home, roots=[RootConfig(name="demo", path=data)]).save()

    missing_tpl = rfauto_kb_prior.query_priors({"dkb_home": str(home)})
    assert missing_tpl["skipped"] is True and missing_tpl["reason"] == "missing_template"

    uris_seen: list[str] = []
    real_connect = sqlite3.connect

    def spy_connect(database, *args, **kwargs):
        uris_seen.append(str(database))
        return real_connect(database, *args, **kwargs)

    with patch("design_kb.plugins.rfauto.sqlite3.connect", side_effect=spy_connect):
        res = rfauto_kb_prior.query_priors(
            {
                "dkb_home": str(home),
                "model_type": "wilkinson_power_divider",
                "band_ghz": [2.3, 2.5],
                "n_diverse_seeds": 2,
            }
        )
        empty = rfauto_kb_prior.query_priors(
            {"dkb_home": str(home), "family": "unseen_cavity_filter"}
        )

    assert len(uris_seen) == 2
    assert all("mode=ro" in uri for uri in uris_seen)

    assert res["skipped"] is False
    assert res["derived"] is True
    assert res["not_a_solver_result"] is True
    assert res["fallback"] is False
    assert "arm_len_mm" in res["recorded_bounds"]
    assert "gap_mm" in res["recorded_bounds"]
    for spec in res["recorded_bounds"].values():
        assert set(spec.keys()) == {"low", "high", "log"}
        assert spec["log"] is False
        assert spec["low"] < spec["high"]
    assert len(res["diverse_seeds"]) == 2
    for seed in res["diverse_seeds"]:
        assert isinstance(seed, dict)
        assert all(isinstance(v, float) for v in seed.values())
    density = res["pibo_prior_density"]
    assert density is not None
    assert density["distribution"] == "truncnorm"
    assert density["derived"] is True
    assert density["not_a_solver_result"] is True
    assert "arm_len_mm" in density["params"]

    assert empty["skipped"] is False
    assert empty["fallback"] is True
    assert empty["recorded_bounds"] == {}
    assert empty["diverse_seeds"] == []
    assert empty["pibo_prior_density"] is None


def test_p1_3_kb_gate_hook_exclude_incomplete_evidence_and_colon_blockers(tmp_path: Path) -> None:
    """#554/#556: feasible=1 + contract_verified=None + evidence_complete=False must not enter KB gate/hook priors."""
    from design_kb.contract_bridge import audit_has_incomplete_evidence
    from design_kb.contracts import AssetDraft, FileRecord, Level
    from design_kb.plugins.rfauto import rfauto_kb_gate, rfauto_kb_hook
    from design_kb.store import Store, file_id_for

    # 1. Colon-suffixed & error-bar blocking_reasons classification
    for reason in (
        "core_forensics_out_of_scope:reciprocity",
        "overall_out_of_scope:partial",
        "spec.s21:no_band_samples",
        "spec.s11:insufficient_band_coverage",
        "error_bar:unestimated",
        "error_bar:ambiguous",
        "AMBIGUOUS_WITHIN_ERROR_BAR",
        "UNESTIMATED_ERROR_BAR",
    ):
        assert audit_has_incomplete_evidence({"blocking_reasons": [reason]}) is True, reason
    assert audit_has_incomplete_evidence({"blocking_reasons": ["error_bar:certified_fail"]}) is False
    assert audit_has_incomplete_evidence({"blocking_reasons": ["spec_failed"]}) is False

    # 2. Live DB: incomplete-evidence feasible=1 row with contract_verified=None MUST be excluded
    home = tmp_path / "p1_3_lib"
    home.mkdir()
    st = Store.open(home / "dkb.sqlite3")
    try:
        st.upsert_root("pub", "pub", "pub", False, {})
        fid = file_id_for("pub", "inc.json")
        st.upsert_file(
            FileRecord(
                path=None, rel_path="inc.json", name="inc.json", ext="json",
                size=10, mtime_ns=1, content_sha256="sha_inc", root_id="pub", root_path=None,
            )
        )
        st.replace_assets(
            fid,
            [
                AssetDraft(
                    kind="design_point",
                    title="incomplete_feasible",
                    locator="test",
                    text="incomplete evidence sample",
                    fields={
                        "template_family": "inc_tpl",
                        "feasible": True,
                        "params": {"w_mm": 1.2},
                        "contract_audit": {
                            "physics_verified": True,
                            "evidence_complete": False,
                            "signoff_eligible": False,
                            "blocking_reasons": ["error_bar:ambiguous"],
                        },
                    },
                    level=Level.PARSED,
                )
            ],
            content_sha256="sha_inc",
            connector_id="test",
            connector_version="1",
        )
        st.commit()
    finally:
        st.close()

    gate_res = rfauto_kb_gate.check({"dkb_home": str(home), "template": "inc_tpl", "require_kb_prior": True})
    assert gate_res == {"rfauto_kb_applicable": True, "rfauto_kb_has_prior": False}
    hook_res = rfauto_kb_hook.on_event("pre_solve", {"dkb_home": str(home), "template": "inc_tpl"})
    assert hook_res["n_feasible_facets"] == 0
    assert hook_res["feasible_samples"] == []

    # 3. Genuine legacy feasible=1 row with NO contract_audit remains accepted
    st2 = Store.open(home / "dkb.sqlite3")
    try:
        fid_leg = file_id_for("pub", "leg.json")
        st2.upsert_file(
            FileRecord(
                path=None, rel_path="leg.json", name="leg.json", ext="json",
                size=10, mtime_ns=2, content_sha256="sha_leg", root_id="pub", root_path=None,
            )
        )
        st2.replace_assets(
            fid_leg,
            [
                AssetDraft(
                    kind="design_point",
                    title="legacy_feasible",
                    locator="test",
                    text="legacy sample",
                    fields={"template_family": "inc_tpl", "feasible": True, "params": {"w_mm": 1.5}},
                    level=Level.PARSED,
                )
            ],
            content_sha256="sha_leg",
            connector_id="test",
            connector_version="1",
        )
        st2.commit()
    finally:
        st2.close()

    gate_after = rfauto_kb_gate.check({"dkb_home": str(home), "template": "inc_tpl"})
    assert gate_after == {"rfauto_kb_applicable": True, "rfauto_kb_has_prior": True}
    hook_after = rfauto_kb_hook.on_event("pre_solve", {"dkb_home": str(home), "template": "inc_tpl"})
    assert hook_after["n_feasible_facets"] == 1


def test_p1_prior_pack_outcome_points_and_plugin_prior_block_incomplete_evidence(tmp_path: Path) -> None:
    """#561: rfauto_kb_prior / build_prior_spec / prior_pack / outcome_points_pack exclude N-6 incomplete rows."""
    from design_kb.contracts import AssetDraft, FileRecord, Level
    from design_kb.plugins.rfauto import rfauto_kb_prior
    from design_kb.priors import build_prior_spec, outcome_points_pack
    from design_kb.service import prior_pack
    from design_kb.store import Store, file_id_for

    home = tmp_path / "p1_prior_lib"
    home.mkdir()
    st = Store.open(home / "dkb.sqlite3")
    try:
        st.upsert_root("pub", "pub", "pub", False, {})
        idx = 0
        for tpl, audit in (
            (
                "inc_runs",
                {
                    "physics_verified": True,
                    "evidence_complete": False,
                    "signoff_eligible": False,
                    "blocking_reasons": ["error_bar:ambiguous"],
                },
            ),
            (
                "good_runs",
                {
                    "physics_verified": True,
                    "evidence_complete": True,
                    "signoff_eligible": True,
                    "blocking_reasons": [],
                },
            ),
            ("legacy_runs", None),
        ):
            for k in range(3):
                idx += 1
                rel = f"{tpl}_{k}.json"
                fid = file_id_for("pub", rel)
                st.upsert_file(
                    FileRecord(
                        path=None, rel_path=rel, name=rel, ext="json",
                        size=10, mtime_ns=idx, content_sha256=f"sha_{idx}", root_id="pub", root_path=None,
                    )
                )
                fields: dict[str, object] = {
                    "template_family": tpl,
                    "feasible": True,
                    "verdict": "PASS",
                    "cost": 0.1 + 0.05 * k,
                    "fidelity_tier": "helm",
                    "params": {"w_mm": 1.0 + 0.1 * k, "l_mm": 10.0 + 0.5 * k},
                    "metrics": {"cost": 0.1 + 0.05 * k, "s11_db_max_in_band": -18.0 - k},
                }
                if audit is not None:
                    fields["contract_audit"] = audit
                st.replace_assets(
                    fid,
                    [AssetDraft(kind="design_run", title=rel, locator="test", text=rel, fields=fields, level=Level.PARSED)],
                    content_sha256=f"sha_{idx}",
                    connector_id="test",
                    connector_version="1",
                )
        st.commit()

        # Blocked template: inc_runs
        assert prior_pack(st, "inc_runs")["points"] == []
        assert outcome_points_pack(st, "inc_runs")["points"] == []
        spec_inc = build_prior_spec(st, "inc_runs")
        assert spec_inc["fallback"] is True and spec_inc["diverse_seeds"] == []

        # Allowed templates: good_runs and legacy_runs
        assert len(prior_pack(st, "good_runs")["points"]) == 3
        assert len(outcome_points_pack(st, "good_runs")["points"]) == 3
        assert len(build_prior_spec(st, "good_runs")["diverse_seeds"]) == 3
        assert len(prior_pack(st, "legacy_runs")["points"]) == 3
        assert len(outcome_points_pack(st, "legacy_runs")["points"]) == 3
        assert len(build_prior_spec(st, "legacy_runs")["diverse_seeds"]) == 3
    finally:
        st.close()

    q_inc = rfauto_kb_prior.query_priors({"dkb_home": str(home), "template": "inc_runs", "n_diverse_seeds": 3})
    assert q_inc["diverse_seeds"] == []
    assert q_inc["recorded_bounds"] == {}
    assert q_inc["fallback"] is True

    q_good = rfauto_kb_prior.query_priors({"dkb_home": str(home), "template": "good_runs", "n_diverse_seeds": 3})
    assert len(q_good["diverse_seeds"]) == 3
    assert set(q_good["recorded_bounds"]) == {"l_mm", "w_mm"}

    q_leg = rfauto_kb_prior.query_priors({"dkb_home": str(home), "template": "legacy_runs", "n_diverse_seeds": 3})
    assert len(q_leg["diverse_seeds"]) == 3
    assert set(q_leg["recorded_bounds"]) == {"l_mm", "w_mm"}
