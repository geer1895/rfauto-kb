"""Operation Bug-Zero regression tests for design-kb v0.6.0 (P0-43, P0-44, P1-15, P1-16)."""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from pathlib import Path

import pytest

from design_kb.contracts import AssetDraft, FileRecord
from design_kb.dimensionless import kirschning_jansen_eps_eff, search_buckingham_pi_analogs
from design_kb.family_exchange import (
    build_solver_hints,
    build_spec_targets,
    export_rfpack,
    import_rfpack,
    inspect_rfpack,
)
from design_kb.store import Store, utcnow


def _insert_run(
    store: Store,
    *,
    root_id: str,
    root_dir: Path,
    rel: str,
    template: str,
    cost: float,
    er: float,
    s11: float,
    s21: float,
    plugins: list[str],
) -> str:
    sha = hashlib.sha256(f"{root_id}:{rel}".encode()).hexdigest()
    rec = FileRecord(
        path=root_dir / rel,
        rel_path=rel,
        name=Path(rel).name,
        ext="json",
        size=42,
        mtime_ns=1,
        content_sha256=sha,
        root_id=root_id,
        root_path=root_dir,
    )
    fid = store.upsert_file(rec)
    ids = store.replace_assets(
        fid,
        [
            AssetDraft(
                kind="design_run",
                title=f"{template} {rel}",
                locator="run",
                text=f"{template} {rel}",
                fields={
                    "run_id": Path(rel).stem,
                    "template_family": template,
                    "fidelity_tier": "helm",
                    "channel": "rfauto-helm",
                    "band_ghz": [9.5, 10.5],
                    "substrate": "ro4350b",
                    "er": er,
                    "h_mm": 0.508,
                    "cost": cost,
                    "active_plugins": plugins,
                    "seed_anchors_hz": [10e9],
                    "params": {"arm_len_mm": 5.0, "w_mm": 1.1, "h_mm": 0.508, "f0_ghz": 10.0, "er": er},
                    "outcome": {"s11_max_db": s11, "s21_min_db": s21},
                },
            )
        ],
        content_sha256=sha,
        connector_id="test",
        connector_version="1",
    )
    return ids[0]


def test_p0_43_kirschning_jansen_exact_ghz_mm_units() -> None:
    # RO4350B (er=3.66, h=0.508 mm, W=1.1 mm) at 10 GHz -> eps_eff_dispersive ~ 2.89-2.91 (NOT 3.41!)
    eps_10 = kirschning_jansen_eps_eff(1.1 / 0.508, 3.66, 10.0, 0.508)
    assert abs(eps_10 - 2.89) <= 0.05, f"expected ~2.89, got {eps_10}"
    assert eps_10 < 3.05

    # Monotonic dispersion across frequency and strictly below er.
    e_low = kirschning_jansen_eps_eff(3.0 / 1.6, 4.4, 2.4, 1.6)
    e_mid = kirschning_jansen_eps_eff(3.0 / 1.6, 4.4, 10.0, 1.6)
    e_hi = kirschning_jansen_eps_eff(3.0 / 1.6, 4.4, 28.0, 1.6)
    assert e_low < e_mid < e_hi < 4.4


def test_p0_44_systemic_nda_exclusion_across_exchange_analogs_and_facets(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "nda_all.sqlite3")
    pub_dir = tmp_path / "pub"
    nda_dir = tmp_path / "nda"
    pub_dir.mkdir()
    nda_dir.mkdir()
    store.upsert_root("pub", "pub", str(pub_dir), False, {})
    store.upsert_root("secret", "secret", str(nda_dir), True, {})
    try:
        pub_id = _insert_run(
            store,
            root_id="pub",
            root_dir=pub_dir,
            rel="pub_filter.json",
            template="coupled_filter",
            cost=1.0,
            er=3.66,
            s11=-15.0,
            s21=-1.2,
            plugins=["public_plugin"],
        )
        nda_id = _insert_run(
            store,
            root_id="secret",
            root_dir=nda_dir,
            rel="nda_secret.json",
            template="coupled_filter",
            cost=0.05,
            er=9.8,
            s11=-35.0,
            s21=-0.1,
            plugins=["SECRET_NDA_PLUGIN"],
        )
        store.commit()

        hints = build_solver_hints(store, "coupled_filter")
        assert pub_id in hints["source_asset_ids"]
        assert nda_id not in hints["source_asset_ids"]
        assert "SECRET_NDA_PLUGIN" not in hints["recommended_plugins"]

        targets = build_spec_targets(store, "coupled_filter")
        labels = {pt["label"] for pt in targets["prior_points"]}
        assert "pub_filter" in labels
        assert "nda_secret" not in labels
        assert targets["s11_max_db_p50"] == -15.0

        analogs = search_buckingham_pi_analogs(
            store, template="coupled_filter", target_f0_ghz=10.0, target_er=3.66, target_h_mm=0.508
        )
        analog_ids = {a["asset_id"] for a in analogs["analogs"]}
        assert pub_id in analog_ids
        assert nda_id not in analog_ids

        # Store.query_facets excludes NDA by default!
        facets_default = store.query_facets(template="coupled_filter")
        assert [r["asset_id"] for r in facets_default] == [pub_id]
        facets_all = store.query_facets(template="coupled_filter", exclude_nda=False)
        assert {r["asset_id"] for r in facets_all} == {pub_id, nda_id}
    finally:
        store.close()


