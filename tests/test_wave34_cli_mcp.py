"""Tests for Wave 34B: service wrappers, 5 new CLI commands + --port-map, and 49/7 MCP surface."""

from __future__ import annotations

import json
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
from design_kb.store import Store

runner = CliRunner()

NEW_TOOLS = {
    "dkb_manifest",
    "dkb_discover_tools",
    "dkb_design_brief",
    "dkb_convergence",
    "dkb_compare_parts",
}


def _run_cli(home: Path, *args: str, expect: int = 0):
    res = runner.invoke(app, ["--home", str(home), *args], catch_exceptions=False)
    assert res.exit_code == expect, (
        f"cmd={args} exit={res.exit_code}\nstdout={res.stdout}\nstderr={res.stderr}"
    )
    return res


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


def _write_4port_diff_s4p(path: Path) -> None:
    """Write a synthetic passive reciprocal 4-port S-parameter file with clear 12_34 vs 13_24 asymmetry."""
    lines = ["# GHZ S RI R 50"]
    for i in range(5):
        f = 2.0 + i * 0.25
        # Strong coupling between ports 1-2 and 3-4, weak coupling between 1-3 and 2-4.
        s = [
            [(0.05, 0.0), (0.80, 0.0), (0.02, 0.0), (0.01, 0.0)],
            [(0.80, 0.0), (0.05, 0.0), (0.01, 0.0), (0.02, 0.0)],
            [(0.02, 0.0), (0.01, 0.0), (0.05, 0.0), (0.80, 0.0)],
            [(0.01, 0.0), (0.02, 0.0), (0.80, 0.0), (0.05, 0.0)],
        ]
        # Touchstone 2.0/1.0 4-port row: 4 rows of 4 complex pairs.
        row0 = " ".join(f"{re_:.4f} {im_:.4f}" for re_, im_ in s[0])
        row1 = " ".join(f"{re_:.4f} {im_:.4f}" for re_, im_ in s[1])
        row2 = " ".join(f"{re_:.4f} {im_:.4f}" for re_, im_ in s[2])
        row3 = " ".join(f"{re_:.4f} {im_:.4f}" for re_, im_ in s[3])
        lines.append(f"{f:.4f} {row0}")
        lines.append(f"  {row1}")
        lines.append(f"  {row2}")
        lines.append(f"  {row3}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _seed_wave34_library(home: Path, root_dir: Path) -> dict[str, Any]:
    root_dir.mkdir(parents=True, exist_ok=True)
    s4p_path = root_dir / "diff_line.s4p"
    _write_4port_diff_s4p(s4p_path)
    hfss_log = root_dir / "hfss_adaptive.log"
    hfss_log.write_text(
        "Target Delta S = 0.02\n"
        "Pass | Tetrahedra | Max Mag. Delta S\n"
        "1 | 1200 | N/A\n"
        "2 | 2400 | 0.085\n"
        "3 | 3600 | 0.012\n"
        "Adaptive solution converged\n",
        encoding="utf-8",
    )
    openems_log = root_dir / "openems_fdtd.log"
    openems_log.write_text(
        "end_criteria = -40 dB\n"
        "[@ 1.0s] Timestep: 1000 | energy: 1.0 (0.0 dB)\n"
        "[@ 2.0s] Timestep: 2000 | energy: 0.01 (-20.0 dB)\n"
        "[@ 3.0s] Timestep: 3000 | energy: 0.00005 (-43.0 dB)\n"
        "Energy criteria reached\n",
        encoding="utf-8",
    )
    ds_path = root_dir / "laminates.md"
    ds_path.write_text(
        "RO4350B: Dk = 3.48, Df = 0.0037, thickness = 0.508 mm\n"
        "FR4: Dk = 4.4, Df = 0.02, thickness = 1.6 mm\n",
        encoding="utf-8",
    )

    cfg = LibraryConfig.load(home)
    cfg.roots.append(RootConfig(name="lab", path=root_dir))
    cfg.save()

    store = Store.open(home / "dkb.sqlite3")
    store.upsert_root("lab", "lab", str(root_dir), False, {})

    def _reg(path: Path, ext: str, sha: str) -> str:
        return store.upsert_file(
            FileRecord(
                path=path,
                rel_path=path.name,
                name=path.name,
                ext=ext,
                size=path.stat().st_size,
                mtime_ns=path.stat().st_mtime_ns,
                content_sha256=sha,
                root_id="lab",
                root_path=root_dir,
            )
        )

    fid_s4p = _reg(s4p_path, "s4p", "sha_s4p")
    fid_hfss = _reg(hfss_log, "log", "sha_hfss")
    fid_oems = _reg(openems_log, "log", "sha_oems")
    fid_ds = _reg(ds_path, "md", "sha_ds")

    tpl = "wilkinson_power_divider"
    s4p_id = store.add_asset(
        fid_s4p,
        AssetDraft(
            kind="s_param",
            title="diff_line.s4p",
            text="4-port differential line sweep 2-3 GHz",
            method="test",
            level=Level.PARSED,
            fields={"n_ports": 4, "template_family": tpl, "f_min_hz": 2e9, "f_max_hz": 3e9},
        ),
        connector_id="test",
        connector_version="1",
        content_sha256="sp4_1",
    )
    store.add_asset(
        fid_hfss,
        AssetDraft(
            kind="log",
            title="hfss_adaptive.log",
            text=hfss_log.read_text(encoding="utf-8"),
            method="test",
            level=Level.PARSED,
        ),
        connector_id="test",
        connector_version="1",
        content_sha256="log_hfss_1",
    )
    store.add_asset(
        fid_oems,
        AssetDraft(
            kind="log",
            title="openems_fdtd.log",
            text=openems_log.read_text(encoding="utf-8"),
            method="test",
            level=Level.PARSED,
        ),
        connector_id="test",
        connector_version="1",
        content_sha256="log_oems_1",
    )
    store.add_asset(
        fid_ds,
        AssetDraft(
            kind="document",
            title="RF Laminate Comparison",
            text=ds_path.read_text(encoding="utf-8"),
            method="test",
            level=Level.PARSED,
        ),
        connector_id="test",
        connector_version="1",
        content_sha256="ds_1",
    )

    for idx, (arm, w, feas, s11) in enumerate([
        (18.0, 1.50, 1, -20.0),
        (18.2, 1.52, 1, -19.5),
        (17.9, 1.48, 1, -20.5),
        (17.0, 1.20, 0, -9.0),
    ]):
        store.add_asset(
            fid_ds,
            AssetDraft(
                kind="eval_point",
                title=f"WPD pt {idx}",
                text=f"wilkinson evaluation {idx} RO4350B 2.4 GHz",
                method="test",
                level=Level.PARSED,
                fields={
                    "run_id": "run_1",
                    "template_family": tpl,
                    "trial_number": idx,
                    "params": {"arm_len_mm": arm, "w_mm": w},
                    "feasible": feas,
                    "s11_max_db": s11,
                    "s11_min_db": s11 - 2.0,
                    "s21_min_db": -3.3,
                    "band_ghz": [2.3, 2.5],
                    "substrate": "RO4350B",
                    "er": 3.48,
                    "h_mm": 0.508,
                    "channel": "hfss",
                    "fidelity_tier": "hfss",
                    "verdict": "pass" if feas else "fail",
                },
            ),
            connector_id="test",
            connector_version="1",
            content_sha256=f"ep_{idx}",
        )

    store.rebuild_design_facets()
    store.commit()
    store.close()
    return {
        "template": tpl,
        "s4p_path": s4p_path,
        "s4p_id": s4p_id,
    }


def test_wave34_service_wrappers(tmp_path: Path) -> None:
    empty_home = tmp_path / "empty_lib"
    # Manifest works gracefully even before DB exists.
    empty_manifest = service.get_orchestrator_manifest(empty_home, include_tools=False)
    assert empty_manifest["ok"] is True
    assert empty_manifest["library"] is None
    assert empty_manifest["derived"] is True
    assert empty_manifest["not_a_solver_result"] is True
    assert empty_manifest["features"]["total"] == 30
    assert empty_manifest["mcp"]["full_tool_count"] == 54
    assert empty_manifest["mcp"]["compact_tool_count"] == 7

    # Missing DB raises FileNotFoundError for DB-backed wrappers.
    with pytest.raises(FileNotFoundError):
        service.get_solver_convergence(empty_home)

    home = tmp_path / "lib"
    meta = _seed_wave34_library(home, tmp_path / "root")

    manifest = service.get_orchestrator_manifest(home, include_tools=True)
    assert manifest["ok"] is True
    assert isinstance(manifest["library"], dict)
    assert manifest["library"]["assets"] >= 4
    assert manifest["mcp"]["full_tool_count"] == 54
    assert len(manifest["mcp"]["tools"]) == 54
    assert manifest["derived"] is True and manifest["not_a_solver_result"] is True

    disc = service.discover_tools("convergence", max_results=5)
    assert disc["ok"] is True
    assert disc["total_available"] == 54
    assert disc["derived"] is True and disc["not_a_solver_result"] is True
    assert any(t["name"] == "dkb_convergence" for t in disc["tools"])

    disc_all = service.discover_tools("", max_results=100)
    assert disc_all["total_available"] == 54
    assert len(disc_all["tools"]) == 54

    brief = service.get_design_brief(
        home,
        template=meta["template"],
        band="2.3-2.5 GHz",
        substrate="RO4350B",
        part_names=("RO4350B", "FR4"),
        top_k=3,
    )
    assert brief["ok"] is True
    assert brief["derived"] is True and brief["not_a_solver_result"] is True
    assert brief["is_health_verdict"] is False
    assert brief["sections"]["solver_convergence"]["status"] == "ok"
    assert brief["sections"]["datasheet_compare"]["status"] == "ok"

    conv = service.get_solver_convergence(home, limit=50, solver="auto")
    assert conv["ok"] is True
    assert conv["derived"] is True and conv["not_a_solver_result"] is True
    assert conv["total_parsed"] >= 2
    assert conv["converged_count"] >= 2

    cmp_res = service.compare_library_parts(home, ["RO4350B", "FR4"], metrics=["dk", "df"])
    assert cmp_res["ok"] is True
    assert cmp_res["derived"] is True and cmp_res["not_a_solver_result"] is True
    assert cmp_res["matrix"]["dk"]["RO4350B"]["value"] == pytest.approx(3.48)
    assert cmp_res["matrix"]["dk"]["FR4"]["value"] == pytest.approx(4.4)

    bench = service.run_bench(home, iterations=1, include_duckdb=False)
    assert bench["ok"] is True
    assert bench["derived"] is True and bench["not_a_solver_result"] is True
    assert "fts_search" in bench["timings"]
    assert "duckdb_vs_sqlite" not in bench["timings"]

    # Port-map forwarding on sparam_hygiene_report
    h12 = service.sparam_hygiene_report(None, path=meta["s4p_path"], diff_port_map="12_34")
    h13 = service.sparam_hygiene_report(None, path=meta["s4p_path"], diff_port_map="13_24")
    assert h12["ok"] is True and h13["ok"] is True
    assert h12["mixed_mode"]["diff_port_map"] == "12_34"
    assert h13["mixed_mode"]["diff_port_map"] == "13_24"
    assert h12["derived"] is True and h12["not_a_solver_result"] is True


def test_wave34_cli_commands(tmp_path: Path) -> None:
    home = tmp_path / "lib"
    meta = _seed_wave34_library(home, tmp_path / "root")

    # 1. manifest (JSON + human)
    m_json = json.loads(_run_cli(home, "manifest", "--json").stdout)
    assert m_json["ok"] is True and m_json["derived"] is True and m_json["not_a_solver_result"] is True
    assert m_json["mcp"]["full_tool_count"] == 54
    assert m_json["mcp"]["compact_tool_count"] == 7
    _run_cli(home, "manifest")

    # 2. bench (JSON + human)
    b_json = json.loads(
        _run_cli(home, "bench", "--iterations", "1", "--no-duckdb", "--no-manifold", "--no-gap", "--json").stdout
    )
    assert b_json["ok"] is True and b_json["derived"] is True and b_json["not_a_solver_result"] is True
    assert "fts_search" in b_json["timings"]
    _run_cli(home, "bench", "--iterations", "1", "--no-duckdb")

    # 3. convergence (JSON + human + invalid solver)
    c_json = json.loads(_run_cli(home, "convergence", "--solver", "auto", "--limit", "50", "--json").stdout)
    assert c_json["ok"] is True and c_json["derived"] is True and c_json["not_a_solver_result"] is True
    assert c_json["total_parsed"] >= 2
    _run_cli(home, "convergence", "--solver", "hfss")
    _run_cli(home, "convergence", "--solver", "bogus", expect=2)

    # 4. compare-parts (JSON + human)
    cp_json = json.loads(
        _run_cli(home, "compare-parts", "RO4350B", "FR4", "--metrics", "dk,df", "--limit", "10", "--json").stdout
    )
    assert cp_json["ok"] is True and cp_json["derived"] is True and cp_json["not_a_solver_result"] is True
    assert cp_json["matrix"]["dk"]["RO4350B"]["value"] == pytest.approx(3.48)
    _run_cli(home, "compare-parts", "RO4350B", "FR4")

    # 5. design-brief (JSON + human)
    db_json = json.loads(
        _run_cli(
            home,
            "design-brief",
            meta["template"],
            "--band",
            "2.3-2.5 GHz",
            "--substrate",
            "RO4350B",
            "--parts",
            "RO4350B,FR4",
            "--top-k",
            "3",
            "--json",
        ).stdout
    )
    assert db_json["ok"] is True and db_json["derived"] is True and db_json["not_a_solver_result"] is True
    assert db_json["sections"]["datasheet_compare"]["status"] == "ok"
    _run_cli(home, "design-brief", meta["template"])

    # 6. sparam-hygiene --port-map 13_24 (and invalid port map)
    sh_13 = json.loads(
        _run_cli(home, "sparam-hygiene", str(meta["s4p_path"]), "--port-map", "13_24", "--json").stdout
    )
    assert sh_13["ok"] is True and sh_13["mixed_mode"]["diff_port_map"] == "13_24"
    _run_cli(home, "sparam-hygiene", str(meta["s4p_path"]), "--port-map", "bad_map", expect=1)


def test_wave34_mcp_surface_49_full_7_compact(tmp_path: Path) -> None:
    pytest.importorskip("mcp")
    from design_kb.mcp_content import TOOL_META, validate_result
    from design_kb.mcp_server import COMPACT_TOOLS, build_server

    home = tmp_path / "lib"
    meta = _seed_wave34_library(home, tmp_path / "root")

    async def exercise() -> None:
        compact = build_server(home, profile="compact")
        compact_tools = {t.name for t in await compact.list_tools()}
        assert len(compact_tools) == 7
        assert compact_tools == COMPACT_TOOLS
        assert compact_tools.isdisjoint(NEW_TOOLS)
        tool_re = re.compile(r"\bdkb_[a-z_]+\b")
        for name in tool_re.findall(compact.instructions):
            assert name in COMPACT_TOOLS, f"compact instructions leaked {name}"

        full = build_server(home, profile="full")
        full_tools = {t.name for t in await full.list_tools()}
        assert len(full_tools) == 54
        assert full_tools == set(TOOL_META)
        assert NEW_TOOLS.issubset(full_tools)
        for name in NEW_TOOLS:
            assert name in full.instructions

        # dkb_manifest
        man = _unwrap_tool_result(await full.call_tool("dkb_manifest", {"include_tools": True}))
        assert man["ok"] is True and man["derived"] is True and man["not_a_solver_result"] is True
        assert man["mcp"]["full_tool_count"] == 54
        assert man["mcp"]["compact_tool_count"] == 7
        assert validate_result("dkb_manifest", man) == []

        # dkb_discover_tools (finds all 49 + targeted query)
        disc_all = _unwrap_tool_result(
            await full.call_tool("dkb_discover_tools", {"query": "", "max_results": 100})
        )
        assert disc_all["ok"] is True and disc_all["total_available"] == 54
        assert {t["name"] for t in disc_all["tools"]} == full_tools
        assert validate_result("dkb_discover_tools", disc_all) == []

        disc_q = _unwrap_tool_result(
            await full.call_tool("dkb_discover_tools", {"query": "design brief", "max_results": 5})
        )
        assert disc_q["ok"] is True and any(t["name"] == "dkb_design_brief" for t in disc_q["tools"])
        assert disc_q["derived"] is True and disc_q["not_a_solver_result"] is True

        # dkb_design_brief
        brief = _unwrap_tool_result(
            await full.call_tool(
                "dkb_design_brief",
                {
                    "template": meta["template"],
                    "band": "2.3-2.5 GHz",
                    "substrate": "RO4350B",
                    "parts": ["RO4350B", "FR4"],
                    "top_k": 3,
                },
            )
        )
        assert brief["ok"] is True and brief["derived"] is True and brief["not_a_solver_result"] is True
        assert validate_result("dkb_design_brief", brief) == []

        # dkb_convergence (+ invalid solver error path)
        conv = _unwrap_tool_result(
            await full.call_tool("dkb_convergence", {"solver": "auto", "limit": 50})
        )
        assert conv["ok"] is True and conv["derived"] is True and conv["not_a_solver_result"] is True
        assert conv["total_parsed"] >= 2
        assert validate_result("dkb_convergence", conv) == []

        conv_bad = _unwrap_tool_result(
            await full.call_tool("dkb_convergence", {"solver": "invalid"})
        )
        assert conv_bad["ok"] is False and "error" in conv_bad

        # dkb_compare_parts
        cmp_res = _unwrap_tool_result(
            await full.call_tool(
                "dkb_compare_parts",
                {"names": ["RO4350B", "FR4"], "metrics": ["dk", "df"], "limit_per_part": 10},
            )
        )
        assert cmp_res["ok"] is True and cmp_res["derived"] is True and cmp_res["not_a_solver_result"] is True
        assert cmp_res["matrix"]["dk"]["RO4350B"]["value"] == pytest.approx(3.48)
        assert validate_result("dkb_compare_parts", cmp_res) == []

        # dkb_sparam_hygiene with diff_port_map="13_24"
        hyg = _unwrap_tool_result(
            await full.call_tool("dkb_sparam_hygiene", {"asset_id": meta["s4p_id"], "diff_port_map": "13_24"})
        )
        assert hyg["ok"] is True and hyg["mixed_mode"]["diff_port_map"] == "13_24"
        assert hyg["derived"] is True and hyg["not_a_solver_result"] is True
        assert validate_result("dkb_sparam_hygiene", hyg) == []

    anyio.run(exercise)
