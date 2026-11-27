from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from design_kb.cli import app
from design_kb.compare import compare_assets
from design_kb.contracts import AssetDraft, FileRecord
from design_kb.service import verify_answer_citations
from design_kb.store import Store


def _seed_compare_store(tmp_path: Path) -> tuple[Store, list[str]]:
    store = Store.open(tmp_path / "dkb.sqlite3")
    runs = tmp_path / "runs"
    runs.mkdir(exist_ok=True)
    store.upsert_root("runs", "runs", str(runs), False, {})
    aids: list[str] = []
    for idx, (arm, s11) in enumerate([(18.0, -9.5), (19.0, -14.0), (20.0, -17.5)], start=1):
        rel = f"r{idx}/meta.json"
        rec = FileRecord(
            path=runs / rel,
            rel_path=rel,
            name="meta.json",
            ext="json",
            size=40,
            mtime_ns=1,
            content_sha256=f"{idx}".ljust(64, "0")[:64],
            root_id="runs",
            root_path=runs,
        )
        fid = store.upsert_file(rec)
        made = store.replace_assets(
            fid,
            [
                AssetDraft(
                    kind="design_run",
                    title=f"branchline r{idx}",
                    locator="run",
                    text=f"branchline_coupler r{idx} cost={2.0 / idx}",
                    fields={
                        "run_id": f"r{idx}",
                        "template_family": "branchline_coupler",
                        "fidelity_tier": "openems",
                        "channel": "openems",
                        "substrate": "ro4350b",
                        "cost": round(2.0 / idx, 3),
                        "params": {"arm_len_mm": arm, "series_w_mm": 1.87, "shunt_w_mm": 1.11},
                        "outcome": {"s11_db_max_in_band": s11},
                    },
                )
            ],
            content_sha256=f"{idx}".ljust(64, "0")[:64],
            connector_id="test",
            connector_version="1",
        )
        aids.append(made[0])
    store.commit()
    return store, aids


def test_compare_assets_computes_common_varying_deltas_and_citations(tmp_path: Path) -> None:
    store, aids = _seed_compare_store(tmp_path)

    with pytest.raises(ValueError):
        compare_assets(store, aids[:1])
    with pytest.raises(ValueError):
        compare_assets(store, [aids[0], "missing_asset"])

    two = compare_assets(store, aids[:2])
    assert two["n_assets"] == 2
    assert two["common_params"]["series_w_mm"] == 1.87
    assert two["varying_params"]["arm_len_mm"]["delta"] == 1.0
    slope_item = next(
        d for d in two["empirical_deltas"] if d["param"] == "arm_len_mm" and d["metric"] == "s11_db_max_in_band"
    )
    assert slope_item["derived"] is True and slope_item["slope"] == -4.5

    three = compare_assets(store, aids)
    corr_item = next(
        d for d in three["empirical_deltas"] if d["param"] == "arm_len_mm" and d["metric"] == "s11_db_max_in_band"
    )
    assert corr_item["pearson_r"] < -0.99

    ver = verify_answer_citations(store, three["citations"])
    assert ver["total"] == 3 and ver["failed"] == 0
    store.close()

    runner = CliRunner()
    res = runner.invoke(app, ["--home", str(tmp_path), "compare", *aids, "--json"])
    assert res.exit_code == 0, res.stdout + res.stderr
    assert json.loads(res.stdout)["shared_template_family"] == "branchline_coupler"
