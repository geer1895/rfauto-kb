"""Optional bridge to ``rfauto-contract`` for S-parameter physics auditing.

Never imports ``rfauto`` and never makes ``rfauto-contract`` a hard dependency.
When ``rfauto-contract`` is absent, reports ``available=False`` and
``physics_verified=None`` rather than fabricating a verdict.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any


def _resolve_contract_exe(contract_exe: str | Path | None = None) -> str | None:
    """Resolve ``rfauto-contract`` executable from explicit arg, env var, or PATH."""
    if contract_exe is not None and str(contract_exe).strip():
        cand = Path(contract_exe).expanduser()
        if cand.is_file():
            return str(cand)
        return shutil.which(str(contract_exe))
    env_exe = os.environ.get("RFAUTO_CONTRACT_EXE", "").strip()
    if env_exe:
        cand = Path(env_exe).expanduser()
        if cand.is_file():
            return str(cand)
        return shutil.which(env_exe)
    return shutil.which("rfauto-contract")


_CORE_FORENSICS_RULE_IDS = frozenset({
    "checks.forensics.passivity",
    "checks.forensics.reciprocity",
    "passivity",
    "reciprocity",
})


def resolve_contract_credibility(report_dict: Mapping[str, Any]) -> dict[str, Any]:
    """Resolve seven-state credibility fields from a ``contract_report`` dict.

    Never falls back to ``forensics_clean=True`` when ``credibility_states`` is
    present (even if malformed/non-dict), ``overall_status`` is ``OUT_OF_SCOPE``,
    a core forensics check abstained, or result details report incomplete/partial
    evidence.
    """
    overall_status = report_dict.get("overall_status")
    overall_up = str(overall_status or "").upper()
    meta = report_dict.get("metadata")
    cred_present = (
        isinstance(meta, Mapping)
        and "credibility_states" in meta
        and meta.get("credibility_states") is not None
    )
    cred = meta.get("credibility_states") if cred_present else None
    has_cred_dict = isinstance(cred, dict)

    spec_satisfied: bool | None = None
    evidence_complete: bool | None = None
    signoff_eligible: bool | None = None
    blocking_reasons: list[str] = []
    if has_cred_dict:
        raw_ss = cred.get("spec_satisfied")
        raw_ec = cred.get("evidence_complete")
        raw_se = cred.get("signoff_eligible")
        spec_satisfied = raw_ss if isinstance(raw_ss, bool) else None
        evidence_complete = raw_ec if isinstance(raw_ec, bool) else None
        signoff_eligible = raw_se if isinstance(raw_se, bool) else None
        raw_br = cred.get("blocking_reasons")
        if isinstance(raw_br, list):
            blocking_reasons = [str(x) for x in raw_br]

    core_forensics_oos = False
    incomplete_details = False
    raw_results = report_dict.get("results")
    if isinstance(raw_results, (list, tuple)):
        for r in raw_results:
            if not isinstance(r, Mapping):
                continue
            rid = str(r.get("rule_id") or r.get("check_id") or "")
            if (
                rid in _CORE_FORENSICS_RULE_IDS
                and str(r.get("status") or "").upper() == "OUT_OF_SCOPE"
            ):
                core_forensics_oos = True
            details = r.get("details")
            if isinstance(details, Mapping) and (
                details.get("partial_necessary_condition_only") is True
                or details.get("full_passivity_proven") is False
                or bool(details.get("measured_mask_ignored"))
            ):
                incomplete_details = True

    cred_pv = cred.get("physics_verified") if has_cred_dict else None
    top_pv = report_dict.get("physics_verified")
    fc = report_dict.get("forensics_clean")
    overall_is_oos = overall_up == "OUT_OF_SCOPE"
    fallback_allowed = (
        not cred_present
        and not overall_is_oos
        and not core_forensics_oos
        and not incomplete_details
    )
    if isinstance(cred_pv, bool):
        physics_verified: bool | None = cred_pv
    elif isinstance(top_pv, bool):
        physics_verified = top_pv
    elif fallback_allowed and isinstance(fc, bool):
        physics_verified = fc
    else:
        physics_verified = None

    return {
        "physics_verified": physics_verified,
        "spec_satisfied": spec_satisfied,
        "evidence_complete": evidence_complete,
        "signoff_eligible": signoff_eligible,
        "overall_status": overall_status,
        "blocking_reasons": blocking_reasons,
        "cred_present": cred_present,
        "fallback_allowed": fallback_allowed,
    }


def _extract_summary(report_dict: Mapping[str, Any]) -> dict[str, Any]:
    forensics_clean = report_dict.get("forensics_clean")
    cred_info = resolve_contract_credibility(report_dict)
    overall = str(cred_info["overall_status"] or "").upper()
    verified: bool | None = cred_info["physics_verified"]
    if verified is None and cred_info["fallback_allowed"]:
        if overall == "PASS":
            verified = True
        elif overall == "FAIL":
            verified = False
    meta = report_dict.get("metadata") if isinstance(report_dict.get("metadata"), Mapping) else {}
    root_causes = meta.get("root_causes", [])
    detected_active_raw = meta.get("detected_active")
    detected_active = detected_active_raw if isinstance(detected_active_raw, bool) else None
    f_min_raw = meta.get("f_min_ghz")
    f_max_raw = meta.get("f_max_ghz")
    freq_span_ghz: list[float] | None = None
    if (
        isinstance(f_min_raw, (int, float))
        and not isinstance(f_min_raw, bool)
        and isinstance(f_max_raw, (int, float))
        and not isinstance(f_max_raw, bool)
    ):
        freq_span_ghz = [round(float(f_min_raw), 6), round(float(f_max_raw), 6)]

    passivity_ok: bool | None = None
    reciprocity_ok: bool | None = None
    failed_checks: list[str] = []
    for item in report_dict.get("results", ()) or ():
        if not isinstance(item, Mapping):
            continue
        status_up = str(item.get("status", "")).upper()
        cid = str(item.get("rule_id") or item.get("check_id") or item.get("name") or "unknown")
        cid_low = cid.lower()
        if "passivity" in cid_low:
            if status_up == "PASS":
                passivity_ok = True
            elif status_up == "FAIL":
                passivity_ok = False
        elif "reciprocity" in cid_low:
            if status_up == "PASS":
                reciprocity_ok = True
            elif status_up == "FAIL":
                reciprocity_ok = False
        if status_up == "FAIL":
            failed_checks.append(cid)
    return {
        "available": True,
        "physics_verified": verified,
        "spec_satisfied": cred_info["spec_satisfied"],
        "evidence_complete": cred_info["evidence_complete"],
        "signoff_eligible": cred_info["signoff_eligible"],
        "overall_status": overall or "UNKNOWN",
        "blocking_reasons": list(cred_info["blocking_reasons"]),
        "forensics_clean": forensics_clean if isinstance(forensics_clean, bool) else None,
        "passivity_ok": passivity_ok,
        "reciprocity_ok": reciprocity_ok,
        "detected_active": detected_active,
        "freq_span_ghz": freq_span_ghz,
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
    contract_exe: str | Path | None = None,
    timeout_s: float = 30.0,
) -> dict[str, Any] | None:
    exe = _resolve_contract_exe(contract_exe)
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
    contract_exe: str | Path | None = None,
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
        cli_res = _try_cli_touchstone(target, origin=origin, contract_exe=contract_exe, timeout_s=timeout_s)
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


def _run_contract_cli_json(
    cmd: list[str],
    *,
    contract_exe: str | Path | None = None,
    timeout_s: float = 30.0,
) -> dict[str, Any] | None:
    exe = _resolve_contract_exe(contract_exe)
    if not exe:
        return None
    full_cmd = [exe, *cmd]
    try:
        proc = subprocess.run(
            full_cmd,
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
            "source": "cli_error",
            "reason": f"{type(exc).__name__}: {exc}"[:300],
        }
    if not proc.stdout.strip():
        return {
            "available": False,
            "source": "cli_empty",
            "exit_code": proc.returncode,
            "reason": (proc.stderr or "empty output").strip()[:300],
        }
    try:
        parsed = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return {
            "available": False,
            "source": "cli_bad_json",
            "exit_code": proc.returncode,
            "reason": str(exc),
        }
    if not isinstance(parsed, Mapping):
        return {
            "available": False,
            "source": "cli_bad_shape",
            "exit_code": proc.returncode,
            "reason": "expected JSON object",
        }
    return {
        "available": True,
        "source": "cli",
        "exit_code": proc.returncode,
        "payload": dict(parsed),
    }


def _extract_contract_margins(report_dict: Mapping[str, Any]) -> dict[str, Any]:
    margins: dict[str, float | None] = {}
    failed_checks: list[str] = []
    for item in report_dict.get("results", ()) or ():
        if not isinstance(item, Mapping):
            continue
        rid = str(item.get("rule_id") or item.get("check_id") or item.get("name") or "unknown")
        m_val = item.get("margin")
        margins[rid] = float(m_val) if isinstance(m_val, (int, float)) and not isinstance(m_val, bool) else None
        if str(item.get("status") or "").upper() == "FAIL":
            failed_checks.append(rid)
    meta = report_dict.get("metadata") if isinstance(report_dict.get("metadata"), Mapping) else {}
    return {
        "overall_status": str(report_dict.get("overall_status") or "UNKNOWN").upper(),
        "margins": margins,
        "failed_checks": failed_checks,
        "root_causes": list(meta.get("root_causes") or []) if isinstance(meta.get("root_causes"), list) else [],
        "forensics_clean": report_dict.get("forensics_clean") if isinstance(report_dict.get("forensics_clean"), bool) else None,
    }


def check_contract_file(
    contract_yaml_path: str | Path,
    *,
    allow_cli_fallback: bool = True,
    contract_exe: str | Path | None = None,
    timeout_s: float = 30.0,
) -> dict[str, Any]:
    """Run full read-only ``rfauto-contract check`` and extract rule margins if available."""
    target = Path(contract_yaml_path)
    if not target.is_file():
        return {
            "available": False,
            "overall_status": None,
            "margins": {},
            "source": "missing_file",
            "reason": f"file not found: {target.name}",
        }
    try:
        from rfauto_contract.engine.runner import ContractRunner

        runner = ContractRunner()
        report = runner.run_file(target)
        data = report.model_dump(mode="json") if hasattr(report, "model_dump") else dict(report)
        summary = _extract_contract_margins(data)
        return {
            "available": True,
            "source": "in_process",
            "exit_code": int(getattr(report, "exit_code", 0)),
            **summary,
        }
    except ImportError:
        pass
    except Exception as exc:
        return {
            "available": True,
            "overall_status": None,
            "margins": {},
            "source": "in_process_error",
            "reason": f"{type(exc).__name__}: {exc}"[:300],
        }
    if allow_cli_fallback:
        cli_res = _run_contract_cli_json(
            ["check", str(target), "--format", "json"],
            contract_exe=contract_exe,
            timeout_s=timeout_s,
        )
        if cli_res is not None:
            if not cli_res.get("available"):
                return {**cli_res, "overall_status": None, "margins": {}}
            summary = _extract_contract_margins(cli_res["payload"])
            return {
                "available": True,
                "source": "cli",
                "exit_code": cli_res.get("exit_code"),
                **summary,
            }
    return {
        "available": False,
        "overall_status": None,
        "margins": {},
        "source": "absent",
        "reason": "rfauto-contract not installed",
    }


def query_feasibility_map(
    f_ghz: float,
    bw_frac: float,
    *,
    allow_cli_fallback: bool = True,
    contract_exe: str | Path | None = None,
    timeout_s: float = 30.0,
) -> dict[str, Any]:
    """Query ``rfauto-contract feasibility`` bounds map if available (read-only)."""
    import tempfile

    try:
        from rfauto_contract.services.feasibility import compute_feasibility_map

        data = compute_feasibility_map(f_ghz=float(f_ghz), bw_frac=float(bw_frac))
        payload = data.model_dump(mode="json") if hasattr(data, "model_dump") else dict(data)
        return {
            "available": True,
            "source": "in_process",
            "f_ghz": float(f_ghz),
            "bw_frac": float(bw_frac),
            "payload": payload,
            "derived": True,
            "not_a_solver_result": True,
        }
    except ImportError:
        pass
    except Exception as exc:
        return {
            "available": True,
            "source": "in_process_error",
            "bounds": {},
            "reason": f"{type(exc).__name__}: {exc}"[:300],
        }
    if allow_cli_fallback:
        with tempfile.TemporaryDirectory() as td:
            out_json = Path(td) / "feas.json"
            exe = _resolve_contract_exe(contract_exe)
            if exe:
                try:
                    proc = subprocess.run(
                        [exe, "feasibility", "--f-ghz", str(f_ghz), "--bw-frac", str(bw_frac), "--out", str(out_json)],
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=timeout_s,
                        check=False,
                    )
                    if out_json.is_file():
                        parsed = json.loads(out_json.read_text(encoding="utf-8"))
                        return {
                            "available": True,
                            "source": "cli",
                            "exit_code": proc.returncode,
                            "f_ghz": float(f_ghz),
                            "bw_frac": float(bw_frac),
                            "payload": parsed,
                            "derived": True,
                            "not_a_solver_result": True,
                        }
                except (OSError, subprocess.SubprocessError, ValueError) as exc:
                    return {
                        "available": False,
                        "source": "cli_error",
                        "bounds": {},
                        "reason": f"{type(exc).__name__}: {exc}"[:300],
                    }
    return {
        "available": False,
        "source": "absent",
        "bounds": {},
        "reason": "rfauto-contract not installed",
    }


def inspect_rfpack_via_contract(
    bundle_path: str | Path,
    *,
    allow_cli_fallback: bool = True,
    contract_exe: str | Path | None = None,
    timeout_s: float = 30.0,
) -> dict[str, Any]:
    """Validate and inspect an ``.rfpack.zip`` bundle via ``rfauto-contract`` if available."""
    target = Path(bundle_path)
    if not target.is_file():
        return {
            "available": False,
            "valid": None,
            "source": "missing_file",
            "reason": f"file not found: {target.name}",
        }
    try:
        from rfauto_contract.io.rfpack import load_rfpack

        bundle = load_rfpack(target)
        payload = bundle.model_dump(mode="json") if hasattr(bundle, "model_dump") else dict(bundle)
        return {
            "available": True,
            "valid": True,
            "source": "in_process",
            "payload": payload,
        }
    except ImportError:
        pass
    except Exception as exc:
        return {
            "available": True,
            "valid": False,
            "source": "in_process_error",
            "reason": f"{type(exc).__name__}: {exc}"[:300],
        }
    if allow_cli_fallback:
        cli_res = _run_contract_cli_json(
        ["rfpack-inspect", str(target), "--json"],
        contract_exe=contract_exe,
        timeout_s=timeout_s,
    )
        if cli_res is not None:
            if not cli_res.get("available"):
                return {**cli_res, "valid": None}
            return {
                "available": True,
                "valid": cli_res.get("exit_code") == 0,
                "source": "cli",
                "exit_code": cli_res.get("exit_code"),
                "payload": cli_res["payload"],
            }
    return {
        "available": False,
        "valid": None,
        "source": "absent",
        "reason": "rfauto-contract not installed",
    }


def audit_rfpack(
    bundle_path: str | Path,
    *,
    contract_exe: str | Path | None = None,
    timeout_s: float = 30.0,
) -> dict[str, Any]:
    """Audit an ``.rfpack.zip`` bundle by wrapping ``rfauto-contract rfpack-inspect --json``.

    Gracefully returns ``available=False`` and ``physics_verified=None`` when the
    ``rfauto-contract`` CLI is absent or cannot execute. Never fabricates a verdict.
    """
    target = Path(bundle_path)
    if not target.is_file():
        return {
            "available": False,
            "valid": None,
            "physics_verified": None,
            "overall_status": None,
            "source": "missing_file",
            "reason": f"file not found: {target.name}",
        }
    cli_res = _run_contract_cli_json(
        ["rfpack-inspect", str(target), "--json"],
        contract_exe=contract_exe,
        timeout_s=timeout_s,
    )
    if cli_res is None:
        return {
            "available": False,
            "valid": None,
            "physics_verified": None,
            "overall_status": None,
            "source": "absent",
            "reason": "rfauto-contract CLI not installed",
        }
    if not cli_res.get("available"):
        return {
            **cli_res,
            "valid": None,
            "physics_verified": None,
            "overall_status": None,
        }
    payload = cli_res["payload"]
    exit_code = cli_res.get("exit_code")
    valid = exit_code == 0 and bool(payload.get("ok", True))
    contract_rep = payload.get("contract_report") if isinstance(payload.get("contract_report"), Mapping) else payload
    cred_info = resolve_contract_credibility(contract_rep)
    overall = str(cred_info["overall_status"] or payload.get("overall_status") or "").upper() or None
    pv: bool | None = cred_info["physics_verified"]
    if (
        pv is None
        and not cred_info["cred_present"]
        and cred_info["fallback_allowed"]
        and overall != "OUT_OF_SCOPE"
    ):
        if isinstance(payload.get("physics_verified"), bool):
            pv = payload["physics_verified"]
        elif overall == "PASS":
            pv = True
        elif overall == "FAIL":
            pv = False
    return {
        "available": True,
        "valid": valid,
        "physics_verified": pv,
        "spec_satisfied": cred_info["spec_satisfied"],
        "evidence_complete": cred_info["evidence_complete"],
        "signoff_eligible": cred_info["signoff_eligible"],
        "overall_status": overall,
        "blocking_reasons": list(cred_info["blocking_reasons"]),
        "source": "cli",
        "exit_code": exit_code,
        "payload": payload,
    }
