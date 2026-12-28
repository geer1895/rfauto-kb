from __future__ import annotations

import json
import shutil
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from typer.testing import CliRunner

from design_kb.cli import app
from design_kb.config import LibraryConfig, RootConfig
from design_kb.models import Provider, check_models
from design_kb.store import Store


def test_provider_check_and_cli_models_check_with_mock_http(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:
            if self.path == "/v1/models":
                body = json.dumps({"data": [{"id": "qwen2.5:14b-instruct"}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                self.wfile.flush()
                return
            self.send_response(404)
            self.end_headers()

    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        monkeypatch.setenv("TEST_DKB_API_KEY", "sk-secret-value")
        cfg = LibraryConfig(home=tmp_path)
        cfg.models.chat_base_url = f"http://127.0.0.1:{port}/v1"
        cfg.models.chat_model = "qwen2.5:14b-instruct"
        cfg.models.chat_api_key_env = "TEST_DKB_API_KEY"
        cfg.models.vector_encoder = "hashing"
        cfg.save()

        rep = check_models(cfg, ping=True)
        assert rep["ok"] is True
        assert rep["api_key_present"] is True
        assert rep["chat"]["reachable"] is True
        assert rep["chat"]["model_listed"] is True
        # Secret key must never appear anywhere in serialized output
        assert "sk-secret-value" not in json.dumps(rep)

        runner = CliRunner()
        ok_res = runner.invoke(app, ["--home", str(tmp_path), "models", "check", "--ping", "--json"])
        assert ok_res.exit_code == 0 and json.loads(ok_res.stdout)["ok"] is True

        # Missing env var must fail check
        monkeypatch.delenv("TEST_DKB_API_KEY", raising=False)
        bad_res = runner.invoke(app, ["--home", str(tmp_path), "models", "check", "--json"])
        assert bad_res.exit_code == 1 and json.loads(bad_res.stdout)["issues"]

        # Unreachable endpoint exits 1 on --ping
        unreachable = Provider("http://127.0.0.1:1/v1", "m", timeout_s=1).check(ping=True)
        assert unreachable["reachable"] is False
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.skipif(sys.platform != "win32" or shutil.which("powershell") is None, reason="Windows PowerShell hook test")
def test_powershell_post_run_hook_runs_watch_once_on_temp_library(tmp_path: Path) -> None:
    home = tmp_path / "lib"
    runs = tmp_path / "runs"
    runs.mkdir(parents=True)
    (runs / "note.md").write_text("# Post-run summary\nS11 reached -24.5 dB.\n", encoding="utf-8")

    cfg = LibraryConfig(home=home, roots=[RootConfig(name="runs", path=runs)])
    cfg.save()
    Store.open(home / "dkb.sqlite3").close()

    hook = Path(__file__).resolve().parents[1] / "examples" / "hooks" / "rfauto_post_run.ps1"
    dkb_exe = Path(sys.executable).with_name("dkb.exe")
    proc = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(hook),
            "-HomeDir",
            str(home),
            "-Root",
            "runs",
            "-DkbExe",
            str(dkb_exe),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    payload = json.loads(proc.stdout)
    assert isinstance(payload, list) and len(payload) == 1 and payload[0]["status"] == "ok"
