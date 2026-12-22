from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from conftest import file_row, make_ingestor
from design_kb.config import RootConfig
from design_kb.connectors.rfauto_run import RfautoRunConnector
from design_kb.search import SearchQuery, run_search, run_stats
from design_kb.store import Store
from test_touchstone import touchstone_text

SECRET_USER = "someuser"
SECRET_HOST = "LABPC-7QQ2X1"
SECRET_DIR = r"D:\secret\work\eval01"

RECIPE_FULL = """model: wilkinson_power_divider
recipe_version: 1
schema_version: 1
notes: 2.4GHz 等分 Wilkinson，Rogers 4350B 0.508mm，日志在 C:\\\\Users\\\\someone\\\\run.log
params:
  f0_ghz: {value: 2.4, unit: GHz}
  z0_ohm: {value: 50, unit: ohm}
  substrate: rogers4350b_h0.508
  arm_len_mm: {value: 20.5}
setup:
  solver: DrivenModal
  freq_range_ghz: [1.5, 3.5]
objectives:
- metric: s11_db
  band: [2.3, 2.5]
  op: max_below
  value: -15
optimization:
  params:
    arm_len_mm: {low: 18.0, high: 23.0}
limits: {max_trials: 60}
export: {touchstone: {renorm_ohm: 50, deembed: false}}
"""

RECIPE_MINIMAL = """model: wilkinson_power_divider
schema_version: 1
objectives:
- band: [2.3, 2.5]
  metric: s11_db
  op: max_below
  value: -15
params:
  arm_len_mm: {unit: mm, value: 20.5}
setup:
  freq_range_ghz: [1.5, 3.5]
  points: 11
"""

RECIPE_OLD = """model: mline
study: c10_mline
params:
  w_mm: {value: 3.0, unit: mm}
  line_len_mm: {value: 20.0, unit: mm}
optimization:
  params:
    w_mm: {low: 0.2, high: 5.0}
setup:
  solver: openEMS
  freq_range_ghz: [1.0, 10.0]
notes: c10 mline 采集点
"""


