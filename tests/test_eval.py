from __future__ import annotations

import json
import math
from pathlib import Path

import pytest
from typer.testing import CliRunner

from design_kb.cli import app
from design_kb.contracts import AssetDraft, FileRecord
from design_kb.eval import _average_precision, _ndcg_at_k, diff_reports, evaluate, load_cases
from design_kb.eval_tasks import load_tasks, run_task, run_tasks
from design_kb.store import Store

EXAMPLE_TASKS = Path(__file__).resolve().parents[1] / "examples" / "eval_design_tasks.yaml"


# ------------------------------------------------------- a synthetic library
def _add(store: Store, root_name: str, root: Path, rel: str, assets: list[AssetDraft], *, sha: str) -> list[str]:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("# synthetic placeholder; the text lives in the assets\n", encoding="utf-8")
    stat = path.stat()
    record = FileRecord(path=path, rel_path=rel, name=path.name, ext=path.suffix.lstrip("."), size=stat.st_size,
                        mtime_ns=stat.st_mtime_ns, content_sha256=sha, root_id=root_name, root_path=root)
    return store.replace_assets(store.upsert_file(record), assets,
                                content_sha256=sha, connector_id="test", connector_version="1")


def build_eval_library(tmp_path: Path) -> Store:
    """The made-up library ``examples/eval_design_tasks.yaml`` was written against.

    A handbook with a look-alike and a marked copy, design runs of two
    families (one of them fake), recorded trials of two families (one with
    six points, one with two), a troubleshooting rule and a sensitivity
    ranking. Nothing here is real data.
    """
    store = Store.open(tmp_path / "dkb.sqlite3")
    docs = tmp_path / "lake" / "docs"
    runs = tmp_path / "lake" / "runs"
    store.upsert_root("docs", "docs", str(docs), False, {})
    store.upsert_root("runs", "runs", str(runs), False, {})

    divider_s1 = "Place the isolation resistor within 0.5 mm of the junction."
    _add(store, "docs", docs, "handbook/dividers.md", [
        AssetDraft(kind="section", title="isolation placement", locator="s1", text=divider_s1),
        AssetDraft(kind="section", title="divider response", locator="s2",
                   text="A 2.4 GHz Wilkinson divider on FR-4 keeps S11 below -15 dB across the band."),
    ], sha="a" * 64)
    _add(store, "docs", docs, "handbook/couplers.md", [
        AssetDraft(kind="section", title="coupler isolation", locator="s1",
                   text="The isolation resistor of a coupler sits at its isolated port."),
    ], sha="b" * 64)
    # A file that reprints the divider handbook word for word: a copy to mark.
    reprint = _add(store, "docs", docs, "handbook/dividers_reprint.md", [
        AssetDraft(kind="section", title="isolation placement", locator="s1", text=divider_s1),
    ], sha="c" * 64)
    _add(store, "runs", runs, "branchline_v1/meta.json", [AssetDraft(
        kind="design_run", title="branchline hfss v1", locator="run",
        text="branchline coupler hfss run, s11 -19.2 dB, series arm 1.87 mm",
        fields={
            "run_id": "run_bl1", "template_family": "branchline_coupler", "fidelity_tier": "hfss",
            "channel": "hfss", "band_ghz": [2.3, 2.5], "substrate": "ro4350b", "n_ports": 4,
            "cost": 0.35, "verdict": "pass",
            "params": {"series_w_mm": 1.87, "shunt_w_mm": 1.11, "arm_len_mm": 20.5},
            "outcome": {"s11_db_max_in_band": -19.2, "s21_db_mean_in_band": -3.2},
            "bounds": {"arm_len_mm": {"low": 16.0, "high": 26.0}, "series_w_mm": {"low": 1.0, "high": 3.0}},
        })], sha="d" * 64)
    _add(store, "runs", runs, "branchline_v2/meta.json", [AssetDraft(
        kind="design_run", title="branchline hfss v2", locator="run",
        text="branchline coupler hfss run, s11 -17.8 dB",
        fields={
            "run_id": "run_bl2", "template_family": "branchline_coupler", "fidelity_tier": "hfss",
            "channel": "hfss", "band_ghz": [2.3, 2.5], "substrate": "ro4350b", "n_ports": 4,
            "cost": 0.52, "params": {"series_w_mm": 1.92, "shunt_w_mm": 1.15, "arm_len_mm": 21.0},
            "outcome": {"s11_db_max_in_band": -17.8},
        })], sha="e" * 64)
    _add(store, "runs", runs, "branchline_v3_openems/meta.json", [AssetDraft(
        kind="design_run", title="branchline openems", locator="run",
        text="branchline coupler openems run, s11 -15.5 dB",
        fields={
            "run_id": "run_bl3", "template_family": "branchline_coupler", "fidelity_tier": "openems",
            "channel": "openems", "band_ghz": [2.3, 2.5], "substrate": "ro4350b", "n_ports": 4,
            "cost": 0.80, "params": {"series_w_mm": 1.95, "shunt_w_mm": 1.20, "arm_len_mm": 21.5},
            "outcome": {"s11_db_max_in_band": -15.5},
        })], sha="f" * 64)
    _add(store, "runs", runs, "wilkinson_v1_fake/meta.json", [AssetDraft(
        kind="design_run", title="wilkinson stand-in", locator="run",
        text="wilkinson divider stand-in run",
        fields={
            "run_id": "run_wf1", "template_family": "wilkinson_power_divider", "fidelity_tier": "fake",
            "channel": "fake", "band_ghz": [2.3, 2.5], "substrate": "fr4",
            "cost": 0.05, "params": {"arm_len_mm": 18.0},
        })], sha="0" * 64)
    _add(store, "runs", runs, "wilkinson_run/meta.json", [AssetDraft(
        kind="design_run", title="wilkinson hfss run", locator="run",
        text="wilkinson trial run, cost: 0.25",
        fields={
            "run_id": "run_w1", "template_family": "wilkinson_power_divider", "fidelity_tier": "hfss",
            "channel": "hfss", "band_ghz": [2.3, 2.5], "substrate": "fr4", "cost": 0.25,
            "params": {"arm_len_mm": 18.1}, "outcome": {"s11_db_max_in_band": -16.4},
            "bounds": {"arm_len_mm": {"low": 16.0, "high": 20.0}},
        })], sha="1" * 64)
    trials = ((0.2, 17.6), (0.3, 18.0), (0.4, 18.3), (0.5, 18.6), (0.6, 18.9), (0.9, 17.9))
    _add(store, "runs", runs, "wilkinson_trials.json", [
        AssetDraft(kind="eval_point", title=f"point {cost}", locator=f"trial:{index}", text=f"trial {index}, cost: {cost}",
                   fields={
                       "template_family": "wilkinson_power_divider", "params": {"arm_len_mm": arm},
                       "cost": cost, "trial_number": index, "channel": "hfss", "fidelity_tier": "hfss",
                       "band_ghz": [2.3, 2.5], "substrate": "fr4", "run_id": "run_w1",
                   })
        for index, (cost, arm) in enumerate(trials, start=1)
    ], sha="2" * 64)
    _add(store, "runs", runs, "patch_trials.json", [
        AssetDraft(kind="eval_point", title=f"point {cost}", locator=f"trial:{index}", text=f"trial {index}, cost: {cost}",
                   fields={
                       "template_family": "patch_antenna", "params": {"arm_len_mm": arm},
                       "cost": cost, "trial_number": index, "channel": "hfss", "fidelity_tier": "hfss",
                       "band_ghz": [2.3, 2.5], "substrate": "fr4",
                   })
        for index, (cost, arm) in enumerate(((0.4, 12.0), (0.7, 12.4)), start=1)
    ], sha="3" * 64)
    _add(store, "runs", runs, "knowledge/rules.md", [
        AssetDraft(kind="rule", title="resonant frequency too high", locator="R002",
                   text="If the S11 resonant frequency sits higher than the design target, the feed position "
                        "is offset; shorten the arm or move the feed point.",
                   fields={"id": "R002", "category": "tuning",
                           "description": "Resonant frequency too high: check the feed position",
                           "applicable_models": ["wilkinson_power_divider", "patch_antenna"]}),
    ], sha="4" * 64)
    _add(store, "runs", runs, "knowledge/sensitivity.md", [
        AssetDraft(kind="sensitivity_ranking", title="wilkinson sensitivity", locator="sens",
                   text="arm_len_mm dominates s11_db_max_in_band.",
                   fields={"template": "wilkinson_power_divider", "method": "sweep",
                           "target_quantity": "s11_db_max_in_band",
                           "ranking": [{"param": "arm_len_mm", "importance": 0.42},
                                       {"param": "feed_gap_mm", "importance": 0.21}]}),
    ], sha="5" * 64)

    originals = store.conn.execute(
        "SELECT asset_id FROM assets WHERE kind = 'section' AND locator = 's1' AND title = 'isolation placement' "
        "AND asset_id != ?", (reprint[0],)).fetchall()
    store.replace_duplicates([(reprint[0], originals[0]["asset_id"], 1.0, "exact")])
    store.commit()
    return store


