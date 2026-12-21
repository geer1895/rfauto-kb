from __future__ import annotations

from pathlib import Path

import pytest

from design_kb.context import context_pack, neighborhood, parse_query
from design_kb.contracts import AssetDraft, FileRecord
from design_kb.store import Store

TEMPLATES = ["wilkinson_power_divider", "mline", "patch_antenna", "branchline_coupler"]


def test_a_question_is_read_for_the_family_the_frequency_the_substrate_and_the_solver() -> None:
    facets = parse_query("wilkinson @2.4GHz FR-4 hfss", TEMPLATES)
    assert facets.template == "wilkinson_power_divider" and facets.f0_ghz == 2.4
    assert (facets.substrate, facets.real_only, facets.fake_only) == ("fr4", True, False)
    assert facets.rest == "" and facets.summary() == "template wilkinson_power_divider, 2.4 GHz, substrate fr4, real solver only"

    chinese = parse_query("功分器 2.4G 用 RO4350B 做的，隔离电阻怎么选", TEMPLATES)
    assert (chinese.template, chinese.f0_ghz, chinese.substrate) == ("wilkinson_power_divider", 2.4, "ro4350b")
    assert chinese.rest == "用 做的，隔离电阻怎么选"  # what was not understood stays for the full-text search
    assert "功分器" in chinese.matched and "2.4G" in chinese.matched and "RO4350B" in chinese.matched

    assert parse_query("microstrip 900 MHz fake", TEMPLATES).template == "mline"
    assert parse_query("how is a patch fed", TEMPLATES).template == "patch_antenna"
    unknown = parse_query("something else", TEMPLATES)
    assert unknown.template is None and unknown.f0_ghz is None and unknown.rest == "something else"
    assert unknown.summary() == "no facet recognised"


def _file(store: Store, name: str, ext: str = "json") -> str:
    record = FileRecord(path=Path("/lake") / name, rel_path=name, name=name, ext=ext, size=10, mtime_ns=1,
                        content_sha256="0" * 64, root_id="lake", root_path=Path("/lake"))
    return store.upsert_file(record)


def _put(store: Store, file_id: str, *drafts: AssetDraft) -> None:
    store.replace_assets(file_id, list(drafts), content_sha256="c" + file_id[-4:], connector_id="test",
                         connector_version="1")


@pytest.fixture
def store(tmp_path: Path) -> Store:
    store = Store.open(tmp_path / "lib.sqlite3")
    store.upsert_root("lake", "lake", "/lake", False, {})
    _put(store, _file(store, "run_hfss.json"), AssetDraft(
        kind="design_run", title="wilkinson hfss", locator="run", text="wilkinson hfss",
        fields={"run_id": "r-hfss", "template_family": "wilkinson_power_divider", "band_ghz": [2.3, 2.5],
                "substrate": "rogers4350b_h0.508", "fidelity_tier": "hfss", "channel": "hfss", "cost": 0.0,
                "verdict": "not_recorded"}))
    _put(store, _file(store, "run_fake.json"), AssetDraft(
        kind="design_run", title="wilkinson stand-in", locator="run", text="wilkinson fake",
        fields={"run_id": "r-fake", "template_family": "wilkinson_power_divider", "band_ghz": [2.3, 2.5],
                "substrate": "fr4", "fidelity_tier": "fake", "channel": "fake", "cost": 1.2}))
    _put(store, _file(store, "run_mline.json"), AssetDraft(
        kind="design_run", title="mline hfss", locator="run", text="mline",
        fields={"run_id": "r-mline", "template_family": "mline", "band_ghz": [3.0, 4.0],
                "substrate": "fr4", "fidelity_tier": "hfss", "cost": 0.0}))
    _put(store, _file(store, "trial_2.json"), AssetDraft(
        kind="eval_point", title="wilkinson trial 2", locator="trial:2",
        text="wilkinson trial", fields={"run_id": "r-hfss", "template_family": "wilkinson_power_divider",
                                        "params": {"arm_len_mm": 18.5, "series_w_mm": 0.4}, "cost": 0.3,
                                        "trial_number": 2, "channel": "hfss", "fidelity_tier": "hfss",
                                        "band_ghz": [2.3, 2.5], "substrate": "rogers4350b_h0.508"}))
    _put(store, _file(store, "trial_fake.json"), AssetDraft(
        kind="eval_point", title="wilkinson fake trial", locator="trial:1",
        text="fake trial", fields={"run_id": "r-fake", "template_family": "wilkinson_power_divider",
                                   "params": {"arm_len_mm": 20.0, "series_w_mm": 0.3}, "cost": 0.05,
                                   "trial_number": 1, "channel": "fake", "fidelity_tier": "fake"}))
    _put(store, _file(store, "handbook.md", "md"), AssetDraft(
        kind="section", title="handbook > The isolation resistor", locator="p3", parent="root",
        text="The 100 ohm chip resistor is placed within 0.5 mm of the package to keep the isolation above 20 dB.",
        fields={"page": 3, "heading_path": ["The isolation resistor"]}))
    store.commit()
    return store


