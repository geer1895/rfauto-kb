"""Wave W1 contract tests for rfauto-kb 0.4.0 (C-040-1).

Covers:
1. .rfkb-pack v3 lossless 5-table round-trip, idempotency, cursor metadata, and
   isolated SQLite projection tables (pack_priors, pack_waveform_features, pack_hypergraph).
2. import_rfpack auto-materialization (embedded .sNp -> waveform_signatures,
   waveform_features, rational_fingerprint, design_facets) and .rfpack.zip v2 keys.
3. Normalized-frequency cross-band shape search u = (f - f0) / BW.
4. Activated rational_fingerprint across DB indexing, CLI wave-fingerprint, and
   MCP dkb_wave_fingerprint (strict 3-way parity 56 == 56 == 56).
5. Zero optional dependency import isolation on core W1 modules.
"""

from __future__ import annotations

import hashlib
import json
import math
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
from typer.testing import CliRunner

from design_kb import __version__
from design_kb.cli import app
from design_kb.contracts import AssetDraft, FileRecord, Level
from design_kb.family_exchange import import_rfpack
from design_kb.mcp_content import TOOL_META, validate_result
from design_kb.mcp_server import build_server
from design_kb.orchestrator import _EXPLICIT_TOOL_CATEGORIES
from design_kb.pack import SCHEMA_V3, export_pack, import_pack, inspect_pack
from design_kb.store import SCHEMA_VERSION, Store, file_id_for
from design_kb.waveforms import (
    extract_waveform_signature,
    search_by_curve,
    search_by_normalized_shape,
    store_signature,
)

runner = CliRunner()


def _rlc_bandpass_s21_s11(
    freqs_hz: list[float],
    f0_hz: float,
    q_loaded: float,
    il_lin: float = 0.85,
) -> tuple[list[complex], list[complex]]:
    s21_list: list[complex] = []
    s11_list: list[complex] = []
    for f in freqs_hz:
        detune = q_loaded * (f / f0_hz - f0_hz / f)
        s21 = il_lin / complex(1.0, detune)
        s11 = complex(0.0, detune) / complex(1.0, detune)
        # Keep passive magnitude cleanly <= 1.
        if abs(s11) > 0.99:
            s11 *= 0.99 / abs(s11)
        s21_list.append(s21)
        s11_list.append(s11)
    return s11_list, s21_list