# ------------------------------------------------------------ the metrics
def test_ndcg_and_ap_metric_functions() -> None:
    # One target at rank r: nDCG is exactly 1/log2(r+1) and AP is 1/r.
    assert _ndcg_at_k([0, 3, 0], [(1, 3)], 5) == pytest.approx(1 / math.log2(3))
    assert _average_precision([0, 3, 0], 1, 5) == pytest.approx(0.5)
    # Grades in the ideal order score 1; a low grade ahead of a high one does not.
    assert _ndcg_at_k([3, 1], [(1, 3), (2, 1)], 5) == pytest.approx(1.0)
    assert _ndcg_at_k([1, 3], [(1, 3), (2, 1)], 5) == pytest.approx(
        (1 / math.log2(2) + 7 / math.log2(3)) / (7 + 1 / math.log2(3)))
    # AP over two listed passages, both found: 1.
    assert _average_precision([2, 3], 2, 5) == pytest.approx(1.0)
    # AP@k denominator is min(n_relevant, k): 2 hits in top-2 when 5 exist -> 1.0.
    assert _average_precision([3, 2], 5, 2) == pytest.approx(1.0)


def test_empty_not_file_does_not_truncate_page(lib: Store) -> None:
    cases = load_cases(_write_set(lib, [
        {"query": "resistor junction", "expect": {"file": "handbook/couplers.md", "not_file": ""}},
    ]))
    report = evaluate(lib, cases, k=5, mode="word")
    assert report["results"][0]["status"] == "passed"
    assert report["results"][0]["rank"] == 2


