from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any

import anyio
import pytest
from typer.testing import CliRunner

from design_kb import service
from design_kb.cli import app
from design_kb.config import LibraryConfig, RootConfig
from design_kb.contracts import AssetDraft, FileRecord, Level
from design_kb.graph import build as build_graph
from design_kb.memory import add_note, approve_note
from design_kb.store import Store
from design_kb.waveform_features import extract_waveform_features, upsert_waveform_features

runner = CliRunner()


def _run_cli(home: Path, *args: str, expect: int = 0):
    res = runner.invoke(app, ["--home", str(home), *args], catch_exceptions=False)
    assert res.exit_code == expect, f"cmd={args} exit={res.exit_code}\nstdout={res.stdout}\nstderr={res.stderr}"
    return res


def _write_s2p(path: Path, f_min_ghz: float = 2.0, f_max_ghz: float = 3.0, n: int = 21, dip_ghz: float = 2.45) -> None:
    lines = ["# GHZ S DB R 50"]
    for i in range(n):
        f = f_min_ghz + (f_max_ghz - f_min_ghz) * i / (n - 1)
        s11 = -3.0 - 22.0 * math.exp(-((f - dip_ghz) / 0.12) ** 2)
        s21 = -3.2 - 1.5 * ((f - dip_ghz) ** 2)
        lines.append(f"{f:.6f} {s11:.4f} -45.0 {s21:.4f} -90.0 {s21:.4f} -90.0 {s11:.4f} -45.0")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _seed_library(home: Path, root_dir: Path) -> dict[str, Any]:
    root_dir.mkdir(parents=True, exist_ok=True)
    curve_a = root_dir / "wpd_a.s2p"
    curve_b = root_dir / "wpd_b.s2p"
    _write_s2p(curve_a, dip_ghz=2.40)
    _write_s2p(curve_b, dip_ghz=2.50)

    cfg = LibraryConfig.load(home)
    cfg.roots.append(RootConfig(name="lab", path=root_dir))
    cfg.save()

    store = Store.open(home / "dkb.sqlite3")
    store.upsert_root("lab", "lab", str(root_dir), False, {})
    fid_a = store.upsert_file(
        FileRecord(
            path=curve_a, rel_path="wpd_a.s2p", name="wpd_a.s2p", ext="s2p",
            size=curve_a.stat().st_size, mtime_ns=curve_a.stat().st_mtime_ns,
            content_sha256="hash_a", root_id="lab", root_path=root_dir,
        )
    )
    fid_b = store.upsert_file(
        FileRecord(
            path=curve_b, rel_path="wpd_b.s2p", name="wpd_b.s2p", ext="s2p",
            size=curve_b.stat().st_size, mtime_ns=curve_b.stat().st_mtime_ns,
            content_sha256="hash_b", root_id="lab", root_path=root_dir,
        )
    )

    def _put(fid: str, draft: AssetDraft, sha: str = "sha") -> str:
        return store.add_asset(fid, draft, connector_id="test", connector_version="1", content_sha256=sha)

    tpl = "wilkinson_power_divider"
    run_hfss = _put(
        fid_a,
        AssetDraft(
            kind="design_run",
            title="WPD HFSS run 1",
            text="wilkinson hfss run 2.4 GHz rogers4350b",
            method="test",
            level=Level.PARSED,
            fields={
                "run_id": "run_hfss_1",
                "template_family": tpl,
                "band_ghz": [2.3, 2.5],
                "substrate": "rogers4350b",
                "channel": "hfss",
                "fidelity_tier": "hfss",
                "bounds": {"arm_len_mm": {"low": 16.0, "high": 22.0}, "w_mm": {"low": 1.0, "high": 2.0}},
                "commit": "abc1111",
                "integrity": {"status": "ok"},
                "params": {"arm_len_mm": 19.0, "w_mm": 1.5},
                "cost": 0.42,
                "verdict": "pass",
                "contract_audit": {"physics_verified": True},
            },
        ),
        "run_hfss_1",
    )
    run_fake = _put(
        fid_a,
        AssetDraft(
            kind="design_run",
            title="WPD fake run",
            text="wilkinson fake stand-in run",
            method="test",
            level=Level.PARSED,
            fields={
                "run_id": "run_fake_1",
                "template_family": tpl,
                "band_ghz": [2.3, 2.5],
                "substrate": "rogers4350b",
                "channel": "fake",
                "fidelity_tier": "fake",
                "bounds": {"arm_len_mm": {"low": 15.0, "high": 25.0}},
                "commit": "def2222",
                "integrity": {"status": "ok"},
                "params": {"arm_len_mm": 20.0, "w_mm": 1.4},
                "cost": 0.10,
                "verdict": "pass",
            },
        ),
        "run_fake_1",
    )

    ep_ids: list[str] = []
    for idx, (arm, w, cost, audit) in enumerate([
        (18.0, 1.5, 0.50, {"physics_verified": True}),
        (19.0, 1.5, 0.25, {"physics_verified": True}),
        (20.0, 1.5, 0.40, {"physics_verified": True}),
        (19.0, 1.2, 0.35, {"physics_verified": True}),
        (19.0, 1.8, 0.60, {"physics_verified": True}),
        (17.5, 1.3, 0.05, {"physics_verified": False}),  # contract unverified
    ]):
        ep = _put(
            fid_a,
            AssetDraft(
                kind="eval_point",
                title=f"WPD pt {idx}",
                text=f"eval point {idx}",
                method="test",
                level=Level.PARSED,
                fields={
                    "run_id": "run_hfss_1",
                    "template_family": tpl,
                    "trial_number": idx,
                    "params": {"arm_len_mm": arm, "w_mm": w},
                    "cost": cost,
                    "channel": "hfss",
                    "fidelity_tier": "hfss",
                    "band_ghz": [2.3, 2.5],
                    "substrate": "rogers4350b",
                    "contract_audit": audit,
                },
            ),
            f"ep_{idx}",
        )
        ep_ids.append(ep)

    # One promoted point (the worst cost, so promotion visibly overrides cost ordering).
    store.promote(ep_ids[4], "engineer favorite")

    # One fake eval point.
    ep_fake = _put(
        fid_a,
        AssetDraft(
            kind="eval_point",
            title="WPD fake pt",
            text="fake eval point",
            method="test",
            level=Level.PARSED,
            fields={
                "run_id": "run_fake_1",
                "template_family": tpl,
                "trial_number": 99,
                "params": {"arm_len_mm": 21.0, "w_mm": 1.6},
                "cost": 0.01,
                "channel": "fake",
                "fidelity_tier": "fake",
                "band_ghz": [2.3, 2.5],
                "substrate": "rogers4350b",
            },
        ),
        "ep_fake",
    )

    # One verified_design reference without cost.
    vd = _put(
        fid_a,
        AssetDraft(
            kind="verified_design",
            title="WPD ref design",
            text="verified reference design",
            method="test",
            level=Level.PARSED,
            fields={
                "template_family": tpl,
                "design_id": "ref_001",
                "params": {"arm_len_mm": 18.8, "w_mm": 1.48},
                "verdict": "pass",
                "fidelity_tier": "hfss",
                "substrate": "rogers4350b",
            },
        ),
        "vd_1",
    )

    # Another template family to make sure family prefix filter does not leak.
    _put(
        fid_a,
        AssetDraft(
            kind="eval_point",
            title="WPD variant pt",
            text="variant template",
            method="test",
            level=Level.PARSED,
            fields={
                "run_id": "run_var_1",
                "template_family": "wilkinson_power_divider_dual",
                "params": {"arm_len_mm": 30.0},
                "cost": 0.02,
                "channel": "hfss",
                "fidelity_tier": "hfss",
                "band_ghz": [2.3, 2.5],
            },
        ),
        "ep_var",
    )

    # S-parameter assets with waveform features.
    sp_a = _put(
        fid_a,
        AssetDraft(
            kind="s_param",
            title="wpd_a.s2p",
            text="s-parameter sweep at 2.40 GHz",
            method="test",
            level=Level.PARSED,
            fields={"n_ports": 2, "run_id": "run_hfss_1", "template_family": tpl, "f_min_hz": 2e9, "f_max_hz": 3e9},
        ),
        "sp_a",
    )
    sp_b = _put(
        fid_b,
        AssetDraft(
            kind="s_param",
            title="wpd_b.s2p",
            text="s-parameter sweep at 2.50 GHz",
            method="test",
            level=Level.PARSED,
            fields={"n_ports": 2, "run_id": "run_hfss_1", "template_family": tpl, "f_min_hz": 2e9, "f_max_hz": 3e9},
        ),
        "sp_b",
    )

    freqs_hz = [2.0e9 + i * 50e6 for i in range(21)]
    s11_a = [complex(10 ** ((-3.0 - 22.0 * math.exp(-((f / 1e9 - 2.40) / 0.12) ** 2)) / 20.0), 0.0) for f in freqs_hz]
    s21_a = [complex(0.7, -0.1 * i / 20.0) for i in range(21)]
    feats_a = extract_waveform_features(freqs_hz, {"s11": s11_a, "s21": s21_a}, n_ports=2)
    upsert_waveform_features(store, sp_a, feats_a)

    # Troubleshooting rule for compare-curves --suggest-rules.
    rule_id = _put(
        fid_a,
        AssetDraft(
            kind="rule",
            title="Resonance shift rule",
            text="resonance shift f_res arm_len_mm",
            method="test",
            level=Level.PARSED,
            fields={
                "id": "R1",
                "category": "resonance",
                "description": "Adjust quarter-wave arm length to correct resonance shift",
                "applicable_models": [tpl],
            },
        ),
        "rule_1",
    )

    note1 = add_note(store, "arm_len_mm near 19mm tunes S11 well", [{"asset_id": run_hfss, "quote": "wilkinson hfss run"}], scope_template=tpl)
    approve_note(store, note1["note_id"])
    note2 = add_note(store, "arm_len_mm near 18.8mm is optimal", [{"asset_id": vd, "quote": "verified reference design"}], scope_template=tpl)
    approve_note(store, note2["note_id"])

    build_graph(store)
    store.commit()
    store.close()
    return {
        "template": tpl,
        "run_hfss": run_hfss,
        "run_fake": run_fake,
        "ep_ids": ep_ids,
        "ep_fake": ep_fake,
        "vd": vd,
        "sp_a": sp_a,
        "sp_b": sp_b,
        "curve_a": curve_a,
        "curve_b": curve_b,
        "rule_id": rule_id,
        "note1": note1["note_id"],
        "note2": note2["note_id"],
    }


