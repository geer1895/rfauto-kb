"""Regression tests for Wave 8A fixes (schema v9, pipeline, plugins, readers, connectors)."""

from __future__ import annotations

import json
import sqlite3
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest

from design_kb.config import LibraryConfig, RootConfig
from design_kb.connectors import default_registry
from design_kb.connectors.ansys import _copy, _parse_aedt_text
from design_kb.connectors.cst import CstConnector
from design_kb.connectors.markup import _is_icon
from design_kb.connectors.netlist import _LIBERTY, _strip_leading_block_comments
from design_kb.connectors.pdf import PdfConnector
from design_kb.connectors.rfauto_point import _point_record
from design_kb.contracts import AssetDraft, ExtractContext, FileRecord, Level
from design_kb.dataset_export import _gather_rows
from design_kb.graph import REL_REFUTED_BY, REL_VALIDATED_BY
from design_kb.graph import build as build_graph
from design_kb.on_demand import acquire_ansys_lock, release_ansys_lock
from design_kb.pipeline import Ingestor
from design_kb.plugins.rfauto import RfAutoKbHook
from design_kb.readers.sparams_csv import read_sparams_csv, summarize_sparams_csv
from design_kb.readers.touchstone import read_touchstone
from design_kb.review import approve, request_extraction
from design_kb.store import SCHEMA_VERSION, Store, extract_design_facet
from design_kb.watch import root_snapshot


