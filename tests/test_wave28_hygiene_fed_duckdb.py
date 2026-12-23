
from __future__ import annotations

import math
from pathlib import Path
from types import SimpleNamespace

import pytest

from design_kb.contracts import AssetDraft, FileRecord
from design_kb.federation import federated_search, list_attached_libraries
from design_kb.search import SearchQuery
from design_kb.sparam_hygiene import (
    _max_sv,
    _max_sv_stdlib,
    inspect_sparam_asset,
    inspect_sparam_file,
)
from design_kb.store import Store


def _seed_file_asset(
    store: Store,
    *,
    root_id: str,
    root_name: str,
    root_path: Path,
    nda: bool,
    rel_path: str,
    title: str,
    text: str,
    kind: str = "s_param",
    sha: str = "abc123",
    fields: dict | None = None,
    locator: str = "",
) -> str:
    store.upsert_root(root_id, root_name, str(root_path), nda, {})
    fid = store.upsert_file(
        FileRecord(
            path=root_path / rel_path,
            rel_path=rel_path,
            name=Path(rel_path).name,
            ext=Path(rel_path).suffix.lower(),
            size=100,
            mtime_ns=1,
            content_sha256=sha,
            root_id=root_id,
            root_path=root_path,
        )
    )
    aid = store.add_asset(
        fid,
        AssetDraft(
            kind=kind,
            title=title,
            text=text,
            fields=fields or {},
            tags=["rf", "test"],
            locator=locator,
            level=2,
            method="test",
        ),
        connector_id="test",
        connector_version="1",
        content_sha256=sha,
    )
    store.conn.commit()
    return aid


# ------------------------------------------------------------ sparam_hygiene


