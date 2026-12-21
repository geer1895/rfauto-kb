"""Tests for eval_tasks: new service tools, echo stripping, and finite numeric checks."""

from __future__ import annotations

import math
from pathlib import Path

from design_kb.config import LibraryConfig
from design_kb.demo import run_demo
from design_kb.eval_tasks import _failed_checks, _num, load_tasks, run_task, run_tasks
from design_kb.store import Store


def test_num_rejects_bool_and_non_finite() -> None:
    assert _num(1.5) is True
    assert _num(0) is True
    assert _num(True) is False
    assert _num(False) is False
    assert _num(float("nan")) is False
    assert _num(float("inf")) is False
    assert _num(-float("inf")) is False


def test_failed_checks_strips_echoed_input_parameters() -> None:
    # An empty nearest_eval response echoes query params; assertions must NOT falsely pass.
    empty_nn = {
        "schema": "dkb.nearest_eval.v1",
        "template": "missing_family",
        "query": {"arm_len_mm": 18.0},
        "neighbors": [],
        "estimate": {},
    }
    failures = _failed_checks(
        empty_nn,
        {
            "template_family": "missing_family",
            "fields_present": ["arm_len_mm"],
            "numeric_bounds": {"arm_len_mm": [17.0, 19.0]},
        },
        inputs={"template": "missing_family", "params": {"arm_len_mm": 18.0}},
    )
    assert len(failures) == 3

    # An empty worked_case echoes requested template inside spec.
    empty_card = {
        "schema": "dkb.worked_case.v1",
        "spec": {"template": "missing_family", "band": "2.4", "substrate": "fr4"},
        "best_examples": [],
    }
    card_failures = _failed_checks(
        empty_card,
        {"template_family": "missing_family"},
        inputs={"template": "missing_family", "band": "2.4", "substrate": "fr4"},
    )
    assert card_failures


def test_failed_checks_rejects_non_finite_values_and_spans() -> None:
    outcome = {"hits": [{"params": {"x": float("nan")}}]}
    f_nan = _failed_checks(outcome, {"numeric_bounds": {"params.x": [-10.0, 10.0]}})
    assert any("within [-10.0, 10.0]" in msg for msg in f_nan)

    f_inf_span = _failed_checks(
        {"hits": [{"params": {"x": 1.0}}]},
        {"numeric_bounds": {"params.x": [0.0, math.inf]}},
    )
    assert any("invalid numeric_bounds" in msg for msg in f_inf_span)

    f_bool_count = _failed_checks({"total_matches": True}, {"min_matches": 1})
    assert any("found 0 match(es)" in msg for msg in f_bool_count)


def test_match_count_supports_diagnose_design_issue_lists() -> None:
    assert _failed_checks({"rules": [{"id": "R1"}], "passages": [], "top_points": []}, {"min_matches": 1}) == []
    assert _failed_checks({"rules": [], "passages": [{"title": "p"}], "top_points": []}, {"min_matches": 1}) == []
    assert _failed_checks({"rules": [], "top_points": [{"cost": 0.1}]}, {"min_matches": 1}) == []
    empty_diag = {"rules": [], "top_points": [], "passages": [], "sensitivities": []}
    assert any("found 0 match(es)" in msg for msg in _failed_checks(empty_diag, {"min_matches": 1}))


def test_new_service_tools_pass_on_demo_library(tmp_path: Path) -> None:
    config = LibraryConfig(home=tmp_path / "lib")
    run_demo(config, tmp_path / "samples")
    store = Store.open(config.home / "dkb.sqlite3")
    try:
        yaml_path = tmp_path / "tasks.yaml"
        yaml_path.write_text(
            """tasks:
  - id: case-wilkinson
    tool: worked_case
    inputs: {template: wilkinson_power_divider}
    expect:
      min_matches: 1
      fields_present: [best_examples.params.arm_len_mm, rules.rule_id, sensitivities.param]
  - id: accel-wilkinson
    tool: acceleration_plan
    inputs: {template: wilkinson_power_divider}
    expect:
      min_matches: 1
      fields_present: [parameter_ranges.arm_len_mm.median, dimension_hints.role]
  - id: nearest-wilkinson
    tool: nearest_eval
    inputs: {template: wilkinson_power_divider, params: {arm_len_mm: 18.6, series_w_mm: 0.37}}
    expect:
      min_matches: 1
      numeric_bounds: {neighbors.params.arm_len_mm: [18.0, 21.0]}
  - id: wave-ri
    tool: waveform_search
    inputs: {f_min_ghz: 2.3, f_max_ghz: 2.5, s11_max_db: -15.0}
    expect:
      min_matches: 1
""",
            encoding="utf-8",
        )
        tasks = load_tasks(yaml_path)
        report = run_tasks(store, tasks)
        assert report["tasks"] == 4
        assert report["passed"] == 4, report["results"]
        assert report["recall"] == 1.0
        assert report["citations_verified"] == report["citations_total"] > 0

        # Non-existent template must fail min_matches and template_family checks.
        missing = run_task(
            store,
            {
                "number": 1,
                "id": "missing-case",
                "tool": "worked_case",
                "inputs": {"template": "no_such_template"},
                "expect": {"min_matches": 1, "template_family": "no_such_template"},
            },
        )
        assert missing["status"] == "failed"
        assert len(missing["checks_failed"]) == 2
    finally:
        store.close()


def test_wave8b_echo_strip_and_anchored_collect() -> None:
    # specs / facets / top-level template_family are stripped when echoing inputs.
    echoed = {
        "specs": {"template_family": "ghost_tpl"},
        "facets": {"template_family": "ghost_tpl"},
        "template_family": "ghost_tpl",
        "hits": [],
    }
    failures = _failed_checks(
        echoed,
        {"template_family": "ghost_tpl"},
        inputs={"template_family": "ghost_tpl"},
    )
    assert failures

    # Anchored _collect prevents anti_patterns/caution_zones/excluded from satisfying positive sections.
    card = {
        "best_examples": [],
        "anti_patterns": [{"params": {"arm_len_mm": 18.0}, "cost": 9.9}],
        "caution_zones": [{"bounds": {"arm_len_mm": {"min": 10.0, "max": 20.0}}}],
        "excluded": [{"params": {"arm_len_mm": 18.0}}],
    }
    f_card = _failed_checks(
        card,
        {
            "fields_present": ["best_examples.params.arm_len_mm", "params.arm_len_mm"],
            "numeric_bounds": {"best_examples.params.arm_len_mm": [17.0, 19.0]},
        },
    )
    assert len(f_card) == 3
