"""Wave 3 tests for rfauto-kb v0.6.0: ABS-011 MAP-Elites priors & optional receipt pass-through."""

from __future__ import annotations

import hashlib
import io
import json
import tomllib
import zipfile
from pathlib import Path

import pytest

from design_kb import __version__, mcp_content, orchestrator
from design_kb.contracts import AssetDraft, FileRecord
from design_kb.family_exchange import import_rfpack, inspect_rfpack
from design_kb.mcp_server import COMPACT_TOOLS, build_server
from design_kb.prior_export import _map_elites_cell, build_prior_spec
from design_kb.store import SCHEMA_VERSION, Store

REPO_ROOT = Path(__file__).resolve().parent.parent


def _seed_clustered_multi_band_store(tmp_path: Path) -> tuple[Store, str]:
    store = Store.open(tmp_path / "dkb.sqlite3")
    pub_dir = tmp_path / "pub"
    nda_dir = tmp_path / "nda"
    pub_dir.mkdir()
    nda_dir.mkdir()
    store.upsert_root("pub", "pub", str(pub_dir), False, {})
    store.upsert_root("secret", "secret", str(nda_dir), True, {})

    # 5 clustered low-cost S-band narrow low-loss points (pure Top-K picks only this single cell!)
    # plus 3 distinct behavioral cells at slightly higher cost: C-band wide mid-loss, X-band medium low-loss,
    # and Ka-band uwb high-loss.
    rows = [
        ("pub", "s1", 0.10, [2.40, 2.48], -0.4, 18.0, 0.35),
        ("pub", "s2", 0.11, [2.41, 2.49], -0.5, 18.1, 0.36),
        ("pub", "s3", 0.12, [2.42, 2.50], -0.6, 18.2, 0.37),
        ("pub", "s4", 0.13, [2.43, 2.51], -0.7, 18.3, 0.38),
        ("pub", "s5", 0.14, [2.44, 2.52], -0.8, 18.4, 0.39),
        ("pub", "c1", 0.40, [4.80, 6.20], -1.8, 14.0, 0.55),
        ("pub", "x1", 0.50, [9.50, 10.50], -0.7, 11.5, 0.48),
        ("pub", "ka1", 0.65, [22.0, 35.0], -3.6, 8.2, 0.72),
    ]
    nda_id = ""
    for root_name, rid, cost, band, s21_max, arm, ser in rows:
        root_dir = pub_dir if root_name == "pub" else nda_dir
        rel = f"{rid}/meta.json"
        rec = FileRecord(
            path=root_dir / rel,
            rel_path=rel,
            name="meta.json",
            ext="json",
            size=60,
            mtime_ns=1,
            content_sha256=rid.ljust(64, "0")[:64],
            root_id=root_name,
            root_path=root_dir,
        )
        fid = store.upsert_file(rec)
        ids = store.replace_assets(
            fid,
            [
                AssetDraft(
                    kind="design_run",
                    title=f"filter {rid}",
                    locator="run",
                    text=f"bandpass_filter {rid} cost={cost}",
                    fields={
                        "run_id": rid,
                        "template_family": "bandpass_filter",
                        "fidelity_tier": "helm",
                        "channel": "rfauto-helm",
                        "band_ghz": band,
                        "substrate": "ro4350b",
                        "cost": cost,
                        "params": {"arm_len_mm": arm, "gap_mm": ser},
                        "outcome": {"s11_db_max_in_band": -14.5, "s21_max_db": s21_max},
                        "bounds": {
                            "arm_len_mm": {"low": 7.0, "high": 20.0},
                            "gap_mm": {"low": 0.25, "high": 0.85},
                        },
                    },
                )
            ],
            content_sha256=rid.ljust(64, "0")[:64],
            connector_id="test",
            connector_version="1",
        )
        if root_name == "secret":
            nda_id = ids[0]

    # Add a dominant lowest-cost NDA entry in a unique mmWave cell to verify hard exclusion.
    rel = "nda_mmw/meta.json"
    rec = FileRecord(
        path=nda_dir / rel,
        rel_path=rel,
        name="meta.json",
        ext="json",
        size=60,
        mtime_ns=1,
        content_sha256="f" * 64,
        root_id="secret",
        root_path=nda_dir,
    )
    fid = store.upsert_file(rec)
    nda_ids = store.replace_assets(
        fid,
        [
            AssetDraft(
                kind="design_run",
                title="NDA secret mmwave",
                locator="run",
                text="bandpass_filter nda_mmw cost=0.01",
                fields={
                    "run_id": "nda_mmw",
                    "template_family": "bandpass_filter",
                    "fidelity_tier": "hfss",
                    "channel": "hfss",
                    "band_ghz": [55.0, 65.0],
                    "substrate": "ro4350b",
                    "cost": 0.01,
                    "params": {"arm_len_mm": 99.0, "gap_mm": 0.99},
                    "outcome": {"s11_db_max_in_band": -30.0, "s21_max_db": -0.1},
                    "bounds": {
                        "arm_len_mm": {"low": 7.0, "high": 100.0},
                        "gap_mm": {"low": 0.25, "high": 1.0},
                    },
                },
            )
        ],
        content_sha256="f" * 64,
        connector_id="test",
        connector_version="1",
    )
    nda_id = nda_ids[0]
    store.commit()
    return store, nda_id


