from __future__ import annotations

import json
import random
from pathlib import Path

import pytest
from benchmarks.warm_start.protocol import (
    ArmRecord,
    Point,
    paired_summary,
    random_points,
    reach_table,
    region_of,
    select_prior,
    sign_test_p,
    spread_of,
    to_target,
    write_carrier_run,
)
from benchmarks.warm_start.rfauto_cli import point_key, repository_head, start_check
from benchmarks.warm_start.run import (
    Pair,
    history_check,
    merged_regions,
    parse_args,
    portable,
    status_of,
    write,
)

BOUNDS = {"a": (0.0, 1.0), "b": (0.0, 1.0)}


def point(a: float, b: float, cost: float, run: str = "r1", trial: int = 0) -> Point:
    return Point(params={"a": a, "b": b}, cost=cost, metrics={"m": -cost}, run_id=run, trial_number=trial)


def test_to_target_counts_from_one_and_reports_a_miss() -> None:
    assert to_target([3.9, 2.0, 0.0, 0.0], 0.0) == 3
    assert to_target([3.9, 0.0], 0.0) == 2
    assert to_target([3.9, 2.0], 0.0) is None


def test_prior_never_contains_a_point_that_already_reached_the_target() -> None:
    history = [
        point(0.1, 0.1, 0.0),          # at target
        point(0.2, 0.2, 0.4),          # at target too: removing only the single best point would leave this
        point(0.3, 0.3, 1.2),          # above target
        point(0.4, 0.4, 0.9),          # at target
        point(0.5, 0.5, 2.0, run="r2"),
        point(0.3, 0.3, 1.5, run="r3"),  # same point as the 1.2 one, evaluated by another run
        point(1.4, 0.1, 0.5),          # out of the box, and at target
        point(1.4, 0.1, 3.0, trial=1),  # out of the box
    ]
    offered, report = select_prior(history, BOUNDS, target=1.0, k=3)
    assert [(round(p.params["a"], 1), p.cost) for p in offered] == [(0.3, 1.2), (0.5, 2.0)]
    assert report == {"given": 8, "at_or_below_target": 4, "within_margin": 0, "out_of_box": 1, "duplicate": 1,
                      "selected": 2}
    # Every offered point is worse than the target: the answer is never handed over.
    assert all(p.cost > 1.0 for p in offered)


def test_a_margin_keeps_out_points_recorded_just_above_the_target() -> None:
    history = [point(0.1, 0.1, 1.01), point(0.2, 0.2, 1.05), point(0.3, 0.3, 1.2), point(0.4, 0.4, 1.5)]
    offered, report = select_prior(history, BOUNDS, target=1.0, k=3, margin=0.1)
    # 1.01 and 1.05 are above the target as recorded, but within the channel's movement of it.
    assert [p.cost for p in offered] == [1.2, 1.5]
    assert report["at_or_below_target"] == 0 and report["within_margin"] == 2


def test_random_points_lie_inside_the_box_and_follow_the_seed() -> None:
    first = random_points(BOUNDS, 4, random.Random(7))
    again = random_points(BOUNDS, 4, random.Random(7))
    assert first == again
    assert all(0.0 <= value <= 1.0 for item in first for value in item.values())


