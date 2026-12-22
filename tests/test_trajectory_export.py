"""Tests for v0.3.0 offline verified SFT/DPO trajectory exporter."""

from __future__ import annotations

import ast
import json
import threading
import urllib.request
from pathlib import Path

import pytest
from typer.testing import CliRunner

from design_kb import trajectory_export as tx
from design_kb.cli import app
from design_kb.config import LibraryConfig
from design_kb.store import Store
from design_kb.web.server import build_app

runner = CliRunner()


def _seed_library(tmp_path: Path) -> Path:
    lib_dir = tmp_path / "lib"
    lib_dir.mkdir()
    store = Store.open(lib_dir / "dkb.sqlite3")
    now = "2026-12-22T00:00:00+00:00"

    # Two roots: one public, one NDA.
    store.conn.execute(
        "INSERT INTO roots (id, name, path, nda, options_json, added_at) VALUES (?, ?, ?, ?, ?, ?)",
        ("r_pub", "public_runs", "runs_pub", 0, "{}", now),
    )
    store.conn.execute(
        "INSERT INTO roots (id, name, path, nda, options_json, added_at) VALUES (?, ?, ?, ?, ?, ?)",
        ("r_nda", "secret_runs", "runs_nda", 1, "{}", now),
    )

    def add_file_and_asset(
        aid: str,
        root_id: str,
        rel_path: str,
        kind: str,
        title: str,
        fields: dict,
        text: str = "",
    ) -> None:
        fid = f"f_{aid}"
        store.conn.execute(
            "INSERT INTO files (file_id, root_id, rel_path, name, ext, size, mtime_ns, depth, level, status, scanned_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (fid, root_id, rel_path, rel_path, "json", 100, 1, 0, 1, "ok", now),
        )
        store.conn.execute(
            "INSERT INTO assets (asset_id, kind, title, text, fields_json, tags_json, locator, level, method, evidence_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (aid, kind, title, text, json.dumps(fields), "[]", rel_path, 1, "parser", "{}", now),
        )
        store.conn.execute(
            "INSERT INTO file_assets (file_id, asset_id, ordinal) VALUES (?, ?, 0)",
            (fid, aid),
        )

    # 1. Physics-verified good design (cost=0.10, s11_max_db=-24.0)
    add_file_and_asset(
        "a_phys_ok",
        "r_pub",
        "wilkinson_ok.json",
        "design_point",
        "Wilkinson Verified Good",
        {
            "template_family": "wilkinson_power_divider",
            "band_ghz": [2.3, 2.5],
            "substrate": "ro4350b",
            "solver": "hfss",
            "fidelity_tier": "hfss",
            "params": {"arm_len_mm": 19.2, "r_iso_ohm": 100.0},
            "cost": 0.10,
            "s11_max_db": -24.0,
            "contract_audit": {"physics_verified": True},
        },
    )

    # 2. Promoted good design (cost=0.15)
    add_file_and_asset(
        "a_promoted",
        "r_pub",
        "wilkinson_prom.json",
        "design_point",
        "Wilkinson Promoted",
        {
            "template_family": "wilkinson_power_divider",
            "band_ghz": [2.3, 2.5],
            "substrate": "ro4350b",
            "params": {"arm_len_mm": 19.4},
            "cost": 0.15,
            "s11_max_db": -20.0,
        },
    )
    store.conn.execute(
        "INSERT INTO promotions (asset_id, note, at) VALUES (?, ?, ?)",
        ("a_promoted", "Confirmed on bench", now),
    )

    # 3. Review-approved design (other template)
    add_file_and_asset(
        "a_rev_ok",
        "r_pub",
        "filter_ok.json",
        "verified_design",
        "BPF Approved",
        {
            "template_family": "microstrip_bpf",
            "band_ghz": [3.3, 3.7],
            "substrate": "ro4003c",
            "params": {"gap_mm": 0.25},
            "cost": 0.20,
        },
    )
    store.conn.execute(
        "INSERT INTO reviews (id, kind, asset_id, model, content, evidence, status, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        ("rev1", "summary", "a_rev_ok", "human", "Looks physically consistent", "{}", "approved", now),
    )

    # 4. Receipt-validated design
    add_file_and_asset(
        "a_rcpt_ok",
        "r_pub",
        "filter_rcpt.json",
        "design_run",
        "BPF Validated Receipt",
        {
            "template_family": "microstrip_bpf",
            "band_ghz": [3.3, 3.7],
            "params": {"gap_mm": 0.22},
            "cost": 0.25,
        },
    )
    store.conn.execute(
        "INSERT INTO outcome_receipts (receipt_id, source_asset_id, target_asset_id, outcome, run_id, notes, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("rc1", "a_rcpt_ok", "a_rev_ok", "validated", "run1", "Matched lab VNA", now),
    )

    # 5. Unverified design (worse margin than a_phys_ok and a_promoted)
    add_file_and_asset(
        "a_unver",
        "r_pub",
        "wilkinson_unver.json",
        "eval_point",
        "Wilkinson Unverified Worse",
        {
            "template_family": "wilkinson_power_divider",
            "band_ghz": [2.3, 2.5],
            "params": {"arm_len_mm": 17.0},
            "cost": 0.80,
            "s11_max_db": -9.0,
        },
    )

    # 6. Physics-refuted design
    add_file_and_asset(
        "a_phys_bad",
        "r_pub",
        "wilkinson_bad.json",
        "design_point",
        "Wilkinson Non-Passive",
        {
            "template_family": "wilkinson_power_divider",
            "band_ghz": [2.3, 2.5],
            "params": {"arm_len_mm": 16.5},
            "cost": 0.90,
            "s11_max_db": -6.0,
            "contract_audit": {"physics_verified": False},
        },
    )

    # 7. Receipt-refuted design (for microstrip_bpf)
    add_file_and_asset(
        "a_rcpt_bad",
        "r_pub",
        "filter_bad.json",
        "design_run",
        "BPF Refuted",
        {
            "template_family": "microstrip_bpf",
            "band_ghz": [3.3, 3.7],
            "params": {"gap_mm": 0.05},
            "cost": 1.20,
        },
    )
    store.conn.execute(
        "INSERT INTO outcome_receipts (receipt_id, source_asset_id, target_asset_id, outcome, run_id, notes, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("rc2", "a_rcpt_bad", "a_rcpt_bad", "refuted", "run2", "Over-coupled passband collapse", now),
    )

    # 8. NDA asset (must NEVER appear anywhere!)
    add_file_and_asset(
        "a_nda",
        "r_nda",
        "nda_design.json",
        "verified_design",
        "TOP_SECRET_NDA_ITEM",
        {
            "template_family": "wilkinson_power_divider",
            "band_ghz": [2.3, 2.5],
            "params": {"arm_len_mm": 99.9},
            "cost": 0.01,
            "contract_audit": {"physics_verified": True},
        },
    )

    # Approved design note for public wilkinson & an NDA-linked note that must be excluded.
    store.conn.execute(
        "INSERT INTO design_notes (note_id, scope_template, claim, status, origin, valid_at, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        ("n_pub", "wilkinson_power_divider", "Use 100 ohm isolation resistor for 2.4 GHz matching.", "approved", "human", now, now, now),
    )
    store.conn.execute(
        "INSERT INTO design_note_evidence (note_id, ordinal, asset_id, quote) VALUES (?, 0, ?, ?)",
        ("n_pub", "a_phys_ok", "r_iso_ohm=100"),
    )
    store.conn.execute(
        "INSERT INTO design_notes (note_id, scope_template, claim, status, origin, valid_at, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        ("n_nda", "wilkinson_power_divider", "LEAK_FROM_NDA_NOTE", "approved", "human", now, now, now),
    )
    store.conn.execute(
        "INSERT INTO design_note_evidence (note_id, ordinal, asset_id, quote) VALUES (?, 0, ?, ?)",
        ("n_nda", "a_nda", "secret"),
    )

    store.commit()
    store.close()
    return lib_dir