def test_v060_version_schema_deps_and_mcp_invariants() -> None:
    assert __version__ == "0.10.0"
    assert SCHEMA_VERSION == 15
    parsed = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert parsed["project"]["version"] == "0.10.0"
    deps = parsed["project"]["dependencies"]
    assert len(deps) == 2
    assert {d.split(">=")[0].split("<")[0].strip().lower() for d in deps} == {"typer", "pyyaml"}

    srv_default = build_server()
    assert {t.name for t in srv_default._tool_manager.list_tools()} == COMPACT_TOOLS
    assert len(COMPACT_TOOLS) == 7

    srv_full = build_server(profile="full")
    t_srv = {t.name for t in srv_full._tool_manager.list_tools()}
    assert len(t_srv) == len(mcp_content.TOOL_META) == len(orchestrator._EXPLICIT_TOOL_CATEGORIES) == 56
    assert t_srv == set(mcp_content.TOOL_META) == set(orchestrator._EXPLICIT_TOOL_CATEGORIES)


def test_v060_map_elites_beats_topk_coverage_excludes_nda_and_is_deterministic(tmp_path: Path) -> None:
    store, nda_id = _seed_clustered_multi_band_store(tmp_path)
    try:
        spec1 = build_prior_spec(store, "bandpass_filter", n_diverse_seeds=4)
        spec2 = build_prior_spec(store, "bandpass_filter", n_diverse_seeds=4)

        # Pure Top-4 by cost picks only s1..s4 -> 1 single cell.
        topk_cells = {
            _map_elites_cell(
                {"band_ghz": [2.4, 2.48], "metrics": {"s21_max_db": -0.4}, "cost": 0.1},
                None,
            )
        }
        me_cells = {tuple(s["map_elites_cell"]) for s in spec1["diverse_seeds"]}
        assert len(topk_cells) == 1
        assert len(me_cells) == 4
        assert len(me_cells) > len(topk_cells)
        assert spec1["map_elites"]["selection_mode"] == "map_elites"
        assert spec1["map_elites"]["occupied_cells"] == 4
        assert spec1["map_elites"]["seed_cells_covered"] == 4
        assert spec1["map_elites"]["coverage_ratio"] == 1.0

        # Strict NDA isolation: zero NDA leakage into seeds, bounds, priors, or cells.
        assert spec1["map_elites"]["n_nda_excluded"] >= 1
        assert all(s["asset_id"] != nda_id for s in spec1["diverse_seeds"])
        assert all(s["params"]["arm_len_mm"] < 50.0 for s in spec1["diverse_seeds"])
        assert spec1["pibo_priors"]["arm_len_mm"]["high"] < 50.0
        assert not any(c[0] == "mmWave" for c in me_cells)

        # Strict determinism across repeated runs.
        assert [s["asset_id"] for s in spec1["diverse_seeds"]] == [
            s["asset_id"] for s in spec2["diverse_seeds"]
        ]
        assert spec1["map_elites"] == spec2["map_elites"]
    finally:
        store.close()


