"""Tests for Wave 34A: 30 feature flags, orchestrator manifest/discovery/brief, and library bench."""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path
from unittest.mock import patch

from design_kb import __version__
from design_kb.bench import run_library_bench
from design_kb.contracts import AssetDraft, FileRecord
from design_kb.features import BUILTIN_FEATURES, FEATURE_BY_ID, resolve_features
from design_kb.orchestrator import (
    build_design_brief,
    build_orchestrator_manifest,
    discover_mcp_tools,
)
from design_kb.store import Store


def _make_synthetic_store(tmp_path: Path) -> tuple[Store, dict[str, str]]:
    root_dir = tmp_path / "rf_root"
    root_dir.mkdir(parents=True, exist_ok=True)
    db_path = tmp_path / "dkb.sqlite3"
    store = Store.open(db_path)
    store.upsert_root("r1", "rf", str(root_dir), False, {})

    run_file = root_dir / "run_summary.json"
    run_file.write_text("{}", encoding="utf-8")
    fid_run = store.upsert_file(
        FileRecord(
            path=run_file,
            rel_path="run_summary.json",
            name="run_summary.json",
            ext="json",
            size=128,
            mtime_ns=1_000_000_000,
            content_sha256="sha-run-1",
            root_id="r1",
            root_path=root_dir,
        )
    )

    drafts = [
        AssetDraft(
            kind="eval_point",
            title="Coupler feasible point 1",
            locator="p1",
            text="Branchline coupler 2.4 GHz on RO4350B with S11 -22 dB return loss.",
            fields={
                "template_family": "branchline_coupler",
                "band": "2.3-2.5 GHz",
                "substrate": "RO4350B",
                "solver": "hfss",
                "fidelity_tier": "hfss",
                "feasible": True,
                "status": "ok",
                "f_min_ghz": 2.3,
                "f_max_ghz": 2.5,
                "s11_max_db": -22.0,
                "s11_min_db": -28.0,
                "s21_min_db": -3.2,
                "n_ports": 4,
                "params": {"arm_len_mm": 18.0, "width_mm": 1.1},
                "dimensionless": {"theta_elec_rad": 1.57, "fbw_10db_pct": 8.3, "q_loaded": 12.0, "er": 3.48},
            },
        ),
        AssetDraft(
            kind="eval_point",
            title="Coupler feasible point 2",
            locator="p2",
            text="Branchline coupler 2.4 GHz on RO4350B neighbor point S11 -20 dB.",
            fields={
                "template_family": "branchline_coupler",
                "band": "2.3-2.5 GHz",
                "substrate": "RO4350B",
                "solver": "hfss",
                "fidelity_tier": "hfss",
                "feasible": True,
                "status": "ok",
                "f_min_ghz": 2.3,
                "f_max_ghz": 2.5,
                "s11_max_db": -20.0,
                "s11_min_db": -25.0,
                "s21_min_db": -3.3,
                "n_ports": 4,
                "params": {"arm_len_mm": 18.4, "width_mm": 1.12},
                "dimensionless": {"theta_elec_rad": 1.6, "fbw_10db_pct": 8.0, "q_loaded": 12.5, "er": 3.48},
            },
        ),
        AssetDraft(
            kind="eval_point",
            title="Coupler failed point",
            locator="p3",
            text="Branchline coupler poor return loss mismatch on openEMS FDTD.",
            fields={
                "template_family": "branchline_coupler",
                "band": "2.3-2.5 GHz",
                "substrate": "RO4350B",
                "solver": "openems",
                "fidelity_tier": "openems",
                "feasible": False,
                "status": "failed",
                "f_min_ghz": 2.3,
                "f_max_ghz": 2.5,
                "s11_max_db": -4.0,
                "s11_min_db": -6.0,
                "s21_min_db": -7.5,
                "n_ports": 4,
                "params": {"arm_len_mm": 15.0, "width_mm": 0.9},
                "dimensionless": {"theta_elec_rad": 1.31, "fbw_10db_pct": 5.0, "q_loaded": 20.0, "er": 3.48},
            },
        ),
    ]
    eval_ids = store.replace_assets(
        fid_run,
        drafts,
        content_sha256="sha-run-1",
        connector_id="rfauto_run",
        connector_version="1",
    )

    log_file = root_dir / "hfss_conv.log"
    log_file.write_text("Adaptive pass log", encoding="utf-8")
    fid_log = store.upsert_file(
        FileRecord(
            path=log_file,
            rel_path="hfss_conv.log",
            name="hfss_conv.log",
            ext="log",
            size=256,
            mtime_ns=2_000_000_000,
            content_sha256="sha-log-1",
            root_id="r1",
            root_path=root_dir,
        )
    )
    conv_text = (
        "Target Max Delta S = 0.02\n"
        "Pass | Tetrahedra | Max Mag. Delta S\n"
        "1    | 1200       | 0.1200\n"
        "2    | 1800       | 0.0450\n"
        "3    | 2400       | 0.0150\n"
        "Adaptive solution converged.\n"
    )
    log_ids = store.replace_assets(
        fid_log,
        [AssetDraft(kind="log", title="HFSS convergence log", locator="l1", text=conv_text)],
        content_sha256="sha-log-1",
        connector_id="text",
        connector_version="1",
    )
    store.add_note("Synthetic verified note", [(eval_ids[0], "S11 -22 dB")])
    store.commit()
    return store, {
        "good1": eval_ids[0],
        "good2": eval_ids[1],
        "bad1": eval_ids[2],
        "log1": log_ids[0],
    }


