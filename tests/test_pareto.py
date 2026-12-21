from __future__ import annotations

import math
from pathlib import Path

import pytest

from design_kb.contracts import AssetDraft, FileRecord
from design_kb.pareto import compute_pareto_front, pareto_front, pareto_front_summary
from design_kb.store import Store


def _by_w(result: list[dict], key: str = "w_mm") -> dict[float, dict]:
    return {pt["params"][key]: pt for pt in result if key in pt.get("params", {})}


def test_non_dominated_sorting_hand_computed_front() -> None:
    points = [
        {"params": {"x": 1}, "metrics": {"m1": 1.0, "m2": 5.0}},  # front
        {"params": {"x": 2}, "metrics": {"m1": 2.0, "m2": 3.0}},  # front
        {"params": {"x": 3}, "metrics": {"m1": 3.0, "m2": 2.0}},  # front
        {"params": {"x": 4}, "metrics": {"m1": 5.0, "m2": 1.0}},  # front
        {"params": {"x": 5}, "metrics": {"m1": 2.0, "m2": 4.0}},  # dominated by x=2
    ]
    objectives = [{"metric": "m1", "direction": "min"}, {"metric": "m2", "direction": "min"}]
    out = pareto_front(points, objectives)
    assert len(out) == 5
    by_x = _by_w(out, "x")
    assert [by_x[i]["rank"] for i in (1, 2, 3, 4)] == [0, 0, 0, 0]
    assert by_x[5]["rank"] == 1 and not by_x[5]["on_front"]
    assert all(by_x[i]["on_front"] for i in (1, 2, 3, 4))
    # Crowding: x=1 and x=4 are boundary points of the front (null = infinite distance);
    # the front is symmetric, so both interior points sum to the same normalised gaps.
    assert by_x[1]["crowding"] is None and by_x[4]["crowding"] is None
    assert by_x[2]["crowding"] == pytest.approx((3.0 - 1.0) / 4.0 + (5.0 - 2.0) / 4.0)
    assert by_x[3]["crowding"] == pytest.approx((5.0 - 2.0) / 4.0 + (3.0 - 1.0) / 4.0)
    # Extreme markers: x=1 is the best m1, x=4 the best m2.
    assert by_x[1]["extreme_of"] == ["m1"] and by_x[4]["extreme_of"] == ["m2"]
    assert "objective_values" in by_x[2] and by_x[2]["objective_values"] == {"m1": 2.0, "m2": 3.0}


def test_duplicates_share_the_front() -> None:
    points = [
        {"params": {"x": 1}, "metrics": {"m1": 1.0, "m2": 1.0}},
        {"params": {"x": 2}, "metrics": {"m1": 1.0, "m2": 1.0}},  # duplicate vector, not dominated
        {"params": {"x": 3}, "metrics": {"m1": 2.0, "m2": 2.0}},  # dominated
    ]
    out = pareto_front(points, [{"metric": "m1", "direction": "min"}, {"metric": "m2", "direction": "min"}])
    by_x = _by_w(out, "x")
    assert by_x[1]["rank"] == 0 and by_x[2]["rank"] == 0
    assert by_x[3]["rank"] >= 1


def test_missing_and_non_finite_metrics_are_excluded_and_reported() -> None:
    points = [
        {"params": {"x": 1}, "metrics": {"m1": 1.0, "m2": 1.0}},
        {"params": {"x": 2}, "metrics": {"m1": 2.0}},  # m2 missing
        {"params": {"x": 3}, "metrics": {"m1": float("nan"), "m2": 2.0}},  # m1 not finite
        {"params": {"x": 4}},  # no metrics at all
    ]
    out = pareto_front(points, [{"metric": "m1", "direction": "min"}, {"metric": "m2", "direction": "min"}])
    assert len(out) == 4
    by_x = _by_w(out, "x")
    assert by_x[1]["rank"] == 0
    for i in (2, 3, 4):
        assert by_x[i]["rank"] is None and by_x[i]["crowding"] is None
        assert by_x[i]["excluded_reason"] and not by_x[i]["on_front"]
    assert "m2" in by_x[2]["excluded_reason"] and "m1" in by_x[3]["excluded_reason"]


