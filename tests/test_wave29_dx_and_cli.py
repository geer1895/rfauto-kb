from __future__ import annotations

import json
import math
import sys
import zipfile
from pathlib import Path
from typing import Any

import anyio
import pytest
from typer.testing import CliRunner

from design_kb import service
from design_kb.cli import app
from design_kb.compat import CONNECTOR_VERIFICATION_DEPTH, inspect_folder_compat, models_doctor
from design_kb.config import LibraryConfig, RootConfig
from design_kb.contracts import AssetDraft, FileRecord, Level
from design_kb.federation import AttachedLibrarySpec
from design_kb.store import Store

runner = CliRunner()


def _run_cli(home: Path, *args: str, expect: int = 0):
    res = runner.invoke(app, ["--home", str(home), *args], catch_exceptions=False)
    assert res.exit_code == expect, (
        f"cmd={args} exit={res.exit_code}\nstdout={res.stdout}\nstderr={res.stderr}"
    )
    return res


def _write_s2p(path: Path, *, s21_db: float = -3.2) -> None:
    lines = ["# GHZ S DB R 50"]
    for i in range(11):
        f = 2.0 + i * 0.1
        s11 = -12.0 - 10.0 * math.exp(-((f - 2.5) / 0.15) ** 2)
        lines.append(f"{f:.6f} {s11:.4f} -30.0 {s21_db:.4f} -60.0 {s21_db:.4f} -60.0 {s11:.4f} -30.0")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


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


def test_compat_verification_depth_matches_connector_table() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    from docs.connector_table import DETAILS

    assert len(CONNECTOR_VERIFICATION_DEPTH) == 40
    assert set(CONNECTOR_VERIFICATION_DEPTH) == set(DETAILS)
    for cid, meta in DETAILS.items():
        assert CONNECTOR_VERIFICATION_DEPTH[cid] == meta["depth"], f"mismatch for {cid}"


def test_inspect_folder_compat_mixed_and_readonly(tmp_path: Path) -> None:
    folder = tmp_path / "mixed"
    folder.mkdir()
    _write_s2p(folder / "filter.s2p")
    (folder / "project.aedt").write_text("$begin 'AnsoftProject'\n$end 'AnsoftProject'\n", encoding="utf-8")
    (folder / "housing.step").write_text("ISO-10303-21;\nEND-ISO-10303-21;\n", encoding="utf-8")
    (folder / "notes.md").write_text("# Notes\nhello\n", encoding="utf-8")
    (folder / "paper.pdf").write_bytes(b"%PDF-1.4\n%%EOF\n")
    (folder / "legacy.doc").write_bytes(b"\xd0\xcf\x11\xe0")
    (folder / "data.npy").write_bytes(b"\x93NUMPY")
    (folder / "layout.oas").write_bytes(b"%SEMI-OASIS")
    (folder / "mystery.xyzunknown").write_bytes(b"opaque")
    with zipfile.ZipFile(folder / "bundle.zip", "w") as zf:
        zf.writestr("a.txt", "abc")
    ignored_dir = folder / ".git"
    ignored_dir.mkdir()
    (ignored_dir / "config").write_text("[core]\n", encoding="utf-8")

    before = {
        p.relative_to(folder).as_posix(): (p.stat().st_size, p.stat().st_mtime_ns)
        for p in folder.rglob("*")
        if p.is_file()
    }
    report = inspect_folder_compat(folder)
    after = {
        p.relative_to(folder).as_posix(): (p.stat().st_size, p.stat().st_mtime_ns)
        for p in folder.rglob("*")
        if p.is_file()
    }
    assert before == after, "inspect_folder_compat must be strictly read-only"

    assert report["total_files"] == 10
    assert report["truncated"] is False
    assert report["total_bytes"] > 0
    assert report["by_connector"]["sparam_file"]["verification_depth"] == "Full Parsed & Dialect-Tested"
    assert report["by_connector"]["ansys"]["verification_depth"] == "Static Header/Text Parsed"
    assert report["by_connector"]["zip"]["count"] == 1
    assert any(item["ext"] == ".xyzunknown" for item in report["catalog_only_exts"])

    # Verify zero PyPI install strings in recommendations.
    serialized = json.dumps(report)
    assert "pip install design-kb" not in serialized
    for rec in report["recommended_extras"]:
        assert "pip install design-kb" not in rec["install"]

    # Truncation check.
    trunc = inspect_folder_compat(folder, max_files=3)
    assert trunc["total_files"] == 3 and trunc["truncated"] is True

    # Missing directory check.
    miss = inspect_folder_compat(tmp_path / "does_not_exist")
    assert "error" in miss and miss["total_files"] == 0