def test_p1_15_rfpack_reimport_no_orphan_tamper_refusal_and_export_receipts(tmp_path: Path) -> None:
    def _build_pack(path: Path, s21_mag: str, *, tamper_sha: bool = False) -> None:
        snp = f"# GHz S MA R 50\n2.4 0.1 0 {s21_mag} -10 {s21_mag} -10 0.1 0\n2.5 0.1 0 {s21_mag} -12 {s21_mag} -12 0.1 0\n".encode()
        sha = "0" * 64 if tamper_sha else hashlib.sha256(snp).hexdigest()
        hb = json.dumps({"schema_version": "1.0", "pae_pct": 52.0}).encode("utf-8")
        pa = json.dumps({"schema_version": "1.0", "max_residual": 1e-13, "passed": True}).encode("utf-8")
        cp = json.dumps({"schema_version": "1.0", "derived": True, "parameters": {"delta_eps_r": 0.05}}).encode("utf-8")
        manifest = {
            "schema_version": "1.0",
            "bundle_type": "rfauto_rfpack",
            "created_by": "rfauto-helm",
            "template": "pa_case",
            "touchstone": "resp.s2p",
            "touchstone_sha256": sha,
            "files": {
                "hb_receipt": "hb_receipt.json",
                "poynting_audit": "poynting_audit.json",
                "calibration_profile": "calibration_profile.json",
            },
            "files_sha256": {
                "hb_receipt": hashlib.sha256(hb).hexdigest(),
                "poynting_audit": hashlib.sha256(pa).hexdigest(),
                "calibration_profile": hashlib.sha256(cp).hexdigest(),
            },
        }
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("manifest.json", json.dumps(manifest))
            zf.writestr("resp.s2p", snp)
            zf.writestr("hb_receipt.json", hb)
            zf.writestr("poynting_audit.json", pa)
            zf.writestr("calibration_profile.json", cp)
        path.write_bytes(buf.getvalue())

    store = Store.open(tmp_path / "rfpack_reimport.sqlite3")
    try:
        z_path = tmp_path / "same_name.rfpack.zip"
        _build_pack(z_path, "0.85")
        r1 = import_rfpack(store, z_path)
        assert r1["ok"] is True

        # Re-import updated bundle with the exact same basename -> zero orphan file_id!
        _build_pack(z_path, "0.90")
        r2 = import_rfpack(store, z_path)
        assert r2["ok"] is True
        file_rows = store.conn.execute(
            "SELECT file_id FROM files WHERE root_id = '__rfpack__' AND rel_path = 'same_name.rfpack.zip'"
        ).fetchall()
        assert len(file_rows) == 1
        asset_rows = store.conn.execute(
            "SELECT COUNT(*) FROM file_assets WHERE file_id = ?", (file_rows[0][0],)
        ).fetchone()[0]
        assert asset_rows == 1
        assert store.conn.execute("SELECT COUNT(*) FROM assets").fetchone()[0] == 1

        # Tampered primary Touchstone SHA-256 MUST raise ValueError on import (never persisted!).
        bad_zip = tmp_path / "tampered_primary.rfpack.zip"
        _build_pack(bad_zip, "0.50", tamper_sha=True)
        with pytest.raises(ValueError, match="sha256 mismatch"):
            import_rfpack(store, bad_zip)
        assert store.conn.execute("SELECT COUNT(*) FROM assets").fetchone()[0] == 1

        # Export preserves receipt keys and omits "touchstone": null when no Touchstone file on disk.
        out_zip = tmp_path / "exported.rfpack.zip"
        export_rfpack(store, r2["asset_ids"][0], out_zip)
        insp = inspect_rfpack(out_zip)
        assert "touchstone" not in insp["manifest"]
        assert insp["hb_receipt"]["pae_pct"] == 52.0
        assert insp["poynting_audit"]["passed"] is True
        assert insp["calibration_profile"]["parameters"]["delta_eps_r"] == 0.05
    finally:
        store.close()


def test_p1_16_delete_root_cleans_all_derived_tables(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "cleanup.sqlite3")
    nda_dir = tmp_path / "nda"
    nda_dir.mkdir()
    store.upsert_root("secret", "secret", str(nda_dir), True, {})
    try:
        aid = _insert_run(
            store,
            root_id="secret",
            root_dir=nda_dir,
            rel="nda_item.json",
            template="patch_ant",
            cost=1.0,
            er=4.4,
            s11=-12.0,
            s21=-1.0,
            plugins=["p"],
        )
        fid = store.conn.execute(
            "SELECT file_id FROM file_assets WHERE asset_id = ?", (aid,)
        ).fetchone()[0]
        now = utcnow()
        store.conn.execute(
            "INSERT INTO waveform_features (asset_id, n_ports, updated_at) VALUES (?, 2, ?)",
            (aid, now),
        )
        store.conn.execute(
            "INSERT INTO em_manifold_index (asset_id, template_norm, bucket_key, updated_at) VALUES (?, 'patch', 'b0', ?)",
            (aid, now),
        )
        store.conn.execute(
            "INSERT INTO visual_page_index (page_id, file_id, page_no, encoder, patches_blob, updated_at) VALUES ('pg1', ?, 1, 'enc', X'00', ?)",
            (fid, now),
        )
        store.conn.execute(
            "INSERT INTO tree_summaries (node_id, file_id, level, title, summary, updated_at) VALUES ('tn1', ?, 0, 't', 's', ?)",
            (fid, now),
        )
        store.commit()

        deleted = store.delete_root("secret")
        store.commit()
        assert deleted == 1
        for tbl in ("assets", "waveform_features", "em_manifold_index", "visual_page_index", "tree_summaries", "design_facets"):
            assert store.conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0] == 0, f"orphan left in {tbl}"
    finally:
        store.close()
