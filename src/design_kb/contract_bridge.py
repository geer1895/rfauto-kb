"""Optional bridge to ``rfauto-contract`` for S-parameter physics auditing.

Never imports ``rfauto`` and never makes ``rfauto-contract`` a hard dependency.
When ``rfauto-contract`` is absent, reports ``available=False`` and
``physics_verified=None`` rather than fabricating a verdict.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any


def _extract_summary(report_dict: Mapping[str, Any]) -> dict[str, Any]:
    forensics_clean = report_dict.get("forensics_clean")
    overall = str(report_dict.get("overall_status") or "").upper()
    verified: bool | None
    if isinstance(forensics_clean, bool):
        verified = forensics_clean
    elif overall == "PASS":
        verified = True
    elif overall == "FAIL":
        verified = False
    else:
        verified = None
    root_causes = report_dict.get("metadata", {}).get("root_causes", []) if isinstance(
        report_dict.get("metadata"), Mapping
    ) else []
    failed_checks: list[str] = []
    for item in report_dict.get("results", ()) or ():
        if isinstance(item, Mapping) and str(item.get("status", "")).upper() == "FAIL":
            cid = str(item.get("rule_id") or item.get("check_id") or item.get("name") or "unknown")
            failed_checks.append(cid)
    return {
        "available": True,
        "physics_verified": verified,
        "overall_status": overall or "UNKNOWN",
        "forensics_clean": forensics_clean if isinstance(forensics_clean, bool) else None,
        "failed_checks": failed_checks,
        "root_causes": list(root_causes) if isinstance(root_causes, list) else [],
    }


def _try_in_process_touchstone(
    path: Path,
    *,
    origin: str = "em_simulation",
    measured_mask: Any = None,
) -> dict[str, Any] | None:
    try:
        from rfauto_contract.io.touchstone import load_touchstone
        from rfauto_contract.services.diagnosis import diagnose_network
    except ImportError:
        return None
    net = load_touchstone(path)
    report = diagnose_network(net, origin=origin, name=path.name, measured_mask=measured_mask)
    data = report.model_dump(mode="json")
    summary = _extract_summary(data)
    summary["source"] = "in_process"
    return summary


def _try_cli_touchstone(
    path: Path,
    *,
    origin: str = "em_simulation",
    timeout_s: float = 30.0,
) -> dict[str, Any] | None:
    exe = shutil.which("rfauto-contract")
    if not exe:
        return None
    cmd = [exe, "diagnose", str(path), "--json"]
    if origin:
        cmd.extend(["--origin", origin])
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {
            "available": False,
            "physics_verified": None,
            "source": "cli_error",
            "reason": f"{type(exc).__name__}: {exc}",
        }
    if not proc.stdout.strip():
        return {
            "available": False,
            "physics_verified": None,
            "source": "cli_empty",
            "reason": (proc.stderr or "empty output").strip()[:300],
        }
    try:
        parsed = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return {
            "available": False,
            "physics_verified": None,
            "source": "cli_bad_json",
            "reason": str(exc),
        }
    summary = _extract_summary(parsed)
    summary["source"] = "cli"
    return summary


def audit_touchstone(
    path: str | Path,
    *,
    origin: str = "em_simulation",
    measured_mask: Any = None,
    allow_cli_fallback: bool = True,
    timeout_s: float = 30.0,
) -> dict[str, Any]:
    """Audit a Touchstone file through ``rfauto-contract`` if available."""
    target = Path(path)
    if not target.is_file():
        return {
            "available": False,
            "physics_verified": None,
            "source": "missing_file",
            "reason": f"file not found: {target.name}",
        }
    try:
        result = _try_in_process_touchstone(target, origin=origin, measured_mask=measured_mask)
        if result is not None:
            return result
    except Exception as exc:
        return {
            "available": True,
            "physics_verified": None,
            "source": "in_process_error",
            "reason": f"{type(exc).__name__}: {exc}"[:300],
        }
    if allow_cli_fallback:
        cli_res = _try_cli_touchstone(target, origin=origin, timeout_s=timeout_s)
        if cli_res is not None:
            return cli_res
    return {
        "available": False,
        "physics_verified": None,
        "source": "absent",
        "reason": "rfauto-contract not installed",
    }


def is_contract_verified(asset_or_fields: Mapping[str, Any]) -> bool | None:
    """Return True/False when a ``contract_audit`` verdict exists, else None."""
    fields = asset_or_fields.get("fields")
    source: Mapping[str, Any] = fields if isinstance(fields, Mapping) else asset_or_fields
    audit = source.get("contract_audit")
    if isinstance(audit, Mapping):
        verdict = audit.get("physics_verified")
        if isinstance(verdict, bool):
            return verdict
    raw = source.get("contract_verified")
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, int) and raw in (0, 1):
        return bool(raw)
    return None


def filter_verified_assets(
    items: Iterable[Mapping[str, Any]],
    *,
    include_unverified: bool = False,
    require_verified: bool = False,
) -> list[Mapping[str, Any]]:
    """Filter out ``physics_verified=False`` items by default.

    Legacy items without an audit verdict (``None``) stay included unless
    ``require_verified=True``.
    """
    out: list[Mapping[str, Any]] = []
    for item in items:
        verdict = is_contract_verified(item)
        if require_verified:
            if verdict is True:
                out.append(item)
        elif include_unverified or verdict is not False:
            out.append(item)
    return out