def test_trajectory_export_module_is_pure_stdlib_imports() -> None:
    path = Path(tx.__file__)
    tree = ast.parse(path.read_text(encoding="utf-8"))
    forbidden = {"numpy", "scipy", "PIL", "duckdb", "pyarrow", "rfauto", "rfauto_contract", "mcp"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] not in forbidden
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            assert node.module.split(".")[0] not in forbidden


def test_sft_verified_only_and_nda_exclusion(tmp_path: Path) -> None:
    lib_dir = _seed_library(tmp_path)
    out = tmp_path / "sft.jsonl"
    store = Store.open(lib_dir / "dkb.sqlite3")
    try:
        res = tx.export_trajectories(store, out, format="sft", verified_only=True)
    finally:
        store.close()

    assert res["format"] == "sft"
    assert res["emitted"] == 4
    assert res["excluded_nda"] == 1
    assert res["excluded_unverified"] == 1
    assert res["excluded_refuted"] == 2
    assert res["derived"] is True
    assert res["not_a_solver_result"] is True

    raw = out.read_text(encoding="utf-8")
    assert "TOP_SECRET_NDA_ITEM" not in raw
    assert "a_nda" not in raw
    assert "LEAK_FROM_NDA_NOTE" not in raw

    rows = [json.loads(line) for line in raw.splitlines() if line.strip()]
    assert len(rows) == 4
    for row in rows:
        assert row["derived"] is True
        assert row["not_a_solver_result"] is True
        assert [m["role"] for m in row["messages"]] == ["system", "user", "assistant"]
        assert row["verification_basis"]
        assert row["source_asset_ids"]
    wilk_row = next(r for r in rows if "a_phys_ok" in r["source_asset_ids"])
    assert "100 ohm isolation resistor" in wilk_row["messages"][2]["content"]