def test_models_doctor_offline_and_safe(tmp_path: Path) -> None:
    home = tmp_path / "lib"
    cfg = LibraryConfig.load(home)
    report = models_doctor(cfg)
    assert "onnxruntime" in report
    assert "available_providers" in report["onnxruntime"]
    assert "vector_encoder" in report and "reranker" in report
    parsers = report["parsers"]
    for name in (
        "pypdf", "docx", "pptx", "openpyxl", "bs4", "pypdfium2", "PIL",
        "numpy", "scipy", "h5py", "pyarrow", "gdstk", "watchdog", "duckdb", "mcp",
        "soffice", "mineru", "marker_single", "docling",
    ):
        assert name in parsers and isinstance(parsers[name]["available"], bool)
    assert "pip install design-kb" not in json.dumps(report)

    # Missing model folder reports error gracefully without crashing.
    cfg.models.vector_encoder = str(tmp_path / "missing_encoder")
    cfg.models.reranker = str(tmp_path / "missing_reranker")
    bad = models_doctor(cfg)
    assert bad["vector_encoder"]["exists"] is False and bad["vector_encoder"]["error"]
    assert bad["reranker"]["exists"] is False and bad["reranker"]["error"]

    # Hashing encoder works offline.
    cfg.models.vector_encoder = "hashing"
    cfg.models.reranker = ""
    hashed = models_doctor(cfg)
    assert hashed["vector_encoder"]["is_hashing"] is True
    assert hashed["vector_encoder"]["exists"] is True