class TestSparamHygiene:
    def test_passive_vs_active_and_flags(self, tmp_path: Path) -> None:
        passive = tmp_path / "passive.s2p"
        passive.write_text(
            "# GHZ S RI R 50\n"
            "1.0  0.1 0.0  0.8 0.0  0.8 0.0  0.1 0.0\n"
            "2.0  0.0 0.1  0.7 -0.2  0.7 -0.2  0.0 0.1\n",
            encoding="utf-8",
        )
        rep_p = inspect_sparam_file(passive)
        assert rep_p["is_health_verdict"] is False
        assert rep_p["derived"] is True
        assert rep_p["not_a_solver_result"] is True
        assert rep_p["exceeds_unitary_bound"] is False
        assert rep_p["passivity_margin"] is not None
        assert rep_p["passivity_margin"] >= 0.0
        assert rep_p["asymmetric_matrix"] is False
        assert rep_p["max_reciprocity_dev_db"] is None  # exact 0 diff -> JSON-safe None
        assert rep_p["freq_monotonic_strict"] is True
        assert rep_p["duplicate_freq_count"] == 0
        assert rep_p["non_finite_count"] == 0
        assert rep_p["dc_extrapolation_risk"] is True
        assert "dc_extrapolation_risk" in rep_p["flags"]
        assert "exceeds_unitary_bound" not in rep_p["flags"]

        active = tmp_path / "active.s2p"
        active.write_text(
            "# GHZ S RI R 50\n"
            "1.0  0.2 0.0  1.5 0.0  1.5 0.0  0.2 0.0\n"
            "2.0  0.1 0.0  0.9 0.0  0.9 0.0  0.1 0.0\n",
            encoding="utf-8",
        )
        rep_a = inspect_sparam_file(active)
        assert rep_a["is_health_verdict"] is False
        assert rep_a["max_singular_value"] > 1.001
        assert rep_a["exceeds_unitary_bound"] is True
        assert rep_a["passivity_margin"] < 0.0
        assert "exceeds_unitary_bound" in rep_a["flags"]

    def test_asymmetric_matrix_detected(self, tmp_path: Path) -> None:
        asym = tmp_path / "asym.s2p"
        asym.write_text(
            "# GHZ S RI R 50\n"
            "1.0  0.1 0.0  0.8 0.0  0.2 0.0  0.1 0.0\n",
            encoding="utf-8",
        )
        rep = inspect_sparam_file(asym)
        assert rep["asymmetric_matrix"] is True
        assert rep["max_reciprocity_dev_db"] is not None
        assert math.isclose(rep["max_reciprocity_dev_db"], 20.0 * math.log10(0.6), abs_tol=1e-3)
        assert rep["reciprocity_at_hz"] == pytest.approx(1e9)
        assert "asymmetric_matrix" in rep["flags"]

    def test_non_monotonic_duplicate_and_nan(self, tmp_path: Path) -> None:
        bad = tmp_path / "bad.s2p"
        bad.write_text(
            "# GHZ S RI R 50\n"
            "2.0  0.1 0.0  0.5 0.0  0.5 0.0  0.1 0.0\n"
            "2.0  0.1 0.0  0.5 0.0  0.5 0.0  0.1 0.0\n"
            "1.0  nan 0.0  0.5 0.0  0.5 0.0  0.1 0.0\n",
            encoding="utf-8",
        )
        rep = inspect_sparam_file(bad)
        assert rep["freq_monotonic_strict"] is False
        assert rep["duplicate_freq_count"] == 1
        assert rep["non_finite_count"] == 1
        assert "non_monotonic_freq" in rep["flags"]
        assert "duplicate_freq" in rep["flags"]
        assert "non_finite_values" in rep["flags"]

    def test_unit_mismatch_hints(self, tmp_path: Path) -> None:
        hz_looks_ghz = tmp_path / "unit_hz.s2p"
        hz_looks_ghz.write_text(
            "# HZ S RI R 50\n"
            "1.0  0.1 0.0  0.5 0.0  0.5 0.0  0.1 0.0\n"
            "10.0  0.1 0.0  0.5 0.0  0.5 0.0  0.1 0.0\n",
            encoding="utf-8",
        )
        rep1 = inspect_sparam_file(hz_looks_ghz)
        assert rep1["unit_mismatch_hint"] == "hz_header_looks_like_ghz"
        assert "hz_header_looks_like_ghz" in rep1["flags"]

        ghz_looks_hz = tmp_path / "unit_ghz.s2p"
        ghz_looks_hz.write_text(
            "# GHZ S RI R 50\n"
            "1e9  0.1 0.0  0.5 0.0  0.5 0.0  0.1 0.0\n"
            "5e9  0.1 0.0  0.5 0.0  0.5 0.0  0.1 0.0\n",
            encoding="utf-8",
        )
        rep2 = inspect_sparam_file(ghz_looks_hz)
        assert rep2["unit_mismatch_hint"] == "ghz_header_looks_like_hz"
        assert "ghz_header_looks_like_hz" in rep2["flags"]

    def test_zero_offdiagonal_flag(self, tmp_path: Path) -> None:
        zoff = tmp_path / "zoff.s2p"
        zoff.write_text(
            "# GHZ S RI R 50\n"
            "0.0  0.2 0.0  0.0 0.0  0.0 0.0  0.3 0.0\n"
            "1.0  0.1 0.0  0.0 0.0  0.0 0.0  0.2 0.0\n",
            encoding="utf-8",
        )
        rep = inspect_sparam_file(zoff)
        assert rep["zero_offdiagonal_flag"] is True
        assert rep["dc_extrapolation_risk"] is False
        assert "zero_offdiagonal" in rep["flags"]

    def test_stdlib_svd_matches_numpy(self) -> None:
        pytest.importorskip("numpy")
        mat2 = [[0.2 + 0.3j, 0.7 - 0.1j], [0.5 + 0.2j, -0.3 + 0.4j]]
        sv_np, be_np = _max_sv(mat2, use_numpy=True)
        sv_std, be_std = _max_sv_stdlib(mat2)
        assert be_np == "numpy"
        assert be_std == "stdlib_exact"
        assert math.isclose(sv_np, sv_std, rel_tol=1e-9, abs_tol=1e-9)

        mat3 = [
            [0.2 + 0.1j, 0.4 - 0.2j, 0.1 + 0.0j],
            [0.3 + 0.0j, 0.1 + 0.2j, 0.5 - 0.1j],
            [0.05 + 0.1j, 0.4 + 0.1j, 0.2 - 0.2j],
        ]
        sv3_np, be3_np = _max_sv(mat3, use_numpy=True)
        sv3_std, be3_std = _max_sv_stdlib(mat3)
        assert be3_np == "numpy"
        assert be3_std == "stdlib_power_iter"
        assert math.isclose(sv3_np, sv3_std, rel_tol=1e-4, abs_tol=1e-4)

    def test_csv_hygiene(self, tmp_path: Path) -> None:
        csv_file = tmp_path / "sparams.csv"
        csv_file.write_text(
            "freq_hz,re_S11,im_S11,re_S21,im_S21,re_S12,im_S12,re_S22,im_S22\n"
            "1e9,0.1,0.0,0.8,0.0,0.8,0.0,0.1,0.0\n"
            "2e9,0.1,0.0,0.7,0.0,0.7,0.0,0.1,0.0\n",
            encoding="utf-8",
        )
        rep = inspect_sparam_file(csv_file)
        assert rep["file_format"] == "sparams_csv"
        assert rep["n_ports"] == 2
        assert rep["n_points"] == 2
        assert rep["exceeds_unitary_bound"] is False
        assert rep["is_health_verdict"] is False

    def test_inspect_sparam_asset_file_traversal_and_offline_fallback(self, tmp_path: Path) -> None:
        root = tmp_path / "root"
        root.mkdir()
        outside = tmp_path / "secret.s2p"
        outside.write_text("# GHZ S RI R 50\n1.0 0.1 0.0 0.5 0.0 0.5 0.0 0.1 0.0\n", encoding="utf-8")
        good = root / "ok.s2p"
        good.write_text("# GHZ S RI R 50\n1.0 0.1 0.0 0.6 0.0 0.6 0.0 0.1 0.0\n", encoding="utf-8")

        store = Store.open(tmp_path / "dkb.sqlite3")
        try:
            aid_ok = _seed_file_asset(
                store,
                root_id="r1",
                root_name="lab",
                root_path=root,
                nda=False,
                rel_path="ok.s2p",
                title="OK filter",
                text="filter s2p",
                sha="sha_ok",
            )
            rep_ok = inspect_sparam_asset(store, aid_ok)
            assert rep_ok["source"] == "file"
            assert rep_ok["asset_id"] == aid_ok
            assert rep_ok["rel_path"] == "ok.s2p"
            assert rep_ok["is_health_verdict"] is False

            # Path traversal MUST be rejected.
            aid_trav = _seed_file_asset(
                store,
                root_id="r1",
                root_name="lab",
                root_path=root,
                nda=False,
                rel_path="../secret.s2p",
                title="Traversal",
                text="traversal attempt",
                sha="sha_trav",
            )
            with pytest.raises(ValueError, match="traversal"):
                inspect_sparam_asset(store, aid_trav)

            # Offline fallback when file is removed from disk.
            aid_off = _seed_file_asset(
                store,
                root_id="r1",
                root_name="lab",
                root_path=root,
                nda=False,
                rel_path="gone.s2p",
                title="Offline S2P",
                text="offline",
                sha="sha_off",
                fields={
                    "n_ports": 2,
                    "n_points": 101,
                    "f_min_hz": 1e9,
                    "f_max_hz": 10e9,
                    "freq_unit": "GHZ",
                    "derived": {
                        "quality": {
                            "max_singular_value": 1.05,
                            "max_sv_at_hz": 5e9,
                            "reciprocity_dev_db": -25.0,
                            "reciprocity_at_hz": 5e9,
                        }
                    },
                },
            )
            rep_off = inspect_sparam_asset(store, aid_off)
            assert rep_off["source"] == "indexed_fields"
            assert rep_off["is_health_verdict"] is False
            assert rep_off["exceeds_unitary_bound"] is True
            assert rep_off["asymmetric_matrix"] is True
            assert rep_off["derived"] is True
            assert rep_off["not_a_solver_result"] is True
        finally:
            store.close()


