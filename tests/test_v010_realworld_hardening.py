"""Synthetic regression tests for real-world folder hardening in design-kb 0.10.0."""

from __future__ import annotations

import logging
from pathlib import Path

from conftest import make_ingestor
from design_kb.config import DEFAULT_EXCLUDE_DIRS, RootConfig
from design_kb.connectors import ansys, sparam_file
from design_kb.contracts import ExtractContext, FileRecord, Level
from design_kb.pipeline import dir_excluded, iter_dir


def test_dir_excluded_skips_nested_kb_cache_dirs() -> None:
    base = {d.lower() for d in DEFAULT_EXCLUDE_DIRS}
    assert dir_excluded(".rf_kb", base) is True
    assert dir_excluded(".design-kb", base) is True
    assert dir_excluded(".RF_KB", base) is True
    assert dir_excluded("models", base) is False


def test_iter_dir_skips_standalone_solver_scratch_but_preserves_trigger_owned_runs(
    tmp_path: Path,
) -> None:
    # Standalone project with .aedtresults and nested .rf_kb
    standalone = tmp_path / "standalone_proj"
    (standalone / "proj.aedtresults" / "sub").mkdir(parents=True)
    (standalone / "proj.aedtresults" / "sub" / "mesh.x_b").write_bytes(b"\0" * 16)
    (standalone / "proj.aedtresults" / "tmp.tmp").write_text("junk", encoding="utf-8")
    (standalone / "proj.hfssresults").mkdir(parents=True)
    (standalone / "proj.hfssresults" / "cache.fct").write_bytes(b"\0" * 8)
    (standalone / ".rf_kb").mkdir(parents=True)
    (standalone / ".rf_kb" / "dkb.sqlite3").write_bytes(b"sqlite")
    (standalone / "proj.aedt").write_text("$begin 'AnsoftProject'\n$end 'AnsoftProject'\n", encoding="utf-8")

    # Trigger-owned rfauto_run folder with run.aedtresults
    run_dir = tmp_path / "owned_run"
    (run_dir / "hfss" / "run.aedtresults" / "f0").mkdir(parents=True)
    (run_dir / "meta.json").write_text('{"run_id": "demo"}', encoding="utf-8")
    (run_dir / "hfss" / "run.aedtresults" / "f0" / "data.bin").write_bytes(b"\0" * 8)

    logger = logging.getLogger("test_iter_dir")
    exclude_dirs = {d.lower() for d in DEFAULT_EXCLUDE_DIRS}
    found = [
        rel
        for _path, rel, _siblings in iter_dir(
            tmp_path,
            [],
            exclude_dirs,
            [],
            logger,
            triggers=frozenset({"meta.json"}),
        )
    ]
    assert "standalone_proj/proj.aedt" in found
    assert not any("standalone_proj/proj.aedtresults" in p for p in found)
    assert not any("standalone_proj/proj.hfssresults" in p for p in found)
    assert not any(".rf_kb" in p for p in found)
    assert "owned_run/hfss/run.aedtresults/f0/data.bin" in found


def test_ansys_static_max_mb_raised_for_large_streaming_projects(tmp_path: Path) -> None:
    assert ansys.STATIC_MAX_MB >= 128
    # Confirm end-to-end streaming scan still indexes standalone .aedt and ignores .aedtresults
    root_dir = tmp_path / "real_like"
    (root_dir / "model.aedtresults").mkdir(parents=True)
    (root_dir / "model.aedtresults" / "scratch.x_b").write_bytes(b"\0" * 32)
    (root_dir / "model.aedt").write_text(
        "$begin 'AnsoftProject'\n"
        "\t$begin 'HFSSModel'\n"
        "\t\tName='FilterDemo'\n"
        "\t$end 'HFSSModel'\n"
        "$end 'AnsoftProject'\n",
        encoding="utf-8",
    )
    home = tmp_path / "kb_home"
    store, ing = make_ingestor(home)
    rep = ing.scan(RootConfig(name="demo", path=root_dir, nda=False))
    assert rep.seen == 1
    assert store.get_file("demo", "model.aedtresults/scratch.x_b") is None
    assert store.get_file("demo", "model.aedt") is not None
    store.close()


def test_ts_extension_disambiguates_typescript_vs_invalid_touchstone(tmp_path: Path) -> None:
    conn = sparam_file.SParamFileConnector()

    ts_code = (
        "// Synthetic RF survey orchestration workflow\n"
        "export interface TaskSpec { name: string; }\n"
        "export async function runWorkflow(spec: TaskSpec): Promise<void> {\n"
        "  const label = spec.name;\n"
        "  return void label;\n"
        "}\n"
    )
    ts_file = tmp_path / "workflow.ts"
    ts_file.write_text(ts_code, encoding="utf-8")
    st_ts = ts_file.stat()
    rec_ts = FileRecord(
        path=ts_file,
        rel_path="workflow.ts",
        name="workflow.ts",
        ext="ts",
        size=st_ts.st_size,
        mtime_ns=st_ts.st_mtime_ns,
        content_sha256="0" * 64,
        root_id="demo",
        root_path=tmp_path,
    )
    ctx_ts = ExtractContext(rec_ts, tmp_path / "tmp", tmp_path / "derived", {})
    (draft_ts,) = list(conn.extract(ctx_ts))
    assert draft_ts.kind == "script"
    assert draft_ts.level == Level.PARSED
    assert "typescript" in draft_ts.tags
    assert "TaskSpec" in draft_ts.fields["definitions"]
    assert "runWorkflow" in draft_ts.fields["definitions"]
    assert "Synthetic RF survey orchestration workflow" in draft_ts.text

    # Non-Touchstone, non-TypeScript junk stays CATALOG L0 with original note
    odd_file = tmp_path / "odd.ts"
    odd_text = "nothing block-like here\n1 2 3\n"
    odd_file.write_text(odd_text, encoding="utf-8")
    st_odd = odd_file.stat()
    rec_odd = FileRecord(
        path=odd_file,
        rel_path="odd.ts",
        name="odd.ts",
        ext="ts",
        size=st_odd.st_size,
        mtime_ns=st_odd.st_mtime_ns,
        content_sha256="0" * 64,
        root_id="demo",
        root_path=tmp_path,
    )
    ctx_odd = ExtractContext(rec_odd, tmp_path / "tmp", tmp_path / "derived", {})
    (draft_odd,) = list(conn.extract(ctx_odd))
    assert draft_odd.kind == "file"
    assert draft_odd.level == Level.CATALOG
    assert draft_odd.fields["note"] == "not recognised as Touchstone 2.0: registered, not parsed"
