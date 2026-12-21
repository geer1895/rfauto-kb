from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from design_kb.cli import app
from design_kb.contracts import AssetDraft, FileRecord
from design_kb.finder import compare_s_param_curves, find_by_spec
from design_kb.service import verify_answer_citations
from design_kb.store import Store


def _seed_finder_store(tmp_path: Path) -> Store:
    store = Store.open(tmp_path / "dkb.sqlite3")
    runs = tmp_path / "runs"
    runs.mkdir(exist_ok=True)
    store.upsert_root("runs", "runs", str(runs), False, {})

    entries = (
        ("r_fake/meta.json", "fake", "wilkinson_power_divider", [2.3, 2.5], "ro4350b", -30.0, -3.1, 3),
        ("r_hfss/meta.json", "hfss", "wilkinson_power_divider", [2.3, 2.5], "ro4350b", -15.8, -3.3, 3),
        ("r_oe/meta.json", "openems", "branchline_coupler", [2.3, 2.5], "ro4350b", -19.2, -3.2, 4),
        ("r_oob/meta.json", "openems", "branchline_coupler", [5.7, 5.9], "fr4", -22.0, -3.4, 4),
        ("r_poor/meta.json", "hfss", "patch_antenna", [2.3, 2.5], "ro4350b", -7.5, None, 1),
    )
    for idx, (rel, tier, tpl, band, sub, s11, s21, ports) in enumerate(entries, start=1):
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
        outcome = {"s11_db_max_in_band": s11}
        if s21 is not None:
            outcome["s21_db_mean_in_band"] = s21
        store.replace_assets(
            fid,
            [
                AssetDraft(
                    kind="design_run",
                    title=f"{tpl} {tier}",
                    locator="run",
                    text=f"{tpl} {tier} s11={s11}",
                    fields={
                        "run_id": f"run_{idx}",
                        "template_family": tpl,
                        "fidelity_tier": tier,
                        "channel": tier,
                        "band_ghz": band,
                        "substrate": sub,
                        "n_ports": ports,
                        "cost": 0.0 if s11 <= -15 else 2.0,
                        "params": {"arm_len_mm": 18.5 + idx * 0.2},
                        "outcome": outcome,
                    },
                )
            ],
            content_sha256=f"{idx}".ljust(64, "0")[:64],
            connector_id="test",
            connector_version="1",
        )
    store.commit()
    return store


def test_find_by_spec_filters_real_solvers_band_s11_ports_and_citations(tmp_path: Path) -> None:
    store = _seed_finder_store(tmp_path)
    res = find_by_spec(store, band_ghz=[2.3, 2.5], s11_max_db=-15.0, substrate="ro4350b")
    # Fake and out-of-band (-22@5.8GHz) and poor (-7.5 dB) are excluded
    assert res["total_matches"] == 2
    assert res["hits"][0]["template_family"] == "branchline_coupler"  # better S11 margin (-19.2 vs -15.8)
    assert res["hits"][0]["spec_check"]["s11_margin_db"] == pytest.approx(4.2)

    ports4 = find_by_spec(store, band_ghz=[2.3, 2.5], s11_max_db=-15.0, n_ports=4)
    assert ports4["total_matches"] == 1 and ports4["hits"][0]["template_family"] == "branchline_coupler"

    ver = verify_answer_citations(store, res["citations"])
    assert ver["total"] == 2 and ver["failed"] == 0
    store.close()

    runner = CliRunner()
    cli_res = runner.invoke(
        app,
        ["--home", str(tmp_path), "find-design", "--band", "2.3", "2.5", "--s11-max", "-15", "--json"],
    )
    assert cli_res.exit_code == 0, cli_res.stdout + cli_res.stderr
    assert json.loads(cli_res.stdout)["total_matches"] == 2


def test_compare_s_param_curves_handles_touchstone_and_csv(tmp_path: Path) -> None:
    s2p = tmp_path / "meas.s2p"
    s2p.write_text(
        "# GHZ S DB R 50\n"
        "2.3 -12.0 0.0 -3.2 -90.0 -3.2 -90.0 -12.0 0.0\n"
        "2.4 -20.0 0.0 -3.1 -90.0 -3.1 -90.0 -20.0 0.0\n"
        "2.5 -14.0 0.0 -3.2 -90.0 -3.2 -90.0 -14.0 0.0\n",
        encoding="utf-8",
    )
    csv_f = tmp_path / "sim.csv"
    csv_f.write_text(
        "freq_hz,s11_db,s21_db\n"
        "2.3e9,-12.5,-3.25\n"
        "2.4e9,-21.0,-3.15\n"
        "2.5e9,-14.5,-3.25\n",
        encoding="utf-8",
    )
    rep = compare_s_param_curves(s2p, csv_f, band_ghz=[2.3, 2.5])
    assert rep["derived"] is True
    assert rep["s11_db_corr"] > 0.99
    assert rep["s11_db_rmse"] < 1.0
    assert rep["s21_db_mae"] == pytest.approx(0.05)


def test_compare_s_param_curves_rejects_non_s_and_works_without_numpy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    z2p = tmp_path / "imp.s2p"
    z2p.write_text(
        "# GHZ Z RI R 50\n1.0 50 0 0 0 0 0 50 0\n2.0 50 0 0 0 0 0 50 0\n",
        encoding="utf-8",
    )
    s2p = tmp_path / "ok.s2p"
    s2p.write_text(
        "# GHZ S DB R 50\n1.0 -10 0 -1 0 -1 0 -10 0\n2.0 -20 0 -0.5 0 -0.5 0 -20 0\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="unsupported Touchstone parameter type 'Z'"):
        compare_s_param_curves(z2p, s2p)

    monkeypatch.setitem(sys.modules, "numpy", None)
    rep = compare_s_param_curves(s2p, s2p)
    assert rep["derived"] is True
    assert rep["s11_db_rmse"] == 0.0
    assert rep["s11_db_corr"] == pytest.approx(1.0)