def test_prior_pack_facets_matches_legacy_select(tmp_path: Path) -> None:
    home = tmp_path / "lib"
    meta = _seed_library(home, tmp_path / "root")
    store = Store.open(home / "dkb.sqlite3")
    try:
        for kwargs in [
            {"band_ghz": [2.3, 2.5], "substrate": "rogers4350b", "top_k": 10},
            {"band_ghz": [2.3, 2.5], "allow_fake": True, "top_k": 10},
            {"band_ghz": [2.3, 2.5], "allow_fake": True, "include_unverified": True, "top_k": 10},
        ]:
            # Fast path (design_facets populated)
            fast = service.prior_pack(store, meta["template"], **kwargs)

            # Force legacy _select() fallback by emptying design_facets inside a rolled-back savepoint.
            store.conn.execute("SAVEPOINT legacy_check")
            store.conn.execute("DELETE FROM design_facets")
            legacy = service.prior_pack(store, meta["template"], **kwargs)
            store.conn.execute("ROLLBACK TO legacy_check")
            store.conn.execute("RELEASE legacy_check")

            assert fast == legacy, f"mismatch for kwargs={kwargs}"
            # Verify promoted point stays first and contract_unverified / fake filters applied.
            assert fast["points"][0]["promoted"] is True
            assert fast["points"][0]["asset_id"] == meta["ep_ids"][4]
            assert fast["recorded_bounds"] == legacy["recorded_bounds"]
            if not kwargs.get("allow_fake"):
                assert fast["excluded"]["fake_channel"] >= 1
            if not kwargs.get("include_unverified"):
                assert fast["excluded"]["contract_unverified"] == 1
    finally:
        store.close()