def _make_rfpack_with_receipts(
    zip_path: Path,
    *,
    tamper_hb: bool = False,
) -> tuple[str, str]:
    snp_bytes = b"# GHz S MA R 50\n2.4 0.1 10 0.9 -20 0.9 -20 0.1 10\n2.5 0.08 5 0.92 -22 0.92 -22 0.08 5\n"
    hb_bytes = json.dumps(
        {
            "schema_version": "1.0",
            "fundamental_ghz": 2.45,
            "pae_pct": 54.2,
            "p1db_dbm": 28.4,
            "imd3_dbc": -36.5,
            "derived": True,
        }
    ).encode("utf-8")
    cal_bytes = json.dumps(
        {
            "schema_version": "1.0",
            "parameters": {"delta_eps_r": 0.06, "delta_w_etch_um": -4.2},
            "rms_before": 0.18,
            "rms_after": 0.03,
            "converged": True,
            "derived": True,
        }
    ).encode("utf-8")
    hb_sha = hashlib.sha256(hb_bytes).hexdigest()
    cal_sha = hashlib.sha256(cal_bytes).hexdigest()
    manifest = {
        "schema_version": "1.0",
        "bundle_type": "rfauto_rfpack",
        "created_by": "rfauto-helm",
        "template": "pa_stage",
        "touchstone": "response.s2p",
        "touchstone_sha256": hashlib.sha256(snp_bytes).hexdigest(),
        "files": {
            "hb_receipt": "hb_receipt.json",
            "calibration_profile": "calibration_profile.json",
        },
        "files_sha256": {
            "hb_receipt": hb_sha,
            "calibration_profile": cal_sha,
        },
    }
    hb_payload = hb_bytes + b" " if tamper_hb else hb_bytes
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps(manifest))
        zf.writestr("response.s2p", snp_bytes)
        zf.writestr("hb_receipt.json", hb_payload)
        zf.writestr("calibration_profile.json", cal_bytes)
    zip_path.write_bytes(buf.getvalue())
    return hb_sha, cal_sha


def test_v060_import_rfpack_hb_receipt_and_calibration_profile_passthrough(tmp_path: Path) -> None:
    good_zip = tmp_path / "good.rfpack.zip"
    hb_sha, cal_sha = _make_rfpack_with_receipts(good_zip, tamper_hb=False)

    insp = inspect_rfpack(good_zip)
    assert insp["ok"] is True
    assert insp["schema_version"] == "1.0"
    assert insp["hb_receipt"]["pae_pct"] == 54.2
    assert insp["calibration_profile"]["parameters"]["delta_eps_r"] == 0.06
    assert insp["optional_file_sha256"]["hb_receipt"] == hb_sha
    assert insp["optional_file_sha256"]["calibration_profile"] == cal_sha

    store = Store.open(tmp_path / "rfpack.sqlite3")
    try:
        res = import_rfpack(store, good_zip)
        assert res["ok"] is True
        assert res["hb_receipt_present"] is True
        assert res["calibration_profile_present"] is True
        assert res["optional_file_sha256"]["hb_receipt"] == hb_sha
        assert res["optional_file_sha256"]["calibration_profile"] == cal_sha
        assert "hb_receipt" in res["present_files"]
        assert "calibration_profile" in res["present_files"]
        asset = store.get_asset(res["asset_ids"][0])
        assert asset is not None
        assert asset["fields"]["hb_receipt"]["p1db_dbm"] == 28.4
        assert asset["fields"]["calibration_profile"]["derived"] is True
        # Missing optional keys are NOT silently fabricated.
        assert "corner_manifest" not in asset["fields"]
    finally:
        store.close()

    bad_zip = tmp_path / "tampered.rfpack.zip"
    _make_rfpack_with_receipts(bad_zip, tamper_hb=True)
    with pytest.raises(ValueError, match="sha256 mismatch"):
        inspect_rfpack(bad_zip)