@pytest.fixture
def lib(tmp_path: Path) -> Store:
    return build_eval_library(tmp_path)


def test_single_target_ndcg_is_inverse_log_and_map_is_mrr(lib: Store) -> None:
    cases = load_cases(_write_set(lib, [
        {"query": "resistor junction", "expect": {"file": "handbook/couplers.md", "text": "isolated"}},
    ]))
    report = evaluate(lib, cases, k=5, mode="word")
    item = report["results"][0]
    assert item["rank"] == 2  # dividers covers both words, couplers only "resistor"
    assert item["ndcg"] == pytest.approx(round(1 / math.log2(3), 4))
    assert item["ap"] == report["mrr"] == 0.5
    assert report["ndcg_at_k"] == item["ndcg"] and report["map"] == report["mrr"]


def test_graded_relevant_entries_feed_ndcg_and_map(lib: Store) -> None:
    cases = load_cases(_write_set(lib, [
        {"query": "resistor junction", "expect": {"file": "handbook/dividers.md", "text": "junction"},
         "relevant": [{"expect": {"file": "handbook/couplers.md", "text": "isolated"}, "grade": 1}]},
    ]))
    item = evaluate(lib, cases, k=5, mode="word")["results"][0]
    assert item["rank"] == 1 and item["status"] == "passed"
    assert item["ndcg"] == 1.0 and item["ap"] == 1.0  # the grade-1 passage sits right behind it

    inverted = load_cases(_write_set(lib, [
        {"query": "resistor junction", "expect": {"file": "handbook/couplers.md", "text": "isolated"},
         "relevant": [{"expect": {"file": "handbook/dividers.md", "text": "junction"}, "grade": 2}]},
    ]))
    item = evaluate(lib, inverted, k=5, mode="word")["results"][0]
    ideal = 7 + 3 / math.log2(3)  # grades [2, 3] against the ideal [3, 2]
    assert item["ndcg"] == pytest.approx(round((3 + 7 / math.log2(3)) / ideal, 4))
    assert item["ap"] == 1.0  # binary AP: both listed passages were found