# ------------------------------------------------------------------ schema v9
def test_schema_v9_migration_and_auto_facets(tmp_path: Path) -> None:
    db = tmp_path / "legacy.sqlite3"
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute(
        "CREATE TABLE roots (id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, path TEXT NOT NULL, "
        "nda INTEGER NOT NULL DEFAULT 0, options_json TEXT NOT NULL DEFAULT '{}', added_at TEXT NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE files (file_id TEXT PRIMARY KEY, root_id TEXT NOT NULL, rel_path TEXT NOT NULL, "
        "name TEXT NOT NULL, ext TEXT NOT NULL, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, "
        "content_sha256 TEXT, container TEXT, depth INTEGER NOT NULL DEFAULT 0, connector_id TEXT, "
        "connector_version TEXT, level INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL, "
        "n_assets INTEGER NOT NULL DEFAULT 0, error TEXT, scanned_at TEXT NOT NULL, extracted_at TEXT, "
        "claimed_by TEXT, claims_json TEXT, UNIQUE (root_id, rel_path))"
    )
    conn.execute(
        "CREATE TABLE assets (asset_id TEXT PRIMARY KEY, kind TEXT NOT NULL, title TEXT NOT NULL, "
        "text TEXT NOT NULL DEFAULT '', fields_json TEXT NOT NULL DEFAULT '{}', "
        "tags_json TEXT NOT NULL DEFAULT '[]', locator TEXT NOT NULL DEFAULT '', "
        "level INTEGER NOT NULL, method TEXT NOT NULL, evidence_json TEXT NOT NULL DEFAULT '{}', "
        "created_at TEXT NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE file_assets (file_id TEXT NOT NULL, asset_id TEXT NOT NULL, "
        "ordinal INTEGER NOT NULL, parent_asset_id TEXT, PRIMARY KEY (file_id, asset_id, ordinal))"
    )
    conn.execute(
        "CREATE TABLE design_notes (note_id TEXT PRIMARY KEY, scope_template TEXT NOT NULL DEFAULT '', "
        "scope_band TEXT NOT NULL DEFAULT '', claim TEXT NOT NULL, status TEXT NOT NULL, "
        "origin TEXT NOT NULL, model TEXT NOT NULL DEFAULT '', valid_at TEXT NOT NULL, "
        "invalid_at TEXT, reason TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, "
        "updated_at TEXT NOT NULL)"
    )
    conn.execute(
        "INSERT INTO assets VALUES (?, 'design_run', 'Wilkinson run', '', ?, '[]', 'run', 1, "
        "'deterministic', '{}', '2026-01-01T00:00:00+00:00')",
        (
            "run_a1",
            json.dumps({
                "template_family": "wilkinson_power_divider",
                "run_id": "r1",
                "channel": "hfss",
                "band_ghz": [2.0, 3.0],
                "substrate": "Rogers4350B",
                "verdict": "PASS",
            }),
        ),
    )
    conn.execute(
        "INSERT INTO assets VALUES (?, 's_param', 'Wilkinson s2p', '', ?, '[]', 's_param:out.s2p', 1, "
        "'deterministic', '{}', '2026-01-01T00:00:00+00:00')",
        ("sp_a1", json.dumps({"run_id": "r1"})),
    )
    conn.execute("PRAGMA user_version = 7")
    conn.commit()
    conn.close()

    store = Store.open(db)
    try:
        assert SCHEMA_VERSION == 14
        assert store.conn.execute("PRAGMA user_version").fetchone()[0] == 14
        tables = {
            r[0] for r in store.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert {"outcome_receipts", "waveform_features", "inference_cache"}.issubset(tables)
        note_cols = {r[1] for r in store.conn.execute("PRAGMA table_info(design_notes)")}
        assert {"valid_from", "valid_until", "superseded_by", "validated_count", "refuted_count"}.issubset(note_cols)

        # Auto-rebuilt facets and propagated sibling metadata
        fam_hits = store.query_facets(template="wilkinson", template_match="family")
        assert {h["asset_id"] for h in fam_hits} == {"run_a1", "sp_a1"}
        sp_facet = next(h for h in fam_hits if h["asset_id"] == "sp_a1")
        assert sp_facet["template"] == "wilkinson_power_divider"
        assert sp_facet["band"] == "2-3"
        assert sp_facet["substrate"] == "Rogers4350B"
        assert sp_facet["real_solver"] == 1

        # Exact match only hits exact name
        assert store.query_facets(template="wilkinson", template_match="exact") == []

        # Inference cache round-trip
        store.set_cached_inference("k1", "rerank", "m1", b"blob-123")
        assert store.get_cached_inference("k1") == b"blob-123"
        assert store.get_cached_inference("missing") is None
    finally:
        store.close()


def test_extract_design_facet_fixes() -> None:
    f1 = extract_design_facet("design_point", {
        "channel": "openems",
        "contract_verified": True,
        "verdict_record": {"verdict": "PASS", "note": "ok"},
    })
    assert f1 is not None
    assert f1["fidelity_tier"] == "openems"
    assert f1["real_solver"] == 1
    assert f1["contract_verified"] == 1
    assert f1["feasible"] == 1
    assert f1["status"] == "PASS"

    f_fake = extract_design_facet("eval_point", {"channel": "fake"})
    assert f_fake is not None
    assert f_fake["real_solver"] == 0

    f_vd = extract_design_facet("verified_design", {
        "template_family": "bpf",
        "entry": {
            "band_ghz": [5.0, 5.5],
            "metrics": {"s11_max_db": -14.2, "s21_min_db": -1.1},
            "params": {"w": 1.25},
        },
    })
    assert f_vd is not None
    assert f_vd["band"] == "5-5.5"
    assert f_vd["s11_max_db"] == -14.2
    assert f_vd["s21_min_db"] == -1.1
    assert json.loads(f_vd["params_json"]) == {"w": 1.25}


# ------------------------------------------- outcome_receipts & graph rebuild
def test_outcome_receipts_survive_graph_build(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "dkb.sqlite3")
    try:
        rid1 = store.record_outcome_receipt("prior_1", "run_1", REL_VALIDATED_BY, run_id="r1", notes="confirmed")
        rid2 = store.record_outcome_receipt("note:n1", "run_2", REL_REFUTED_BY, run_id="r2")
        assert rid1 and rid2
        assert len(store.list_outcome_receipts()) == 2
        build_graph(store)
        e1 = store.edges_from(["prior_1"], rel=REL_VALIDATED_BY)
        e2 = store.edges_from(["note:n1"], rel=REL_REFUTED_BY)
        assert len(e1) == 1 and e1[0]["dst_id"] == "run_1"
        assert len(e2) == 1 and e2[0]["dst_id"] == "run_2"
        # Full rebuild clears edges first and reloads from outcome_receipts
        build_graph(store)
        assert len(store.edges_from(["prior_1"], rel=REL_VALIDATED_BY)) == 1
        assert len(store.edges_from(["note:n1"], rel=REL_REFUTED_BY)) == 1
    finally:
        store.close()


# ----------------------------------------- post_solve guard=False & receipts
def test_post_solve_uses_guard_false_and_persists_receipt(tmp_path: Path) -> None:
    home = tmp_path / "lib"
    home.mkdir()
    src = tmp_path / "src"
    src.mkdir()
    (src / "note.txt").write_text("hello", encoding="utf-8")
    cfg = LibraryConfig(home=home, roots=[RootConfig(name="r", path=str(src))])
    cfg.save()
    store = Store.open(home / "dkb.sqlite3")
    store.close()

    hook = RfAutoKbHook()
    with patch("design_kb.on_demand.read_file", return_value={"status": "ok"}) as mock_read:
        res = hook.on_event("post_solve", {
            "dkb_home": str(home),
            "ingest": True,
            "root": "r",
            "rel_path": "note.txt",
            "outcome_receipt": {
                "prior_asset_id": "p1",
                "outcome_asset_id": "o1",
                "validated": True,
                "run_id": "run42",
            },
        })
    assert res["ok"] is True
    assert res["outcome_receipt"]["recorded"] is True
    assert mock_read.call_args.kwargs["guard"] is False

    store = Store.open(home / "dkb.sqlite3")
    try:
        assert len(store.list_outcome_receipts(source_asset_id="p1")) == 1
        assert len(store.edges_from(["p1"], rel=REL_VALIDATED_BY)) == 1
    finally:
        store.close()


# -------------------------------------------------- replace_assets same_content
def test_replace_assets_respects_prev_sha_and_shared_assets(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "dkb.sqlite3")
    try:
        store.upsert_root("r", "r", str(tmp_path), False, {})
        f1 = store.upsert_file(FileRecord(tmp_path / "a.txt", "a.txt", "a.txt", "txt", 5, 1, "sha1", "r", tmp_path))
        f2 = store.upsert_file(FileRecord(tmp_path / "b.txt", "b.txt", "b.txt", "txt", 5, 1, "sha1", "r", tmp_path))
        d1 = AssetDraft(kind="document", title="Title A", locator="root", text="body", level=Level.PARSED)
        ids1 = store.replace_assets(f1, [d1], content_sha256="sha1", connector_id="c", connector_version="1")
        ids2 = store.replace_assets(f2, [d1], content_sha256="sha1", connector_id="c", connector_version="1")
        assert ids1 == ids2
        aid = ids1[0]
        assert store.promote(aid, "keep me")
        nid = store.add_note("important claim", [(aid, "body")])
        store.commit()

        # Re-writing f1 with DIFFERENT content must NOT steal promotion/note from f2's still-live asset.
        d2 = AssetDraft(kind="document", title="Title B", locator="root", text="new body", level=Level.PARSED)
        new_ids = store.replace_assets(
            f1, [d2], content_sha256="sha2", connector_id="c", connector_version="1", prev_content_sha256="sha1"
        )
        assert new_ids[0] != aid
        assert aid in store.promotions()
        assert new_ids[0] not in store.promotions()
        note = store.get_note(nid)
        assert note is not None and note["evidence"][0]["asset_id"] == aid
    finally:
        store.close()


# -------------------------------------------- expander_for & _claims_changed
def test_expander_for_skips_plain_gz(tmp_path: Path) -> None:
    reg = default_registry()
    csv_gz = tmp_path / "data.csv.gz"
    csv_gz.write_bytes(b"not a tar")
    tar_gz = tmp_path / "bundle.tar.gz"
    tar_gz.write_bytes(b"tar")
    assert reg.expander_for("gz", csv_gz) is None
    assert reg.expander_for("gz", tar_gz) is not None


def test_claims_changed_detects_new_trial_subdir_file(tmp_path: Path) -> None:
    home = tmp_path / "lib"
    src = tmp_path / "src"
    run = src / "run1"
    (run / "trials").mkdir(parents=True)
    (run / "results").mkdir(parents=True)
    (run / "meta.json").write_text(
        json.dumps({"run_id": "r1", "model": "patch", "adapter": "hfss"}), encoding="utf-8"
    )
    (run / "results" / "metrics.json").write_text(json.dumps({"cost": 1.0}), encoding="utf-8")
    (run / "trials" / "trial_0.json").write_text(json.dumps({"trial_number": 0, "cost": 2.0}), encoding="utf-8")

    store = Store.open(home / "dkb.sqlite3")
    try:
        ing = Ingestor(store, default_registry(), home)
        rc = RootConfig(name="r", path=str(src))
        rep1 = ing.scan(rc)
        assert rep1.ok == 1
        rep2 = ing.scan(rc)
        assert rep2.ok == 0 and rep2.skipped >= 1

        # Add new file under trials/ subdirectory -> must trigger re-extraction.
        (run / "trials" / "trial_1.json").write_text(json.dumps({"trial_number": 1, "cost": 0.5}), encoding="utf-8")
        rep3 = ing.scan(rc)
        assert rep3.ok == 1
        assert store.conn.execute("SELECT COUNT(*) FROM assets WHERE kind = 'eval_point'").fetchone()[0] == 2
    finally:
        store.close()


# -------------------------------------------- touchstone & sparams_csv readers
def test_touchstone_descending_sweep_no_hint(tmp_path: Path) -> None:
    ts = tmp_path / "sweep.dat"
    ts.write_text(
        "# GHZ S MA R 50\n"
        "10.0 0.1 0 0.9 0 0.9 0 0.1 0\n"
        "9.0  0.2 0 0.8 0 0.8 0 0.2 0\n"
        "8.0  0.3 0 0.7 0 0.7 0 0.3 0\n",
        encoding="utf-8",
    )
    info = read_touchstone(ts)
    assert info.n_ports == 2
    assert info.n_points == 3
    assert info.f_min_hz == pytest.approx(8e9)
    assert info.f_max_hz == pytest.approx(10e9)


def test_sparams_csv_phased_array_and_partial_port(tmp_path: Path) -> None:
    arr = tmp_path / "array.csv"
    cols = ["freq_hz"]
    for i in (1, 2, 9, 10, 11, 19, 101, 150):
        cols.extend([f"re_S{i}1", f"im_S{i}1"])
    arr.write_text(",".join(cols) + "\n1e9," + ",".join(["0.1"] * (len(cols) - 1)) + "\n", encoding="utf-8")
    info = read_sparams_csv(arr)
    assert info is not None
    assert info.n_ports == 150

    arr15 = tmp_path / "array15.csv"
    cols15 = ["freq_hz"]
    for i in range(1, 16):
        cols15.extend([f"re_S{i}1", f"im_S{i}1"])
    arr15.write_text(",".join(cols15) + "\n1e9," + ",".join(["0.1"] * (len(cols15) - 1)) + "\n", encoding="utf-8")
    info15 = read_sparams_csv(arr15)
    assert info15 is not None
    assert info15.n_ports == 15

    partial = tmp_path / "partial.csv"
    partial.write_text(
        "freq_hz,re_S12,im_S12,re_S22,im_S22\n"
        "1e9,0.5,0.0,0.1,0.0\n"
        "2e9,0.7,0.0,0.2,0.0\n",
        encoding="utf-8",
    )
    summary = summarize_sparams_csv(partial)
    assert summary is not None
    assert "s12" in summary and "s22" in summary
    assert "bw_10db" in summary["s22"]


# ----------------------------------------- ansys scoping & aedtz size limit
def test_ansys_scoping_and_aedtz_total_limit(tmp_path: Path) -> None:
    lines = [
        "$begin 'AnsoftProject'",
        "  Name='DemoProj'",
        "  $begin 'HFSSModel'",
        "    Name='Ant1'",
        "    $begin 'DesignVariables'",
        "      VariableProp('w', 'UD', '', '2.5mm')",
        "    $end 'DesignVariables'",
        "    $begin 'Geometry3D'",
        "      $begin 'Box1'",
        "        $begin 'Properties'",
        "          VariableProp('ObjColor', 'UD', '', '12345')",
        "        $end 'Properties'",
        "      $end 'Box1'",
        "    $end 'Geometry3D'",
        "    $begin 'Boundaries'",
        "      $begin 'Port1'",
        "        BoundType='Wave Port'",
        "        $begin 'Modes'",
        "          $begin 'Mode1'",
        "            Name='WrongModeName'",
        "          $end 'Mode1'",
        "        $end 'Modes'",
        "      $end 'Port1'",
        "    $end 'Boundaries'",
        "  $end 'HFSSModel'",
        "$end 'AnsoftProject'",
    ]
    parsed = _parse_aedt_text(lines)
    assert parsed is not None
    d = parsed["designs"][0]
    assert d["variables"] == {"w": "2.5mm"}
    assert d["excitations"] == ["Port1"]

    aedtz = tmp_path / "big.aedtz"
    with zipfile.ZipFile(aedtz, "w") as zf:
        zf.writestr("a.aedt", "A" * 1024)
        zf.writestr("b.bin", "B" * 1024)
    rec = FileRecord(aedtz, "big.aedtz", "big.aedtz", "aedtz", aedtz.stat().st_size, 0, "", "r", tmp_path)
    copied, reason = _copy(rec, tmp_path / "work", limit=1500)
    assert copied is None and reason is not None


# --------------------------------------------------------------- review.commit
def test_review_commits_changes(tmp_path: Path) -> None:
    db = tmp_path / "dkb.sqlite3"
    store = Store.open(db)
    try:
        store.upsert_root("r", "r", str(tmp_path), False, {})
        fid = store.upsert_file(FileRecord(tmp_path / "d.txt", "d.txt", "d.txt", "txt", 10, 1, "sha", "r", tmp_path))
        aid = store.replace_assets(
            fid,
            [AssetDraft(kind="document", title="Doc", locator="root", text="Gain is 12 dB at 2.4 GHz.", level=Level.DOCUMENT)],
            content_sha256="sha", connector_id="t", connector_version="1",
        )[0]
        store.commit()

        class FakeProvider:
            described = "fake-model"

            def complete(self, messages):
                return json.dumps({
                    "fields": {"gain": {"value": "12 dB", "evidence": "Gain is 12 dB at 2.4 GHz."}}
                })

        rev = request_extraction(store, FakeProvider(), aid, {"gain": "antenna gain"})
        assert rev is not None and rev["status"] == "pending"
        # Verify committed immediately by reading on a fresh connection
        reader = Store.open(db)
        try:
            assert reader.get_review(rev["id"]) is not None
        finally:
            reader.close()

        new_aid = approve(store, rev["id"])
        assert new_aid is not None
        reader = Store.open(db)
        try:
            assert reader.get_review(rev["id"])["status"] == "approved"
            assert reader.get_asset(new_aid) is not None
        finally:
            reader.close()
    finally:
        store.close()


# ------------------------------------------------ misc connector smoke tests
def test_misc_connector_fixes(tmp_path: Path) -> None:
    # rfauto_point rejects bool and non-finite floats
    rec_ctx = ExtractContext(
        FileRecord(tmp_path / "sparams.csv", "sparams.csv", "sparams.csv", "csv", 10, 1, "s", "r", tmp_path),
        tmp_path / "w", tmp_path / "d", {},
    )
    class _Info:
        n_ports = 1
        n_points = 2
        f_min_hz = 1e9
        f_max_hz = 2e9
    draft = _point_record(
        rec_ctx,
        {"point": "p1", "folder": "f", "fidelity_tier": "unknown", "real_solver": False},
        {"params": {"ok": 1.5, "bad_bool": True, "bad_nan": float("nan"), "bad_inf": {"value": float("inf")}}},
        None, [], _Info(),
    )
    assert draft.fields["params"] == {"ok": 1.5}

    # markup _is_icon handles aria-hidden="true"
    class _Tag:
        def __init__(self, attrs):
            self._attrs = attrs
        def get(self, k):
            return self._attrs.get(k)
    assert _is_icon(_Tag({"aria-hidden": "true", "width": "100", "height": "100"})) is True
    assert _is_icon(_Tag({"aria-hidden": "false", "width": "100", "height": "100"})) is False

    # netlist strips leading block comments before _LIBERTY check
    assert _LIBERTY.match(_strip_leading_block_comments("/* header */\n// line\nlibrary (my_lib) {}"))

    # cst >16 MB text file note does not falsely say binary
    big_par = tmp_path / "huge.par"
    big_par.write_bytes(b"a=1\n")
    big_rec = FileRecord(big_par, "huge.par", "huge.par", "par", 17 << 20, 1, "s", "r", tmp_path)
    cst_drafts = list(CstConnector().extract(ExtractContext(big_rec, tmp_path / "w2", tmp_path / "d2", {})))
    assert "exceeds static text limit" in cst_drafts[0].fields["note"]
    assert "binary" not in cst_drafts[0].fields["note"].lower()

    # pdf settings include doc_budget_s
    assert "doc_budget_s" in PdfConnector.settings

    # watch root_snapshot accepts ~ / relative path cleanly
    snap = root_snapshot(RootConfig(name="r", path=str(tmp_path)), set())
    assert snap[0] >= 1

    # on_demand lock acquire/release round-trip
    lock_path, token = acquire_ansys_lock(tmp_path / "lockhome", stale_after_s=10)
    assert lock_path.is_file()
    release_ansys_lock(lock_path, token)
    assert not lock_path.exists()

    # dataset_export treats empty run_id/study as ungrouped and skips non-dict params
    ds_store = Store.open(tmp_path / "ds.sqlite3")
    try:
        ds_store.upsert_root("r", "r", str(tmp_path), False, {})
        fid = ds_store.upsert_file(FileRecord(tmp_path / "e.json", "e.json", "e.json", "json", 1, 1, "s", "r", tmp_path))
        ds_store.replace_assets(fid, [
            AssetDraft(kind="eval_point", title="ok", locator="t1", fields={
                "template_family": "bpf", "run_id": "", "study": "  ",
                "params": {"w": 1.0}, "metrics": {"s11": -12.0}, "channel": "hfss",
            }),
            AssetDraft(kind="eval_point", title="bad", locator="t2", fields={
                "template_family": "bpf", "params": ["not-a-dict"], "metrics": {"s11": -12.0},
            }),
        ], content_sha256="s", connector_id="c", connector_version="1")
        rows, meta = _gather_rows(ds_store, "bpf", real_only=True, split_by="run")
        assert len(rows) == 1
        assert rows[0]["run_id"] is None and rows[0]["study"] is None
        assert rows[0]["group"].startswith("asset:")
        assert meta["excluded"]["incomplete"] == 1
    finally:
        ds_store.close()
