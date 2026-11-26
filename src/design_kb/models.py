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
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_MIME = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp", ".gif": "image/gif"}
_THINKING = re.compile(r"<think>.*?</think>\s*", re.DOTALL)
MAX_IMAGE_MB = 6


class ModelError(RuntimeError):
    """The endpoint did not answer with a completion. The message says what it did answer."""


@dataclass
class Provider:
    """An OpenAI-compatible chat endpoint."""

    base_url: str
    model: str
    api_key: str | None = None
    timeout_s: int = 120

    def complete(self, messages: list[dict[str, Any]], *, temperature: float = 0.0) -> str:
        """One completion. ``messages`` is the endpoint's own format (see :func:`text_part`, :func:`image_part`)."""
        body = json.dumps({"model": self.model, "messages": messages, "temperature": temperature}).encode("utf-8")
        request = urllib.request.Request(
            self.base_url.rstrip("/") + "/chat/completions", data=body, method="POST",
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
        return _THINKING.sub("", str(content)).strip()

    @property
    def described(self) -> str:
        """The endpoint and model, for the record: never the key."""
        return f"{self.model} at {self.base_url}"


def provider_from(config: Any, kind: str = "chat") -> Provider | None:
    """The endpoint the user configured, or None when there is none.

    ``kind`` is "chat" or "vision". A vision endpoint of its own is used when one
    is set; otherwise pictures go to the chat endpoint. The key is read from the
    environment variable the user named, at the moment of the call, and is never
    stored in the library.
    """
    settings = config.models
    if kind == "vision" and settings.vision_base_url:
        base, model = settings.vision_base_url, settings.vision_model or settings.chat_model
    else:
        base, model = settings.chat_base_url, settings.chat_model
    if not base or not model:
        return None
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