def _seed_primary_and_peer(tmp_path: Path) -> dict[str, Any]:
    primary_home = tmp_path / "primary_lib"
    primary_root = tmp_path / "primary_root"
    primary_root.mkdir(parents=True)
    s2p_path = primary_root / "wpd.s2p"
    _write_s2p(s2p_path)

    cfg = LibraryConfig.load(primary_home)
    cfg.roots.append(RootConfig(name="lab", path=primary_root))
    cfg.save()

    store = Store.open(primary_home / "dkb.sqlite3")
    store.upsert_root("lab", "lab", str(primary_root), False, {})
    fid = store.upsert_file(
        FileRecord(
            path=s2p_path, rel_path="wpd.s2p", name="wpd.s2p", ext="s2p",
            size=s2p_path.stat().st_size, mtime_ns=s2p_path.stat().st_mtime_ns,
            content_sha256="sha_wpd", root_id="lab", root_path=primary_root,
        )
    )

    tpl = "wilkinson_power_divider"
    sp_id = store.add_asset(
        fid,
        AssetDraft(
            kind="s_param",
            title="wpd.s2p",
            text="wilkinson s-parameter sweep 2.5 GHz",
            method="test",
            level=Level.PARSED,
            fields={"n_ports": 2, "template_family": tpl, "f_min_hz": 2e9, "f_max_hz": 3e9},
        ),
        connector_id="test",
        connector_version="1",
        content_sha256="sp_wpd",
    )

    for idx, (arm, w, feas, s11) in enumerate([
        (18.0, 1.50, 1, -20.0),
        (18.2, 1.52, 1, -19.8),
        (17.9, 1.48, 1, -20.2),
        (18.5, 1.55, 0, -10.5),
    ]):
        store.add_asset(
            fid,
            AssetDraft(
                kind="eval_point",
                title=f"WPD pt {idx}",
                text=f"wilkinson evaluation {idx}",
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

    # Peer library with one public doc and one NDA doc.
    peer_home = tmp_path / "peer_lib"
    peer_root_pub = tmp_path / "peer_pub"
    peer_root_nda = tmp_path / "peer_nda"
    peer_root_pub.mkdir(parents=True)
    peer_root_nda.mkdir(parents=True)
    pub_file = peer_root_pub / "peer_guide.md"
    pub_file.write_text("wilkinson peer public tuning note", encoding="utf-8")
    nda_file = peer_root_nda / "secret_nda.md"
    nda_file.write_text("wilkinson secret nda project", encoding="utf-8")

    pstore = Store.open(peer_home / "dkb.sqlite3")
    pstore.upsert_root("pub", "pub", str(peer_root_pub), False, {})
    pstore.upsert_root("nda_root", "nda_root", str(peer_root_nda), True, {})
    fid_pub = pstore.upsert_file(
        FileRecord(
            path=pub_file, rel_path="peer_guide.md", name="peer_guide.md", ext="md",
            size=pub_file.stat().st_size, mtime_ns=pub_file.stat().st_mtime_ns,
            content_sha256="sha_peer_pub", root_id="pub", root_path=peer_root_pub,
        )
    )
    fid_nda = pstore.upsert_file(
        FileRecord(
            path=nda_file, rel_path="secret_nda.md", name="secret_nda.md", ext="md",
            size=nda_file.stat().st_size, mtime_ns=nda_file.stat().st_mtime_ns,
            content_sha256="sha_peer_nda", root_id="nda_root", root_path=peer_root_nda,
        )
    )
    pstore.add_asset(
        fid_pub,
        AssetDraft(
            kind="section", title="Peer Public Guide",
            text="wilkinson peer public tuning note",
            method="test", level=Level.PARSED,
        ),
        connector_id="test", connector_version="1", content_sha256="peer_pub_asset",
    )
    pstore.add_asset(
        fid_nda,
        AssetDraft(
            kind="section", title="Peer Secret NDA",
            text="wilkinson secret nda project",
            method="test", level=Level.PARSED,
        ),
        connector_id="test", connector_version="1", content_sha256="peer_nda_asset",
    )
    pstore.commit()
    pstore.close()

    return {
        "primary_home": primary_home,
        "primary_root": primary_root,
        "peer_home": peer_home,
        "s2p_path": s2p_path,
        "sp_id": sp_id,
        "template": tpl,
    }


def test_wave29_service_and_cli_commands(tmp_path: Path) -> None:
    meta = _seed_primary_and_peer(tmp_path)
    home = meta["primary_home"]

    # Service wrappers return ok=True JSON-serializable dicts.
    store = Store.open(home / "dkb.sqlite3")
    try:
        rob = service.robustness_atlas_report(store, template=meta["template"])
        assert rob["ok"] is True and rob["derived"] is True and rob["n_ranked"] >= 1

        hyg_id = service.sparam_hygiene_report(store, meta["sp_id"])
        assert hyg_id["ok"] is True and hyg_id["is_health_verdict"] is False and hyg_id["source"] == "file"

        hyg_file = service.sparam_hygiene_report(None, path=meta["s2p_path"])
        assert hyg_file["ok"] is True and hyg_file["n_ports"] == 2

        fed = service.federated_search_assets(
            store,
            "wilkinson",
            [AttachedLibrarySpec(name="peer", path=meta["peer_home"], allow_nda=False)],
            mode="word",
        )
        assert fed["ok"] is True and fed["federated"] is True
        titles = {h["title"] for h in fed["hits"]}
        assert "Peer Public Guide" in titles
        assert "Peer Secret NDA" not in titles

        dd = service.duckdb_analytics_report(store, use_duckdb=False, template=meta["template"])
        assert dd["ok"] is True and dd["backend"] == "sqlite_fallback"
    finally:
        store.close()

    comp = service.compat_scan_report(meta["primary_root"])
    assert comp["ok"] is True and comp["total_files"] == 1
    doc = service.models_doctor_report(LibraryConfig.load(home))
    assert doc["ok"] is True and "parsers" in doc

    # CLI: compat
    c_json = json.loads(_run_cli(home, "compat", str(meta["primary_root"]), "--json").stdout)
    assert c_json["ok"] is True and c_json["total_files"] == 1
    _run_cli(home, "compat", str(meta["primary_root"]))
    _run_cli(home, "compat", str(tmp_path / "nope_folder"), expect=1)

    # CLI: models doctor
    md_json = json.loads(_run_cli(home, "models", "doctor", "--json").stdout)
    assert md_json["ok"] is True and "onnxruntime" in md_json
    _run_cli(home, "models", "doctor")

    # CLI: robustness
    rb_json = json.loads(_run_cli(home, "robustness", "--template", meta["template"], "--json").stdout)
    assert rb_json["ok"] is True and rb_json["n_ranked"] >= 1
    _run_cli(home, "robustness", "--template", meta["template"])

    # CLI: sparam-hygiene (file path, asset_id, missing)
    sh_file = json.loads(_run_cli(home, "sparam-hygiene", str(meta["s2p_path"]), "--json").stdout)
    assert sh_file["ok"] is True and sh_file["n_ports"] == 2
    sh_id = json.loads(_run_cli(home, "sparam-hygiene", meta["sp_id"], "--json").stdout)
    assert sh_id["ok"] is True and sh_id["source"] == "file"
    _run_cli(home, "sparam-hygiene", str(meta["s2p_path"]))
    _run_cli(home, "sparam-hygiene", "missing_sparam_asset", expect=1)

    # CLI: search --attach-lib (NDA isolated, human + JSON)
    fs_json = json.loads(
        _run_cli(
            home,
            "search",
            "wilkinson",
            "--mode",
            "word",
            "--attach-lib",
            str(meta["peer_home"]),
            "--json",
        ).stdout
    )
    assert fs_json["federated"] is True
    fs_titles = {h["title"] for h in fs_json["hits"]}
    assert "Peer Public Guide" in fs_titles
    assert "Peer Secret NDA" not in fs_titles
    _run_cli(home, "search", "wilkinson", "--mode", "word", "--attach-lib", str(meta["peer_home"]))


def test_mcp_wave29_compat_and_full_count(tmp_path: Path) -> None:
    pytest.importorskip("mcp")
    from design_kb.mcp_content import TOOL_META, validate_result
    from design_kb.mcp_server import COMPACT_TOOLS, build_server

    meta = _seed_primary_and_peer(tmp_path)
    home = meta["primary_home"]

    async def exercise() -> None:
        compact = build_server(home, profile="compact")
        compact_tools = {t.name for t in await compact.list_tools()}
        assert len(compact_tools) == 7
        assert compact_tools == COMPACT_TOOLS

        full = build_server(home, profile="full")
        full_tools = {t.name for t in await full.list_tools()}
        assert len(full_tools) == 49
        assert full_tools == set(TOOL_META)
        assert "dkb_compat" in full_tools
        assert "dkb_compat" in full.instructions

        res = _unwrap_tool_result(await full.call_tool("dkb_compat", {"folder": str(meta["primary_root"])}))
        assert res["ok"] is True and res["total_files"] == 1
        assert validate_result("dkb_compat", res) == []

        rob = _unwrap_tool_result(await full.call_tool("dkb_robustness", {"template": meta["template"]}))
        assert rob["ok"] is True and rob["n_ranked"] >= 1
        assert validate_result("dkb_robustness", rob) == []

        hyg = _unwrap_tool_result(await full.call_tool("dkb_sparam_hygiene", {"asset_id": meta["sp_id"]}))
        assert hyg["ok"] is True and hyg["source"] == "file"
        assert validate_result("dkb_sparam_hygiene", hyg) == []

    anyio.run(exercise)
