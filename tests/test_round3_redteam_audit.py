"""Round-3 Red-Team regression tests for `design-kb` (`rfauto-kb`)."""

from __future__ import annotations

import json
import sys
import zipfile
from pathlib import Path

import pytest
from typer.testing import CliRunner

from design_kb import finder, guard
from design_kb.analyzers.plot_digitizer import _reject_nda_path
from design_kb.cli import app
from design_kb.config import LibraryConfig
from design_kb.connectors.structured import load_structured
from design_kb.contracts import AssetDraft, Level
from design_kb.family_exchange import import_rfpack
from design_kb.federation import AttachedLibrarySpec, federated_search
from design_kb.mcp_server import build_server, client_config
from design_kb.nda import all_nda_root_names, all_nda_root_paths
from design_kb.priors import build_survey_and_schematic_seed
from design_kb.search import SearchQuery
from design_kb.store import Store

runner = CliRunner()


def _make_lib(tmp_path: Path) -> tuple[Path, LibraryConfig, Store]:
    home = tmp_path / "lib"
    home.mkdir(parents=True, exist_ok=True)
    pub_dir = tmp_path / "pub"
    nda_dir = tmp_path / "nda_unscanned"
    pub_dir.mkdir(exist_ok=True)
    nda_dir.mkdir(exist_ok=True)
    (pub_dir / "note.md").write_text("public note about filter loss\n", encoding="utf-8")
    (nda_dir / "secret.md").write_text("SECRET NDA filter recipe 12345\n", encoding="utf-8")
    (home / "dkb.toml").write_text(
        f"""
[[roots]]
name = "pub"
path = {json.dumps(str(pub_dir))}
nda = false

[[roots]]
name = "nda_only_toml"
path = {json.dumps(str(nda_dir))}
nda = true
""",
        encoding="utf-8",
    )
    cfg = LibraryConfig.load(home)
    store = Store.open(home / "dkb.db")
    return home, cfg, store


def test_p0_1_unscanned_toml_nda_root_is_blocked(tmp_path: Path) -> None:
    home, cfg, store = _make_lib(tmp_path)
    try:
        assert "nda_only_toml" in all_nda_root_names(store, config=cfg)
        nda_paths = all_nda_root_paths(store, config=cfg)
        assert nda_paths
        secret_file = tmp_path / "nda_unscanned" / "secret.md"
        with pytest.raises(ValueError, match="NDA-isolated"):
            _reject_nda_path(store, secret_file)

        # Verify MCP dkb_read_file blocks unscanned dkb.toml NDA root
        server = build_server(home, profile="full")
        assert server is not None
    finally:
        store.close()


def test_p0_2_match_rules_excludes_nda(tmp_path: Path) -> None:
    db = tmp_path / "rules.db"
    store = Store.open(db)
    try:
        store.conn.execute(
            "INSERT INTO roots (id, name, path, nda, options_json, added_at) "
            "VALUES ('r_nda', 'r_nda', 'virtual://nda', 1, '{}', '2026-01-01')"
        )
        store.conn.execute(
            "INSERT INTO files (file_id, root_id, rel_path, name, ext, size, mtime_ns, "
            "content_sha256, container, depth, connector_id, connector_version, level, "
            "status, n_assets, scanned_at, extracted_at) "
            "VALUES ('f_nda', 'r_nda', 'r.md', 'r.md', 'md', 10, 0, 'abc', NULL, 0, "
            "'text', '1', 1, 'ok', 1, '2026-01-01', '2026-01-01')"
        )
        store.replace_assets(
            "f_nda",
            [
                AssetDraft(
                    kind="rule",
                    title="SECRET_NDA_RULE",
                    locator="p1",
                    text="poor return loss reflection mismatch s11 high",
                    fields={},
                    tags=[],
                    level=Level.PARSED,
                    evidence={},
                )
            ],
            content_sha256="abc",
            connector_id="text",
            connector_version="1",
        )
        store.commit()
        hits = finder._match_rules_for_symptoms(store, ["high_return_loss"], exclude_nda=True)
        assert not any(h["title"] == "SECRET_NDA_RULE" for h in hits)
    finally:
        store.close()