def test_v060_kb01_pre_aggregation_nda_prevents_bounds_leak_and_topk_starvation(tmp_path: Path) -> None:
    from design_kb.priors import outcome_points_pack
    from design_kb.service import prior_pack

    store = Store.open(tmp_path / "nda_starve.sqlite3")
    pub_dir = tmp_path / "pub"
    nda_dir = tmp_path / "nda"
    pub_dir.mkdir()
    nda_dir.mkdir()
    store.upsert_root("pub", "pub", str(pub_dir), False, {})
    store.upsert_root("secret", "secret", str(nda_dir), True, {})
    try:
        # 55 dominant low-cost NDA rows with tighter bounds and secret substrate!
        for i in range(55):
            rid = f"nda_{i:02d}"
            rec = FileRecord(
                path=nda_dir / f"{rid}.json",
                rel_path=f"{rid}.json",
                name=f"{rid}.json",
                ext="json",
                size=40,
                mtime_ns=1,
                content_sha256=hashlib.sha256(rid.encode()).hexdigest(),
                root_id="secret",
                root_path=nda_dir,
            )
            fid = store.upsert_file(rec)
            store.replace_assets(
                fid,
                [
                    AssetDraft(
                        kind="design_run",
                        title=f"secret {rid}",
                        locator="run",
                        text=f"starve_tpl {rid}",
                        fields={
                            "run_id": rid,
                            "template_family": "starve_tpl",
                            "fidelity_tier": "hfss",
                            "channel": "hfss",
                            "band_ghz": [3.4, 3.6],
                            "substrate": "SECRET_SUBSTRATE",
                            "cost": 0.001 * (i + 1),
                            "params": {"arm_len_mm": 1.0 + i * 0.01},
                            "outcome": {"s11_db_max_in_band": -25.0, "s21_max_db": -0.2},
                            "bounds": {"arm_len_mm": {"low": 0.5, "high": 2.0}},
                        },
                    )
                ],
                content_sha256=hashlib.sha256(rid.encode()).hexdigest(),
                connector_id="test",
                connector_version="1",
            )
        # 3 higher-cost public rows with completely distinct bounds/substrate.
        for i in range(3):
            rid = f"pub_{i:02d}"
            rec = FileRecord(
                path=pub_dir / f"{rid}.json",
                rel_path=f"{rid}.json",
                name=f"{rid}.json",
                ext="json",
                size=40,
                mtime_ns=1,
                content_sha256=hashlib.sha256(rid.encode()).hexdigest(),
                root_id="pub",
                root_path=pub_dir,
            )
            fid = store.upsert_file(rec)
            store.replace_assets(
                fid,
                [
                    AssetDraft(
                        kind="design_run",
                        title=f"public {rid}",
                        locator="run",
                        text=f"starve_tpl {rid}",
                        fields={
                            "run_id": rid,
                            "template_family": "starve_tpl",
                            "fidelity_tier": "helm",
                            "channel": "rfauto-helm",
                            "band_ghz": [3.4, 3.6],
                            "substrate": "ro4350b",
                            "cost": 10.0 + i,
                            "params": {"arm_len_mm": 15.0 + i},
                            "outcome": {"s11_db_max_in_band": -14.0, "s21_max_db": -0.8},
                            "bounds": {"arm_len_mm": {"low": 14.0, "high": 18.0}},
                        },
                    )
                ],
                content_sha256=hashlib.sha256(rid.encode()).hexdigest(),
                connector_id="test",
                connector_version="1",
            )
        store.commit()

        pack = prior_pack(store, "starve_tpl", top_k=5)
        assert pack["excluded"]["nda"] == 55
        assert len(pack["points"]) == 3
        assert pack["recorded_bounds"] == {"arm_len_mm": {"low": 14.0, "high": 18.0}}
        assert pack["recorded_substrates"] == ["ro4350b"]
        assert "SECRET_SUBSTRATE" not in json.dumps(pack)

        out = outcome_points_pack(store, "starve_tpl")
        assert out["n_nda_excluded"] == 55
        assert len(out["points"]) == 3
        assert out["recorded_bounds"] == {"arm_len_mm": {"low": 14.0, "high": 18.0}}

        spec = build_prior_spec(store, "starve_tpl", n_diverse_seeds=3)
        assert spec["map_elites"]["n_nda_excluded"] >= 55
        assert len(spec["diverse_seeds"]) == 3
        assert all(s["params"]["arm_len_mm"] >= 14.0 for s in spec["diverse_seeds"])
        assert spec["optuna_search_space"]["arm_len_mm"]["low"] >= 14.0
    finally:
        store.close()


