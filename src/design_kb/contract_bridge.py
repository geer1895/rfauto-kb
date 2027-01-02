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


def _append_reason(reasons: list[str], reason: str) -> None:
    if reason and reason not in reasons:
        reasons.append(reason)


def _is_core_forensics_rule(rule_id: str) -> bool:
    rid_low = rule_id.lower()
    return (
        rule_id in _CORE_FORENSICS_RULE_IDS
        or ("passivity" in rid_low and "intergrid" not in rid_low)
        or "reciprocity" in rid_low
    )


_VALID_RESULT_STATUSES = frozenset({
    "PASS",
    "FAIL",
    "WARN",
    "WARNING",
    "INFO",
    "SKIP",
    "SKIPPED",
    "OUT_OF_SCOPE",
    "HARD_VIOLATION",
    "ERROR",
    "NOT_RUN",
    "ABSTAIN",
})


def _is_forensics_rule(rule_id: str, category: str = "") -> bool:
    rid_low = rule_id.lower()
    cat_low = category.lower()
    return (
        _is_core_forensics_rule(rule_id)
        or cat_low == "forensics"
        or rid_low.startswith("checks.forensics.")
        or "undersampling" in rid_low
        or "intergrid" in rid_low
        or "causality" in rid_low
        or "stability" in rid_low
    )


def _is_physical_bound_rule(rule_id: str) -> bool:
    return rule_id.lower().startswith("bounds.")


def _reconcile_results(report_dict: Mapping[str, Any]) -> dict[str, Any]:
    """Scan ``results[]`` and top-level flags with fail-sticky semantics."""
    passivity_ok: bool | None = None
    reciprocity_ok: bool | None = None
    top_pass = report_dict.get("passivity_ok")
    if isinstance(top_pass, bool):
        passivity_ok = top_pass
    top_recip = report_dict.get("reciprocity_ok")
    if isinstance(top_recip, bool):
        reciprocity_ok = top_recip

    any_result_fail = False
    any_result_hard_violation = False
    any_result_error = False
    forensics_failed = False
    bounds_failed = False
    core_forensics_oos = False
    incomplete_details = False
    malformed_results = False
    failed_checks: list[str] = []

    raw_results = report_dict.get("results")
    if raw_results is not None and not isinstance(raw_results, (list, tuple)):
        malformed_results = True
    elif isinstance(raw_results, (list, tuple)):
        for item in raw_results:
            if not isinstance(item, Mapping):
                malformed_results = True
                continue
            status_up = str(item.get("status") or "").strip().upper()
            rid = str(item.get("rule_id") or item.get("check_id") or item.get("name") or "unknown")
            rid_low = rid.lower()
            category = str(item.get("category") or "")
            tier_is_hard = str(item.get("tier") or "").strip().upper() == "HARD_VIOLATION"
            is_core = _is_core_forensics_rule(rid)
            is_forensics = _is_forensics_rule(rid, category)
            is_bound = _is_physical_bound_rule(rid)

            if status_up not in _VALID_RESULT_STATUSES:
                malformed_results = True
                if status_up:
                    failed_checks.append(rid)
                continue

            if status_up == "HARD_VIOLATION" or (tier_is_hard and status_up in ("FAIL", "ERROR")):
                any_result_hard_violation = True
                failed_checks.append(rid)
                if is_forensics:
                    forensics_failed = True
                if is_bound:
                    bounds_failed = True
            elif status_up == "ERROR":
                any_result_error = True
                failed_checks.append(rid)
                if is_forensics:
                    forensics_failed = True
                if is_bound:
                    bounds_failed = True
            elif status_up == "FAIL":
                any_result_fail = True
                failed_checks.append(rid)
                if is_forensics:
                    forensics_failed = True
                if is_bound:
                    bounds_failed = True

            if "passivity" in rid_low:
                if status_up in ("FAIL", "HARD_VIOLATION", "ERROR"):
                    passivity_ok = False
                elif status_up == "OUT_OF_SCOPE" and is_core and passivity_ok is not False:
                    passivity_ok = None
                elif status_up == "PASS" and passivity_ok is None:
                    passivity_ok = True
            elif "reciprocity" in rid_low:
                if status_up in ("FAIL", "HARD_VIOLATION", "ERROR"):
                    reciprocity_ok = False
                elif status_up == "OUT_OF_SCOPE" and is_core and reciprocity_ok is not False:
                    reciprocity_ok = None
                elif status_up == "PASS" and reciprocity_ok is None:
                    reciprocity_ok = True

            if is_core and status_up == "OUT_OF_SCOPE":
                core_forensics_oos = True

            details = item.get("details")
            if isinstance(details, Mapping) and (
                details.get("partial_necessary_condition_only") is True
                or details.get("full_passivity_proven") is False
                or bool(details.get("measured_mask_ignored"))
            ):
                incomplete_details = True

    return {
        "passivity_ok": passivity_ok,
        "reciprocity_ok": reciprocity_ok,
        "any_result_fail": any_result_fail,
        "any_result_hard_violation": any_result_hard_violation,
        "any_result_error": any_result_error,
        "forensics_failed": forensics_failed,
        "bounds_failed": bounds_failed,
        "core_forensics_oos": core_forensics_oos,
        "incomplete_details": incomplete_details,
        "malformed_results": malformed_results,
        "failed_checks": failed_checks,
    }


