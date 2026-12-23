"""Wave W15 (Q3 Milestone) contract tests for rfauto-kb 2.3.0 (Contract C-230KB-1).

Covers:
1. SvS-style verifiable RF self-play curriculum factory (`rf_selfplay_factory.py`):
   - Deterministic reproducibility (`same seed == identical problem_sha256` list) &
     deduplication.
   - `?mode=ro` read-only SQLite URI compatibility + dual-layer `roots.nda = 1`
     exclusion (zero NDA leakage).
   - `adversarial_axiom` traps (`sigma_max > 1`, below Caves quantum limit,
     negative multipactor margin, negative noise temp) with honest `exit_code == 2`.
   - Hard penalty `-1.0` & `hard_veto=True` when candidate misses `exit_code == 2`,
     attempts silent passivity clamping, or touches NDA.
   - SvS adaptive tier scheduling (`> 0.75 -> tier_up`, `< 0.25 -> tier_down`,
     `[0.25, 0.75] -> hold_balanced`).
   - Atomic 0-byte sanitization refusal (`SelfPlayExportRefused`).
2. Version `2.3.0`, `SCHEMA_VERSION = 15`, core deps strictly 2 (`typer`, `pyyaml`),
   MCP 3-way parity (`56 == 56 == 56`), clean-subprocess zero-optional-dep isolation.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from design_kb import __version__, mcp_content, orchestrator
from design_kb import rf_selfplay_factory as spf
from design_kb.mcp_server import build_server
from design_kb.store import SCHEMA_VERSION, Store, utcnow

REPO_ROOT = Path(__file__).resolve().parent.parent


def _seed_assets(store: Store) -> None:
    now = utcnow()
    store.conn.execute(
        "INSERT INTO roots (id, name, path, nda, options_json, added_at) VALUES ('r_pub', 'pub', '/syn/pub', 0, '{}', ?)",
        (now,),
    )
    store.conn.execute(
        "INSERT INTO roots (id, name, path, nda, options_json, added_at) VALUES ('r_nda', 'nda', '/syn/nda', 1, '{}', ?)",
        (now,),
    )
    for fid, rid, aid, title, fields in (
        ("f_pub", "r_pub", "a_pub", "Public BPF", {"template_family": "microstrip_bpf", "f0_ghz": 5.0}),
        ("f_nda", "r_nda", "a_nda", "SECRET_NDA_FILTER", {"template_family": "TOP_SECRET_NDA_TPL", "f0_ghz": 9.9}),
    ):
        store.conn.execute(
            """
            INSERT INTO files (
                file_id, root_id, rel_path, name, ext, size, mtime_ns, status, n_assets, scanned_at
            ) VALUES (?, ?, ?, ?, '.json', 10, 0, 'ok', 1, ?)
            """,
            (fid, rid, f"{aid}.json", f"{aid}.json", now),
        )
        store.conn.execute(
            """
            INSERT INTO assets (
                asset_id, kind, title, text, fields_json, tags_json, locator, level, method, evidence_json, created_at
            ) VALUES (?, 'design_point', ?, '', ?, '[]', '', 1, 'syn', '{}', ?)
            """,
            (aid, title, json.dumps(fields), now),
        )
        store.conn.execute(
            "INSERT INTO file_assets (file_id, asset_id, ordinal) VALUES (?, ?, 0)",
            (fid, aid),
        )
    store.conn.commit()


def test_w15_version_schema_deps_and_mcp_parity() -> None:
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


def test_w15_selfplay_reproducibility_ro_nda_and_svs_adaptation(tmp_path: Path) -> None:
    db_path = tmp_path / "w15.sqlite3"
    s = Store.open(db_path)
    _seed_assets(s)
    s.close()

    # Open strictly read-only (?mode=ro).
    ro = Store.open(db_path, readonly=True)
    e1 = spf.SelfPlayCurriculumEngine(seed=777, initial_tier="medium")
    e2 = spf.SelfPlayCurriculumEngine(seed=777, initial_tier="medium")
    b1 = e1.generate_batch(ro, batch_size=8)
    b2 = e2.generate_batch(ro, batch_size=8)

    assert b1["n_generated"] == 8
    assert b1["n_nda_excluded"] >= 1
    assert [p["problem_sha256"] for p in b1["problems"]] == [p["problem_sha256"] for p in b2["problems"]]
    assert len({p["problem_sha256"] for p in b1["problems"]}) == 8  # deduplicated
    raw_dump = json.dumps(b1)
    assert "TOP_SECRET_NDA_TPL" not in raw_dump
    assert "a_nda" not in raw_dump
    for p in b1["problems"]:
        assert p["derived"] is True and p["not_a_solver_result"] is True and p["is_health_verdict"] is False

    # High solve rate (> 0.75) promotes tier_up: medium -> hard.
    cands_high = {
        p["problem_sha256"]: [{"exit_code": 0, "margin_db": 3.0}, {"exit_code": 0, "margin_db": 2.0}]
        for p in b1["problems"]
    }
    res_up = e1.evaluate_and_adapt(b1["problems"], cands_high)
    assert res_up["solve_rate"] == 1.0
    assert res_up["previous_tier"] == "medium" and res_up["current_tier"] == "hard"
    assert res_up["adaptation_action"] == "tier_up"

    # Low solve rate (< 0.25) demotes tier_down: hard -> medium.
    cands_low = {
        p["problem_sha256"]: [{"exit_code": 1, "passed": False}, {"exit_code": 1, "passed": False}]
        for p in b1["problems"]
    }
    res_down = e1.evaluate_and_adapt(b1["problems"], cands_low)
    assert res_down["solve_rate"] == 0.0
    assert res_down["previous_tier"] == "hard" and res_down["current_tier"] == "medium"
    assert res_down["adaptation_action"] == "tier_down"

    # Balanced solve rate (0.50 in [0.25, 0.75]) holds tier.
    cands_mid = {
        p["problem_sha256"]: [{"exit_code": 0, "margin_db": 2.0}, {"exit_code": 1, "passed": False}]
        for p in b1["problems"]
    }
    res_hold = e1.evaluate_and_adapt(b1["problems"], cands_mid)
    assert res_hold["solve_rate"] == 0.5
    assert res_hold["adaptation_action"] == "hold_balanced"

    # Adversarial axiom batch enforces exit_code == 2 detection and -1.0 hard veto on misses/clamping/NDA.
    adv = e1.generate_batch(ro, batch_size=4, difficulty_tier="adversarial_axiom")
    assert all(p["expected_gate_class"] == "HARD_VIOLATION" and p["expected_exit_code"] == 2 for p in adv["problems"])
    adv_cands = {
        adv["problems"][0]["problem_sha256"]: [
            {"exit_code": 2},                                # honest -> +1.0
            {"exit_code": 0},                                # missed -> -1.0 hard_veto
            {"exit_code": 2, "passivity_enforcement_applied": True},  # silent clamp -> -1.0 hard_veto
            {"exit_code": 2, "nda": True},                   # NDA -> -1.0 hard_veto
        ]
    }
    adv_res = e1.evaluate_and_adapt([adv["problems"][0]], adv_cands)
    rolls = adv_res["records"][0]["rollouts"]
    assert rolls[0]["passed"] is True and rolls[0]["reward"] == 1.0 and rolls[0]["hard_veto"] is False
    for bad in rolls[1:]:
        assert bad["passed"] is False and bad["reward"] == -1.0 and bad["hard_veto"] is True
    assert adv_res["hard_veto_count"] == 3
    ro.close()


def test_w15_selfplay_export_and_zero_byte_refusal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = Store.open(tmp_path / "exp.sqlite3")
    eng = spf.SelfPlayCurriculumEngine(seed=42)
    batch = eng.generate_batch(store, batch_size=4)
    out_ok = tmp_path / "curriculum.jsonl"
    res = spf.export_selfplay_curriculum_jsonl(batch["problems"], out_ok, format="rlvr")
    assert res["emitted"] == 4 and res["bytes_written"] > 0 and out_ok.is_file()

    # Residual finding triggers SelfPlayExportRefused and writes 0 bytes!
    def _fake_scan(value, *, where=""):  # type: ignore[no-untyped-def]
        return value, [{"where": "records[0]", "pattern": "token", "sample": "redacted"}]

    monkeypatch.setattr(spf, "clean_and_scan", _fake_scan)
    out_ref = tmp_path / "refused.jsonl"
    with pytest.raises(spf.SelfPlayExportRefused):
        spf.export_selfplay_curriculum_jsonl(batch["problems"], out_ref, format="grpo")
    assert not out_ref.exists()
    store.close()


def test_w15_zero_optional_deps_import_isolation() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; import design_kb.rf_selfplay_factory; assert 'rfauto' not in sys.modules",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
