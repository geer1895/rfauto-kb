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