def test_service_wave13a_wrappers(tmp_path: Path) -> None:
    home = tmp_path / "lib"
    meta = _seed_library(home, tmp_path / "root")
    store = Store.open(home / "dkb.sqlite3")
    try:
        feats = service.waveform_features(store, meta["sp_a"])
        assert feats is not None and feats["derived"] is True
        assert service.waveform_features(store, "missing_id") is None

        wf_hits = service.search_waveforms_by_features(store, f_res_min_ghz=2.0, f_res_max_ghz=2.8)
        assert wf_hits["mode"] == "features" and wf_hits["total"] >= 1

        cmp_res = service.compare_curves(meta["curve_a"], meta["curve_b"], band_ghz=[2.1, 2.9], store=store)
        assert cmp_res["derived"] is True and "s11_db_rmse" in cmp_res and "suggested_rules" in cmp_res

        jac = service.empirical_jacobian(store, meta["template"])
        assert jac["schema"] == "dkb.jacobian.v1" and jac["derived"] is True and len(jac["entries"]) >= 1

        plan = service.acceleration_plan(store, meta["template"])
        ood = service.candidate_ood_score(plan, {"arm_len_mm": 19.0, "w_mm": 1.5})
        assert "ood" in ood

        ct = service.consolidate_template(store, meta["template"])
        assert ct["schema"] == "dkb.consolidate.v1" and ct["n_runs"] == 1 and ct["excluded_fake"] == 2
        ct_all = service.consolidate_template(store, meta["template"], allow_fake=True)
        assert ct_all["n_runs"] == 2 and ct_all["excluded_fake"] == 0
        cl = service.consolidate_library(store, limit_templates=5)
        assert cl["schema"] == "dkb.consolidate.v1" and cl["n_templates"] >= 1

        path = service.explain_asset_path(store, meta["ep_ids"][0], meta["run_hfss"], max_hops=3)
        assert path["found"] is True and path["hops"] >= 1

        receipt = service.record_note_outcome(store, meta["note1"], validated=True, run_id="run_hfss_1")
        assert receipt["validated_count"] == 1 and receipt.get("receipt_id")
        sup = service.supersede_note(store, meta["note1"], meta["note2"], reason="better fit")
        assert sup["status"] == "superseded" and sup["superseded_by"] == meta["note2"]
        store.commit()
    finally:
        store.close()


