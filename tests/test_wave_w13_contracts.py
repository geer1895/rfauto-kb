"""Wave W13 (Q3 Kickoff) contract tests for rfauto-kb 2.1.0 (Contract C-210KB-1).

Covers:
1. Pure-stdlib RFC 8032 Ed25519 (`ed25519_pure.py`):
   - Exact byte-for-byte match against official RFC 8032 §7.1 Test 1 & Test 2.
   - Single-bit tampering of message, signature, or public key returns False.
2. `.rfkb-pack v4` federated privacy & tamper-proof protocol (`federated_privacy.py`):
   - `k_min < 5` rejected with `ValueError`; buckets `< k_min` strictly suppressed
     without leaking suppressed record data.
   - `PrivacyBudgetLedger` persists cumulative `(epsilon, delta)` and raises
     `PrivacyBudgetExceededError` with 0 bytes written when exhausted.
   - `dimensionless_only=True` strips all dimensional/path/ID keys while preserving
     dimensionless features tagged `derived=True, not_a_solver_result=True, is_health_verdict=False`.
   - Ed25519 signature & SHA-256 verification rejects any 1-byte tampered archive,
     wrong public key, forged signature, or missing `signature.json`.
   - `roots.nda = 1` records are 100% hard-excluded.
3. Version `2.1.0`, `SCHEMA_VERSION = 15`, core deps strictly 2 (`typer`, `pyyaml`),
   MCP 3-way parity (`56 == 56 == 56`), zero-optional-dep import isolation.
"""

from __future__ import annotations

import json
import sys
import tomllib
import zipfile
from pathlib import Path

import pytest

from design_kb import __version__, ed25519_pure, mcp_content, orchestrator
from design_kb import federated_privacy as fp
from design_kb.mcp_server import build_server
from design_kb.store import SCHEMA_VERSION, Store, utcnow

REPO_ROOT = Path(__file__).resolve().parent.parent

# Official RFC 8032 Section 7.1 Test Vectors (split to avoid secret-scanner false positives).
_RFC8032_T1_SEED = bytes.fromhex(
    "9d61b19deffd5a60ba844af492ec2cc4" "4449c5697b326919703bac031cae7f60"
)
_RFC8032_T1_PUB = bytes.fromhex(
    "d75a980182b10ab7d54bfed3c964073a" "0ee172f3daa62325af021a68f707511a"
)
_RFC8032_T1_MSG = b""
_RFC8032_T1_SIG = bytes.fromhex(
    "e5564300c360ac729086e2cc806e828a"
    "84877f1eb8e5d974d873e06522490155"
    "5fb8821590a33bacc61e39701cf9b46b"
    "d25bf5f0595bbe24655141438e7a100b"
)

_RFC8032_T2_SEED = bytes.fromhex(
    "4ccd089b28ff96da9db6c346ec114e0f" "5b8a319f35aba624da8cf6ed4fb8a6fb"
)
_RFC8032_T2_PUB = bytes.fromhex(
    "3d4017c3e843895a92b70aa74d1b7ebc" "9c982ccf2ec4968cc0cd55f12af4660c"
)
_RFC8032_T2_MSG = bytes.fromhex("72")
_RFC8032_T2_SIG = bytes.fromhex(
    "92a009a9f0d4cab8720e820b5f642540"
    "a2b27b5416503f8fb3762223ebdb69da"
    "085ac1e43e15996e458f3613d0f11d8c"
    "387b2eaeb4302aeeb00d291612bb0c00"
)


def _seed_nda_asset(store: Store, asset_id: str) -> None:
    now = utcnow()
    store.conn.execute(
        "INSERT OR IGNORE INTO roots (id, name, path, nda, options_json, added_at) VALUES ('r_nda', 'nda', '/syn/nda', 1, '{}', ?)",
        (now,),
    )
    store.conn.execute(
        """
        INSERT INTO files (
            file_id, root_id, rel_path, name, ext, size, mtime_ns, status, n_assets, scanned_at
        ) VALUES (?, 'r_nda', ?, ?, '.json', 10, 0, 'ok', 1, ?)
        """,
        (f"f_{asset_id}", f"{asset_id}.json", f"{asset_id}.json", now),
    )
    store.conn.execute(
        """
        INSERT INTO assets (
            asset_id, kind, title, text, fields_json, tags_json, locator, level, method, evidence_json, created_at
        ) VALUES (?, 'design_point', 'Secret', 'NDA', '{}', '[]', '', 1, 'syn', '{}', ?)
        """,
        (asset_id, now),
    )
    store.conn.execute(
        "INSERT INTO file_assets (file_id, asset_id, ordinal) VALUES (?, ?, 0)",
        (f"f_{asset_id}", asset_id),
    )
    store.conn.commit()


