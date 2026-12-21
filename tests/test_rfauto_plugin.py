from __future__ import annotations

from pathlib import Path

from design_kb.config import LibraryConfig, RootConfig
from design_kb.contracts import AssetDraft
from design_kb.plugins import rfauto_kb_gate, rfauto_kb_hook
from design_kb.store import Store


def test_hook_and_gate_are_preinstantiated_stateless_singletons() -> None:
    assert rfauto_kb_hook.name == "kb"
    assert callable(rfauto_kb_hook.on_event)
    assert rfauto_kb_gate.name == "rfauto_kb"
    assert callable(rfauto_kb_gate.check)
    assert callable(rfauto_kb_gate)


def test_hook_and_gate_skip_safely_without_configured_library(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.delenv("DKB_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "fakehome"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "fakehome"))

    res = rfauto_kb_hook.on_event("pre_solve", {"template": "wilkinson_power_divider"})
    assert res["ok"] is True and res["skipped"] is True

    gate_res = rfauto_kb_gate.check({"template": "wilkinson_power_divider"})
    assert gate_res == {"rfauto_kb_applicable": True}
    assert all(type(v) is bool for v in gate_res.values())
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
