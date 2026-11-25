from __future__ import annotations

import json
from pathlib import Path

import pytest

from conftest import file_row, make_ingestor
from design_kb.config import RootConfig
from design_kb.search import SearchQuery, run_search
from test_rfauto_point import sparams_csv
from test_rfauto_run import RECIPE_FULL, _base_meta, _dump, _write

STUDY = "tune_9eadef88_wilkinson_pd_v1"


def build_tuning_run(
    root: Path,
    rel: str,
    *,
    first_trial: int = 0,
    trials: tuple[tuple[float, float], ...] = ((19.87, 3.95), (20.1, 1.2), (21.0, 2.0)),
    with_calibration: bool = True,
) -> Path:
    """A tuning-study folder as it appears in the lake: meta, recipe, trials, calibration."""
    name = rel.rsplit("/", 1)[-1]
    folder = root / rel
    folder.mkdir(parents=True)
    _dump(folder / "meta.json", _base_meta(
        name, adapter="openems", study_name=STUDY, algorithm="tpe", optuna_seed=42, seed=None,
    ))
    _write(folder / "recipe.snapshot.yaml", RECIPE_FULL)
    for offset, (arm, cost) in enumerate(trials):
        trial = {
            "trial_number": first_trial + offset,
            "params": {"arm_len_mm": arm, "series_w_mm": 0.44},
            "metrics": {"s11_db_max_in_band": -11.27, "s21_db_mean_in_band": -3.83},
            "cost": cost,
        }
        if cost == 1.2:  # a point that came from the cache of another study
            trial.update(cache_hit=True, cache_provenance="computed",
                         cache_cross_study=True, cache_origin_study="other_study")
        _dump(folder / f"trials/trial_{first_trial + offset}.json", trial)
    _write(folder / "events.jsonl", json.dumps({"event": "trial", "data": {"best_cost": 1.2}}) + "\n")
    _write(folder / "results/fdtd/sparams.csv", sparams_csv(3))  # a curve one folder down
    if with_calibration:
        _dump(folder / "calibration/gate.json", {
            "verdict": "FAIL", "loocv": {"ok": True, "rho": 0.3833, "n_folds": 9, "skipped": 0},
            "rho_threshold": 0.8, "validation_max_delta": 2.4806, "n_samples": 9, "n_failures": 0,
        })
        _dump(folder / "calibration/samples.json", {
            "bounds": {"arm_len_mm": [18.0, 23.0], "series_w_mm": [0.25, 0.45]},
            "objectives": [{"metric": "s11_db", "band": [2.3, 2.5], "op": "max_below", "value": -15}],
            "samples": [
                {"params": {"arm_len_mm": 18.4, "series_w_mm": 0.3}, "metrics": {"s11_db_max_in_band": -8.1}},
                {"params": {"arm_len_mm": 20.2, "series_w_mm": 0.35}, "metrics": {"s11_db_max_in_band": -13.4}},
                {"params": {"arm_len_mm": 22.6, "series_w_mm": 0.4}, "metrics": {"s11_db_max_in_band": -9.9}},
            ],
            "design": {"kind": "lhs", "seed": 7},
        })
        _dump(folder / "calibration/surrogate.json", {
            "kind": "poly_ridge", "config": {"order": 2, "ridge_lambda": 0.1},
            "metric_keys": ["s11_db_max_in_band", "s21_db_mean_in_band"],
        })
        _write(folder / "calibration/openems_work/pt_1/sparams.csv", sparams_csv(2))
        _dump(folder / "calibration/openems_work/pt_1/sparams.mask.json", {
            "n_ports": 2, "excite_port": 1, "measured_mask": [[True, True], [True, True]],
            "reciprocity_filled": True, "symmetry_filled": False,
        })
        _write(folder / "calibration/openems_work/pt_1/fdtd/et.h5", "raw")
        _dump(folder / "gate.json", {"verdict": "PASS", "note": "written by the run itself"})
        _dump(folder / "autotune.json", {"best": {"cost": 0.9, "params": {"arm_len_mm": 20.0}}})
    return folder


def _assets(store, kind: str) -> list[dict]:
    return [
        {"title": row[0], "fields": json.loads(row[1]), "parent": row[2]}
        for row in store.conn.execute(
            "SELECT a.title, a.fields_json, fa.parent_asset_id FROM assets a "
            "JOIN file_assets fa ON fa.asset_id = a.asset_id WHERE a.kind = ?", (kind,)
        )
    ]


@pytest.fixture
def lake(tmp_path: Path, home: Path, data: Path):
    build_tuning_run(data, "20261021_201355_cdf3cb95")
    # The same study continues in another folder; trial numbers carry over.
    build_tuning_run(data, "20261021_202144_cdf3cb96", first_trial=3,
                     trials=((19.5, 4.4), (20.6, 1.9), (22.1, 3.1)), with_calibration=False)
    store, ingestor = make_ingestor(home)
    ingestor.scan(RootConfig(name="lake", path=data))
    return store