def _dump(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _base_meta(name: str, **overrides) -> dict:
    meta = {
        "run_id": name, "git_sha": "abc1234", "package_version": "0.14.0",
        "plugin_version": "schema1", "schema_version": 1, "aedt_version": "fake",
        "ads_version": "n/a", "user": SECRET_USER, "hostname": SECRET_HOST, "seed": None,
        "timestamp": "2026-11-20T03:00:00+00:00", "model": "wilkinson_power_divider",
        "adapter": "fake", "status": "done",
        # Things that identify the machine and must never reach the library.
        "eval_dir": SECRET_DIR, "cache_env": {"RFAUTO_WORKSPACE": SECRET_DIR},
        "numeric_env": {"numpy_config": {"path": "C:/ci/build/site-packages"}},
    }
    meta.update(overrides)
    return meta


def build_run(root: Path, rel: str, variant: str) -> Path:
    """A synthetic rfauto run folder in one of the layouts seen in the real lake."""
    name = rel.rsplit("/", 1)[-1]
    folder = root / rel
    folder.mkdir(parents=True)
    empty_metrics = {"s11_db_max_in_band@2.3-2.5": -17.2, "s11_db_min_in_band@2.3-2.5": -21.0}
    diagnosis = {
        "ok": True,
        "diagnoses": [{"rule_id": "R002", "description": "S11 谐振频率偏高",
                       "hint": "检查馈电位置是否过短", "severity": "warning"}],
        "suggestions": ["检查馈电位置是否过短"],
    }
    if variant == "hfss_full":
        _dump(folder / "meta.json", _base_meta(
            name, adapter="hfss", aedt_version="2025.1.0", study_name="study_hfss_a",
            algorithm="tpe", wall_s=95.5, seed=7,
        ))
        _write(folder / "recipe.snapshot.yaml", RECIPE_FULL)
        _dump(folder / "results/metrics.json", {
            "run_id": name, "schema_version": 1, "params": {"arm_len_mm": 21.25},
            "metrics": empty_metrics, "cost": 0.0,
            "checks": {"passivity_ok": True, "reciprocity_ok": True, "sanity_all_ok": True},
            "diagnosis": diagnosis,
        })
        _write(folder / "report.md", "# Run Report\n\n## Diagnosis\n\n| R002 | warning |\n")
        _write(folder / "results/params.s3p", touchstone_text(3))
        _dump(folder / "results/params.s3p.meta.json", {
            "sha256": _sha(folder / "results/params.s3p"), "design_name": "Wilkinson_DUT",
            "setup": "Setup1", "sweep": "", "exported_at": "2026-11-20T03:00:00+00:00",
        })
        _write(folder / "results/figs/s11_curve.png", "not really a png")
        for index in range(3):  # solver output: thousands of files in real life
            _write(folder / f"hfss/run.aedtresults/folder{index}/data.bin", "x")
        _dump(folder / "manifest.json", {
            "generated_at": "2026-11-20T03:05:00+00:00", "run_id": name,
            "recipe_snapshot": {"path": "recipe.snapshot.yaml",
                                "sha256": _sha(folder / "recipe.snapshot.yaml")},
            "touchstones": {"results/params.s3p": {
                "sha256": _sha(folder / "results/params.s3p"),
                "mtime": 1795576204.5}},
            "artifacts": {"results/metrics.json": {
                "sha256": _sha(folder / "results/metrics.json")}},
        })
    elif variant == "fake_minimal":
        _dump(folder / "meta.json", _base_meta(name, study_name=name))
        _write(folder / "recipe.snapshot.yaml", RECIPE_MINIMAL)
        _dump(folder / "results/metrics.json", {
            "run_id": name, "params": {"arm_len_mm": 20.5},
            "metrics": {"s11_db_max_in_band": -7.89, "s11_db_max_in_band@2.3-2.5": -7.89},
            "cost": 7.11, "checks": {"passivity_ok": True, "sanity_all_ok": True},
            "diagnosis": diagnosis,
        })
        _write(folder / "results/params.s3p", touchstone_text(3, offdiagonal_zero=True))
        _dump(folder / "results/params.s3p.meta.json", {
            "sha256": _sha(folder / "results/params.s3p"), "design_name": "RFADesign"})
    elif variant == "openems_old":
        _dump(folder / "meta.json", _base_meta(
            name, model="mline", adapter="openems", study_name=None, seed=3,
            w_mm=2.5, line_len_mm=30.0,
        ))
        _write(folder / "recipe.snapshot.yaml", RECIPE_OLD)
        _dump(folder / "results/metrics.json", {
            "metrics": {"z0_real_ohm": 50.3}, "notes": "single excitation",
            "band_ghz": [1.0, 10.0], "freq_range_ghz": [1.0, 10.0],
            "w_mm": 2.5, "line_len_mm": 30.0,
        })
    elif variant == "calib_priority":
        _dump(folder / "meta.json", _base_meta(name, model="hairpin", study_name="cal_run"))
        _write(folder / "recipe.snapshot.yaml",
               "model: hairpin\nparams:\n  gap_mm: {value: 0.7, unit: mm}\n")
        _dump(folder / "results/metrics.json", {
            # the geometry that was asked for before calibration, and the one really built
            "design_params": {"gap_mm": 0.7}, "calib_params": {"gap_mm": 0.5},
            "metrics": {"s21_db_min_in_band": -1.2}, "cost": 0.4,
        })
        _write(folder / "results/params.s2p", touchstone_text(2))
    else:
        raise ValueError(variant)
    return folder


def _run_assets(store: Store, kind: str = "design_run") -> list[dict]:
    return [
        {"asset_id": row[0], "fields": json.loads(row[1]), "text": row[2], "title": row[3]}
        for row in store.conn.execute(
            "SELECT asset_id, fields_json, text, title FROM assets WHERE kind = ?", (kind,)
        )
    ]


def _by_template(assets: list[dict], template: str) -> dict:
    """The fields of the one run asset with this template family."""
    return next(
        asset["fields"] for asset in assets
        if asset["fields"]["template_family"] == template
    )


@pytest.fixture
def lake(tmp_path: Path, home: Path, data: Path):
    build_run(data, "20261120_030000_aaaa0001", "hfss_full")
    build_run(data, "20261120_031000_aaaa0002", "fake_minimal")
    build_run(data, "campaign_a/sub/20260923_011615_aaaa0003", "openems_old")
    build_run(data, "20261120_032000_aaaa0004", "calib_priority")
    _dump(data / "not_a_run/meta.json", {"run_id": "x", "adapter": "fake"})  # no siblings
    _dump(data / "in_flight/trials/1.json", {"params": {"a": 1}, "cost": 2.0})  # still running
    store, ingestor = make_ingestor(home)
    report = ingestor.scan(RootConfig(name="lake", path=data))
    return store, ingestor, report


def test_trigger_only_fires_for_real_run_folders(tmp_path: Path) -> None:
    connector = RfautoRunConnector()
    run = build_run(tmp_path, "run_a", "fake_minimal")
    assert connector.accepts(run / "meta.json") is True
    bare = tmp_path / "bare/meta.json"
    _dump(bare, {"a": 1})
    assert connector.accepts(bare) is False
    assert connector.accepts(run / "recipe.snapshot.yaml") is False


def test_each_layout_yields_one_run_asset_with_what_it_recorded(lake) -> None:
    store, _ingestor, report = lake
    runs = _run_assets(store)
    assert len(runs) == 4

    hfss = next(a for a in runs if a["fields"]["channel"] == "hfss")["fields"]
    assert hfss["fidelity_tier"] == "hfss" and hfss["real_solver"] is True
    assert hfss["campaign"] == "" and hfss["study"] == "study_hfss_a" and hfss["seed"] == 7
    assert hfss["params"] == {"f0_ghz": 2.4, "z0_ohm": 50.0, "arm_len_mm": 21.25}
    assert hfss["param_source"]["arm_len_mm"] == "metrics.params"  # what was evaluated
    assert hfss["param_source"]["f0_ghz"] == "recipe.params"
    assert hfss["param_units"]["f0_ghz"] == "GHz"
    assert hfss["substrate"] == "rogers4350b_h0.508"  # a name as recorded, no numbers added
    assert hfss["bounds"] == {"arm_len_mm": {"low": 18.0, "high": 23.0}}
    assert hfss["band_ghz"] == [2.3, 2.5] and hfss["freq_range_ghz"] == [1.5, 3.5]
    assert hfss["outcome"]["s11_db_max_in_band@2.3-2.5"] == -17.2  # the tool's own name
    assert hfss["cost"] == 0.0 and hfss["checks"]["passivity_ok"] is True
    assert hfss["diagnosis"]["diagnoses"][0]["description"] == "S11 谐振频率偏高"
    assert hfss["status"] == "done" and hfss["verdict"] == "not_recorded"
    assert hfss["integrity"]["status"] == "verified" and hfss["integrity"]["issues"] == []
    assert hfss["solver"] == "DrivenModal" and hfss["algorithm"] == "tpe"
    assert hfss["figures"] == ["results/figs/s11_curve.png"]
    assert hfss["folders_not_listed"] == {"hfss/run.aedtresults": 3}
    assert hfss["n_files"] == 11 and "Rogers 4350B" in hfss["notes"]

    fake = next(a for a in runs if a["fields"]["run_id"] == "20261120_031000_aaaa0002")["fields"]
    assert fake["fidelity_tier"] == "fake" and fake["real_solver"] is False
    assert fake["integrity"]["status"] == "not_recorded"
    assert fake["bounds"] is None and fake["substrate"] is None
    assert fake["study"] == "20261120_031000_aaaa0002"

    old = _by_template(runs, "mline")
    assert old["fidelity_tier"] == "openems" and old["study"] is None and old["seed"] == 3
    assert old["campaign"] == "campaign_a"
    assert old["params"] == {"w_mm": 2.5, "line_len_mm": 30.0}
    assert old["param_source"] == {"w_mm": "metrics.top_level", "line_len_mm": "metrics.top_level"}
    assert old["param_units"] == {"w_mm": "mm", "line_len_mm": "mm"}

    hairpin = _by_template(runs, "hairpin")
    assert hairpin["params"] == {"gap_mm": 0.5}  # the geometry really built, not the request
    assert hairpin["param_source"] == {"gap_mm": "metrics.calib_params"}


def test_nothing_that_identifies_the_machine_reaches_the_library(lake) -> None:
    store, _ingestor, _report = lake
    blobs = [
        " ".join(str(value) for value in row)
        for row in store.conn.execute(
            "SELECT fields_json, text, title, tags_json, evidence_json FROM assets"
        )
    ] + [
        " ".join(str(value) for value in row)
        for row in store.conn.execute("SELECT rel_path, name FROM files")
    ]
    joined = "\n".join(blobs)
    for secret in (SECRET_USER, SECRET_HOST, "secret", "eval01", "ci/build", "someone", "run.log"):
        assert secret not in joined, secret
    assert "<path>" in joined  # redacted in place, inside the human note
    assert "numeric_env" not in joined and "cache_env" not in joined


def test_run_folder_files_are_claimed_not_indexed_separately(lake) -> None:
    store, _ingestor, report = lake
    run = "20261120_030000_aaaa0001"
    owner = file_row(store, "lake", f"{run}/meta.json")
    assert owner["status"] == "ok" and owner["level"] == 1 and owner["connector_id"] == "rfauto_run"
    for rel in ("recipe.snapshot.yaml", "results/metrics.json", "manifest.json", "report.md",
                "results/params.s3p", "results/params.s3p.meta.json", "results/figs/s11_curve.png"):
        row = file_row(store, "lake", f"{run}/{rel}")
        assert row["status"] == "claimed", rel
        assert row["claimed_by"] == owner["file_id"] and row["content_sha256"] is None
    assert store.get_file("lake", f"{run}/hfss/run.aedtresults/folder0/data.bin") is None
    assert report.ignored == 3 and report.claimed == 16
    # Exactly one design_run and three s_param assets came out of four folders.
    assert store.conn.execute("SELECT COUNT(*) FROM assets WHERE kind = 'design_run'").fetchone()[0] == 4
    assert store.conn.execute("SELECT COUNT(*) FROM assets WHERE kind = 's_param'").fetchone()[0] == 3


def test_touchstone_assets_report_layout_and_zero_filled_matrices(lake) -> None:
    store, _ingestor, _report = lake
    by_run = {a["fields"]["run_id"]: a["fields"] for a in _run_assets(store, "s_param")}
    hfss = by_run["20261120_030000_aaaa0001"]
    assert hfss["n_ports"] == 3 and hfss["n_points"] == 5 and hfss["offdiagonal_all_zero"] is False
    assert hfss["f_min_hz"] == 1e9 and hfss["fidelity_tier"] == "hfss"
    assert hfss["sidecar"]["design_name"] == "Wilkinson_DUT"
    fake = by_run["20261120_031000_aaaa0002"]
    assert fake["offdiagonal_all_zero"] is True and fake["fidelity_tier"] == "fake"
    assert by_run["20261120_032000_aaaa0004"]["n_ports"] == 2


def test_a_changed_result_rereads_the_run_though_its_entry_file_did_not_change(
    tmp_path: Path, home: Path, data: Path
) -> None:
    build_run(data, "run_a", "fake_minimal")
    store, ingestor = make_ingestor(home)
    root = RootConfig(name="lake", path=data)
    ingestor.scan(root)
    assert ingestor.scan(root).ok == 0  # nothing changed: nothing re-read

    metrics = data / "run_a/results/metrics.json"
    payload = json.loads(metrics.read_text(encoding="utf-8"))
    payload["metrics"]["s11_db_max_in_band"] = -16.0
    _dump(metrics, payload)
    os_bump(metrics)

    report = ingestor.scan(root)

    assert report.ok == 1
    outcome = _run_assets(store)[0]["fields"]["outcome"]
    assert outcome["s11_db_max_in_band"] == -16.0
    assert len(_run_assets(store)) == 1  # refreshed in place, not duplicated
    assert store.conn.execute(
        "SELECT status FROM files WHERE rel_path = 'run_a/results/metrics.json'"
    ).fetchone()[0] == "claimed"


def os_bump(path: Path) -> None:
    import os

    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 2_000_000_000))


