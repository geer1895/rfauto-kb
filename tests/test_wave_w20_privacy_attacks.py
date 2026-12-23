"""Wave W20 `.rfkb-pack v4` privacy attack simulation suite (Contract C-280KB-1).

Exercises all 5 adversarial privacy attack classes against
``design_kb.federated_privacy`` and ``design_kb.pack`` (plus cross-surface NDA
leakage probes) with zero optional dependencies:
1. k-anonymity re-identification & cross-query differencing attacks.
2. ``(epsilon, delta)``-DP privacy budget exhaustion (strict 0-byte refusal).
3. Ed25519 forged signature, key swap, missing signature, 1-byte tamper,
   duplicate archive member, zip-slip traversal, wrong ``signed_member``, and
   omitted ``aggregates.json`` rejection (zero DB pollution).
4. ``roots.nda = 1`` leakage probes across v4 pack, standard pack, lineage
   bridge, and physics-factory federated query.
5. Residual secret / token / private-key scrub and 0-byte write refusal.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest

from design_kb import __version__, ed25519_pure, mcp_content, orchestrator
from design_kb.federated_privacy import (
    AGGREGATES_MEMBER,
    MANIFEST_MEMBER,
    SIGNATURE_MEMBER,
    PackVerificationError,
    PrivacyBudgetExceededError,
    PrivacyBudgetLedger,
    export_rfkb_pack_v4,
    import_rfkb_pack_v4,
    strip_dimensional_fields,
    verify_rfkb_pack_v4,
)
from design_kb.lineage_calibration_bridge import (
    ingest_calibration_hil_lineage_bundle,
    trace_measurement_to_reverification,
)
from design_kb.mcp_server import build_server
from design_kb.pack import _assert_no_leaks, export_pack
from design_kb.physics_factory_index import (
    FACTORY_JSONL_NAME,
    FACTORY_MANIFEST_NAME,
    index_physics_factory_dataset,
    query_federated_physics_and_literature,
)
from design_kb.store import SCHEMA_VERSION, Store, utcnow

REPO_ROOT = Path(__file__).resolve().parent.parent
_SEED_A = bytes.fromhex("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60")
_SEED_B = bytes.fromhex("4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb")


def _make_records(n_large: int = 6, n_small: int = 3) -> list[dict[str, object]]:
    recs: list[dict[str, object]] = []
    for i in range(n_large):
        recs.append({
            "asset_id": f"pub_lg_{i}",
            "template": "hairpin_bpf",
            "band_bucket": "c_band",
            "substrate": "RO4350B",
            "fbw_pct": 12.0 + i * 0.1,
            "q_loaded": 42.0 + i,
            "width_mm": 1.234 + i * 0.01,
            "arm_len_mm": 19.5 + i * 0.1,
            "abs_path": "/secret/local/design.aedt",
            "run_id": f"run_sensitive_{i}",
        })
    for j in range(n_small):
        recs.append({
            "asset_id": f"pub_sm_{j}",
            "template": "rare_coupler",
            "band_bucket": "ku_band",
            "substrate": "alumina",
            "fbw_pct": 8.0 + j,
            "width_mm": 0.42 + j * 0.01,
        })
    return recs


def _pack_dump(path: Path) -> str:
    parts: list[str] = []
    with zipfile.ZipFile(path, "r") as zf:
        for name in zf.namelist():
            parts.append(zf.read(name).decode("utf-8", errors="ignore"))
    return "\n".join(parts)


def test_w20_version_schema_deps_and_mcp_parity() -> None:
    assert __version__ == "3.0.0rc1"
    assert SCHEMA_VERSION == 15
    parsed = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert parsed["project"]["version"] == "3.0.0rc1"
    deps = parsed["project"]["dependencies"]
    assert len(deps) == 2
    assert {d.split(">=")[0].split("<")[0].strip().lower() for d in deps} == {"typer", "pyyaml"}

    srv = build_server()
    t_srv = {t.name for t in srv._tool_manager.list_tools()}
    assert len(t_srv) == len(mcp_content.TOOL_META) == len(orchestrator._EXPLICIT_TOOL_CATEGORIES) == 56
    assert t_srv == set(mcp_content.TOOL_META.keys()) == set(orchestrator._EXPLICIT_TOOL_CATEGORIES.keys())


def test_w20_attack1_k_anonymity_and_differencing(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "k.sqlite3")
    try:
        for bad_k in (0, 1, 4, True):
            with pytest.raises(ValueError):
                export_rfkb_pack_v4(
                    store,
                    tmp_path / "bad_k.rfkb-pack",
                    signing_seed=_SEED_A,
                    k_min=bad_k,
                    records=_make_records(),
                )
        assert not (tmp_path / "bad_k.rfkb-pack").exists()

        # Differencing attack: export with N vs N+1 records; verify small bucket suppressed,
        # dimensional/ID fields stripped, and calibrated DP noise protects individual values.
        base_recs = _make_records(n_large=6, n_small=4)
        plus_one = list(base_recs) + [{
            "asset_id": "TARGET_UNIQUE_ID_999",
            "template": "hairpin_bpf",
            "band_bucket": "c_band",
            "substrate": "RO4350B",
            "fbw_pct": 99.5,
            "q_loaded": 250.0,
            "width_mm": 7.777,
            "arm_len_mm": 88.888,
            "source_path": "secret_target_file.aedt",
        }]
        p1 = tmp_path / "d1.rfkb-pack"
        p2 = tmp_path / "d2.rfkb-pack"
        r1 = export_rfkb_pack_v4(store, p1, signing_seed=_SEED_A, k_min=5, records=base_recs, epsilon=0.5, delta=1e-5, rng_seed=11)
        r2 = export_rfkb_pack_v4(store, p2, signing_seed=_SEED_A, k_min=5, records=plus_one, epsilon=0.5, delta=1e-5, rng_seed=22)

        assert r1["n_groups_emitted"] == 1 and r1["n_groups_suppressed"] == 1 and r1["n_records_suppressed"] == 4
        assert r2["n_groups_emitted"] == 1 and r2["n_groups_suppressed"] == 1
        d1_txt = _pack_dump(p1)
        d2_txt = _pack_dump(p2)
        for leak in ("rare_coupler", "TARGET_UNIQUE_ID_999", "width_mm", "arm_len_mm", "7.777", "88.888", "secret_target_file", "run_sensitive_"):
            assert leak not in d1_txt
            assert leak not in d2_txt

        stripped = strip_dimensional_fields({"width_mm": 1.0, "asset_id": "x", "nested": {"z0_ohm": 50.0, "fbw_pct": 12.0}})
        assert stripped == {"nested": {"fbw_pct": 12.0}}
    finally:
        store.close()


def test_w20_attack2_dp_budget_exhaustion_zero_byte_refusal(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "dp.sqlite3")
    try:
        ledger_file = tmp_path / "dp_ledger.json"
        ledger = PrivacyBudgetLedger(epsilon_max=1.0, delta_max=2e-5, ledger_path=ledger_file)
        recs = _make_records(n_large=5, n_small=0)

        p1 = tmp_path / "ok1.rfkb-pack"
        export_rfkb_pack_v4(store, p1, signing_seed=_SEED_A, ledger=ledger, epsilon=0.6, delta=1e-5, records=recs, rng_seed=1)
        assert p1.is_file() and p1.stat().st_size > 0

        # Reload persistent ledger and attack epsilon budget exhaustion.
        reloaded = PrivacyBudgetLedger(epsilon_max=1.0, delta_max=2e-5, ledger_path=ledger_file)
        p_eps = tmp_path / "refused_eps.rfkb-pack"
        with pytest.raises(PrivacyBudgetExceededError):
            export_rfkb_pack_v4(store, p_eps, signing_seed=_SEED_A, ledger=reloaded, epsilon=0.5, delta=1e-6, records=recs)
        assert not p_eps.exists()

        # Attack delta budget exhaustion while epsilon remains sufficient.
        p_dlt = tmp_path / "refused_dlt.rfkb-pack"
        with pytest.raises(PrivacyBudgetExceededError):
            export_rfkb_pack_v4(store, p_dlt, signing_seed=_SEED_A, ledger=reloaded, epsilon=0.1, delta=5e-5, records=recs)
        assert not p_dlt.exists()
    finally:
        store.close()


def test_w20_attack3_ed25519_tamper_keyswap_zipslip_and_dup_members(tmp_path: Path) -> None:
    src_store = Store.open(tmp_path / "src.sqlite3")
    dst_store = Store.open(tmp_path / "dst.sqlite3")
    try:
        good = tmp_path / "good.rfkb-pack"
        export_rfkb_pack_v4(src_store, good, signing_seed=_SEED_A, records=_make_records(n_large=5, n_small=0), rng_seed=7)
        pub_a = ed25519_pure.public_key_from_seed(_SEED_A)
        pub_b = ed25519_pure.public_key_from_seed(_SEED_B)

        assert verify_rfkb_pack_v4(good, expected_public_key=pub_a)["valid"] is True

        def _rewrite(name: str, mutator) -> Path:
            out = tmp_path / name
            with zipfile.ZipFile(good, "r") as zin, zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zout:
                items = [(i.filename, zin.read(i)) for i in zin.infolist()]
                for fname, data in mutator(items):
                    zout.writestr(fname, data)
            return out

        attacks = [
            # 1) Wrong expected public key (key-swap).
            (good, pub_b),
            # 2) Missing signature.json.
            (_rewrite("nosig.rfkb-pack", lambda items: [(f, d) for f, d in items if f != SIGNATURE_MEMBER]), pub_a),
            # 3) 1-byte tamper in aggregates.json.
            (_rewrite("tamper_agg.rfkb-pack", lambda items: [(f, (d[:-2] + (b"X" if d[-2:-1] != b"X" else b"Y") + d[-1:]) if f == AGGREGATES_MEMBER else d) for f, d in items]), pub_a),
            # 4) 1-byte flip in manifest.json.
            (_rewrite("tamper_man.rfkb-pack", lambda items: [(f, (d[:10] + bytes([d[10] ^ 1]) + d[11:]) if f == MANIFEST_MEMBER else d) for f, d in items]), pub_a),
            # 5) Forged signature hex.
            (_rewrite("forged_sig.rfkb-pack", lambda items: [(f, json.dumps({**json.loads(d), "signature_hex": "00" * 64}).encode() if f == SIGNATURE_MEMBER else d) for f, d in items]), pub_a),
            # 6) Wrong signed_member.
            (_rewrite("wrong_member.rfkb-pack", lambda items: [(f, json.dumps({**json.loads(d), "signed_member": AGGREGATES_MEMBER}).encode() if f == SIGNATURE_MEMBER else d) for f, d in items]), pub_a),
            # 7) Duplicate archive member.
            (_rewrite("dup.rfkb-pack", lambda items: items + [(AGGREGATES_MEMBER, b"{}")]), pub_a),
            # 8) Zip-slip traversal member.
            (_rewrite("zipslip.rfkb-pack", lambda items: items + [("../evil.txt", b"boom")]), pub_a),
            # 9) Unexpected extra member.
            (_rewrite("extra.rfkb-pack", lambda items: items + [("sneaky.bin", b"123")]), pub_a),
            # 10) Signed manifest omitting aggregates.json entry.
            (tmp_path / "omit_agg.rfkb-pack", pub_a),
        ]
        # Build attack #10: valid signature over a manifest missing aggregates.json.
        omit_manifest = json.dumps({"schema": "rfkb.pack.v4", "files": {}}).encode("utf-8")
        omit_sig = json.dumps({
            "algorithm": "ed25519",
            "signed_member": MANIFEST_MEMBER,
            "public_key_hex": pub_a.hex(),
            "signature_hex": ed25519_pure.sign(_SEED_A, omit_manifest).hex(),
        }).encode("utf-8")
        with zipfile.ZipFile(tmp_path / "omit_agg.rfkb-pack", "w") as zf:
            zf.writestr(MANIFEST_MEMBER, omit_manifest)
            zf.writestr(SIGNATURE_MEMBER, omit_sig)

        for attack_path, expected_pk in attacks:
            res = verify_rfkb_pack_v4(attack_path, expected_public_key=expected_pk)
            assert res["valid"] is False, f"expected rejection for {attack_path.name}"
            with pytest.raises(PackVerificationError):
                import_rfkb_pack_v4(dst_store, attack_path, expected_public_key=expected_pk)

        cnt = int(dst_store.conn.execute("SELECT COUNT(*) FROM pack_priors").fetchone()[0])
        assert cnt == 0
    finally:
        src_store.close()
        dst_store.close()


def test_w20_attack4_nda_leakage_probes_across_surfaces(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "nda.sqlite3")
    try:
        now = utcnow()
        secret_tok = "NDA_ULTRA_SECRET_PROJECT_OMEGA"
        store.conn.execute("INSERT INTO roots (id, name, path, nda, options_json, added_at) VALUES ('r_pub','pub','pub',0,'{}',?)", (now,))
        store.conn.execute("INSERT INTO roots (id, name, path, nda, options_json, added_at) VALUES ('r_nda','nda','nda',1,'{}',?)", (now,))
        store.conn.execute("INSERT INTO files (file_id, root_id, rel_path, name, ext, size, mtime_ns, status, n_assets, scanned_at) VALUES ('f_nda','r_nda','s.json','s.json','.json',10,0,'ok',1,?)", (now,))
        store.conn.execute("INSERT INTO assets (asset_id, kind, title, text, fields_json, tags_json, locator, level, method, evidence_json, created_at) VALUES ('a_nda','design_point',?,?, '{}','[]','',1,'syn','{}',?)", (secret_tok, secret_tok, now))
        store.conn.execute("INSERT INTO file_assets (file_id, asset_id, ordinal) VALUES ('f_nda','a_nda',0)")
        store.conn.commit()

        # 4a) v4 export excludes roots.nda = 1 & nda=True records.
        p_v4 = tmp_path / "v4_nda.rfkb-pack"
        recs = _make_records(n_large=5, n_small=0) + [{"asset_id": "a_nda", "template": secret_tok, "band_bucket": "c_band", "substrate": "RO4350B", "fbw_pct": 55.0}]
        rep_v4 = export_rfkb_pack_v4(store, p_v4, signing_seed=_SEED_A, records=recs, rng_seed=3)
        assert rep_v4["n_nda_excluded"] == 1
        assert secret_tok not in _pack_dump(p_v4)

        # 4b) Standard export_pack excludes NDA asset.
        p_std = tmp_path / "std_nda.rfkb-pack"
        export_pack(store, p_std, nda_attestation=True)
        assert secret_tok not in _pack_dump(p_std)

        # 4c) Physics factory federated query excludes NDA root.
        nda_ds = tmp_path / "nda_ds"
        nda_ds.mkdir()
        (nda_ds / FACTORY_MANIFEST_NAME).write_text(json.dumps({"schema_version": "rfauto.physics_factory.v1"}), encoding="utf-8")
        (nda_ds / FACTORY_JSONL_NAME).write_text(json.dumps({"record_id": "s1", "template": "hairpin_bpf", "title": secret_tok}), encoding="utf-8")
        index_physics_factory_dataset(store, nda_ds, root_name="pf_nda", nda=True)
        fed = query_federated_physics_and_literature(store, query_text="omega")
        assert secret_tok not in json.dumps(fed)

        # 4d) Lineage bridge excludes NDA bundle.
        b_nda = tmp_path / "nda_lin.rfpack.zip"
        with zipfile.ZipFile(b_nda, "w") as zf:
            zf.writestr("manifest.json", json.dumps({"template_family": "phased_array"}))
            zf.writestr("hil_measurement.json", json.dumps({"cal_method": secret_tok, "status": "PASS"}))
        ingest_calibration_hil_lineage_bundle(store, b_nda, root_name="lin_nda", nda=True, session_id="s_nda")
        tr = trace_measurement_to_reverification(store)
        assert secret_tok not in json.dumps(tr)
    finally:
        store.close()


def test_w20_attack5_residual_secret_scrub_zero_byte_refusal(tmp_path: Path) -> None:
    # 5a) pack._assert_no_leaks refuses synthetic API token, private key, and home/drive paths.
    syn_key = "sk-" + "proj-" + ("A" * 40)
    with pytest.raises(ValueError):
        _assert_no_leaks(json.dumps({"note": syn_key}))
    with pytest.raises(ValueError):
        _assert_no_leaks(json.dumps({"pem": "-----BEGIN RSA " + "PRIVATE KEY-----"}))

    # 5b) export_rfkb_pack_v4 refuses write (0 bytes on disk) when clean_and_scan reports residual hit.
    store = Store.open(tmp_path / "sec.sqlite3")
    try:
        out = tmp_path / "refused_secret.rfkb-pack"
        with patch(
            "design_kb.federated_privacy.clean_and_scan",
            return_value=({}, [{"where": "groups[0]", "pattern": "residual_secret"}]),
        ):
            with pytest.raises(RuntimeError, match="zero bytes written"):
                export_rfkb_pack_v4(store, out, signing_seed=_SEED_A, records=_make_records(n_large=5, n_small=0))
        assert not out.exists()

        # 5c) Clean-subprocess zero-optional-dep import isolation.
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; import design_kb.federated_privacy; import design_kb.pack; assert 'rfauto' not in sys.modules",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr or proc.stdout
    finally:
        store.close()