def test_a_carrier_run_holds_exactly_the_points_and_says_where_they_came_from(tmp_path: Path) -> None:
    template = {"git_sha": "abc123", "adapter": "fake", "model": "m", "user": "someone",
                "hostname": "LABPC", "study_name": "old", "run_id": "old", "cache": {"key": "x"}}
    points = [{"params": {"a": 0.25, "b": 0.75}, "cost": 1.5, "metrics": {"m": -1.5},
               "run_id": "run_a", "trial_number": 4}]
    folder = write_carrier_run(tmp_path, "carrier_1", study="study_w", seed=3, model="m",
                               points=points, template_meta=template, recipe_text="model: m\n")
    meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
    assert meta["run_id"] == "carrier_1" and meta["study_name"] == "study_w"
    assert meta["algorithm"] == "design-kb_warm_start_carrier"
    assert "user" not in meta and "hostname" not in meta and "cache" not in meta
    assert meta["git_sha"] == "abc123"  # the solver version travels with the points
    trial = json.loads((folder / "trials/trial_0.json").read_text(encoding="utf-8"))
    assert trial["cost"] == 1.5 and trial["params"] == {"a": 0.25, "b": 0.75}
    assert trial["carried_from"] == {"run_id": "run_a", "trial_number": 4}
    assert (folder / "recipe.snapshot.yaml").read_text(encoding="utf-8") == "model: m\n"
    # Whatever else a kept field says about the machine does not travel with it.
    assert write_carrier_run(tmp_path, "carrier_2", study="s", seed=1, model="m", points=points,
                             template_meta={"versions": {"user": "x"}}, recipe_text="") and not (
        tmp_path / "carrier_2" / "user").exists()


def test_point_key_ignores_order_and_the_last_digits_and_refuses_non_numbers() -> None:
    assert point_key({"b": 1.0, "a": 2.0}) == point_key({"a": 2.0 + 1e-14, "b": 1.0})
    # A number written as text is the same point once the tool has stored it.
    assert point_key({"a": 1}) == point_key({"a": "1.0"})
    assert point_key({"a": True}) is None and point_key({"a": "wide"}) is None


def test_start_check_sees_what_the_run_made_of_its_offered_points(tmp_path: Path) -> None:
    offered = [{"params": {"a": 0.1}, "cost": 1.25}, {"params": {"a": 0.2}, "cost": 1.5}]
    folder = tmp_path / "run/trials"
    folder.mkdir(parents=True)

    def trial(number: int, a: float, cost: float) -> None:
        payload = {"trial_number": number, "params": {"a": a}, "cost": cost}
        (folder / f"trial_{number}.json").write_text(json.dumps(payload))

    # Taken in another order than offered: that is the tool's choice, not a problem.
    trial(0, 0.2, 1.5)
    trial(1, 0.1, 1.25)
    trial(2, 0.7, 9.0)
    assert start_check(tmp_path / "run", offered) == {
        "offered": 2, "taken": 2, "first": True, "costs": [1.25, 1.5],
        "max_cost_difference": 0.0, "costs_equal": True,
    }

    # The tool evaluated an offered point at another cost: that is what the check is for.
    trial(1, 0.1, 1.3)
    moved = start_check(tmp_path / "run", offered)
    assert moved["costs"] == [1.3, 1.5]
    assert moved["max_cost_difference"] == pytest.approx(0.05)
    assert moved["costs_equal"] is False

    # Something else was evaluated before an offered point.
    trial(0, 0.7, 9.0)
    trial(2, 0.2, 1.5)
    late = start_check(tmp_path / "run", offered)
    assert late["taken"] == 2 and late["first"] is False and late["costs"] == [1.3, 1.5]

    # One point was not taken at all.
    (folder / "trial_2.json").unlink()
    assert start_check(tmp_path / "run", offered) == {
        "offered": 2, "taken": 1, "first": False, "costs": [1.3, None],
        "max_cost_difference": pytest.approx(0.05), "costs_equal": False,
    }
    missing = start_check(tmp_path / "missing", offered)
    assert missing["taken"] == 0 and missing["first"] is False and missing["costs"] == [None, None]
    assert start_check(tmp_path / "run", [])["costs_equal"] is False  # nothing offered confirms nothing


