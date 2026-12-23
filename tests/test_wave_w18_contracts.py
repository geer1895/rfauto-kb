"""Wave W18 (Q4 Milestone) contract tests for rfauto-kb 3.0.0rc1 (Contract C-260KB-1).

Covers:
1. Causal SCM W17 blank-SVG root-cause fix: ``tier_of`` returns non-null ints
   for ``w_arm_mm`` / ``er_eff`` / ``s11_db`` and ``tier_name_of`` returns
   non-empty strings; ``demo_scm_counterfactual`` and live
   ``/api/causal/scm-counterfactual`` emit non-null ``tier`` and ``tier_name``.
2. Pure-stdlib ``physics_factory_index.py``: ingests ``rfauto.physics_factory.v1``
   manifest + optional ``zarr.json`` + ``records_index.jsonl`` without schema bump
   (``SCHEMA_VERSION = 15``), federated query fuses physics fingerprints +
   literature while hard-excluding ``roots.nda = 1``.
3. ``benchmarks/w18_federated_scale_bench.py``: real measured tiers + honestly
   labeled ``projected_1m`` extrapolation.
4. Version ``3.0.0rc1``, ``SCHEMA_VERSION = 15``, core deps strictly 2, MCP 3-way
   parity (``56 == 56 == 56``), and clean-subprocess zero-optional-dep isolation.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tomllib
from pathlib import Path

from design_kb import __version__, mcp_content, orchestrator
from design_kb.causal_scm import StructuralCausalModel
from design_kb.mcp_server import build_server
from design_kb.physics_factory_index import (
    FACTORY_JSONL_NAME,
    FACTORY_MANIFEST_NAME,
    FACTORY_ZARR_META_NAME,
    index_physics_factory_dataset,
    query_federated_physics_and_literature,
)
from design_kb.store import SCHEMA_VERSION, Store, utcnow
from design_kb.web.demo_fallback import demo_scm_counterfactual

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_w18_version_schema_deps_and_mcp_parity() -> None:
    assert __version__ == "3.0.0rc1"
    assert SCHEMA_VERSION == 15
    parsed = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert parsed["project"]["version"] == "3.0.0rc1"
    deps = parsed["project"]["dependencies"]
    assert len(deps) == 2
    dep_names = {d.split(">=")[0].split("<")[0].strip().lower() for d in deps}
    assert dep_names == {"typer", "pyyaml"}

    srv = build_server()
    t_srv = {t.name for t in srv._tool_manager.list_tools()}
    t_meta = set(mcp_content.TOOL_META.keys())
    t_orch = set(orchestrator._EXPLICIT_TOOL_CATEGORIES.keys())
    assert len(t_srv) == len(t_meta) == len(t_orch) == 56
    assert t_srv == t_meta == t_orch


def test_w18_causal_scm_non_null_tiers_and_tier_names() -> None:
    scm = StructuralCausalModel()
    assert scm.tier_of("w_arm_mm") == 0
    assert scm.tier_of("er_eff") == 0
    assert scm.tier_of("s11_db") == 1
    assert scm.tier_of("margin_db") == 2
    assert scm.tier_name_of("w_arm_mm") == "geometry"
    assert scm.tier_name_of("er_eff") == "stackup"
    assert scm.tier_name_of("s11_db") == "em_response"
    assert scm.tier_name_of("margin_db") == "spec_margin"

    demo = demo_scm_counterfactual()
    assert len(demo["nodes"]) == 6
    for node in demo["nodes"]:
        assert node["tier"] is not None
        assert isinstance(node["tier"], int)
        assert isinstance(node["tier_name"], str) and node["tier_name"]


def test_w18_physics_factory_index_federated_query_and_nda_exclusion(tmp_path: Path) -> None:
    pub_ds = tmp_path / "pub_factory"
    pub_ds.mkdir()
    (pub_ds / FACTORY_MANIFEST_NAME).write_text(
        json.dumps({
            "schema_version": "rfauto.physics_factory.v1",
            "storage_format": "zarr",
            "records_count": 2,
            "sha256_tree": "abc123",
        }),
        encoding="utf-8",
    )
    (pub_ds / FACTORY_ZARR_META_NAME).write_text(
        json.dumps({"zarr_format": 3, "node_type": "group"}),
        encoding="utf-8",
    )
    (pub_ds / FACTORY_JSONL_NAME).write_text(
        "\n".join([
            json.dumps({
                "record_id": "wpd_001",
                "template": "wilkinson_power_divider",
                "title": "Wilkinson 2.4GHz Fingerprint",
                "summary": "Matched passive divider S-parameter fingerprint",
                "f_min_ghz": 2.0,
                "f_max_ghz": 3.0,
                "margin_db": 4.5,
            }),
            json.dumps({
                "record_id": "wr90_002",
                "template": "wr90_waveguide",
                "title": "WR90 10GHz Fingerprint",
                "summary": "Rectangular waveguide iris sweep fingerprint",
                "f_min_ghz": 8.2,
                "f_max_ghz": 12.4,
                "margin_db": 6.1,
            }),
        ])
        + "\n",
        encoding="utf-8",
    )

    nda_ds = tmp_path / "nda_factory"
    nda_ds.mkdir()
    (nda_ds / FACTORY_MANIFEST_NAME).write_text(
        json.dumps({"schema_version": "rfauto.physics_factory.v1", "storage_format": "jsonl"}),
        encoding="utf-8",
    )
    (nda_ds / FACTORY_JSONL_NAME).write_text(
        json.dumps({
            "record_id": "secret_999",
            "template": "wilkinson_power_divider",
            "title": "CONFIDENTIAL_NDA_FINGERPRINT",
            "summary": "Secret client divider",
            "f_min_ghz": 2.0,
            "f_max_ghz": 3.0,
        })
        + "\n",
        encoding="utf-8",
    )

    store = Store.open(tmp_path / "lib.sqlite3")
    try:
        r_pub = index_physics_factory_dataset(store, pub_ds, root_name="pub_pf", nda=False)
        assert r_pub["ok"] is True and r_pub["n_indexed"] == 2
        assert r_pub["dataset_manifest_found"] is True and r_pub["zarr_meta_found"] is True
        assert r_pub["derived"] is True and r_pub["is_health_verdict"] is False

        r_nda = index_physics_factory_dataset(store, nda_ds, root_name="nda_pf", nda=True)
        assert r_nda["ok"] is True and r_nda["n_indexed"] == 1 and r_nda["nda"] is True

        # Seed a public literature paper to verify federated fusion.
        now = utcnow()
        store.conn.execute(
            "INSERT INTO roots (id, name, path, nda, options_json, added_at) VALUES ('r_lit','lit','lit',0,'{}',?)",
            (now,),
        )
        store.conn.execute(
            "INSERT INTO files (file_id, root_id, rel_path, name, ext, size, mtime_ns, status, n_assets, scanned_at) VALUES ('f_lit','r_lit','p.md','p.md','.md',10,0,'ok',1,?)",
            (now,),
        )
        store.conn.execute(
            "INSERT INTO assets (asset_id, kind, title, text, fields_json, tags_json, locator, level, method, evidence_json, created_at) VALUES ('a_lit_1','paper','Wilkinson Hybrid Theory','Classic divider derivation',?,?, '', 1, 'syn', '{}', ?)",
            (json.dumps({"template": "wilkinson_power_divider"}), json.dumps(["wilkinson_power_divider"]), now),
        )
        store.conn.execute("INSERT INTO file_assets (file_id, asset_id, ordinal) VALUES ('f_lit','a_lit_1',0)")
        store.conn.commit()

        res = query_federated_physics_and_literature(
            store,
            query_text="wilkinson",
            freq_ghz=2.4,
            template="wilkinson_power_divider",
        )
        assert len(res["physics_hits"]) == 1
        assert len(res["literature_hits"]) == 1
        assert res["n_nda_excluded_assets"] >= 1
        assert "CONFIDENTIAL_NDA_FINGERPRINT" not in json.dumps(res)
        assert res["derived"] is True and res["not_a_solver_result"] is True
        assert res["is_health_verdict"] is False
    finally:
        store.close()


def test_w18_scale_benchmark_schema_and_zero_optional_deps() -> None:
    sys.path.insert(0, str(REPO_ROOT / "benchmarks"))
    try:
        from w18_federated_scale_bench import run_scale_benchmark

        rep = run_scale_benchmark(tiers=(200, 400), n_queries=5)
    finally:
        sys.path.remove(str(REPO_ROOT / "benchmarks"))

    assert len(rep["measured_tiers"]) == 2
    assert rep["measured_tiers"][0]["measured_n"] == 200
    assert rep["measured_tiers"][1]["measured_n"] == 400
    assert rep["projected_1m"]["is_extrapolated"] is True
    assert rep["projected_1m"]["target_n"] == 1_000_000
    assert rep["derived"] is True and rep["is_health_verdict"] is False

    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; import design_kb.physics_factory_index; import design_kb.causal_scm; assert 'rfauto' not in sys.modules",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
