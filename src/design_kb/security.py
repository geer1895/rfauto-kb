"""What must not leave this machine in anything the library writes out.

Two uses. A shareable export is scrubbed with :func:`scrub` and then checked
with :func:`scan`; the export refuses to be written while the check finds
anything. The same check can be pointed at any text, which is how the
repository's own tests keep machine details out of the open-source tree.

The patterns are for the things that identify a machine or a person: user
folders in paths, e-mail addresses, hosts and shares, network addresses, and
secrets written into configuration (keys, tokens). A user folder also gives
away the user's name, so a name seen in a user folder is learned from the
whole export and then removed wherever it stands on its own. A pattern only
catches what it recognises: this is a guard, not a guarantee, and the export
says which patterns ran.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

_USER_FOLDER = re.compile(r"(?i)\b[a-z]:\\+Users\\+([^\\/\s\"'<>:|]+)|(?<![\w.])/home/([^/\s\"'<>:|]+)")
_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    ("user_folder", _USER_FOLDER, "<user>"),
    ("email", re.compile(
        r"(?<![\w.+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}(?![A-Za-z0-9_])"),
     "<email>"),
    ("windows_share", re.compile(r"\\\\[A-Za-z0-9_.-]+\\[A-Za-z0-9_$.-]+"), "<share>"),
    ("ipv6", re.compile(r"(?<![\w:.])[0-9A-Fa-f]{1,4}(?::[0-9A-Fa-f]{0,4}){2,7}(?![\w:])"), "<address>"),
    ("ipv4", re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])"), "<address>"),
    ("mac", re.compile(r"(?<![\w:])(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}(?![\w:])"), "<address>"),
    ("secret", re.compile(
        r"(?i)\b(?:api[_-]?key|access[_-]?token|auth[_-]?token|secret|password|passwd|bearer)"
        r"\s*[:=]?\s*[\"']?([A-Za-z0-9_\-./+=]{8,})"), "<secret>"),
    ("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"), "<private key>"),
)
# Drive paths and intranet-style host names are covered by the connectors' redaction, which runs last.
_HARMLESS_SECRETS = ("environment", "variable", "<secret>", "your_", "example", "placeholder", "redacted", "none",
                     "token_env", "key_env")
_CLOCK = re.compile(r"^\d{1,2}:\d{2}:\d{2}$")


def learn_users(value: Any) -> frozenset[str]:
    """User names that appear in a user folder anywhere in ``value``."""
    found: set[str] = set()
    for _place, text in _strings(value):
        for match in _USER_FOLDER.finditer(text):
            found.add((match.group(1) or match.group(2)).casefold())
    return frozenset(found)


def scrub(text: str, users: frozenset[str] = frozenset()) -> str:
    """Replace what the patterns match with their placeholders, drive paths and intranet hosts included."""
    from .connectors.rfauto_common import redact

    out = text
    for name, pattern, placeholder in _PATTERNS:
        out = pattern.sub(lambda match, name=name, placeholder=placeholder: _kept(match, name) or placeholder, out)
    for user in users:
        out = re.sub(rf"(?<![\w.]){re.escape(user)}(?![\w.])", "<user>", out, flags=re.IGNORECASE)
    return redact(out)


def clean(value: Any) -> Any:
    """``scrub`` over a JSON-like structure, keys included; user names are learned from the whole of it first."""
    users = learn_users(value)
    return _map(value, lambda text: scrub(text, users))


def scan(value: Any, *, users: frozenset[str] | None = None, where: str = "") -> list[dict[str, str]]:
    """What the patterns still find in a JSON-like structure. Empty means nothing was recognised."""
    known = learn_users(value) if users is None else users
    found: list[dict[str, str]] = []
    for place, text in _strings(value, place=where):
        for name, pattern, _placeholder in _PATTERNS:
            for match in pattern.finditer(text):
                if not _kept(match, name):
                    found.append({"where": place, "pattern": name,
                                  "sample": text[max(0, match.start() - 12):match.start()] + f"<{name}>"})
        for user in known:
            if re.search(rf"(?<![\w.]){re.escape(user)}(?![\w.])", text, flags=re.IGNORECASE):
                found.append({"where": place, "pattern": "user_name", "sample": "<user_name>"})
    return found


def patterns_run() -> list[str]:
    """The names of everything that was looked for, for the record an export leaves."""
    return ["user_name", *(name for name, _pattern, _placeholder in _PATTERNS), "drive_path", "unix_path"]


def _kept(match: re.Match[str], name: str) -> str | None:
    """The matched text itself when it is not what the pattern was after: a clock time, a setting's name."""
    if name == "ipv6" and _CLOCK.match(match.group(0)):
        return match.group(0)
    if name == "secret" and any(harmless in match.group(1).casefold() for harmless in _HARMLESS_SECRETS):
        return match.group(0)
    return None


def _strings(value: Any, place: str = "") -> list[tuple[str, str]]:
    """(where, text) for every string in a JSON-like structure, keys included."""
    out: list[tuple[str, str]] = []

    def walk(item: Any, at: str) -> None:
        if isinstance(item, dict):
            for key, inner in item.items():
                walk(str(key), f"{at}.{key}" if at else str(key))
                walk(inner, f"{at}.{key}" if at else str(key))
        elif isinstance(item, (list, tuple)):
            for index, inner in enumerate(item):
                walk(inner, f"{at}[{index}]")
        elif isinstance(item, str):
            out.append((at or "text", item))

    walk(value, place)
    return out


def _map(value: Any, over_text: Callable[[str], str]) -> Any:
    if isinstance(value, dict):
        return {over_text(str(key)): _map(item, over_text) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_map(item, over_text) for item in value]
    if isinstance(value, str):
        return over_text(value)
    return value