def test_history_is_held_to_the_channels_own_movement() -> None:
    def pair(largest: float, *, first: bool = True, offered: int = 3, taken: int = 3) -> Pair:
        check = {"offered": offered, "taken": taken, "first": first, "costs": [],
                 "max_cost_difference": largest, "costs_equal": False}
        return Pair(index=1, cold=ArmRecord("c", None, [1.0]), prior=ArmRecord("p", None, [1.0], start_check=check))

    spread = {"largest_move": 0.06, "took_every_point": True}
    good = history_check([pair(0.05), pair(0.12)], spread)  # the line is twice the movement
    assert good["consistent"] is True and good["largest_difference"] == 0.12 and good["tolerance"] == 0.12
    assert history_check([pair(0.05), pair(0.121)], spread)["consistent"] is False
    assert history_check([pair(0.0, first=False)], spread)["consistent"] is False  # did not begin with them
    assert history_check([pair(0.0, taken=2)], spread)["consistent"] is False  # left one of them out
    none = history_check([Pair(index=1, cold=ArmRecord("c", None, []))], spread)
    assert none["runs"] == 0 and none["consistent"] is False
    unmeasured = {"largest_move": 0.06, "took_every_point": False}
    assert history_check([pair(0.0)], unmeasured)["consistent"] is False

    assert status_of(good, spread) == "done"
    assert status_of(history_check([pair(0.5)], spread), spread).startswith("aborted")
    assert status_of(none, spread) == "aborted: no run was started from history"
    assert status_of(good, unmeasured).startswith("aborted")


def test_reach_table_counts_runs_that_got_to_a_level_in_time() -> None:
    runs = [[3.0, 1.0, 0.5, 0.0], [2.0, 0.4, 0.0, 0.0], [5.0, 5.0, 5.0, 5.0]]
    table = reach_table(runs, [0.0, 1.0, 5.0], [2, 4])
    assert table["reached"] == [[0, 2], [2, 2], [3, 3]]  # only the third run never gets to 0 or to 1


def test_spread_is_the_largest_difference_between_two_recordings_of_one_point() -> None:
    assert spread_of({}) == {"points": 0, "evaluations": 0, "largest_move": 0.0}
    once_each = spread_of({(0.1,): [2.0], (0.2,): [3.0]})
    assert once_each == {"points": 0, "evaluations": 2, "largest_move": 0.0}
    moved = spread_of({(0.1,): [2.0, 2.06, 1.98], (0.2,): [3.0, 3.01]})
    assert moved == {"points": 2, "evaluations": 5, "largest_move": pytest.approx(0.08)}


def test_paired_summary_counts_a_miss_as_one_past_the_budget_and_tests_the_sign() -> None:
    target, budget = 0.0, 10
    cold = [ArmRecord("c", None, [3.0, 2.0, 0.0, 0.0]), ArmRecord("c", None, [1.0] * 10)]
    arm = [ArmRecord("a", None, [1.0, 0.0, 0.0]), ArmRecord("a", None, [1.0, 0.5, 0.0, 0.0])]
    summary = paired_summary(cold, arm, target=target, budget=budget)
    to_t = summary["trials_to_target"]
    assert to_t["per_pair_saving"] == [1, 8]  # cold 3 -> arm 2; cold 11 (miss) -> arm 3
    assert to_t["saving_median"] == 4.5 and to_t["wins"] == 2 and to_t["losses"] == 0
    assert to_t["sign_test_p"] == 0.5  # two pairs cannot establish anything
    assert summary["missed_target"] == 0
    to_c = summary["trials_to_cold_best"]
    # Pair 1: cold reached its best (0.0) at trial 3; the arm at trial 2. Pair 2: cold's best is 1.0 at trial 1;
    # the arm matched it at trial 1.
    assert to_c["per_pair_saving"] == [1, 0] and to_c["wins"] == 1 and to_c["ties"] == 1


def test_sign_test() -> None:
    assert sign_test_p(0, 0) is None
    assert sign_test_p(8, 0) == pytest.approx(2 / 256)
    assert sign_test_p(5, 5) == 1.0


def test_no_more_than_three_points_can_be_offered(capsys: pytest.CaptureFixture[str]) -> None:
    common = ["--rfauto-python", "p", "--rfauto-home", "h", "--work", "w", "--out", "o", "--recipe", "r"]
    assert parse_args([*common, "--k", "3"]).k == 3
    with pytest.raises(SystemExit):
        parse_args([*common, "--k", "4"])
    assert "at most three" in capsys.readouterr().err


