"""What must not leave this machine in anything the library writes out.

Two uses. A shareable export is scrubbed with :func:`clean_and_scan` (or
:func:`scrub` followed by :func:`scan`); the export refuses to be written while
the check finds anything. The same check can be pointed at any text, which is
how the repository's own tests keep machine details out of the open-source
tree.

Both :func:`scrub` and :func:`scan` run from the same :data:`DETECTORS` table,
and :func:`patterns_run` reports the exact detector names that execute. The
patterns are for things that identify a machine, a person, or a credential:
user folders and learned user names, e-mail addresses, network shares, IPv4 /
IPv6 / MAC addresses, private keys, credentialed URLs, JWTs, API tokens,
explicit secret assignments, and absolute drive or internal Unix paths. A
pattern only catches what it recognises: this is a guard, not a guarantee.
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

_USER_FOLDER = re.compile(
    r"(?i)(?:\b[a-z]:[\\/]+Users[\\/]+([^\\/\s\"'<>:|),;\]]+)"
    r"|(?<![\w.:/])/(?:home|Users)/([^/\s\"'<>:|),;\]]+))"
)

_IGNORED_USERS = frozenset({
    "pc", "rf", "max", "min", "test", "admin", "user", "root", "app", "dev",
    "lab", "data", "code", "work", "none", "demo", "docs", "home",
})

_CLOCK = re.compile(r"^\d{1,2}:\d{2}:\d{2}$")
_VERSION_PREFIX = re.compile(
    r"(?i)(?:(?<![a-z0-9_])v|(?<![a-z0-9_])(?:version|ver|release|rel|schema|rev|build)\.?\s*[:=\-]?\s*)$"
)

_HARMLESS_EXACT = frozenset({
    "none", "null", "true", "false", "redacted", "placeholder", "example",
    "changeme", "todo", "tbd", "unset", "empty", "dummy", "sample",
    "env_var", "environment", "variable", "token_env", "key_env",
    "api_key_env", "secret_env", "password_env", "<secret>", "<token>",
    "your_key", "your_token", "your_secret", "your_password",
    "your_api_key", "your-api-key", "your-token", "your-secret",
    "your-key", "your-password", "xxx", "xxxxxxxx",
})
_HARMLESS_ANGLE = re.compile(r"^<[a-z0-9_ -]+>$")
_HARMLESS_ALLCAPS_ENV = re.compile(r"^[A-Z][A-Z0-9_]*_(?:ENV|VAR)$")
_HARMLESS_MASK = re.compile(r"^(?:x{8,}|\*{8,})$")


def _always(_match: re.Match[str], _text: str) -> bool:
    return True


def _accept_ipv4(match: re.Match[str], text: str) -> bool:
    raw = match.group(0)
    try:
        ipaddress.IPv4Address(raw)
    except ValueError:
        return False
    prefix = text[max(0, match.start() - 16):match.start()]
    return _VERSION_PREFIX.search(prefix) is None


def _accept_ipv6(match: re.Match[str], _text: str) -> bool:
    raw = match.group(0)
    if raw == "::" or _CLOCK.match(raw):
        return False
    if "::" not in raw and raw.count(":") < 3:
        return False
    try:
        ipaddress.IPv6Address(raw)
    except ValueError:
        return False
    return True


def _accept_secret(match: re.Match[str], _text: str) -> bool:
    value = match.group(1)
    low = value.casefold()
    if low in _HARMLESS_EXACT:
        return False
    if _HARMLESS_ANGLE.match(low):
        return False
    if low.startswith(("your_", "your-")):
        return False
    if _HARMLESS_MASK.match(low):
        return False
    if _HARMLESS_ALLCAPS_ENV.match(value):
        return False
    return True


@dataclass(frozen=True)
class Detector:
    """Single rule shared by :func:`scrub`, :func:`scan`, and :func:`patterns_run`."""

    name: str
    pattern: re.Pattern[str]
    placeholder: str
    accept: Callable[[re.Match[str], str], bool] = _always


# Order matters for scrub(): user_folder runs before drive_path/unix_path;
# credential_url runs before email; secret runs before token so assignments
# like ``api_key = sk-...`` collapse to ``<secret>`` as one unit.
DETECTORS: tuple[Detector, ...] = (
    Detector("user_folder", _USER_FOLDER, "<user>"),
    Detector(
        "private_key",
        re.compile(r"-----BEGIN (?:[A-Z0-9 ]* )?PRIVATE KEY-----"),
        "<private key>",
    ),
    Detector(
        "credential_url",
        re.compile(r"(?i)\bhttps?://[^/\s:@]+:[^/\s@]+@"),
        "<secret>",
    ),
    Detector(
        "email",
        re.compile(
            r"(?<![\w.+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}(?![A-Za-z0-9_])"
        ),
        "<email>",
    ),
    Detector(
        "windows_share",
        re.compile(r"\\\\[A-Za-z0-9_.-]+\\[A-Za-z0-9_$.-]+"),
        "<share>",
    ),
    Detector(
        "secret",
        re.compile(
            r"(?i)\b(?:api[_-]?key|access[_-]?token|auth[_-]?token|secret|password|passwd|bearer)"
            r"\s*[:=]\s*[\"']?([A-Za-z0-9_\-./+=]{8,})"
        ),
        "<secret>",
        _accept_secret,
    ),
    Detector(
        "jwt",
        re.compile(r"\beyJ[A-Za-z0-9_-]+\.eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b"),
        "<secret>",
    ),
    Detector(
        "token",
        re.compile(
            r"\b(?:"
            r"(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}"
            r"|github_pat_[A-Za-z0-9_]{22,}"
            r"|sk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}"
            r"|AKIA[0-9A-Z]{16}"
            r"|hf_[A-Za-z0-9]{20,}"
            r"|xox[baprs]-[A-Za-z0-9-]{10,}"
            r"|glpat-[A-Za-z0-9_-]{20,}"
            r")\b"
        ),
        "<secret>",
    ),
    Detector(
        "ipv6",
        re.compile(r"(?<![\w:.])(?:[0-9A-Fa-f]{0,4}:){2,7}[0-9A-Fa-f]{0,4}(?![\w:])"),
        "<address>",
        _accept_ipv6,
    ),
    Detector(
        "ipv4",
        re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])"),
        "<address>",
        _accept_ipv4,
    ),
    Detector(
        "mac",
        re.compile(r"(?<![\w:])(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}(?![\w:])"),
        "<address>",
    ),
    Detector(
        "drive_path",
        re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/][^\s\"'<>|*?]+"),
        "<path>",
    ),
    Detector(
        "unix_path",
        re.compile(
            r"(?<![\w.:/])/(?:home|Users|mnt|opt|var|data|projects|workspace|tmp|root|srv|etc)"
            r"(?:/[\w.\-]+)+/?"
        ),
        "<path>",
    ),
)


def learn_users(value: Any) -> frozenset[str]:
    """User names that appear in a user folder anywhere in ``value``.

    Short names (< 3 characters) and common generic directory names are ignored
    so ordinary prose is not mangled when names are scrubbed standalone.
    """
    found: set[str] = set()
    for _place, text in _strings(value):
        for match in _USER_FOLDER.finditer(text):
            name = (match.group(1) or match.group(2)).casefold()
            if len(name) >= 3 and name not in _IGNORED_USERS:
                found.add(name)
    return frozenset(found)


def scrub(text: str, users: frozenset[str] = frozenset()) -> str:
    """Replace what :data:`DETECTORS` and ``users`` match with placeholders."""
    out = text
    for detector in DETECTORS:
        out = detector.pattern.sub(
            lambda match, det=detector: det.placeholder if det.accept(match, match.string) else match.group(0),
            out,
        )
    for user in users:
        out = re.sub(rf"(?<![\w.]){re.escape(user)}(?![\w.])", "<user>", out, flags=re.IGNORECASE)
    return out


def clean(value: Any) -> Any:
    """``scrub`` over a JSON-like structure, keys included; user names are learned from the whole of it first."""
    users = learn_users(value)
    return _map(value, lambda text: scrub(text, users))


def scan(value: Any, *, users: frozenset[str] | None = None, where: str = "") -> list[dict[str, str]]:
    """What :data:`DETECTORS` and ``users`` still find in a JSON-like structure.

    Empty means nothing was recognised.
    """
    known = learn_users(value) if users is None else users
    found: list[dict[str, str]] = []
    for place, text in _strings(value, place=where):
        for detector in DETECTORS:
            for match in detector.pattern.finditer(text):
                if detector.accept(match, text):
                    found.append({
                        "where": place,
                        "pattern": detector.name,
                        "sample": text[max(0, match.start() - 12):match.start()] + f"<{detector.name}>",
                    })
        for user in known:
            if re.search(rf"(?<![\w.]){re.escape(user)}(?![\w.])", text, flags=re.IGNORECASE):
                found.append({"where": place, "pattern": "user_name", "sample": "<user_name>"})
    return found


def clean_and_scan(value: Any, *, where: str = "") -> tuple[Any, list[dict[str, str]]]:
    """Learn users from ``value``, scrub it, and scan using those learned users."""
    users = learn_users(value)
    cleaned = _map(value, lambda text: scrub(text, users))
    findings = scan(cleaned, users=users, where=where)
    return cleaned, findings


def patterns_run() -> list[str]:
    """The names of everything that :func:`scan` and :func:`scrub` check."""
    return ["user_name", *(detector.name for detector in DETECTORS)]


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
