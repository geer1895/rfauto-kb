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
