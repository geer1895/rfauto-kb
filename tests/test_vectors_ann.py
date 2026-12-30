"""Tests for the vector index backends: selection, agreement with the exact
scan, stamp-driven rebuilds, the allowed_ids routing rules, and file round trips."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

import design_kb.vector_index as vi
from design_kb.contracts import AssetDraft, FileRecord
from design_kb.store import Store
from design_kb.vector_index import (
    NumpyFlatBackend,
    ids_xor,
    index_dir,
    open_backend,
    safe_encoder_name,
)
from design_kb.vectors import TokenHashingEncoder, embed, vector_rank

DIM = 16
ENCODER_NAME = "test-encoder-16-v1"
ENCODER_B = "test:encoder B v2"


class _StubEncoder:
    """A stand-in encoder: fixed dimension, deterministic probe per text."""

    def __init__(self, name: str = ENCODER_NAME, dim: int = DIM) -> None:
        self.name = name
        self.dim = dim

    def _one(self, text: str) -> list[float]:
        digest = text.encode("utf-8")
        seed = int.from_bytes(digest[:8].ljust(8, b"\0"), "little")
        rng = np.random.RandomState(seed % (2**31))
        return rng.rand(self.dim).astype(np.float32).tolist()

    def encode(self, texts: list[str]) -> list[list[float]]:
        return [self._one(t) for t in texts]

    def encode_queries(self, texts: list[str]) -> list[list[float]]:
        return self.encode(texts)

    def encode_passages(self, texts: list[str]) -> list[list[float]]:
        return self.encode(texts)


def _unit_rows(rng: np.random.RandomState, n: int, dim: int, clusters: int = 0) -> np.ndarray:
    """Unit float32 rows: spread at random, or drawn tightly around cluster centers."""
    if clusters:
        centers = rng.randn(clusters, dim).astype(np.float32)
        rows = centers[rng.randint(clusters, size=n)].copy()
        rows += 0.05 * rng.randn(n, dim).astype(np.float32)
    else:
        rows = rng.randn(n, dim).astype(np.float32)
    return (rows / np.linalg.norm(rows, axis=1, keepdims=True)).astype(np.float32)


def _library(tmp_path: Path, n: int, *, seed: int = 7, name: str = ENCODER_NAME, dim: int = DIM,
             clustered: bool = False) -> tuple[Store, list[str], np.ndarray]:
    """A synthetic library: one file, ``n`` section assets, one vector each."""
    store = Store.open(tmp_path / "dkb.sqlite3")
    store.upsert_root("r", "r", str(tmp_path), False, {})
    record = FileRecord(path=tmp_path / "doc.md", rel_path="doc.md", name="doc.md", ext="md",
                        size=1, mtime_ns=1, content_sha256="0" * 64, root_id="r", root_path=tmp_path)
    file_id = store.upsert_file(record)
    drafts = [
        AssetDraft(kind="section", title=f"passage {i}", text=f"passage {i} body", locator=f"p{i}")
        for i in range(n)
    ]
    ids = store.replace_assets(file_id, drafts, content_sha256="doc", connector_id="test", connector_version="1")
    rng = np.random.RandomState(seed)
    vecs = _unit_rows(rng, n, dim, clusters=6 if clustered else 0)
    for asset_id, vec in zip(ids, vecs, strict=True):
        store.set_vector(asset_id, name, vec.astype(float).tolist())
    store.commit()
    return store, ids, vecs


def _expected_rank(store: Store, probe: list[float], k: int, allowed: set[str] | None = None) -> list[tuple[str, float]]:
    """The exact answer, computed straight from the table the way the flat scan does."""
    mids, mat = store.vector_matrix(ENCODER_NAME)
    scores = mat @ np.asarray(probe, dtype=np.float32)
    pairs = [
        (aid, round(float(score), 4))
        for aid, score in zip(mids, scores, strict=True)
        if float(score) > 0.0 and (allowed is None or aid in allowed)
    ]
    pairs.sort(key=lambda item: -item[1])
    return pairs[:k]


def _ids_of(pairs: list[tuple[str, float]]) -> list[str]:
    return [asset_id for asset_id, _sim in pairs]


def file_id_of(store: Store) -> str:
    return store.conn.execute("SELECT file_id FROM files LIMIT 1").fetchone()[0]


class _FixedProbeEncoder:
    """Returns one fixed probe vector, so a known id can be chased through a rank."""

    def __init__(self, inner: _StubEncoder, probe: list[float]) -> None:
        self.name = inner.name
        self.dim = inner.dim
        self._probe = probe

    def encode(self, texts: list[str]) -> list[list[float]]:
        return [list(self._probe) for _ in texts]

    encode_queries = encode
    encode_passages = encode


def _skip_without(spec: str) -> None:
    pytest.importorskip("usearch" if spec == "usearch" else "sqlite_vec")


# ------------------------------------------------------------------ selection
def test_auto_backend_falls_back_to_flat_without_extras(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store, _ids, _vecs = _library(tmp_path, 10)
    monkeypatch.setattr(vi, "_find_spec", lambda name: None)
    backend = vi.open_backend("", encoder_name=ENCODER_NAME, dim=DIM, home=tmp_path, store=store)
    assert isinstance(backend, NumpyFlatBackend)
    # The flat backend answers from the table, exactly: its best hit is a self-match.
    probe = _unit_rows(np.random.RandomState(0), 1, DIM)[0].tolist()
    hits = backend.query(probe, 3)
    assert [asset_id for asset_id, _sim in hits] == _ids_of(_expected_rank(store, probe, 3))


def test_auto_keeps_the_exact_scan_until_the_index_is_large(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store, ids, _vecs = _library(tmp_path, 10)
    # Both extras are installed here, and a small library still gets the exact scan: measured on a
    # real library, the graph was barely faster and missed part of the top ten.
    backend = vi.open_backend("", encoder_name=ENCODER_NAME, dim=DIM, home=tmp_path, store=store)
    assert isinstance(backend, NumpyFlatBackend) and not (tmp_path / "index").exists()
    probe = _unit_rows(np.random.RandomState(1), 1, DIM)[0].tolist()
    assert [asset_id for asset_id, _sim in backend.query(probe, 3)] == _ids_of(_expected_rank(store, probe, 3))

    # Past the threshold: usearch first, sqlite-vec where usearch is missing.
    monkeypatch.setattr(vi, "AUTO_EXACT_MAX", len(ids) - 1)
    real = vi._find_spec

    def only_sqlite(name: str) -> object:
        return real(name) if name == "sqlite_vec" else None

    monkeypatch.setattr(vi, "_find_spec", only_sqlite)
    backend = vi.open_backend("", encoder_name=ENCODER_NAME, dim=DIM, home=tmp_path, store=store)
    assert isinstance(backend, vi.SqliteVecBackend)
    backend.close()

    monkeypatch.setattr(vi, "_find_spec", real)
    backend = vi.open_backend("", encoder_name=ENCODER_NAME, dim=DIM, home=tmp_path, store=store)
    assert isinstance(backend, vi.USearchHnswBackend)
    backend.close()
    # An explicit name is honoured at any size, and without a store auto has nothing to count.
    assert isinstance(vi.open_backend("usearch", encoder_name=ENCODER_NAME, dim=DIM, home=tmp_path, store=store),
                      vi.USearchHnswBackend)
    assert isinstance(vi.open_backend("", encoder_name=ENCODER_NAME, dim=DIM, home=tmp_path, store=None),
                      NumpyFlatBackend)


def test_explicit_backend_without_extra_names_the_extra(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _store, _ids, _vecs = _library(tmp_path, 5)
    monkeypatch.setattr(vi, "_find_spec", lambda name: None)
    for spec in ("usearch", "sqlite-vec"):
        with pytest.raises(ImportError, match=r"\.\[ann\]") as excinfo:
            vi.open_backend(spec, encoder_name=ENCODER_NAME, dim=DIM, home=tmp_path, store=None)
        assert "pip install -e" in str(excinfo.value)
    with pytest.raises(ValueError, match="unknown vector_index"):
        vi.open_backend("hyperbole", encoder_name=ENCODER_NAME, dim=DIM, home=tmp_path, store=None)


def test_a_transient_store_has_no_backend(tmp_path: Path) -> None:
    store = Store.open(":memory:")
    assert vi.cached_backend(store, "", encoder_name=ENCODER_NAME, dim=DIM) is None
    store.close()


# ---------------------------------------------------- agreement with the flat scan
@pytest.mark.parametrize("spec", ["usearch", "sqlite-vec"])
def test_query_agrees_with_flat_on_random_vectors(spec: str, tmp_path: Path) -> None:
    _skip_without(spec)
    store, ids, vecs = _library(tmp_path, 300, seed=11)
    flat = NumpyFlatBackend(encoder_name=ENCODER_NAME, dim=DIM, store=store)
    backend = open_backend(spec, encoder_name=ENCODER_NAME, dim=DIM, home=tmp_path, store=store)
    probes = _unit_rows(np.random.RandomState(5), 20, DIM)
    recalls = []
    for probe in probes:
        expected = _ids_of(flat.query(probe.tolist(), 10))
        # The way vector_rank asks: more candidates than k, truncated afterwards.
        got = _ids_of(backend.query(probe.tolist(), 64)[:10])
        recalls.append(len(set(got) & set(expected)) / 10)
        if spec == "sqlite-vec":
            assert sorted(got) == sorted(expected)  # exact backend: the same ten
        by_id = dict(backend.query(probe.tolist(), 64))
        for asset_id, sim in flat.query(probe.tolist(), 10)[:5]:
            if asset_id in by_id:
                assert abs(by_id[asset_id] - sim) <= 0.01
    # Uniform random 16-dim rows are the hard case for a graph index: distances
    # concentrate, so the true 8th and the true 15th neighbour are near-ties.
    # The recall gate that matters is measured on real data in the benchmark.
    assert min(recalls) >= 0.6 and sum(recalls) / len(recalls) >= 0.9
    assert json.dumps(backend.health_check())  # JSON-safe
    backend.close()


@pytest.mark.parametrize("spec", ["usearch", "sqlite-vec"])
def test_query_agrees_with_flat_on_clustered_vectors(spec: str, tmp_path: Path) -> None:
    _skip_without(spec)
    store, ids, vecs = _library(tmp_path, 240, seed=13, clustered=True)
    flat = NumpyFlatBackend(encoder_name=ENCODER_NAME, dim=DIM, store=store)
    backend = open_backend(spec, encoder_name=ENCODER_NAME, dim=DIM, home=tmp_path, store=store)
    # A member is near-equidistant to all 40 rows of its own cluster, so the
    # exact top-8 within the cluster is mostly tie order. What must agree is
    # which cluster the neighbours come from, and the similarity values.
    rng = np.random.RandomState(9)
    probes = []
    for row in vecs[::40][:6]:
        probe = row + 0.05 * rng.randn(DIM).astype(np.float32)
        probes.append((probe / np.linalg.norm(probe)).astype(np.float32))
    for probe in probes:
        sims = vecs @ probe
        own = {asset_id for asset_id, sim in zip(ids, sims, strict=False) if sim > 0.9}
        assert len(own) >= 20  # the probe really sits inside one cluster
        got = backend.query(probe.tolist(), 8)
        flat_hits = flat.query(probe.tolist(), 8)
        assert len({asset_id for asset_id, _sim in got} & own) >= 7
        assert len({asset_id for asset_id, _sim in flat_hits} & own) == 8
        flat_by_id = dict(flat_hits)
        for asset_id, sim in got:
            if asset_id in flat_by_id:
                assert abs(sim - flat_by_id[asset_id]) <= 0.01
    if spec == "sqlite-vec":
        for probe in probes:  # exact backend: the same ids, order included
            assert _ids_of(backend.query(probe.tolist(), 8)) == _ids_of(flat.query(probe.tolist(), 8))
    backend.close()


@pytest.mark.parametrize("spec", ["usearch", "sqlite-vec"])
def test_upsert_and_delete_stay_in_agreement_with_flat(spec: str, tmp_path: Path) -> None:
    _skip_without(spec)
    store, ids, vecs = _library(tmp_path, 120, seed=17)
    backend = open_backend(spec, encoder_name=ENCODER_NAME, dim=DIM, home=tmp_path / "detached", store=None)
    flat = NumpyFlatBackend(encoder_name=ENCODER_NAME, dim=DIM, ids=list(ids[:100]), matrix=vecs[:100])
    backend.rebuild(list(ids[:100]), vecs[:100])
    probe = vecs[0].tolist()
    assert set(_ids_of(backend.query(probe, 5))) & set(_ids_of(flat.query(probe, 5)))
    # Upsert the rest; both the backend and the flat stand-in see all 120 now.
    backend.upsert(list(ids[100:]), vecs[100:])
    flat.upsert(list(ids[100:]), vecs[100:])
    got = set(_ids_of(backend.query(probe, 10)))
    assert len(got & set(_ids_of(flat.query(probe, 10)))) >= 9
    # Delete a tenth; a deleted id is never returned again.
    gone = list(ids[10:20])
    backend.delete(gone)
    flat.delete(gone)
    for probe in (_unit_rows(np.random.RandomState(3), 10, DIM)).tolist():
        assert not set(_ids_of(backend.query(probe, 120))) & set(gone)
    assert backend.health_check()["count"] == 110
    backend.close()


# --------------------------------------------------------------- stale and broken
def test_stamp_detects_one_missing_or_extra_vector() -> None:
    base = ids_xor(["a", "b", "c"])
    assert ids_xor(["a", "b"]) != base  # one missing
    assert ids_xor(["a", "b", "c", "d"]) != base  # one extra
    assert ids_xor(["a", "b", "d"]) != base  # same count, different id
    assert ids_xor(["c", "b", "a"]) == base  # order does not matter


@pytest.mark.parametrize("spec", ["usearch", "sqlite-vec"])
def test_a_vector_added_after_build_is_rebuilt_on_open(spec: str, tmp_path: Path) -> None:
    _skip_without(spec)
    store, ids, _vecs = _library(tmp_path, 50)
    open_backend(spec, encoder_name=ENCODER_NAME, dim=DIM, home=tmp_path, store=store).close()
    fresh = AssetDraft(kind="section", title="the newcomer", text="the newcomer body", locator="pNew")
    new_id = store.add_asset(file_id_of(store), fresh,
                             connector_id="test", connector_version="1", content_sha256="doc")
    store.set_vector(new_id, ENCODER_NAME, _unit_rows(np.random.RandomState(4), 1, DIM)[0].tolist())
    store.commit()
    backend = open_backend(spec, encoder_name=ENCODER_NAME, dim=DIM, home=tmp_path, store=store)
    assert backend.health_check()["loaded_from_disk"] is False  # rebuilt, not trusted
    assert backend.health_check()["count"] == 51
    probe = _StubEncoder()._one("irrelevant")  # the backend does not care where probes come from
    found = _ids_of(backend.query(probe, 60))
    assert new_id in found and all(asset_id in set(ids) | {new_id} for asset_id in found)
    backend.close()


@pytest.mark.parametrize("spec,ext", [("usearch", ".usearch"), ("sqlite-vec", ".sqlite")])
def test_truncated_and_corrupt_index_files_are_rebuilt(spec: str, ext: str, tmp_path: Path) -> None:
    _skip_without(spec)
    store, ids, vecs = _library(tmp_path, 60)
    open_backend(spec, encoder_name=ENCODER_NAME, dim=DIM, home=tmp_path, store=store).close()
    index_file = next((tmp_path / "index").glob(f"*{ext}"))

    raw = index_file.read_bytes()
    index_file.write_bytes(raw[: max(len(raw) // 3, 16)])  # truncated mid-write
    backend = open_backend(spec, encoder_name=ENCODER_NAME, dim=DIM, home=tmp_path, store=store)
    assert backend.health_check()["loaded_from_disk"] is False
    assert ids[3] in _ids_of(backend.query(vecs[3].tolist(), 10))
    backend.close()

    index_file.write_bytes(b"this is not any index format" * 64)  # overwritten with garbage
    backend = open_backend(spec, encoder_name=ENCODER_NAME, dim=DIM, home=tmp_path, store=store)
    assert backend.health_check()["count"] == 60
    assert ids[3] in _ids_of(backend.query(vecs[3].tolist(), 10))
    backend.close()


def test_wrong_dimension_sidecar_is_rebuilt(tmp_path: Path) -> None:
    pytest.importorskip("usearch")
    store, _ids, vecs = _library(tmp_path, 30)
    open_backend("usearch", encoder_name=ENCODER_NAME, dim=DIM, home=tmp_path, store=store).close()
    sidecar = index_dir(tmp_path) / f"{safe_encoder_name(ENCODER_NAME)}.json"
    payload = json.loads(sidecar.read_text(encoding="utf-8"))
    payload["dim"] = 999
    sidecar.write_text(json.dumps(payload), encoding="utf-8")
    backend = open_backend("usearch", encoder_name=ENCODER_NAME, dim=DIM, home=tmp_path, store=store)
    assert backend.health_check()["loaded_from_disk"] is False
    assert backend.health_check()["dim"] == DIM
    assert backend.query(vecs[0].tolist(), 3)
    backend.close()


def test_a_deleted_vector_is_not_served_after_reopen(tmp_path: Path) -> None:
    pytest.importorskip("usearch")
    store, ids, vecs = _library(tmp_path, 40)
    open_backend("usearch", encoder_name=ENCODER_NAME, dim=DIM, home=tmp_path, store=store).close()
    store.conn.execute("DELETE FROM asset_vectors WHERE asset_id = ?", (ids[5],))
    store.commit()
    backend = open_backend("usearch", encoder_name=ENCODER_NAME, dim=DIM, home=tmp_path, store=store)
    assert backend.health_check()["count"] == 39
    for probe in _unit_rows(np.random.RandomState(8), 12, DIM).tolist():
        assert ids[5] not in _ids_of(backend.query(probe, 40))
    backend.close()


# ------------------------------------------------------------------ allowed_ids
def test_small_allowed_ids_are_ranked_exactly(tmp_path: Path) -> None:
    store, ids, _vecs = _library(tmp_path, 200)
    enc = _StubEncoder()
    probe = enc.encode_queries(["probe one"])[0]
    allowed = set(ids[::4])  # 50 ids: under the exact-scan bound
    ranked = vector_rank(store, enc, "probe one", k=10, allowed_ids=allowed)
    expected = _expected_rank(store, probe, 10, allowed)
    assert _ids_of(ranked) == _ids_of(expected)
    for (got_id, got_sim), (want_id, want_sim) in zip(ranked, expected, strict=True):
        assert got_id == want_id and abs(got_sim - want_sim) <= 0.0002
    # Ids that are not in the index are ignored, not errors.
    assert vector_rank(store, enc, "probe one", k=10, allowed_ids=allowed | {"ghost", "phantom"}) == ranked
    assert vector_rank(store, enc, "probe one", k=10, allowed_ids=set()) == []


def test_large_allowed_ids_go_through_the_index(tmp_path: Path) -> None:
    pytest.importorskip("usearch")
    store, ids, _vecs = _library(tmp_path, 400)
    enc = _StubEncoder()
    probe = enc.encode_queries(["probe two"])[0]
    allowed = set(ids[:300])  # far above the exact-scan bound: the index is filtered instead
    ranked = vector_rank(store, enc, "probe two", k=10, allowed_ids=allowed)
    expected = _ids_of(_expected_rank(store, probe, 10, allowed))
    overlap = len(set(_ids_of(ranked)) & set(expected))
    assert overlap >= 8, f"recall@10 within the filter fell to {overlap}/10"
    assert set(_ids_of(ranked)) <= allowed


def test_tiny_index_thresholds(tmp_path: Path) -> None:
    store, ids, _vecs = _library(tmp_path, 30)
    enc = _StubEncoder()
    # Almost everything allowed on a small index still scans exactly (floor of 64).
    probe = enc.encode_queries(["probe three"])[0]
    ranked = vector_rank(store, enc, "probe three", k=5, allowed_ids=set(ids))
    assert _ids_of(ranked) == _ids_of(_expected_rank(store, probe, 5, set(ids)))


# ---------------------------------------------------------------- file round trip
@pytest.mark.parametrize("spec", ["usearch", "sqlite-vec"])
def test_file_round_trip_is_deterministic_across_opens(spec: str, tmp_path: Path) -> None:
    _skip_without(spec)
    store, ids, vecs = _library(tmp_path, 80)
    home = tmp_path / "round"
    first = open_backend(spec, encoder_name=ENCODER_NAME, dim=DIM, home=home, store=None)
    first.rebuild(list(ids), vecs)
    first.close()
    second = open_backend(spec, encoder_name=ENCODER_NAME, dim=DIM, home=home, store=None)
    third = open_backend(spec, encoder_name=ENCODER_NAME, dim=DIM, home=home, store=None)
    assert second.health_check()["loaded_from_disk"] is True
    probe = vecs[0].tolist()
    assert second.query(probe, 5) == third.query(probe, 5)
    assert second.query(probe, 5)[0][0] == ids[0]
    second.close()
    third.close()


def test_two_encoders_never_share_an_index(tmp_path: Path) -> None:
    pytest.importorskip("usearch")
    store, ids, vecs = _library(tmp_path, 40)
    rng = np.random.RandomState(3)
    vecs_b = _unit_rows(rng, 40, 8)
    for asset_id, vec in zip(ids, vecs_b, strict=True):
        store.set_vector(asset_id, ENCODER_B, vec.astype(float).tolist())
    store.commit()
    a = open_backend("usearch", encoder_name=ENCODER_NAME, dim=DIM, home=tmp_path, store=store)
    b = open_backend("usearch", encoder_name=ENCODER_B, dim=8, home=tmp_path, store=store)
    ha, hb = a.health_check(), b.health_check()
    assert ha["index_file"] != hb["index_file"]
    assert ha["count"] == 40 and hb["count"] == 40 and hb["dim"] == 8
    # Names that only differ by separator still land in different files.
    assert vi.safe_encoder_name("onnx:bge-m3") != vi.safe_encoder_name("onnx_bge_m3")
    a.close()
    b.close()


# ------------------------------------------------------------------ vector_rank
def test_vector_rank_without_extras_is_exact(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store, _ids, _vecs = _library(tmp_path, 120)
    enc = _StubEncoder()
    monkeypatch.setattr(vi, "_find_spec", lambda name: None)
    probe = enc.encode_queries(["probe four"])[0]
    ranked = vector_rank(store, enc, "probe four", k=6)
    expected = _expected_rank(store, probe, 6)
    assert _ids_of(ranked) == _ids_of(expected)
    assert [sim for _aid, sim in ranked] == [sim for _aid, sim in expected]


def test_vector_rank_with_flat_spec_is_exact_even_with_extras(tmp_path: Path) -> None:
    store, _ids, _vecs = _library(tmp_path, 120)
    (tmp_path / "dkb.toml").write_text('[models]\nvector_index = "flat"\n', encoding="utf-8")
    enc = _StubEncoder()
    probe = enc.encode_queries(["probe five"])[0]
    ranked = vector_rank(store, enc, "probe five", k=6)
    assert _ids_of(ranked) == _ids_of(_expected_rank(store, probe, 6))
    assert not (tmp_path / "index").exists()  # flat writes nothing


def test_vector_rank_auto_stays_exact_at_this_size_and_uses_an_index_when_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("usearch")
    store, ids, vecs = _library(tmp_path, 250)
    enc = _StubEncoder()
    expected = _ids_of(_expected_rank(store, enc.encode_queries(["probe six"])[0], 5))
    # Auto: exact, and no index file is written, although the extra is installed.
    assert _ids_of(vector_rank(store, enc, "probe six", k=5)) == expected
    assert not (tmp_path / "index").exists()
    # Past the auto threshold, or by explicit choice, the graph answers: close to the exact top five.
    # (A warm backend is kept while the table does not change, as after an embed; drop it here.)
    monkeypatch.setattr(vi, "AUTO_EXACT_MAX", 100)
    vi.invalidate_index(store, enc.name)
    ranked = vector_rank(store, enc, "probe six", k=5)
    assert (tmp_path / "index").is_dir() and list((tmp_path / "index").glob("*.usearch"))
    assert len(set(_ids_of(ranked)) & set(expected)) >= 4
    assert ranked[0][1] <= 1.0 and ranked[0][0] in set(ids)


def test_vector_rank_with_no_vectors_is_empty(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "dkb.sqlite3")
    enc = _StubEncoder()
    assert vector_rank(store, enc, "anything", k=5) == []


def test_the_cache_gate_rebuilds_after_a_table_change(tmp_path: Path) -> None:
    pytest.importorskip("usearch")
    store, ids, _vecs = _library(tmp_path, 100)
    enc = _StubEncoder()
    vector_rank(store, enc, "probe seven", k=5)  # warms the cached backend
    late = AssetDraft(kind="section", title="late arrival", text="late arrival body", locator="pLate")
    late_id = store.add_asset(file_id_of(store), late, connector_id="test", connector_version="1",
                              content_sha256="doc")
    rng = np.random.RandomState(21)
    probe = rng.randn(DIM).astype(np.float32)
    probe = (probe / np.linalg.norm(probe)).tolist()
    store.set_vector(late_id, ENCODER_NAME, probe)
    store.commit()
    ranked = vector_rank(store, _FixedProbeEncoder(enc, probe), "fixed", k=100)
    assert late_id in _ids_of(ranked)


def test_embed_invalidates_the_sidecar(tmp_path: Path) -> None:
    pytest.importorskip("usearch")
    # The graph by explicit choice: at this size auto would keep the exact scan and write nothing.
    (tmp_path / "dkb.toml").write_text('[models]\nvector_index = "usearch"\n', encoding="utf-8")
    store = Store.open(tmp_path / "dkb.sqlite3")
    store.upsert_root("r", "r", str(tmp_path), False, {})
    record = FileRecord(path=tmp_path / "doc.md", rel_path="doc.md", name="doc.md", ext="md",
                        size=1, mtime_ns=1, content_sha256="0" * 64, root_id="r", root_path=tmp_path)
    file_id = store.upsert_file(record)
    drafts = [AssetDraft(kind="section", title=f"w {i}", text=f"wilkinson divider {i}", locator=f"p{i}")
              for i in range(6)]
    store.replace_assets(file_id, drafts, content_sha256="doc", connector_id="test", connector_version="1")
    store.commit()
    enc = TokenHashingEncoder()
    assert embed(store, enc, ["section"]) == 6
    assert vector_rank(store, enc, "wilkinson divider", k=3)  # builds the index
    assert (index_dir(tmp_path) / f"{safe_encoder_name(enc.name)}.json").is_file()
    more = [AssetDraft(kind="section", title=f"w new {i}", text=f"wilkinson divider extra {i}", locator=f"q{i}")
            for i in range(3)]
    for draft in more:
        store.add_asset(file_id, draft, connector_id="test", connector_version="1", content_sha256="doc2")
    store.commit()
    assert embed(store, enc, ["section"]) == 3
    assert not (index_dir(tmp_path) / f"{safe_encoder_name(enc.name)}.json").exists()  # lazily invalidated
    ranked = vector_rank(store, enc, "wilkinson divider extra", k=10)
    assert any((store.get_asset(asset_id) or {}).get("title", "").startswith("w new")
               for asset_id, _sim in ranked)
    store.close()


def test_c4_usearch_non_ascii_chinese_path_uses_buffer_io(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C4 regression: USearchHnswBackend works on Chinese/non-ASCII paths without C++ path I/O."""
    usearch_idx = pytest.importorskip("usearch.index")
    cn_home = tmp_path / "知识库_中文测试_设计"
    cn_home.mkdir()
    (cn_home / "dkb.toml").write_text('[models]\nvector_index = "usearch"\n', encoding="utf-8")

    # Simulate CP936/non-UTF-8 Windows rejecting non-ASCII paths in usearch's C++ path APIs.
    orig_save = usearch_idx.Index.save
    orig_load = usearch_idx.Index.load
    orig_view = usearch_idx.Index.view

    def _reject_non_ascii_path(target: object) -> None:
        if isinstance(target, (str, Path)) and not str(target).isascii():
            raise RuntimeError(f"simulated CP936 failure for non-ASCII path: {target}")

    def guarded_save(self, path_or_buffer=None, progress=None):
        _reject_non_ascii_path(path_or_buffer)
        return orig_save(self, path_or_buffer, progress)

    def guarded_load(self, path_or_buffer=None, progress=None):
        _reject_non_ascii_path(path_or_buffer)
        return orig_load(self, path_or_buffer, progress)

    def guarded_view(self, path_or_buffer=None, progress=None):
        _reject_non_ascii_path(path_or_buffer)
        return orig_view(self, path_or_buffer, progress)

    monkeypatch.setattr(usearch_idx.Index, "save", guarded_save)
    monkeypatch.setattr(usearch_idx.Index, "load", guarded_load)
    monkeypatch.setattr(usearch_idx.Index, "view", guarded_view)

    store, ids, vecs = _library(cn_home, 40, seed=42)
    # Build and persist under Chinese path.
    be = open_backend("usearch", encoder_name=ENCODER_NAME, dim=DIM, home=cn_home, store=store)
    assert be.health_check()["count"] == 40
    be.close()

    # Reopen via mmap view under Chinese path.
    be2 = open_backend("usearch", encoder_name=ENCODER_NAME, dim=DIM, home=cn_home, store=store)
    assert be2.health_check()["loaded_from_disk"] is True
    assert be2.query(vecs[0].tolist(), 3)[0][0] == ids[0]

    # Mutate (triggers _ensure_writable -> buffer load, then save on close) under Chinese path.
    be2.delete([ids[0]])
    be2.upsert([ids[0]], [vecs[0]])
    be2.close()

    # Reopen again and verify persisted graph matches.
    be3 = open_backend("usearch", encoder_name=ENCODER_NAME, dim=DIM, home=cn_home, store=store)
    assert be3.health_check()["loaded_from_disk"] is True
    assert be3.query(vecs[0].tolist(), 3)[0][0] == ids[0]
    be3.close()
    store.close()