def test_wave34_features_30_total_and_env_overrides() -> None:
    assert len(BUILTIN_FEATURES) == 31
    assert len(FEATURE_BY_ID) == 31
    default_on = {s.feature_id for s in BUILTIN_FEATURES if s.default_enabled}
    default_off = {s.feature_id for s in BUILTIN_FEATURES if not s.default_enabled}
    assert len(default_on) == 20
    assert len(default_off) == 11
    assert {
        "sibling_drilldown",
        "solver_convergence",
        "datasheet_compare",
        "orchestrator_manifest",
    }.issubset(default_on)
    assert {"muvera_fde"}.issubset(default_off)
    assert {"rational_fingerprint"}.issubset(default_on)

    with patch("design_kb.plugins.registry.discover_plugin_features", return_value=[]):
        resolved = resolve_features(
            env={
                "DKB_FEATURE_MUVERA_FDE": "1",
                "DKB_FEATURE_SIBLING_DRILLDOWN": "0",
            }
        )
    assert resolved["muvera_fde"] is True
    assert resolved["sibling_drilldown"] is False
    assert resolved["rational_fingerprint"] is True
    assert resolved["orchestrator_manifest"] is True


def test_orchestrator_manifest_without_and_with_store(tmp_path: Path) -> None:
    manifest = build_orchestrator_manifest()
    # Must be strictly JSON-serializable.
    round_trip = json.loads(json.dumps(manifest))
    assert round_trip["schema_version"] == "1.0"
    assert round_trip["name"] == "rfauto-kb"
    assert round_trip["package"] == "design-kb"
    assert round_trip["version"] == __version__
    assert round_trip["local_first"] is True
    assert round_trip["zero_external_rfauto_import"] is True
    assert round_trip["entry_points"]["rfauto.hooks"] == "kb"
    assert round_trip["entry_points"]["rfauto.candidate_gates"] == "rfauto_kb"
    assert round_trip["features"]["total"] == 31
    assert round_trip["features"]["enabled_count"] == 20
    assert round_trip["features"]["default_on"] == 20
    assert round_trip["features"]["default_off"] == 11
    assert round_trip["mcp"]["full_tool_count"] >= 44
    assert round_trip["mcp"]["compact_tool_count"] == 7
    assert len(round_trip["mcp"]["tools"]) == round_trip["mcp"]["full_tool_count"]
    assert round_trip["connectors"]["count"] >= 1
    assert round_trip["library"] is None
    assert round_trip["derived"] is True
    assert round_trip["not_a_solver_result"] is True

    no_tools = build_orchestrator_manifest(include_tools=False)
    assert no_tools["mcp"]["tools"] == []
    assert no_tools["mcp"]["full_tool_count"] == round_trip["mcp"]["full_tool_count"]

    store, _ids = _make_synthetic_store(tmp_path)
    try:
        with_store = build_orchestrator_manifest(store)
        lib = with_store["library"]
        assert lib is not None
        assert lib["assets"] == 4
        assert lib["files"] == 2
        assert lib["design_facets"] == 3
        assert lib["vectors"] == 0
        assert lib["notes"] == 1
        assert lib["schema_version"] >= 11
        assert lib["read_only_safe"] is True
    finally:
        store.close()