def resolve_contract_credibility(report_dict: Mapping[str, Any]) -> dict[str, Any]:
    """Resolve seven-state credibility fields from a ``contract_report`` dict.

    Reconciles all declared booleans (``credibility_states.physics_verified``,
    ``signoff_eligible``, ``spec_satisfied``, top-level ``physics_verified``,
    and ``forensics_clean``) against actual ``results[]``, ``exit_code``, and
    ``overall_status``. Any failed, errored, hard-violating, bound-violating,
    malformed, or out-of-scope evidence overrides optimistic declared booleans,
    clears ``high_cred``, and records explicit ``blocking_reasons``.
    """
    overall_status = report_dict.get("overall_status")
    overall_up = str(overall_status or "").upper()
    exit_code = report_dict.get("exit_code")
    has_exit_code = exit_code is not None
    malformed_exit = has_exit_code and (
        isinstance(exit_code, bool)
        or not isinstance(exit_code, int)
        or exit_code < 0
        or exit_code >= 3
    )
    hard_exit = not isinstance(exit_code, bool) and exit_code == 2
    fail_exit = not isinstance(exit_code, bool) and exit_code == 1
    overall_is_oos = overall_up == "OUT_OF_SCOPE"
    overall_is_hard = overall_up == "HARD_VIOLATION" or hard_exit
    overall_is_fail = overall_up in ("FAIL", "HARD_VIOLATION", "ERROR") or hard_exit

    meta = report_dict.get("metadata")
    cred_present = (
        isinstance(meta, Mapping)
        and "credibility_states" in meta
        and meta.get("credibility_states") is not None
    )
    cred = meta.get("credibility_states") if cred_present else None
    has_cred_dict = isinstance(cred, dict)
    cred_malformed = cred_present and not has_cred_dict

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
            for x in raw_br:
                _append_reason(blocking_reasons, str(x))

    res = _reconcile_results(report_dict)
    passivity_ok: bool | None = res["passivity_ok"]
    reciprocity_ok: bool | None = res["reciprocity_ok"]
    any_result_fail: bool = res["any_result_fail"]
    any_result_hard_violation: bool = res["any_result_hard_violation"]
    any_result_error: bool = res["any_result_error"]
    forensics_failed: bool = res["forensics_failed"]
    bounds_failed: bool = res["bounds_failed"]
    core_forensics_oos: bool = res["core_forensics_oos"]
    incomplete_details: bool = res["incomplete_details"]
    malformed_results: bool = res["malformed_results"]

    cred_pv = cred.get("physics_verified") if has_cred_dict else None
    top_pv = report_dict.get("physics_verified")
    fc_raw = report_dict.get("forensics_clean")
    fc: bool | None = fc_raw if isinstance(fc_raw, bool) else None

    has_results_key = "results" in report_dict
    raw_results = report_dict.get("results")
    empty_results = has_results_key and (
        raw_results is None or (isinstance(raw_results, list) and len(raw_results) == 0)
    )

    fallback_allowed = (
        not cred_present
        and not empty_results
        and not overall_is_oos
        and not overall_is_hard
        and not overall_is_fail
        and not malformed_exit
        and not fail_exit
        and not core_forensics_oos
        and not forensics_failed
        and not bounds_failed
        and not any_result_hard_violation
        and not any_result_error
        and not malformed_results
        and not incomplete_details
        and passivity_ok is not False
        and reciprocity_ok is not False
        and fc is not False
    )

    if cred_present:
        # Never allow top-level physics_verified or forensics_clean to override
        # a present (including malformed or incomplete) credibility_states block.
        physics_verified: bool | None = cred_pv if isinstance(cred_pv, bool) else None
    elif empty_results and not has_cred_dict:
        # X-20: empty results without metadata.credibility_states is never high-cred verified.
        physics_verified = None
        _append_reason(blocking_reasons, "no_results")
    elif isinstance(top_pv, bool):
        physics_verified = top_pv
    elif fallback_allowed and fc is not None:
        physics_verified = fc
    else:
        physics_verified = None

    # 1. Hard/forensics/bounds/error failures always override optimistic declared booleans.
    has_physics_failure = (
        passivity_ok is False
        or reciprocity_ok is False
        or forensics_failed
        or bounds_failed
        or any_result_error
        or overall_is_hard
        or any_result_hard_violation
        or fc is False
    )
    if passivity_ok is False:
        _append_reason(blocking_reasons, "passivity_failed")
    if reciprocity_ok is False:
        _append_reason(blocking_reasons, "reciprocity_failed")
    if forensics_failed and passivity_ok is not False and reciprocity_ok is not False:
        _append_reason(blocking_reasons, "forensics_failed")
    if bounds_failed:
        _append_reason(blocking_reasons, "physical_bound_failed")
    if any_result_error:
        _append_reason(blocking_reasons, "result_error")
    if fc is False:
        _append_reason(blocking_reasons, "forensics_not_clean")
    if overall_is_hard or any_result_hard_violation:
        _append_reason(blocking_reasons, "hard_violation")
    if has_physics_failure:
        physics_verified = False
        signoff_eligible = False
        fallback_allowed = False

    # 2. Reconcile exit_code=1 / malformed exit_code against optimistic claims.
    inconsistent_exit_1 = fail_exit and (
        overall_up == "PASS" or signoff_eligible is True or spec_satisfied is True
    )
    if inconsistent_exit_1:
        _append_reason(blocking_reasons, "inconsistent_exit_code")
        physics_verified = False
        spec_satisfied = False
        signoff_eligible = False
        fallback_allowed = False
    elif malformed_exit:
        _append_reason(blocking_reasons, "invalid_exit_code")
        if physics_verified is not False:
            physics_verified = None
        signoff_eligible = False
        fallback_allowed = False

    # 3. Reconcile optimistic claims against overall_status=PASS/FAIL or FAIL in results[].
    forged_against_overall = overall_is_fail and (
        signoff_eligible is True or spec_satisfied is True
    )
    pass_with_failed_results = overall_up == "PASS" and (
        any_result_fail or any_result_hard_violation or any_result_error
    )
    forged_against_results = (any_result_fail or any_result_hard_violation or any_result_error) and (
        signoff_eligible is True or spec_satisfied is True or pass_with_failed_results
    )
    bare_top_pv_on_fail = (not has_cred_dict) and overall_is_fail and top_pv is True
    bare_top_pv_on_result_fail = (not has_cred_dict) and any_result_fail and top_pv is True
    if forged_against_overall:
        _append_reason(blocking_reasons, "inconsistent_credibility_with_overall_fail")
    if forged_against_results:
        _append_reason(blocking_reasons, "inconsistent_credibility_with_failed_results")
    if bare_top_pv_on_fail or bare_top_pv_on_result_fail:
        _append_reason(blocking_reasons, "physics_verified_conflicts_with_fail")
    if forged_against_overall or forged_against_results or bare_top_pv_on_fail or bare_top_pv_on_result_fail:
        physics_verified = False
        spec_satisfied = False
        signoff_eligible = False
        fallback_allowed = False
    elif overall_is_fail and not cred_present and physics_verified is None:
        physics_verified = False
        _append_reason(blocking_reasons, "overall_status_failed")

    if evidence_complete is False:
        if physics_verified is True:
            physics_verified = None
            _append_reason(blocking_reasons, "incomplete_evidence_blocks_physics_verified")
        if signoff_eligible is True:
            signoff_eligible = False
            _append_reason(blocking_reasons, "incomplete_evidence_blocks_signoff")

    # 4. Malformed results container / entries cannot yield verified/signoff.
    if malformed_results:
        _append_reason(blocking_reasons, "malformed_results")
        if physics_verified is not False:
            physics_verified = None
        if spec_satisfied is not False:
            spec_satisfied = None
        signoff_eligible = False
        fallback_allowed = False

    # 5. Out-of-scope or incomplete forensics evidence cannot yield verified/signoff.
    if overall_is_oos or core_forensics_oos or incomplete_details:
        optimistic_oos = physics_verified is True or signoff_eligible is True
        if optimistic_oos or not blocking_reasons:
            if overall_is_oos:
                _append_reason(blocking_reasons, "overall_out_of_scope")
            if core_forensics_oos:
                _append_reason(blocking_reasons, "core_forensics_out_of_scope")
            if incomplete_details:
                _append_reason(blocking_reasons, "incomplete_forensics_evidence")
        if physics_verified is not False:
            physics_verified = None
        if signoff_eligible is True:
            signoff_eligible = False
        fallback_allowed = False

    # 6. Malformed/incomplete credibility_states cannot be salvaged by optimistic flags.
    if cred_malformed:
        _append_reason(blocking_reasons, "malformed_credibility_states")
        if physics_verified is not False:
            physics_verified = None
        if spec_satisfied is not False:
            spec_satisfied = None
        if signoff_eligible is True:
            signoff_eligible = False
        fallback_allowed = False
    elif has_cred_dict and not isinstance(cred_pv, bool):
        if isinstance(top_pv, bool) or signoff_eligible is True or not blocking_reasons:
            _append_reason(blocking_reasons, "missing_physics_verified")
        if signoff_eligible is True:
            signoff_eligible = False
        fallback_allowed = False

    high_cred = (
        physics_verified is True
        and not blocking_reasons
        and not (not cred_present and empty_results)
        and not cred_malformed
        and not malformed_results
        and not malformed_exit
        and not fail_exit
        and not overall_is_oos
        and not overall_is_hard
        and not overall_is_fail
        and not any_result_fail
        and not any_result_hard_violation
        and not any_result_error
        and not forensics_failed
        and not bounds_failed
        and not core_forensics_oos
        and not incomplete_details
        and fc is not False
        and passivity_ok is not False
        and reciprocity_ok is not False
        and evidence_complete is not False
        and spec_satisfied is not False
    )

    return {
        "physics_verified": physics_verified,
        "spec_satisfied": spec_satisfied,
        "evidence_complete": evidence_complete,
        "signoff_eligible": signoff_eligible,
        "overall_status": overall_status,
        "blocking_reasons": blocking_reasons,
        "high_cred": high_cred,
        "cred_present": cred_present,
        "fallback_allowed": fallback_allowed,
    }


