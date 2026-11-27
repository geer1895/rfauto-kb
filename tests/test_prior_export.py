from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from design_kb.cli import app
from design_kb.contracts import AssetDraft, FileRecord
from design_kb.prior_export import build_prior_spec, pibo_prior_density
from design_kb.service import verify_answer_citations
from design_kb.store import Store


def _seed_prior_store(tmp_path: Path) -> Store:
    store = Store.open(tmp_path / "dkb.sqlite3")
    runs = tmp_path / "runs"
    runs.mkdir(exist_ok=True)
    store.upsert_root("runs", "runs", str(runs), False, {})

    samples = [
        ("r1", "openems", 0.2, 18.2, 0.36, 0.96, -14.8),
        ("r2", "openems", 0.4, 18.9, 0.38, 1.00, -14.2),
        ("r3", "openems", 0.6, 19.6, 0.40, 1.04, -13.9),
        ("r4", "openems", 0.8, 20.4, 0.41, 1.08, -13.1),
        ("r5", "hfss", 1.0, 21.1, 0.42, 1.12, -12.5),
        ("r6", "hfss", 2.0, 22.8, 0.27, 1.28, -8.5),  # outlier pulled down by IQR
    ]
    for rid, tier, cost, arm, ser, shu, s11 in samples:
        rel = f"{rid}/meta.json"
        rec = FileRecord(
            path=runs / rel,
            rel_path=rel,
            name="meta.json",
            ext="json",
            size=50,
            mtime_ns=1,
            content_sha256=rid.ljust(64, "0")[:64],
            root_id="runs",
            root_path=runs,
        )
        fid = store.upsert_file(rec)
        store.replace_assets(
            fid,
            [
                AssetDraft(
                    kind="design_run",
                    title=f"wilkinson {rid}",
                    locator="run",
                    text=f"wilkinson_power_divider {rid} cost={cost}",
                    fields={
                        "run_id": rid,
                        "template_family": "wilkinson_power_divider",
                        "fidelity_tier": tier,
                        "channel": tier,
                        "band_ghz": [2.3, 2.5],
                        "substrate": "ro4350b",
                        "cost": cost,
                        "params": {"arm_len_mm": arm, "series_w_mm": ser, "shunt_w_mm": shu},
                        "outcome": {"s11_db_max_in_band": s11},
                        "bounds": {
                            "arm_len_mm": {"low": 18.0, "high": 23.0},
                            "series_w_mm": {"low": 0.25, "high": 0.45},
                            "shunt_w_mm": {"low": 0.90, "high": 1.30},
                        },
                    },
                )
            ],
            content_sha256=rid.ljust(64, "0")[:64],
            connector_id="test",
            connector_version="1",
        )
    store.commit()
    return store


def test_build_prior_spec_emits_pibo_priors_diverse_seeds_and_drift_guard(tmp_path: Path) -> None:
    store = _seed_prior_store(tmp_path)

    # Disjoint target box triggers vintage drift warning
    drifted = build_prior_spec(
        store,
        "wilkinson_power_divider",
        target_bounds={"arm_len_mm": (17.0, 21.0), "series_w_mm": (0.50, 0.75), "shunt_w_mm": (0.90, 1.30)},
        n_diverse_seeds=3,
    )
    assert drifted["derived"] is True
    assert drifted["drift_guard"]["safe_to_tighten"] is False
    assert drifted["drift_guard"]["per_param_overlap"]["series_w_mm"] == 0.0
    assert any("series_w_mm" in w for w in drifted["drift_guard"]["warnings"])

    # Aligned target box clears drift guard and emits diverse seeds + verifiable citations
    aligned = build_prior_spec(
        store,
        "wilkinson_power_divider",
        target_bounds={"arm_len_mm": (18.0, 23.0), "series_w_mm": (0.25, 0.45), "shunt_w_mm": (0.90, 1.30)},
        n_diverse_seeds=3,
    )
    assert aligned["drift_guard"]["safe_to_tighten"] is True
    assert len(aligned["diverse_seeds"]) == 3
    # Farthest-point sampling includes both extreme ends and avoids clustering all seeds at one corner
    arms = [s["params"]["arm_len_mm"] for s in aligned["diverse_seeds"]]
    assert arms[0] == 18.2 and max(arms) - min(arms) >= 3.0

    # Density inside vs outside IQR bounds
    inside = {k: v["mu"] for k, v in aligned["pibo_priors"].items()}
    outside = {**inside, "series_w_mm": 0.99}
    assert pibo_prior_density(inside, aligned["pibo_priors"]) > 0.5
    assert pibo_prior_density(outside, aligned["pibo_priors"]) == 0.0

    ver = verify_answer_citations(store, aligned["citations"])
    assert ver["total"] == 3 and ver["failed"] == 0
    store.close()

    runner = CliRunner()
    cli_res = runner.invoke(
        app,
        [
            "--home",
            str(tmp_path),
            "prior-spec",
            "wilkinson_power_divider",
            "--target-bound",
            "series_w_mm=0.50:0.75",
            "--json",
        ],
    )
    assert cli_res.exit_code == 0, cli_res.stdout + cli_res.stderr
    payload = json.loads(cli_res.stdout)
    assert payload["drift_guard"]["safe_to_tighten"] is False