def test_mixed_directions() -> None:
    points = [
        {"params": {"x": 1}, "metrics": {"m1": 1.0, "m2": 10.0}},  # best on both after flip
        {"params": {"x": 2}, "metrics": {"m1": 2.0, "m2": 8.0}},   # dominated by x=1
        {"params": {"x": 3}, "metrics": {"m1": 3.0, "m2": 3.0}},   # dominated by x=1
    ]
    objectives = [
        {"metric": "m1", "direction": "min"},
        {"metric": "m2", "direction": "max"},  # higher is better
    ]
    out = pareto_front(points, objectives)
    by_x = _by_w(out, "x")
    assert [by_x[i]["rank"] for i in (1, 2, 3)] == [0, 1, 2]
    assert by_x[1]["extreme_of"] == ["m1", "m2"]


def test_fewer_points_than_objectives_and_empty_input() -> None:
    objectives = [
        {"metric": "m1", "direction": "min"},
        {"metric": "m2", "direction": "min"},
        {"metric": "m3", "direction": "min"},
    ]
    out = pareto_front([{"params": {"x": 1}, "metrics": {"m1": 1.0, "m2": 2.0, "m3": 3.0}}], objectives)
    assert out[0]["rank"] == 0
    assert pareto_front([], objectives) == []


def test_three_objectives_cube() -> None:
    points = [
        {"params": {"x": 1}, "metrics": {"m1": 0.0, "m2": 0.0, "m3": 1.0}},
        {"params": {"x": 2}, "metrics": {"m1": 0.0, "m2": 1.0, "m3": 0.0}},
        {"params": {"x": 3}, "metrics": {"m1": 1.0, "m2": 0.0, "m3": 0.0}},
        {"params": {"x": 4}, "metrics": {"m1": 0.2, "m2": 0.2, "m3": 0.2}},  # no corner dominates it
        {"params": {"x": 5}, "metrics": {"m1": 0.5, "m2": 0.5, "m3": 0.5}},  # dominated by x=4
        {"params": {"x": 6}, "metrics": {"m1": 1.0, "m2": 1.0, "m3": 1.0}},  # dominated by x=4 and x=5
    ]
    objectives = [{"metric": f"m{i}", "direction": "min"} for i in (1, 2, 3)]
    out = pareto_front(points, objectives)
    by_x = _by_w(out, "x")
    assert [by_x[i]["rank"] for i in (1, 2, 3, 4)] == [0, 0, 0, 0]
    assert by_x[5]["rank"] == 1 and by_x[6]["rank"] == 2


def test_objective_validation() -> None:
    point = {"params": {"x": 1}, "metrics": {"m1": 1.0, "m2": 1.0}}
    with pytest.raises(ValueError, match="at least two"):
        pareto_front([point], [{"metric": "m1", "direction": "min"}])
    with pytest.raises(ValueError, match="direction"):
        pareto_front([point], [{"metric": "m1", "direction": "down"}, {"metric": "m2", "direction": "min"}])
    with pytest.raises(ValueError, match="metric"):
        pareto_front([point], [{"metric": "", "direction": "min"}, {"metric": "m2", "direction": "min"}])


