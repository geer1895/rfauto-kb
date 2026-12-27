"""Strictly opt-in local hot-memory daemon for low-latency design-kb queries.

Pure stdlib implementation (``http.server.ThreadingHTTPServer`` + ``urllib``).
Security model:

- Binds strictly to ``127.0.0.1``. Non-loopback bind addresses are rejected.
- Generates a fresh 256-bit bearer token (``secrets.token_hex(32)``) on start.
- Writes ``<home>/.daemon.json`` with mode ``0o600`` on POSIX and removes it
  cleanly on shutdown (only if it still points to this daemon's token).
- Requires ``Authorization: Bearer <token>`` on every endpoint, verified with
  constant-time ``hmac.compare_digest``.
- Dispatches only to an explicit allow-list of read-only query functions.
- Never creates ``~/.design-kb`` (or ``home``) on import or status checks.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import secrets
import signal
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import __version__, context, service
from .config import LibraryConfig
from .store import Store, utcnow

DAEMON_META_NAME = ".daemon.json"
LOOPBACK_HOST = "127.0.0.1"
_MAX_BODY_BYTES = 16 * 1024 * 1024
_LOGGER = logging.getLogger("design_kb.daemon")

_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

ALLOW_LISTED_METHODS = frozenset({
    "search",
    "context",
    "diagnose_design_issue",
    "worked_case",
    "acceleration_plan",
    "nearest_eval",
    "prior_pack",
    "empirical_jacobian",
    "consolidate_template",
    "consolidate_library",
    "waveform_features",
    "search_waveforms_by_features",
    "find_designs_by_spec",
    "explain_asset_path",
})


def _meta_path(home: Path) -> Path:
    return Path(home).expanduser() / DAEMON_META_NAME


def _write_meta(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{DAEMON_META_NAME}.{os.getpid()}.{threading.get_ident()}.tmp"
    raw = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = os.open(str(tmp), flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    if os.name == "posix":
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
    os.replace(tmp, path)


def _read_meta(home: Path) -> dict[str, Any] | None:
    path = _meta_path(home)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    host = data.get("host")
    port = data.get("port")
    token = data.get("token")
    if host != LOOPBACK_HOST or not isinstance(port, int) or port <= 0 or not isinstance(token, str) or not token:
        return None
    return data


def _remove_meta(path: Path, *, expected_token: str | None = None) -> None:
    if not path.is_file():
        return
    if expected_token is not None:
        try:
            current = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(current, dict) or current.get("token") != expected_token:
            return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _model_name(obj: Any) -> str | None:
    if obj is None:
        return None
    name = getattr(obj, "name", None)
    if isinstance(name, str) and name:
        return name
    return type(obj).__name__


class _DaemonState:
    """Warm in-memory library state guarded by an ``RLock``."""

    def __init__(
        self,
        home: Path,
        *,
        token: str,
        preload_models: bool = True,
    ) -> None:
        self.home = Path(home).expanduser().resolve()
        self.token = token
        self.started_mono = time.monotonic()
        self.started_at = utcnow()
        self.lock = threading.RLock()
        self.queries_served = 0
        self.config = LibraryConfig.load(self.home)
        self.store = Store.open(self.home / "dkb.sqlite3", threaded=True)
        self.encoder: Any = None
        self.reranker: Any = None
        self.extra_synonyms: tuple[tuple[str, ...], ...] = ()
        self._closed = False

        try:
            from .synonyms import load_library_synonyms

            self.extra_synonyms = load_library_synonyms(self.config)
        except Exception as exc:
            _LOGGER.warning("could not load library synonyms: %s", exc)
            self.extra_synonyms = ()

        if preload_models:
            self._load_models()

    def _load_models(self) -> None:
        vec_spec = (self.config.models.vector_encoder or "").strip()
        if vec_spec:
            try:
                from .vectors import encoder_cached

                self.encoder = encoder_cached(vec_spec)
            except Exception as exc:
                _LOGGER.warning("could not preload vector encoder %r: %s", vec_spec, exc)
                self.encoder = None
        rr_spec = (self.config.models.reranker or "").strip()
        if rr_spec:
            try:
                from .vectors import reranker_cached

                self.reranker = reranker_cached(rr_spec)
            except Exception as exc:
                _LOGGER.warning("could not preload reranker %r: %s", rr_spec, exc)
                self.reranker = None

    def health(self) -> dict[str, Any]:
        with self.lock:
            return {
                "ok": True,
                "pid": os.getpid(),
                "uptime_s": round(time.monotonic() - self.started_mono, 3),
                "encoder": _model_name(self.encoder),
                "reranker": _model_name(self.reranker),
                "queries_served": self.queries_served,
            }

    def dispatch(self, method: str, params: dict[str, Any]) -> Any:
        if method not in ALLOW_LISTED_METHODS:
            raise KeyError(f"unknown method: {method}")
        args = dict(params)
        with self.lock:
            self.queries_served += 1
            if method == "search":
                args.pop("encoder", None)
                args.pop("reranker", None)
                args.pop("extra_synonyms", None)
                if "query" in args and "text" not in args:
                    args["text"] = args.pop("query")
                if "where" in args and isinstance(args["where"], list):
                    args["where"] = [
                        tuple(item) if isinstance(item, (list, tuple)) else item
                        for item in args["where"]
                    ]
                args.setdefault("expand", self.config.search.query_expansion)
                return service.search_assets(
                    self.store,
                    encoder=self.encoder,
                    reranker=self.reranker,
                    extra_synonyms=self.extra_synonyms,
                    **args,
                )
            if method == "context":
                args.pop("encoder", None)
                args.pop("reranker", None)
                query = args.pop("query", None)
                if query is None:
                    raise ValueError("context requires 'query'")
                return context.context_pack(
                    self.store,
                    query,
                    encoder=self.encoder,
                    reranker=self.reranker,
                    **args,
                )
            if method == "diagnose_design_issue":
                args.pop("encoder", None)
                args.pop("reranker", None)
                args.pop("extra_synonyms", None)
                args.setdefault("expand", self.config.search.query_expansion)
                return service.diagnose_design_issue(
                    self.store,
                    encoder=self.encoder,
                    reranker=self.reranker,
                    extra_synonyms=self.extra_synonyms,
                    **args,
                )
            if method == "worked_case":
                return service.worked_case(self.store, **args)
            if method == "acceleration_plan":
                return service.acceleration_plan(self.store, **args)
            if method == "nearest_eval":
                return service.nearest_eval(self.store, **args)
            if method == "prior_pack":
                return service.prior_pack(self.store, **args)
            if method == "empirical_jacobian":
                return service.empirical_jacobian(self.store, **args)
            if method == "consolidate_template":
                return service.consolidate_template(self.store, **args)
            if method == "consolidate_library":
                return service.consolidate_library(self.store, **args)
            if method == "waveform_features":
                return service.waveform_features(self.store, **args)
            if method == "search_waveforms_by_features":
                return service.search_waveforms_by_features(self.store, **args)
            if method == "find_designs_by_spec":
                return service.find_designs_by_spec(self.store, **args)
            if method == "explain_asset_path":
                return service.explain_asset_path(self.store, **args)
        raise KeyError(f"unknown method: {method}")

    def close(self) -> None:
        with self.lock:
            if self._closed:
                return
            self._closed = True
            self.store.close()


class _DaemonHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = False
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_class: type[BaseHTTPRequestHandler],
        state: _DaemonState,
    ) -> None:
        self.state = state
        super().__init__(server_address, handler_class)


def _make_handler() -> type[BaseHTTPRequestHandler]:
    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            _LOGGER.debug("%s - %s", self.address_string(), format % args)

        def _drain_or_close(self, max_bytes: int = 65536) -> None:
            raw_len = self.headers.get("Content-Length")
            try:
                length = int(raw_len) if raw_len is not None else 0
            except ValueError:
                self.close_connection = True
                return
            if 0 < length <= max_bytes:
                try:
                    self.rfile.read(length)
                except OSError:
                    self.close_connection = True
            elif length > max_bytes:
                self.close_connection = True

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            if self.close_connection:
                self.send_header("Connection", "close")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _authorized(self) -> bool:
            header = self.headers.get("Authorization") or ""
            prefix = "Bearer "
            if not header.startswith(prefix):
                return False
            supplied = header[len(prefix):]
            expected = self.server.state.token  # type: ignore[attr-defined]
            return hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))

        def _read_json_body(self) -> dict[str, Any]:
            raw_len = self.headers.get("Content-Length")
            if raw_len is None:
                return {}
            try:
                length = int(raw_len)
            except ValueError as exc:
                raise ValueError("invalid Content-Length header") from exc
            if length < 0 or length > _MAX_BODY_BYTES:
                raise ValueError(f"request body exceeds limit ({_MAX_BODY_BYTES} bytes)")
            if length == 0:
                return {}
            body = self.rfile.read(length)
            try:
                parsed = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise ValueError(f"invalid JSON body: {exc}") from exc
            if not isinstance(parsed, dict):
                raise ValueError("request body must be a JSON object")
            return parsed

        def do_GET(self) -> None:  # noqa: N802
            if not self._authorized():
                self._send_json(401, {"ok": False, "error": "unauthorized"})
                return
            path = self.path.split("?", 1)[0]
            if path == "/health":
                self._send_json(200, self.server.state.health())  # type: ignore[attr-defined]
                return
            self._send_json(404, {"ok": False, "error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            if not self._authorized():
                self._drain_or_close()
                self._send_json(401, {"ok": False, "error": "unauthorized"})
                return
            path = self.path.split("?", 1)[0]
            if path == "/shutdown":
                self._drain_or_close()
                self._send_json(200, {"ok": True, "stopping": True})
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return
            if path != "/rpc":
                self._drain_or_close()
                self._send_json(404, {"ok": False, "error": "not found"})
                return
            try:
                body = self._read_json_body()
            except ValueError as exc:
                self.close_connection = True
                self._send_json(400, {"ok": False, "error": str(exc)})
                return
            method = body.get("method")
            params = body.get("params")
            if not isinstance(method, str) or not method:
                self._send_json(400, {"ok": False, "error": "unknown method"})
                return
            if params is None:
                params = {}
            if not isinstance(params, dict):
                self._send_json(400, {"ok": False, "error": "'params' must be a JSON object"})
                return
            if method not in ALLOW_LISTED_METHODS:
                self._send_json(400, {"ok": False, "error": "unknown method"})
                return
            try:
                result = self.server.state.dispatch(method, params)  # type: ignore[attr-defined]
            except KeyError:
                self._send_json(400, {"ok": False, "error": "unknown method"})
                return
            except (ValueError, TypeError) as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
                return
            except Exception as exc:
                _LOGGER.exception("daemon RPC %s failed", method)
                self._send_json(500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})
                return
            self._send_json(200, {"ok": True, "result": result})

    return _Handler


@dataclass
class DaemonHandle:
    """Handle for an in-process daemon running on a background thread."""

    home: Path
    host: str
    port: int
    pid: int
    token: str
    started_at: str
    version: str
    meta_path: Path
    server: _DaemonHTTPServer
    thread: threading.Thread
    state: _DaemonState
    _stopped: bool = False

    def stop(self, timeout: float = 5.0) -> None:
        if self._stopped:
            return
        self._stopped = True
        try:
            self.server.shutdown()
        except Exception:
            pass
        if self.thread.is_alive():
            self.thread.join(timeout=timeout)
        try:
            self.server.server_close()
        except Exception:
            pass
        self.state.close()
        _remove_meta(self.meta_path, expected_token=self.token)


def _validate_bind_host(host: str) -> str:
    cleaned = (host or "").strip()
    if cleaned != LOOPBACK_HOST:
        raise ValueError(f"daemon must bind strictly to {LOOPBACK_HOST}, got {host!r}")
    return LOOPBACK_HOST


def _build_daemon(
    home: Path,
    *,
    host: str = LOOPBACK_HOST,
    port: int = 0,
    preload_models: bool = True,
) -> tuple[_DaemonHTTPServer, _DaemonState, dict[str, Any], Path]:
    bind_host = _validate_bind_host(host)
    home_path = Path(home).expanduser().resolve()
    token = secrets.token_hex(32)
    state = _DaemonState(home_path, token=token, preload_models=preload_models)
    try:
        server = _DaemonHTTPServer((bind_host, int(port)), _make_handler(), state)
    except BaseException:
        state.close()
        raise
    bound_host, bound_port = server.server_address[:2]
    meta = {
        "pid": os.getpid(),
        "host": str(bound_host),
        "port": int(bound_port),
        "token": token,
        "started_at": state.started_at,
        "version": __version__,
    }
    meta_file = _meta_path(home_path)
    try:
        _write_meta(meta_file, meta)
    except BaseException:
        server.server_close()
        state.close()
        raise
    return server, state, meta, meta_file


def start_daemon(
    home: Path,
    *,
    host: str = LOOPBACK_HOST,
    port: int = 0,
    preload_models: bool = True,
) -> DaemonHandle:
    """Start the local hot-memory daemon on a background thread and return its handle."""
    server, state, meta, meta_file = _build_daemon(
        home, host=host, port=port, preload_models=preload_models
    )
    thread = threading.Thread(target=server.serve_forever, name="design-kb-daemon", daemon=True)
    thread.start()
    return DaemonHandle(
        home=state.home,
        host=meta["host"],
        port=meta["port"],
        pid=meta["pid"],
        token=meta["token"],
        started_at=meta["started_at"],
        version=meta["version"],
        meta_path=meta_file,
        server=server,
        thread=thread,
        state=state,
    )


def serve_daemon(
    home: Path,
    *,
    host: str = LOOPBACK_HOST,
    port: int = 0,
    preload_models: bool = True,
) -> None:
    """Run the local hot-memory daemon in the foreground until stopped."""
    server, state, meta, meta_file = _build_daemon(
        home, host=host, port=port, preload_models=preload_models
    )
    prev_handlers: dict[int, Any] = {}

    def _handle_stop(_signum: int, _frame: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                prev_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, _handle_stop)
            except (OSError, ValueError):
                pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        for sig, handler in prev_handlers.items():
            try:
                signal.signal(sig, handler)
            except (OSError, ValueError):
                pass
        try:
            server.server_close()
        except Exception:
            pass
        state.close()
        _remove_meta(meta_file, expected_token=meta["token"])


class DaemonClient:
    """HTTP client for a running local design-kb daemon."""

    def __init__(self, host: str, port: int, token: str, *, meta: dict[str, Any] | None = None) -> None:
        self.host = host
        self.port = int(port)
        self.token = token
        self.meta = dict(meta) if meta else {}
        self.base_url = f"http://{self.host}:{self.port}"

    def _request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json",
        }
        data: bytes | None = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            data=data,
            method=method,
            headers=headers,
        )
        try:
            with _NO_PROXY_OPENER.open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            err_raw = exc.read().decode("utf-8", "replace")
            try:
                err_payload = json.loads(err_raw)
                message = err_payload.get("error") or err_raw
            except ValueError:
                message = err_raw
            raise RuntimeError(f"daemon HTTP {exc.code}: {message}") from exc
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise RuntimeError("daemon returned non-object JSON response")
        return parsed

    def health(self, *, timeout: float = 5.0) -> dict[str, Any]:
        return self._request("GET", "/health", timeout=timeout)

    def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/rpc",
            {"method": method, "params": params or {}},
            timeout=timeout,
        )

    def shutdown(self, *, timeout: float = 5.0) -> dict[str, Any]:
        return self._request("POST", "/shutdown", {}, timeout=timeout)

    @classmethod
    def try_connect(cls, home: Path, *, timeout: float = 5.0) -> DaemonClient | None:
        """Connect to a live daemon recorded in ``<home>/.daemon.json``, or return ``None``."""
        meta = _read_meta(home)
        if meta is None:
            return None
        client = cls(meta["host"], meta["port"], meta["token"], meta=meta)
        try:
            health = client.health(timeout=timeout)
        except Exception:
            return None
        if not health.get("ok"):
            return None
        return client


def daemon_status(home: Path) -> dict[str, Any]:
    """Return status of the daemon for ``home`` without creating any directory."""
    home_path = Path(home).expanduser()
    meta_file = _meta_path(home_path)
    meta = _read_meta(home_path)
    if meta is None:
        return {
            "running": False,
            "home": str(home_path),
            "meta_exists": meta_file.is_file(),
        }
    client = DaemonClient(meta["host"], meta["port"], meta["token"], meta=meta)
    try:
        health = client.health(timeout=2.0)
    except Exception as exc:
        return {
            "running": False,
            "home": str(home_path),
            "meta_exists": True,
            "stale": True,
            "pid": meta.get("pid"),
            "host": meta.get("host"),
            "port": meta.get("port"),
            "error": str(exc),
        }
    return {
        "running": bool(health.get("ok")),
        "home": str(home_path),
        "meta_exists": True,
        "pid": health.get("pid", meta.get("pid")),
        "host": meta.get("host"),
        "port": meta.get("port"),
        "started_at": meta.get("started_at"),
        "version": meta.get("version"),
        "uptime_s": health.get("uptime_s"),
        "encoder": health.get("encoder"),
        "reranker": health.get("reranker"),
        "queries_served": health.get("queries_served"),
    }


def stop_daemon(home: Path, *, timeout: float = 5.0) -> dict[str, Any]:
    """Stop the daemon recorded in ``<home>/.daemon.json`` and wait for exit."""
    home_path = Path(home).expanduser()
    meta_file = _meta_path(home_path)
    meta = _read_meta(home_path)
    if meta is None:
        return {"ok": True, "stopped": False, "running": False, "reason": "not running"}
    client = DaemonClient(meta["host"], meta["port"], meta["token"], meta=meta)
    try:
        resp = client.shutdown(timeout=timeout)
    except Exception as exc:
        _remove_meta(meta_file, expected_token=meta["token"])
        return {
            "ok": True,
            "stopped": False,
            "running": False,
            "cleaned_stale": True,
            "error": str(exc),
        }
    deadline = time.monotonic() + max(0.5, float(timeout))
    while time.monotonic() < deadline:
        if not meta_file.is_file():
            break
        try:
            client.health(timeout=0.5)
        except Exception:
            break
        time.sleep(0.05)
    _remove_meta(meta_file, expected_token=meta["token"])
    return {"ok": bool(resp.get("ok")), "stopped": True, "running": False, "pid": meta.get("pid")}


def rpc_call(
    home: Path,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    timeout: float = 30.0,
) -> dict[str, Any] | None:
    """Call a daemon RPC method if a live daemon is available, otherwise return ``None``."""
    connect_timeout = min(float(timeout), 5.0)
    client = DaemonClient.try_connect(home, timeout=connect_timeout)
    if client is None:
        return None
    return client.call(method, params, timeout=timeout)