def test_relevant_entries_never_pass_a_case(lib: Store) -> None:
    cases = load_cases(_write_set(lib, [
        {"query": "resistor junction", "expect": {"file": "handbook/nowhere.md"},
         "relevant": [{"expect": {"file": "handbook/couplers.md", "text": "isolated"}, "grade": 1}]},
    ]))
    report = evaluate(lib, cases, k=5, mode="word")
    item = report["results"][0]
    assert item["status"] == "failed" and item["rank"] is None
    assert report["recall_at_k"] == 0.0
    assert item["ndcg"] is not None and item["ndcg"] > 0  # the graded page still says how close it came


def test_two_hits_on_one_entry_only_count_once(lib: Store) -> None:
    cases = load_cases(_write_set(lib, [
        # No file pinned: both handbook sections carry this passage, and both come back.
        {"query": "isolation resistor", "expect": {"kind": "section", "text": "isolation resistor"}},
    ]))
    report = evaluate(lib, cases, k=5, mode="word")
    item = report["results"][0]
    assert item["rank"] == 1
    # The passage is spent once: the second hit that carries it adds neither grade nor precision.
    assert item["ndcg"] == 1.0 and item["ap"] == 1.0


def test_load_cases_validates_relevant_entries(tmp_path: Path) -> None:
    path = tmp_path / "bad.yaml"
    path.write_text("- query: q\n  expect: {file: x}\n  relevant: [{expect: {file: y}, grade: 9}]\n", encoding="utf-8")
    with pytest.raises(ValueError, match="grade"):
        load_cases(path)
    bool_path = tmp_path / "bool_grade.yaml"
    bool_path.write_text("- query: q\n  expect: {file: x}\n  relevant: [{expect: {file: y}, grade: true}]\n", encoding="utf-8")
    with pytest.raises(ValueError, match="grade"):
        load_cases(bool_path)


def test_diff_reports_aligns_by_id_and_query_across_reorder_and_rejects_bool_nan() -> None:
    baseline = {
        "recall_at_k": 0.5,
        "mrr": True,  # bool must never be accepted as a numeric metric
        "ndcg_at_k": float("nan"),
        "results": [
            {"number": 1, "id": "q-alpha", "query": "alpha question", "status": "passed", "rank": 2},
            {"number": 2, "query": "beta question", "status": "failed", "rank": None},
            {"number": 3, "query": "removed question", "status": "passed", "rank": 1},
        ],
    }
    current = {
        "recall_at_k": 1.0,
        "mrr": 0.9,
        "ndcg_at_k": float("inf"),
        "results": [
            {"number": 1, "query": "inserted question", "status": "passed", "rank": 1},
            {"number": 2, "query": "beta question", "status": "passed", "rank": 3},
            {"number": 3, "id": "q-alpha", "query": "alpha question reworded", "status": "passed", "rank": 1},
        ],
    }
    diff = diff_reports(baseline, current)
    by_query = {row["query"]: row for row in diff["rows"]}
    assert by_query["alpha question reworded"]["change"] == "up"
    assert by_query["alpha question reworded"]["rank_before"] == 2
    assert by_query["alpha question reworded"]["rank_after"] == 1
    assert by_query["beta question"]["change"] == "up"
    assert by_query["inserted question"]["change"] == "new"
    assert by_query["removed question"]["change"] == "gone"
    assert diff["moved"] == {"up": 2, "down": 0, "same": 0, "new": 1, "gone": 1}

    metrics = {item["metric"]: item for item in diff["metrics"]}
    assert metrics["mrr"]["before"] is None and metrics["mrr"]["delta"] is None
    assert metrics["ndcg_at_k"]["before"] is None and metrics["ndcg_at_k"]["after"] is None
    assert metrics["ndcg_at_k"]["delta"] is None
    # Output must serialize strictly with allow_nan=False.
    json.dumps(diff, allow_nan=False)