def test_front_summary_ranges_and_tradeoffs() -> None:
    points = [
        {"asset_id": "a", "metrics": {"m1": 1.0, "m2": 5.0}},
        {"asset_id": "b", "metrics": {"m1": 3.0, "m2": 2.0}},
        {"asset_id": "c", "metrics": {"m1": 5.0, "m2": 1.0}},
        {"asset_id": "mid", "metrics": {"m1": 2.0, "m2": 3.4}},  # below the straight chord: toward ideal
    ]
    objectives = [{"metric": "m1", "direction": "min"}, {"metric": "m2", "direction": "min"}]
    augmented = pareto_front(points, objectives)
    front = [pt for pt in augmented if pt["on_front"]]
    summary = pareto_front_summary(front, objectives)
    assert summary["derived"] is True and summary["n_front"] == 4
    assert summary["per_objective"]["m1"] == {
        "direction": "min", "min": 1.0, "max": 5.0, "range": 4.0, "extreme_points": ["a"],
    }
    assert summary["per_objective"]["m2"]["extreme_points"] == ["c"]
    (trade,) = summary["tradeoffs"]
    assert trade["objectives"] == ["m1", "m2"]
    assert trade["extreme_points"] == {"m1": "a", "m2": "c"}
    assert trade["end_to_end_slope"] == pytest.approx(-1.0)
    assert trade["bend"] == "bowed_toward_ideal"
    # And the same summary shape holds for a degenerate pair with no spread.
    flat = pareto_front_summary(
        [{"metrics": {"m1": 2.0, "m2": 2.0}}, {"metrics": {"m1": 2.0, "m2": 2.0}}], objectives
    )
    assert flat["tradeoffs"][0]["bend"] == "degenerate_constant_objective"


def _seed_store(tmp_path: Path) -> Store:
    store = Store.open(tmp_path / "dkb.sqlite3")
    runs = tmp_path / "runs"
    runs.mkdir(exist_ok=True)
    store.upsert_root("runs", "runs", str(runs), False, {})
    rows = [
        # (params w, s11, isolation, run_id, study, channel)
        (1.0, -20.0, 18.0, "runA", "studyA", "openems"),
        (2.0, -16.0, 22.0, "runA", "studyA", "openems"),
        (3.0, -12.0, 26.0, "runB", "studyA", "openems"),
        (4.0, -21.0, 17.0, "runB", "studyB", "openems"),
        (5.0, -15.0, 20.0, "runC", "studyB", "openems"),
        (6.0, -14.0, 19.0, "runC", "studyB", "openems"),
        (7.0, -30.0, 30.0, "runFake", "studyFake", "fake"),
    ]
    drafts = []
    for i, (w, s11, iso, run_id, study, channel) in enumerate(rows):
        metrics: dict[str, float] = {"s11_db_max_in_band": s11, "isolation_db": iso}
        if i == 5:
            del metrics["isolation_db"]  # one point misses an objective metric
        drafts.append(
            AssetDraft(
                kind="eval_point",
                title=f"wilkinson trial {i}",
                locator=f"trial_{i}",
                text=f"wilkinson trial {i} w={w}",
                fields={
                    "template_family": "wilkinson_power_divider",
                    "run_id": run_id,
                    "study": study,
                    "campaign": "",
                    "channel": channel,
                    "fidelity_tier": channel,
                    "trial_number": i,
                    "point_kind": "trial",
                    "cost": 1.0,
                    "params": {"w_mm": w, "f0_ghz": 2.4},
                    "metrics": metrics,
                },
            )
        )
    record = FileRecord(
        path=runs / "points.json", rel_path="points.json", name="points.json", ext="json",
        size=10, mtime_ns=1, content_sha256="a" * 64, root_id="runs", root_path=runs,
    )
    fid = store.upsert_file(record)
    store.replace_assets(fid, drafts, content_sha256="a" * 64, connector_id="test", connector_version="1")
    store.commit()
    return store