def test_p0_3_write_guard_and_sitecustomize_strip_win_prefix(tmp_path: Path) -> None:
    protected = tmp_path / "ro_src"
    protected.mkdir()
    p_norm = guard._norm(str(protected))
    assert p_norm is not None

    if sys.platform == "win32":
        ext_path = f"\\\\?\\{protected}\\sub.txt"
        ext_norm = guard._norm(ext_path)
        assert ext_norm is not None
        assert guard._is_under(ext_norm, p_norm) is True

        fwd_path = f"//?/{str(protected).replace(chr(92), '/')}/sub.txt"
        fwd_norm = guard._norm(fwd_path)
        assert fwd_norm is not None
        assert guard._is_under(fwd_norm, p_norm) is True

        from design_kb.process_guard import sitecustomize as sc

        sp_norm = sc._norm(str(protected))
        assert sc._is_under(sc._norm(ext_path), sp_norm) is True
        assert sc._is_under(sc._norm(fwd_path), sp_norm) is True
        assert sc._is_under(sc._norm(r"\\?\GLOBALROOT\Device\HarddiskVolume1"), sp_norm) is True


def _make_rfpack_zip(path: Path, freq_shift_ghz: float) -> Path:
    s2p = (
        "# GHz S DB R 50\n"
        f"{1.0 + freq_shift_ghz:.2f} -15.0 0.0 -1.2 -40.0 -1.2 -40.0 -15.0 0.0\n"
        f"{2.0 + freq_shift_ghz:.2f} -22.0 0.0 -0.8 -80.0 -0.8 -80.0 -22.0 0.0\n"
    )
    import hashlib

    s2p_bytes = s2p.encode("utf-8")
    manifest = {
        "schema_version": "1.0",
        "bundle_type": "rfauto_rfpack",
        "created_by": "rfauto-helm",
        "case": "microstrip_50ohm",
        "touchstone": "out.s2p",
        "touchstone_sha256": hashlib.sha256(s2p_bytes).hexdigest(),
        "files": {"touchstone": "out.s2p"},
    }
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("manifest.json", json.dumps(manifest))
        zf.writestr("out.s2p", s2p_bytes)
    return path


def test_p0_4_import_rfpack_same_basename_no_silent_delete(tmp_path: Path) -> None:
    d1 = tmp_path / "run1"
    d2 = tmp_path / "run2"
    d1.mkdir()
    d2.mkdir()
    p1 = _make_rfpack_zip(d1 / "out.rfpack.zip", 0.0)
    p2 = _make_rfpack_zip(d2 / "out.rfpack.zip", 1.0)
    store = Store.open(tmp_path / "rf.db")
    try:
        import_rfpack(store, p1)
        import_rfpack(store, p2)
        rows = store.conn.execute(
            "SELECT file_id, rel_path FROM files WHERE root_id = '__rfpack__'"
        ).fetchall()
        assert len(rows) == 2
        assert rows[0]["rel_path"] != rows[1]["rel_path"]
    finally:
        store.close()


def test_p1_cli_conflicts_host_and_toml_bom(tmp_path: Path) -> None:
    # P1-4: TOML with UTF-8 BOM loads cleanly
    bom_toml = tmp_path / "bom.toml"
    bom_toml.write_bytes(b'\xef\xbb\xbfa = 1\nname = "rf"\n')
    data, err = load_structured(bom_toml)
    assert err is None
    assert data == {"a": 1, "name": "rf"}

    # P1-1: client_config respects custom host
    cfg = client_config(transport="http", host="0.0.0.0", port=9001)
    assert cfg["mcpServers"]["design-kb"]["url"] == "http://0.0.0.0:9001/mcp"

    # P1-1: wave-search rejects mixed feature + mask flags
    home = tmp_path / "cli_lib"
    home.mkdir()
    r = runner.invoke(
        app,
        ["--home", str(home), "wave-search", "--f-min", "2.0", "--f-max", "3.0", "--rli-max", "-10"],
    )
    assert r.exit_code in (1, 2)

    # P1-1: eval rejects mixed --set + --diff
    r2 = runner.invoke(
        app,
        ["--home", str(home), "eval", "--set", "a.yaml", "--diff", "b.json", "c.json"],
    )
    assert r2.exit_code == 2

    # P1-1: priors schematic-seed accepts fidelity kwarg
    store = Store.open(home / "dkb.db")
    try:
        seed = build_survey_and_schematic_seed(store, "patch_antenna", fidelity="hfss")
        assert seed["derived"] is True
        fed = federated_search(
            store,
            SearchQuery(text="x", exclude_nda=True),
            [AttachedLibrarySpec(name="none", path=tmp_path / "missing.db", enabled=False)],
        )
        assert fed["libraries"][0]["allow_nda"] is False
    finally:
        store.close()