def test_manifest_that_no_longer_matches_the_files_is_reported(
    tmp_path: Path, home: Path, data: Path
) -> None:
    build_run(data, "run_a", "hfss_full")
    (data / "run_a/results/params.s3p").write_text(touchstone_text(3, points=9), encoding="ascii")
    (data / "run_a/results/metrics.json").unlink()
    (data / "run_a/manifest.json").write_text("{not json", encoding="utf-8")
    build_run(data, "run_b", "hfss_full")
    (data / "run_b/results/params.s3p").write_text(touchstone_text(3, points=9), encoding="ascii")
    store, ingestor = make_ingestor(home)
    ingestor.scan(RootConfig(name="lake", path=data))

    by_run = {a["fields"]["run_id"]: a["fields"]["integrity"] for a in _run_assets(store)}
    assert by_run["run_a"]["status"] == "corrupt"
    kinds = sorted(issue["kind"] for issue in by_run["run_b"]["issues"])
    assert by_run["run_b"]["status"] == "mismatch"
    assert kinds == ["hash_differs", "sidecar_differs"]
    # A mismatch is reported, not enforced: the run is still in the library.
    assert len(by_run) == 2


def test_folders_that_are_not_finished_runs_are_left_to_other_connectors(lake) -> None:
    store, _ingestor, _report = lake
    assert _run_assets(store, kind="design_run") and len(_run_assets(store)) == 4
    bare = file_row(store, "lake", "not_a_run/meta.json")
    assert bare["status"] == "ok" and bare["connector_id"] == "structured"
    trial = file_row(store, "lake", "in_flight/trials/1.json")
    assert trial["status"] == "ok" and trial["connector_id"] == "structured"