def test_compute_pareto_front_on_seeded_library(tmp_path: Path) -> None:
    store = _seed_store(tmp_path)
    objectives = [
        {"metric": "s11_db_max_in_band", "direction": "min"},
        {"metric": "isolation_db", "direction": "max"},
    ]
    res = compute_pareto_front(store, "wilkinson_power_divider", objectives)

    assert res["derived"] is True and "non_dominated" in res["derived_method"]
    assert res["objectives"] == objectives
    # Five points analysed; the point missing isolation is excluded there. The fake-channel
    # point never reaches the analysis: the pack's real-solver filter leaves it out.
    assert res["n_points"] == 5 and res["n_excluded"] == 1
    assert len(res["excluded"]) == 1
    assert all("missing or not a finite" in item["reason"] for item in res["excluded"])
    assert any("stand-in" in note for note in res["notes"])  # the fake exclusion is reported

    fronts = {pt["params"]["w_mm"]: pt for pt in res["front"]}
    assert sorted(fronts) == [1.0, 2.0, 3.0, 4.0]  # w=5 is dominated by w=2; w=6 misses a metric
    assert len(res["ranks"]) == 5
    assert all(row["rank"] is not None for row in res["ranks"])
    # Front points keep their recorded provenance.
    for w, expected_run, expected_study in (
        (1.0, "runA", "studyA"), (3.0, "runB", "studyA"), (4.0, "runB", "studyB"),
    ):
        assert fronts[w]["run_id"] == expected_run and fronts[w]["study"] == expected_study
        assert fronts[w]["asset_id"] in all_asset_ids(store)
    assert fronts[3.0]["extreme_of"] == ["isolation_db"]
    assert fronts[4.0]["extreme_of"] == ["s11_db_max_in_band"]

    summary = res["summary"]
    assert summary["derived"] is True and summary["n_front"] == 4
    assert summary["per_objective"]["s11_db_max_in_band"]["min"] == -21.0
    assert summary["per_objective"]["isolation_db"]["max"] == 26.0
    assert len(summary["tradeoffs"]) == 1
    assert not any("fake" in note.lower() for note in res["notes"])  # real_only: no stand-in note
    store.close()


def all_asset_ids(store: Store) -> set[str]:
    return {row[0] for row in store.conn.execute("SELECT asset_id FROM assets")}


def test_compute_pareto_front_real_only_and_limit(tmp_path: Path) -> None:
    store = _seed_store(tmp_path)
    objectives = [
        {"metric": "s11_db_max_in_band", "direction": "min"},
        {"metric": "isolation_db", "direction": "max"},
    ]
    # With the stand-in channel included, its point dominates everything recorded.
    res = compute_pareto_front(store, "wilkinson_power_divider", objectives, real_only=False)
    assert res["n_points"] == 6 and res["n_excluded"] == 1
    assert len(res["front"]) == 1 and res["front"][0]["params"]["w_mm"] == 7.0
    assert res["front"][0]["channel"] == "fake"
    assert any("fake" in note.lower() for note in res["notes"])

    limited = compute_pareto_front(store, "wilkinson_power_divider", objectives, limit=3)
    # The pack's top-3 may include the point that misses a metric; ranks only holds usable points.
    assert limited["n_points"] == len(limited["ranks"])
    assert 2 <= limited["n_points"] <= 3 and len(limited["front"]) >= 1
    store.close()


def test_compute_pareto_front_metrics_all_missing(tmp_path: Path) -> None:
    store = _seed_store(tmp_path)
    res = compute_pareto_front(
        store,
        "wilkinson_power_divider",
        [{"metric": "not_a_metric", "direction": "min"}, {"metric": "also_missing", "direction": "min"}],
    )
    assert res["front"] == [] and res["n_points"] == 0 and res["n_excluded"] == 6
    assert "no point carried every objective metric" in res["summary"]["note"]
    store.close()


def test_crowding_values_are_json_safe(tmp_path: Path) -> None:
    points = [
        {"params": {"x": i}, "metrics": {"m1": float(i), "m2": 8.0 - float(i)}} for i in range(1, 8)
    ]
    objectives = [{"metric": "m1", "direction": "min"}, {"metric": "m2", "direction": "min"}]
    out = pareto_front(points, objectives)
    # All points sit on one trade-off line: nobody dominates anybody, all are front.
    assert all(pt["rank"] == 0 for pt in out)
    crowdings = [pt["crowding"] for pt in out]
    assert any(value is None for value in crowdings)  # the two boundary points
    assert all(value is None or math.isfinite(value) for value in crowdings)
    assert all(pt["on_front"] for pt in out)


