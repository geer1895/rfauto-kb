"""Wave W12 (Q2 Milestone) contract tests for rfauto-kb 2.0.0a1 (Contract C-200KB-A1).

Covers:
1. Schema v15 idempotent migration (`v14 -> v15`) creating `agent_episodes` and
   `episode_steps` without losing any existing v14 rows; repeated opens stay idempotent.
2. Pure-stdlib 5-signal deterministic Step-Level PRM (`step_prm.py`):
   - `signal_physics` (`0 -> +1.0`, `1 -> -0.25`, `2 -> -1.0` hard veto),
   - `signal_margin_delta` (`tanh` across adjacent `margin_db`, `0.0` when absent),
   - `signal_schema` (`NaN`/`Inf` -> `-1.0`),
   - `signal_provenance` (grounded `evidence_asset_id` / SHA-256),
   - `signal_safety` (`roots.nda = 1` -> `-1.0`, marks parent episode `nda_clean = 0`).
3. Upgraded `trajectory_export.py` supporting `step_prm` and `prm_dpo` across
   `layout`, `circuit`, and `solver_config` domains, hard-excluding `nda_clean = 0`
   and live `roots.nda = 1` assets, and atomic 0-byte refusal on sanitization hit.
4. Version `2.0.0a1`, `SCHEMA_VERSION = 15`, core deps strictly 2 (`typer`, `pyyaml`),
   MCP 3-way parity (`56 == 56 == 56`), zero-optional-dep import isolation.
"""

from __future__ import annotations

import json
import math
import sys
import tomllib
from pathlib import Path

import pytest

from design_kb import __version__, mcp_content, orchestrator
from design_kb import step_prm as sprm
from design_kb import trajectory_export as texp
from design_kb.mcp_server import build_server
from design_kb.store import SCHEMA_VERSION, Store, utcnow

REPO_ROOT = Path(__file__).resolve().parent.parent


def _seed_asset(
    store: Store,
    *,
    root_name: str,
    rel_path: str,
    nda: bool,
    asset_id: str,
    title: str,
    text: str,
) -> None:
    row = store.conn.execute("SELECT id FROM roots WHERE name = ?", (root_name,)).fetchone()
    if row is None:
        root_id = f"root_{root_name}"
        store.conn.execute(
            "INSERT INTO roots (id, name, path, nda, options_json, added_at) VALUES (?, ?, ?, ?, '{}', ?)",
            (root_id, root_name, f"/synthetic/{root_name}", 1 if nda else 0, utcnow()),
        )
    else:
        root_id = str(row[0])
    file_id = f"file_{asset_id}"
    now = utcnow()
    store.conn.execute(
        """
        INSERT INTO files (
            file_id, root_id, rel_path, name, ext, size, mtime_ns,
            status, n_assets, scanned_at
        ) VALUES (?, ?, ?, ?, '.md', ?, 0, 'ok', 1, ?)
        """,
        (file_id, root_id, rel_path, rel_path, len(text), now),
    )
    store.conn.execute(
        """
        INSERT INTO assets (
            asset_id, kind, title, text, fields_json, tags_json, locator,
            level, method, evidence_json, created_at
        ) VALUES (?, 'document', ?, ?, '{}', '[]', '', 1, 'synthetic', '{}', ?)
        """,
        (asset_id, title, text, now),
    )
    store.conn.execute(
        "INSERT INTO file_assets (file_id, asset_id, ordinal) VALUES (?, ?, 0)",
        (file_id, asset_id),
    )
    store.conn.commit()


def test_w12_version_schema_deps_and_mcp_parity() -> None:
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


def test_w12_schema_v14_to_v15_idempotent_migration(tmp_path: Path) -> None:
    db_path = tmp_path / "mig_v14.sqlite3"
    s0 = Store.open(db_path)
    _seed_asset(
        s0,
        root_name="pub",
        rel_path="kept.md",
        nda=False,
        asset_id="a_kept",
        title="Existing v14 row",
        text="Must survive v14 to v15 migration intact.",
    )
    # Simulate an older v14 database by dropping v15 tables and setting user_version = 14.
    s0.conn.execute("DROP TABLE IF EXISTS episode_steps")
    s0.conn.execute("DROP TABLE IF EXISTS agent_episodes")
    s0.conn.execute("PRAGMA user_version = 14")
    s0.conn.commit()
    s0.close()

    # Reopen should upgrade cleanly to v15 preserving all existing rows.
    s1 = Store.open(db_path)
    assert s1.conn.execute("PRAGMA user_version").fetchone()[0] == 15
    tables = {
        r[0] for r in s1.conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    }
    assert "agent_episodes" in tables
    assert "episode_steps" in tables
    assert s1.conn.execute("SELECT COUNT(*) FROM assets WHERE asset_id = 'a_kept'").fetchone()[0] == 1
    s1.close()

    # Second open is 100% idempotent.
    s2 = Store.open(db_path)
    assert s2.conn.execute("PRAGMA user_version").fetchone()[0] == 15
    assert s2.conn.execute("SELECT COUNT(*) FROM assets WHERE asset_id = 'a_kept'").fetchone()[0] == 1
    s2.close()


