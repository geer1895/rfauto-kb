"""Synthetic tests for v0.10.0 feature-freeze polish: fast/ocr flags, editor dir skip,
PDF thin-rect & caption-anchored tables, local-only --include-nda & hints, archive dedupe."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

from typer.testing import CliRunner

from design_kb.cli import app
from design_kb.config import IngestSettings, LibraryConfig, RootConfig
from design_kb.connectors import default_registry
from design_kb.pipeline import Ingestor, dir_excluded
from design_kb.search import SearchQuery, run_search
from design_kb.service import search_assets
from design_kb.store import Store

runner = CliRunner()


def _write_simple_s2p(path: Path, s11_db: float = -18.0, s21_db: float = -1.2) -> None:
    lines = ["# GHZ S DB R 50"]
    for f in (2.0, 2.5, 3.0, 3.5, 4.0):
        lines.append(f"{f:.2f} {s11_db:.2f} -30.0 {s21_db:.2f} -45.0 {s21_db:.2f} -45.0 {s11_db:.2f} -30.0")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _make_caption_table_pdf(path: Path) -> None:
    """Create a synthetic PDF whose table uses thin horizontal filled rects (zero line segments)."""
    from reportlab.lib.pagesizes import letter
    from reportlab.pdfgen import canvas

    c = canvas.Canvas(str(path), pagesize=letter, invariant=1)
    c.setFont("Helvetica-Bold", 10)
    c.drawString(72, 700, "TABLE I")
    c.drawString(72, 686, "Comparison of Substrate Parameters")
    # Thin horizontal filled rectangles (not line segments) like LaTeX/Word exports.
    c.setFillColorRGB(0, 0, 0)
    for ry in (676, 658, 600):
        c.rect(72, ry, 420, 0.9, stroke=0, fill=1)
    c.setFont("Helvetica", 9.5)
    rows = [
        ("Material", "Dk", "Df", "Thickness"),
        ("RO4350B", "3.48", "0.0037", "0.508 mm"),
        ("RO4003C", "3.55", "0.0027", "0.813 mm"),
        ("FR-4", "4.40", "0.0200", "1.600 mm"),
    ]
    xs = (76, 185, 275, 365)
    ys = (663, 643, 626, 609)
    for r_y, row in zip(ys, rows, strict=True):
        for c_x, cell in zip(xs, row, strict=True):
            c.drawString(c_x, r_y, cell)
    c.setFont("Helvetica", 10)
    c.drawString(
        72,
        550,
        "Measured insertion loss agrees closely with simulated electromagnetic behavior across band.",
    )
    c.showPage()
    c.save()


def test_ingest_ocr_default_preserved_and_fast_flags(tmp_path: Path, monkeypatch) -> None:
    assert IngestSettings().ocr is True

    root_dir = tmp_path / "src_root"
    root_dir.mkdir()
    (root_dir / "note.txt").write_text("microstrip bandpass filter 3.5 GHz\n", encoding="utf-8")
    home = tmp_path / "lib"

    captured_ocr: list[bool] = []
    captured_workers: list[int] = []
    orig_init = Ingestor.__init__
    orig_scan = Ingestor.scan

    def spy_init(self, store, registry, lib_home, settings, *, guard=True):
        captured_ocr.append(bool(settings.ocr))
        orig_init(self, store, registry, lib_home, settings, guard=guard)

    def spy_scan(self, target, *, dry_run=False, limit=None, force=False, workers=1):
        captured_workers.append(int(workers))
        return orig_scan(self, target, dry_run=dry_run, limit=limit, force=force, workers=workers)

    monkeypatch.setattr(Ingestor, "__init__", spy_init)
    monkeypatch.setattr(Ingestor, "scan", spy_scan)

    assert runner.invoke(app, ["--home", str(home), "init"]).exit_code == 0
    assert runner.invoke(app, ["--home", str(home), "root", "add", "r1", str(root_dir)]).exit_code == 0

    r_fast = runner.invoke(app, ["--home", str(home), "scan", "--fast", "--json"])
    assert r_fast.exit_code == 0, r_fast.output
    assert captured_ocr[-1] is False
    assert captured_workers[-1] >= 1

    r_ocr = runner.invoke(app, ["--home", str(home), "scan", "--ocr", "--force", "--json"])
    assert r_ocr.exit_code == 0, r_ocr.output
    assert captured_ocr[-1] is True

    r_no_ocr = runner.invoke(app, ["--home", str(home), "scan", "--no-ocr", "--force", "--json"])
    assert r_no_ocr.exit_code == 0, r_no_ocr.output
    assert captured_ocr[-1] is False


def test_dir_excluded_skips_editor_and_agent_noise_dirs() -> None:
    for noise in (".zcode", ".cursor", ".vscode", ".idea", ".rf_kb", ".design-kb"):
        assert dir_excluded(noise, set()) is True
        assert dir_excluded(noise.upper(), set()) is True
    assert dir_excluded("designs", set()) is False


def test_pdf_thin_rect_and_caption_anchored_table(tmp_path: Path) -> None:
    pdf_dir = tmp_path / "pdf_src"
    pdf_dir.mkdir()
    pdf_path = pdf_dir / "thin_rect_table.pdf"
    _make_caption_table_pdf(pdf_path)

    home = tmp_path / "lib"
    home.mkdir(parents=True, exist_ok=True)
    cfg = LibraryConfig(home=home, roots=[RootConfig(name="r", path=pdf_dir)])
    store = Store.open(home / "dkb.sqlite3")
    try:
        ing = Ingestor(store, default_registry(), home, cfg.ingest)
        ing.scan(cfg.roots[0], dry_run=False)
        rows = store.conn.execute("SELECT title, fields_json FROM assets WHERE kind = 'table'").fetchall()
        assert len(rows) >= 1, f"expected >= 1 table asset, got {len(rows)}"
        flat_text = " ".join(
            str(c)
            for row in rows
            for r in (json.loads(row["fields_json"]).get("rows") or [])
            for c in r
        )
        assert "RO4350B" in flat_text or "RO4003C" in flat_text
    finally:
        store.close()


def test_local_include_nda_hints_refusal_and_mcp_fail_closed(tmp_path: Path) -> None:
    nda_dir = tmp_path / "nda_proj"
    nda_dir.mkdir()
    (nda_dir / "summary.txt").write_text("S11 measured return loss at 3.5 GHz is -20 dB\n", encoding="utf-8")
    _write_simple_s2p(nda_dir / "filter.s2p", s11_db=-20.0, s21_db=-1.0)

    home = tmp_path / "lib"
    assert runner.invoke(app, ["--home", str(home), "init"]).exit_code == 0
    assert (
        runner.invoke(app, ["--home", str(home), "root", "add", "secret", str(nda_dir), "--nda"]).exit_code
        == 0
    )
    assert runner.invoke(app, ["--home", str(home), "scan", "--fast"]).exit_code == 0
    assert runner.invoke(app, ["--home", str(home), "rebuild-waveforms"]).exit_code == 0

    # Default CLI search excludes NDA and reports nda_roots_excluded == 1
    r_def = runner.invoke(app, ["--home", str(home), "search", "S11", "--json"])
    assert r_def.exit_code == 0, r_def.output
    d_def = json.loads(r_def.output)
    assert d_def["total"] == 0
    assert d_def["nda_roots_excluded"] == 1

    # Text hint mentions --include-nda
    r_txt = runner.invoke(app, ["--home", str(home), "search", "S11"])
    assert r_txt.exit_code == 0
    assert "--include-nda" in r_txt.output

    # Local --include-nda returns NDA hits
    r_inc = runner.invoke(app, ["--home", str(home), "search", "S11", "--include-nda", "--json"])
    assert r_inc.exit_code == 0, r_inc.output
    assert json.loads(r_inc.output)["total"] >= 1

    # --include-nda + --attach-lib is strictly refused with exit 2
    peer = tmp_path / "peer_lib"
    peer.mkdir()
    r_ref = runner.invoke(
        app, ["--home", str(home), "search", "S11", "--include-nda", "--attach-lib", str(peer)]
    )
    assert r_ref.exit_code == 2

    # wave-search excludes NDA by default + hints, --include-nda finds it
    rw_def = runner.invoke(
        app, ["--home", str(home), "wave-search", "--f-min", "2.5", "--f-max", "3.5", "--json"]
    )
    assert rw_def.exit_code == 0, rw_def.output
    dw_def = json.loads(rw_def.output)
    assert dw_def["total"] == 0
    assert dw_def["nda_roots_excluded"] == 1

    rw_inc = runner.invoke(
        app,
        ["--home", str(home), "wave-search", "--f-min", "2.5", "--f-max", "3.5", "--include-nda", "--json"],
    )
    assert rw_inc.exit_code == 0, rw_inc.output
    assert json.loads(rw_inc.output)["total"] >= 1

    # MCP/service search remains strictly fail-closed (0 NDA leaks; never include_nda=True or exposed param).
    mcp_src = (Path(__file__).resolve().parents[1] / "src" / "design_kb" / "mcp_server.py").read_text(
        encoding="utf-8"
    )
    assert "include_nda=True" not in mcp_src
    assert "include_nda:" not in mcp_src
    assert "exclude_nda=False" not in mcp_src
    store = Store.open(home / "dkb.sqlite3")
    try:
        mcp_res = search_assets(store, text="S11")
        assert mcp_res["total"] == 0
        assert mcp_res["hits"] == []
    finally:
        store.close()


def test_archive_duplicate_hits_folded_without_dedup_mark(tmp_path: Path) -> None:
    root_dir = tmp_path / "dup_src"
    root_dir.mkdir()
    payload = "Unique RF resonator coupling bandwidth specification 4.75 GHz.\n"
    raw_file = root_dir / "spec.txt"
    raw_file.write_text(payload, encoding="utf-8")
    zip_path = root_dir / "backup.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("spec_copy.txt", payload)

    home = tmp_path / "lib"
    cfg = LibraryConfig(home=home, roots=[RootConfig(name="r", path=root_dir)])
    home.mkdir(parents=True, exist_ok=True)
    store = Store.open(home / "dkb.sqlite3")
    try:
        ing = Ingestor(store, default_registry(), home, cfg.ingest)
        ing.scan(cfg.roots[0], dry_run=False)
        hits, _total = run_search(store, SearchQuery(text="resonator coupling 4.75", limit=10))
        # Confirm real archive member exists alongside the raw file.
        cont_rows = store.conn.execute(
            "SELECT COUNT(*) FROM files WHERE container IS NOT NULL AND container != ''"
        ).fetchone()[0]
        assert cont_rows >= 1
        assert hits

        # Exercise _collapse_archive_duplicate_hits deterministically across Windows & Linux
        # by inserting two distinct asset_ids linked to a non-archive file and an archive member
        # sharing the same (content_sha256, kind, locator).
        from design_kb.search import fold_copies

        shared_sha = "a" * 64
        root_row = store.conn.execute("SELECT id FROM roots LIMIT 1").fetchone()
        root_id = str(root_row[0])
        store.conn.execute(
            "INSERT INTO files (file_id, root_id, rel_path, name, ext, size, mtime_ns, "
            "content_sha256, container, depth, level, status, n_assets, scanned_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("fid_raw_syn", root_id, "syn_raw.txt", "syn_raw.txt", "txt", 10, 1, shared_sha, None, 0, 1, "ok", 1, "2026-01-01T00:00:00Z"),
        )
        store.conn.execute(
            "INSERT INTO files (file_id, root_id, rel_path, name, ext, size, mtime_ns, "
            "content_sha256, container, depth, level, status, n_assets, scanned_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("fid_arc_syn", root_id, "backup.zip::syn_copy.txt", "syn_copy.txt", "txt", 10, 1, shared_sha, "backup.zip", 1, 1, "ok", 1, "2026-01-01T00:00:00Z"),
        )
        for aid, fid in (("aid_raw_syn", "fid_raw_syn"), ("aid_arc_syn", "fid_arc_syn")):
            store.conn.execute(
                "INSERT INTO assets (asset_id, kind, title, text, fields_json, tags_json, locator, level, method, evidence_json, created_at) "
                "VALUES (?, 'section', 'spec', 'body', '{}', '[]', 's1', 1, 'parser', '{}', '2026-01-01T00:00:00Z')",
                (aid,),
            )
            store.conn.execute(
                "INSERT INTO file_assets (file_id, asset_id, ordinal) VALUES (?, ?, 0)",
                (fid, aid),
            )
        store.conn.commit()
        synth = [
            {"asset_id": "aid_raw_syn", "kind": "section", "locator": "s1", "score": 1.0},
            {"asset_id": "aid_arc_syn", "kind": "section", "locator": "s1", "score": 0.9},
        ]
        out = fold_copies(store, synth)
        assert len(out) == 1
        assert out[0]["asset_id"] == "aid_raw_syn"
        assert out[0]["duplicate_archive_copies_folded"] == 1
    finally:
        store.close()
