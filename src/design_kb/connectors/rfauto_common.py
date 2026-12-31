"""Helpers shared by the rfauto connectors: what to keep, what to redact, fidelity.

These connectors only report what a run folder records. Three rules run through
all of them:

- Values are copied as written. Nothing is recomputed, rescaled or judged.
- Anything that identifies the machine stays out: user, host, absolute paths,
  network addresses. rfauto treats these as internal, and so does this library.
- Which solver produced a number matters as much as the number. A run on the
  analytic stand-in channel is labelled as such and can never be mistaken for a
  full-wave result.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

import yaml

# Keys of meta.json that are copied into the library. Everything else is dropped.
META_KEYS_KEPT = (
    "run_id", "git_sha", "package_version", "plugin_version", "schema_version",
    "aedt_version", "ads_version", "seed", "optuna_seed", "timestamp", "model", "adapter",
    "status", "study_name", "algorithm", "wall_s", "mesh_resolution_mm", "freq_range_ghz",
    "solver_versions", "os", "source", "metrics",
    "substrate_er", "substrate_h_mm", "substrate_structured", "param_bounds",
)
# Never stored, whatever they are nested in.
SENSITIVE_KEYS = frozenset(
    {"user", "hostname", "eval_dir", "cache_env", "pip_freeze_sha", "python_version",
     "numeric_env", "from_cache", "cache", "home", "username", "host"}
)

_WIN_PATH = re.compile(r"[A-Za-z]:[\\/][^\s\"'<>|*?]+")
_UNC_PATH = re.compile(r"\\\\[^\s\\]+\\[^\s\"'<>|]+")
_UNIX_PATH = re.compile(
    r"(?<![\w.])/(?:home|Users|mnt|opt|var|data|projects|workspace|tmp|root|srv|etc)"
    r"(?:/[\w.\-]+)+/?"
)
_IPV4 = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_SECRET_TOKEN = re.compile(
    r"(?:\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_]{6,}"
    r"|\bgithub_pat_[A-Za-z0-9_]{8,}"
    r"|\bsk-[A-Za-z0-9_\-]{6,}"
    r"|\bAKIA[0-9A-Z]{16}\b"
    r"|\b(?:token|api[_-]?key|secret|password)\s*[=:]\s*[^\s,;\"']+)",
    re.IGNORECASE,
)

# Solver channels that mean "a real electromagnetic or circuit solver ran".
_ENGINES = (
    "fake", "openems", "hfss", "ads", "comsol", "elmer", "ngspice", "xyce", "meep", "palace",
    "qucsatorrf", "ngsolve", "fdtdx", "mmt", "kicad", "vna", "icepak", "q3d", "aeds", "helm",
)
_ENGINE_PATTERNS = tuple(
    (engine, re.compile(rf"(?<![a-z0-9]){re.escape(engine)}(?![a-z0-9])"))
    for engine in _ENGINES
)


def redact(value: Any) -> Any:
    """Copy a JSON-like value, replacing paths and network addresses in strings."""
    if isinstance(value, dict):
        return {
            str(key): redact(item)
            for key, item in value.items()
            if str(key).lower() not in SENSITIVE_KEYS
        }
    if isinstance(value, (list, tuple)):
        return [redact(item) for item in value]
    if isinstance(value, str):
        text = _WIN_PATH.sub("<path>", value)
        text = _UNC_PATH.sub("<path>", text)
        text = _UNIX_PATH.sub("<path>", text)
        text = _IPV4.sub("<address>", text)
        return _SECRET_TOKEN.sub("<redacted>", text)
    return value


def pick_params(record: dict | None) -> tuple[dict | None, str | None]:
    """The parameter block of a record and which key it came from.

    One JSON can hold several blocks with opposite meanings: the values that
    were asked for before calibration, and the values that were actually run.
    Look for them in this order and stop at the first hit: ``params``,
    ``calib_params``, ``design_params``. Reading ``design_params`` first would
    silently attribute a design to geometry that was never built.
    """
    if not isinstance(record, dict):
        return None, None
    for key in ("params", "calib_params", "design_params"):
        block = record.get(key)
        if isinstance(block, dict):
            return block, key
    return None, None


def fidelity_tier(adapter: str | None) -> str:
    """Classify a solver channel string as recorded in ``meta.json``.

    Returns ``fake``, one engine name (``openems``, ``hfss`` ...), ``mixed`` when
    both the stand-in and a real engine appear, or ``unknown``.
    """
    text = (adapter or "").lower()
    engines = {engine for engine, pattern in _ENGINE_PATTERNS if pattern.search(text)}
    if not engines:
        return "unknown"
    real = engines - {"fake"}
    if not real:
        return "fake"
    if "fake" in engines or len(real) > 1:
        return "mixed"
    return next(iter(real))


def sha256_of(path: Path) -> str | None:
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as handle:
            while True:
                block = handle.read(1 << 20)
                if not block:
                    break
                digest.update(block)
    except OSError:
        return None
    return digest.hexdigest()


def check_integrity(run_dir: Path, manifest: dict | None, manifest_error: str | None) -> dict:
    """Compare the files a run folder has with the fingerprints its manifest recorded.

    This checks claims the tool wrote down; it issues no verdict of its own.
    ``status`` is one of:

    - ``verified``: every recorded fingerprint matches the file on disk
    - ``mismatch``: a recorded file differs, is missing, or its sidecar disagrees
    - ``corrupt``: the manifest cannot be read
    - ``not_recorded``: there is no manifest, so nothing was ever claimed
    """
    if manifest_error:
        return {"status": "corrupt", "issues": [{"kind": "manifest_unreadable",
                                                 "detail": manifest_error[:300]}]}
    if not isinstance(manifest, dict):
        return {"status": "not_recorded", "issues": []}
    issues: list[dict] = []

    def recorded_file(rel: str, expected: str | None) -> None:
        if not isinstance(rel, str) or not rel:
            return
        target = run_dir / rel
        if not target.is_file():
            issues.append({"kind": "file_missing", "path": rel})
            return
        actual = sha256_of(target)
        if actual is None:
            issues.append({"kind": "unreadable", "path": rel})
            return
        if expected and actual != expected:
            issues.append({"kind": "hash_differs", "path": rel})
        sidecar = target.parent / f"{target.name}.meta.json"
        if sidecar.is_file():
            side = _load_json(sidecar)[0]
            side_sha = side.get("sha256") if isinstance(side, dict) else None
            if side_sha and side_sha != actual:
                issues.append({"kind": "sidecar_differs", "path": rel})

    for section in ("touchstones", "curves_csv", "artifacts"):
        block = manifest.get(section)
        if isinstance(block, dict):
            for rel, entry in block.items():
                recorded_file(str(rel), entry.get("sha256") if isinstance(entry, dict) else None)
    snapshot = manifest.get("recipe_snapshot")
    if isinstance(snapshot, dict):
        rel = str(snapshot.get("path") or "recipe.snapshot.yaml")
        target = run_dir / rel
        if not target.is_file():
            issues.append({"kind": "snapshot_missing", "path": rel})
        else:
            actual = sha256_of(target)
            expected = snapshot.get("sha256")
            if actual is None:
                issues.append({"kind": "unreadable", "path": rel})
            elif expected and actual != expected:
                issues.append({"kind": "snapshot_differs", "path": rel})
    issues.sort(key=lambda issue: (issue["kind"], issue.get("path", "")))
    return {
        "status": "mismatch" if issues else "verified",
        "issues": issues,
        "recorded_at": manifest.get("generated_at"),
    }


def load_json(path: Path) -> tuple[dict | None, str | None]:
    return _load_json(path)


def _load_json(path: Path) -> tuple[Any, str | None]:
    import json

    try:
        from ..textutil import read_text_auto
        from .structured import json_depth_error

        text = read_text_auto(path)
        deep = json_depth_error(text)
        if deep:
            return None, deep
        return json.loads(text), None
    except (OSError, ValueError, RecursionError) as exc:
        return None, f"{type(exc).__name__}: {exc}"


_MAX_YAML_DEPTH = 100  # a real record nests a few dozen deep; more is hostile, not data


def yaml_depth_error(text: str) -> str | None:
    """Why a YAML text should not be parsed at all; None when it may be.

    Nesting is checked on the event stream before anything is built: a few
    hundred thousand nested brackets would otherwise cost the parser its
    memory and then come out as a RecursionError. Aliases are left alone here;
    the loaders that index what they read bound the cost of walking the
    result instead.
    """
    depth = 0
    try:
        for event in yaml.parse(text):
            if isinstance(event, (yaml.SequenceStartEvent, yaml.MappingStartEvent)):
                depth += 1
                if depth > _MAX_YAML_DEPTH:
                    return f"nested more than {_MAX_YAML_DEPTH} levels deep: not parsed"
            elif isinstance(event, (yaml.SequenceEndEvent, yaml.MappingEndEvent)):
                depth -= 1
    except yaml.YAMLError:
        return None  # a plain parse error: the loader reports it as usual
    return None


def load_yaml(path: Path) -> tuple[dict | None, str | None]:
    try:
        from ..textutil import read_text_auto

        text = read_text_auto(path)
    except (OSError, ValueError, RecursionError) as exc:
        return None, f"{type(exc).__name__}: {exc}"
    deep = yaml_depth_error(text)
    if deep:
        return None, deep
    try:
        return yaml.safe_load(text), None
    except (ValueError, RecursionError, yaml.YAMLError) as exc:
        return None, f"{type(exc).__name__}: {exc}"


def load_meta(path: Path) -> tuple[dict | None, str | None]:
    """meta.json reduced to the keys worth keeping, with sensitive values gone."""
    raw, error = _load_json(path)
    if error or not isinstance(raw, dict):
        return None, error or "meta.json is not an object"
    kept = {key: redact(raw[key]) for key in META_KEYS_KEPT if key in raw}
    # Which keys existed says a lot about the record's era; the names of the ones
    # that were dropped for being sensitive are not worth passing on.
    kept["meta_keys_present"] = sorted(
        str(key) for key in raw if str(key).lower() not in SENSITIVE_KEYS
    )
    return kept, None
