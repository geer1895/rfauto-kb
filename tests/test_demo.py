"""The demo end to end: its samples, its library, and how the evaluation set is scored."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from conftest import make_ingestor
from design_kb.config import LibraryConfig, RootConfig
from design_kb.demo import FILES, run_demo, write_samples
from design_kb.eval import evaluate, load_cases
from design_kb.search import SearchQuery, run_search
from design_kb.store import Store

MALFORMED = """\
- query: a case without an expect block
"""


def test_write_samples_refuses_a_filled_folder_and_writes_every_listed_file(tmp_path: Path) -> None:
    folder = tmp_path / "samples"
    written = write_samples(folder)
    assert set(written) == set(FILES) | {"images/label.png"}
    for name, text in FILES.items():
        assert (folder / name).read_text(encoding="utf-8") == text
    assert (folder / "images" / "label.png").read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    with pytest.raises(ValueError, match="not empty"):
        write_samples(folder)


@pytest.fixture(scope="module")
def demo(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[dict[str, Any], Store]]:
    """One demo run shared by the tests that only read from it."""
    config = LibraryConfig(home=tmp_path_factory.mktemp("demo-library"))
    result = run_demo(config, tmp_path_factory.mktemp("demo"))
    store = Store.open(config.home / "dkb.sqlite3")
    try:
        yield result, store
    finally:
        store.close()


def test_run_demo_passes_in_a_temporary_library(tmp_path: Path) -> None:
    result = run_demo(LibraryConfig(home=tmp_path / "library"), tmp_path / "samples")
    assert result["passed"] is True and result["min_recall"] == 0.9
    assert result["scan"]["failed"] == 0 and result["scan"]["degraded"] == 0
    scored = result["evaluation"]
    assert scored["recall_at_k"] == 1.0 and scored["mrr"] == 1.0
    assert all(item["status"] != "failed" for item in scored["results"])


def test_the_hard_negative_case_is_answered_by_the_couplers_notes(
    demo: tuple[dict[str, Any], Store],
) -> None:
    _result, store = demo
    hits, total = run_search(store, SearchQuery(text="isolated port terminated in 50 ohm", limit=5))
    assert total > 0 and hits
    first = hits[0]["files"][0]["rel_path"]
    assert "couplers" in first, f"the couplers notes did not rank first: {first}"
    assert not any("dividers" in hit["files"][0]["rel_path"] for hit in hits[:1])


def test_evaluate_skips_a_case_whose_extra_is_missing_and_never_counts_it(
    demo: tuple[dict[str, Any], Store],
) -> None:
    _result, store = demo
    cases = [
        {"number": 1, "query": "isolation resistor placement", "extras": ["no_such_extra_module"],
         "expect": {"file": "handbook/dividers.md", "text": "0.5 mm"}},
        {"number": 2, "query": "isolation resistor placement",
         "expect": {"file": "handbook/dividers.md", "text": "0.5 mm"}},
    ]
    scored = evaluate(store, cases, k=5)
    assert scored["cases"] == 2 and scored["scored"] == 1 and scored["skipped"] == 1
    skipped, passed = scored["results"]
    assert skipped["status"] == "skipped" and "no_such_extra_module" in skipped["reason"]
    assert "rank" not in skipped  # a skipped case is never counted as passed
    assert passed["status"] == "passed" and scored["recall_at_k"] == 1.0


def test_load_cases_rejects_a_malformed_set_and_numbers_a_good_one(tmp_path: Path) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text(MALFORMED, encoding="utf-8")
    with pytest.raises(ValueError, match="needs a query and an expect block"):
        load_cases(bad)
    bad.write_text("just a string, not a list\n", encoding="utf-8")
    with pytest.raises(ValueError, match="a YAML list"):
        load_cases(bad)
    good = tmp_path / "good.yaml"
    good.write_text("- query: width of the arm\n  expect: {text: \"quarter wavelength\"}\n", encoding="utf-8")
    (cases,) = load_cases(good)
    assert cases["number"] == 1


def test_the_not_file_rule_fails_a_case_the_look_alike_ranks_above(tmp_path: Path) -> None:
    store, ingestor = make_ingestor(tmp_path / "lib")
    data = tmp_path / "data"
    data.mkdir()
    (data / "right.md").write_text(
        "The isolation resistor absorbs the odd mode.\n", encoding="utf-8")
    (data / "lookalike.md").write_text(
        "isolation resistor isolation resistor isolation resistor odd mode\n", encoding="utf-8")
    ingestor.scan(RootConfig(name="tiny", path=data))
    hits, _total = run_search(store, SearchQuery(text="isolation resistor", limit=5))
    assert "lookalike" in hits[0]["files"][0]["rel_path"]  # the premise: the look-alike ranks above
    cases = [
        {"number": 1, "query": "isolation resistor", "expect": {"file": "right.md"}},
        {"number": 2, "query": "isolation resistor", "expect": {"file": "right.md",
                                                                "not_file": "lookalike.md"}},
    ]
    first, second = evaluate(store, cases, k=5)["results"]
    assert first["status"] == "passed" and first["rank"]  # without the rule the case is answered
    assert second["status"] == "failed" and not second["rank"]  # the look-alike came first: nothing
    store.close()


def test_demo_includes_rf_design_trajectory_rule_sensitivity_and_ri_s2p(
    demo: tuple[dict[str, Any], Store],
) -> None:
    from design_kb.service import acceleration_plan, nearest_eval, waveform_search, worked_case

    _result, store = demo
    kinds = {
        row["kind"]: row["c"]
        for row in store.conn.execute("SELECT kind, COUNT(*) AS c FROM assets GROUP BY kind").fetchall()
    }
    assert kinds.get("design_run", 0) >= 1
    assert kinds.get("eval_point", 0) >= 4
    assert kinds.get("rule", 0) >= 1
    assert kinds.get("sensitivity_ranking", 0) >= 1

    card = worked_case(store, "wilkinson_power_divider")
    assert card["spec"]["template"] == "wilkinson_power_divider"
    assert card["best_examples"]
    assert card["rules"]
    assert card["sensitivities"]
    assert card["tuning_trajectories"]

    plan = acceleration_plan(store, "wilkinson_power_divider")
    assert plan["n_good_facets"] >= 1
    assert "arm_len_mm" in plan["parameter_ranges"]
    assert plan["dimension_hints"]

    nn = nearest_eval(store, "wilkinson_power_divider", {"arm_len_mm": 18.6, "series_w_mm": 0.37})
    assert nn["not_a_solver_result"] is True
    assert nn["neighbors"]

    wave = waveform_search(store, f_min_ghz=2.3, f_max_ghz=2.5, s11_max_db=-15.0)
    assert wave["total"] >= 1
    hit_ids = [h["asset_id"] for h in wave["hits"]]
    files_map = store.asset_files(hit_ids)
    rel_paths = [item["rel_path"] for items in files_map.values() for item in items]
    assert any("divider_ri.s2p" in path for path in rel_paths)
    ri_row = store.conn.execute(
        "SELECT fields_json FROM assets WHERE kind = 's_param' AND title LIKE '%divider_ri%'"
    ).fetchone()
    assert ri_row is not None
    assert '"RI"' in ri_row["fields_json"]