def test_w12_step_prm_five_signals_and_hard_vetoes(tmp_path: Path) -> None:
    store = Store.open(tmp_path / "prm.sqlite3")
    _seed_asset(
        store,
        root_name="pub",
        rel_path="pub.md",
        nda=False,
        asset_id="asset_pub",
        title="Public run",
        text="Passband S11 = -18 dB",
    )
    _seed_asset(
        store,
        root_name="nda_root",
        rel_path="secret.md",
        nda=True,
        asset_id="asset_nda",
        title="Secret run",
        text="Proprietary stackup",
    )

    # Good step with exit_code=0, positive margin gain, full envelope, grounded asset, safe.
    good = sprm.score_step_prm(
        {
            "action_kind": "tune_width",
            "tool_name": "rfauto_contract.check",
            "input": {"width_mm": 1.2},
            "output": {"contract_exit_code": 0, "margin_db": 4.0},
            "evidence_asset_id": "asset_pub",
        },
        prev_margin_db=1.0,
        nda_assets={"asset_nda"},
        known_asset_ids={"asset_pub"},
    )
    assert good["signal_physics"] == 1.0
    assert abs(good["signal_margin_delta"] - math.tanh(3.0 / 5.0)) < 1e-5
    assert good["signal_schema"] == 1.0
    assert good["signal_provenance"] == 1.0
    assert good["signal_safety"] == 1.0
    assert good["hard_veto"] is False
    assert good["step_prm_score"] > 0.85
    assert good["derived"] is True and good["not_a_solver_result"] is True and good["is_health_verdict"] is False

    # exit_code == 2 physics hard violation must cap score <= -0.5 and flag hard_veto.
    phys_bad = sprm.score_step_prm(
        {
            "action_kind": "solve",
            "tool_name": "rfauto_helm.solve",
            "input": {"n_freqs": 51},
            "output": {"contract_exit_code": 2, "margin_db": 2.0},
            "evidence_asset_id": "asset_pub",
        },
        prev_margin_db=1.0,
        nda_assets={"asset_nda"},
        known_asset_ids={"asset_pub"},
    )
    assert phys_bad["signal_physics"] == -1.0
    assert phys_bad["hard_veto"] is True
    assert phys_bad["step_prm_score"] <= -0.5
    assert "physics_hard_violation_exit_2" in phys_bad["hard_veto_reasons"]

    # Non-finite NaN inside output must drive signal_schema == -1.0.
    nan_bad = sprm.score_step_prm(
        {
            "action_kind": "parse",
            "tool_name": "dkb.read",
            "input": {},
            "output": {"value": float("nan")},
        },
        nda_assets={"asset_nda"},
        known_asset_ids={"asset_pub"},
    )
    assert nan_bad["signal_schema"] == -1.0

    # NDA touch triggers signal_safety == -1.0, score == -1.0, and marks episode nda_clean=0.
    ep_nda = sprm.record_agent_episode(
        store,
        episode_id="ep_secret",
        domain="layout",
        template="microstrip_bpf",
        steps=[
            {
                "action_kind": "read_stackup",
                "tool_name": "dkb.read",
                "input": {},
                "output": {"contract_exit_code": 0},
                "evidence_asset_id": "asset_nda",
            }
        ],
    )
    assert ep_nda["nda_clean"] is False
    assert ep_nda["steps"][0]["signal_safety"] == -1.0
    assert ep_nda["steps"][0]["step_prm_score"] == -1.0

    q = sprm.query_agent_episodes(store)
    assert q["n_episodes"] == 0
    assert q["n_nda_excluded"] == 1
    store.close()


