"""Talking to a text or vision model: one small client, and only when the user points at one.

Everything in this package works with no model at all. Where a model helps
(describing a picture, pulling fields out of a passage) the call goes through
here, to an OpenAI-compatible chat endpoint: a local server (Ollama, LM Studio,
vLLM, an Open WebUI gateway) or a hosted one. Which one, if any, is the
user's setting in the library's ``dkb.toml``; there is no default and no key
hidden anywhere.

The client is the standard library's ``urllib``: no SDK, so nothing else to
install and nothing that can make a call nobody asked for.
"""

from __future__ import annotations

import base64
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_MIME = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp", ".gif": "image/gif"}
_THINKING = re.compile(r"<think>.*?</think>\s*", re.DOTALL)
MAX_IMAGE_MB = 6


class ModelError(RuntimeError):
    """The endpoint did not answer with a completion. The message says what it did answer."""


def _validate_http_url(base_url: str) -> str:
    cleaned = (base_url or "").strip()
    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise ModelError(f"unsupported endpoint URL scheme (only http/https allowed): {base_url!r}")
    return cleaned


@dataclass
class Provider:
    """An OpenAI-compatible chat endpoint."""

    base_url: str
    model: str
    api_key: str | None = None
    timeout_s: int = 120

    def complete(self, messages: list[dict[str, Any]], *, temperature: float = 0.0) -> str:
        """One completion. ``messages`` is the endpoint's own format (see :func:`text_part`, :func:`image_part`)."""
        base = _validate_http_url(self.base_url)
        body = json.dumps({"model": self.model, "messages": messages, "temperature": temperature}).encode("utf-8")
        request = urllib.request.Request(
            base.rstrip("/") + "/chat/completions", data=body, method="POST",
            headers={"Content-Type": "application/json",
                     **({"Authorization": f"Bearer {self.api_key}"} if self.api_key else {})},
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_s) as response:
                payload = json.loads(response.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as exc:
            raise ModelError(f"the model endpoint answered {exc.code}: {exc.read()[:300]!r}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise ModelError(f"the model endpoint could not be reached: {exc}") from exc
        except ValueError as exc:
            raise ModelError(f"the model endpoint did not answer with JSON: {exc}") from exc
        try:
            content = payload["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise ModelError(f"the model endpoint answered without a completion: {str(payload)[:200]}") from exc
        if content is None:
            raise ModelError("the model endpoint answered with null content")
        return _THINKING.sub("", str(content)).strip()

    @property
    def described(self) -> str:
        """The endpoint and model, for the record: never the key."""
        return f"{self.model} at {self.base_url}"

    def check(self, *, ping: bool = False) -> dict[str, Any]:
        """Inspect endpoint configuration and optionally ping ``GET /models`` (never exposes API keys)."""
        info: dict[str, Any] = {
            "configured": bool(self.base_url and self.model),
            "base_url": self.base_url,
            "model": self.model,
            "has_api_key": bool(self.api_key),
            "pinged": False,
            "reachable": None,
            "status_code": None,
            "model_listed": None,
            "error": None,
        }
        if not ping or not info["configured"]:
            return info
        info["pinged"] = True
        try:
            base = _validate_http_url(self.base_url)
        except ModelError as exc:
            info["reachable"] = False
            info["error"] = str(exc)
            return info
        headers = {"Accept": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        request = urllib.request.Request(
            base.rstrip("/") + "/models",
            method="GET",
            headers=headers,
        )
        try:
            with urllib.request.urlopen(request, timeout=min(self.timeout_s, 10)) as response:
                raw = response.read().decode("utf-8", "replace")
                info["status_code"] = getattr(response, "status", 200)
                info["reachable"] = True
                try:
                    payload = json.loads(raw)
                    ids = {
                        str(item.get("id"))
                        for item in (payload.get("data") or [])
                        if isinstance(item, dict) and item.get("id")
                    }
                    if ids:
                        info["model_listed"] = self.model in ids
                except ValueError:
                    pass
        except urllib.error.HTTPError as exc:
            try:
                info["status_code"] = exc.code
                info["reachable"] = False
                info["error"] = f"HTTP {exc.code}: {exc.read()[:160].decode('utf-8', 'replace')}"
            finally:
                exc.close()
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            info["reachable"] = False
            info["error"] = str(exc)
        return info


def check_models(config: Any, *, ping: bool = False) -> dict[str, Any]:
    """Check chat/vision OpenAI-compatible endpoints, key env vars, and local ONNX paths."""
    settings = config.models
    key_env = str(settings.chat_api_key_env or "")
    key_present = bool(os.environ.get(key_env)) if key_env else None
    chat_provider = provider_from(config, "chat")
    vision_provider = provider_from(config, "vision")
    chat_res = (
        chat_provider.check(ping=ping)
        if chat_provider is not None
        else {"configured": False, "base_url": settings.chat_base_url, "model": settings.chat_model, "reachable": None}
    )
    vision_separate = bool(settings.vision_base_url or settings.vision_model)
    vision_res = (
        vision_provider.check(ping=ping)
        if vision_provider is not None
        else {"configured": False, "base_url": settings.vision_base_url, "model": settings.vision_model, "reachable": None}
    )

    def _local_spec(spec: str) -> dict[str, Any]:
        if not spec:
            return {"configured": False, "spec": "", "exists": None}
        if spec == "hashing":
            return {"configured": True, "spec": spec, "exists": True}
        return {"configured": True, "spec": spec, "exists": Path(spec).exists()}

    issues: list[str] = []
    if key_env and not key_present:
        issues.append(f"environment variable {key_env!r} is not set")
    if ping and chat_res.get("configured") and not chat_res.get("reachable"):
        issues.append(f"chat endpoint unreachable: {chat_res.get('error') or chat_res.get('status_code')}")
    if ping and vision_separate and vision_res.get("configured") and not vision_res.get("reachable"):
        issues.append(f"vision endpoint unreachable: {vision_res.get('error') or vision_res.get('status_code')}")
    vec_info = _local_spec(str(settings.vector_encoder or ""))
    rr_info = _local_spec(str(settings.reranker or ""))
    if vec_info["configured"] and vec_info["exists"] is False:
        issues.append(f"vector_encoder folder not found: {vec_info['spec']}")
    if rr_info["configured"] and rr_info["exists"] is False:
        issues.append(f"reranker folder not found: {rr_info['spec']}")

    return {
        "ok": len(issues) == 0,
        "issues": issues,
        "api_key_env": key_env or None,
        "api_key_present": key_present,
        "chat": chat_res,
        "vision": {"inherits_chat": not vision_separate, **vision_res},
        "vector_encoder": vec_info,
        "reranker": rr_info,
    }


def _same_origin(url_a: str, url_b: str) -> bool:
    pa = urllib.parse.urlsplit((url_a or "").strip())
    pb = urllib.parse.urlsplit((url_b or "").strip())
    return (pa.scheme.lower(), pa.netloc.lower()) == (pb.scheme.lower(), pb.netloc.lower())


def provider_from(config: Any, kind: str = "chat") -> Provider | None:
    """The endpoint the user configured, or None when there is none.

    ``kind`` is "chat" or "vision". A vision endpoint or model of its own is used
    when configured; otherwise pictures go to the chat endpoint. The chat API key
    is never forwarded to a separate ``vision_base_url`` with a different origin.
    """
    settings = config.models
    separate_vision_origin = False
    if kind == "vision" and (settings.vision_base_url or settings.vision_model):
        base = settings.vision_base_url or settings.chat_base_url
        model = settings.vision_model or settings.chat_model
        if settings.vision_base_url and not _same_origin(settings.vision_base_url, settings.chat_base_url):
            separate_vision_origin = True
    else:
        base, model = settings.chat_base_url, settings.chat_model
    if not base or not model:
        return None
    vision_key_env = getattr(settings, "vision_api_key_env", "") or ""
    if kind == "vision" and separate_vision_origin:
        key = os.environ.get(vision_key_env) if vision_key_env else None
    else:
        key = os.environ.get(settings.chat_api_key_env) if settings.chat_api_key_env else None
    return Provider(base, model, key or None)


def text_part(text: str) -> dict[str, Any]:
    return {"type": "text", "text": text}


def image_part(path: Path) -> dict[str, Any]:
    """A picture as the endpoint's image content: a data URL made from the file on disk."""
    mime = _MIME.get(path.suffix.lower(), "application/octet-stream")
    if path.stat().st_size > MAX_IMAGE_MB << 20:
        raise ModelError(f"{path.name} is larger than {MAX_IMAGE_MB} MB: not sent")
    encoded = base64.b64encode(path.read_bytes()).decode("ascii")
    return {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{encoded}"}}


def parse_json(text: str) -> dict[str, Any]:
    """The JSON object in a completion. Models fence it or prefix it; that is peeled off, a wrong answer is not fixed."""
    cleaned = _THINKING.sub("", text).strip()
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, re.DOTALL)
    if fenced:
        cleaned = fenced.group(1)
    else:
        start, stop = cleaned.find("{"), cleaned.rfind("}")
        if start < 0 or stop <= start:
            raise ModelError(f"the model did not answer with a JSON object: {cleaned[:200]}")
        cleaned = cleaned[start:stop + 1]
    try:
        parsed = json.loads(cleaned)
    except ValueError as exc:
        raise ModelError(f"the model's JSON could not be read: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ModelError("the model did not answer with a JSON object")
    return parsed