def test_a_context_pack_gathers_runs_points_and_passages_with_their_origins(store: Store) -> None:
    pack = context_pack(store, "wilkinson @2.4GHz RO4350B hfss isolation resistor", budget_chars=4000)

    assert pack["facets"]["template"] == "wilkinson_power_divider" and pack["facets"]["real_only"] is True
    kinds = [item["kind"] for item in pack["items"]]
    assert kinds[:3] == ["design_run", "point", "section"]  # the run, its best point, then the passage
    run = pack["items"][0]
    assert run["source"] == {"asset_id": run["source"]["asset_id"], "locator": "run", "root": "lake",
                             "path": "run_hfss.json"}
    assert run["fields"]["fidelity_tier"] == "hfss" and "rogers4350b_h0.508" in run["text"]
    assert run["source"]["path"] == "run_hfss.json"  # the stand-in run was left out: real solver only
    point = pack["items"][1]
    assert point["fields"]["params"] == {"arm_len_mm": 18.5, "series_w_mm": 0.4} and point["source"]["path"] == "trial_2.json"
    passage = pack["items"][2]
    assert passage["fields"]["page"] == 3 and passage["source"]["path"] == "handbook.md"
    assert passage["source"]["locator"] == "p3" and "isolation above 20 dB" in passage["text"]
    assert sum(len(item["text"]) for item in pack["items"]) <= 4000
    assert any("real solver only" in note for note in pack["notes"])
    assert all(item["truncated"] is False for item in pack["items"])


def test_a_pack_stays_inside_its_budget_and_says_what_it_left_out(store: Store) -> None:
    pack = context_pack(store, "wilkinson", budget_chars=120)
    assert 0 < len(pack["items"]) < pack["candidates"]  # ran out of room before it ran out of material
    assert sum(len(item["text"]) for item in pack["items"]) <= 120
    assert pack["omitted"] == pack["candidates"] - len(pack["items"])
    assert pack["items"][0]["truncated"] is False
    assert any(item["truncated"] is True for item in pack["items"])  # clipped item truthfully reports truncated


def test_the_pack_warns_when_the_best_points_sit_against_a_bound(store: Store) -> None:
    store.replace_assets(_file(store, "trial_edge.json"), [AssetDraft(
        kind="eval_point", title="on the edge", locator="trial:1",
        text="edge", fields={"run_id": "r-hfss", "template_family": "wilkinson_power_divider",
                             "params": {"arm_len_mm": 18.0, "series_w_mm": 0.3}, "cost": 0.1, "trial_number": 1,
                             "channel": "hfss", "fidelity_tier": "hfss", "band_ghz": [2.3, 2.5]})],
        content_sha256="edge", connector_id="test", connector_version="1")
    store.conn.execute(
        "UPDATE assets SET fields_json = json_set(fields_json, '$.bounds', json('{\"arm_len_mm\": {\"low\": 18.0, \"high\": 23.0}}')) "
        "WHERE json_extract(fields_json, '$.run_id') = 'r-hfss' AND kind = 'design_run'")
    store.conn.execute(
        "UPDATE assets SET fields_json = json_set(fields_json, '$.params', "
        "json('{\"arm_len_mm\": 18.05, \"series_w_mm\": 0.4}')) WHERE kind = 'eval_point' "
        "AND json_extract(fields_json, '$.run_id') = 'r-hfss' AND json_extract(fields_json, '$.trial_number') = 2")
    store.conn.commit()
    pack = context_pack(store, "wilkinson", budget_chars=4000)
    assert any("arm_len_mm all lie against a bound of the recorded range (18 to 23)" in note
               for note in pack["notes"])


def test_without_a_family_the_pack_says_so_and_searches_the_words(store: Store) -> None:
    pack = context_pack(store, "how wide is a 50 ohm line", budget_chars=2000)
    assert pack["facets"]["template"] is None
    assert all(item["kind"] not in ("design_run", "point") for item in pack["items"])


def test_the_links_of_an_asset_come_from_what_the_library_states(store: Store) -> None:
    run = store.conn.execute(
        "SELECT asset_id FROM assets WHERE kind = 'design_run' AND json_extract(fields_json, '$.run_id') = 'r-hfss'"
    ).fetchone()[0]
    point = store.conn.execute(
        "SELECT asset_id FROM assets WHERE kind = 'eval_point' AND json_extract(fields_json, '$.run_id') = 'r-hfss'"
    ).fetchone()[0]

    graph = neighborhood(store, run)
    assert graph["center"]["id"] == run and graph["center"]["kind"] == "design_run"
    assert {(edge["to"], edge["relation"]) for edge in graph["edges"]} >= {
        (point, "has_point"), ("template:wilkinson_power_divider", "of_family"),
    }
    assert "same_family" not in graph["relations"]  # one hop: only what the run itself states
    wider = neighborhood(store, run, hops=2)
    assert set(wider["relations"]) >= {"has_point", "of_family", "same_family"}
    assert len([edge for edge in wider["edges"] if edge["relation"] == "same_family"]) == 1  # the stand-in run

    back = neighborhood(store, point)
    assert [(edge["from"], edge["to"], edge["relation"]) for edge in back["edges"]
            if edge["relation"] == "point_of"] == [(run, point, "point_of")]

    with pytest.raises(ValueError, match="no such asset"):
        neighborhood(store, "missing")