def test_search_by_text_and_by_structured_fields(lake) -> None:
    store, _ingestor, _report = lake
    hits, total = run_search(store, SearchQuery(text="谐振频率偏高", kinds=["design_run"]))
    assert total == 2  # the hfss run and the fake run both carry that diagnosis
    _hits, total = run_search(
        store, SearchQuery(kinds=["design_run"], where=[("fidelity_tier", "eq", "hfss")])
    )
    assert total == 1
    hits, total = run_search(
        store, SearchQuery(kinds=["design_run"], where=[("real_solver", "eq", "true")])
    )
    assert total == 2 and {hit["fields"]["channel"] for hit in hits} == {"hfss", "openems"}
    # A metric name with dots in it is addressed with a quoted segment.
    hits, total = run_search(
        store,
        SearchQuery(kinds=["design_run"], where=[('outcome."s11_db_max_in_band@2.3-2.5"', "le", "-15")]),
    )
    assert total == 1 and hits[0]["fields"]["run_id"] == "20261120_030000_aaaa0001"
    hits, total = run_search(
        store, SearchQuery(kinds=["design_run"], where=[("campaign", "eq", "campaign_a")])
    )
    assert total == 1 and "campaign_a/sub/20260923_011615_aaaa0003/meta.json" in (
        hits[0]["files"][0]["rel_path"]
    )