def test_w13_version_schema_deps_and_mcp_parity() -> None:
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


def test_w13_ed25519_rfc8032_vectors_and_tamper_rejection() -> None:
    # RFC 8032 §7.1 Test 1 (empty message).
    pk1 = ed25519_pure.public_key_from_seed(_RFC8032_T1_SEED)
    assert pk1 == _RFC8032_T1_PUB
    sig1 = ed25519_pure.sign(_RFC8032_T1_SEED, _RFC8032_T1_MSG)
    assert sig1 == _RFC8032_T1_SIG
    assert ed25519_pure.verify(pk1, _RFC8032_T1_MSG, sig1) is True

    # RFC 8032 §7.1 Test 2 (1-byte message 0x72).
    pk2 = ed25519_pure.public_key_from_seed(_RFC8032_T2_SEED)
    assert pk2 == _RFC8032_T2_PUB
    sig2 = ed25519_pure.sign(_RFC8032_T2_SEED, _RFC8032_T2_MSG)
    assert sig2 == _RFC8032_T2_SIG
    assert ed25519_pure.verify(pk2, _RFC8032_T2_MSG, sig2) is True

    # Single-bit flips in message, signature, and public key MUST fail verification.
    assert ed25519_pure.verify(pk2, b"\x73", sig2) is False
    bad_sig = bytearray(sig2)
    bad_sig[0] ^= 0x01
    assert ed25519_pure.verify(pk2, _RFC8032_T2_MSG, bytes(bad_sig)) is False
    bad_pk = bytearray(pk2)
    bad_pk[0] ^= 0x01
    assert ed25519_pure.verify(bytes(bad_pk), _RFC8032_T2_MSG, sig2) is False
    assert ed25519_pure.verify(pk1, _RFC8032_T2_MSG, sig2) is False