def _write_rlc_s2p(path: Path, f0_ghz: float, bw_ghz: float, n_pts: int = 121) -> Path:
    f0_hz = f0_ghz * 1e9
    q_loaded = f0_ghz / bw_ghz
    lo_ghz = f0_ghz - 2.5 * bw_ghz
    hi_ghz = f0_ghz + 2.5 * bw_ghz
    step = (hi_ghz - lo_ghz) / (n_pts - 1)
    freqs_ghz = [lo_ghz + i * step for i in range(n_pts)]
    s11_c, s21_c = _rlc_bandpass_s21_s11([f * 1e9 for f in freqs_ghz], f0_hz, q_loaded)
    lines = ["! synthetic RLC bandpass", "# GHz S RI R 50"]
    for fg, s11, s21 in zip(freqs_ghz, s11_c, s21_c, strict=True):
        lines.append(
            f"{fg:.6f} {s11.real:.6f} {s11.imag:.6f} "
            f"{s21.real:.6f} {s21.imag:.6f} "
            f"{s21.real:.6f} {s21.imag:.6f} "
            f"{s11.real:.6f} {s11.imag:.6f}"
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return path


def _seed_pack_v3_source(lib_dir: Path) -> Store:
    lib_dir.mkdir(parents=True, exist_ok=True)
    store = Store.open(lib_dir / "dkb.sqlite3")
    assert SCHEMA_VERSION == 13
    store.upsert_root("r_pub", "public", "pub", False, {})
    store.upsert_root("r_nda", "secret", "nda", True, {})

    fid_pub = file_id_for("r_pub", "rules.md")
    store.upsert_file(
        FileRecord(
            path=None, rel_path="rules.md", name="rules.md", ext="md",
            size=10, mtime_ns=1, content_sha256="sha_pub", root_id="r_pub", root_path=lib_dir,
        )
    )
    store.add_asset(
        fid_pub,
        AssetDraft(
            kind="rule",
            title="Wilkinson isolation resistor rule",
            locator="rule:wpd-iso",
            text="Use 100 ohm resistor across output arms.",
            fields={"template_family": "wilkinson_power_divider"},
            tags=["wilkinson", "rule"],
            level=Level.PARSED,
            method="parser",
        ),
        connector_id="test",
        connector_version="1",
        content_sha256="rule_pub_1",
    )
    fid_nda = file_id_for("r_nda", "nda.md")
    store.upsert_file(
        FileRecord(
            path=None, rel_path="nda.md", name="nda.md", ext="md",
            size=10, mtime_ns=1, content_sha256="sha_nda", root_id="r_nda", root_path=lib_dir,
        )
    )
    store.add_asset(
        fid_nda,
        AssetDraft(
            kind="rule",
            title="SECRET_NDA_RULE_MUST_NOT_EXPORT",
            locator="rule:nda",
            text="Top secret NDA rule.",
            fields={"template_family": "wilkinson_power_divider"},
            tags=["nda"],
            level=Level.PARSED,
            method="parser",
        ),
        connector_id="test",
        connector_version="1",
        content_sha256="rule_nda_1",
    )
    # Design points for priors.json
    for idx, (arm, s11) in enumerate([(18.0, -20.0), (19.0, -22.5)]):
        store.add_asset(
            fid_pub,
            AssetDraft(
                kind="design_point",
                title=f"WPD pt {idx}",
                locator=f"pt:{idx}",
                text="wilkinson design point",
                fields={
                    "template_family": "wilkinson_power_divider",
                    "params": {"arm_len_mm": arm},
                    "s11_max_db": s11,
                    "cost": 0.1 + 0.05 * idx,
                    "solver": "hfss",
                    "fidelity_tier": "hfss",
                    "real_solver": True,
                },
                level=Level.PARSED,
                method="parser",
            ),
            connector_id="test",
            connector_version="1",
            content_sha256=f"pt_pub_{idx}",
        )
    # Approved note
    store.add_note(
        "Keep quarter-wave arm impedance at 70.7 ohm for 50 ohm ports.",
        [("asset_pub", "Z=70.7 ohm")],
        scope_template="wilkinson_power_divider",
        scope_band="2.3-2.5",
        origin="human",
        status="approved",
    )
    # Waveform features row
    store.conn.execute(
        "INSERT INTO waveform_features (asset_id, f_res_ghz, s11_min_db, fbw_10db_pct, q_loaded, n_ports, updated_at) "
        "VALUES ('wf_pub_1', 2.4, -24.5, 8.2, 12.2, 2, '2026-12-22T00:00:00+00:00')"
    )
    # Hyperedge row
    store.conn.execute(
        "INSERT INTO hyperedges (edge_id, template, substrate, band_bucket, solver, fidelity_tier, "
        "verdict, failure_cluster, rules_json, notes_json, asset_ids_json, metrics_json, updated_at) "
        "VALUES ('hg_pub_1', 'wilkinson_power_divider', 'ro4350b', '2-3GHz', 'hfss', 'hfss', "
        "'PASS', '', '[\"r1\"]', '[\"n1\"]', '[\"wf_pub_1\"]', '{\"s11_max_db\": -21.0}', '2026-12-22T00:00:00+00:00')"
    )
    store.commit()
    return store


def test_version_is_040() -> None:
    assert __version__ == "1.0.0rc1"


def test_rfkb_pack_v3_five_table_lossless_round_trip_and_isolation(tmp_path: Path) -> None:
    src_dir = tmp_path / "src_lib"
    dst_dir = tmp_path / "dst_lib"
    dst_dir.mkdir()
    src = _seed_pack_v3_source(src_dir)
    p1 = tmp_path / "export1.rfkb-pack"
    p2 = tmp_path / "export2.rfkb-pack"

    try:
        res1 = export_pack(src, p1, schema=SCHEMA_V3, publisher="test-lab")
    finally:
        src.close()

    assert res1["schema"] == SCHEMA_V3
    assert res1["counts"] == {
        "rules": 1,
        "notes": 1,
        "priors": 1,
        "waveform_features": 1,
        "hypergraph": 1,
    }
    insp = inspect_pack(p1)
    assert insp["valid"] is True, insp["errors"]
    assert insp["schema"] == SCHEMA_V3
    assert insp["manifest"]["table_counts"] == res1["counts"]
    assert "watermark_sha256" in insp["manifest"]["cursor"]
    with zipfile.ZipFile(p1, "r") as zf:
        raw_rules = zf.read("rules.json").decode("utf-8")
        assert "SECRET_NDA_RULE_MUST_NOT_EXPORT" not in raw_rules
        p1_shas = {
            member: {item["content_sha256"] for item in json.loads(zf.read(member).decode("utf-8"))}
            for member in ("rules.json", "priors.json", "waveform_features.json", "hypergraph.json")
        }

    dst = Store.open(dst_dir / "dkb.sqlite3")
    try:
        # Dry run writes nothing.
        dry = import_pack(dst, p1, dry_run=True)
        assert dry["priors_imported"] == 1
        assert dry["waveform_features_imported"] == 1
        assert dry["hypergraph_imported"] == 1
        assert dst.conn.execute("SELECT COUNT(*) FROM pack_priors").fetchone()[0] == 0

        # Real import populates isolated projection tables only.
        imp1 = import_pack(dst, p1)
        assert imp1["rules_imported"] == 1
        assert imp1["notes_imported"] == 1
        assert imp1["priors_imported"] == 1
        assert imp1["waveform_features_imported"] == 1
        assert imp1["hypergraph_imported"] == 1

        # Raw tables must NOT receive synthetic imported rows.
        assert dst.conn.execute("SELECT COUNT(*) FROM design_facets").fetchone()[0] == 0
        assert dst.conn.execute("SELECT COUNT(*) FROM waveform_features").fetchone()[0] == 0
        assert dst.conn.execute("SELECT COUNT(*) FROM hyperedges").fetchone()[0] == 0
        # Isolated projection tables hold all imported rows.
        assert dst.conn.execute("SELECT COUNT(*) FROM pack_priors").fetchone()[0] == 1
        assert dst.conn.execute("SELECT COUNT(*) FROM pack_waveform_features").fetchone()[0] == 1
        assert dst.conn.execute("SELECT COUNT(*) FROM pack_hypergraph").fetchone()[0] == 1

        # Repeat import is strictly idempotent (zero duplicates).
        imp2 = import_pack(dst, p1)
        assert imp2["rules_imported"] == 0 and imp2["rules_skipped"] == 1
        assert imp2["notes_imported"] == 0 and imp2["notes_skipped"] == 1
        assert imp2["priors_imported"] == 0 and imp2["priors_skipped"] == 1
        assert imp2["waveform_features_imported"] == 0 and imp2["waveform_features_skipped"] == 1
        assert imp2["hypergraph_imported"] == 0 and imp2["hypergraph_skipped"] == 1

        # Re-export with projections yields 100% lossless 5-table round-trip.
        res2 = export_pack(dst, p2, schema=SCHEMA_V3, include_imported_projections=True)
        assert res2["counts"] == res1["counts"]
    finally:
        dst.close()

    with zipfile.ZipFile(p2, "r") as zf:
        p2_shas = {
            member: {item["content_sha256"] for item in json.loads(zf.read(member).decode("utf-8"))}
            for member in ("rules.json", "priors.json", "waveform_features.json", "hypergraph.json")
        }
    assert p2_shas == p1_shas

    # CLI check for --schema v3 --include-projections
    cli_pack = tmp_path / "cli_v3.rfkb-pack"
    cli_res = runner.invoke(
        app,
        ["--home", str(dst_dir), "pack", "export", str(cli_pack), "--schema", "v3", "--include-projections", "--json"],
    )
    assert cli_res.exit_code == 0, cli_res.output
    cli_data = json.loads(cli_res.stdout)
    assert cli_data["schema"] == SCHEMA_V3
    assert cli_data["counts"] == res1["counts"]


def test_import_rfpack_auto_materializes_and_accepts_v2_keys(tmp_path: Path) -> None:
    s2p = _write_rlc_s2p(tmp_path / "bpf_2p4.s2p", f0_ghz=2.4, bw_ghz=0.25, n_pts=121)
    ts_bytes = s2p.read_bytes()
    ts_sha = hashlib.sha256(ts_bytes).hexdigest()

    bundle = tmp_path / "bpf_v2.rfpack.zip"
    sidecars = {
        "accuracy_certificate": {
            "schema_version": "3.0",
            "case": "microstrip_bpf",
            "max_var_bound_db": -65.0,
            "active_plugins": ["fast_sparse_waveport"],
            "seed_anchors_hz": [2.4e9],
        },
        "contract_report": {
            "overall_status": "PASS",
            "physics_verified": True,
            "forensics_clean": True,
            "root_causes": [],
        },
        "corner_manifest": {"n_corners": 5, "yield_frac": 1.0},
        "mesh_quality": {"n_tets": 1200, "n_inverted": 0},
        "geometry_spec": {"substrate": {"name": "RO4350B", "er": 3.48, "h_mm": 0.508}, "params": {"gap_mm": 0.2}},
        "farfield": {
            "schema_version": "1.0",
            "freq_hz": 2.4e9,
            "max_directivity_dbi": 6.8,
            "radiation_efficiency": 0.92,
            "p_radiated_w": 1.0e-3,
            "p_far_sphere_w": 1.01e-3,
            "poynting_sphere_ratio": 1.01,
        },
        "budget_context": {
            "schema_version": "1.0",
            "link_name": "2.4 GHz RX",
            "stage_name": "Preselect BPF",
            "stage_kind": "filter",
            "freq_hz": 2.4e9,
        },
        "thermal_drift": {
            "schema_version": "1.0",
            "p_in_w": 10.0,
            "t_ambient_c": 25.0,
            "t_max_c": 42.0,
            "delta_f0_hz": -1.2e6,
            "cold_predistortion_hz": 1.2e6,
            "converged": True,
        },
        "calibration_profile": {
            "schema_version": "1.0",
            "profile_id": "ro4350b_v1",
            "profile_version": "1.0",
            "substrate_name": "RO4350B",
            "er_nominal": 3.48,
            "derived": True,
        },
        "causal_receipt": {
            "schema_version": "1.0",
            "symptom_code": "S11_SHIFT",
            "root_cause_rule_ids": ["specs.s11_inband"],
            "delta_params": {"gap_mm": -0.02},
            "outcome": "validated",
            "margin_before_db": -1.5,
            "margin_after_db": 3.2,
            "derived": True,
            "not_a_solver_result": True,
        },
    }
    manifest = {
        "schema_version": "1.0",
        "bundle_type": "rfauto_rfpack",
        "created_by": "rfauto-helm",
        "touchstone": "nominal.s2p",
        "touchstone_sha256": ts_sha,
        "files": {k: f"{k}.json" for k in sidecars},
    }
    with zipfile.ZipFile(bundle, "w") as zf:
        zf.writestr("manifest.json", json.dumps(manifest))
        zf.writestr("nominal.s2p", ts_bytes)
        for key, payload in sidecars.items():
            zf.writestr(f"{key}.json", json.dumps(payload))

    lib_dir = tmp_path / "lib_rfpack"
    lib_dir.mkdir()
    store = Store.open(lib_dir / "dkb.sqlite3")
    try:
        res = import_rfpack(store, bundle)
        assert res["ok"] is True
        assert res["integrity_status"] == "verified"
        assert res["waveform_materialized"] is True
        assert res["features_materialized"] is True
        assert res["design_facet_populated"] is True
        assert res["rational_fingerprint_summary"]["n_poles"] >= 1
        assert set(res["v2_keys_present"]) == {
            "farfield",
            "budget_context",
            "thermal_drift",
            "calibration_profile",
            "causal_receipt",
        }
        aid = res["asset_ids"][0]
        assert store.conn.execute("SELECT COUNT(*) FROM waveform_signatures WHERE asset_id = ?", (aid,)).fetchone()[0] == 1
        wf_row = store.conn.execute("SELECT n_ports, features_json FROM waveform_features WHERE asset_id = ?", (aid,)).fetchone()
        assert wf_row is not None and wf_row["n_ports"] == 2
        wf_feats = json.loads(wf_row["features_json"])
        assert wf_feats["rational_fingerprint"]["has_features"] is True
        facet = store.conn.execute("SELECT template, feasible, contract_verified, n_ports FROM design_facets WHERE asset_id = ?", (aid,)).fetchone()
        assert facet is not None
        assert facet["template"] == "microstrip_bpf"
        assert facet["feasible"] == 1
        assert facet["contract_verified"] == 1
        assert facet["n_ports"] == 2
    finally:
        store.close()

    # CLI wave-fingerprint reads stored fingerprint from asset_id.
    cli_fp = runner.invoke(app, ["--home", str(lib_dir), "wave-fingerprint", aid, "--json"])
    assert cli_fp.exit_code == 0, cli_fp.output
    fp_data = json.loads(cli_fp.stdout)
    assert fp_data["has_features"] is True
    assert fp_data["source"] == "stored_features"
    assert fp_data["derived"] is True and fp_data["not_a_solver_result"] is True
    assert fp_data["is_health_verdict"] is False


def test_normalized_shape_search_cross_band_and_cli(tmp_path: Path) -> None:
    lib_dir = tmp_path / "lib_norm"
    lib_dir.mkdir()
    store = Store.open(lib_dir / "dkb.sqlite3")

    def store_rlc(aid: str, f0_ghz: float, bw_ghz: float) -> tuple[list[float], list[float], list[float]]:
        f_lo = (f0_ghz - 2.5 * bw_ghz) * 1e9
        f_hi = (f0_ghz + 2.5 * bw_ghz) * 1e9
        n = 101
        freqs_hz = [f_lo + (f_hi - f_lo) * i / (n - 1) for i in range(n)]
        s11_c, s21_c = _rlc_bandpass_s21_s11(freqs_hz, f0_ghz * 1e9, f0_ghz / bw_ghz)
        s11_db = [20.0 * math.log10(max(abs(z), 1e-12)) for z in s11_c]
        s21_db = [20.0 * math.log10(max(abs(z), 1e-12)) for z in s21_c]
        sig = extract_waveform_signature(freqs_hz, s11_db=s11_db, s21_db=s21_db, n_ports=2)
        assert sig is not None
        store_signature(store, aid, sig, kind="s_param")
        return freqs_hz, s11_db, s21_db

    try:
        q_freqs, q_s11, q_s21 = store_rlc("rlc_2p4", 2.4, 0.24)
        # Disjoint frequency band (10 GHz vs 2.4 GHz, identical normalized Q=10 shape!)
        store_rlc("rlc_10g", 10.0, 1.0)
        store.commit()

        abs_hits = search_by_curve(store, q_freqs, s11_db=q_s11, s21_db=q_s21, limit=10)
        abs_ids = {h["asset_id"] for h in abs_hits}
        assert "rlc_2p4" in abs_ids
        assert "rlc_10g" not in abs_ids

        norm_hits = search_by_normalized_shape(store, q_freqs, s11_db=q_s11, s21_db=q_s21, limit=10)
        by_id = {h["asset_id"]: h for h in norm_hits}
        assert "rlc_10g" in by_id
        h10 = by_id["rlc_10g"]
        assert h10["normalized"] is True
        assert h10["derived"] is True
        assert h10["not_a_solver_result"] is True
        assert h10["score"] > 0.90
        assert h10["rmse_db"] < 0.5
        assert abs(h10["freq_scale_ratio"] - (10.0 / 2.4)) < 0.1
    finally:
        store.close()

    # CLI check with --normalized
    q_s2p = _write_rlc_s2p(tmp_path / "query_2p4.s2p", 2.4, 0.24, n_pts=101)
    cli_res = runner.invoke(
        app,
        ["--home", str(lib_dir), "wave-search", "--curve-file", str(q_s2p), "--normalized", "--json"],
    )
    assert cli_res.exit_code == 0, cli_res.output
    payload = json.loads(cli_res.stdout)
    assert payload["mode"] == "normalized_shape"
    assert payload["normalized"] is True
    assert any(h["asset_id"] == "rlc_10g" for h in payload["hits"])


@pytest.mark.asyncio
async def test_mcp_wave_fingerprint_and_3way_parity_56(tmp_path: Path) -> None:
    lib_dir = tmp_path / "lib_mcp"
    lib_dir.mkdir()
    s2p = _write_rlc_s2p(tmp_path / "rlc_mcp.s2p", 2.4, 0.24, n_pts=121)

    server = build_server(lib_dir, profile="full")
    live_tools = {t.name for t in await server.list_tools()}
    assert len(live_tools) == 56
    assert len(TOOL_META) == 56
    assert len(_EXPLICIT_TOOL_CATEGORIES) == 56
    assert live_tools == set(TOOL_META) == set(_EXPLICIT_TOOL_CATEGORIES)

    res = await server.call_tool(
        "dkb_wave_fingerprint",
        {"target": str(s2p), "port_pair": [2, 1], "mode": "s21"},
    )
    assert not res.is_error, res
    data = res.structured_content
    assert data is not None and data["ok"] is True
    assert validate_result("dkb_wave_fingerprint", data) == []
    assert data["has_features"] is True
    assert data["derived"] is True and data["not_a_solver_result"] is True
    assert data["is_health_verdict"] is False
    f0_hz = data["fingerprint_summary"]["dominant_f0_hz"]
    assert abs(f0_hz / 1e9 - 2.4) < 0.05


def test_w1_core_modules_import_without_optional_deps() -> None:
    code = (
        "import sys\n"
        "for mod in ('PIL', 'numpy', 'scipy', 'rfauto', 'rfauto_contract', 'mcp', 'duckdb'):\n"
        "    sys.modules[mod] = None\n"
        "import design_kb.pack\n"
        "import design_kb.family_exchange\n"
        "import design_kb.waveforms\n"
        "import design_kb.rational_fingerprint\n"
        "import design_kb.trajectory_export\n"
        "print('ZERO_OPT_DEPS_OK')\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert "ZERO_OPT_DEPS_OK" in proc.stdout