def test_c4_dkb_embed_chinese_home_persists_and_reloads(tmp_path: Path) -> None:
    """C4 end-to-end: `dkb embed` + `dkb rebuild-index --backend usearch` in a Chinese --home."""
    pytest.importorskip("usearch")
    from typer.testing import CliRunner

    from design_kb.cli import app

    cn_home = tmp_path / "中文库_embed测试"
    cn_docs = tmp_path / "文档_射频资料"
    cn_home.mkdir()
    cn_docs.mkdir()
    (cn_docs / "filter.md").write_text(
        "# Microstrip Filter\n\nCoupled-line bandpass filter on RO4350B at 5.8 GHz.\n",
        encoding="utf-8",
    )
    runner = CliRunner()
    assert runner.invoke(app, ["--home", str(cn_home), "init"]).exit_code == 0
    assert runner.invoke(app, ["--home", str(cn_home), "root", "add", "rf", str(cn_docs)]).exit_code == 0
    (cn_home / "dkb.toml").write_text(
        (cn_home / "dkb.toml").read_text(encoding="utf-8") + '\n[models]\nvector_index = "usearch"\n',
        encoding="utf-8",
    )
    r_scan = runner.invoke(app, ["--home", str(cn_home), "scan", "--json"])
    assert r_scan.exit_code == 0, r_scan.output
    r_embed = runner.invoke(app, ["--home", str(cn_home), "embed", "--json"])
    assert r_embed.exit_code == 0, r_embed.output
    r_build = runner.invoke(app, ["--home", str(cn_home), "rebuild-index", "--backend", "usearch", "--json"])
    assert r_build.exit_code == 0, r_build.output
    payload = json.loads(r_build.stdout)
    assert payload["backend"] == "usearch"
    assert payload["count"] >= 1
    assert list((cn_home / "index").glob("*.usearch"))

    # Reopen store and verify vector_rank loads persisted index cleanly.
    store = Store.open(cn_home / "dkb.sqlite3")
    try:
        hits = vector_rank(store, TokenHashingEncoder(), "bandpass filter RO4350B", k=3)
        assert hits
    finally:
        store.close()
