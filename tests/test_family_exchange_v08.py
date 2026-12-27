from __future__ import annotations

import ast
import hashlib
import json
import sqlite3
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest

from design_kb.config import IngestSettings, LibraryConfig, RootConfig
from design_kb.connectors import BUILTIN, default_registry
from design_kb.contracts import AssetDraft
from design_kb.family_exchange import (
    build_solver_hints,
    build_spec_targets,
    export_rfpack,
    import_rfpack,
    inspect_rfpack,
)
from design_kb.pipeline import Ingestor
from design_kb.plugins import query_root_cause_notes
from design_kb.store import Store

ROOT = Path(__file__).resolve().parent.parent


def _make_touchstone_bytes() -> bytes:
    return (
        b"# GHz S DB R 50\n"
        b"2.3 -12.0 0.0 -1.2 0.0 -1.2 0.0 -12.0 0.0\n"
        b"2.4 -22.0 0.0 -0.8 0.0 -0.8 0.0 -22.0 0.0\n"
        b"2.5 -14.0 0.0 -1.1 0.0 -1.1 0.0 -14.0 0.0\n"
    )


def _write_rfpack(
    path: Path,
    *,
    bad_sha: bool = False,
    unsafe_member: str | None = None,
    include_gradients: bool = True,
    physics_verified: bool | None = True,
) -> Path:
    ts = _make_touchstone_bytes()
    sha = "0" * 64 if bad_sha else hashlib.sha256(ts).hexdigest()
    files: dict[str, str] = {
        "accuracy_certificate": "accuracy_certificate.json",
        "contract_report": "contract_report.json",
        "kb_provenance": "kb_provenance.json",
    }
    if include_gradients:
        files["gradients"] = "gradients.json"
    manifest = {
        "schema_version": "1.0",
        "bundle_type": "rfauto_rfpack",
        "created_by": "rfauto-helm",
        "created_at": "2026-12-22T00:00:00Z",
        "touchstone": "nominal.s2p",
        "touchstone_sha256": sha,
        "files": files,
    }
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps(manifest))
        zf.writestr("nominal.s2p", ts)
        zf.writestr(
            "accuracy_certificate.json",
            json.dumps(
                {
                    "schema_version": "3.0",
                    "case": "cavity_2p5d",
                    "backend": "rust_cpu",
                    "active_plugins": ["fast_sparse_waveport"],
                    "max_var_bound_db": -61.2,
                    "amr_passes": 2,
                    "seed_anchors_hz": [1.0e10, 1.05e10],
                }
            ),
        )
        zf.writestr(
            "contract_report.json",
            json.dumps(
                {
                    "overall_status": "PASS" if physics_verified else "FAIL",
                    "forensics_clean": physics_verified,
                    "root_causes": [] if physics_verified else ["passivity_violation"],
                }
            ),
        )
        zf.writestr(
            "kb_provenance.json",
            json.dumps({"template": "cavity_2p5d", "note": "synthetic"}),
        )
        if include_gradients:
            zf.writestr(
                "gradients.json",
                json.dumps(
                    {
                        "schema_version": "1.0",
                        "provenance": "exact_adjoint_helm",
                        "case": "cavity_2p5d",
                        "mode": "exact_3d_geometric_adjoint",
                        "freqs_hz": [1.0e10],
                        "params": {
                            "length_m": {"max_abs_dS": 1.5, "mean_abs_dS21": 0.9, "mean_abs_dS11": 0.6},
                            "width_m": {"max_abs_dS": 0.3, "mean_abs_dS21": 0.1, "mean_abs_dS11": 0.2},
                        },
                    }
                ),
            )
        if unsafe_member is not None:
            zf.writestr(unsafe_member, "evil")
    return path


