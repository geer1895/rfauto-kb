"""Tests for redacted, verifiable .dkbpack export, inspection, and import."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest

from design_kb.contracts import AssetDraft, FileRecord, Level
from design_kb.memory import add_note, supersede_note
from design_kb.pack import SCHEMA, _assert_no_leaks, export_pack, import_pack, inspect_pack
from design_kb.store import Store, utcnow


def _seed_file(
    store: Store,
    root_id: str,
    root_path: Path,
    rel_path: str,
    sha: str,
) -> str:
    fid = store.upsert_file(
        FileRecord(
            path=None,
            rel_path=rel_path,
            name=Path(rel_path).name,
            ext=Path(rel_path).suffix.lstrip(".").lower(),
            size=10,
            mtime_ns=0,
            content_sha256=sha,
            root_id=root_id,
            root_path=root_path,
        )
    )
    store.finish_file(
        fid, status="ok", connector_id="test", connector_version="1", level=int(Level.PARSED)
    )
    return fid


def _build_rich_store(tmp_path: Path) -> Store:
    store = Store.open(tmp_path / "src.sqlite3")
    pub_path = tmp_path / "public"
    nda_path = tmp_path / "nda"
    store.upsert_root("r_pub", "public_lab", str(pub_path), False, {})
    store.upsert_root("r_nda", "secret_nda", str(nda_path), True, {})

    # Public rule with sensitive strings that MUST be redacted
    f_rule = _seed_file(store, "r_pub", pub_path, "rules/wilkinson.json", "sha_rule_pub")
    store.add_asset(
        f_rule,
        AssetDraft(
            kind="rule",
            title="Wilkinson isolation rule",
            locator="rule:iso",
            text=(
                "Keep isolation below -20 dB. Contact alice@corp.example.org, "
                r"host 192.168.10.42, path C:\Users\alice\proj\run1.aedt, "
                r"share \\fileserver\rfshare\team\doc.pdf, unix /home/alice/work/a.s2p, "
                "token sk-test-1234567890abcdef1234, Bearer eyJhbGciOiJIUzI1NiJ9.payload123.sig456"
            ),
            fields={
                "template": "wilkinson",
                "file_path": r"C:\Users\alice\secret\file.aedt",
                "root_path": str(pub_path),
                "threshold_db": -20.0,
            },
            tags=["wilkinson", "isolation"],
        ),
        connector_id="test",
        connector_version="1",
        content_sha256="sha_rule_pub",
    )

    # NDA-only rule that MUST be excluded entirely
    f_nda_rule = _seed_file(store, "r_nda", nda_path, "rules/nda_only.json", "sha_rule_nda")
    store.add_asset(
        f_nda_rule,
        AssetDraft(
            kind="rule",
            title="NDA_SENTINEL_RULE",
            locator="rule:nda",
            text="NDA_SENTINEL_BODY confidential customer spec",
            fields={"template": "wilkinson"},
            tags=["nda"],
        ),
        connector_id="test",
        connector_version="1",
        content_sha256="sha_rule_nda",
    )

    # Public evidence asset & design notes (one approved active, one superseded, one pending_review)
    f_doc = _seed_file(store, "r_pub", pub_path, "notes/evidence.md", "sha_ev_pub")
    ev_pub = store.add_asset(
        f_doc,
        AssetDraft(
            kind="section",
            title="Divider bench notes",
            locator="sec:1",
            text=(
                "Quarter-wave branches at 2.4 GHz hit -24 dB return loss. "
                "Logged by bob@corp.example.org from 10.0.0.55."
            ),
        ),
        connector_id="test",
        connector_version="1",
        content_sha256="sha_ev_pub",
    )
    add_note(
        store,
        "Wilkinson branches achieve -24 dB return loss at 2.4 GHz on Rogers 4350B",
        [{"asset_id": ev_pub, "quote": "hit -24 dB return loss. Logged by bob@corp.example.org"}],
        scope_template="wilkinson",
        scope_band="2.3-2.5 GHz",
        origin="person",
    )
    old_note = add_note(
        store,
        "Old superseded claim",
        [{"asset_id": ev_pub, "quote": "Quarter-wave branches at 2.4 GHz"}],
        scope_template="wilkinson",
        origin="person",
    )
    new_note = add_note(
        store,
        "Replacement active claim",
        [{"asset_id": ev_pub, "quote": "Quarter-wave branches at 2.4 GHz"}],
        scope_template="wilkinson",
        origin="person",
    )
    supersede_note(store, old_note["note_id"], new_note["note_id"], reason="updated")
    add_note(
        store,
        "Draft pending review claim",
        [{"asset_id": ev_pub, "quote": "Quarter-wave branches"}],
        scope_template="wilkinson",
        origin="model",
        model="fake-llm",
    )

    # Note citing NDA-only asset -> MUST be excluded
    f_nda_ev = _seed_file(store, "r_nda", nda_path, "notes/nda.md", "sha_ev_nda")
    ev_nda = store.add_asset(
        f_nda_ev,
        AssetDraft(kind="section", title="NDA doc", text="NDA_NOTE_SENTINEL secret data"),
        connector_id="test",
        connector_version="1",
        content_sha256="sha_ev_nda",
    )
    add_note(
        store,
        "NDA_NOTE_SENTINEL confidential finding",
        [{"asset_id": ev_nda, "quote": "NDA_NOTE_SENTINEL secret data"}],
        scope_template="wilkinson",
        origin="person",
    )

    # Design facets (real + fake + NDA) for priors.json
    f_run = _seed_file(store, "r_pub", pub_path, "runs/run1.json", "sha_run1")
    run_real = store.add_asset(
        f_run,
        AssetDraft(
            kind="design_run",
            title="Real HFSS run",
            fields={
                "template": "wilkinson",
                "run_id": "run1",
                "band_ghz": [2.3, 2.5],
                "fidelity_tier": "hfss",
                "solver": "hfss",
                "real_solver": True,
                "verdict": "PASS",
                "params": {"len_mm": 18.0, "w_mm": 1.2},
                "metrics": {"s11_max_db": -16.0},
            },
        ),
        connector_id="test",
        connector_version="1",
        content_sha256="sha_run1",
    )
    f_run2 = _seed_file(store, "r_pub", pub_path, "runs/run2.json", "sha_run2")
    store.add_asset(
        f_run2,
        AssetDraft(
            kind="design_run",
            title="Real HFSS run 2",
            fields={
                "template": "wilkinson",
                "run_id": "run2",
                "band_ghz": [2.3, 2.5],
                "fidelity_tier": "hfss",
                "solver": "hfss",
                "real_solver": True,
                "verdict": "PASS",
                "params": {"len_mm": 20.0, "w_mm": 1.4},
                "metrics": {"s11_max_db": -20.0},
            },
        ),
        connector_id="test",
        connector_version="1",
        content_sha256="sha_run2",
    )
    f_fake = _seed_file(store, "r_pub", pub_path, "runs/fake1.json", "sha_fake1")
    fake_id = store.add_asset(
        f_fake,
        AssetDraft(
            kind="design_run",
            title="Fake solver run",
            fields={
                "template": "wilkinson",
                "run_id": "fake1",
                "fidelity_tier": "fake",
                "solver": "fake",
                "real_solver": False,
                "params": {"len_mm": 999.0},
            },
        ),
        connector_id="test",
        connector_version="1",
        content_sha256="sha_fake1",
    )
    f_nda_run = _seed_file(store, "r_nda", nda_path, "runs/nda_run.json", "sha_nda_run")
    nda_run_id = store.add_asset(
        f_nda_run,
        AssetDraft(
            kind="design_run",
            title="NDA run",
            fields={
                "template": "nda_tpl",
                "run_id": "nda1",
                "fidelity_tier": "hfss",
                "solver": "hfss",
                "real_solver": True,
                "params": {"secret_dim": 42.0},
            },
        ),
        connector_id="test",
        connector_version="1",
        content_sha256="sha_nda_run",
    )

    # Waveform features (real + fake + NDA)
    now = utcnow()
    for aid, fres, ports in ((run_real, 2.4, 3), (fake_id, 9.9, 2), (nda_run_id, 7.7, 2)):
        store.conn.execute(
            "INSERT INTO waveform_features "
            "(asset_id, f_res_ghz, s11_min_db, fbw_10db_pct, q_loaded, "
            "amp_imbalance_db, phase_diff_deg, isolation_min_db, n_ports, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (aid, fres, -25.0, 12.5, 8.0, 0.2, 0.5, -22.0, ports, now),
        )

    # Hyperedges (pure public + mixed public+NDA + NDA-only + fake)
    store.upsert_hyperedge({
        "edge_id": "he_pub",
        "template": "wilkinson",
        "substrate": "RO4350B",
        "band_bucket": "2.3-2.5GHz",
        "solver": "hfss",
        "fidelity_tier": "hfss",
        "verdict": "PASS",
        "failure_cluster": "",
        "asset_ids": [run_real],
        "rules": ["r1"],
        "notes": ["n1"],
        "metrics": {"pass_rate": 1.0},
    })
    store.upsert_hyperedge({
        "edge_id": "he_mixed_nda",
        "template": "wilkinson",
        "substrate": "RO4350B",
        "band_bucket": "2.3-2.5GHz",
        "solver": "hfss",
        "fidelity_tier": "hfss",
        "verdict": "PASS",
        "failure_cluster": "mixed_secret",
        "asset_ids": [run_real, nda_run_id],
        "rules": ["r1"],
        "notes": ["n1"],
        "metrics": {"pass_rate": 0.42},
    })
    store.upsert_hyperedge({
        "edge_id": "he_nda_only",
        "template": "nda_tpl",
        "substrate": "SECRET",
        "band_bucket": "5GHz",
        "solver": "hfss",
        "fidelity_tier": "hfss",
        "verdict": "FAIL",
        "asset_ids": [nda_run_id],
    })
    store.upsert_hyperedge({
        "edge_id": "he_fake",
        "template": "wilkinson",
        "substrate": "FAKE",
        "band_bucket": "2.4GHz",
        "solver": "fake",
        "fidelity_tier": "fake",
        "verdict": "PASS",
        "asset_ids": [fake_id],
    })
    store.commit()
    return store


def test_roundtrip_export_inspect_import_idempotent(tmp_path: Path) -> None:
    src = _build_rich_store(tmp_path)
    pack_path = tmp_path / "knowledge.dkbpack"
    try:
        summary = export_pack(src, pack_path)
    finally:
        src.close()

    assert pack_path.exists()
    assert summary["schema"] == SCHEMA
    assert summary["counts"]["rules"] == 1
    assert summary["counts"]["notes"] == 2  # active approved + replacement; superseded/pending/NDA excluded
    assert summary["counts"]["priors"] == 1  # wilkinson only; nda_tpl & fake excluded
    assert summary["counts"]["waveform_features"] == 1  # real only
    assert summary["counts"]["hypergraph"] == 1  # public only; nda-only & fake excluded

    inspection = inspect_pack(pack_path)
    assert inspection["valid"] is True, inspection["errors"]
    assert inspection["schema"] == SCHEMA
    assert inspection["manifest"]["redacted"] is True
    assert inspection["errors"] == []

    # Verify contents inside zip: priors envelope excludes fake 999.0, hypergraph strips asset_ids
    with zipfile.ZipFile(pack_path, "r") as zf:
        priors = json.loads(zf.read("priors.json").decode("utf-8"))
        assert len(priors) == 1
        assert priors[0]["derived"] is True
        assert priors[0]["not_a_solver_result"] is True
        assert priors[0]["params"]["len_mm"] == {
            "min": 18.0,
            "median": 19.0,
            "max": 20.0,
            "count": 2,
        }
        hg = json.loads(zf.read("hypergraph.json").decode("utf-8"))
        assert len(hg) == 1
        assert "asset_ids" not in hg[0]
        assert hg[0]["count"] == 1  # pure public edge only; mixed NDA-tainted edge skipped fail-closed
        assert hg[0]["metrics"] == {"pass_rate": 1.0}

        wf = json.loads(zf.read("waveform_features.json").decode("utf-8"))
        assert len(wf) == 1
        assert wf[0]["f_res_ghz"] == 2.4
        assert "asset_id" not in wf[0]

    # Import into fresh empty store
    dst = Store.open(tmp_path / "dst.sqlite3")
    try:
        res1 = import_pack(dst, pack_path)
        assert res1["ok"] is True
        assert res1["dry_run"] is False
        assert res1["rules_imported"] == 1
        assert res1["rules_skipped"] == 0
        assert res1["notes_imported"] == 2
        assert res1["notes_skipped"] == 0

        # Verify provenance tags
        notes = dst.list_notes(status="approved", retired=False)
        assert len(notes) == 2
        assert all(n["origin"] == "pack" for n in notes)
        assert all(n["model"] == f"pack:{res1['pack_sha256'][:12]}" for n in notes)

        rule_row = dst.conn.execute(
            "SELECT fields_json FROM assets WHERE kind = 'rule'"
        ).fetchone()
        assert rule_row is not None
        rule_fields = json.loads(rule_row[0])
        assert rule_fields["origin"] == "pack"
        assert rule_fields["pack_sha256"] == res1["pack_sha256"]

        # Re-import is strictly idempotent
        res2 = import_pack(dst, pack_path)
        assert res2["ok"] is True
        assert res2["rules_imported"] == 0
        assert res2["rules_skipped"] == 1
        assert res2["notes_imported"] == 0
        assert res2["notes_skipped"] == 2
    finally:
        dst.close()


def test_nda_exclusion_and_redaction_no_leaks(tmp_path: Path) -> None:
    src = _build_rich_store(tmp_path)
    pack_path = tmp_path / "redacted.dkbpack"
    try:
        export_pack(src, pack_path)
    finally:
        src.close()

    forbidden = [
        "NDA_SENTINEL_RULE",
        "NDA_SENTINEL_BODY",
        "NDA_NOTE_SENTINEL",
        "nda_tpl",
        "alice@corp.example.org",
        "bob@corp.example.org",
        "192.168.10.42",
        "10.0.0.55",
        r"C:\Users\alice",
        r"\\fileserver\rfshare",
        "/home/alice/work",
        "sk-test-1234567890abcdef1234",
        "eyJhbGciOiJIUzI1NiJ9.payload123.sig456",
        "secret_dim",
    ]
    with zipfile.ZipFile(pack_path, "r") as zf:
        for name in zf.namelist():
            raw = zf.read(name).decode("utf-8")
            for needle in forbidden:
                assert needle not in raw, f"leak {needle!r} found in {name}"
            _assert_no_leaks(raw)

    # _assert_no_leaks must raise on raw leaky payloads
    for sample in (
        json.dumps({"p": r"C:\Users\alice\file.txt"}),
        json.dumps({"u": r"\\server\share\sub\file.txt"}),
        json.dumps({"h": "/home/alice/notes.md"}),
        json.dumps({"e": "alice@example.org"}),
        json.dumps({"ip": "192.168.1.5"}),
        json.dumps({"tok": "Bearer abcdefghijklmnop"}),
        json.dumps({"key": "sk-1234567890abcdef"}),
    ):
        with pytest.raises(ValueError, match="leak"):
            _assert_no_leaks(sample)


def test_tampered_member_and_zip_slip_rejected(tmp_path: Path) -> None:
    src = _build_rich_store(tmp_path)
    good_pack = tmp_path / "good.dkbpack"
    try:
        export_pack(src, good_pack)
    finally:
        src.close()

    # 1. Tamper a member -> SHA-256 mismatch
    tampered = tmp_path / "tampered.dkbpack"
    with zipfile.ZipFile(good_pack, "r") as zin, zipfile.ZipFile(tampered, "w") as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "rules.json":
                data = data + b" "
            zout.writestr(item, data)

    bad_info = inspect_pack(tampered)
    assert bad_info["valid"] is False
    assert any("sha256 mismatch" in err for err in bad_info["errors"])

    dst = Store.open(tmp_path / "dst.sqlite3")
    try:
        with pytest.raises(ValueError, match="invalid pack"):
            import_pack(dst, tampered)
    finally:
        dst.close()

    # 2. Zip-slip member ../evil.json -> rejected cleanly
    slip = tmp_path / "slip.dkbpack"
    with zipfile.ZipFile(good_pack, "r") as zin, zipfile.ZipFile(slip, "w") as zout:
        for item in zin.infolist():
            zout.writestr(item, zin.read(item.filename))
        zout.writestr("../evil.json", b"{}")

    slip_info = inspect_pack(slip)
    assert slip_info["valid"] is False
    assert any("traverses parent" in err for err in slip_info["errors"])

    dst2 = Store.open(tmp_path / "dst2.sqlite3")
    try:
        with pytest.raises(ValueError, match="invalid pack"):
            import_pack(dst2, slip)
    finally:
        dst2.close()


def test_dry_run_writes_nothing(tmp_path: Path) -> None:
    src = _build_rich_store(tmp_path)
    pack_path = tmp_path / "dry.dkbpack"
    try:
        export_pack(src, pack_path)
    finally:
        src.close()

    dst = Store.open(tmp_path / "empty.sqlite3")
    try:
        res = import_pack(dst, pack_path, dry_run=True)
        assert res["ok"] is True
        assert res["dry_run"] is True
        assert res["rules_imported"] == 1
        assert res["notes_imported"] == 2
        assert dst.conn.execute("SELECT COUNT(*) FROM assets").fetchone()[0] == 0
        assert dst.conn.execute("SELECT COUNT(*) FROM design_notes").fetchone()[0] == 0
        assert dst.conn.execute("SELECT COUNT(*) FROM roots").fetchone()[0] == 0
    finally:
        dst.close()