def test_w12_trajectory_export_step_prm_domains_nda_and_zero_byte_refusal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = Store.open(tmp_path / "traj_w12.sqlite3")
    _seed_asset(
        store,
        root_name="pub",
        rel_path="pub.md",
        nda=False,
        asset_id="asset_pub",
        title="Public design",
        text="Clean RF simulation result",
    )
    _seed_asset(
        store,
        root_name="secret",
        rel_path="secret.md",
        nda=True,
        asset_id="asset_nda",
        title="Secret design",
        text="Confidential proprietary NDA layout",
    )

    # Record clean episodes across all 3 requested domains: layout, circuit, solver_config.
    for dom, tpl in (
        ("layout", "microstrip_bpf"),
        ("circuit", "wilkinson"),
        ("solver_config", "cavity_filter"),
    ):
        sprm.record_agent_episode(
            store,
            episode_id=f"ep_{dom}",
            domain=dom,
            template=tpl,
            band="2.4-2.5 GHz",
            steps=[
                {
                    "action_kind": "bad_try",
                    "tool_name": f"{dom}.apply",
                    "input": {"step": 0},
                    "output": {"contract_exit_code": 2, "margin_db": -3.0},
                    "evidence_asset_id": "asset_pub",
                },
                {
                    "action_kind": "good_try",
                    "tool_name": f"{dom}.apply",
                    "input": {"step": 1},
                    "output": {"contract_exit_code": 0, "margin_db": 4.5},
                    "evidence_asset_id": "asset_pub",
                },
            ],
        )

    # Dirty NDA episode must NEVER be exported.
    sprm.record_agent_episode(
        store,
        episode_id="ep_dirty_layout",
        domain="layout",
        template="microstrip_bpf",
        steps=[
            {
                "action_kind": "leak_try",
                "tool_name": "layout.apply",
                "input": {"secret": "proprietary_nda_token"},
                "output": {"contract_exit_code": 0, "margin_db": 99.0},
                "evidence_asset_id": "asset_nda",
            }
        ],
    )

    # Export step_prm JSONL.
    out_step = tmp_path / "step_prm.jsonl"
    rep_step = texp.export_trajectories(store, out_step, format="step_prm")
    assert rep_step["emitted"] == 6
    assert rep_step["excluded_nda"] == 1
    assert rep_step["derived"] is True and rep_step["is_health_verdict"] is False
    step_text = out_step.read_text(encoding="utf-8")
    assert "ep_dirty_layout" not in step_text
    assert "proprietary_nda_token" not in step_text

    # Export prm_dpo preference pairs across layout / circuit / solver_config.
    out_dpo = tmp_path / "prm_dpo.jsonl"
    rep_dpo = texp.export_trajectories(store, out_dpo, format="prm_dpo")
    assert rep_dpo["emitted"] == 3
    assert rep_dpo["excluded_nda"] == 1
    pairs = [json.loads(line) for line in out_dpo.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert {p["domain"] for p in pairs} == {"layout", "circuit", "solver_config"}
    for p in pairs:
        assert p["chosen_score"] > p["rejected_score"]
        assert p["rejected"]["hard_veto"] is True
        assert p["derived"] is True and p["is_health_verdict"] is False

    # Domain filter works cleanly.
    prev_layout = texp.preview_trajectories(store, format="prm_dpo", domain="layout")
    assert prev_layout["emitted"] == 1 and prev_layout["records"][0]["domain"] == "layout"

    # 1. Default clean_and_scan scrubs token cleanly from exported JSONL.
    fake_tok = "sk-" + "proj" + "-" + "A1B2C3D4E5F6G7H8I9J0K1L2M3N4O5P6"
    sprm.record_agent_episode(
        store,
        episode_id="ep_secret_leak_test",
        domain="circuit",
        template="leak_tpl",
        steps=[
            {
                "action_kind": "oops",
                "tool_name": "circuit.run",
                "input": {"note": f"key={fake_tok}"},
                "output": {"contract_exit_code": 0},
                "evidence_asset_id": "asset_pub",
            }
        ],
    )
    out_scrubbed = tmp_path / "scrubbed.jsonl"
    texp.export_trajectories(store, out_scrubbed, format="step_prm")
    assert fake_tok not in out_scrubbed.read_text(encoding="utf-8")

    # 2. Residual finding from clean_and_scan triggers TrajectoryExportRefused and writes 0 bytes!
    def _residual_clean_and_scan(value, *, where=""):  # type: ignore[no-untyped-def]
        return value, [{"where": "steps[0].input", "pattern": "token", "sample": fake_tok}]

    monkeypatch.setattr(texp, "clean_and_scan", _residual_clean_and_scan)
    out_refused = tmp_path / "refused.jsonl"
    with pytest.raises(texp.TrajectoryExportRefused) as exc_info:
        texp.export_trajectories(store, out_refused, format="step_prm")
    assert "token=1" in str(exc_info.value)
    assert fake_tok not in str(exc_info.value)
    assert not out_refused.exists()
    store.close()


def test_w12_zero_optional_deps_import_isolation() -> None:
    for mod in ("design_kb.step_prm", "design_kb.trajectory_export"):
        __import__(mod)
    assert "rfauto" not in sys.modules
