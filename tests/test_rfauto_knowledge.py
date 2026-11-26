from __future__ import annotations

from pathlib import Path

import pytest

from conftest import file_row, make_ingestor
from design_kb.config import RootConfig
from design_kb.connectors.rfauto_knowledge import RfautoKnowledgeConnector
from design_kb.search import SearchQuery, run_search

SENSITIVITY = """schema: sensitivity_rankings/v1
batch_id: batch_x
notes: 敏感性排序登记表
templates:
  branchline:
    method: central_finite_difference_elasticity
    n_samples: 7
    seed: null
    registered_at: '2026-10-19'
    target_quantity: y=串联臂 λ/4 谐振 f0
    ranking:
    - {param: arm_len_mm, score: 1.0}
    - {param: series_w_mm, score: 0.043}
  wilkinson:
    method: central_finite_difference_elasticity
    registered_at: 2026-10-20
    ranking:
    - {param: arm_len_mm, score: 1.0}
    - {param: shunt_w_mm, score: 0.0}
"""

VERIFIED = {
    "channel_vocab": ["fake", "openems", "hfss"],
    "description": "已验证设计库台账：只收判定 PASS 的设计",
    "entries": [
        {"design_id": "vd_1", "entry": {"il_db": -3.57, "rl_db": -15.16},
         "params": {"arm_len_mm": 19.49}, "params_digest": "ab" * 32,
         "registered_at": "2026-11-20T15:34:03+00:00", "template": "wilkinson_power_divider",
         "template_spec": "wilkinson",
         "verdict_source": {"channel": "fake", "n_objectives": 3, "n_pass": 3,
                            "report_sha": "cd" * 32, "run_dir": "runs/20260903_114827_12e7deea",
                            "verdict": "PASS"}},
        {"design_id": "vd_2", "entry": {"il_db": -3.20, "rl_db": -15.83},
         "params": {"arm_len_mm": 18.29},
         "registered_at": "2026-11-20T15:34:04+00:00", "template": "wilkinson_power_divider",
         "template_spec": "wilkinson",
         "verdict_source": {"channel": "hfss", "n_objectives": 3, "n_pass": 3,
                            "verdict": "PASS"}},
    ],
    "n_entries": 2,
    "schema_version": 1,
}

RULES = """rules:
- id: R001
  category: initial_value
  description: Wilkinson PD lambda/4 臂长初值估算
  formula: arm_len_mm = c / (4 * f0_ghz * 1e9 * sqrt(eff_epsilon_r))
  example: f0=2.4GHz -> arm~20.5mm
  applicable_models: [wilkinson_power_divider]
- id: R002
  category: diagnosis
  description: S11 谐振频率偏高
  hint: 检查馈电位置是否过短
  applicable_models: [all]
"""

TEMPLATE = """f0_ghz: 2.5
n_ports: 3
template: wilkinson
topology: T型分叉 + 双 λ/4 臂
substrate:
  er: 3.66
  h_mm: 0.508
params: [series_w_mm, shunt_w_mm, arm_len_mm]
nominal_params: {series_w_mm: 0.604, shunt_w_mm: 1.113, arm_len_mm: 18.1}
teaching:
  physics:
    summary: 输入 50Ω 在结点等分为两路
    derivations:
    - claim: 臂特征阻抗 √2·Z0
      formula: Z_t = sqrt(2)*Z0
      source: Pozar, Microwave Engineering
  sensitivity_ranking:
  - {param: arm_len_mm, order: 1}
"""

RECIPE = """model: wilkinson_power_divider
schema_version: 1
notes: 2.4GHz 等分 Wilkinson
params:
  arm_len_mm: {value: 20.5}
setup:
  solver: DrivenModal
objectives:
- {metric: s11_db, band: [2.3, 2.5], op: max_below, value: -15}
"""


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture
def knowledge(tmp_path: Path, home: Path, data: Path):
    _write(data / "knowledge/sensitivity_rankings.yaml", SENSITIVITY)
    _write(data / "knowledge/verified_designs.json", __import__("json").dumps(VERIFIED, ensure_ascii=False))
    _write(data / "knowledge/rules.yaml", RULES)
    _write(data / "docs/templates/wilkinson/meta.yaml", TEMPLATE)
    _write(data / "recipes/wilkinson_v1.yaml", RECIPE)
    _write(data / "knowledge/other.yaml", "title: something else\nvalues: [1, 2, 3]\n")
    _write(data / "docs/templates/other/meta.yaml", "name: not an rfauto template\n")
    store, ingestor = make_ingestor(home)
    ingestor.scan(RootConfig(name="rfauto", path=data))
    return store


def _assets(store, kind: str) -> list[dict]:
    return [
        {"title": row[0], "fields": __import__("json").loads(row[1]), "text": row[2]}
        for row in store.conn.execute(
            "SELECT title, fields_json, text FROM assets WHERE kind = ?", (kind,)
        )
    ]


def test_accepts_only_the_shapes_it_understands(tmp_path: Path) -> None:
    connector = RfautoKnowledgeConnector()
    _write(tmp_path / "knowledge/sensitivity_rankings.yaml", SENSITIVITY)
    _write(tmp_path / "other.yaml", "a: 1\n")
    assert connector.accepts(tmp_path / "knowledge/sensitivity_rankings.yaml") is True
    assert connector.accepts(tmp_path / "other.yaml") is False
    assert connector.accepts(tmp_path / "missing.yaml") is False