def test_discover_mcp_tools_progressive() -> None:
    sparam_res = discover_mcp_tools("sparam", max_results=5)
    assert sparam_res["derived"] is True
    assert sparam_res["not_a_solver_result"] is True
    assert sparam_res["total_available"] >= 44
    assert sparam_res["matched"] >= 1
    sparam_names = [t["name"] for t in sparam_res["tools"]]
    assert "dkb_sparam_hygiene" in sparam_names

    gap_res = discover_mcp_tools("gap", max_results=5)
    assert any(t["name"] == "dkb_knowledge_gap" for t in gap_res["tools"])

    cmp_res = discover_mcp_tools("compare", max_results=10)
    assert any(t["name"] in ("dkb_compare", "dkb_compare_curves") for t in cmp_res["tools"])

    compact_res = discover_mcp_tools("", compact_only=True, max_results=20)
    assert compact_res["matched"] == 7
    assert len(compact_res["tools"]) == 7
    assert all(t["compact"] for t in compact_res["tools"])

    cat_res = discover_mcp_tools("", category="waveform", max_results=20)
    assert cat_res["matched"] >= 1
    assert all(t["category"] == "waveform" for t in cat_res["tools"])


def test_build_design_brief_with_real_citations(tmp_path: Path) -> None:
    store, ids = _make_synthetic_store(tmp_path)
    try:
        # Install a tiny stub module for datasheet_compare only if absent.
        fake_mod = types.ModuleType("design_kb.datasheet_compare")
        fake_mod.compare_parts = lambda _s, names: {
            "parts": [{"name": n, "asset_id": ids["good1"]} for n in names],
            "derived": True,
        }
        existing_mod = sys.modules.get("design_kb.datasheet_compare")
        if existing_mod is None:
            patch_ctx = patch.dict(sys.modules, {"design_kb.datasheet_compare": fake_mod})
        else:
            patch_ctx = patch.dict(sys.modules, {})

        with patch_ctx:
            brief = build_design_brief(
                store,
                template="branchline_coupler",
                band="2.3-2.5 GHz",
                substrate="RO4350B",
                candidate_params={"arm_len_mm": 15.0, "width_mm": 0.9},
                part_names=["LMX2594"] if existing_mod is None else (),
                top_k=5,
            )

        assert brief["template"] == "branchline_coupler"
        assert brief["band"] == "2.3-2.5 GHz"
        assert brief["substrate"] == "RO4350B"
        assert brief["derived"] is True
        assert brief["is_health_verdict"] is False
        assert brief["not_a_solver_result"] is True

        sections = brief["sections"]
        assert sections["failure_radar"]["status"] == "ok"
        assert sections["failure_radar"]["n_failures_scanned"] >= 1
        assert "candidate_risk" in sections["failure_radar"]

        assert sections["em_manifold"]["status"] == "ok"
        assert sections["em_manifold"]["query_source"] == "synthesized_from_band"

        assert sections["knowledge_gap"]["status"] == "ok"
        assert sections["knowledge_gap"]["n_real_facets"] == 3

        assert sections["robustness"]["status"] == "ok"
        assert sections["solver_convergence"]["status"] == "ok"
        assert sections["solver_convergence"]["total_parsed"] == 1
        assert sections["solver_convergence"]["converged_count"] == 1

        if existing_mod is None:
            assert sections["datasheet_compare"]["status"] == "ok"
            assert sections["datasheet_compare"]["part_names"] == ["LMX2594"]

        # Every citation must be a real asset_id in the store.
        assert brief["citations"]
        valid_ids = set(ids.values())
        for aid in brief["citations"]:
            assert aid in valid_ids or store.get_asset(aid) is not None

        # Must be JSON-serializable.
        json.dumps(brief)
    finally:
        store.close()


def test_run_library_bench(tmp_path: Path) -> None:
    store, _ids = _make_synthetic_store(tmp_path)
    try:
        res = run_library_bench(
            store,
            include_duckdb=True,
            include_manifold=True,
            include_knowledge_gap=True,
            iterations=2,
        )
        assert res["derived"] is True
        assert res["not_a_solver_result"] is True
        assert res["n_assets"] == 4
        assert res["n_facets"] == 3
        assert res["n_files"] == 2
        assert res["iterations"] == 2

        timings = res["timings"]
        for key in ("fts_search", "em_manifold", "knowledge_gap", "duckdb_vs_sqlite"):
            assert key in timings
            entry = timings[key]
            assert entry["status"] == "ok"
            assert isinstance(entry["median_ms"], (int, float))
            assert entry["min_ms"] <= entry["median_ms"] <= entry["max_ms"]
            assert entry["runs"] >= 1

        json.dumps(res)
    finally:
        store.close()
