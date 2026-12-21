"""Tests for the 3-arm Agent A/B harness and Wave 6A benchmark bug fixes."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest
from benchmarks.agent_ab import (
    ARMS,
    ABTask,
    MockAdapter,
    build_arm_prompt,
    load_tasks,
    run_ab,
    score_response,
)
from benchmarks.range_prior.offline_3d import _make_splits, evaluate_pool
from benchmarks.vector_index.bench_ann import _tie_aware_recall
from benchmarks.warm_start.protocol import Point, select_prior, sign_test_p, to_target
from benchmarks.warm_start.run import _is_number, with_params

from design_kb.config import LibraryConfig
from design_kb.demo import run_demo
from design_kb.store import Store


def test_agent_ab_runs_three_arms_on_demo_library(tmp_path: Path) -> None:
    config = LibraryConfig(home=tmp_path / "lib")
    run_demo(config, tmp_path / "samples")
    store = Store.open(config.home / "dkb.sqlite3")
    try:
        task = ABTask(
            task_id="wilkinson-start",
            template="wilkinson_power_divider",
            question="Suggest starting arm_len_mm and the key tuning rule.",
            required_keywords=("arm_len_mm", "f_meas"),
            numeric_ranges={"arm_len_mm": (17.5, 21.0)},
            raw_doc_snippets=("Long raw note. " * 400,),
            raw_char_budget=300,
            compact_char_budget=2400,
        )
        p_bare, m_bare = build_arm_prompt(task, "bare", store=store)
        p_raw, m_raw = build_arm_prompt(task, "raw_docs", store=store)
        p_kb, m_kb = build_arm_prompt(task, "compact_kb", store=store)
        assert m_bare["context_chars"] == 0 and "COMPACT KB" not in p_bare
        assert m_raw["truncated"] is True and m_raw["context_chars"] <= 300 and "RAW DOCUMENTS" in p_raw
        assert m_kb["cited_asset_ids"] and "COMPACT KB" in p_kb

        report = run_ab([task], MockAdapter(), store=store)
        assert report["arms"] == list(ARMS)
        assert report["summary"]["compact_kb"]["mean_score"] > report["summary"]["bare"]["mean_score"]
        assert report["summary"]["compact_kb"]["total_citations_verified"] >= 1
        assert report["lift"]["compact_kb_vs_bare_delta"] > 0
        # Ensure strict JSON compatibility (no NaN/Inf).
        json.dumps(report, allow_nan=False)
    finally:
        store.close()


def test_score_response_catches_hallucinations_and_invalid_citations() -> None:
    task = ABTask(
        task_id="t1",
        template="wilkinson_power_divider",
        question="q",
        required_keywords=("arm_len_mm",),
        numeric_ranges={"arm_len_mm": (18.0, 19.0)},
        forbidden_hallucinations=("magic constant",),
    )
    clean = score_response(
        task,
        "Use arm_len_mm: 18.4 [cite: real-id-1]",
        allowed_asset_ids={"real-id-1"},
    )
    assert clean["hallucination_detected"] is False
    assert clean["score"] == 1.0

    bad = score_response(
        task,
        "Guaranteed to pass with magic constant, arm_len_mm: 99.0 [cite: fake-999]",
        allowed_asset_ids={"real-id-1"},
    )
    assert bad["hallucination_detected"] is True
    assert "fake-999" in bad["citations_invalid"]
    assert bad["numeric_score"] == 0.0
    assert bad["score"] < clean["score"]


def test_agent_ab_load_tasks_yaml_and_json(tmp_path: Path) -> None:
    y = tmp_path / "ab.yaml"
    y.write_text(
        "- id: a1\n  template: wilkinson_power_divider\n  question: q\n"
        "  numeric_ranges: {arm_len_mm: [18.0, 20.0]}\n",
        encoding="utf-8",
    )
    (t_yaml,) = load_tasks(y)
    assert t_yaml.task_id == "a1" and t_yaml.numeric_ranges["arm_len_mm"] == (18.0, 20.0)

    j = tmp_path / "ab.json"
    j.write_text(
        json.dumps({"tasks": [{"task_id": "j1", "template": "patch", "question": "q"}]}),
        encoding="utf-8",
    )
    (t_json,) = load_tasks(j)
    assert t_json.task_id == "j1" and t_json.template == "patch"


def test_bench_ann_tie_aware_recall_truncates_to_k() -> None:
    # 20 items with strictly descending scores; only top 10 belong in Recall@10.
    scores = np.array([20 - i for i in range(20)], dtype=np.float32)
    ids = [f"id-{i}" for i in range(20)]
    index_of = {aid: i for i, aid in enumerate(ids)}
    # Put all 10 true top hits AFTER rank 10 in a 20-item over-fetched list.
    reversed_ids = ids[10:] + ids[:10]
    assert _tie_aware_recall(scores, reversed_ids, index_of, k=10) == 0.0
    assert _tie_aware_recall(scores, ids[:10], index_of, k=10) == 1.0
    assert _tie_aware_recall(scores, ids[:5] + ids[15:20], index_of, k=10) == pytest.approx(0.5)


def test_offline_3d_reports_target_retention_and_exhaustive_flag() -> None:
    pts = [
        {"run_id": f"r{i}", "params": {"x": float(i)}, "metrics": {"s11_db_max_in_band": -18.0 if i < 4 else -8.0}}
        for i in range(8)
    ]
    # Box keeps only 1 of 4 targets and 1 non-target -> pool_size=2 <= budget=10 (exhaustive!)
    st = evaluate_pool(pts, bounds={"x": {"low": 2.5, "high": 4.5}}, target_le=-15.0, budget=10, seeds=20)
    assert st["pool_size"] == 2
    assert st["is_exhaustive"] is True
    assert st["hit_rate"] == 1.0  # masked by exhaustive sampling
    assert st["target_retention_rate"] == pytest.approx(0.25)  # exposed!
    assert st["feasibility_rate"] == pytest.approx(0.5)

    # Multi-point study groups trigger LOSO splitting; unique run_ids trigger deterministic K-fold.
    strategy_kfold, folds_kfold = _make_splits(pts, target_le=-15.0, k_folds=4)
    assert strategy_kfold == "deterministic_4fold" and len(folds_kfold) == 4
    grouped = [
        {**pt, "study": "s1" if i < 4 else "s2"}
        for i, pt in enumerate(pts)
    ]
    strategy_loso, folds_loso = _make_splits(grouped, target_le=-15.0)
    assert strategy_loso == "loso_study" and len(folds_loso) == 2


def test_warm_start_finite_and_recipe_value_dict_fixes() -> None:
    assert to_target([float("nan"), 0.5, -1.0], 0.0) == 3
    assert _is_number(float("nan")) is False and _is_number(True) is False
    pts = [
        Point(params={"a": 0.5}, cost=float("nan"), metrics={}, run_id="r1", trial_number=0),
        Point(params={"a": 0.5}, cost=2.0, metrics={}, run_id="r1", trial_number=1),
    ]
    selected, report = select_prior(pts, {"a": (0.0, 1.0)}, target=1.0, k=2)
    assert len(selected) == 1 and selected[0].cost == 2.0 and report["invalid_cost"] == 1
    assert sign_test_p(600, 600) == pytest.approx(1.0)
    rendered = with_params({"params": {"a": {"value": 1.0, "unit": "mm"}, "b": 2.0}}, {"a": 3.5, "b": 4.0})
    assert "value: 3.5" in rendered and "unit: mm" in rendered and "b: 4.0" in rendered


def test_wave8c_benchmark_fixes(tmp_path: Path) -> None:
    from benchmarks.vector_index.bench_ann import _percentile

    # _percentile uses round(fraction * (n - 1)) so 0.5 on [10, 20, 30] -> 20, 1.0 -> 30.
    assert _percentile([10.0, 20.0, 30.0], 0.0) == 10.0
    assert _percentile([10.0, 20.0, 30.0], 0.5) == 20.0
    assert _percentile([10.0, 20.0, 30.0], 1.0) == 30.0

    # score_response strictly enforces allowed_asset_ids even when store is provided.
    config = LibraryConfig(home=tmp_path / "lib")
    run_demo(config, tmp_path / "samples")
    store = Store.open(config.home / "dkb.sqlite3")
    try:
        real_id = store.conn.execute("SELECT asset_id FROM assets LIMIT 1").fetchone()[0]
        task = ABTask(task_id="t", template="wilkinson_power_divider", question="arm_len_mm")
        bare_scored = score_response(task, f"ref [cite: {real_id}]", store=store, allowed_asset_ids=())
        assert real_id in bare_scored["citations_invalid"]
        allowed_scored = score_response(task, f"ref [cite: {real_id}]", store=store, allowed_asset_ids={real_id})
        assert real_id in allowed_scored["citations_verified"]

        # Raw docs context includes asset_id; compact_kb preserves citations under tight budget.
        p_raw, m_raw = build_arm_prompt(task, "raw_docs", store=store, raw_char_budget=2400)
        assert "asset_id:" in p_raw and m_raw["cited_asset_ids"]
        p_kb, m_kb = build_arm_prompt(task, "compact_kb", store=store, compact_char_budget=400)
        assert '"citations"' in p_kb and m_kb["cited_asset_ids"]
    finally:
        store.close()