def test_latency_is_reported_per_case_and_as_percentiles(lib: Store) -> None:
    cases = load_cases(_write_set(lib, [
        {"query": "resistor junction", "expect": {"file": "handbook/dividers.md"}},
        {"query": "branchline coupler hfss", "expect": {"file": "branchline_v1/meta.json"}},
    ]))
    report = evaluate(lib, cases, k=5, mode="word")
    assert all(item["ms"] >= 0.0 for item in report["results"])
    assert report["latency_ms_p50"] is not None
    assert report["latency_ms_p95"] >= report["latency_ms_p50"]


def test_a_marked_copy_answers_with_its_grade(lib: Store) -> None:
    cases = load_cases(_write_set(lib, [
        {"query": "resistor junction", "expect": {"file": "handbook/dividers_reprint.md", "text": "junction"}},
    ]))
    report = evaluate(lib, cases, k=5, mode="word")
    assert report["recall_at_k"] == 1.0  # the reprint is a marked copy of the divider passage


# ---------------------------------------------------------------- the diff
def test_diff_reports_marks_every_case_and_metric() -> None:
    baseline = {
        "recall_at_k": 0.75, "mrr": 0.6, "ndcg_at_k": 0.7, "map": 0.6, "latency_ms_p50": 10.0,
        "results": [
            {"number": 1, "query": "a", "status": "passed", "rank": 3},
            {"number": 2, "query": "b", "status": "passed", "rank": 1},
            {"number": 4, "query": "d", "status": "failed", "rank": None},
            {"number": 5, "query": "e", "status": "passed", "rank": 2},
        ],
    }
    current = {
        "recall_at_k": 0.75, "mrr": 0.8, "ndcg_at_k": 0.9, "map": 0.8, "latency_ms_p50": 12.5,
        "results": [
            {"number": 1, "query": "a", "status": "passed", "rank": 1},
            {"number": 2, "query": "b", "status": "failed", "rank": None},
            {"number": 4, "query": "d", "status": "passed", "rank": 4},
            {"number": 6, "query": "f", "status": "passed", "rank": 1},
        ],
    }
    report = diff_reports(baseline, current)
    by_number = {row["number"]: row for row in report["rows"]}
    assert by_number[1]["change"] == "up" and by_number[1]["rank_after"] == 1
    assert by_number[2]["change"] == "down"
    assert by_number[4]["change"] == "up"  # from unanswered to rank 4
    assert by_number[5]["change"] == "gone" and by_number[6]["change"] == "new"
    assert report["moved"] == {"up": 2, "down": 1, "same": 0, "new": 1, "gone": 1}
    metrics = {item["metric"]: item for item in report["metrics"]}
    assert metrics["mrr"]["delta"] == pytest.approx(0.2)
    assert metrics["latency_ms_p50"]["delta"] == pytest.approx(2.5)
    assert report["recall_down"] is False  # 3 of 4 answered before, 3 of 4 after

    worse = diff_reports({**baseline, "recall_at_k": 0.75}, {**current, "recall_at_k": 0.5})
    assert worse["recall_down"] is True


def _write_report(path: Path, report: dict) -> Path:
    path.write_text(json.dumps(report), encoding="utf-8")
    return path