def _seed_library(tmp_path: Path) -> tuple[Path, Path, str]:
    home = tmp_path / "lib"
    src = tmp_path / "src"
    src.mkdir(parents=True, exist_ok=True)
    ts_path = src / "filter.s2p"
    ts_path.write_bytes(_make_touchstone_bytes())

    store = Store.open(home / "dkb.sqlite3")
    ing = Ingestor(store, default_registry(), home, IngestSettings())
    ing.scan(RootConfig(name="demo", path=src))

    ids = store.replace_assets(
        "seed_v08",
        [
            AssetDraft(
                kind="design_run",
                title="cavity good run",
                locator="r1",
                text="cavity_2p5d fast_sparse_waveport",
                fields={
                    "run_id": "run_good",
                    "template_family": "cavity_2p5d",
                    "fidelity_tier": "helm",
                    "active_plugins": ["fast_sparse_waveport"],
                    "seed_anchors_hz": [1.0e10, 1.04e10],
                    "band_ghz": [9.8, 10.2],
                    "outcome": {"s11_db_max_in_band": -18.5, "s21_db_min_in_band": -1.2},
                    "q_loaded": 25.0,
                    "contract_audit": {"physics_verified": True, "failed_checks": [], "root_causes": []},
                },
            ),
            AssetDraft(
                kind="design_run",
                title="cavity poison run",
                locator="r2",
                text="passivity violation non-passive",
                fields={
                    "run_id": "run_bad",
                    "template_family": "cavity_2p5d",
                    "fidelity_tier": "helm",
                    "status": "diverged",
                    "band_ghz": [9.8, 10.2],
                    "outcome": {"s11_db_max_in_band": 1.2, "s21_db_min_in_band": 0.5},
                    "contract_audit": {
                        "physics_verified": False,
                        "failed_checks": ["RF-PASS-01"],
                        "root_causes": ["passivity_violation"],
                    },
                },
            ),
        ],
        content_sha256="seed08",
        connector_id="rfauto_helm",
        connector_version="1",
    )
    store.set_edges([(ids[0], ids[1], "refuted_by", 1.0, "contract_audit")])
    store.add_note(
        "Passivity_violation occurred after coarse mesh interpolation.",
        [(ids[1], "passivity violation")],
        scope_template="cavity_2p5d",
        scope_band="9.8-10.2",
    )
    store.commit()
    store.close()
    LibraryConfig(home=home, roots=[RootConfig(name="demo", path=src)]).save()
    return home, src, ids[0]


def test_zero_top_level_rfauto_imports_v08() -> None:
    offenders: list[str] = []
    for path in sorted((ROOT / "src" / "design_kb").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "rfauto" or alias.name.startswith("rfauto."):
                        offenders.append(f"{path}:{node.lineno}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                if node.module == "rfauto" or node.module.startswith("rfauto."):
                    offenders.append(f"{path}:{node.lineno}: from {node.module}")
    assert not offenders, offenders


def test_rfauto_helm_connector_run_gradients_and_rfpack(tmp_path: Path) -> None:
    src = tmp_path / "src"
    home = tmp_path / "lib"
    src.mkdir()
    (src / "run.json").write_text(
        json.dumps(
            {
                "schema_version": "3.0",
                "case": "wr90_waveguide",
                "backend": "rust_cpu",
                "active_plugins": ["fast_sparse_waveport"],
                "max_var_bound_db": -65.0,
                "amr_passes": 3,
                "accuracy_certificate": {
                    "schema_version": "3.0",
                    "case": "wr90_waveguide",
                    "seed_anchors_hz": [8.2e9, 10.0e9],
                },
            }
        ),
        encoding="utf-8",
    )
    (src / "gradients.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "provenance": "exact_adjoint_helm",
                "case": "wr90_waveguide",
                "mode": "exact_3d_geometric_adjoint",
                "freqs_hz": [1.0e10],
                "params": {
                    "a_m": {"max_abs_dS": 0.4},
                    "length_m": {"max_abs_dS": 1.8},
                },
            }
        ),
        encoding="utf-8",
    )
    _write_rfpack(src / "demo.rfpack.zip")

    assert any(c.id == "rfauto_helm" for c in BUILTIN)
    store = Store.open(home / "dkb.sqlite3")
    try:
        ing = Ingestor(store, default_registry(), home, IngestSettings())
        report = ing.scan(RootConfig(name="helm", path=src))
        assert report.failed == 0 and report.ok == 3
        kinds = [r[0] for r in store.conn.execute("SELECT kind FROM assets").fetchall()]
        assert kinds.count("design_run") == 2
        assert kinds.count("sensitivity_ranking") == 2
        grad_row = store.conn.execute(
            "SELECT fields_json FROM assets WHERE kind = 'sensitivity_ranking' LIMIT 1"
        ).fetchone()
        grad_fields = json.loads(grad_row[0])
        assert grad_fields["provenance"] == "exact_adjoint_helm"
        assert grad_fields["derived"] is False
        assert grad_fields["ranking"][0]["param"] in ("length_m",)
    finally:
        store.close()