# ------------------------------------------------------------ federation


class TestFederation:
    def test_readonly_nda_isolation_rrf_and_resilience(self, tmp_path: Path) -> None:
        p_dir = tmp_path / "primary"
        a_dir = tmp_path / "attached"
        p_dir.mkdir()
        a_dir.mkdir()

        p_db = p_dir / "dkb.sqlite3"
        a_db = a_dir / "dkb.sqlite3"

        p_store = Store.open(p_db)
        a_store = Store.open(a_db)
        try:
            # Shared content across primary & attached (dedup + also_in).
            _seed_file_asset(
                p_store,
                root_id="pr1",
                root_name="pub_p",
                root_path=p_dir,
                nda=False,
                rel_path="shared_filter.md",
                title="Hairpin Bandpass Filter",
                text="hairpin bandpass filter microstrip rogers 5.8 ghz",
                kind="document",
                sha="sha_shared_001",
                locator="p1",
            )
            _seed_file_asset(
                p_store,
                root_id="pr1",
                root_name="pub_p",
                root_path=p_dir,
                nda=False,
                rel_path="primary_only.md",
                title="Primary Microstrip Filter",
                text="microstrip filter primary unique note",
                kind="document",
                sha="sha_p_only",
            )

            # Attached has: shared doc (public), attached-only doc (public), NDA doc.
            _seed_file_asset(
                a_store,
                root_id="ar_pub",
                root_name="pub_a",
                root_path=a_dir,
                nda=False,
                rel_path="shared_filter_copy.md",
                title="Hairpin Bandpass Filter Copy",
                text="hairpin bandpass filter microstrip rogers 5.8 ghz",
                kind="document",
                sha="sha_shared_001",
                locator="p1",
            )
            _seed_file_asset(
                a_store,
                root_id="ar_pub",
                root_name="pub_a",
                root_path=a_dir,
                nda=False,
                rel_path="att_public.md",
                title="Attached Public Filter",
                text="hairpin filter attached public design",
                kind="document",
                sha="sha_a_pub",
            )
            _seed_file_asset(
                a_store,
                root_id="ar_nda",
                root_name="secret_nda",
                root_path=a_dir,
                nda=True,
                rel_path="att_secret.md",
                title="NDA Classified Filter",
                text="hairpin filter confidential customer nda",
                kind="document",
                sha="sha_a_nda",
            )
        finally:
            a_store.close()
            p_store.close()

        # Snapshot attached DB bytes/mtime/dir contents BEFORE federation.
        before_bytes = a_db.read_bytes()
        before_mtime = a_db.stat().st_mtime_ns
        before_files = sorted(f.name for f in a_dir.iterdir())

        corrupt_db = tmp_path / "corrupt.sqlite3"
        corrupt_db.write_bytes(b"not a real sqlite database")

        cfg = SimpleNamespace(
            attached_libraries=[
                {"name": "att_pub", "path": str(a_dir), "allow_nda": False, "enabled": True},
                {"name": "missing", "path": str(tmp_path / "does_not_exist"), "allow_nda": False, "enabled": True},
                {"name": "corrupt", "path": str(corrupt_db), "allow_nda": False, "enabled": True},
            ]
        )
        listed = list_attached_libraries(cfg)
        assert listed["count"] == 3
        assert listed["available_count"] == 1
        by_alias = {item["alias"]: item for item in listed["libraries"]}
        assert by_alias["att_pub"]["asset_count"] == 3
        assert by_alias["att_pub"]["nda_roots_count"] == 1
        assert by_alias["missing"]["available"] is False
        assert by_alias["corrupt"]["available"] is False

        p_store2 = Store.open(p_db)
        try:
            # 1) allow_nda=False excludes NDA root, degrades cleanly on missing/corrupt.
            res_no_nda = federated_search(
                p_store2,
                SearchQuery(text="hairpin filter", limit=20),
                cfg.attached_libraries,
                mode="word",
            )
            assert res_no_nda["federated"] is True
            titles = [h["title"] for h in res_no_nda["hits"]]
            assert "NDA Classified Filter" not in titles
            assert "Attached Public Filter" in titles
            assert "Hairpin Bandpass Filter" in titles
            # Shared content deduplicated with also_in provenance.
            shared_hits = [h for h in res_no_nda["hits"] if h["title"] == "Hairpin Bandpass Filter"]
            assert len(shared_hits) == 1
            assert shared_hits[0]["library_alias"] == "primary"
            assert any(x["library_alias"] == "att_pub" for x in shared_hits[0].get("also_in", []))
            assert len(res_no_nda["errors"]) == 2  # missing + corrupt

            # 2) allow_nda=True includes NDA root.
            res_nda = federated_search(
                p_store2,
                SearchQuery(text="hairpin filter", limit=20),
                [{"name": "att_full", "path": str(a_dir), "allow_nda": True, "enabled": True}],
                mode="word",
            )
            titles_nda = [h["title"] for h in res_nda["hits"]]
            assert "NDA Classified Filter" in titles_nda
            assert res_nda["errors"] == []
        finally:
            p_store2.close()

        # Verify attached DB bytes, mtime, and directory entries are completely UNCHANGED.
        assert a_db.read_bytes() == before_bytes
        assert a_db.stat().st_mtime_ns == before_mtime
        assert sorted(f.name for f in a_dir.iterdir()) == before_files