def test_eval_diff_cli_never_opens_the_library(tmp_path: Path) -> None:
    base = _write_report(tmp_path / "base.json", {
        "recall_at_k": 0.5, "mrr": 0.5,
        "results": [{"number": 1, "query": "q", "status": "passed", "rank": 1},
                    {"number": 2, "query": "r", "status": "failed", "rank": None}],
    })
    better = _write_report(tmp_path / "better.json", {
        "recall_at_k": 1.0, "mrr": 1.0,
        "results": [{"number": 1, "query": "q", "status": "passed", "rank": 1},
                    {"number": 2, "query": "r", "status": "passed", "rank": 2}],
    })
    worse = _write_report(tmp_path / "worse.json", {
        "recall_at_k": 0.0, "mrr": 0.0,
        "results": [{"number": 1, "query": "q", "status": "failed", "rank": None},
                    {"number": 2, "query": "r", "status": "failed", "rank": None}],
    })
    runner = CliRunner()
    # A home that does not exist: the diff must not touch a library at all.
    empty_home = str(tmp_path / "not-a-library")
    up = runner.invoke(app, ["--home", empty_home, "eval", "--diff", str(base), str(better)])
    assert up.exit_code == 0, up.output
    assert "- -> 2 (up)" in up.output and "failed -> passed" in up.output
    assert "recall_at_k  0.5 -> 1.0" in up.output
    assert "  1 " not in up.output  # the unchanged case says nothing in a diff
    assert not (tmp_path / "not-a-library").exists()
    down = runner.invoke(app, ["--home", empty_home, "eval", "--diff", str(base), str(worse)])
    assert down.exit_code == 1 and "recall@k went down" in down.output
    as_json = runner.invoke(app, ["--home", empty_home, "eval", "--diff", str(base), str(better), "--json"])
    assert as_json.exit_code == 0 and json.loads(as_json.output)["recall_down"] is False
    missing = runner.invoke(app, ["--home", empty_home, "eval", "--diff", str(base), str(tmp_path / "nope.json")])
    assert missing.exit_code == 2


# ------------------------------------------------------------- the task sets
def test_the_example_task_set_passes_on_the_library_it_describes(lib: Store) -> None:
    report = run_tasks(lib, load_tasks(EXAMPLE_TASKS))
    assert report["tasks"] == 7
    assert report["passed"] == 7, [(t["id"], t["checks_failed"]) for t in report["results"] if t["status"] == "failed"]
    assert report["recall"] == 1.0
    assert 0 < report["citations_verified"] == report["citations_total"]


def test_a_failing_expectation_names_what_did_not_hold(tmp_path: Path) -> None:
    lib = build_eval_library(tmp_path)
    path = tmp_path / "unknown_tool.yaml"
    path.write_text("tasks:\n  - tool: no_such_tool\n", encoding="utf-8")
    with pytest.raises(ValueError, match="unknown tool"):
        load_tasks(path)

    report = run_tasks(lib, [{
        "number": 1, "id": "hopeless-range", "tool": "find_designs_by_spec",
        "inputs": {"band_ghz": [2.3, 2.5], "template_family": "branchline_coupler"},
        "expect": {"min_matches": 99, "numeric_bounds": {"params.series_w_mm": [10.0, 11.0]}},
    }])
    item = report["results"][0]
    assert item["status"] == "failed" and len(item["checks_failed"]) == 2
    assert any("wanted at least 99" in check for check in item["checks_failed"])
    assert any("within [10.0, 11.0]" in check for check in item["checks_failed"])
    assert report["passed"] == 0 and report["citations_total"] >= 1  # citations were still verified
    # An input the tool does not take is a broken task, reported as failed, not a crash.
    broken = run_task(lib, {"number": 1, "id": "bad-input", "tool": "find_designs_by_spec",
                            "inputs": {"no_such_kwarg": 1}, "expect": {}})
    assert broken["status"] == "failed" and any("call failed" in check for check in broken["checks_failed"])


def test_bounds_warning_expectations(lib: Store) -> None:
    report = run_tasks(lib, [
        {"number": 1, "id": "few-points", "tool": "prior_bounds",
         "inputs": {"template_family": "patch_antenna"},
         "expect": {"bounds_method": "minmax", "fallback": False}},
        {"number": 2, "id": "few-points-must-warn", "tool": "prior_bounds",
         "inputs": {"template_family": "patch_antenna"},
         "expect": {"bounds_method": "iqr"}},  # two points cannot give quartile bounds: this task must fail
        {"number": 3, "id": "empty-family", "tool": "prior_bounds",
         "inputs": {"template_family": "cpw_filter"},
         "expect": {"fallback": True, "notes_contain": "No matching record states a substrate"}},
    ])
    by_id = {item["id"]: item for item in report["results"]}
    assert by_id["few-points"]["status"] == "passed"
    assert by_id["few-points-must-warn"]["status"] == "failed"
    assert any("bounds method is 'minmax'" in check for check in by_id["few-points-must-warn"]["checks_failed"])
    assert by_id["empty-family"]["status"] == "passed"