def _extract_summary(report_dict: Mapping[str, Any]) -> dict[str, Any]:
    forensics_clean = report_dict.get("forensics_clean")
    cred_info = resolve_contract_credibility(report_dict)
    res = _reconcile_results(report_dict)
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

    return {
        "available": True,
        "physics_verified": verified,
        "spec_satisfied": cred_info["spec_satisfied"],
        "evidence_complete": cred_info["evidence_complete"],
        "signoff_eligible": cred_info["signoff_eligible"],
        "overall_status": overall or "UNKNOWN",
        "blocking_reasons": list(cred_info["blocking_reasons"]),
        "high_cred": bool(cred_info["high_cred"]),
        "forensics_clean": forensics_clean if isinstance(forensics_clean, bool) else None,
        "passivity_ok": res["passivity_ok"],
        "reciprocity_ok": res["reciprocity_ok"],
        "detected_active": detected_active,
        "freq_span_ghz": freq_span_ghz,
        "failed_checks": list(res["failed_checks"]),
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
    resolved_origin = str(origin or "").strip().lower()
    if not resolved_origin or resolved_origin == "auto":
        try:
            from rfauto_contract.engine.batch import infer_origin_with_reason

            resolved_origin, _reason = infer_origin_with_reason(path)
        except ImportError:
            resolved_origin = "em_simulation"
    net = load_touchstone(path)
    report = diagnose_network(net, origin=resolved_origin, name=path.name, measured_mask=measured_mask)
    data = report.model_dump(mode="json")
    summary = _extract_summary(data)
    summary["source"] = "in_process"
    summary["origin"] = resolved_origin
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


_INCOMPLETE_EVIDENCE_BLOCKERS = frozenset({
    "partial_measured_mask",
    "partial_passivity_not_proven",
    "overall_out_of_scope",
    "core_forensics_out_of_scope",
    "incomplete_forensics_evidence",
    "incomplete_evidence_blocks_signoff",
    "incomplete_evidence_blocks_physics_verified",
    "missing_evidence",
    "missing_physics_verified",
    "no_band_samples",
    "insufficient_band_coverage",
    "ambiguous_within_error_bar",
    "unestimated_error_bar",
})


def _is_incomplete_reason(reason: Any) -> bool:
    low = str(reason or "").strip().lower()
    if not low or "certified_fail" in low:
        return False
    if low in _INCOMPLETE_EVIDENCE_BLOCKERS:
        return True
    return (
        low.startswith("partial_measured_mask")
        or low.startswith("missing_band")
        or low.startswith("incomplete_")
        or low.startswith("core_forensics_out_of_scope:")
        or low.startswith("overall_out_of_scope:")
        or low.startswith("missing_evidence:")
        or low.startswith("error_bar:unestimated")
        or low.startswith("error_bar:ambiguous")
        or low.endswith(":no_band_samples")
        or "insufficient_band_coverage" in low
    )


def _is_strict_bool_or_bit(value: Any) -> bool:
    return isinstance(value, bool) or (type(value) is int and value in (0, 1))


def _is_strict_true_or_one(value: Any) -> bool:
    return value is True or (type(value) is int and value == 1)


def _is_strict_false_or_zero(value: Any) -> bool:
    return value is False or (type(value) is int and value == 0)


def audit_has_incomplete_evidence(audit: Mapping[str, Any]) -> bool:
    """Return True when a ``contract_audit`` block explicitly reports incomplete or malformed evidence."""
    if "evidence_complete" in audit and not _is_strict_true_or_one(audit.get("evidence_complete")):
        return True
    ov = str(audit.get("overall_status") or "").strip().upper()
    if ov == "OUT_OF_SCOPE":
        return True
    if "blocking_reasons" in audit and audit.get("blocking_reasons") is not None:
        br = audit.get("blocking_reasons")
        if not isinstance(br, (list, tuple, set)):
            return True
        for item in br:
            if _is_incomplete_reason(item):
                return True
    return False


def is_contract_verified(asset_or_fields: Mapping[str, Any]) -> bool | None:
    """Return True/False when a ``contract_audit`` verdict exists, else None.

    Enforces v3.4 seven-state separation and strict typing (X-19): an audit
    claiming ``physics_verified=True`` alongside non-``True`` ``evidence_complete``
    (including ``"0"``, ``0.0``, ``"false"``, ``None``), ``OUT_OF_SCOPE``, or
    malformed/incomplete ``blocking_reasons`` is NEVER returned as ``True``.
    """
    fields = asset_or_fields.get("fields")
    source: Mapping[str, Any] = fields if isinstance(fields, Mapping) else asset_or_fields
    audit = source.get("contract_audit")
    if isinstance(audit, Mapping):
        verdict = audit.get("physics_verified")
        if isinstance(verdict, bool):
            if verdict is True and audit_has_incomplete_evidence(audit):
                return None
            return verdict
        if type(verdict) is int and verdict in (0, 1):
            if verdict == 1 and audit_has_incomplete_evidence(audit):
                return None
            return bool(verdict)
    raw = source.get("contract_verified")
    if isinstance(raw, bool):
        if raw is True and isinstance(audit, Mapping) and audit_has_incomplete_evidence(audit):
            return None
        return raw
    if type(raw) is int and raw in (0, 1):
        if raw == 1 and isinstance(audit, Mapping) and audit_has_incomplete_evidence(audit):
            return None
        return bool(raw)
    return None


def is_contract_untrusted_for_prior(asset_or_fields: Mapping[str, Any]) -> bool:
    """Return True when an asset must be excluded from trusted priors.

    Single unified N-6 gate enforcing strict typing (X-19) and D-14 fail-closed
    handling for modern solver records:
    - Blocks explicit ``physics_verified=False`` / ``contract_verified=False`` and
      any malformed non-``{None, bool, int 0/1}`` verdict value.
    - Blocks ``evidence_complete`` keys that are not strictly ``True`` (or SQLite ``1``).
    - Blocks ``blocking_reasons`` keys that are neither ``None`` nor a list/tuple/set.
    - Blocks ``fidelity_derived=True``/``1`` and records carrying ``accuracy_certificate``
      or ``created_by`` whenever ``contract_verified`` is not verified ``True``.
    - Genuine legacy records without ``contract_audit``, ``evidence_complete``,
      ``accuracy_certificate``, or ``created_by`` remain allowed.
    """
    fields = asset_or_fields.get("fields")
    source: Mapping[str, Any] = fields if isinstance(fields, Mapping) else asset_or_fields
    if is_contract_verified(source) is False:
        return True
    if "evidence_complete" in source and not _is_strict_true_or_one(source.get("evidence_complete")):
        return True
    for key in ("contract_verified", "physics_verified"):
        if key in source and source.get(key) is not None:
            val = source.get(key)
            if not _is_strict_bool_or_bit(val) or _is_strict_false_or_zero(val):
                return True
    fd = source.get("fidelity_derived")
    if _is_strict_true_or_one(fd) and is_contract_verified(source) is not True:
        return True
    has_cert = isinstance(source.get("accuracy_certificate"), Mapping) and bool(source.get("accuracy_certificate"))
    has_created_by = isinstance(source.get("created_by"), str) and bool(source.get("created_by").strip())
    if (has_cert or has_created_by) and is_contract_verified(source) is not True:
        return True
    audit = source.get("contract_audit")
    if isinstance(audit, Mapping):
        for key in ("physics_verified", "contract_verified"):
            if key in audit and audit.get(key) is not None:
                val = audit.get(key)
                if not _is_strict_bool_or_bit(val) or _is_strict_false_or_zero(val):
                    return True
        if audit_has_incomplete_evidence(audit):
            return True
    return False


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
    valid = (not isinstance(exit_code, bool)) and exit_code == 0 and bool(payload.get("ok", True))
    contract_rep = payload.get("contract_report") if isinstance(payload.get("contract_report"), Mapping) else payload
    cred_info = resolve_contract_credibility(contract_rep)
    overall = str(cred_info["overall_status"] or payload.get("overall_status") or "").upper() or None
    pv: bool | None = cred_info["physics_verified"]
    blocking_reasons = list(cred_info["blocking_reasons"])
    high_cred = bool(cred_info["high_cred"]) and valid and (exit_code is None or (not isinstance(exit_code, bool) and exit_code == 0))
    malformed_cli_exit = exit_code is not None and (
        isinstance(exit_code, bool)
        or not isinstance(exit_code, int)
        or exit_code < 0
        or exit_code >= 3
    )
    hard_cli_exit = not isinstance(exit_code, bool) and exit_code == 2
    fail_cli_exit = not isinstance(exit_code, bool) and exit_code == 1
    if hard_cli_exit:
        if pv is not False or not blocking_reasons:
            _append_reason(blocking_reasons, "hard_violation")
        pv = False
        high_cred = False
    elif malformed_cli_exit:
        _append_reason(blocking_reasons, "invalid_exit_code")
        if pv is not False:
            pv = None
        high_cred = False
    elif fail_cli_exit and overall == "PASS":
        _append_reason(blocking_reasons, "inconsistent_exit_code")
        pv = False
        high_cred = False
    elif overall == "OUT_OF_SCOPE":
        if pv is True or not blocking_reasons:
            _append_reason(blocking_reasons, "overall_out_of_scope")
        if pv is not False:
            pv = None
        high_cred = False
    elif overall in ("FAIL", "HARD_VIOLATION", "ERROR"):
        if not cred_info["cred_present"] and pv is not False:
            pv = False
            _append_reason(blocking_reasons, "overall_status_failed")
        high_cred = False
    elif (
        pv is None
        and not cred_info["cred_present"]
        and cred_info["fallback_allowed"]
        and overall not in ("OUT_OF_SCOPE", "FAIL", "HARD_VIOLATION", "ERROR")
    ):
        if isinstance(payload.get("physics_verified"), bool):
            pv = payload["physics_verified"]
        elif overall == "PASS":
            pv = True
    if pv is not True:
        high_cred = False
    return {
        "available": True,
        "valid": valid,
        "physics_verified": pv,
        "spec_satisfied": cred_info["spec_satisfied"],
        "evidence_complete": cred_info["evidence_complete"],
        "signoff_eligible": cred_info["signoff_eligible"],
        "overall_status": overall,
        "blocking_reasons": blocking_reasons,
        "high_cred": high_cred,
        "source": "cli",
        "exit_code": exit_code,
        "payload": payload,
    }