def test_cli_wave13a_commands(tmp_path: Path) -> None:
    home = tmp_path / "lib"
    meta = _seed_library(home, tmp_path / "root")

    # jacobian (JSON & human)
    jac = json.loads(_run_cli(home, "jacobian", meta["template"]).stdout)
    assert jac["schema"] == "dkb.jacobian.v1" and jac["derived"] is True
    _run_cli(home, "jacobian", meta["template"], "--no-json")

    # consolidate (single template & library)
    ct = json.loads(_run_cli(home, "consolidate", meta["template"]).stdout)
    assert ct["template"] == meta["template"] and ct["n_facets"] >= 1
    cl = json.loads(_run_cli(home, "consolidate", "--limit-templates", "3").stdout)
    assert cl["n_templates"] >= 1
    _run_cli(home, "consolidate", "--no-json")

    # compare-curves (JSON, --suggest-rules, missing file exit 1)
    cc = json.loads(
        _run_cli(
            home,
            "compare-curves",
            str(meta["curve_a"]),
            str(meta["curve_b"]),
            "--band",
            "2.1",
            "2.9",
            "--suggest-rules",
        ).stdout
    )
    assert cc["derived"] is True and "suggested_rules" in cc
    _run_cli(home, "compare-curves", str(tmp_path / "nope.s2p"), str(meta["curve_b"]), expect=1)

    # wave-features (present & missing)
    wf = json.loads(_run_cli(home, "wave-features", meta["sp_a"]).stdout)
    assert wf["derived"] is True
    _run_cli(home, "wave-features", "missing_asset", expect=1)

    # wave-search feature flags
    ws = json.loads(
        _run_cli(
            home,
            "wave-search",
            "--f-res-min",
            "2.0",
            "--f-res-max",
            "2.8",
            "--json",
        ).stdout
    )
    assert ws["mode"] == "features" and ws["total"] >= 1
    _run_cli(home, "wave-search", "--f-res-min", "2.0", "--curve-file", str(meta["curve_a"]), expect=1)

    # graph explain (found & missing)
    ge = json.loads(_run_cli(home, "graph", "explain", meta["ep_ids"][0], meta["run_hfss"]).stdout)
    assert ge["found"] is True and ge["hops"] >= 1
    ge_miss = json.loads(_run_cli(home, "graph", "explain", meta["ep_ids"][0], "nonexistent_id").stdout)
    assert ge_miss["found"] is False