def test_sensitivity_ledger_is_cut_per_template(knowledge) -> None:
    rankings = {a["fields"]["template"]: a for a in _assets(knowledge, "sensitivity_ranking")}
    assert sorted(rankings) == ["branchline", "wilkinson"]
    branchline = rankings["branchline"]["fields"]
    assert [item["param"] for item in branchline["ranking"]] == ["arm_len_mm", "series_w_mm"]
    assert branchline["ranking"][1]["score"] == 0.043  # copied, not rescaled
    assert branchline["method"] == "central_finite_difference_elasticity"
    assert branchline["ledger_schema"] == "sensitivity_rankings/v1"
    assert branchline["source_file"] == "knowledge/sensitivity_rankings.yaml"
    assert "arm_len_mm" in rankings["branchline"]["text"]


def test_verified_designs_keep_their_verdict_and_channel(knowledge) -> None:
    designs = {a["fields"]["design_id"]: a["fields"] for a in _assets(knowledge, "verified_design")}
    assert sorted(designs) == ["vd_1", "vd_2"]
    fake, real = designs["vd_1"], designs["vd_2"]
    assert fake["verdict"] == "PASS" and fake["fidelity_tier"] == "fake" and fake["real_solver"] is False
    assert real["verdict"] == "PASS" and real["fidelity_tier"] == "hfss" and real["real_solver"] is True
    assert fake["params"] == {"arm_len_mm": 19.49} and fake["entry"] == {"il_db": -3.57, "rl_db": -15.16}
    assert fake["verdict_source"]["run_dir"] == "runs/20260903_114827_12e7deea"
    assert "管线" not in fake.get("verdict", "")  # the ledger's warning stays with the ledger
    assert "PASS" in fake["ledger_description"]


def test_rules_templates_and_recipes(knowledge) -> None:
    rules = {a["fields"]["id"]: a for a in _assets(knowledge, "rule")}
    assert sorted(rules) == ["R001", "R002"]
    assert rules["R001"]["fields"]["formula"].startswith("arm_len_mm = c / (4 * f0_ghz")
    assert rules["R002"]["fields"]["applicable_models"] == ["all"]
    assert "检查馈电位置" in rules["R002"]["text"]

    template = _assets(knowledge, "template")[0]["fields"]
    assert template["template"] == "wilkinson" and template["substrate"] == {"er": 3.66, "h_mm": 0.508}
    assert template["params"] == ["series_w_mm", "shunt_w_mm", "arm_len_mm"]
    assert template["nominal_params"]["arm_len_mm"] == 18.1
    assert template["teaching"]["physics"]["derivations"][0]["source"] == "Pozar, Microwave Engineering"
    assert template["verdict"] == "not_recorded"

    recipe = _assets(knowledge, "recipe")[0]["fields"]
    assert recipe["template_family"] == "wilkinson_power_divider"
    assert recipe["objectives"][0]["band"] == [2.3, 2.5] and recipe["setup"]["solver"] == "DrivenModal"


def test_files_it_does_not_recognise_fall_through_to_the_generic_record(knowledge) -> None:
    assert file_row(knowledge, "rfauto", "knowledge/other.yaml")["connector_id"] == "structured"
    assert file_row(knowledge, "rfauto", "docs/templates/other/meta.yaml")["connector_id"] == "structured"
    generic = _assets(knowledge, "record")
    assert {a["fields"]["file"] for a in generic} == {"other.yaml", "meta.yaml"}
    values = sorted(
        str(value) for a in generic for value in a["fields"]["data"].values()
    )
    assert values == sorted(["something else", "not an rfauto template", "[1, 2, 3]"])


def test_search_across_kinds(knowledge) -> None:
    hits, total = run_search(knowledge, SearchQuery(text="臂长初值估算"))
    assert hits[0]["kind"] == "rule" and hits[0]["coverage"] == 1.0  # others share a character or two
    hits, total = run_search(
        knowledge, SearchQuery(kinds=["verified_design"], where=[("fidelity_tier", "eq", "hfss")])
    )
    assert total == 1 and hits[0]["fields"]["design_id"] == "vd_2"
    hits, total = run_search(
        knowledge, SearchQuery(kinds=["sensitivity_ranking"], where=[("template", "eq", "wilkinson")])
    )
    assert total == 1 and hits[0]["fields"]["ranking"][1] == {"param": "shunt_w_mm", "score": 0.0}


def test_a_yaml_file_the_parser_rejects_degrades_that_file_and_nothing_else(
    tmp_path: Path, home: Path, data: Path
) -> None:
    # Tab indentation is invalid YAML. The parser's error is not a ValueError,
    # so catching only ValueError would let it escape and end the scan.
    _write(data / "knowledge/broken.yaml", "rules:\n\t- id: R001\n")
    _write(data / "knowledge/sensitivity_rankings.yaml", SENSITIVITY)
    _write(data / "knowledge/notes.md", "# notes\n\nfine\n")
    store, ingestor = make_ingestor(home)
    report = ingestor.scan(RootConfig(name="rfauto", path=data))

    assert (report.ok, report.degraded, report.failed) == (2, 1, 0)
    broken = file_row(store, "rfauto", "knowledge/broken.yaml")
    assert broken["status"] == "degraded" and "ScannerError" in broken["error"]
    assert broken["level"] == 0 and broken["n_assets"] == 1  # still findable
    assert len(_assets(store, "sensitivity_ranking")) == 2  # its neighbour was read