def test_each_trial_is_a_point_and_the_run_summarises_them(lake) -> None:
    runs = {a["fields"]["run_id"]: a["fields"] for a in _assets(lake, "design_run")}
    first = runs["20261021_201355_cdf3cb95"]
    assert first["study"] == STUDY and first["fidelity_tier"] == "openems"
    assert first["trials"] == {
        "n": 3, "first": 0, "last": 2, "cost_min": 1.2, "cost_max": 3.95, "cache_hits": 1,
        "best_by_recorded_cost": {
            "trial_number": 1, "cost": 1.2, "params": {"arm_len_mm": 20.1, "series_w_mm": 0.44},
            "metrics": {"s11_db_max_in_band": -11.27, "s21_db_mean_in_band": -3.83},
        },
    }
    second = runs["20261021_202144_cdf3cb96"]
    assert second["trials"]["first"] == 3 and second["trials"]["last"] == 5
    assert second["trials"]["best_by_recorded_cost"]["trial_number"] == 4
    assert second["calibration"] is None  # nothing was recorded there, so nothing is claimed

    points = [a for a in _assets(lake, "eval_point") if a["fields"]["point_kind"] == "trial"]
    assert len(points) == 6
    by_number = {a["fields"]["trial_number"]: a["fields"] for a in points}
    cached = by_number[1]
    assert cached["cost"] == 1.2 and cached["cache_hit"] is True
    assert cached["cache_origin_study"] == "other_study"  # where the point really came from
    assert cached["source_file"] == "trials/trial_1.json"
    assert all(a["parent"] for a in points)  # every point hangs under its run


def test_calibration_keeps_the_gates_own_verdict(lake) -> None:
    run = _assets(lake, "design_run")[0]["fields"]
    calibration = run["calibration"]
    assert calibration["gate"]["verdict"] == "FAIL"  # the gate's statement, not ours
    assert calibration["gate"]["loocv"] == {"ok": True, "rho": 0.3833, "n_folds": 9, "skipped": 0}
    assert calibration["gate"]["rho_threshold"] == 0.8
    assert calibration["samples"]["n"] == 3
    assert calibration["samples"]["design"] == {"kind": "lhs", "seed": 7}
    assert calibration["samples"]["bounds"] == {"arm_len_mm": [18.0, 23.0], "series_w_mm": [0.25, 0.45]}
    assert calibration["surrogate"]["kind"] == "poly_ridge"
    # A failed gate is about the surrogate's quality. The design itself still has no verdict.
    assert run["verdict"] == "not_recorded"
    assert run["gate"] == {"verdict": "PASS", "note": "written by the run itself"}
    assert run["autotune"]["best"]["cost"] == 0.9

    samples = [a for a in _assets(lake, "eval_point") if a["fields"]["point_kind"] == "calibration_sample"]
    assert [a["fields"]["sample_number"] for a in samples] == [1, 2, 3]
    assert samples[1]["fields"]["params"] == {"arm_len_mm": 20.2, "series_w_mm": 0.35}
    assert samples[1]["fields"]["metrics"] == {"s11_db_max_in_band": -13.4}


def test_curves_are_found_wherever_the_solver_left_them(lake) -> None:
    run = _assets(lake, "design_run")[0]["fields"]
    curves = {entry["point"]: entry for entry in run["curves"]}
    assert set(curves) == {"fdtd", "pt_1"}
    assert curves["fdtd"]["file"] == "results/fdtd/sparams.csv"
    assert curves["fdtd"]["n_ports"] == 3 and curves["fdtd"]["mask"] is None
    assert curves["pt_1"]["n_ports"] == 2
    assert curves["pt_1"]["mask"]["reciprocity_filled"] is True
    curve_assets = _assets(lake, "s_param")
    # One curve in each run's fdtd folder, plus the calibration point of the first run.
    assert sorted(a["fields"]["file"] for a in curve_assets) == [
        "calibration/openems_work/pt_1/sparams.csv",
        "results/fdtd/sparams.csv",
        "results/fdtd/sparams.csv",
    ]
    assert sorted(a["fields"]["run_id"] for a in curve_assets) == [
        "20261021_201355_cdf3cb95", "20261021_201355_cdf3cb95", "20261021_202144_cdf3cb96",
    ]


def test_every_file_of_the_study_belongs_to_its_run(lake) -> None:
    owner = file_row(lake, "lake", "20261021_201355_cdf3cb95/meta.json")
    # the run, three trials, three samples, two curves
    assert owner["connector_id"] == "rfauto_run" and owner["n_assets"] == 9
    for rel in ("trials/trial_0.json", "calibration/gate.json", "calibration/samples.json",
                "calibration/surrogate.json", "calibration/openems_work/pt_1/sparams.csv",
                "calibration/openems_work/pt_1/sparams.mask.json", "events.jsonl",
                "results/fdtd/sparams.csv", "gate.json", "autotune.json"):
        row = file_row(lake, "lake", f"20261021_201355_cdf3cb95/{rel}")
        assert row["status"] == "claimed", rel
        assert row["claimed_by"] == owner["file_id"]


def test_search_over_the_points_of_a_whole_study(lake) -> None:
    hits, total = run_search(
        lake, SearchQuery(kinds=["eval_point"], where=[("study", "eq", STUDY)])
    )
    assert total == 9  # six trials across both folders and three samples, all of one study
    hits, total = run_search(
        lake,
        SearchQuery(kinds=["eval_point"], where=[("params.arm_len_mm", "ge", "20"), ("cost", "le", "2")]),
    )
    # Samples carry no cost and stay out; three of the six trials qualify.
    assert sorted(hit["fields"]["trial_number"] for hit in hits) == [1, 2, 4]
    hits, total = run_search(
        lake, SearchQuery(kinds=["eval_point"], where=[("point_kind", "eq", "calibration_sample")])
    )
    assert total == 3