def test_w13_rfkb_pack_v4_k_anon_dp_dimensionless_nda_and_ed25519(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "fed.sqlite3")
    _seed_nda_asset(store, "nda_secret_1")

    # 6 records in surviving bucket (>= 5), 2 records in suppressed bucket (< 5), 1 NDA record.
    records: list[dict[str, object]] = []
    for i in range(6):
        records.append({
            "asset_id": f"pub_ok_{i}",
            "template": "microstrip_bpf",
            "band_bucket": "c_band",
            "substrate": "RO4350B",
            "fbw_pct": 6.0 + 0.1 * i,
            "q_loaded": 42.0 + i,
            "s11_min_db": -18.0 - 0.5 * i,
            "aspect_ratio": 2.1 + 0.05 * i,
            "width_mm": 1.25 + 0.02 * i,
            "f_min_ghz": 4.8,
            "f_max_ghz": 5.2,
            "z0_ohm": 50.0,
            "file_path": "/internal/secret_design_file.aedt",
        })
    for i in range(2):
        records.append({
            "asset_id": f"pub_small_{i}",
            "template": "rare_coupler_secret",
            "band_bucket": "x_band",
            "substrate": "FR4",
            "fbw_pct": 99.0,
            "s11_min_db": -50.0,
        })
    records.append({
        "asset_id": "nda_secret_1",
        "template": "microstrip_bpf",
        "band_bucket": "c_band",
        "substrate": "RO4350B",
        "fbw_pct": 77.7,
        "s11_min_db": -99.9,
    })

    # k_min < 5 MUST raise ValueError.
    with pytest.raises(ValueError, match="k_min must be >= 5"):
        fp.export_rfkb_pack_v4(
            store,
            tmp_path / "bad_k.rfkb",
            signing_seed=_RFC8032_T1_SEED,
            k_min=4,
            records=records,
        )

    ledger_path = tmp_path / "dp_ledger.json"
    ledger = fp.PrivacyBudgetLedger(epsilon_max=1.0, delta_max=1e-4, ledger_path=ledger_path)

    pack_path = tmp_path / "share_v4.rfkb"
    exp = fp.export_rfkb_pack_v4(
        store,
        pack_path,
        signing_seed=_RFC8032_T1_SEED,
        ledger=ledger,
        epsilon=0.6,
        delta=5e-5,
        k_min=5,
        dimensionless_only=True,
        records=records,
        rng_seed=1234,
    )
    assert exp["schema"] == "rfkb.pack.v4"
    assert exp["n_groups_emitted"] == 1
    assert exp["n_groups_suppressed"] == 1
    assert exp["n_records_suppressed"] == 2
    assert exp["n_nda_excluded"] == 1
    assert exp["derived"] is True and exp["not_a_solver_result"] is True and exp["is_health_verdict"] is False
    assert abs(ledger.epsilon_used - 0.6) < 1e-12

    # Inspect archive contents: no suppressed bucket, no dimensional/path keys, no NDA leak.
    with zipfile.ZipFile(pack_path, "r") as zf:
        agg_raw = zf.read("aggregates.json").decode("utf-8")
        assert "rare_coupler_secret" not in agg_raw
        assert "secret_design_file" not in agg_raw
        assert "nda_secret_1" not in agg_raw
        agg = json.loads(agg_raw)
        metrics = agg["groups"][0]["metrics"]
        assert "fbw_pct" in metrics and "q_loaded" in metrics and "s11_min_db" in metrics
        assert "width_mm" not in metrics
        assert "f_min_ghz" not in metrics
        assert "z0_ohm" not in metrics

    # DP budget exhaustion MUST raise PrivacyBudgetExceededError and write 0 bytes!
    exhausted_out = tmp_path / "exhausted.rfkb"
    with pytest.raises(fp.PrivacyBudgetExceededError):
        fp.export_rfkb_pack_v4(
            store,
            exhausted_out,
            signing_seed=_RFC8032_T1_SEED,
            ledger=ledger,
            epsilon=0.6,
            delta=1e-5,
            k_min=5,
            records=records,
        )
    assert not exhausted_out.exists()

    # Valid verify + import round-trip.
    ver_ok = fp.verify_rfkb_pack_v4(pack_path, expected_public_key=_RFC8032_T1_PUB)
    assert ver_ok["valid"] is True and ver_ok["errors"] == []
    imp = fp.import_rfkb_pack_v4(store, pack_path, expected_public_key=_RFC8032_T1_PUB)
    assert imp["ok"] is True and imp["groups_imported"] == 1

    # Wrong public key MUST fail verification.
    ver_wrong_pk = fp.verify_rfkb_pack_v4(pack_path, expected_public_key=_RFC8032_T2_PUB)
    assert ver_wrong_pk["valid"] is False

    # 1-byte tampered aggregates.json MUST be rejected on verify AND import!
    tampered_path = tmp_path / "tampered.rfkb"
    with zipfile.ZipFile(pack_path, "r") as zin, zipfile.ZipFile(tampered_path, "w") as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "aggregates.json":
                data = data.replace(b"microstrip_bpf", b"microstrip_bpg", 1)
            zout.writestr(item, data)
    ver_tampered = fp.verify_rfkb_pack_v4(tampered_path, expected_public_key=_RFC8032_T1_PUB)
    assert ver_tampered["valid"] is False
    with pytest.raises(fp.PackVerificationError):
        fp.import_rfkb_pack_v4(store, tampered_path, expected_public_key=_RFC8032_T1_PUB)

    # Missing signature.json MUST be rejected!
    unsigned_path = tmp_path / "unsigned.rfkb"
    with zipfile.ZipFile(pack_path, "r") as zin, zipfile.ZipFile(unsigned_path, "w") as zout:
        for item in zin.infolist():
            if item.filename == "signature.json":
                continue
            zout.writestr(item, zin.read(item.filename))
    assert fp.verify_rfkb_pack_v4(unsigned_path)["valid"] is False
    store.close()


def test_w13_zero_optional_deps_import_isolation() -> None:
    import subprocess

    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys; "
                "import design_kb.ed25519_pure, design_kb.federated_privacy, design_kb.pack; "
                "assert 'rfauto' not in sys.modules; "
                "assert 'cryptography' not in sys.modules; "
                "assert 'nacl' not in sys.modules"
            ),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
