"""Redacted, verifiable knowledge-pack export, inspection, and import (``.dkbpack``).

A ``.dkbpack`` archive is a deterministic zip bundle carrying anonymized,
NDA-safe engineering knowledge derived from a library:

- ``rules.json``: redacted ``kind='rule'`` assets (never from NDA-only roots).
- ``notes.json``: approved, non-superseded ``design_notes`` with redacted
  evidence quotes and anonymized provenance.
- ``priors.json``: derived parameter and metric envelopes (min/median/max/count)
  aggregated per template family from ``design_facets``.
- ``waveform_features.json``: anonymized scalar RF feature summaries (no raw
  curves or file paths).
- ``hypergraph.json``: aggregated ``hyperedges`` rows with raw asset IDs
  replaced by counts.
- ``manifest.json``: schema version, counts, flags, and SHA-256 checksums for
  every member file.

All strings are scrubbed via :mod:`design_kb.security` plus extra patterns
(full UNC shares, whitespace Bearer tokens, common API keys) and scanned with
:func:`_assert_no_leaks` before any archive is written. Original file bytes and
absolute filesystem paths never enter a pack.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import stat
import statistics
import zipfile
from collections.abc import Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .bitemporal import fidelity_rank, normalize_fidelity_tier
from .contracts import AssetDraft, FileRecord, Level
from .ids import sha256_bytes, sha256_file, short_id
from .memory import _enrich_confidence, _normalize_tpl, _note_columns, _scope_matches
from .security import _accept_ipv4, learn_users
from .security import scan as security_scan
from .security import scrub as security_scrub
from .store import Store, file_id_for, utcnow
from .textutil import meaningful, tokenize

SCHEMA = "dkb.pack.v1"
SCHEMA_V2 = "dkb.pack.v2"
SCHEMA_V3 = "dkb.pack.v3"
SCHEMA_V4 = "rfkb.pack.v4"
SUPPORTED_SCHEMAS: tuple[str, ...] = (SCHEMA, SCHEMA_V2, SCHEMA_V3)
SIGNATURE_MEMBER = "signature.json"
MERGE_POLICIES: tuple[str, ...] = (
    "skip_existing",
    "prefer_higher_fidelity",
    "keep_both",
    "keep_local",
    "prefer_incoming",
    "prefer_verified_higher_lcb",
    "merge_provenance",
)
MAX_UNCOMPRESSED_BYTES = 64 * 1024 * 1024  # 64 MiB safety limit
_PACK_ROOT_NAME = "pack-imports"
_PACK_ROOT_PATH = "virtual:pack-imports"

_DROP_FIELD_KEYS = frozenset({
    "abs_path",
    "absolute_path",
    "file_path",
    "filepath",
    "local_path",
    "path",
    "root",
    "root_path",
    "source_file",
    "source_path",
})

_EXTRA_SCRUB_RULES: tuple[tuple[str, re.Pattern[str], str], ...] = (
    # Full UNC paths including nested subdirectories (double-backslash host/share paths).
    (
        "windows_share_full",
        re.compile(r"\\\\[A-Za-z0-9_.-]+\\[A-Za-z0-9_$.-]+(?:\\[^\s\"'<>|*?;,)]+)*"),
        "<share>",
    ),
    # Authorization / standalone Bearer tokens separated by whitespace.
    (
        "bearer_token",
        re.compile(r"(?i)\bbearer\s+[A-Za-z0-9_\-./+=]{8,}"),
        "<secret>",
    ),
    # Common cloud / API key prefixes (including slightly shorter sk- keys).
    (
        "api_key_token",
        re.compile(
            r"\b(?:"
            r"sk-[A-Za-z0-9_-]{12,}"
            r"|AIza[0-9A-Za-z\-_]{20,}"
            r"|gh[pousr]_[A-Za-z0-9]{16,}"
            r"|xox[baprs]-[A-Za-z0-9-]{10,}"
            r"|AKIA[0-9A-Z]{16}"
            r"|hf_[A-Za-z0-9]{16,}"
            r"|glpat-[A-Za-z0-9_-]{16,}"
            r")\b"
        ),
        "<secret>",
    ),
)

_EXTRA_LEAK_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("windows_share_full", re.compile(r"\\\\[A-Za-z0-9_.-]+\\[A-Za-z0-9_$.-]+")),
    ("drive_path", re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/][^\s\"'<>|*?]+")),
    (
        "unix_home_path",
        re.compile(r"(?<![\w.:/])/(?:home|Users|root|tmp|var|opt|etc|mnt)(?:/[\w.\-]+)+"),
    ),
    ("bearer_token", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9_\-./+=]{8,}")),
    (
        "api_key_token",
        re.compile(
            r"\b(?:"
            r"sk-[A-Za-z0-9_-]{12,}"
            r"|AIza[0-9A-Za-z\-_]{20,}"
            r"|gh[pousr]_[A-Za-z0-9]{16,}"
            r"|xox[baprs]-[A-Za-z0-9-]{10,}"
            r"|AKIA[0-9A-Z]{16}"
            r"|hf_[A-Za-z0-9]{16,}"
            r"|glpat-[A-Za-z0-9_-]{16,}"
            r")\b"
        ),
    ),
    (
        "email",
        re.compile(
            r"(?<![\w.+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}(?![A-Za-z0-9_])"
        ),
    ),
)

_IPV4_RE = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")

_WAVEFORM_SCALAR_COLS: tuple[str, ...] = (
    "f_res_ghz",
    "s11_min_db",
    "fbw_10db_pct",
    "q_loaded",
    "amp_imbalance_db",
    "phase_diff_deg",
    "isolation_min_db",
    "n_ports",
)

_PRIOR_METRIC_COLS: tuple[str, ...] = (
    "f_min_ghz",
    "f_max_ghz",
    "bw_pct",
    "s11_max_db",
    "s11_min_db",
    "s21_min_db",
    "s21_max_db",
    "s21_ripple_db",
)


def redact_text(text: str, users: frozenset[str] = frozenset()) -> str:
    """Scrub paths, shares, emails, IPs, tokens, and learned usernames from ``text``."""
    out = str(text)
    for _name, pattern, placeholder in _EXTRA_SCRUB_RULES:
        out = pattern.sub(placeholder, out)
    out = security_scrub(out, users)
    return out


def _redact_value(value: Any, users: frozenset[str]) -> Any:
    """Recursively redact every string (keys and values) in a JSON-like structure."""
    if isinstance(value, dict):
        return {redact_text(str(k), users): _redact_value(v, users) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact_value(item, users) for item in value]
    if isinstance(value, str):
        return redact_text(value, users)
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    return value


def _iter_strings(value: Any, place: str = "") -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []

    def _walk(item: Any, at: str) -> None:
        if isinstance(item, dict):
            for k, v in item.items():
                key_at = f"{at}.{k}" if at else str(k)
                _walk(str(k), key_at)
                _walk(v, key_at)
        elif isinstance(item, (list, tuple)):
            for idx, v in enumerate(item):
                _walk(v, f"{at}[{idx}]")
        elif isinstance(item, str):
            out.append((at or "text", item))

    _walk(value, place)
    return out


def _assert_no_leaks(payload_json: str) -> None:
    """Raise :class:`ValueError` if any secret, absolute path, email, or IP remains."""
    try:
        target: Any = json.loads(payload_json)
    except (TypeError, ValueError):
        target = payload_json

    findings = list(security_scan(target))
    for where, text in _iter_strings(target):
        for name, pattern in _EXTRA_LEAK_RULES:
            if pattern.search(text):
                findings.append({"where": where, "pattern": name, "sample": f"<{name}>"})
        for match in _IPV4_RE.finditer(text):
            if _accept_ipv4(match, text):
                findings.append({"where": where, "pattern": "ipv4", "sample": "<ipv4>"})

    if findings:
        summary = ", ".join(f"{item['where']}({item['pattern']})" for item in findings[:5])
        raise ValueError(f"pack leak check failed ({len(findings)} finding(s)): {summary}")


def _is_finite_number(value: Any) -> bool:
    if isinstance(value, bool) or value is None:
        return False
    return isinstance(value, (int, float)) and math.isfinite(float(value))


def _has_table(store: Store, name: str) -> bool:
    return (
        store.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (name,),
        ).fetchone()
        is not None
    )


def _nda_blocked_assets(store: Store) -> set[str]:
    """Return ``asset_id``s ever linked to any ``nda != 0`` root (fail-closed).

    Missing or moved NDA files remain blocked so deleting/moving a source file
    never leaks previously indexed NDA assets into ``.dkbpack``.
    """
    rows = store.conn.execute(
        "SELECT DISTINCT fa.asset_id "
        "FROM file_assets fa "
        "JOIN files f ON f.file_id = fa.file_id "
        "JOIN roots r ON r.id = f.root_id "
        "WHERE r.nda != 0"
    ).fetchall()
    return {str(row[0]) for row in rows}


def _fake_asset_ids(store: Store) -> set[str]:
    if not _has_table(store, "design_facets"):
        return set()
    rows = store.conn.execute(
        "SELECT asset_id FROM design_facets "
        "WHERE LOWER(COALESCE(fidelity_tier, '')) = 'fake' "
        "OR LOWER(COALESCE(solver, '')) = 'fake' "
        "OR real_solver = 0"
    ).fetchall()
    return {str(row[0]) for row in rows}


def _strip_path_keys(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {
            str(k): _strip_path_keys(v)
            for k, v in obj.items()
            if str(k).lower() not in _DROP_FIELD_KEYS
        }
    if isinstance(obj, (list, tuple)):
        return [_strip_path_keys(item) for item in obj]
    return obj


def _rule_content_sha(
    *,
    title: str,
    text: str,
    locator: str,
    tags: Sequence[str],
    fields: dict[str, Any],
) -> str:
    clean_fields = {
        k: v for k, v in fields.items() if k not in ("origin", "pack_sha256", "pack_content_sha256")
    }
    canonical = json.dumps(
        {
            "title": str(title),
            "text": str(text),
            "locator": str(locator),
            "tags": sorted(str(t) for t in tags),
            "fields": clean_fields,
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return sha256_bytes(canonical.encode("utf-8"))


def _matches_templates(template_name: str, wanted: list[str], *, allow_empty: bool) -> bool:
    if not wanted:
        return True
    norm = _normalize_tpl(template_name)
    if not norm:
        return allow_empty
    return any(_scope_matches(norm, target) for target in wanted)


def _envelope(values: list[float]) -> dict[str, Any]:
    return {
        "min": round(min(values), 6),
        "median": round(statistics.median(values), 6),
        "max": round(max(values), 6),
        "count": len(values),
    }


def _collect_rules(
    store: Store,
    *,
    nda_blocked: set[str],
    wanted_templates: list[str],
) -> list[dict[str, Any]]:
    rows = store.conn.execute(
        "SELECT asset_id, title, text, locator, fields_json, tags_json "
        "FROM assets WHERE kind = 'rule' ORDER BY created_at, asset_id"
    ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        asset_id = str(row["asset_id"])
        if asset_id in nda_blocked:
            continue
        try:
            raw_fields = json.loads(row["fields_json"] or "{}")
        except (TypeError, ValueError):
            raw_fields = {}
        if not isinstance(raw_fields, dict):
            raw_fields = {}
        tpl = str(raw_fields.get("template_family") or raw_fields.get("template") or "")
        if not _matches_templates(tpl, wanted_templates, allow_empty=True):
            continue
        try:
            raw_tags = json.loads(row["tags_json"] or "[]")
        except (TypeError, ValueError):
            raw_tags = []
        tags = [str(t) for t in raw_tags] if isinstance(raw_tags, list) else []
        fields = _strip_path_keys(raw_fields)
        # Strip pack-import tracking metadata so re-exporting an imported rule stays lossless.
        if fields.get("origin") == "pack" and "pack_content_sha256" in fields:
            fields.pop("origin", None)
            fields.pop("pack_sha256", None)
            fields.pop("pack_content_sha256", None)
        out.append({
            "kind": "rule",
            "title": str(row["title"] or ""),
            "locator": str(row["locator"] or ""),
            "text": str(row["text"] or ""),
            "tags": tags,
            "fields": fields,
            "provenance": {"origin": "rule", "anonymized": True},
        })
    return out


def _collect_notes(
    store: Store,
    *,
    nda_blocked: set[str],
    wanted_templates: list[str],
    since_cursor: str | None = None,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for note in store.list_notes(status="approved", retired=False, limit=100_000):
        if note.get("superseded_by") or note.get("valid_until"):
            continue
        if since_cursor:
            ts = str(note.get("event_time") or note.get("valid_from") or note.get("created_at") or "")
            if ts and ts < since_cursor:
                continue
        evidence = note.get("evidence") or []
        if any(str(item.get("asset_id") or "") in nda_blocked for item in evidence):
            continue
        scope_tpl = str(note.get("scope_template") or "")
        if not _matches_templates(scope_tpl, wanted_templates, allow_empty=True):
            continue
        enriched = _enrich_confidence(note)
        state = str(enriched.get("confidence_state") or "")
        if state not in ("active", "validated", "contested"):
            continue
        anon_evidence = [{"quote": str(item.get("quote") or "")} for item in evidence]
        entry: dict[str, Any] = {
            "claim": str(note.get("claim") or ""),
            "scope_template": scope_tpl,
            "scope_band": str(note.get("scope_band") or ""),
            "confidence_state": state,
            "validated_count": int(enriched.get("validated_count") or 0),
            "refuted_count": int(enriched.get("refuted_count") or 0),
            "evidence": anon_evidence,
            "provenance": {"origin": "design_note", "anonymized": True},
        }
        if note.get("event_time"):
            entry["event_time"] = str(note["event_time"])
        tier = normalize_fidelity_tier(note.get("fidelity_tier"))
        if tier:
            entry["fidelity_tier"] = tier
        out.append(entry)
    return out


def _collect_priors(
    store: Store,
    *,
    nda_blocked: set[str],
    wanted_templates: list[str],
    allow_fake: bool,
) -> list[dict[str, Any]]:
    if not _has_table(store, "design_facets"):
        return []
    clauses = ["template != ''"]
    if not allow_fake:
        clauses.append(
            "LOWER(COALESCE(fidelity_tier, '')) != 'fake' "
            "AND LOWER(COALESCE(solver, '')) != 'fake' "
            "AND (real_solver IS NULL OR real_solver != 0)"
        )
    sql = (
        "SELECT asset_id, template, params_json, "
        + ", ".join(_PRIOR_METRIC_COLS)
        + " FROM design_facets WHERE "
        + " AND ".join(clauses)
        + " ORDER BY template, asset_id"
    )
    groups: dict[str, dict[str, Any]] = {}
    for row in store.conn.execute(sql):
        if str(row["asset_id"]) in nda_blocked:
            continue
        tpl_raw = str(row["template"] or "").strip()
        if not tpl_raw or not _matches_templates(tpl_raw, wanted_templates, allow_empty=False):
            continue
        key = _normalize_tpl(tpl_raw) or tpl_raw.lower()
        bucket = groups.setdefault(
            key,
            {"template": tpl_raw, "sample_count": 0, "params": {}, "metrics": {}},
        )
        bucket["sample_count"] += 1
        try:
            params = json.loads(row["params_json"] or "{}")
        except (TypeError, ValueError):
            params = {}
        if isinstance(params, dict):
            for pk, pv in params.items():
                if _is_finite_number(pv):
                    bucket["params"].setdefault(str(pk), []).append(float(pv))
        for col in _PRIOR_METRIC_COLS:
            val = row[col]
            if _is_finite_number(val):
                bucket["metrics"].setdefault(col, []).append(float(val))

    out: list[dict[str, Any]] = []
    for key in sorted(groups):
        bucket = groups[key]
        out.append({
            "template": bucket["template"],
            "sample_count": bucket["sample_count"],
            "params": {k: _envelope(v) for k, v in sorted(bucket["params"].items())},
            "metrics": {k: _envelope(v) for k, v in sorted(bucket["metrics"].items())},
            "derived": True,
            "not_a_solver_result": True,
            "allow_fake": bool(allow_fake),
        })
    return out


def _canonical_content_sha(item: dict[str, Any]) -> str:
    payload = {k: v for k, v in item.items() if k != "content_sha256"}
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return sha256_bytes(blob)


def _load_imported_projections(
    store: Store,
    table: str,
    *,
    wanted_templates: list[str],
    allow_fake: bool,
) -> list[dict[str, Any]]:
    if not _has_table(store, table):
        return []
    out: list[dict[str, Any]] = []
    rows = store.conn.execute(
        f"SELECT content_sha256, payload_json FROM {table} ORDER BY content_sha256"
    ).fetchall()
    for row in rows:
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        if not allow_fake and payload.get("allow_fake") is True:
            continue
        tpl = str(payload.get("template") or "")
        if not _matches_templates(tpl, wanted_templates, allow_empty=False):
            continue
        payload.setdefault("content_sha256", str(row["content_sha256"]))
        out.append(payload)
    return out


def _merge_by_sha(primary: list[dict[str, Any]], imported: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[str] = set()
    merged: list[dict[str, Any]] = []
    for item in (*primary, *imported):
        sha = str(item.get("content_sha256") or "") or _canonical_content_sha(item)
        if sha in seen:
            continue
        seen.add(sha)
        enriched = dict(item)
        enriched["content_sha256"] = sha
        merged.append(enriched)
    return merged


def _collect_waveform_features(
    store: Store,
    *,
    nda_blocked: set[str],
    fake_ids: set[str],
    wanted_templates: list[str],
    allow_fake: bool,
) -> list[dict[str, Any]]:
    if not _has_table(store, "waveform_features"):
        return []
    tpl_map: dict[str, str] = {}
    if _has_table(store, "design_facets"):
        for r in store.conn.execute("SELECT asset_id, template FROM design_facets"):
            tpl_map[str(r[0])] = str(r[1] or "")

    sql = "SELECT asset_id, " + ", ".join(_WAVEFORM_SCALAR_COLS) + " FROM waveform_features ORDER BY asset_id"
    out: list[dict[str, Any]] = []
    for row in store.conn.execute(sql):
        aid = str(row["asset_id"])
        if aid in nda_blocked:
            continue
        if not allow_fake and aid in fake_ids:
            continue
        tpl = tpl_map.get(aid, "")
        if wanted_templates and not _matches_templates(tpl, wanted_templates, allow_empty=False):
            continue
        entry: dict[str, Any] = {
            "template": tpl,
            "derived": True,
            "not_a_solver_result": True,
        }
        has_any = False
        for col in _WAVEFORM_SCALAR_COLS:
            val = row[col]
            if col == "n_ports":
                if isinstance(val, int) and not isinstance(val, bool):
                    entry[col] = int(val)
                    has_any = True
                else:
                    entry[col] = None
            elif _is_finite_number(val):
                entry[col] = float(val)
                has_any = True
            else:
                entry[col] = None
        if has_any:
            out.append(entry)
    return out


def _collect_hypergraph(
    store: Store,
    *,
    nda_blocked: set[str],
    wanted_templates: list[str],
    allow_fake: bool,
) -> list[dict[str, Any]]:
    if not _has_table(store, "hyperedges"):
        return []
    rows = store.query_hyperedges(exclude_fake=not allow_fake, limit=100_000)
    out: list[dict[str, Any]] = []
    for row in rows:
        tpl = str(row.get("template") or "")
        if not _matches_templates(tpl, wanted_templates, allow_empty=False):
            continue
        raw_asset_ids = [str(a) for a in (row.get("asset_ids") or [])]
        # Fail-closed: skip ANY hyperedge tainted by even one NDA-blocked asset
        # so NDA-aggregated metrics, rule_count, and note_count never leak.
        if any(aid in nda_blocked for aid in raw_asset_ids):
            continue
        kept_ids = raw_asset_ids
        metrics = row.get("metrics") if isinstance(row.get("metrics"), dict) else {}
        out.append({
            "template": tpl,
            "substrate": str(row.get("substrate") or ""),
            "band_bucket": str(row.get("band_bucket") or ""),
            "solver": str(row.get("solver") or ""),
            "fidelity_tier": str(row.get("fidelity_tier") or ""),
            "verdict": str(row.get("verdict") or ""),
            "failure_cluster": str(row.get("failure_cluster") or ""),
            "count": len(kept_ids),
            "rule_count": len(row.get("rules") or []),
            "note_count": len(row.get("notes") or []),
            "metrics": _strip_path_keys(metrics),
            "derived": True,
            "not_a_solver_result": True,
        })
    return out


def _resolve_sign_key(sign_key: str | None, sign_key_env: str | None) -> str | None:
    """Resolve an HMAC signing secret from explicit value or environment variable."""
    if sign_key is not None:
        key = str(sign_key)
        if not key:
            raise ValueError("sign_key must not be empty")
        return key
    if sign_key_env is not None:
        env_name = str(sign_key_env).strip()
        if not env_name:
            raise ValueError("sign_key_env must not be empty")
        val = os.environ.get(env_name)
        if not val:
            raise ValueError(f"signing key environment variable {env_name!r} is missing or empty")
        return val
    return None


def _hmac_sha256_hex(key: str, data: bytes) -> str:
    return hmac.new(key.encode("utf-8"), data, hashlib.sha256).hexdigest()


def export_pack(
    store: Store,
    out_path: str | Path,
    *,
    templates: Sequence[str] | None = None,
    include_rules: bool = True,
    include_notes: bool = True,
    include_priors: bool = True,
    include_wave_features: bool = True,
    include_hypergraph: bool = True,
    allow_fake: bool = False,
    sign_key: str | None = None,
    sign_key_env: str | None = None,
    publisher: str = "",
    nda_attestation: bool = True,
    schema: str | None = None,
    include_imported_projections: bool = False,
    cursor_since: str | None = None,
    since_cursor: str | None = None,
) -> dict[str, Any]:
    """Export an anonymized, leak-checked ``.dkbpack`` / ``.rfkb-pack`` zip archive atomically."""
    resolved_key = _resolve_sign_key(sign_key, sign_key_env)
    if schema is None:
        pack_schema = SCHEMA_V2 if resolved_key is not None else SCHEMA
    else:
        schema_clean = str(schema).strip()
        if schema_clean in ("v3", SCHEMA_V3):
            pack_schema = SCHEMA_V3
        elif schema_clean in SUPPORTED_SCHEMAS:
            pack_schema = schema_clean
        else:
            raise ValueError(
                f"unsupported export schema: {schema!r} (expected one of {SUPPORTED_SCHEMAS!r})"
            )
    dest = Path(out_path)
    nda_blocked = _nda_blocked_assets(store)
    fake_ids = set() if allow_fake else _fake_asset_ids(store)
    wanted_templates = [_normalize_tpl(t) for t in (templates or ()) if _normalize_tpl(t)]
    raw_since = since_cursor if since_cursor is not None else cursor_since
    since_filter = str(raw_since).strip() if raw_since else None

    sections: dict[str, Any] = {}
    counts: dict[str, int] = {
        "rules": 0,
        "notes": 0,
        "priors": 0,
        "waveform_features": 0,
        "hypergraph": 0,
    }

    if include_rules:
        items = _collect_rules(store, nda_blocked=nda_blocked, wanted_templates=wanted_templates)
        sections["rules.json"] = items
        counts["rules"] = len(items)
    if include_notes:
        items = _collect_notes(
            store,
            nda_blocked=nda_blocked,
            wanted_templates=wanted_templates,
            since_cursor=since_filter,
        )
        sections["notes.json"] = items
        counts["notes"] = len(items)
    if include_priors:
        items = _collect_priors(
            store, nda_blocked=nda_blocked, wanted_templates=wanted_templates, allow_fake=allow_fake
        )
        if include_imported_projections:
            imp_p = _load_imported_projections(
                store, "pack_priors", wanted_templates=wanted_templates, allow_fake=allow_fake
            )
            items = _merge_by_sha(items, imp_p)
        sections["priors.json"] = items
        counts["priors"] = len(items)
    if include_wave_features:
        items = _collect_waveform_features(
            store,
            nda_blocked=nda_blocked,
            fake_ids=fake_ids,
            wanted_templates=wanted_templates,
            allow_fake=allow_fake,
        )
        if include_imported_projections:
            imp_w = _load_imported_projections(
                store, "pack_waveform_features", wanted_templates=wanted_templates, allow_fake=allow_fake
            )
            items = _merge_by_sha(items, imp_w)
        sections["waveform_features.json"] = items
        counts["waveform_features"] = len(items)
    if include_hypergraph:
        items = _collect_hypergraph(
            store, nda_blocked=nda_blocked, wanted_templates=wanted_templates, allow_fake=allow_fake
        )
        if include_imported_projections:
            imp_h = _load_imported_projections(
                store, "pack_hypergraph", wanted_templates=wanted_templates, allow_fake=allow_fake
            )
            items = _merge_by_sha(items, imp_h)
        sections["hypergraph.json"] = items
        counts["hypergraph"] = len(items)

    # Learn usernames across all collected content before scrubbing every string.
    learned_users = learn_users(sections)
    scrubbed_publisher = redact_text(str(publisher or ""), learned_users)
    redacted_sections: dict[str, Any] = _redact_value(sections, learned_users)

    # Attach deterministic content hashes to redacted rules and v3 projection sections.
    if "rules.json" in redacted_sections:
        for rule in redacted_sections["rules.json"]:
            rule["content_sha256"] = _rule_content_sha(
                title=rule.get("title", ""),
                text=rule.get("text", ""),
                locator=rule.get("locator", ""),
                tags=rule.get("tags") or [],
                fields=rule.get("fields") or {},
            )
    if pack_schema == SCHEMA_V3 or include_imported_projections:
        for sec_name in ("priors.json", "waveform_features.json", "hypergraph.json"):
            if sec_name in redacted_sections:
                for entry in redacted_sections[sec_name]:
                    if isinstance(entry, dict):
                        entry["content_sha256"] = _canonical_content_sha(entry)

    encoded_members: dict[str, bytes] = {}
    files_meta: dict[str, dict[str, Any]] = {}
    for name, payload in redacted_sections.items():
        text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
        _assert_no_leaks(text)
        data = text.encode("utf-8")
        encoded_members[name] = data
        files_meta[name] = {
            "sha256": sha256_bytes(data),
            "bytes": len(data),
        }

    created_iso = datetime.now(UTC).isoformat(timespec="seconds")
    manifest: dict[str, Any] = {
        "schema": pack_schema,
        "created_at": created_iso,
        "allow_fake": bool(allow_fake),
        "templates": [redact_text(str(t), learned_users) for t in templates] if templates else None,
        "counts": counts,
        "redacted": True,
        "nda_attestation": bool(nda_attestation),
        "files": files_meta,
    }
    if pack_schema == SCHEMA_V3:
        watermark_src = json.dumps(
            {k: v["sha256"] for k, v in sorted(files_meta.items())},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        manifest["table_counts"] = dict(counts)
        manifest["cursor"] = {
            "since_utc": since_filter,
            "until_utc": created_iso,
            "watermark_sha256": sha256_bytes(watermark_src),
        }
        manifest["sync_meta"] = {
            "since_cursor": since_filter,
            "next_cursor": created_iso,
            "watermark_sha256": sha256_bytes(watermark_src),
            "schema_version": pack_schema,
        }
    if scrubbed_publisher:
        manifest["publisher"] = scrubbed_publisher
    manifest_text = json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True)
    _assert_no_leaks(manifest_text)
    manifest_bytes = manifest_text.encode("utf-8")

    signature_bytes: bytes | None = None
    if resolved_key is not None:
        signature_payload = {
            "algorithm": "hmac-sha256",
            "manifest_sha256": sha256_bytes(manifest_bytes),
            "signature_hex": _hmac_sha256_hex(resolved_key, manifest_bytes),
            "publisher": scrubbed_publisher,
            "signed_at": utcnow(),
            "nda_attestation": bool(nda_attestation),
        }
        sig_text = json.dumps(signature_payload, ensure_ascii=False, indent=2, sort_keys=True)
        _assert_no_leaks(sig_text)
        signature_bytes = sig_text.encode("utf-8")

    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest.with_name(dest.name + ".part")
    try:
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("manifest.json", manifest_bytes)
            for name in sorted(encoded_members):
                zf.writestr(name, encoded_members[name])
            if signature_bytes is not None:
                zf.writestr(SIGNATURE_MEMBER, signature_bytes)
        os.replace(tmp_path, dest)
    except BaseException:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise

    return {
        "path": str(dest),
        "sha256": sha256_file(dest),
        "bytes": dest.stat().st_size,
        "schema": pack_schema,
        "signed": signature_bytes is not None,
        "publisher": scrubbed_publisher,
        "nda_attestation": bool(nda_attestation),
        "counts": counts,
        "files": files_meta,
        "next_cursor": created_iso,
        "since_cursor": since_filter,
    }


def _is_unsafe_member_name(name: str) -> str | None:
    if not name:
        return "empty member name"
    if "\x00" in name:
        return f"member contains NUL byte: {name!r}"
    if "\\" in name:
        return f"member contains backslash: {name!r}"
    if name.startswith("/") or _DRIVE_PREFIX_RE.match(name):
        return f"member uses absolute path: {name!r}"
    parts = name.split("/")
    if any(part == ".." for part in parts):
        return f"member traverses parent directory: {name!r}"
    return None


def _is_symlink(info: zipfile.ZipInfo) -> bool:
    mode = info.external_attr >> 16
    return stat.S_ISLNK(mode)


def _read_member_bounded(zf: zipfile.ZipFile, info: zipfile.ZipInfo, remaining: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    with zf.open(info, "r") as handle:
        while True:
            chunk = handle.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > remaining:
                raise ValueError(f"pack exceeds max uncompressed size ({MAX_UNCOMPRESSED_BYTES} bytes)")
            chunks.append(chunk)
    return b"".join(chunks)


def inspect_pack(pack_path: str | Path) -> dict[str, Any]:
    """Validate structure, safety, schema, and member SHA-256 checksums of a ``.dkbpack``."""
    path = Path(pack_path)
    errors: list[str] = []
    manifest: dict[str, Any] | None = None
    schema: str | None = None
    counts: dict[str, int] = {}
    sig_data: dict[str, Any] | None = None

    try:
        zf = zipfile.ZipFile(path, "r")
    except (OSError, zipfile.BadZipFile) as exc:
        return {
            "valid": False,
            "schema": None,
            "manifest": None,
            "errors": [f"cannot open pack archive: {exc}"],
            "counts": {},
            "signed": False,
            "publisher": "",
            "nda_attestation": None,
        }

    with zf:
        infos = zf.infolist()
        by_name: dict[str, zipfile.ZipInfo] = {}
        declared_total = 0
        for info in infos:
            unsafe = _is_unsafe_member_name(info.filename)
            if unsafe:
                errors.append(unsafe)
                continue
            if _is_symlink(info):
                errors.append(f"member is a symlink: {info.filename!r}")
                continue
            if info.filename in by_name:
                errors.append(f"duplicate member: {info.filename!r}")
                continue
            declared_total += max(0, int(info.file_size))
            by_name[info.filename] = info

        if declared_total > MAX_UNCOMPRESSED_BYTES:
            errors.append(
                f"pack uncompressed size ({declared_total} bytes) exceeds limit ({MAX_UNCOMPRESSED_BYTES})"
            )

        if errors:
            return {
                "valid": False,
                "schema": None,
                "manifest": None,
                "errors": errors,
                "counts": {},
                "signed": False,
                "publisher": "",
                "nda_attestation": None,
            }

        if "manifest.json" not in by_name:
            return {
                "valid": False,
                "schema": None,
                "manifest": None,
                "errors": ["missing manifest.json"],
                "counts": {},
                "signed": False,
                "publisher": "",
                "nda_attestation": None,
            }

        remaining = MAX_UNCOMPRESSED_BYTES
        try:
            manifest_bytes = _read_member_bounded(zf, by_name["manifest.json"], remaining)
            remaining -= len(manifest_bytes)
            parsed = json.loads(manifest_bytes.decode("utf-8"))
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            return {
                "valid": False,
                "schema": None,
                "manifest": None,
                "errors": [f"invalid manifest.json: {exc}"],
                "counts": {},
                "signed": False,
                "publisher": "",
                "nda_attestation": None,
            }

        if not isinstance(parsed, dict):
            return {
                "valid": False,
                "schema": None,
                "manifest": None,
                "errors": ["manifest.json must be a JSON object"],
                "counts": {},
                "signed": False,
                "publisher": "",
                "nda_attestation": None,
            }

        manifest = parsed
        schema = str(manifest.get("schema") or "") or None
        if schema not in SUPPORTED_SCHEMAS:
            errors.append(
                f"unsupported pack schema: {schema!r} (expected one of {SUPPORTED_SCHEMAS!r})"
            )

        raw_counts = manifest.get("counts")
        if isinstance(raw_counts, dict):
            counts = {str(k): int(v) for k, v in raw_counts.items() if isinstance(v, int)}

        files_spec = manifest.get("files")
        if not isinstance(files_spec, dict):
            errors.append("manifest.files must be a mapping")
        else:
            for member_name, meta in files_spec.items():
                unsafe = _is_unsafe_member_name(str(member_name))
                if unsafe:
                    errors.append(f"manifest lists unsafe member: {unsafe}")
                    continue
                if member_name not in by_name:
                    errors.append(f"missing member listed in manifest: {member_name!r}")
                    continue
                if not isinstance(meta, dict):
                    errors.append(f"invalid manifest entry for {member_name!r}")
                    continue
                expected_sha = str(meta.get("sha256") or "")
                expected_bytes = meta.get("bytes")
                try:
                    data = _read_member_bounded(zf, by_name[member_name], remaining)
                    remaining -= len(data)
                except (OSError, ValueError, zipfile.BadZipFile) as exc:
                    errors.append(f"cannot read member {member_name!r}: {exc}")
                    continue
                actual_sha = sha256_bytes(data)
                if actual_sha != expected_sha:
                    errors.append(
                        f"sha256 mismatch for {member_name!r}: expected {expected_sha}, got {actual_sha}"
                    )
                if isinstance(expected_bytes, int) and len(data) != expected_bytes:
                    errors.append(
                        f"byte-size mismatch for {member_name!r}: expected {expected_bytes}, got {len(data)}"
                    )
                try:
                    json.loads(data.decode("utf-8"))
                except (ValueError, UnicodeDecodeError) as exc:
                    errors.append(f"member {member_name!r} is not valid UTF-8 JSON: {exc}")

            expected_all = {"manifest.json", *(str(k) for k in files_spec)}
            if SIGNATURE_MEMBER in by_name:
                expected_all.add(SIGNATURE_MEMBER)
            for extra in sorted(set(by_name) - expected_all):
                errors.append(f"unexpected member not listed in manifest: {extra!r}")

        if SIGNATURE_MEMBER in by_name:
            try:
                raw_sig = _read_member_bounded(zf, by_name[SIGNATURE_MEMBER], remaining)
                remaining -= len(raw_sig)
                parsed_sig = json.loads(raw_sig.decode("utf-8"))
                if not isinstance(parsed_sig, dict):
                    errors.append("signature.json must be a JSON object")
                else:
                    sig_data = parsed_sig
            except (OSError, ValueError, UnicodeDecodeError, zipfile.BadZipFile) as exc:
                errors.append(f"invalid signature.json: {exc}")

    publisher = str(
        (sig_data.get("publisher") if sig_data else None)
        or (manifest.get("publisher") if manifest else None)
        or ""
    )
    from .config import _coerce_bool

    nda_attestation: bool | None = None
    if sig_data is not None and "nda_attestation" in sig_data:
        nda_attestation = _coerce_bool("signature.nda_attestation", sig_data["nda_attestation"])
    elif manifest is not None and "nda_attestation" in manifest:
        nda_attestation = _coerce_bool("manifest.nda_attestation", manifest["nda_attestation"])

    return {
        "valid": not errors,
        "schema": schema,
        "manifest": manifest,
        "errors": errors,
        "counts": counts,
        "signed": sig_data is not None,
        "publisher": publisher,
        "nda_attestation": nda_attestation,
    }


def verify_pack_signature(
    pack_path: str | Path,
    *,
    sign_key: str | None = None,
    sign_key_env: str | None = None,
) -> dict[str, Any]:
    """Verify archive integrity, member SHA-256 checksums, and HMAC-SHA256 signature."""
    info = inspect_pack(pack_path)
    base: dict[str, Any] = {
        "signed": bool(info.get("signed")),
        "schema": info.get("schema"),
        "publisher": str(info.get("publisher") or ""),
        "nda_attestation": info.get("nda_attestation"),
    }
    if not info["valid"]:
        return {**base, "valid": False, "reason": "; ".join(info["errors"])}
    if not info.get("signed"):
        return {**base, "valid": False, "reason": "pack is unsigned (no signature.json)"}

    resolved_key = _resolve_sign_key(sign_key, sign_key_env)
    if resolved_key is None:
        return {**base, "valid": False, "reason": "signing key required to verify signature"}

    path = Path(pack_path)
    with zipfile.ZipFile(path, "r") as zf:
        manifest_bytes = _read_member_bounded(zf, zf.getinfo("manifest.json"), MAX_UNCOMPRESSED_BYTES)
        sig_bytes = _read_member_bounded(
            zf, zf.getinfo(SIGNATURE_MEMBER), MAX_UNCOMPRESSED_BYTES - len(manifest_bytes)
        )
    sig = json.loads(sig_bytes.decode("utf-8"))
    if str(sig.get("algorithm") or "") != "hmac-sha256":
        return {**base, "valid": False, "reason": f"unsupported signature algorithm: {sig.get('algorithm')!r}"}

    actual_manifest_sha = sha256_bytes(manifest_bytes)
    expected_manifest_sha = str(sig.get("manifest_sha256") or "")
    if not hmac.compare_digest(actual_manifest_sha, expected_manifest_sha):
        return {**base, "valid": False, "reason": "manifest_sha256 mismatch"}

    expected_sig = _hmac_sha256_hex(resolved_key, manifest_bytes)
    recorded_sig = str(sig.get("signature_hex") or "")
    if not hmac.compare_digest(expected_sig, recorded_sig):
        return {**base, "valid": False, "reason": "HMAC-SHA256 signature mismatch"}

    return {**base, "valid": True, "reason": "ok"}


@contextmanager
def _atomic(store: Store):
    conn = store.conn
    joined = conn.in_transaction
    if joined:
        conn.execute("SAVEPOINT dkb_pack_import")
    try:
        yield
        if joined:
            conn.execute("RELEASE SAVEPOINT dkb_pack_import")
        else:
            conn.commit()
    except BaseException:
        if joined:
            conn.execute("ROLLBACK TO SAVEPOINT dkb_pack_import")
            conn.execute("RELEASE SAVEPOINT dkb_pack_import")
        else:
            conn.rollback()
        raise


def _existing_rule_hashes(store: Store) -> set[str]:
    hashes: set[str] = set()
    rows = store.conn.execute(
        "SELECT title, text, locator, tags_json, fields_json FROM assets WHERE kind = 'rule'"
    ).fetchall()
    for row in rows:
        try:
            fields = json.loads(row["fields_json"] or "{}")
        except (TypeError, ValueError):
            fields = {}
        if not isinstance(fields, dict):
            fields = {}
        recorded = fields.get("pack_content_sha256")
        if isinstance(recorded, str) and recorded:
            hashes.add(recorded)
        try:
            tags = json.loads(row["tags_json"] or "[]")
        except (TypeError, ValueError):
            tags = []
        if not isinstance(tags, list):
            tags = []
        hashes.add(
            _rule_content_sha(
                title=str(row["title"] or ""),
                text=str(row["text"] or ""),
                locator=str(row["locator"] or ""),
                tags=[str(t) for t in tags],
                fields=fields,
            )
        )
    return hashes


def _existing_note_keys(store: Store) -> set[tuple[str, str, str]]:
    keys: set[tuple[str, str, str]] = set()
    rows = store.conn.execute(
        "SELECT claim, scope_template, scope_band FROM design_notes "
        "WHERE invalid_at IS NULL AND status != 'superseded'"
    ).fetchall()
    for row in rows:
        keys.add((
            str(row["claim"] or "").strip().casefold(),
            _normalize_tpl(str(row["scope_template"] or "")),
            str(row["scope_band"] or "").strip().casefold(),
        ))
    return keys


def _ensure_pack_file(store: Store, pack_sha: str) -> str:
    root_id = short_id("root", _PACK_ROOT_NAME)
    store.upsert_root(
        root_id,
        _PACK_ROOT_NAME,
        _PACK_ROOT_PATH,
        False,
        {"virtual": True, "origin": "pack"},
    )
    rel_path = f"packs/{pack_sha[:16]}.dkbpack"
    fid = file_id_for(root_id, rel_path)
    existing = store.get_file_by_id(fid)
    if existing is None:
        store.upsert_file(
            FileRecord(
                path=None,
                rel_path=rel_path,
                name=f"{pack_sha[:16]}.dkbpack",
                ext="dkbpack",
                size=0,
                mtime_ns=0,
                content_sha256=pack_sha,
                root_id=root_id,
                root_path=Path(_PACK_ROOT_PATH),
            )
        )
        store.finish_file(
            fid,
            status="ok",
            connector_id="pack",
            connector_version=SCHEMA,
            level=int(Level.PARSED),
            n_assets=0,
        )
    return fid


def _existing_active_notes(store: Store) -> list[dict[str, Any]]:
    cols = _note_columns(store)
    select_cols = ["note_id", "claim", "scope_template", "scope_band", "model"]
    if "fidelity_tier" in cols:
        select_cols.append("fidelity_tier")
    rows = store.conn.execute(
        f"SELECT {', '.join(select_cols)} FROM design_notes "
        "WHERE invalid_at IS NULL AND status != 'superseded'"
    ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        claim = str(row["claim"] or "").strip()
        toks = tokenize(claim)
        tier = normalize_fidelity_tier(row["fidelity_tier"] if "fidelity_tier" in cols else "")
        out.append({
            "note_id": str(row["note_id"]),
            "claim": claim,
            "claim_key": claim.casefold(),
            "model": str(row["model"] or ""),
            "norm_tpl": _normalize_tpl(str(row["scope_template"] or "")),
            "norm_band": str(row["scope_band"] or "").strip().casefold(),
            "tokens": set(meaningful(toks) or toks),
            "fidelity_tier": tier,
            "rank": fidelity_rank(tier),
        })
    return out


def _find_matching_active_note(
    existing: list[dict[str, Any]],
    *,
    claim: str,
    norm_tpl: str,
    norm_band: str,
) -> dict[str, Any] | None:
    claim_key = claim.casefold()
    in_toks_raw = tokenize(claim)
    in_toks = set(meaningful(in_toks_raw) or in_toks_raw)

    best: dict[str, Any] | None = None
    best_score = 0.0
    for cand in existing:
        if cand["norm_tpl"] != norm_tpl or cand["norm_band"] != norm_band:
            continue
        if cand["claim_key"] == claim_key:
            return cand
        shared = len(in_toks & cand["tokens"])
        if shared == 0:
            continue
        union = len(in_toks | cand["tokens"])
        min_len = min(len(in_toks), len(cand["tokens"]))
        jaccard = shared / union if union else 0.0
        overlap = shared / min_len if min_len else 0.0
        if (shared >= 2 or min_len == 1) and (jaccard >= 0.5 or overlap >= 0.6):
            score = max(jaccard, overlap)
            if score > best_score:
                best_score = score
                best = cand
    return best


def _item_lcb(item: dict[str, Any]) -> float:
    """Compute a 95% Wilson LCB score from pack note verification fields when present."""
    from .causal_graph import wilson_lcb

    nv = item.get("n_validated")
    if not (isinstance(nv, int) and not isinstance(nv, bool)):
        nv = item.get("validated_count")
    nr = item.get("n_refuted")
    if not (isinstance(nr, int) and not isinstance(nr, bool)):
        nr = item.get("refuted_count")
    if isinstance(nv, int) and not isinstance(nv, bool):
        ref = int(nr) if isinstance(nr, int) and not isinstance(nr, bool) else 0
        if nv + ref > 0:
            return wilson_lcb(nv, nv + ref)
    ev = item.get("evidence")
    if isinstance(ev, list) and ev:
        return wilson_lcb(len(ev), len(ev))
    return 0.0


def import_pack(
    store: Store,
    pack_path: str | Path,
    *,
    dry_run: bool = False,
    merge_policy: str = "skip_existing",
    peer_id: str | None = None,
) -> dict[str, Any]:
    """Validate and idempotently import rules, notes, and projections from a ``.dkbpack`` archive.

    Never writes any file to disk; imported rules are attached to a virtual
    ``pack-imports`` root inside SQLite.

    Supported ``merge_policy`` values:
    - ``"skip_existing"`` / ``"keep_local"``: keep local entries untouched on conflict.
    - ``"prefer_higher_fidelity"``: supersede matching active note when incoming ``fidelity_tier`` ranks higher.
    - ``"prefer_incoming"``: incoming note supersedes matching active local note.
    - ``"prefer_verified_higher_lcb"``: keep whichever entry has higher 95% Wilson LCB (tie-break: fidelity rank).
    - ``"merge_provenance"``: merge evidence pairs and provenance tags from both entries.
    - ``"keep_both"``: keep existing notes active and import incoming notes with distinct provenance tags.
    """
    if merge_policy not in MERGE_POLICIES:
        raise ValueError(
            f"unsupported merge_policy: {merge_policy!r} (expected one of {MERGE_POLICIES!r})"
        )
    info = inspect_pack(pack_path)
    if not info["valid"]:
        raise ValueError(f"invalid pack: {'; '.join(info['errors'])}")

    path = Path(pack_path)
    pack_sha = sha256_file(path)
    short_sha = pack_sha[:12]
    manifest = info["manifest"] or {}
    files_spec = manifest.get("files") or {}

    rules_payload: list[dict[str, Any]] = []
    notes_payload: list[dict[str, Any]] = []
    priors_payload: list[dict[str, Any]] = []
    wf_payload: list[dict[str, Any]] = []
    hg_payload: list[dict[str, Any]] = []
    with zipfile.ZipFile(path, "r") as zf:
        if "rules.json" in files_spec:
            raw_rules = json.loads(zf.read("rules.json").decode("utf-8"))
            if not isinstance(raw_rules, list):
                raise ValueError("rules.json must be a JSON array")
            rules_payload = raw_rules
        if "notes.json" in files_spec:
            raw_notes = json.loads(zf.read("notes.json").decode("utf-8"))
            if not isinstance(raw_notes, list):
                raise ValueError("notes.json must be a JSON array")
            notes_payload = raw_notes
        if "priors.json" in files_spec:
            raw_priors = json.loads(zf.read("priors.json").decode("utf-8"))
            if not isinstance(raw_priors, list):
                raise ValueError("priors.json must be a JSON array")
            priors_payload = raw_priors
        if "waveform_features.json" in files_spec:
            raw_wf = json.loads(zf.read("waveform_features.json").decode("utf-8"))
            if not isinstance(raw_wf, list):
                raise ValueError("waveform_features.json must be a JSON array")
            wf_payload = raw_wf
        if "hypergraph.json" in files_spec:
            raw_hg = json.loads(zf.read("hypergraph.json").decode("utf-8"))
            if not isinstance(raw_hg, list):
                raise ValueError("hypergraph.json must be a JSON array")
            hg_payload = raw_hg

    seen_rule_shas = _existing_rule_hashes(store)
    seen_note_keys = _existing_note_keys(store)
    need_active = merge_policy in (
        "prefer_higher_fidelity",
        "keep_local",
        "prefer_incoming",
        "prefer_verified_higher_lcb",
        "merge_provenance",
    )
    active_notes = _existing_active_notes(store) if need_active else []
    conflicts: list[dict[str, Any]] = []

    rules_to_add: list[tuple[str, dict[str, Any]]] = []
    rules_skipped = 0
    for item in rules_payload:
        if not isinstance(item, dict):
            rules_skipped += 1
            continue
        title = str(item.get("title") or "").strip()
        text = str(item.get("text") or "")
        locator = str(item.get("locator") or "")
        tags = [str(t) for t in (item.get("tags") or [])] if isinstance(item.get("tags"), list) else []
        fields = item.get("fields") if isinstance(item.get("fields"), dict) else {}
        content_sha = str(item.get("content_sha256") or "") or _rule_content_sha(
            title=title, text=text, locator=locator, tags=tags, fields=fields
        )
        asset_id = short_id("pack_rule", content_sha)
        exists_by_id = (
            store.conn.execute("SELECT 1 FROM assets WHERE asset_id = ?", (asset_id,)).fetchone()
            is not None
        )
        if content_sha in seen_rule_shas or exists_by_id:
            rules_skipped += 1
            continue
        seen_rule_shas.add(content_sha)
        rules_to_add.append((
            content_sha,
            {
                "asset_id": asset_id,
                "title": title,
                "text": text,
                "locator": locator,
                "tags": tags,
                "fields": fields,
            },
        ))

    notes_to_add: list[dict[str, Any]] = []
    notes_skipped = 0
    notes_superseded = 0
    for idx_note, item in enumerate(notes_payload):
        if not isinstance(item, dict):
            notes_skipped += 1
            continue
        claim = str(item.get("claim") or "").strip()
        if not claim:
            notes_skipped += 1
            continue
        scope_tpl = str(item.get("scope_template") or "")
        scope_band = str(item.get("scope_band") or "")
        norm_tpl = _normalize_tpl(scope_tpl)
        norm_band = scope_band.strip().casefold()
        key = (claim.casefold(), norm_tpl, norm_band)
        in_tier = normalize_fidelity_tier(item.get("fidelity_tier"))
        in_rank = fidelity_rank(in_tier)
        in_event_time = str(item.get("event_time") or "") or None
        supersedes_id: str | None = None
        note_model = f"pack:{short_sha}"
        note_reason = f"imported from pack {short_sha}"

        raw_ev = item.get("evidence") if isinstance(item.get("evidence"), list) else []
        evidence_pairs = [
            (f"pack:{short_sha}:{idx}", str(ev.get("quote") or ""))
            for idx, ev in enumerate(raw_ev)
            if isinstance(ev, dict)
        ]
        if not evidence_pairs:
            evidence_pairs = [(f"pack:{short_sha}:0", "")]

        if merge_policy in ("skip_existing", "keep_local"):
            if key in seen_note_keys:
                notes_skipped += 1
                if merge_policy == "keep_local":
                    conflicts.append({
                        "kind": "note",
                        "claim": claim,
                        "scope_template": scope_tpl,
                        "policy": merge_policy,
                        "resolution": "kept_local",
                    })
                continue
            seen_note_keys.add(key)
        elif merge_policy == "prefer_higher_fidelity":
            match = _find_matching_active_note(
                active_notes, claim=claim, norm_tpl=norm_tpl, norm_band=norm_band
            )
            if match is not None:
                if in_rank > match["rank"] and in_rank > 0:
                    supersedes_id = match["note_id"]
                    notes_superseded += 1
                    active_notes = [n for n in active_notes if n["note_id"] != supersedes_id]
                    note_reason = (
                        f"imported from pack {short_sha} "
                        f"(supersedes {supersedes_id}: {in_tier} > {match['fidelity_tier'] or 'unknown'})"
                    )
                    conflicts.append({
                        "kind": "note",
                        "claim": claim,
                        "scope_template": scope_tpl,
                        "policy": merge_policy,
                        "resolution": "took_higher_fidelity",
                    })
                else:
                    notes_skipped += 1
                    conflicts.append({
                        "kind": "note",
                        "claim": claim,
                        "scope_template": scope_tpl,
                        "policy": merge_policy,
                        "resolution": "kept_local",
                    })
                    continue
            elif key in seen_note_keys:
                notes_skipped += 1
                continue
            seen_note_keys.add(key)
        elif merge_policy == "prefer_incoming":
            match = _find_matching_active_note(
                active_notes, claim=claim, norm_tpl=norm_tpl, norm_band=norm_band
            )
            if match is not None:
                # Skip exact idempotent replay from the same pack short_sha.
                if str(match.get("model") or "") == f"pack:{short_sha}":
                    notes_skipped += 1
                    continue
                supersedes_id = match["note_id"]
                notes_superseded += 1
                active_notes = [n for n in active_notes if n["note_id"] != supersedes_id]
                note_reason = f"imported from pack {short_sha} (prefer_incoming supersedes {supersedes_id})"
                conflicts.append({
                    "kind": "note",
                    "claim": claim,
                    "scope_template": scope_tpl,
                    "policy": merge_policy,
                    "resolution": "took_incoming",
                })
            elif key in seen_note_keys:
                notes_skipped += 1
                continue
            seen_note_keys.add(key)
        elif merge_policy == "prefer_verified_higher_lcb":
            match = _find_matching_active_note(
                active_notes, claim=claim, norm_tpl=norm_tpl, norm_band=norm_band
            )
            if match is not None:
                in_lcb = _item_lcb(item)
                from .causal_graph import wilson_lcb

                note_row = store.conn.execute(
                    "SELECT validated_count, refuted_count FROM design_notes WHERE note_id = ?",
                    (match["note_id"],),
                ).fetchone()
                local_val = int(note_row[0] or 0) if note_row is not None else 0
                local_ref = int(note_row[1] or 0) if note_row is not None else 0
                local_tot = local_val + local_ref
                if local_tot > 0:
                    local_lcb = wilson_lcb(local_val, local_tot)
                else:
                    local_ev_cnt = int(
                        store.conn.execute(
                            "SELECT COUNT(*) FROM design_note_evidence WHERE note_id = ?", (match["note_id"],)
                        ).fetchone()[0]
                    )
                    local_lcb = wilson_lcb(local_ev_cnt, local_ev_cnt) if local_ev_cnt > 0 else 0.0
                if in_lcb > local_lcb or (in_lcb == local_lcb and in_rank > match["rank"]):
                    supersedes_id = match["note_id"]
                    notes_superseded += 1
                    active_notes = [n for n in active_notes if n["note_id"] != supersedes_id]
                    note_reason = (
                        f"imported from pack {short_sha} "
                        f"(higher_lcb {in_lcb:.4f} >= {local_lcb:.4f}, supersedes {supersedes_id})"
                    )
                    conflicts.append({
                        "kind": "note",
                        "claim": claim,
                        "scope_template": scope_tpl,
                        "policy": merge_policy,
                        "resolution": "took_higher_lcb",
                        "incoming_lcb": in_lcb,
                        "local_lcb": local_lcb,
                    })
                else:
                    notes_skipped += 1
                    conflicts.append({
                        "kind": "note",
                        "claim": claim,
                        "scope_template": scope_tpl,
                        "policy": merge_policy,
                        "resolution": "kept_higher_lcb",
                        "incoming_lcb": in_lcb,
                        "local_lcb": local_lcb,
                    })
                    continue
            elif key in seen_note_keys:
                notes_skipped += 1
                continue
            seen_note_keys.add(key)
        elif merge_policy == "merge_provenance":
            match = _find_matching_active_note(
                active_notes, claim=claim, norm_tpl=norm_tpl, norm_band=norm_band
            )
            if match is not None:
                if str(match.get("model") or "") == f"pack:{short_sha}":
                    notes_skipped += 1
                    continue
                local_ev_rows = store.conn.execute(
                    "SELECT asset_id, quote FROM design_note_evidence WHERE note_id = ? ORDER BY ordinal",
                    (match["note_id"],),
                ).fetchall()
                merged_pairs: list[tuple[str, str]] = [
                    (str(r[0]), str(r[1])) for r in local_ev_rows
                ]
                seen_pairs = set(merged_pairs)
                for pair in evidence_pairs:
                    if pair not in seen_pairs:
                        merged_pairs.append(pair)
                        seen_pairs.add(pair)
                if len(merged_pairs) == len(local_ev_rows) and in_rank <= match["rank"]:
                    notes_skipped += 1
                    continue
                evidence_pairs = merged_pairs
                supersedes_id = match["note_id"]
                notes_superseded += 1
                active_notes = [n for n in active_notes if n["note_id"] != supersedes_id]
                note_reason = f"imported from pack {short_sha} (merge_provenance with {supersedes_id})"
                conflicts.append({
                    "kind": "note",
                    "claim": claim,
                    "scope_template": scope_tpl,
                    "policy": merge_policy,
                    "resolution": "merged_provenance",
                    "evidence_count": len(merged_pairs),
                })
            elif key in seen_note_keys:
                notes_skipped += 1
                continue
            seen_note_keys.add(key)
        else:  # keep_both
            if key in seen_note_keys:
                note_model = f"pack:{short_sha}#keep-{idx_note}"
                note_reason = f"imported from pack {short_sha} (keep_both #{idx_note})"
            seen_note_keys.add(key)

        notes_to_add.append({
            "claim": claim,
            "scope_template": scope_tpl,
            "scope_band": scope_band,
            "evidence_pairs": evidence_pairs,
            "event_time": in_event_time,
            "fidelity_tier": in_tier,
            "model": note_model,
            "reason": note_reason,
            "supersedes_id": supersedes_id,
        })

    def _prepare_projection_items(
        items: list[dict[str, Any]],
        table_name: str,
    ) -> tuple[list[tuple[str, dict[str, Any]]], int]:
        existing_shas: set[str] = set()
        if _has_table(store, table_name):
            for r in store.conn.execute(f"SELECT content_sha256 FROM {table_name}"):
                existing_shas.add(str(r[0]))
        to_add: list[tuple[str, dict[str, Any]]] = []
        skipped = 0
        for item in items:
            if not isinstance(item, dict):
                skipped += 1
                continue
            sha = str(item.get("content_sha256") or "") or _canonical_content_sha(item)
            if sha in existing_shas:
                skipped += 1
                continue
            existing_shas.add(sha)
            enriched = dict(item)
            enriched["content_sha256"] = sha
            to_add.append((sha, enriched))
        return to_add, skipped

    priors_to_add, priors_skipped = _prepare_projection_items(priors_payload, "pack_priors")
    wf_to_add, wf_skipped = _prepare_projection_items(wf_payload, "pack_waveform_features")
    hg_to_add, hg_skipped = _prepare_projection_items(hg_payload, "pack_hypergraph")

    has_writes = bool(rules_to_add or notes_to_add or priors_to_add or wf_to_add or hg_to_add)
    if not dry_run and has_writes:
        note_cols = _note_columns(store)
        now_iso = utcnow()
        with _atomic(store):
            if rules_to_add:
                fid = _ensure_pack_file(store, pack_sha)
                for content_sha, entry in rules_to_add:
                    enriched_fields = dict(entry["fields"])
                    enriched_fields["origin"] = "pack"
                    enriched_fields["pack_sha256"] = pack_sha
                    enriched_fields["pack_content_sha256"] = content_sha
                    draft = AssetDraft(
                        kind="rule",
                        title=entry["title"],
                        locator=entry["locator"] or content_sha[:12],
                        text=entry["text"],
                        fields=enriched_fields,
                        tags=entry["tags"],
                        level=Level.PARSED,
                        method="pack_import",
                        evidence={
                            "origin": "pack",
                            "pack_sha256": pack_sha,
                            "imported_at": now_iso,
                        },
                        asset_id=entry["asset_id"],
                    )
                    store.add_asset(
                        fid,
                        draft,
                        connector_id="pack",
                        connector_version=SCHEMA,
                        content_sha256=content_sha,
                    )
            for note in notes_to_add:
                new_note_id = store.add_note(
                    note["claim"],
                    note["evidence_pairs"],
                    scope_template=note["scope_template"],
                    scope_band=note["scope_band"],
                    origin="pack",
                    model=note["model"],
                    status="approved",
                    reason=note["reason"],
                )
                updates: list[str] = []
                params: list[Any] = []
                if "event_time" in note_cols:
                    if note["event_time"]:
                        updates.append("event_time = ?")
                        params.append(note["event_time"])
                    else:
                        fallback_col = "valid_from" if "valid_from" in note_cols else "created_at"
                        updates.append(f"event_time = COALESCE({fallback_col}, created_at)")
                if "fidelity_tier" in note_cols and note["fidelity_tier"]:
                    updates.append("fidelity_tier = ?")
                    params.append(note["fidelity_tier"])
                if updates:
                    params.append(new_note_id)
                    store.conn.execute(
                        f"UPDATE design_notes SET {', '.join(updates)} WHERE note_id = ?",
                        params,
                    )
                old_id = note.get("supersedes_id")
                if old_id:
                    now = utcnow()
                    store.supersede_note(old_id, new_note_id, note["reason"])
                    if "valid_until" in note_cols:
                        store.conn.execute(
                            "UPDATE design_notes SET valid_until = ? WHERE note_id = ?",
                            (now, old_id),
                        )
                    store.clear_edges([f"note:{old_id}"])
            for sha, item in priors_to_add:
                sc = item.get("sample_count")
                store.conn.execute(
                    "INSERT OR IGNORE INTO pack_priors "
                    "(content_sha256, pack_sha256, template, sample_count, payload_json, imported_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        sha,
                        pack_sha,
                        str(item.get("template") or ""),
                        int(sc) if isinstance(sc, int) and not isinstance(sc, bool) else 0,
                        json.dumps(item, ensure_ascii=False, sort_keys=True),
                        now_iso,
                    ),
                )
            for sha, item in wf_to_add:
                n_ports_raw = item.get("n_ports")
                store.conn.execute(
                    "INSERT OR IGNORE INTO pack_waveform_features "
                    "(content_sha256, pack_sha256, template, f_res_ghz, s11_min_db, "
                    "fbw_10db_pct, q_loaded, n_ports, payload_json, imported_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        sha,
                        pack_sha,
                        str(item.get("template") or ""),
                        float(item["f_res_ghz"]) if _is_finite_number(item.get("f_res_ghz")) else None,
                        float(item["s11_min_db"]) if _is_finite_number(item.get("s11_min_db")) else None,
                        float(item["fbw_10db_pct"]) if _is_finite_number(item.get("fbw_10db_pct")) else None,
                        float(item["q_loaded"]) if _is_finite_number(item.get("q_loaded")) else None,
                        int(n_ports_raw) if isinstance(n_ports_raw, int) and not isinstance(n_ports_raw, bool) else None,
                        json.dumps(item, ensure_ascii=False, sort_keys=True),
                        now_iso,
                    ),
                )
            for sha, item in hg_to_add:
                cnt_raw = item.get("count")
                store.conn.execute(
                    "INSERT OR IGNORE INTO pack_hypergraph "
                    "(content_sha256, pack_sha256, template, substrate, band_bucket, "
                    "solver, verdict, failure_cluster, count, payload_json, imported_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        sha,
                        pack_sha,
                        str(item.get("template") or ""),
                        str(item.get("substrate") or ""),
                        str(item.get("band_bucket") or ""),
                        str(item.get("solver") or ""),
                        str(item.get("verdict") or ""),
                        str(item.get("failure_cluster") or ""),
                        int(cnt_raw) if isinstance(cnt_raw, int) and not isinstance(cnt_raw, bool) else 0,
                        json.dumps(item, ensure_ascii=False, sort_keys=True),
                        now_iso,
                    ),
                )

    sync_meta = manifest.get("sync_meta") if isinstance(manifest.get("sync_meta"), dict) else {}
    cursor_block = manifest.get("cursor") if isinstance(manifest.get("cursor"), dict) else {}
    next_cursor = str(
        sync_meta.get("next_cursor")
        or cursor_block.get("until_utc")
        or manifest.get("created_at")
        or utcnow()
    )
    cursor_updated = False
    if not dry_run and peer_id and _has_table(store, "pack_sync_cursors"):
        stats_payload = {
            "pack_sha256": pack_sha,
            "rules_imported": len(rules_to_add),
            "notes_imported": len(notes_to_add),
            "notes_superseded": notes_superseded,
            "priors_imported": len(priors_to_add),
            "conflict_count": len(conflicts),
        }
        store.conn.execute(
            """
            INSERT INTO pack_sync_cursors (
                peer_id, last_exported_cursor, last_imported_cursor, last_sync_at, policy, stats_json
            ) VALUES (?, '', ?, ?, ?, ?)
            ON CONFLICT(peer_id) DO UPDATE SET
                last_imported_cursor = excluded.last_imported_cursor,
                last_sync_at = excluded.last_sync_at,
                policy = excluded.policy,
                stats_json = excluded.stats_json
            """,
            (
                str(peer_id).strip(),
                next_cursor,
                utcnow(),
                merge_policy,
                json.dumps(stats_payload, ensure_ascii=False, sort_keys=True),
            ),
        )
        store.commit()
        cursor_updated = True

    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "pack_sha256": pack_sha,
        "rules_imported": len(rules_to_add),
        "rules_skipped": rules_skipped,
        "notes_imported": len(notes_to_add),
        "notes_skipped": notes_skipped,
        "notes_superseded": notes_superseded,
        "priors_imported": len(priors_to_add),
        "priors_skipped": priors_skipped,
        "waveform_features_imported": len(wf_to_add),
        "waveform_features_skipped": wf_skipped,
        "hypergraph_imported": len(hg_to_add),
        "hypergraph_skipped": hg_skipped,
        "merge_policy": merge_policy,
        "conflicts": conflicts,
        "conflict_count": len(conflicts),
        "next_cursor": next_cursor,
        "cursor_updated": cursor_updated,
    }