def test_a_citation_that_does_not_verify_fails_the_task(tmp_path: Path) -> None:
    lib = build_eval_library(tmp_path)
    # A run with no text and no title: its citation can only quote the asset id, which verifies nowhere.
    empty_id = _add(lib, "runs", tmp_path / "lake" / "runs", "empty_run/meta.json", [AssetDraft(
        kind="design_run", title="", locator="run", text="",
        fields={"params": {"arm_len_mm": 19.0}},
    )], sha="6" * 64)[0]
    good_id = lib.conn.execute(
        "SELECT asset_id FROM assets WHERE kind = 'design_run' AND title = 'branchline hfss v1'"
    ).fetchone()[0]
    report = run_task(lib, {"number": 1, "id": "compare-with-a-blind-spot", "tool": "compare_design_assets",
                            "inputs": {"asset_ids": [empty_id, good_id]}, "expect": {}})
    assert report["status"] == "failed"
    assert report["citations_total"] == 2 and report["citations_verified"] == 1
    assert any("1 of 2 citations did not verify" in check for check in report["checks_failed"])


def test_eval_tasks_cli(tmp_path: Path) -> None:
    lib = build_eval_library(tmp_path)
    lib.close()
    runner = CliRunner()
    ok = runner.invoke(app, ["--home", str(tmp_path), "eval", "--tasks", str(EXAMPLE_TASKS)])
    assert ok.exit_code == 0, ok.output
    assert "passed 7" in ok.output

    broken = tmp_path / "broken.yaml"
    broken.write_text(
        "tasks:\n"
        "  - id: wrong\n"
        "    tool: find_designs_by_spec\n"
        "    inputs: {}\n"
        "    expect: {min_matches: 1, template_family: cpw_filter}\n",  # no such family is recorded
        encoding="utf-8",
    )
    bad = runner.invoke(app, ["--home", str(tmp_path), "eval", "--tasks", str(broken)])
    assert bad.exit_code == 1 and "failed" in bad.output
    as_json = runner.invoke(app, ["--home", str(tmp_path), "eval", "--tasks", str(EXAMPLE_TASKS), "--json"])
    payload = json.loads(as_json.output)
    assert payload["passed"] == 7 and payload["citations_verified"] == payload["citations_total"]


# ------------------------------------------------------------- the set CLI
def test_eval_set_cli_reports_the_new_metrics(tmp_path: Path) -> None:
    lib = build_eval_library(tmp_path)
    set_file = _write_set(lib, [
        {"query": "resistor junction", "expect": {"file": "handbook/dividers.md", "text": "junction"}},
    ])
    lib.close()
    runner = CliRunner()
    ok = runner.invoke(app, ["--home", str(tmp_path), "eval", "--set", str(set_file), "--k", "5", "--json"])
    assert ok.exit_code == 0, ok.output
    payload = json.loads(ok.output)
    for key in ("recall_at_k", "mrr", "ndcg_at_k", "map", "latency_ms_p50", "latency_ms_p95", "results"):
        assert key in payload
    assert payload["results"][0]["ms"] >= 0.0
    plain = runner.invoke(app, ["--home", str(tmp_path), "eval", "--set", str(set_file)])
    assert plain.exit_code == 0 and "recall@5" in plain.output
    nothing = runner.invoke(app, ["--home", str(tmp_path), "eval"])
    assert nothing.exit_code == 2 and "--set" in nothing.output


def _write_set(lib: Store, cases: list[dict]) -> Path:
    docs = Path(lib.conn.execute("SELECT path FROM roots WHERE id = 'docs'").fetchone()[0])
    path = docs.parent / "eval_set.yaml"
    lines = []
    for case in cases:
        lines.append("- query: " + json.dumps(case["query"]))
        lines.append("  expect: " + json.dumps(case["expect"]))
        if "relevant" in case:
            lines.append("  relevant: " + json.dumps(case["relevant"]))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path