def test_repository_head_is_read_from_the_files_without_running_git(tmp_path: Path) -> None:
    assert repository_head(tmp_path) is None
    git = tmp_path / ".git"
    (git / "refs" / "heads").mkdir(parents=True)
    (git / "HEAD").write_text("ref: refs/heads/main\n")
    (git / "refs" / "heads" / "main").write_text("c0ffee1234567890\n")
    assert repository_head(tmp_path) == "c0ffee1234567890"
    (git / "HEAD").write_text("abc123def456\n")  # detached
    assert repository_head(tmp_path) == "abc123def456"
    (git / "refs" / "heads" / "main").unlink()
    (git / "HEAD").write_text("ref: refs/heads/main\n")
    (git / "packed-refs").write_text("# pack-refs with: peeled fully-peeled sorted \n7f00aa11 refs/heads/main\n")
    assert repository_head(tmp_path) == "7f00aa11"
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "refs" / "heads").mkdir(parents=True)
    (elsewhere / "HEAD").write_text("ref: refs/heads/x\n")
    (elsewhere / "refs" / "heads" / "x").write_text("deadbeef\n")
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    (worktree / ".git").write_text(f"gitdir: {elsewhere}\n", encoding="utf-8")
    assert repository_head(worktree) == "deadbeef"


def test_the_region_where_history_reached_the_target_is_reported_with_its_edges() -> None:
    box = {"arm_len_mm": (18.0, 23.0), "series_w_mm": (0.25, 0.45)}
    history = [
        Point(params={"arm_len_mm": 18.01, "series_w_mm": 0.44}, cost=2.5, metrics={}, run_id="r", trial_number=1),
        Point(params={"arm_len_mm": 18.04, "series_w_mm": 0.449}, cost=2.59, metrics={}, run_id="r", trial_number=2),
        Point(params={"arm_len_mm": 18.02, "series_w_mm": 0.41}, cost=2.7, metrics={}, run_id="r", trial_number=3),
        Point(params={"arm_len_mm": 21.0, "series_w_mm": 0.30}, cost=9.0, metrics={}, run_id="r", trial_number=4),
    ]
    assert region_of(history, target=1.0, bounds=box) is None
    region = region_of(history, target=2.6, bounds=box)
    assert region["n"] == 2
    # The solutions sit in the corner of the box: the bounds may be cutting them off.
    assert region["arm_len_mm"] == {"min": 18.01, "max": 18.04, "on_lower_edge": True, "on_upper_edge": False}
    assert region["series_w_mm"] == {"min": 0.44, "max": 0.449, "on_lower_edge": False, "on_upper_edge": True}
    merged = merged_regions([{"target_region": region}, {"target_region": None},
                             {"target_region": {"n": 1, "arm_len_mm": {"min": 19.0, "max": 19.5,
                                                                       "on_lower_edge": False, "on_upper_edge": False}}}])
    assert merged["pairs"] == 2
    assert merged["arm_len_mm"] == {"min": 18.01, "max": 19.5, "on_lower_edge": True, "on_upper_edge": False}
    assert merged_regions([]) is None and merged_regions([{"target_region": None}]) is None


def test_a_written_report_names_no_place_on_the_machine(tmp_path: Path) -> None:
    assert portable('{"tail": "rfauto stopped, exit code 1"}')
    assert not portable('{"tail": "could not write E:/somewhere/runs/x.json"}')
    assert not portable('{"tail": "could not write C:\\\\Users\\\\someone\\\\x"}')
    report = {
        "benchmark": "pilot", "channel": "fake", "task": {"model": "m"},
        "settings": {"pilot": 1, "pilot_trials": 3, "tag": "t"}, "status": "failed: boom",
        "rfauto_output_tail": "wrote C:\\Users\\someone\\runs\\x and 10.0.0.5",
        "runs": [], "reach": None, "hostname": "LABPC",
    }
    write(tmp_path, "t", report)
    text = (tmp_path / "t.json").read_text(encoding="utf-8")
    assert "someone" not in text and "LABPC" not in text and "10.0.0.5" not in text
    assert "<path>" in text and "<address>" in text
    assert "Status: failed: boom." in (tmp_path / "t.md").read_text(encoding="utf-8")
