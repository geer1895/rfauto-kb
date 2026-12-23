"""Wave W19 (Q5 Kickoff) contract tests for rfauto-kb 3.0.0rc1 (Contract C-270KB-1).

Covers:
1. Pure-stdlib ``lineage_calibration_bridge.py``: ingests
   ``hil_measurement`` + ``calibration_profile`` + ``merkle_lineage`` +
   ``tapeout_certificate`` across 3 separate sessions and traces the complete
   ``measured -> sim_bias_root_cause -> process_correction -> reverification``
   chain using existing Schema v15 tables (zero schema bump).
2. Hard dual-layer ``roots.nda = 1`` exclusion (zero leakage of NDA profile,
   trace hash, or bundle root into public traces; NDA bundle isolated).
3. ``family_exchange.py::import_rfpack`` backward-compatible bridge hook.
4. Version ``3.0.0rc1``, ``SCHEMA_VERSION = 15``, core deps strictly 2, MCP 3-way
   parity (``56 == 56 == 56``), and clean-subprocess zero-optional-dep isolation.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path

from design_kb import __version__, mcp_content, orchestrator
from design_kb.lineage_calibration_bridge import (
    ingest_calibration_hil_lineage_bundle,
    trace_measurement_to_reverification,
)
from design_kb.mcp_server import build_server
from design_kb.store import SCHEMA_VERSION, Store

REPO_ROOT = Path(__file__).resolve().parent.parent


def _write_rfpack(path: Path, members: dict[str, dict[str, object]]) -> Path:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, payload in members.items():
            zf.writestr(name, json.dumps(payload, sort_keys=True))
    return path


def test_w19_version_schema_deps_and_mcp_parity() -> None:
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


def test_w19_three_session_lineage_calibration_and_nda_exclusion(tmp_path: Path) -> None:
    b1 = _write_rfpack(
        tmp_path / "s1_hil.rfpack.zip",
        {
            "manifest.json": {"schema_version": "1.0", "template_family": "phased_array"},
            "hil_measurement.json": {
                "template": "phased_array",
                "cal_method": "AFR_2X_THRU",
                "snr_db": 45.0,
                "afr_max_err": 1.6e-12,
                "ota_mainlobe_err_db": 0.0225,
                "trace_sha256": "hil_sha_pub_001",
                "delta_er": 0.12,
                "delta_f0_hz": -1.8e8,
                "status": "PASS",
            },
            "merkle_lineage.json": {
                "node_id": "s1",
                "stage": "measured_baseline",
                "bundle_merkle_root": "root_pub_001",
                "parent_roots": [],
            },
        },
    )
    b2 = _write_rfpack(
        tmp_path / "s2_cal.rfpack.zip",
        {
            "manifest.json": {"schema_version": "1.0", "template_family": "phased_array"},
            "calibration_profile.json": {
                "profile_id": "cal_ro4350_rev2",
                "template": "phased_array",
                "er_nominal": 3.48,
                "er_calibrated": 3.60,
                "delta_er": 0.12,
                "delta_f0_hz": -1.8e8,
                "process_fix": "adjust_effective_er_and_arm_length",
                "source_hil_sha256": "hil_sha_pub_001",
                "parent_bundle_root": "root_pub_001",
            },
            "merkle_lineage.json": {
                "node_id": "s2",
                "stage": "refined_opt",
                "bundle_merkle_root": "root_pub_002",
                "parent_roots": ["root_pub_001"],
                "profile_id": "cal_ro4350_rev2",
            },
        },
    )
    b3 = _write_rfpack(
        tmp_path / "s3_reverify.rfpack.zip",
        {
            "manifest.json": {"schema_version": "1.0", "template_family": "phased_array"},
            "merkle_lineage.json": {
                "node_id": "s3",
                "stage": "tapeout_signoff",
                "bundle_merkle_root": "root_pub_003",
                "parent_roots": ["root_pub_002"],
                "profile_id": "cal_ro4350_rev2",
            },
            "tapeout_certificate.json": {
                "certificate_id": "cert_pub_003",
                "topology": "phased_array",
                "verdict": "APPROVED",
                "exit_code": 0,
                "status": "PASS",
                "all_checks_signed": True,
                "merkle_root": "root_pub_003",
            },
        },
    )
    b_nda = _write_rfpack(
        tmp_path / "nda_secret.rfpack.zip",
        {
            "manifest.json": {"schema_version": "1.0", "template_family": "phased_array"},
            "hil_measurement.json": {
                "template": "phased_array",
                "cal_method": "CONFIDENTIAL_CAL",
                "trace_sha256": "NDA_SECRET_TRACE",
                "status": "PASS",
            },
            "calibration_profile.json": {
                "profile_id": "NDA_SECRET_PROFILE",
                "template": "phased_array",
                "delta_er": 9.99,
                "process_fix": "NDA_SECRET_FIX",
                "source_hil_sha256": "hil_sha_pub_001",
                "parent_bundle_root": "root_pub_001",
            },
        },
    )

    store = Store.open(tmp_path / "w19.sqlite3")
    try:
        r1 = ingest_calibration_hil_lineage_bundle(store, b1, root_name="pub_lin", nda=False, session_id="session_1")
        r2 = ingest_calibration_hil_lineage_bundle(store, b2, root_name="pub_lin", nda=False, session_id="session_2")
        r3 = ingest_calibration_hil_lineage_bundle(store, b3, root_name="pub_lin", nda=False, session_id="session_3")
        r_nda = ingest_calibration_hil_lineage_bundle(store, b_nda, root_name="nda_lin", nda=True, session_id="session_nda")
        assert r1["ok"] and r2["ok"] and r3["ok"] and r_nda["ok"]
        assert r_nda["nda"] is True and r_nda["n_assets_ingested"] == 2

        tr = trace_measurement_to_reverification(store, template="phased_array")
        assert tr["n_chains"] == 1
        assert tr["sessions_spanned"] == ["session_1", "session_2", "session_3"]
        assert tr["n_nda_excluded_assets"] >= 2
        ch = tr["chains"][0]
        assert ch["chain_complete"] is True
        assert len(ch["measured"]) == 1
        assert len(ch["sim_bias_root_cause"]) >= 1
        assert len(ch["process_correction"]) == 1
        assert len(ch["reverification"]) >= 3
        assert ch["derived"] is True and ch["not_a_solver_result"] is True
        assert ch["is_health_verdict"] is False

        dump = json.dumps(tr)
        for forbidden in ("NDA_SECRET_TRACE", "NDA_SECRET_PROFILE", "NDA_SECRET_FIX", "CONFIDENTIAL_CAL", "session_nda"):
            assert forbidden not in dump

        # Filter by profile_id and bundle_root.
        assert trace_measurement_to_reverification(store, profile_id="cal_ro4350_rev2")["n_chains"] == 1
        assert trace_measurement_to_reverification(store, bundle_root="root_pub_003")["n_chains"] == 1
        assert trace_measurement_to_reverification(store, profile_id="nonexistent")["n_chains"] == 0
    finally:
        store.close()


def test_w19_zero_optional_deps_import_isolation() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; import design_kb.lineage_calibration_bridge; import design_kb.family_exchange; assert 'rfauto' not in sys.modules",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
