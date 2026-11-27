"""The pipeline keeps the relations in step with the assets: what a scan writes, it links."""

from __future__ import annotations

import json
from pathlib import Path

from conftest import make_ingestor
from design_kb import pipeline as pipeline_module
from design_kb.config import IngestSettings, RootConfig
from design_kb.graph import REL_DERIVED_FROM, REL_USES_TEMPLATE, ppr_expand
from test_rfauto_knowledge import RULES, TEMPLATE
from test_rfauto_run import _dump, build_run, os_bump

TEMPLATE_FILE = "docs/templates/wilkinson/meta.yaml"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _ledger(run_id: str) -> str:
    return (
        "schema: sensitivity_rankings/v1\n"
        "templates:\n"
        "  wilkinson:\n"
        f"    source_run: {run_id}\n"
        "    ranking:\n"
        "    - {param: arm_len_mm, score: 1.0}\n"
    )


def _edges(store, rel: str | None = None) -> set[tuple[str, str, str]]:
    sql = "SELECT src_id, dst_id, rel FROM asset_edges" + (" WHERE rel = ?" if rel else "")
    return {(row[0], row[1], row[2]) for row in store.conn.execute(sql, (rel,) if rel else ())}


def _run_asset(store) -> dict:
    row = store.conn.execute(
        "SELECT asset_id, fields_json FROM assets WHERE kind = 'design_run'").fetchone()
    return {"asset_id": row[0], **json.loads(row[1])}


def test_a_scan_derives_the_relations_of_what_it_wrote(tmp_path: Path, home: Path, data: Path) -> None:
    build_run(data, "20261120_030000_aaaa0001", "hfss_full")
    _write(data / TEMPLATE_FILE, TEMPLATE)
    _write(data / "knowledge/rules.yaml", RULES)
    store, ingestor = make_ingestor(home)
    report = ingestor.scan(RootConfig(name="lake", path=data))

    assert report.ok > 0 and report.edges_written > 0
    run = _run_asset(store)
    kinds = dict(store.conn.execute(
        "SELECT asset_id, kind FROM assets WHERE kind IN ('template', 'eval_point', 's_param')"))
    assert any(dst in kinds and kinds[dst] == "template" for src, dst, _rel in _edges(store, REL_USES_TEMPLATE)
               if src == run["asset_id"])  # the run uses its template
    # Every trial of the run is derived from it: the walk can leave the run again.
    assert any(dst == run["asset_id"] for _src, dst, _rel in _edges(store, REL_DERIVED_FROM))
    assert all(src in kinds or src == run["asset_id"] or src.startswith("note:") for src, _d, _r in _edges(store))
    reached = ppr_expand(store, [run["asset_id"]], top_k=50)
    assert {item["hops"] for item in reached} >= {1}
    assert all(item["path"] for item in reached)

    # Nothing changed: nothing is written, relations included.
    again = ingestor.scan(RootConfig(name="lake", path=data))
    assert again.ok == 0 and again.edges_written == 0
    store.close()


def test_a_relation_from_another_file_survives_the_run_being_read_again(tmp_path: Path, home: Path, data: Path) -> None:
    build_run(data, "run_a", "fake_minimal")
    store, ingestor = make_ingestor(home)
    root = RootConfig(name="lake", path=data)
    first = ingestor.scan(root)
    run_id = _run_asset(store)["run_id"]
    # A ledger in another folder names the run: its relation points into the run's file.
    _write(data / "knowledge/sensitivity_rankings.yaml", _ledger(run_id))
    second = ingestor.scan(root)
    assert first.ok > 0 and second.ok > 0
    before = _run_asset(store)["asset_id"]
    assert any(src != before and dst == before for src, dst, _rel in _edges(store, REL_DERIVED_FROM))

    # The run's result changes: its assets are deleted and written again (under the same ids: they
    # are keyed by the entry file, which did not change). The ledger is not read at all.
    metrics = data / "run_a/results/metrics.json"
    payload = json.loads(metrics.read_text(encoding="utf-8"))
    payload["metrics"]["s11_db_max_in_band"] = -16.0
    _dump(metrics, payload)
    os_bump(metrics)
    third = ingestor.scan(root)
    assert third.ok == 1 and third.skipped >= 1  # only the run; the ledger's file was left alone
    after = _run_asset(store)
    assert after["asset_id"] == before and after["outcome"]["s11_db_max_in_band"] == -16.0
    ledger = store.conn.execute("SELECT asset_id FROM assets WHERE kind = 'sensitivity_ranking'").fetchone()[0]
    # Deleting the run's old assets took the ledger's relation with them: it was made again.
    assert (ledger, after["asset_id"], REL_DERIVED_FROM) in _edges(store)
    store.close()


