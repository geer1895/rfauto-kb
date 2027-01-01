"""Regression tests for Server32C v6 audit fixes (design-kb).

Covers:
1. Thread-safety locks exist in connectors/pdf.py (_PDFIUM_LOCK) and ocr.py (_OCR_RUN_LOCK)
   and serialize concurrent invocations cleanly without overlap.
2. ocr.recognize rejects >80MP decompression-bomb images cleanly with ValueError.
3. Office temporary lock files (~$*.docx) are skipped by pipeline exclusion.
4. run_hygiene_audit removes the hardcoded 1000-row cap, supports offset & limit<=0,
   and CLI prints an explicit [TRUNCATED: ...] banner when truncated=True.
5. SCHEMA_VERSION stays 17 and core dependencies remain strictly 2.
"""

from __future__ import annotations

import threading
import time
import tomllib
from pathlib import Path

import pytest
from typer.testing import CliRunner

from design_kb import ocr
from design_kb.cli import app
from design_kb.connectors import pdf as pdf_conn
from design_kb.family_exchange import run_hygiene_audit
from design_kb.pipeline import _excluded
from design_kb.store import SCHEMA_VERSION, Store


def test_locks_exist_and_serialize_ocr_calls(monkeypatch) -> None:
    assert hasattr(pdf_conn, "_PDFIUM_LOCK")
    assert hasattr(ocr, "_OCR_RUN_LOCK")

    active = 0
    max_active = 0
    guard = threading.Lock()

    def _fake_engine(_data):
        nonlocal active, max_active
        with guard:
            active += 1
            max_active = max(max_active, active)
        time.sleep(0.03)
        with guard:
            active -= 1
        return ([([[0, 0], [10, 0], [10, 10], [0, 10]], "ok", 0.99)], 0.01)

    monkeypatch.setattr(ocr, "engine", lambda: _fake_engine)
    threads = [
        threading.Thread(target=ocr._read, args=(b"img", time.perf_counter()))
        for _ in range(4)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)
    assert max_active == 1


def test_ocr_rejects_decompression_bomb_before_convert() -> None:
    class _BombImg:
        width = 10_000
        height = 9_000  # 90 MP > 80 MP cap

        def convert(self, _mode):
            raise AssertionError("convert() must not be called for >80MP image")

    with pytest.raises(ValueError, match="safe OCR pixel cap"):
        ocr.recognize(_BombImg())


def test_office_temp_lock_files_excluded() -> None:
    assert _excluded("~$report.docx", []) is True
    assert _excluded("nested/~$slides.pptx", []) is True
    assert _excluded("nested/report.docx", []) is False


def test_hygiene_audit_exceeds_1000_cap_and_cli_truncation_banner(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    store = Store.open(home / "dkb.sqlite3")
    try:
        rows = [
            (
                f"asset-{i:04d}",
                "design_run",
                f"Run {i}",
                "",
                '{"template_family": "demo"}',
                "[]",
                f"loc-{i:04d}",
                2,
                "deterministic",
                "{}",
                f"2026-01-01T00:{i // 60:02d}:{i % 60:02d}+00:00",
            )
            for i in range(1205)
        ]
        store.conn.executemany(
            "INSERT INTO assets "
            "(asset_id, kind, title, text, fields_json, tags_json, locator, level, method, evidence_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        store.commit()

        full = run_hygiene_audit(store, limit=2500)
        assert full["total_assets"] == 1205
        assert full["assets_scanned"] == 1205
        assert full["truncated"] is False

        unlimited = run_hygiene_audit(store, limit=0)
        assert unlimited["assets_scanned"] == 1205
        assert unlimited["truncated"] is False

        paged = run_hygiene_audit(store, limit=100, offset=1150)
        assert paged["assets_scanned"] == 55
        assert paged["truncated"] is False
    finally:
        store.close()

    runner = CliRunner()
    res = runner.invoke(
        app,
        ["--home", str(home), "hygiene-audit", "--limit", "100"],
    )
    assert res.exit_code == 0, res.stdout
    assert "[TRUNCATED: scanned 100/1205 assets" in res.stdout


def test_schema_version_and_core_deps_locked() -> None:
    assert SCHEMA_VERSION == 17
    pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    deps = data["project"]["dependencies"]
    assert len(deps) == 2
    assert any("typer" in d.lower() for d in deps)
    assert any("pyyaml" in d.lower() for d in deps)