def test_a_run_that_keeps_its_metrics_under_outcome_is_a_point_too(tmp_path: Path) -> None:
    """A trial records "metrics"; a whole run keeps what it measured under "outcome". Both count."""
    from design_kb.pareto import compute_pareto_front

    store = Store.open(tmp_path / "lib.sqlite3")
    objectives = [{"metric": "cost", "direction": "min"}, {"metric": "s11_db_max_in_band", "direction": "min"}]
    for index, (cost, s11) in enumerate(((0.0, -17.2), (7.11, -25.0), (3.0, -12.0))):
        store.replace_assets(
            f"f{index}", [AssetDraft(
                kind="design_run", title=f"run {index}", locator="run", text=f"run {index}",
                fields={"run_id": f"r{index}", "template_family": "wilkinson_power_divider", "fidelity_tier": "hfss",
                        "cost": cost, "params": {"arm_len_mm": 18.0 + index}, "outcome": {"s11_db_max_in_band": s11}},
            )], content_sha256=f"h{index}", connector_id="c", connector_version="1")
    store.commit()
    found = compute_pareto_front(store, "wilkinson_power_divider", objectives)
    assert found["n_points"] == 3 and found["n_excluded"] == 0
    # Lower cost and a lower S11 are both wanted: the third run is beaten on both, the other two trade off.
    assert sorted(point["cost"] for point in found["front"]) == [0.0, 7.11]
    assert all(point["metrics"]["s11_db_max_in_band"] == point["objective_values"]["s11_db_max_in_band"]
               for point in found["front"])
    store.close()


def test_whole_runs_supply_the_metrics_that_trials_never_recorded(tmp_path: Path) -> None:
    """The shape a real library has: trials each record the one metric their run was driven by and a
    cost; whole runs record several metrics under "outcome" and often no cost at all."""
    from design_kb.pareto import compute_pareto_front

    store = Store.open(tmp_path / "lib.sqlite3")
    trials = [AssetDraft(
        kind="eval_point", title=f"trial {i}", locator=f"trial_{i}", text=f"trial {i}",
        fields={"template_family": "branchline_coupler", "run_id": "r_t", "channel": "openems", "fidelity_tier": "openems",
                "cost": 1.0, "params": {"w_mm": float(i)}, "metrics": {"s11_db_max_in_band": -10.0 - i}},
    ) for i in range(3)]
    store.replace_assets("trials", trials, content_sha256="t", connector_id="c", connector_version="1")
    runs = ((10, -20.0, -0.5, None), (11, -10.0, -0.2, None), (12, -18.0, -0.4, None), (13, -45.0, -0.1, 4.0),
            (14, -40.0, -0.05, 1.0))
    for index, (w, s11, s21, cost) in enumerate(runs):
        store.replace_assets(
            f"f{index}", [AssetDraft(
                kind="design_run", title=f"run {index}", locator="run", text=f"run {index}",
                fields={"run_id": f"r{index}", "template_family": "branchline_coupler", "fidelity_tier": "openems",
                        "params": {"w_mm": float(w)},
                        "outcome": {"s11_db_max_in_band": s11, "s21_db_mean_in_band": s21},
                        **({"cost": cost} if cost is not None else {})},
            )], content_sha256=f"h{index}", connector_id="c", connector_version="1")
    store.replace_assets(
        "fake", [AssetDraft(
            kind="design_run", title="fake run", locator="run", text="fake run",
            fields={"run_id": "r_fake", "template_family": "branchline_coupler", "fidelity_tier": "fake",
                    "params": {"w_mm": 99.0}, "outcome": {"s11_db_max_in_band": -60.0, "s21_db_mean_in_band": -0.9}},
        )], content_sha256="z", connector_id="c", connector_version="1")
    store.commit()

    s11 = {"metric": "s11_db_max_in_band", "direction": "min"}
    s21 = {"metric": "s21_db_mean_in_band", "direction": "min"}
    found = compute_pareto_front(store, "branchline_coupler", [s11, s21])
    # The trials have no S21 and are left out with the reason; the runs carry both.
    assert found["n_excluded"] == 3 and all("s21_db_mean_in_band" in item["reason"] for item in found["excluded"])
    # Runs 11 and 12 are beaten on both metrics by run 10 (and by 13); the fake-channel run never gets in.
    assert sorted(point["params"]["w_mm"] for point in found["front"]) == [10.0, 13.0]
    assert found["n_candidates"] == 8  # three trials and five runs; the fake-channel run is not a candidate
    assert all(point["asset_id"] in all_asset_ids(store) for point in found["front"])

    # Over "cost": a run that recorded none is not told it was free. The two that did and the trials count.
    over_cost = compute_pareto_front(store, "branchline_coupler", [{"metric": "cost", "direction": "min"}, s11])
    assert over_cost["n_excluded"] == 3 and all(item["reason"].startswith("objective metric 'cost'") for item in over_cost["excluded"])
    assert sorted((point["cost"], point["params"]["w_mm"]) for point in over_cost["front"]) == [(1.0, 14.0), (4.0, 13.0)]

    # The stand-in channel, asked for: its run beats everything.
    with_fake = compute_pareto_front(store, "branchline_coupler", [s11, s21], real_only=False)
    assert [point["params"]["w_mm"] for point in with_fake["front"]] == [99.0]
    assert any("fake" in note.lower() for note in with_fake["notes"])
    store.close()


