"""Tests for wave 20B: bitemporal notes, conflict detection, signed v2 packs, merge policies."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest

from design_kb.bitemporal import FIDELITY_RANK, detect_note_conflicts, fidelity_rank
from design_kb.contracts import AssetDraft, FileRecord, Level
from design_kb.memory import _note_columns, add_note, notes_for, record_note_outcome, supersede_note
from design_kb.pack import (
    SCHEMA,
    SCHEMA_V2,
    export_pack,
    import_pack,
    inspect_pack,
    verify_pack_signature,
)
from design_kb.store import Store


def _ensure_v11_note_cols(store: Store) -> None:
    """Ensure event_time and fidelity_tier columns exist for tests regardless of store migration state."""
    cols = _note_columns(store)
    if "event_time" not in cols:
        store.conn.execute("ALTER TABLE design_notes ADD COLUMN event_time TEXT")
    if "fidelity_tier" not in cols:
        store.conn.execute("ALTER TABLE design_notes ADD COLUMN fidelity_tier TEXT NOT NULL DEFAULT ''")
    store.conn.commit()


def _make_v10_store(tmp_path: Path, name: str = "v10.sqlite3") -> Store:
    """Create a store whose design_notes table omits event_time and fidelity_tier."""
    store = Store.open(tmp_path / name)
    cols = _note_columns(store)
    if "event_time" in cols or "fidelity_tier" in cols:
        store.conn.execute("PRAGMA foreign_keys = OFF")
        store.conn.execute(
            """
            CREATE TABLE design_notes_v10 (
                note_id TEXT PRIMARY KEY,
                scope_template TEXT NOT NULL DEFAULT '',
                scope_band TEXT NOT NULL DEFAULT '',
                claim TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending_review',
                origin TEXT NOT NULL DEFAULT 'person',
                model TEXT NOT NULL DEFAULT '',
                valid_at TEXT NOT NULL,
                invalid_at TEXT,
                superseded_by TEXT,
                reason TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                valid_from TEXT,
                valid_until TEXT,
                validated_count INTEGER NOT NULL DEFAULT 0,
                refuted_count INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        store.conn.execute("DROP TABLE design_notes")
        store.conn.execute("ALTER TABLE design_notes_v10 RENAME TO design_notes")
        store.conn.execute("PRAGMA foreign_keys = ON")
        store.conn.commit()
    return store


def _seed_file(store: Store, root_id: str, root_path: Path, rel_path: str, sha: str) -> str:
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


def _seed_evidence(store: Store, tmp_path: Path) -> dict[str, str]:
    root = tmp_path / "pub"
    store.upsert_root("r_pub", "public", str(root), False, {})

    f_fake = _seed_file(store, "r_pub", root, "fake/run0.json", "s_fake")
    a_fake = store.add_asset(
        f_fake,
        AssetDraft(
            kind="design_run",
            title="Fake run",
            text="Arm length should be higher for fake run.",
            fields={"fidelity_tier": "fake", "solver": "fake"},
        ),
        connector_id="t",
        connector_version="1",
        content_sha256="s_fake",
    )

    f_open = _seed_file(store, "r_pub", root, "openems/run1.json", "s_open")
    a_open = store.add_asset(
        f_open,
        AssetDraft(
            kind="design_run",
            title="openEMS run",
            text="Arm length 18.0 mm gives 2.4 GHz resonance. 谐振频率偏高，需要加长枝节。",
            fields={"solver": "openems"},
        ),
        connector_id="t",
        connector_version="1",
        content_sha256="s_open",
    )

    f_hfss = _seed_file(store, "r_pub", root, "hfss/run2.json", "s_hfss")
    a_hfss = store.add_asset(
        f_hfss,
        AssetDraft(
            kind="design_run",
            title="HFSS run",
            text="Arm length 24.0 mm gives 2.4 GHz resonance. 谐振频率偏低，需要缩短枝节。VIA is required.",
            fields={"channel": "hfss"},
        ),
        connector_id="t",
        connector_version="1",
        content_sha256="s_hfss",
    )

    f_meas = _seed_file(store, "r_pub", root, "measured/bench_vna.s2p", "s_meas")
    a_meas = store.add_asset(
        f_meas,
        AssetDraft(
            kind="measurement",
            title="VNA bench capture",
            text="Arm length should be lower. VIA is not needed. 不需要额外过孔。S11 is -25 dB.",
        ),
        connector_id="t",
        connector_version="1",
        content_sha256="s_meas",
    )

    f_path_only = _seed_file(store, "r_pub", root, "sim/hfss/notes.md", "s_path")
    a_path_only = store.add_asset(
        f_path_only,
        AssetDraft(
            kind="section",
            title="Path-hinted note",
            text="Isolation via is unnecessary for this topology. S11 is -12 dB.",
        ),
        connector_id="t",
        connector_version="1",
        content_sha256="s_path",
    )

    f_plain = _seed_file(store, "r_pub", root, "misc/general.md", "s_plain")
    a_plain = store.add_asset(
        f_plain,
        AssetDraft(
            kind="section",
            title="General doc",
            text=(
                "Stub width 2.0 mm vs 2.2 mm. 需要额外过孔。避免使用过孔。"
                "Wilkinson divider quarter-wave stub is 18.0 mm. "
                "Wilkinson divider quarter-wave stub is 22.0 mm."
            ),
        ),
        connector_id="t",
        connector_version="1",
        content_sha256="s_plain",
    )
    return {
        "fake": a_fake,
        "openems": a_open,
        "hfss": a_hfss,
        "measured": a_meas,
        "path_hfss": a_path_only,
        "plain": a_plain,
    }


def test_fidelity_rank_table() -> None:
    assert FIDELITY_RANK["measured"] == 4
    assert FIDELITY_RANK["vna"] == 4
    assert FIDELITY_RANK["hfss"] == 3
    assert FIDELITY_RANK["openems"] == 2
    assert FIDELITY_RANK["surrogate"] == 1
    assert FIDELITY_RANK["fake"] == 0
    assert fidelity_rank("measured") > fidelity_rank("hfss") > fidelity_rank("openems") > fidelity_rank("fake")
    assert fidelity_rank("openems") == 2  # must never match 'em'
    assert fidelity_rank("") == -1


def test_add_note_explicit_and_inferred_event_time_and_fidelity_v11(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "v11.sqlite3")
    try:
        _ensure_v11_note_cols(store)
        ev = _seed_evidence(store, tmp_path)

        # Explicit event_time and fidelity_tier
        n_exp = add_note(
            store,
            "Explicit bitemporal claim",
            [{"asset_id": ev["plain"], "quote": "Stub width 2.0 mm"}],
            scope_template="wilkinson",
            event_time="2025-06-01T12:00:00+00:00",
            fidelity_tier="HFSS",
        )
        assert n_exp["event_time"] == "2025-06-01T12:00:00+00:00"
        assert n_exp["fidelity_tier"] == "hfss"

        # Auto-infer fidelity from fields_json.solver / channel / kind / rel_path
        n_open = add_note(
            store,
            "OpenEMS note",
            [{"asset_id": ev["openems"], "quote": "Arm length 18.0 mm"}],
            valid_from="2025-07-01T00:00:00+00:00",
        )
        assert n_open["fidelity_tier"] == "openems"
        assert n_open["event_time"] == "2025-07-01T00:00:00+00:00"

        n_hfss = add_note(
            store,
            "HFSS channel note",
            [{"asset_id": ev["hfss"], "quote": "Arm length 24.0 mm"}],
        )
        assert n_hfss["fidelity_tier"] == "hfss"
        assert n_hfss["event_time"]  # defaults to valid_from/created_at

        n_path = add_note(
            store,
            "Path inferred note",
            [{"asset_id": ev["path_hfss"], "quote": "Isolation via is unnecessary"}],
        )
        assert n_path["fidelity_tier"] == "hfss"

        # Multi-evidence picks highest rank: measured > hfss > openems > fake
        n_multi = add_note(
            store,
            "Combined evidence note",
            [
                {"asset_id": ev["fake"], "quote": "fake run"},
                {"asset_id": ev["openems"], "quote": "2.4 GHz"},
                {"asset_id": ev["measured"], "quote": "VNA bench"},
            ],
        )
        assert n_multi["fidelity_tier"] == "measured"

        # notes_for preserves event_time and fidelity_tier
        listed = {n["note_id"]: n for n in notes_for(store, limit=20)}
        assert listed[n_exp["note_id"]]["event_time"] == "2025-06-01T12:00:00+00:00"
        assert listed[n_exp["note_id"]]["fidelity_tier"] == "hfss"
        assert listed[n_multi["note_id"]]["fidelity_tier"] == "measured"
    finally:
        store.close()


def test_add_note_and_detect_conflicts_graceful_on_v10_schema(tmp_path: Path) -> None:
    store = _make_v10_store(tmp_path)
    try:
        assert "event_time" not in _note_columns(store)
        assert "fidelity_tier" not in _note_columns(store)
        ev = _seed_evidence(store, tmp_path)

        n1 = add_note(
            store,
            "Wilkinson arm length should be higher",
            [{"asset_id": ev["plain"], "quote": "Wilkinson divider"}],
            scope_template="wilkinson",
            event_time="2025-01-01T00:00:00+00:00",
            fidelity_tier="openems",
        )
        n2 = add_note(
            store,
            "Wilkinson arm length should be lower",
            [{"asset_id": ev["plain"], "quote": "Wilkinson divider"}],
            scope_template="wilkinson",
            event_time="2025-02-01T00:00:00+00:00",
            fidelity_tier="measured",
        )
        report = detect_note_conflicts(store, template="wilkinson")
        assert report["derived"] is True
        assert report["not_a_solver_result"] is True
        assert report["n_notes_scanned"] == 2
        assert report["n_conflicts"] == 1
        c = report["conflicts"][0]
        assert "direction_conflict" in c["reasons"]
        assert {c["older_note_id"], c["newer_note_id"]} == {n1["note_id"], n2["note_id"]}
    finally:
        store.close()


def test_detect_note_conflicts_all_rules_and_non_destructive(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "conflicts.sqlite3")
    try:
        _ensure_v11_note_cols(store)
        ev = _seed_evidence(store, tmp_path)

        # EN direction + fidelity upgrade + bitemporal ordering (created later, event_time earlier)
        n_dir_new = add_note(
            store,
            "Arm length should be lower at 2.4 GHz",
            [{"asset_id": ev["measured"], "quote": "Arm length should be lower"}],
            scope_template="wilkinson",
            scope_band="2.3-2.5 GHz",
            event_time="2026-03-01T00:00:00+00:00",
            fidelity_tier="measured",
        )
        n_dir_old = add_note(
            store,
            "Arm length should be higher at 2.4 GHz",
            [{"asset_id": ev["fake"], "quote": "Arm length should be higher"}],
            scope_template="wilkinson",
            scope_band="2.3-2.5 GHz",
            event_time="2025-01-01T00:00:00+00:00",
            fidelity_tier="fake",
        )

        # ZH direction contradiction
        n_zh_1 = add_note(
            store,
            "谐振频率偏高，需要加长枝节",
            [{"asset_id": ev["openems"], "quote": "谐振频率偏高，需要加长枝节"}],
            scope_template="patch_ant",
            event_time="2025-05-01T00:00:00+00:00",
            fidelity_tier="openems",
        )
        n_zh_2 = add_note(
            store,
            "谐振频率偏低，需要缩短枝节",
            [{"asset_id": ev["hfss"], "quote": "谐振频率偏低，需要缩短枝节"}],
            scope_template="patch_ant",
            event_time="2025-06-01T00:00:00+00:00",
            fidelity_tier="hfss",
        )

        # EN & ZH necessity contradiction ("not needed" must NOT match "needed")
        n_nec_1 = add_note(
            store,
            "Isolation via is required for matching",
            [{"asset_id": ev["hfss"], "quote": "VIA is required"}],
            scope_template="coupler",
            event_time="2025-03-01T00:00:00+00:00",
            fidelity_tier="hfss",
        )
        n_nec_2 = add_note(
            store,
            "Isolation via is not needed for matching",
            [{"asset_id": ev["measured"], "quote": "VIA is not needed"}],
            scope_template="coupler",
            event_time="2025-04-01T00:00:00+00:00",
            fidelity_tier="hfss",
        )
        n_nec_zh_1 = add_note(
            store,
            "馈电网络需要额外过孔",
            [{"asset_id": ev["plain"], "quote": "需要额外过孔"}],
            scope_template="feed",
            event_time="2025-03-01T00:00:00+00:00",
            fidelity_tier="hfss",
        )
        n_nec_zh_2 = add_note(
            store,
            "馈电网络不需要额外过孔",
            [{"asset_id": ev["measured"], "quote": "不需要额外过孔"}],
            scope_template="feed",
            event_time="2025-04-01T00:00:00+00:00",
            fidelity_tier="hfss",
        )

        # Numeric conflict (mm and dB) vs non-conflict (within threshold)
        n_num_1 = add_note(
            store,
            "Optimal stub length is 18.0 mm and S11 is -12 dB",
            [{"asset_id": ev["path_hfss"], "quote": "S11 is -12 dB"}],
            scope_template="filter",
            event_time="2025-02-01T00:00:00+00:00",
            fidelity_tier="hfss",
        )
        n_num_2 = add_note(
            store,
            "Optimal stub length is 24.0 mm and S11 is -25 dB",
            [{"asset_id": ev["measured"], "quote": "S11 is -25 dB"}],
            scope_template="filter",
            event_time="2025-02-02T00:00:00+00:00",
            fidelity_tier="hfss",
        )
        # Non-conflicting numeric tolerance (2.0 mm vs 2.2 mm; -18 dB vs -19 dB)
        add_note(
            store,
            "Trace width is 2.0 mm with S11 -18 dB",
            [{"asset_id": ev["plain"], "quote": "Stub width 2.0 mm"}],
            scope_template="balun",
            fidelity_tier="hfss",
        )
        add_note(
            store,
            "Trace width is 2.2 mm with S11 -19 dB",
            [{"asset_id": ev["plain"], "quote": "2.2 mm"}],
            scope_template="balun",
            fidelity_tier="hfss",
        )

        # Refuted older note in overlapping scope
        n_ref_old = add_note(
            store,
            "Port spacing rule for divider",
            [{"asset_id": ev["plain"], "quote": "Wilkinson divider"}],
            scope_template="divider_ref",
            event_time="2025-01-01T00:00:00+00:00",
            fidelity_tier="hfss",
        )
        n_ref_new = add_note(
            store,
            "Updated port spacing rule for divider",
            [{"asset_id": ev["plain"], "quote": "Wilkinson divider"}],
            scope_template="divider_ref",
            event_time="2025-02-01T00:00:00+00:00",
            fidelity_tier="hfss",
        )
        record_note_outcome(store, n_ref_old["note_id"], validated=False, notes="bench failed")

        # Superseded note excluded when include_resolved=False
        supersede_note(store, n_zh_1["note_id"], n_zh_2["note_id"], reason="replaced")
        count_before = store.conn.execute("SELECT COUNT(*) FROM design_notes").fetchone()[0]

        # Run full conflict detection (non-destructive)
        res = detect_note_conflicts(store)
        assert res["derived"] is True
        assert res["not_a_solver_result"] is True
        assert res["n_conflicts"] == len(res["conflicts"])

        by_pair = {(c["older_note_id"], c["newer_note_id"]): c for c in res["conflicts"]}

        # Bitemporal order puts n_dir_old (earlier event_time) before n_dir_new
        c_dir = by_pair[(n_dir_old["note_id"], n_dir_new["note_id"])]
        assert "direction_conflict" in c_dir["reasons"]
        assert "fidelity_upgrade" in c_dir["reasons"]
        assert c_dir["suggested_action"] == "supersede_older"

        # Superseded patch_ant note excluded unless include_resolved=True
        assert (n_zh_1["note_id"], n_zh_2["note_id"]) not in by_pair
        res_all = detect_note_conflicts(store, template="patch_ant", include_resolved=True)
        assert res_all["n_conflicts"] == 1
        assert "direction_conflict" in res_all["conflicts"][0]["reasons"]
        assert "fidelity_upgrade" in res_all["conflicts"][0]["reasons"]

        # Necessity conflicts (both EN & ZH) -> human_review when same fidelity
        c_nec = by_pair[(n_nec_1["note_id"], n_nec_2["note_id"])]
        assert "necessity_conflict" in c_nec["reasons"]
        assert c_nec["suggested_action"] == "human_review"

        c_nec_zh = by_pair[(n_nec_zh_1["note_id"], n_nec_zh_2["note_id"])]
        assert "necessity_conflict" in c_nec_zh["reasons"]

        # Numeric conflict (both mm & dB) -> human_review when same fidelity
        c_num = by_pair[(n_num_1["note_id"], n_num_2["note_id"])]
        assert "numeric_conflict" in c_num["reasons"]
        assert c_num["suggested_action"] == "human_review"
        units = {d["unit"] for d in c_num["details"] if d["type"] == "numeric_conflict"}
        assert {"mm", "db"} <= units

        # Tolerance pair produces zero conflicts
        assert detect_note_conflicts(store, template="balun")["n_conflicts"] == 0

        # Band filter excludes non-overlapping band
        assert detect_note_conflicts(store, template="wilkinson", band="5.7-5.9 GHz")["n_conflicts"] == 0
        assert detect_note_conflicts(store, template="wilkinson", band="2.4-2.45 GHz")["n_conflicts"] == 1

        # Refuted older note suggests supersede_older
        c_ref = by_pair[(n_ref_old["note_id"], n_ref_new["note_id"])]
        assert "older_refuted" in c_ref["reasons"]
        assert c_ref["suggested_action"] == "supersede_older"

        # Non-destructive guarantee
        count_after = store.conn.execute("SELECT COUNT(*) FROM design_notes").fetchone()[0]
        assert count_after == count_before
        assert store.get_note(n_dir_old["note_id"])["status"] == "approved"
    finally:
        store.close()


def test_signed_pack_v2_export_inspect_verify_and_secret_safety(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = Store.open(tmp_path / "src.sqlite3")
    try:
        _ensure_v11_note_cols(store)
        ev = _seed_evidence(store, tmp_path)
        add_note(
            store,
            "Wilkinson divider quarter-wave stub is 18.0 mm",
            [{"asset_id": ev["measured"], "quote": "VNA bench"}],
            scope_template="wilkinson",
            scope_band="2.3-2.5 GHz",
            event_time="2026-01-15T00:00:00+00:00",
            fidelity_tier="measured",
        )

        # Unsigned pack stays v1 and reports signed=False
        unsigned_path = tmp_path / "unsigned.dkbpack"
        u_res = export_pack(store, unsigned_path)
        assert u_res["schema"] == SCHEMA
        assert u_res["signed"] is False
        u_insp = inspect_pack(unsigned_path)
        assert u_insp["valid"] is True
        assert u_insp["signed"] is False
        assert u_insp["nda_attestation"] is True
        u_ver = verify_pack_signature(unsigned_path, sign_key="anything")
        assert u_ver["valid"] is False
        assert u_ver["signed"] is False

        # Missing env var raises ValueError
        monkeypatch.delenv("DKB_TEST_SIGN_KEY", raising=False)
        with pytest.raises(ValueError, match="DKB_TEST_SIGN_KEY"):
            export_pack(store, tmp_path / "fail.dkbpack", sign_key_env="DKB_TEST_SIGN_KEY")

        # Signed v2 pack via env var; publisher PII is scrubbed
        secret = "SUPER-SECRET-HMAC-KEY-9f8e7d6c5b4a"
        monkeypatch.setenv("DKB_TEST_SIGN_KEY", secret)
        signed_path = tmp_path / "signed.dkbpack"
        s_res = export_pack(
            store,
            signed_path,
            sign_key_env="DKB_TEST_SIGN_KEY",
            publisher="RF Lab owner@example.org",
            nda_attestation=True,
        )
        assert s_res["schema"] == SCHEMA_V2
        assert s_res["signed"] is True
        assert "owner@example.org" not in s_res["publisher"]

        # Secret must NEVER appear anywhere inside zip member bytes
        with zipfile.ZipFile(signed_path, "r") as zf:
            assert "signature.json" in zf.namelist()
            for member in zf.namelist():
                raw = zf.read(member).decode("utf-8")
                assert secret not in raw, f"secret leaked into {member}"
            sig_obj = json.loads(zf.read("signature.json").decode("utf-8"))
            assert sig_obj["algorithm"] == "hmac-sha256"
            assert sig_obj["nda_attestation"] is True

        # inspect_pack works without the signing key
        insp = inspect_pack(signed_path)
        assert insp["valid"] is True, insp["errors"]
        assert insp["schema"] == SCHEMA_V2
        assert insp["signed"] is True
        assert insp["nda_attestation"] is True
        assert "RF Lab" in insp["publisher"]

        # verify_pack_signature: valid key, env key, wrong key, no key
        ok_direct = verify_pack_signature(signed_path, sign_key=secret)
        assert ok_direct["valid"] is True
        assert ok_direct["signed"] is True
        assert ok_direct["schema"] == SCHEMA_V2
        assert verify_pack_signature(signed_path, sign_key_env="DKB_TEST_SIGN_KEY")["valid"] is True
        wrong = verify_pack_signature(signed_path, sign_key="wrong-key")
        assert wrong["valid"] is False
        assert wrong["signed"] is True
        assert "mismatch" in wrong["reason"].lower()
        assert verify_pack_signature(signed_path)["valid"] is False

        # Tampered member rejected by verify_pack_signature
        tampered = tmp_path / "tampered.dkbpack"
        with zipfile.ZipFile(signed_path, "r") as zin, zipfile.ZipFile(tampered, "w") as zout:
            for item in zin.infolist():
                data = zin.read(item.filename)
                if item.filename == "notes.json":
                    data = data + b" "
                zout.writestr(item, data)
        assert verify_pack_signature(tampered, sign_key=secret)["valid"] is False

        # Tampered signature.json rejected
        bad_sig = tmp_path / "bad_sig.dkbpack"
        with zipfile.ZipFile(signed_path, "r") as zin, zipfile.ZipFile(bad_sig, "w") as zout:
            for item in zin.infolist():
                data = zin.read(item.filename)
                if item.filename == "signature.json":
                    obj = json.loads(data.decode("utf-8"))
                    obj["signature_hex"] = "0" * 64
                    data = json.dumps(obj).encode("utf-8")
                zout.writestr(item, data)
        assert verify_pack_signature(bad_sig, sign_key=secret)["valid"] is False

        # Zip-slip rejected
        slip = tmp_path / "slip.dkbpack"
        with zipfile.ZipFile(signed_path, "r") as zin, zipfile.ZipFile(slip, "w") as zout:
            for item in zin.infolist():
                zout.writestr(item, zin.read(item.filename))
            zout.writestr("../escape.json", b"{}")
        assert verify_pack_signature(slip, sign_key=secret)["valid"] is False
    finally:
        store.close()


def test_import_pack_merge_policies(tmp_path: Path) -> None:
    # Build two source stores: low-fidelity (openems) and high-fidelity (measured)
    src_low = Store.open(tmp_path / "src_low.sqlite3")
    src_high = Store.open(tmp_path / "src_high.sqlite3")
    dst = Store.open(tmp_path / "dst.sqlite3")
    try:
        for s in (src_low, src_high, dst):
            _ensure_v11_note_cols(s)

        ev_low = _seed_evidence(src_low, tmp_path / "l")
        add_note(
            src_low,
            "Wilkinson divider quarter-wave stub is 18.0 mm",
            [{"asset_id": ev_low["openems"], "quote": "Arm length 18.0 mm"}],
            scope_template="wilkinson",
            scope_band="2.3-2.5 GHz",
            event_time="2025-01-01T00:00:00+00:00",
            fidelity_tier="openems",
        )
        low_pack = tmp_path / "low.dkbpack"
        export_pack(src_low, low_pack)

        ev_high = _seed_evidence(src_high, tmp_path / "h")
        add_note(
            src_high,
            "Wilkinson divider quarter-wave stub is 18.2 mm",
            [{"asset_id": ev_high["measured"], "quote": "VNA bench"}],
            scope_template="wilkinson",
            scope_band="2.3-2.5 GHz",
            event_time="2026-01-01T00:00:00+00:00",
            fidelity_tier="measured",
        )
        high_pack = tmp_path / "high.dkbpack"
        export_pack(src_high, high_pack, sign_key="k-merge")

        # Invalid merge policy rejected
        with pytest.raises(ValueError, match="merge_policy"):
            import_pack(dst, low_pack, merge_policy="overwrite_all")

        # 1. Seed dst with low-fidelity note
        r1 = import_pack(dst, low_pack, merge_policy="skip_existing")
        assert r1["notes_imported"] == 1
        old_id = dst.list_notes(status="approved", retired=False)[0]["note_id"]

        # Re-import exact same low pack with skip_existing -> skipped
        r2 = import_pack(dst, low_pack, merge_policy="skip_existing")
        assert r2["notes_imported"] == 0
        assert r2["notes_skipped"] == 1

        # 2. prefer_higher_fidelity: measured supersedes openems (never deletes old!)
        r3 = import_pack(dst, high_pack, merge_policy="prefer_higher_fidelity")
        assert r3["notes_imported"] == 1
        assert r3["notes_superseded"] == 1
        old_row = dst.get_note(old_id)
        assert old_row is not None
        assert old_row["status"] == "superseded"
        assert old_row["superseded_by"] is not None
        active = dst.list_notes(status="approved", retired=False)
        assert len(active) == 1
        assert active[0]["fidelity_tier"] == "measured"
        assert "18.2 mm" in active[0]["claim"]

        # Attempting to import lower-fidelity pack over measured is skipped
        r4 = import_pack(dst, low_pack, merge_policy="prefer_higher_fidelity")
        assert r4["notes_imported"] == 0
        assert r4["notes_skipped"] == 1
        assert r4["notes_superseded"] == 0
        assert len(dst.list_notes(status="approved", retired=False)) == 1

        # 3. keep_both: keeps existing active and imports incoming with distinct provenance
        r5 = import_pack(dst, high_pack, merge_policy="keep_both")
        assert r5["notes_imported"] == 1
        active_after = dst.list_notes(status="approved", retired=False)
        assert len(active_after) == 2
        assert len({n["note_id"] for n in active_after}) == 2
        assert any("keep_both" in str(n["reason"]) for n in active_after)
    finally:
        src_low.close()
        src_high.close()
        dst.close()