def test_v060_kb02_nda_asset_ids_fails_closed(tmp_path: Path) -> None:
    import sqlite3

    from design_kb.causal_graph import nda_asset_ids

    bad_store = Store.open(tmp_path / "broken_nda.sqlite3")
    try:
        bad_store.conn.execute("DROP TABLE roots")
        with pytest.raises(sqlite3.OperationalError):
            nda_asset_ids(bad_store)
    finally:
        bad_store.close()


def test_v060_kb03_receipt_strict_sha_json_and_poynting_passthrough(tmp_path: Path) -> None:
    snp_bytes = b"# GHz S MA R 50\n2.4 0.1 10 0.9 -20 0.9 -20 0.1 10\n2.5 0.08 5 0.92 -22 0.92 -22 0.08 5\n"
    poynt_bytes = json.dumps({"schema_version": "1.0", "max_residual": 1e-14, "passed": True}).encode("utf-8")
    poynt_sha = hashlib.sha256(poynt_bytes).hexdigest()

    # 1. Valid poynting_audit.json passes through with recorded SHA-256.
    ok_zip = tmp_path / "poynt_ok.rfpack.zip"
    manifest_ok = {
        "schema_version": "1.0",
        "bundle_type": "rfauto_rfpack",
        "created_by": "rfauto-helm",
        "touchstone": "response.s2p",
        "touchstone_sha256": hashlib.sha256(snp_bytes).hexdigest(),
        "files": {"poynting_audit": "poynting_audit.json"},
        "files_sha256": {"poynting_audit": poynt_sha},
    }
    with zipfile.ZipFile(ok_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps(manifest_ok))
        zf.writestr("response.s2p", snp_bytes)
        zf.writestr("poynting_audit.json", poynt_bytes)
    insp = inspect_rfpack(ok_zip)
    assert insp["poynting_audit"]["passed"] is True
    assert insp["optional_file_sha256"]["poynting_audit"] == poynt_sha

    store = Store.open(tmp_path / "poynt.sqlite3")
    try:
        imp = import_rfpack(store, ok_zip)
        assert imp["poynting_audit_present"] is True
        assert imp["optional_file_sha256"]["poynting_audit"] == poynt_sha
    finally:
        store.close()

    # 2. Missing files_sha256 entry when files_sha256 map is declared -> ValueError.
    missing_sha_zip = tmp_path / "missing_sha.rfpack.zip"
    manifest_missing = {
        **manifest_ok,
        "files": {"hb_receipt": "hb_receipt.json", "poynting_audit": "poynting_audit.json"},
        "files_sha256": {"poynting_audit": poynt_sha},
    }
    with zipfile.ZipFile(missing_sha_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps(manifest_missing))
        zf.writestr("response.s2p", snp_bytes)
        zf.writestr("poynting_audit.json", poynt_bytes)
        zf.writestr("hb_receipt.json", json.dumps({"pae_pct": 50.0}))
    with pytest.raises(ValueError, match="missing files_sha256"):
        inspect_rfpack(missing_sha_zip)

    # 3. Corrupt JSON receipt -> ValueError (never silently dropped).
    corrupt_zip = tmp_path / "corrupt_hb.rfpack.zip"
    corrupt_bytes = b"{not valid json"
    manifest_corrupt = {
        **manifest_ok,
        "files": {"hb_receipt": "hb_receipt.json"},
        "files_sha256": {"hb_receipt": hashlib.sha256(corrupt_bytes).hexdigest()},
    }
    with zipfile.ZipFile(corrupt_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps(manifest_corrupt))
        zf.writestr("response.s2p", snp_bytes)
        zf.writestr("hb_receipt.json", corrupt_bytes)
    with pytest.raises(ValueError, match="invalid JSON payload"):
        inspect_rfpack(corrupt_zip)


def test_v060_map_elites_positive_s21_is_active_gain() -> None:
    cell = _map_elites_cell(
        {"band_ghz": [3.4, 3.6], "metrics": {"s21_max_db": 15.2}},
        None,
    )
    assert cell == ("S", "medium", "active_gain")