def test_pareto_works_without_numpy_and_matches_nd_ranks(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys

    import numpy as np

    from design_kb.pareto import _ranks_nd, _ranks_nd_py

    mat = [
        [0.0, 0.0, 1.0],
        [0.0, 1.0, 0.0],
        [1.0, 0.0, 0.0],
        [0.2, 0.2, 0.2],
        [0.2, 0.2, 0.2],  # duplicate
        [0.5, 0.5, 0.5],
        [1.0, 1.0, 1.0],
    ]
    assert _ranks_nd_py(mat) == [int(x) for x in _ranks_nd(np.array(mat, dtype=float), np)]

    monkeypatch.setitem(sys.modules, "numpy", None)
    points_2d = [
        {"asset_id": "a", "metrics": {"m1": 1.0, "m2": 5.0}},
        {"asset_id": "b", "metrics": {"m1": 2.0, "m2": 3.4}},
        {"asset_id": "c", "metrics": {"m1": 5.0, "m2": 1.0}},
        {"asset_id": "d", "metrics": {"m1": 4.0, "m2": 4.0}},
    ]
    obj_2d = [{"metric": "m1", "direction": "min"}, {"metric": "m2", "direction": "min"}]
    out_2d = pareto_front(points_2d, obj_2d)
    front_2d = [pt for pt in out_2d if pt["on_front"]]
    assert {pt["asset_id"] for pt in front_2d} == {"a", "b", "c"}
    summary = pareto_front_summary(front_2d, obj_2d)
    assert summary["tradeoffs"][0]["bend"] == "bowed_toward_ideal"

    points_3d = [{"asset_id": str(i), "metrics": {"m1": r[0], "m2": r[1], "m3": r[2]}} for i, r in enumerate(mat)]
    obj_3d = [{"metric": f"m{k}", "direction": "min"} for k in (1, 2, 3)]
    out_3d = pareto_front(points_3d, obj_3d)
    by_id = {pt["asset_id"]: pt for pt in out_3d}
    assert [by_id[str(i)]["rank"] for i in range(5)] == [0, 0, 0, 0, 0]
    assert by_id["5"]["rank"] == 1 and by_id["6"]["rank"] == 2