def test_sft_allow_unverified_and_template_limit(tmp_path: Path) -> None:
    lib_dir = _seed_library(tmp_path)
    out = tmp_path / "sft_all.jsonl"
    store = Store.open(lib_dir / "dkb.sqlite3")
    try:
        res = tx.export_trajectories(
            store,
            out,
            format="sft",
            verified_only=False,
            template="wilkinson_power_divider",
            limit=2,
        )
    finally:
        store.close()
    assert res["emitted"] == 2
    rows = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    assert all(r["template_family"] == "wilkinson_power_divider" for r in rows)


def test_dpo_pairs_refuted_and_margin_delta(tmp_path: Path) -> None:
    lib_dir = _seed_library(tmp_path)
    out = tmp_path / "dpo.jsonl"
    store = Store.open(lib_dir / "dkb.sqlite3")
    try:
        res = tx.export_trajectories(store, out, format="dpo", verified_only=True)
    finally:
        store.close()

    assert res["format"] == "dpo"
    assert res["emitted"] >= 3
    assert res["excluded_nda"] == 1
    rows = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    raw = out.read_text(encoding="utf-8")
    assert "a_nda" not in raw

    for row in rows:
        assert row["derived"] is True
        assert row["not_a_solver_result"] is True
        assert row["prompt"] and row["chosen"] and row["rejected"]
        assert row["rejection_reason"] in {
            "contract_physics_failed",
            "outcome_receipt_refuted",
            "worse_margin",
        }
        assert row["margin_delta"] is not None and row["margin_delta"] > 0

    # Verify wilkinson chosen vs refuted physics failed.
    wilk_pair = next(r for r in rows if r["template_family"] == "wilkinson_power_divider")
    assert wilk_pair["rejection_reason"] == "contract_physics_failed"
    assert abs(wilk_pair["margin_delta"] - 0.80) < 1e-6

    # Verify microstrip_bpf chosen vs receipt refuted.
    bpf_pair = next(r for r in rows if r["template_family"] == "microstrip_bpf")
    assert bpf_pair["rejection_reason"] == "outcome_receipt_refuted"