def test_rfpack_safety_roundtrip_and_schemas(tmp_path: Path) -> None:
    good = _write_rfpack(tmp_path / "good.rfpack.zip")
    info = inspect_rfpack(good)
    assert info["ok"] is True
    assert info["bundle_type"] == "rfauto_rfpack"
    assert info["integrity_status"] == "verified"
    assert "gradients" in info["present_files"]

    bad_sha = _write_rfpack(tmp_path / "bad_sha.rfpack.zip", bad_sha=True)
    assert inspect_rfpack(bad_sha)["integrity_status"] == "mismatch"

    for bad_name in ("../escape.txt", "/abs/path.txt", "C:/win/evil.txt"):
        evil = _write_rfpack(tmp_path / f"evil_{abs(hash(bad_name))}.rfpack.zip", unsafe_member=bad_name)
        with pytest.raises(ValueError, match="unsafe"):
            inspect_rfpack(evil)

    home, _src, good_id = _seed_library(tmp_path)
    store = Store.open(home / "dkb.sqlite3")
    try:
        hints = build_solver_hints(store, "cavity_2p5d")
        assert hints["schema_version"] == "1.0"
        assert hints["derived"] is True and hints["not_a_solver_result"] is True
        assert hints["template"] == "cavity_2p5d"
        assert "fast_sparse_waveport" in hints["recommended_plugins"]
        assert 1.0e10 in hints["seed_anchors_hz"]
        assert hints["source_asset_ids"]

        targets = build_spec_targets(store, "cavity_2p5d")
        assert targets["schema_version"] == "1.0"
        assert targets["derived"] is True and targets["not_a_solver_result"] is True
        assert targets["band_ghz"] == [9.8, 10.2]
        assert targets["s11_max_db_p50"] == -18.5
        assert targets["s21_min_db_p50"] == -1.2
        assert len(targets["prior_points"]) == 1
        assert targets["prior_points"][0]["physics_verified"] is True

        exported = export_rfpack(store, good_id, tmp_path / "out.rfpack.zip")
        assert exported["ok"] is True
        re_info = inspect_rfpack(tmp_path / "out.rfpack.zip")
        assert re_info["ok"] is True and "kb_provenance" in re_info["present_files"]

        imp = import_rfpack(store, good)
        assert imp["ok"] is True and imp["integrity_status"] == "verified"
        assert len(imp["asset_ids"]) == 2
    finally:
        store.close()


def test_query_root_cause_notes_readonly_and_missing_safe(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "nohome"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "nohome"))
    assert query_root_cause_notes(None, ["passivity"]) == []
    assert query_root_cause_notes(tmp_path / "absent", ["passivity"]) == []
    assert not (tmp_path / "nohome" / ".design-kb").exists()

    home, _src, _good_id = _seed_library(tmp_path)
    uris: list[str] = []
    real_connect = sqlite3.connect

    def spy_connect(database, *args, **kwargs):
        uris.append(str(database))
        return real_connect(database, *args, **kwargs)

    with patch("design_kb.plugins.rfauto.sqlite3.connect", side_effect=spy_connect):
        notes = query_root_cause_notes(home, ["passivity_violation"], limit=3)
    assert len(uris) == 1 and "mode=ro" in uris[0]
    assert len(notes) == 1
    assert "passivity_violation" in notes[0]["claim"].lower()
    assert query_root_cause_notes(home, ["nonexistent_cause_xyz"]) == []
