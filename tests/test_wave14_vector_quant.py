"""Wave 14A tests: schema v10 migration, hyperedges, FTS vocab, and quantized vector indexes."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import numpy as np
import pytest

import design_kb.vector_index as vi
from design_kb.contracts import AssetDraft, FileRecord
from design_kb.store import SCHEMA_VERSION, Store
from design_kb.vector_index import (
    AUTO_QUANT_MIN,
    BinaryCoarseBackend,
    Int8MmapBackend,
    NumpyFlatBackend,
    build_vector_index,
    invalidate_index,
    open_backend,
)

DIM = 256
ENCODER = "wave14-test-256-v1"


def _unit_rows(rng: np.random.RandomState, n: int, dim: int = DIM) -> np.ndarray:
    mat = rng.randn(n, dim).astype(np.float32)
    norms = np.linalg.norm(mat, axis=1, keepdims=True)
    return (mat / np.maximum(norms, 1e-12)).astype(np.float32)


def _make_library(tmp_path: Path, n: int, *, seed: int = 42, dim: int = DIM) -> tuple[Store, list[str], np.ndarray]:
    store = Store.open(tmp_path / "dkb.sqlite3")
    store.upsert_root("r", "r", str(tmp_path), False, {})
    rec = FileRecord(
        path=tmp_path / "doc.md",
        rel_path="doc.md",
        name="doc.md",
        ext="md",
        size=1,
        mtime_ns=1,
        content_sha256="a" * 64,
        root_id="r",
        root_path=tmp_path,
    )
    file_id = store.upsert_file(rec)
    drafts = [
        AssetDraft(
            kind="section",
            title=f"wilkinson divider {i}",
            text=f"microstrip coupled line resonator band {i} impedance matching",
            locator=f"s{i}",
        )
        for i in range(n)
    ]
    ids = store.replace_assets(file_id, drafts, content_sha256="doc", connector_id="test", connector_version="1")
    rng = np.random.RandomState(seed)
    vecs = _unit_rows(rng, n, dim)
    for asset_id, vec in zip(ids, vecs, strict=True):
        store.set_vector(asset_id, ENCODER, vec.astype(float).tolist())
    store.commit()
    return store, ids, vecs


# ------------------------------------------------------------ schema v9 -> v10
def test_schema_v9_to_v10_migration_preserves_data_and_adds_objects(tmp_path: Path) -> None:
    db_path = tmp_path / "v9.sqlite3"
    store = Store.open(db_path)
    store.upsert_root("r", "r", str(tmp_path), False, {})
    rec = FileRecord(
        path=tmp_path / "run.json",
        rel_path="run.json",
        name="run.json",
        ext="json",
        size=1,
        mtime_ns=1,
        content_sha256="b" * 64,
        root_id="r",
        root_path=tmp_path,
    )
    fid = store.upsert_file(rec)
    ids = store.replace_assets(
        fid,
        [
            AssetDraft(
                kind="design_run",
                title="wilkinson run",
                text="wilkinson power divider substrate ro4003c 2.4 ghz",
                locator="run",
                fields={"run_id": "r1", "template_family": "wilkinson", "substrate": "RO4003C", "band_ghz": [2.2, 2.6]},
            ),
            AssetDraft(
                kind="s_param",
                title="sparam 2port",
                text="touchstone s2p sweep",
                locator="s1",
                fields={"run_id": "r1", "n_ports": 2},
            ),
        ],
        content_sha256="h1",
        connector_id="test",
        connector_version="1",
    )
    store.set_vector(ids[0], ENCODER, [0.5] * 4)
    store.conn.execute(
        "INSERT INTO waveform_signatures (asset_id, kind, n_ports, f_min_ghz, f_max_ghz, n_points, n_bins, updated_at) "
        "VALUES (?, 's_param', 2, 1.0, 5.0, 101, 64, '2026-01-01T00:00:00+00:00')",
        (ids[1],),
    )
    store.conn.execute(
        "INSERT INTO waveform_features (asset_id, f_res_ghz, s11_min_db, updated_at) "
        "VALUES (?, 2.4, -22.5, '2026-01-01T00:00:00+00:00')",
        (ids[1],),
    )
    store.commit()
    store.close()

    # Recreate exact v9 table shapes without v10 columns/tables/indexes.
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        DROP INDEX IF EXISTS idx_wf_feat_ports_fres;
        DROP INDEX IF EXISTS idx_hyperedges_tpl_sub;
        DROP INDEX IF EXISTS idx_hyperedges_tpl_band;
        DROP INDEX IF EXISTS idx_hyperedges_tpl_tier;
        DROP TABLE IF EXISTS hyperedges;
        DROP TABLE IF EXISTS assets_fts_vocab;
        ALTER TABLE design_facets DROP COLUMN dimensionless_json;
        ALTER TABLE waveform_features DROP COLUMN n_ports;
        PRAGMA user_version = 9;
        """
    )
    conn.commit()
    conn.close()

    # Re-open through Store: lossless additive migration to v10.
    migrated = Store.open(db_path)
    assert SCHEMA_VERSION == 14
    assert migrated.conn.execute("PRAGMA user_version").fetchone()[0] == 14
    assert migrated.conn.execute("SELECT COUNT(*) FROM assets").fetchone()[0] == 2
    assert migrated.conn.execute("SELECT COUNT(*) FROM asset_vectors").fetchone()[0] == 1
    assert migrated.conn.execute("SELECT COUNT(*) FROM design_facets").fetchone()[0] == 2

    facet_cols = {row[1] for row in migrated.conn.execute("PRAGMA table_info(design_facets)")}
    assert "dimensionless_json" in facet_cols

    wf_cols = {row[1] for row in migrated.conn.execute("PRAGMA table_info(waveform_features)")}
    assert "n_ports" in wf_cols
    backfilled = migrated.conn.execute(
        "SELECT n_ports FROM waveform_features WHERE asset_id = ?", (ids[1],)
    ).fetchone()[0]
    assert backfilled == 2

    tables = {row[0] for row in migrated.conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "hyperedges" in tables
    assert "assets_fts_vocab" in tables

    indexes = {row[0] for row in migrated.conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
    assert {
        "idx_hyperedges_tpl_sub",
        "idx_hyperedges_tpl_band",
        "idx_hyperedges_tpl_tier",
        "idx_wf_feat_ports_fres",
    } <= indexes

    # Idempotent re-open.
    migrated.close()
    again = Store.open(db_path)
    assert again.conn.execute("PRAGMA user_version").fetchone()[0] == 14
    again.close()


# ------------------------------------------- hyperedges, fts_term_df, optimize
def test_hyperedges_fts_vocab_and_optimize(tmp_path: Path) -> None:
    store, ids, _vecs = _make_library(tmp_path, 6)
    with pytest.raises(ValueError, match="edge_id"):
        store.upsert_hyperedge({"template": "wilkinson"})

    store.upsert_hyperedge({
        "edge_id": "e1",
        "template": "wilkinson",
        "substrate": "RO4003C",
        "band_bucket": "2-3GHz",
        "solver": "hfss",
        "fidelity_tier": "hfss",
        "verdict": "PASS",
        "rules": ["R001"],
        "notes": ["n1"],
        "asset_ids": [ids[0]],
        "metrics": {"s11_max_db": -15.2},
    })
    store.upsert_hyperedge({
        "edge_id": "e2",
        "template": "wilkinson",
        "substrate": "RO4003C",
        "band_bucket": "2-3GHz",
        "solver": "fake",
        "fidelity_tier": "fake",
        "verdict": "PASS",
        "rules": [],
        "notes": [],
        "asset_ids": [ids[1]],
        "metrics": {"s11_max_db": -20.0},
    })
    store.upsert_hyperedge({
        "edge_id": "e3",
        "template": "patch",
        "substrate": "FR4",
        "band_bucket": "5-6GHz",
        "solver": "openems",
        "fidelity_tier": "openems",
        "verdict": "FAIL",
        "failure_cluster": "mismatch",
        "rules_json": json.dumps(["R002"]),
        "asset_ids_json": json.dumps([ids[2]]),
    })
    store.commit()

    real_only = store.query_hyperedges(template="wilkinson", substrate="RO4003C")
    assert [row["edge_id"] for row in real_only] == ["e1"]
    assert real_only[0]["rules"] == ["R001"]
    assert real_only[0]["metrics"] == {"s11_max_db": -15.2}

    with_fake = store.query_hyperedges(template="wilkinson", exclude_fake=False)
    assert sorted(row["edge_id"] for row in with_fake) == ["e1", "e2"]

    assert [row["edge_id"] for row in store.query_hyperedges(band_bucket="5-6GHz", verdict="FAIL")] == ["e3"]
    assert [row["edge_id"] for row in store.query_hyperedges(solver="openems", fidelity_tier="openems")] == ["e3"]

    # Update existing edge.
    store.upsert_hyperedge({
        "edge_id": "e1",
        "template": "wilkinson",
        "substrate": "RO4003C",
        "band_bucket": "2-3GHz",
        "solver": "hfss",
        "fidelity_tier": "hfss",
        "verdict": "FAIL",
        "failure_cluster": "narrow_bw",
    })
    assert store.query_hyperedges(template="wilkinson")[0]["verdict"] == "FAIL"

    # fts_term_df handles quoting, casing, chunks, and missing terms (Porter-stemmed tokens in fts5vocab).
    df = store.fts_term_df(['"Wilkinson"', "DIVID", "nonexistent_term_xyz", ""])
    assert df.get("wilkinson") == 6
    assert df.get("divid") == 6
    assert "nonexistent_term_xyz" not in df
    assert store.fts_term_df([]) == {}

    # Large term list triggers chunking (>400).
    many_terms = [f"tok{i}" for i in range(450)] + ["wilkinson"]
    assert store.fts_term_df(many_terms).get("wilkinson") == 6

    # Graceful fallback if vocab table is missing.
    store.conn.execute("DROP TABLE assets_fts_vocab")
    assert store.fts_term_df(["wilkinson"]) == {}

    store.optimize()
    assert store.clear_hyperedges() == 3
    assert store.query_hyperedges(exclude_fake=False) == []
    store.close()


# ----------------------------------------------------------- Int8MmapBackend
def test_int8_mmap_recall_filtering_rebuild_and_corruption(tmp_path: Path) -> None:
    store, ids, vecs = _make_library(tmp_path, 600, seed=101, dim=DIM)
    flat = NumpyFlatBackend(encoder_name=ENCODER, dim=DIM, store=store)
    backend = open_backend("int8-mmap", encoder_name=ENCODER, dim=DIM, home=tmp_path, store=store)
    assert isinstance(backend, Int8MmapBackend)

    probes = _unit_rows(np.random.RandomState(202), 50, DIM)
    recalls = []
    max_score_err = 0.0
    for probe in probes:
        exp_pairs = flat.query(probe.tolist(), 10)
        got_pairs = backend.query(probe.tolist(), 10)
        exp = [aid for aid, _s in exp_pairs]
        got = [aid for aid, _s in got_pairs]
        recalls.append(len(set(got) & set(exp)) / 10.0)
        got_map = dict(got_pairs)
        for aid, es in exp_pairs:
            if aid in got_map:
                max_score_err = max(max_score_err, abs(got_map[aid] - es))
    # Recall@10 across 50 random probes (plus max quantization score error check)
    assert sum(recalls) / len(recalls) >= 0.98
    assert max_score_err < 0.005

    doc_recalls = []
    for i in range(50):
        exp = [aid for aid, _s in flat.query(vecs[i].tolist(), 10)]
        got = [aid for aid, _s in backend.query(vecs[i].tolist(), 10)]
        doc_recalls.append(len(set(got) & set(exp)) / 10.0)
    assert sum(doc_recalls) / len(doc_recalls) >= 0.99

    allowed = set(ids[::3])
    probe = probes[0].tolist()
    exp_f = [aid for aid, _s in flat.query(probe, 10, allowed_ids=allowed)]
    got_f = [aid for aid, _s in backend.query(probe, 10, allowed_ids=allowed)]
    assert len(set(got_f) & set(exp_f)) >= 9
    assert set(got_f) <= allowed
    assert backend.query(probe, 10, allowed_ids=set()) == []

    # Re-open reuses disk mmap files.
    backend.close()
    reopened = open_backend("int8-mmap", encoder_name=ENCODER, dim=DIM, home=tmp_path, store=store)
    assert reopened.health_check()["loaded_from_disk"] is True
    assert reopened.health_check()["count"] == 600
    reopened.close()

    # Corrupt sidecar -> clean full rebuild.
    sidecar = next((tmp_path / "index").glob("*.int8.json"))
    sidecar.write_text("{corrupt json", encoding="utf-8")
    rebuilt = open_backend("int8-mmap", encoder_name=ENCODER, dim=DIM, home=tmp_path, store=store)
    assert rebuilt.health_check()["loaded_from_disk"] is False
    assert rebuilt.health_check()["count"] == 600
    rebuilt.close()

    # Truncate .int8.npy -> clean full rebuild.
    q_file = next((tmp_path / "index").glob("*.int8.npy"))
    raw = q_file.read_bytes()
    q_file.write_bytes(raw[: len(raw) // 2])
    rebuilt2 = open_backend("int8-mmap", encoder_name=ENCODER, dim=DIM, home=tmp_path, store=store)
    assert rebuilt2.health_check()["loaded_from_disk"] is False
    assert rebuilt2.query(vecs[7].tolist(), 1)[0][0] == ids[7]
    rebuilt2.close()

    # Insert via store -> rebuild on open; delete via store -> rebuild on open.
    fid = store.conn.execute("SELECT file_id FROM files LIMIT 1").fetchone()[0]
    new_id = store.add_asset(
        fid,
        AssetDraft(kind="section", title="new vec", text="brand new vector", locator="sNew"),
        connector_id="test",
        connector_version="1",
        content_sha256="doc-new",
    )
    new_vec = _unit_rows(np.random.RandomState(303), 1, DIM)[0]
    store.set_vector(new_id, ENCODER, new_vec.astype(float).tolist())
    store.commit()
    after_add = open_backend("int8-mmap", encoder_name=ENCODER, dim=DIM, home=tmp_path, store=store)
    assert after_add.health_check()["loaded_from_disk"] is False
    assert after_add.health_check()["count"] == 601
    assert after_add.query(new_vec.tolist(), 1)[0][0] == new_id
    after_add.close()

    store.conn.execute("DELETE FROM asset_vectors WHERE asset_id = ?", (new_id,))
    store.commit()
    after_del = open_backend("int8-mmap", encoder_name=ENCODER, dim=DIM, home=tmp_path, store=store)
    assert after_del.health_check()["loaded_from_disk"] is False
    assert after_del.health_check()["count"] == 600
    assert new_id not in [aid for aid, _s in after_del.query(new_vec.tolist(), 20)]
    after_del.close()

    # build_vector_index and invalidate_index manage all quantized artifacts.
    info = build_vector_index(store, ENCODER, "int8-mmap")
    assert info["backend"] == "int8-mmap" and info["count"] == 600
    assert list((tmp_path / "index").glob("*.int8.npy"))
    invalidate_index(store, ENCODER)
    assert not list((tmp_path / "index").glob("*.int8.*"))
    assert not list((tmp_path / "index").glob("*.scales.npy"))
    store.close()


# ------------------------------------------------------- BinaryCoarseBackend
def test_binary_int8_recall_allowed_ids_and_corruption(tmp_path: Path) -> None:
    store, ids, vecs = _make_library(tmp_path, 600, seed=404, dim=DIM)
    flat = NumpyFlatBackend(encoder_name=ENCODER, dim=DIM, store=store)
    backend = open_backend("binary-int8", encoder_name=ENCODER, dim=DIM, home=tmp_path, store=store)
    assert isinstance(backend, BinaryCoarseBackend)

    probes = _unit_rows(np.random.RandomState(505), 20, DIM)
    recalls = []
    for probe in probes:
        exp = [aid for aid, _s in flat.query(probe.tolist(), 10)]
        got = [aid for aid, _s in backend.query(probe.tolist(), 10)]
        recalls.append(len(set(got) & set(exp)) / 10.0)
    assert sum(recalls) / len(recalls) >= 0.98

    allowed = set(ids[1::4])
    probe = probes[1].tolist()
    exp_f = [aid for aid, _s in flat.query(probe, 10, allowed_ids=allowed)]
    got_f = [aid for aid, _s in backend.query(probe, 10, allowed_ids=allowed)]
    assert len(set(got_f) & set(exp_f)) >= 9
    assert set(got_f) <= allowed
    assert backend.query(probe, 10, allowed_ids=set()) == []

    # Re-open from disk succeeds.
    backend.close()
    reopened = open_backend("binary-int8", encoder_name=ENCODER, dim=DIM, home=tmp_path, store=store)
    assert reopened.health_check()["loaded_from_disk"] is True
    assert reopened.health_check()["sidecar"] is True
    assert reopened.query(vecs[5].tolist(), 1)[0][0] == ids[5]
    reopened.close()

    # Corrupt .bin.json -> clean rebuild.
    bin_sidecar = next((tmp_path / "index").glob("*.bin.json"))
    bin_sidecar.write_text("not-json", encoding="utf-8")
    rebuilt = open_backend("binary-int8", encoder_name=ENCODER, dim=DIM, home=tmp_path, store=store)
    assert rebuilt.health_check()["loaded_from_disk"] is False
    assert rebuilt.health_check()["count"] == 600
    assert rebuilt.query(vecs[5].tolist(), 1)[0][0] == ids[5]
    rebuilt.close()

    # Truncate .bin.npy -> clean rebuild.
    bin_file = next((tmp_path / "index").glob("*.bin.npy"))
    raw = bin_file.read_bytes()
    bin_file.write_bytes(raw[: len(raw) // 2])
    rebuilt2 = open_backend("binary-int8", encoder_name=ENCODER, dim=DIM, home=tmp_path, store=store)
    assert rebuilt2.health_check()["loaded_from_disk"] is False
    assert rebuilt2.query(vecs[5].tolist(), 1)[0][0] == ids[5]
    rebuilt2.close()

    # invalidate_index clears binary sidecars and arrays too.
    invalidate_index(store, ENCODER)
    assert not list((tmp_path / "index").glob("*.bin.*"))
    store.close()


def test_auto_selects_exact_flat_below_threshold_and_int8_above(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert AUTO_QUANT_MIN == 200_000
    store, _ids, _vecs = _make_library(tmp_path, 40, seed=707, dim=32)
    flat_be = open_backend("", encoder_name=ENCODER, dim=32, home=tmp_path, store=store)
    assert isinstance(flat_be, vi.NumpyFlatBackend)
    flat_be.close()

    monkeypatch.setattr(vi, "AUTO_EXACT_MAX", 20)
    monkeypatch.setattr(vi, "_AUTO_ORDER", ())
    quant_be = open_backend("", encoder_name=ENCODER, dim=32, home=tmp_path, store=store)
    assert isinstance(quant_be, Int8MmapBackend)
    quant_be.close()
    store.close()