def test_runs_indexed_before_their_template_are_linked_once_the_template_is_there(
    tmp_path: Path, home: Path, data: Path
) -> None:
    build_run(data, "20261120_030000_aaaa0001", "hfss_full")
    store, ingestor = make_ingestor(home)
    root = RootConfig(name="lake", path=data)
    ingestor.scan(root)
    run = _run_asset(store)["asset_id"]
    assert store.edge_stats()["by_rel"].get(REL_USES_TEMPLATE, 0) == 0  # nothing names the template yet

    _write(data / TEMPLATE_FILE, TEMPLATE)
    report = ingestor.scan(root)
    assert report.ok == 1  # only the template file was read
    templates = {row[0] for row in store.conn.execute("SELECT asset_id FROM assets WHERE kind = 'template'")}
    assert templates and any(
        src == run and dst in templates for src, dst, _rel in _edges(store, REL_USES_TEMPLATE)
    )  # the run, read in an earlier scan, now points at its template
    store.close()


def test_relations_that_cannot_be_derived_do_not_cost_the_scan(tmp_path: Path, home: Path, data: Path, monkeypatch) -> None:
    build_run(data, "20261120_030000_aaaa0001", "hfss_full")
    _write(data / TEMPLATE_FILE, TEMPLATE)

    def broken(*_args, **_kwargs):
        raise RuntimeError("graph is down")

    monkeypatch.setattr(pipeline_module, "index_assets", broken)
    monkeypatch.setattr(pipeline_module, "build_graph", broken)
    store, ingestor = make_ingestor(home, settings=IngestSettings(batch_size=1))
    report = ingestor.scan(RootConfig(name="lake", path=data))
    assert report.failed == 0 and report.ok > 0 and report.edges_written == 0
    assert store.conn.execute("SELECT COUNT(*) FROM assets WHERE kind = 'design_run'").fetchone()[0] == 1
    assert store.edge_stats()["edges"] == 0
    store.close()


def test_search_can_follow_the_relations_and_say_how_it_got_there(tmp_path: Path) -> None:
    from design_kb.graph import build
    from design_kb.search import SearchQuery, hybrid_search
    from design_kb.store import Store
    from test_graph import _seed

    store = Store.open(tmp_path / "lib.sqlite3")
    ids = _seed(store)
    build(store)

    def run(**options):
        return hybrid_search(store, SearchQuery(text="rule R009", **options), mode="word")[0]

    plain = run(limit=12)
    # The three rules, and the run: its text holds "r1", which is one of the three tokens asked for.
    assert {hit["asset_id"] for hit in plain} == {ids["rule_r2"], ids["rule_r3"], ids["rule_r9"], ids["run"]}
    assert all("graph" not in hit for hit in plain)  # off unless asked for

    # The run is among the hits; its trial and its curve are reached through it, each with the path.
    hits = run(limit=12, graph_expand=True)
    linked = [hit for hit in hits if hit.get("retrieval_mode") == "graph"]
    assert [hit["asset_id"] for hit in hits[: len(plain)]] == [hit["asset_id"] for hit in plain]  # first pass first
    assert {ids["trial"], ids["curve"]} <= {hit["asset_id"] for hit in linked} and len(linked) <= 4  # the last third
    walk = next(hit for hit in linked if hit["asset_id"] == ids["trial"])["graph"]
    # reached from the run by walking the trial's "derived_from" edge the other way
    assert walk["hops"] == 1 and walk["path"][0] == {"id": ids["trial"], "rel": f"~{REL_DERIVED_FROM}"}
    assert all(0 < hit["graph"]["score"] <= 1 for hit in linked)

    # A filter is honoured by what the relations lead to; a second page is left alone.
    filtered = run(limit=12, graph_expand=True, kinds=["rule", "design_run"])
    assert all(hit["kind"] in ("rule", "design_run") for hit in filtered)
    assert ids["trial"] not in {hit["asset_id"] for hit in filtered}
    assert all("graph" not in hit for hit in run(limit=3, offset=3, graph_expand=True))

    # A design note that takes part is reached through its evidence, and the evidence rides along.
    notes, _total = hybrid_search(
        store, SearchQuery(text="section one", limit=12, graph_expand=True), mode="word")
    found = [hit for hit in notes if hit["kind"] == "design_note"]
    assert found and found[0]["asset_id"] == f"note:{ids['note']}" and found[0]["graph"]["path"]
    assert found[0]["evidence"][0]["asset_id"] == ids["s1"] and found[0]["method"] == "person"
    only_sections, _total = hybrid_search(
        store, SearchQuery(text="section one", kinds=["section"], limit=12, graph_expand=True), mode="word")
    assert all(hit["kind"] == "section" for hit in only_sections)  # a kind filter keeps notes out
    store.close()