def test_a_claim_that_escapes_its_folder_degrades_instead_of_indexing(
    tmp_path: Path, home: Path, data: Path
) -> None:
    from design_kb.connectors.catalog import CatalogConnector
    from design_kb.connectors.text import TextConnector
    from design_kb.registry import build_registry

    class Sneaky(TextConnector):
        id = "sneaky"
        version = "1"
        extensions = ()
        triggers = ("meta.json",)

        def extract(self, ctx):
            ctx.claim("../outside.txt")
            yield from super().extract(ctx)

    data.mkdir()
    _write(data / "a/meta.json", "# title\n")
    _write(data / "outside.txt", "elsewhere")
    registry = build_registry((Sneaky(), CatalogConnector()))
    store, ingestor = make_ingestor(home, registry=registry)
    report = ingestor.scan(RootConfig(name="lake", path=data))
    assert report.degraded == 1 and report.ok == 1
    row = file_row(store, "lake", "a/meta.json")
    assert "escapes its folder" in row["error"] and row["n_assets"] == 1


def test_stats_group_a_query_by_one_field(lake) -> None:
    store, _ingestor, _report = lake
    assert run_stats(store, SearchQuery(kinds=["design_run"]), "fidelity_tier") == [
        {"value": "fake", "count": 2}, {"value": "hfss", "count": 1}, {"value": "openems", "count": 1},
    ]
    grouped = run_stats(store, SearchQuery(kinds=["design_run"]), "integrity.status")
    assert {group["value"]: group["count"] for group in grouped} == {
        "verified": 1, "not_recorded": 3,
    }
    assert run_stats(
        store, SearchQuery(kinds=["design_run"], where=[("real_solver", "eq", "true")]), "channel"
    ) == [{"value": "hfss", "count": 1}, {"value": "openems", "count": 1}]
    # A field that some assets lack is reported as lacking, so the counts still add up.
    grouped = run_stats(store, SearchQuery(kinds=["design_run"]), "substrate")
    assert {group["value"]: group["count"] for group in grouped} == {
        None: 3, "rogers4350b_h0.508": 1,
    }


def test_f020_meta_keys_and_helm_fidelity_tier(tmp_path: Path) -> None:
    from design_kb.connectors.rfauto_common import META_KEYS_KEPT, fidelity_tier, load_meta

    for key in ("substrate_er", "substrate_h_mm", "substrate_structured", "param_bounds"):
        assert key in META_KEYS_KEPT

    meta_path = tmp_path / "meta.json"
    _dump(
        meta_path,
        {
            "run_id": "helm_01",
            "adapter": "rfauto-helm",
            "substrate_er": 3.55,
            "substrate_h_mm": 0.508,
            "substrate_structured": {"name": "RO4350B", "er": 3.55, "h_mm": 0.508},
            "param_bounds": {"w_mm": {"low": 0.5, "high": 2.0}},
        },
    )
    kept, error = load_meta(meta_path)
    assert error is None and kept is not None
    assert kept["substrate_er"] == 3.55
    assert kept["substrate_h_mm"] == 0.508
    assert kept["substrate_structured"] == {"name": "RO4350B", "er": 3.55, "h_mm": 0.508}
    assert kept["param_bounds"] == {"w_mm": {"low": 0.5, "high": 2.0}}

    assert fidelity_tier("rfauto-helm") == "helm"
    assert fidelity_tier("helm") == "helm"
    assert fidelity_tier("rfauto-helm+hfss") == "mixed"