def test_mcp_wave13a_profiles_tools_and_path_guard(tmp_path: Path) -> None:
    pytest.importorskip("mcp")
    from design_kb.mcp_content import TOOL_META, validate_result
    from design_kb.mcp_server import COMPACT_TOOLS, build_server

    home = tmp_path / "lib"
    root_dir = tmp_path / "root"
    evil_sibling = tmp_path / "root_evil"
    evil_sibling.mkdir(parents=True, exist_ok=True)
    evil_file = evil_sibling / "secret.s2p"
    _write_s2p(evil_file)
    meta = _seed_library(home, root_dir)

    async def exercise() -> None:
        compact = build_server(home, profile="compact")
        compact_tools = {t.name: t for t in await compact.list_tools()}
        assert len(compact_tools) == 7
        assert set(compact_tools) == COMPACT_TOOLS
        tool_re = re.compile(r"\bdkb_[a-z_]+\b")
        for name in tool_re.findall(compact.instructions):
            assert name in COMPACT_TOOLS, f"compact instructions leaked {name}"

        full = build_server(home, profile="full")
        full_tools = {t.name: t for t in await full.list_tools()}
        assert len(full_tools) == 41
        assert set(full_tools) == set(TOOL_META)
        new_tools = {"dkb_jacobian", "dkb_waveform_features", "dkb_consolidate_summary", "dkb_compare_curves"}
        assert new_tools.issubset(full_tools)
        for name in new_tools:
            assert name in full.instructions

        # dkb_jacobian
        jac_res = await full.call_tool("dkb_jacobian", {"template": meta["template"]})
        jac = _unwrap_tool_result(jac_res)
        assert jac["ok"] is True and validate_result("dkb_jacobian", jac) == []

        # dkb_waveform_features (hit & miss)
        wf_res = await full.call_tool("dkb_waveform_features", {"asset_id": meta["sp_a"]})
        wf = _unwrap_tool_result(wf_res)
        assert wf["ok"] is True and validate_result("dkb_waveform_features", wf) == []
        wf_miss = _unwrap_tool_result(await full.call_tool("dkb_waveform_features", {"asset_id": "nope"}))
        assert wf_miss["ok"] is False and validate_result("dkb_waveform_features", wf_miss) == []

        # dkb_consolidate_summary
        cs = _unwrap_tool_result(await full.call_tool("dkb_consolidate_summary", {"template": meta["template"]}))
        assert cs["ok"] is True and validate_result("dkb_consolidate_summary", cs) == []
        cs_lib = _unwrap_tool_result(await full.call_tool("dkb_consolidate_summary", {"limit_templates": 5}))
        assert cs_lib["ok"] is True and cs_lib["n_templates"] >= 1

        # dkb_compare_curves (asset_id & relative path)
        cc_id = _unwrap_tool_result(
            await full.call_tool("dkb_compare_curves", {"asset_id_a": meta["sp_a"], "asset_id_b": meta["sp_b"]})
        )
        assert cc_id["ok"] is True and validate_result("dkb_compare_curves", cc_id) == []

        cc_rel = _unwrap_tool_result(
            await full.call_tool("dkb_compare_curves", {"path_a": "wpd_a.s2p", "path_b": "wpd_b.s2p"})
        )
        assert cc_rel["ok"] is True and validate_result("dkb_compare_curves", cc_rel) == []

        # Security guards: outside root, traversal, sibling prefix attack.
        cc_abs_evil = _unwrap_tool_result(
            await full.call_tool("dkb_compare_curves", {"path_a": str(evil_file), "path_b": "wpd_b.s2p"})
        )
        assert cc_abs_evil["ok"] is False and "outside registered roots" in cc_abs_evil["error"]

        cc_trav = _unwrap_tool_result(
            await full.call_tool("dkb_compare_curves", {"path_a": "../root_evil/secret.s2p", "path_b": "wpd_b.s2p"})
        )
        assert cc_trav["ok"] is False

    anyio.run(exercise)


def _unwrap_tool_result(result: Any) -> dict[str, Any]:
    if isinstance(result, dict):
        return result
    if isinstance(result, tuple) and len(result) == 2 and isinstance(result[1], dict):
        return result[1]
    if hasattr(result, "structured_content") and isinstance(result.structured_content, dict):
        return result.structured_content
    if hasattr(result, "structuredContent") and isinstance(result.structuredContent, dict):
        return result.structuredContent
    blocks = result[0] if isinstance(result, tuple) else result
    for block in blocks:
        text = getattr(block, "text", None)
        if text:
            return json.loads(text)
    raise AssertionError(f"unexpected tool result: {result!r}")