def test_sanitization_firewall_refuses_and_writes_zero_bytes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lib_dir = _seed_library(tmp_path)
    out = tmp_path / "refused.jsonl"
    secret_val = "sk-test-SUPERSECRETVALUE123456"

    def fake_clean_and_scan(value, *, where=""):  # type: ignore[no-untyped-def]
        return value, [{"where": "messages[2].content", "pattern": "token", "sample": secret_val}]

    monkeypatch.setattr(tx, "clean_and_scan", fake_clean_and_scan)
    store = Store.open(lib_dir / "dkb.sqlite3")
    try:
        with pytest.raises(tx.TrajectoryExportRefused) as exc_info:
            tx.export_trajectories(store, out, format="sft")
    finally:
        store.close()

    msg = str(exc_info.value)
    assert "token=1" in msg
    assert secret_val not in msg
    assert not out.exists()


def test_cli_export_trajectories_and_web_preview(tmp_path: Path) -> None:
    lib_dir = _seed_library(tmp_path)
    out = tmp_path / "cli_sft.jsonl"
    res = runner.invoke(
        app,
        ["--home", str(lib_dir), "export-trajectories", "--format", "sft", "--out", str(out), "--json"],
    )
    assert res.exit_code == 0, res.output
    data = json.loads(res.stdout)
    assert data["emitted"] == 4
    assert out.is_file()

    # Check read-only /api/trajectories/preview endpoint.
    cfg_path = lib_dir / "config.yaml"
    cfg_path.write_text(f"home: {lib_dir.as_posix()}\nroots: []\n", encoding="utf-8")
    _ = LibraryConfig.load(lib_dir)
    server, store = build_app(lib_dir, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/trajectories/preview?format=dpo&limit=5") as resp:
            assert resp.status == 200
            preview = json.loads(resp.read().decode("utf-8"))
        assert preview["format"] == "dpo"
        assert preview["emitted"] >= 3
        assert preview["derived"] is True
        assert preview["not_a_solver_result"] is True
        assert "deduped_count" in preview
        assert isinstance(preview["failure_mode_counts"], dict)
    finally:
        server.shutdown()
        server.server_close()
        store.close()


def test_dedupe_removes_duplicate_evals_and_prefers_strongest_verification(tmp_path: Path) -> None:
    lib_dir = tmp_path / "lib_dedupe"
    lib_dir.mkdir()
    store = Store.open(lib_dir / "dkb.sqlite3")
    now = "2026-12-22T00:00:00+00:00"
    store.conn.execute(
        "INSERT INTO roots (id, name, path, nda, options_json, added_at) VALUES (?, ?, ?, ?, ?, ?)",
        ("r_pub", "public_runs", "runs_pub", 0, "{}", now),
    )

    def add(aid: str, title: str, fields: dict, *, promoted: bool = False) -> None:
        fid = f"f_{aid}"
        store.conn.execute(
            "INSERT INTO files (file_id, root_id, rel_path, name, ext, size, mtime_ns, depth, level, status, scanned_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (fid, "r_pub", f"{aid}.json", f"{aid}.json", "json", 50, 1, 0, 1, "ok", now),
        )
        store.conn.execute(
            "INSERT INTO assets (asset_id, kind, title, text, fields_json, tags_json, locator, level, method, evidence_json, created_at) "
            "VALUES (?, 'design_point', ?, '', ?, '[]', ?, 1, 'parser', '{}', ?)",
            (aid, title, json.dumps(fields), f"{aid}.json", now),
        )
        store.conn.execute(
            "INSERT INTO file_assets (file_id, asset_id, ordinal) VALUES (?, ?, 0)",
            (fid, aid),
        )
        if promoted:
            store.conn.execute(
                "INSERT INTO promotions (asset_id, note, at) VALUES (?, 'ok', ?)",
                (aid, now),
            )

    dup_base = {
        "template_family": "wilkinson_power_divider",
        "band_ghz": [2.3, 2.5],
        "substrate": "ro4350b",
        "params": {"arm_len_mm": 19.2000000000001, "w_mm": 1.1},
        "cost": 0.12,
        "s11_max_db": -22.5,
    }
    # Earlier weak duplicate (promotion only, score=1)
    add("a_dup_0_weak", "Dup Weak", dict(dup_base), promoted=True)
    # Later strong duplicate (physics verified, score=8) with exact float equivalence
    add(
        "a_dup_1_strong",
        "Dup Strong",
        {
            **dup_base,
            "params": {"w_mm": 1.1, "arm_len_mm": 19.2},
            "contract_audit": {"physics_verified": True},
        },
    )
    # Later tie with same physics verification strength -> a_dup_1_strong wins by earliest asset_id
    add(
        "a_dup_2_tie",
        "Dup Tie",
        {
            **dup_base,
            "contract_audit": {"physics_verified": True},
        },
    )
    # Two distinct empty-param/metric records must not collapse because title differs
    add(
        "a_empty_1",
        "Concept Alpha",
        {"template_family": "patch_antenna", "contract_audit": {"physics_verified": True}},
    )
    add(
        "a_empty_2",
        "Concept Beta",
        {"template_family": "patch_antenna", "contract_audit": {"physics_verified": True}},
    )
    store.commit()

    try:
        out_dedup = tmp_path / "dedup.jsonl"
        res_dedup = tx.export_trajectories(store, out_dedup, format="sft", dedupe=True)
        assert res_dedup["dedupe"] is True
        assert res_dedup["deduped_count"] == 2
        assert res_dedup["emitted"] == 3
        rows = [json.loads(line) for line in out_dedup.read_text(encoding="utf-8").splitlines()]
        emitted_ids = [r["source_asset_ids"][0] for r in rows]
        assert emitted_ids == ["a_dup_1_strong", "a_empty_1", "a_empty_2"]

        preview = tx.preview_trajectories(store, format="sft", dedupe=True)
        assert preview["deduped_count"] == 2
        assert preview["emitted"] == 3

        out_raw = tmp_path / "nodedup.jsonl"
        res_raw = tx.export_trajectories(store, out_raw, format="sft", dedupe=False)
        assert res_raw["dedupe"] is False
        assert res_raw["deduped_count"] == 0
        assert res_raw["emitted"] == 5
    finally:
        store.close()

    # CLI --no-dedupe check
    cli_out = tmp_path / "cli_nodedup.jsonl"
    cli_res = runner.invoke(
        app,
        [
            "--home", str(lib_dir),
            "export-trajectories",
            "--format", "sft",
            "--no-dedupe",
            "--out", str(cli_out),
            "--json",
        ],
    )
    assert cli_res.exit_code == 0, cli_res.output
    cli_data = json.loads(cli_res.stdout)
    assert cli_data["deduped_count"] == 0
    assert cli_data["emitted"] == 5


def test_stratified_dpo_balances_failure_modes_and_reports_counts(tmp_path: Path) -> None:
    lib_dir = tmp_path / "lib_strat"
    lib_dir.mkdir()
    store = Store.open(lib_dir / "dkb.sqlite3")
    now = "2026-12-22T00:00:00+00:00"
    store.conn.execute(
        "INSERT INTO roots (id, name, path, nda, options_json, added_at) VALUES (?, ?, ?, ?, ?, ?)",
        ("r_pub", "public_runs", "runs_pub", 0, "{}", now),
    )

    def add(aid: str, title: str, fields: dict) -> None:
        fid = f"f_{aid}"
        store.conn.execute(
            "INSERT INTO files (file_id, root_id, rel_path, name, ext, size, mtime_ns, depth, level, status, scanned_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (fid, "r_pub", f"{aid}.json", f"{aid}.json", "json", 50, 1, 0, 1, "ok", now),
        )
        store.conn.execute(
            "INSERT INTO assets (asset_id, kind, title, text, fields_json, tags_json, locator, level, method, evidence_json, created_at) "
            "VALUES (?, 'design_point', ?, '', ?, '[]', ?, 1, 'parser', '{}', ?)",
            (aid, title, json.dumps(fields), f"{aid}.json", now),
        )
        store.conn.execute(
            "INSERT INTO file_assets (file_id, asset_id, ordinal) VALUES (?, ?, 0)",
            (fid, aid),
        )

    for i in range(6):
        add(
            f"p_ok_{i}",
            f"Patch Good {i}",
            {
                "template_family": "patch_ant",
                "band_ghz": [2.4, 2.5],
                "params": {"len_mm": 28.0 + 0.1 * i},
                "cost": 0.10 + 0.01 * i,
                "contract_audit": {"physics_verified": True},
            },
        )
    # Highest cost (largest margin_delta): greedy mode would pick ONLY this one!
    add(
        "p_rej_passivity",
        "Patch Non-Passive",
        {
            "template_family": "patch_ant",
            "band_ghz": [2.4, 2.5],
            "params": {"len_mm": 20.0},
            "cost": 1.90,
            "contract_audit": {
                "physics_verified": False,
                "failed_checks": ["passivity_axiom"],
                "root_causes": [{"code": "sigma_max_gt_1"}],
            },
        },
    )
    add(
        "p_rej_spec",
        "Patch Spec Miss",
        {
            "template_family": "patch_ant",
            "band_ghz": [2.4, 2.5],
            "params": {"len_mm": 22.0},
            "cost": 1.50,
            "contract_audit": {
                "physics_verified": False,
                "failed_checks": ["s11_in_band_mask"],
                "root_causes": ["return loss spec miss"],
            },
        },
    )
    add(
        "p_rej_note",
        "Patch Receipt Refuted",
        {
            "template_family": "patch_ant",
            "band_ghz": [2.4, 2.5],
            "params": {"len_mm": 24.0},
            "cost": 1.20,
        },
    )
    store.conn.execute(
        "INSERT INTO outcome_receipts (receipt_id, source_asset_id, target_asset_id, outcome, run_id, notes, created_at) "
        "VALUES ('rc_p', 'p_rej_note', 'p_rej_note', 'refuted', 'run_p', 'Lab mismatch', ?)",
        (now,),
    )
    store.commit()

    try:
        out_lim = tmp_path / "dpo_lim.jsonl"
        res_lim = tx.export_trajectories(store, out_lim, format="dpo", limit=3, stratify_dpo=True)
        assert res_lim["emitted"] == 3
        assert res_lim["failure_mode_counts"] == {
            "passivity_violation": 1,
            "refuted_note": 1,
            "spec_miss": 1,
        }

        out_full = tmp_path / "dpo_full.jsonl"
        res_full = tx.export_trajectories(store, out_full, format="dpo", stratify_dpo=True)
        assert res_full["emitted"] == 6
        assert res_full["failure_mode_counts"] == {
            "passivity_violation": 2,
            "refuted_note": 1,
            "spec_miss": 2,
            "worse_margin": 1,
        }
        rows = [json.loads(line) for line in out_full.read_text(encoding="utf-8").splitlines()]
        assert {r["failure_mode"] for r in rows} == {
            "passivity_violation",
            "spec_miss",
            "refuted_note",
            "worse_margin",
        }

        out_greedy = tmp_path / "dpo_greedy.jsonl"
        res_greedy = tx.export_trajectories(store, out_greedy, format="dpo", stratify_dpo=False)
        assert res_greedy["emitted"] == 6
        assert res_greedy["failure_mode_counts"] == {"passivity_violation": 6}
    finally:
        store.close()

    # Check worse_margin fallback in baseline seeded library.
    base_lib = _seed_library(tmp_path)
    store_b = Store.open(base_lib / "dkb.sqlite3")
    try:
        prev = tx.preview_trajectories(store_b, format="dpo", limit=10, stratify_dpo=True)
        assert "worse_margin" in prev["failure_mode_counts"]
        assert "refuted_note" in prev["failure_mode_counts"]
    finally:
        store_b.close()

    # CLI --no-stratify-dpo check
    cli_out = tmp_path / "cli_greedy.jsonl"
    cli_res = runner.invoke(
        app,
        [
            "--home", str(lib_dir),
            "export-trajectories",
            "--format", "dpo",
            "--no-stratify-dpo",
            "--out", str(cli_out),
            "--json",
        ],
    )
    assert cli_res.exit_code == 0, cli_res.output
    cli_data = json.loads(cli_res.stdout)
    assert cli_data["stratify_dpo"] is False
    assert cli_data["failure_mode_counts"] == {"passivity_violation": 6}
