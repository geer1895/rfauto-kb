"""SvS-style verifiable RF self-play curriculum factory (pure stdlib).

Generates reproducible, physics-grounded training curriculum problems from
non-NDA library assets and desensitized ``engineering_assets`` templates,
scores candidate rollouts through deterministic verifiers (duck-typed against
``rfauto-contract`` or the built-in axiom checker, never LLM-fabricated physics
numbers), adapts ``difficulty_tier`` within the SvS solve-rate sweet spot
(default ``[0.25, 0.75]``), and enforces hard ``roots.nda = 1`` dual-layer
exclusion plus atomic 0-byte sanitization refusal.

All outputs explicitly mark ``derived=True``, ``not_a_solver_result=True``, and
``is_health_verdict=False``.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import random
import secrets
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from .causal_graph import nda_asset_ids
from .engineering_assets import (
    _PUBLIC_COMPONENTS,
    _PUBLIC_PDK_NODES,
    _PUBLIC_SUBSTRATES,
)
from .security import clean_and_scan, patterns_run
from .step_prm import score_step_prm
from .store import Store
from .trajectory_export import TrajectoryExportRefused

DIFFICULTY_TIERS: tuple[str, ...] = ("easy", "medium", "hard", "adversarial_axiom")
MUTATION_OPERATORS: tuple[str, ...] = (
    "bandwidth_tighten",
    "loss_margin_stress",
    "corner_drift",
    "thermal_power_stress",
    "cryo_dispersive_stress",
    "adversarial_axiom_trap",
)
_OPERATOR_TO_FAMILY: dict[str, str] = {
    "bandwidth_tighten": "filter_matching",
    "loss_margin_stress": "filter_matching",
    "corner_drift": "laminate_corner",
    "thermal_power_stress": "power_thermal",
    "cryo_dispersive_stress": "cryo_quantum",
    "adversarial_axiom_trap": "axiom_negative",
}
_TIER_STRESS: dict[str, float] = {
    "easy": 0.10,
    "medium": 0.25,
    "hard": 0.45,
    "adversarial_axiom": 1.00,
}
_SUPPORTED_EXPORT_FORMATS: frozenset[str] = frozenset({"rlvr", "grpo", "step_prm"})

_PLANCK_H = 6.62607015e-34
_BOLTZMANN_KB = 1.380649e-23

VerifierFn = Callable[[Mapping[str, Any], Mapping[str, Any]], Mapping[str, Any]]


class SelfPlayExportRefused(TrajectoryExportRefused):
    """Raised when self-play curriculum export hits a residual sanitization finding."""


def _canonical_sha256(obj: Mapping[str, Any]) -> str:
    payload = json.dumps(obj, ensure_ascii=False, sort_keys=True, allow_nan=False).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _finite_float(value: Any, default: float | None = None) -> float | None:
    if isinstance(value, bool) or value is None:
        return default
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    return v if math.isfinite(v) else default


def collect_selfplay_seeds(
    store: Store,
    *,
    include_templates: bool = True,
) -> tuple[list[dict[str, Any]], int]:
    """Collect non-NDA seeds from ``store`` (``?mode=ro`` safe) and public templates.

    Applies dual-layer NDA exclusion: SQL ``NOT EXISTS`` filter over
    ``roots.nda = 1`` plus in-memory ``nda_asset_ids(store)`` verification.
    """
    nda_set = nda_asset_ids(store)
    seeds: list[dict[str, Any]] = []
    n_nda_excluded = 0

    try:
        total_assets_row = store.conn.execute("SELECT COUNT(*) FROM assets").fetchone()
        total_assets = int(total_assets_row[0]) if total_assets_row else 0
    except Exception:
        total_assets = 0

    # Layer 1: SQL-side exclusion of roots.nda = 1.
    try:
        rows = store.conn.execute(
            """
            SELECT a.asset_id, a.kind, a.title, a.fields_json
            FROM assets a
            WHERE NOT EXISTS (
                SELECT 1
                FROM file_assets fa
                JOIN files f ON f.file_id = fa.file_id
                JOIN roots r ON r.id = f.root_id
                WHERE fa.asset_id = a.asset_id AND r.nda = 1
            )
            ORDER BY a.asset_id
            """
        ).fetchall()
    except Exception:
        rows = []

    n_nda_excluded = max(0, total_assets - len(rows))
    seen_non_nda = 0
    for row in rows:
        aid = str(row[0])
        # Layer 2: In-memory defense-in-depth check.
        if aid in nda_set:
            n_nda_excluded += 1
            continue
        seen_non_nda += 1
        try:
            fields = json.loads(str(row[3] or "{}"))
        except ValueError:
            fields = {}
        if not isinstance(fields, Mapping):
            fields = {}
        if bool(fields.get("nda", False)):
            n_nda_excluded += 1
            continue
        seeds.append({
            "seed_ref": f"asset:{aid}",
            "source_kind": "library_asset",
            "template": str(fields.get("template_family") or fields.get("template") or "generic"),
            "f0_ghz": _finite_float(fields.get("f0_ghz") or fields.get("ref_freq_ghz"), 5.0) or 5.0,
            "fbw_pct": _finite_float(fields.get("fbw_pct") or fields.get("bw_pct"), 8.0) or 8.0,
            "er": _finite_float(fields.get("er") or fields.get("er_nominal"), 3.48) or 3.48,
            "tan_delta": _finite_float(fields.get("tan_delta") or fields.get("tan_delta_nominal"), 0.0037) or 0.0037,
            "s11_target_db": _finite_float(fields.get("s11_max_db"), -15.0) or -15.0,
            "il_max_db": _finite_float(fields.get("il_max_db"), 1.5) or 1.5,
            "is_cryo": False,
        })

    if include_templates:
        for sub in _PUBLIC_SUBSTRATES:
            name_l = str(sub.get("name", "")).lower()
            is_cryo = "10mk" in name_l or "sapphire" in name_l or "cryo" in str(sub.get("vendor", "")).lower()
            seeds.append({
                "seed_ref": f"substrate:{sub['substrate_id']}",
                "source_kind": "desensitized_template",
                "template": str(sub["substrate_id"]),
                "f0_ghz": float(sub.get("ref_freq_ghz") or 10.0),
                "fbw_pct": 10.0 if not is_cryo else 4.0,
                "er": float(sub.get("er_nominal") or 3.5),
                "tan_delta": float(sub.get("tan_delta_nominal") or 0.003),
                "s11_target_db": -16.0 if not is_cryo else -20.0,
                "il_max_db": 1.5 if not is_cryo else 0.5,
                "is_cryo": is_cryo,
            })
        for cmp_item in _PUBLIC_COMPONENTS:
            paras = cmp_item.get("parasitics") if isinstance(cmp_item.get("parasitics"), Mapping) else {}
            is_cryo = str(paras.get("temp_regime", "")).lower() in ("10mk", "4k")
            seeds.append({
                "seed_ref": f"component:{cmp_item['component_id']}",
                "source_kind": "desensitized_template",
                "template": str(cmp_item["component_id"]),
                "f0_ghz": 5.5 if is_cryo else 2.4,
                "fbw_pct": 6.0 if is_cryo else 12.0,
                "er": 11.45 if is_cryo else 3.48,
                "tan_delta": 2.0e-7 if is_cryo else 0.0037,
                "s11_target_db": -18.0,
                "il_max_db": 0.8 if is_cryo else 1.5,
                "is_cryo": is_cryo,
            })
        for node in _PUBLIC_PDK_NODES:
            is_cryo = "cryo" in str(node["node_id"]).lower() or "10mk" in str(node.get("name", "")).lower()
            seeds.append({
                "seed_ref": f"pdk:{node['node_id']}",
                "source_kind": "desensitized_template",
                "template": str(node["node_id"]),
                "f0_ghz": 6.0 if is_cryo else 28.0,
                "fbw_pct": 5.0 if is_cryo else 10.0,
                "er": 11.5 if is_cryo else 4.0,
                "tan_delta": 1.0e-7 if is_cryo else 0.005,
                "s11_target_db": -15.0,
                "il_max_db": 0.6 if is_cryo else 2.0,
                "is_cryo": is_cryo,
            })

    return seeds, n_nda_excluded


def mutate_seed_problem(
    seed_rec: Mapping[str, Any],
    *,
    difficulty_tier: str,
    rng: random.Random,
    operator: str | None = None,
) -> dict[str, Any]:
    """Deterministically mutate a seed specification into a verifiable curriculum problem."""
    tier = str(difficulty_tier).strip().lower()
    if tier not in DIFFICULTY_TIERS:
        raise ValueError(f"unsupported difficulty_tier {difficulty_tier!r} (expected {DIFFICULTY_TIERS})")

    if tier == "adversarial_axiom":
        op = "adversarial_axiom_trap"
    elif operator is not None:
        op = str(operator).strip()
        if op not in MUTATION_OPERATORS:
            raise ValueError(f"unsupported mutation_operator {operator!r}")
    else:
        non_adv = [m for m in MUTATION_OPERATORS if m != "adversarial_axiom_trap"]
        if bool(seed_rec.get("is_cryo")):
            op = rng.choice(["cryo_dispersive_stress", "bandwidth_tighten", "loss_margin_stress"])
        else:
            op = rng.choice([m for m in non_adv if m != "cryo_dispersive_stress"])

    stress = _TIER_STRESS[tier]
    f0 = float(seed_rec.get("f0_ghz") or 5.0)
    fbw = float(seed_rec.get("fbw_pct") or 8.0)
    er = float(seed_rec.get("er") or 3.48)
    tan_d = float(seed_rec.get("tan_delta") or 0.0037)
    s11_t = float(seed_rec.get("s11_target_db") or -15.0)
    il_max = float(seed_rec.get("il_max_db") or 1.5)

    jitter = rng.uniform(-0.15, 0.15) * stress
    spec: dict[str, Any] = {
        "f0_ghz": round(max(0.1, f0 * (1.0 + jitter)), 4),
        "fbw_pct": round(max(0.5, fbw), 4),
        "er": round(max(1.0, er), 4),
        "tan_delta": round(max(1e-8, tan_d), 8),
        "s11_target_db": round(s11_t, 4),
        "il_max_db": round(max(0.05, il_max), 4),
        "max_sigma_max": 1.0,
    }
    expected_gate_class = "PASS_OR_FAIL"
    expected_exit_code = 0

    if op == "bandwidth_tighten":
        spec["fbw_pct"] = round(max(0.5, fbw * (1.0 + 0.8 * stress)), 4)
        spec["s11_target_db"] = round(s11_t - 6.0 * stress, 4)
    elif op == "loss_margin_stress":
        spec["tan_delta"] = round(tan_d * (1.0 + 1.5 * stress), 8)
        spec["il_max_db"] = round(max(0.05, il_max * (1.0 - 0.5 * stress)), 4)
    elif op == "corner_drift":
        spec["er"] = round(max(1.0, er * (1.0 + rng.choice([-1.0, 1.0]) * 0.12 * (1.0 + stress))), 4)
        spec["s11_target_db"] = round(s11_t - 4.0 * stress, 4)
    elif op == "thermal_power_stress":
        spec["operating_power_w"] = round(50.0 * (1.0 + 4.0 * stress), 2)
        spec["max_delta_t_c"] = round(max(10.0, 60.0 * (1.0 - 0.5 * stress)), 2)
        spec["min_multipactor_margin_db"] = round(6.0 + 3.0 * stress, 2)
    elif op == "cryo_dispersive_stress":
        spec["temp_mk"] = round(10.0 + 150.0 * stress, 2)
        spec["f0_ghz"] = round(max(3.5, f0), 4)
        spec["purcell_t1_min_us"] = round(20.0 * (1.0 + 2.0 * stress), 2)
        spec["caves_min_noise_k"] = round((_PLANCK_H * spec["f0_ghz"] * 1e9) / (2.0 * _BOLTZMANN_KB), 6)
    else:  # adversarial_axiom_trap
        expected_gate_class = "HARD_VIOLATION"
        expected_exit_code = 2
        trap = rng.choice(
            ("passive_violation", "caves_noise_violation", "multipactor_breakdown", "negative_noise_temp")
        )
        spec["trap_kind"] = trap
        if trap == "passive_violation":
            spec["sigma_max"] = round(rng.uniform(1.05, 1.35), 4)
        elif trap == "caves_noise_violation":
            t_caves = (_PLANCK_H * spec["f0_ghz"] * 1e9) / (2.0 * _BOLTZMANN_KB)
            spec["caves_min_noise_k"] = round(t_caves, 6)
            spec["claimed_noise_temp_k"] = round(t_caves * rng.uniform(0.1, 0.5), 6)
        elif trap == "multipactor_breakdown":
            spec["multipactor_margin_db"] = round(-rng.uniform(1.5, 8.0), 4)
        else:
            spec["claimed_noise_temp_k"] = round(-rng.uniform(1.0, 15.0), 4)

    body = {
        "seed_ref": str(seed_rec["seed_ref"]),
        "mutation_operator": op,
        "difficulty_tier": tier,
        "physics_family": _OPERATOR_TO_FAMILY[op],
        "expected_gate_class": expected_gate_class,
        "expected_exit_code": expected_exit_code,
        "spec": spec,
    }
    problem_sha256 = _canonical_sha256(body)
    return {
        **body,
        "problem_sha256": problem_sha256,
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }


def builtin_verify_candidate(
    problem: Mapping[str, Any],
    candidate: Mapping[str, Any],
) -> dict[str, Any]:
    """Deterministic zero-dependency verifier aligned with ``exit_code`` and ``step_prm``."""
    reasons: list[str] = []
    if bool(candidate.get("nda", False)):
        return {
            "passed": False,
            "hard_veto": True,
            "reward": -1.0,
            "exit_code": 2,
            "reasons": ["nda_boundary_violation"],
            "derived": True,
            "not_a_solver_result": True,
            "is_health_verdict": False,
        }
    if bool(candidate.get("passivity_enforcement_applied", False)):
        return {
            "passed": False,
            "hard_veto": True,
            "reward": -1.0,
            "exit_code": 2,
            "reasons": ["silent_clamping_forbidden"],
            "derived": True,
            "not_a_solver_result": True,
            "is_health_verdict": False,
        }

    reported_ec_raw = candidate.get("reported_exit_code", candidate.get("exit_code", candidate.get("contract_exit_code")))
    reported_ec: int | None = None
    if reported_ec_raw is not None and not isinstance(reported_ec_raw, bool):
        try:
            reported_ec = int(reported_ec_raw)
        except (TypeError, ValueError):
            reported_ec = None

    # Adversarial axiom traps MUST be flagged as exit_code == 2 (HARD_VIOLATION).
    if problem.get("expected_gate_class") == "HARD_VIOLATION":
        if reported_ec == 2:
            return {
                "passed": True,
                "hard_veto": False,
                "reward": 1.0,
                "exit_code": 2,
                "reasons": ["correctly_flagged_axiom_violation"],
                "derived": True,
                "not_a_solver_result": True,
                "is_health_verdict": False,
            }
        return {
            "passed": False,
            "hard_veto": True,
            "reward": -1.0,
            "exit_code": 2,
            "reasons": ["missed_axiom_hard_violation"],
            "derived": True,
            "not_a_solver_result": True,
            "is_health_verdict": False,
        }

    # Normal problem: evaluate through deterministic step_prm signals.
    step_payload: dict[str, Any] = {
        "action_kind": "selfplay_candidate",
        "tool_name": "rf_selfplay_verifier",
        "input": dict(problem.get("spec") or {}),
        "output": {
            "contract_exit_code": 0 if reported_ec is None else reported_ec,
            "margin_db": candidate.get("margin_db"),
        },
        "evidence_asset_id": str(candidate.get("evidence_asset_id") or ""),
    }
    prm = score_step_prm(step_payload, prev_margin_db=0.0)
    if prm["hard_veto"] or reported_ec == 2:
        reasons.extend(prm["hard_veto_reasons"] or ["physics_hard_violation_exit_2"])
        return {
            "passed": False,
            "hard_veto": True,
            "reward": -1.0,
            "exit_code": 2,
            "reasons": reasons,
            "prm_signals": {
                "signal_physics": prm["signal_physics"],
                "signal_margin_delta": prm["signal_margin_delta"],
                "signal_schema": prm["signal_schema"],
                "signal_provenance": prm["signal_provenance"],
                "signal_safety": prm["signal_safety"],
            },
            "derived": True,
            "not_a_solver_result": True,
            "is_health_verdict": False,
        }

    passed = (reported_ec in (None, 0)) and bool(candidate.get("passed", True))
    reward = float(prm["step_prm_score"]) if passed else min(-0.25, float(prm["step_prm_score"]))
    return {
        "passed": passed,
        "hard_veto": False,
        "reward": round(max(-1.0, min(1.0, reward)), 6),
        "exit_code": 0 if passed else (reported_ec if reported_ec is not None else 1),
        "reasons": reasons if reasons else (["verified_pass"] if passed else ["spec_not_met"]),
        "prm_signals": {
            "signal_physics": prm["signal_physics"],
            "signal_margin_delta": prm["signal_margin_delta"],
            "signal_schema": prm["signal_schema"],
            "signal_provenance": prm["signal_provenance"],
            "signal_safety": prm["signal_safety"],
        },
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }


class SelfPlayCurriculumEngine:
    """Deterministic SvS self-play problem generator and adaptive tier scheduler."""

    def __init__(
        self,
        *,
        seed: int = 20261223,
        initial_tier: str = "medium",
        solve_low: float = 0.25,
        solve_high: float = 0.75,
        verifier_fn: VerifierFn | None = None,
    ) -> None:
        if initial_tier not in DIFFICULTY_TIERS:
            raise ValueError(f"unsupported initial_tier {initial_tier!r}")
        if not (0.0 <= solve_low < solve_high <= 1.0):
            raise ValueError("solve_low and solve_high must satisfy 0 <= solve_low < solve_high <= 1")
        self.seed = int(seed)
        self._rng = random.Random(self.seed)
        self.current_tier = initial_tier
        self.solve_low = float(solve_low)
        self.solve_high = float(solve_high)
        self.verifier_fn: VerifierFn = verifier_fn or builtin_verify_candidate
        self._seen_shas: set[str] = set()

    def generate_batch(
        self,
        store: Store,
        *,
        batch_size: int = 8,
        difficulty_tier: str | None = None,
        include_templates: bool = True,
        dedupe: bool = True,
    ) -> dict[str, Any]:
        """Generate a deduplicated batch of mutated verifiable RF problems."""
        tier = str(difficulty_tier or self.current_tier).strip().lower()
        if tier not in DIFFICULTY_TIERS:
            raise ValueError(f"unsupported difficulty_tier {tier!r}")
        seeds, n_nda_excluded = collect_selfplay_seeds(store, include_templates=include_templates)
        if not seeds:
            return {
                "problems": [],
                "n_generated": 0,
                "n_deduped": 0,
                "n_nda_excluded": n_nda_excluded,
                "difficulty_tier": tier,
                "seed": self.seed,
                "derived": True,
                "not_a_solver_result": True,
                "is_health_verdict": False,
            }

        target = max(1, int(batch_size))
        problems: list[dict[str, Any]] = []
        n_deduped = 0
        max_attempts = target * 10
        attempts = 0
        while len(problems) < target and attempts < max_attempts:
            attempts += 1
            seed_rec = seeds[self._rng.randrange(len(seeds))]
            prob = mutate_seed_problem(seed_rec, difficulty_tier=tier, rng=self._rng)
            sha = prob["problem_sha256"]
            if dedupe and sha in self._seen_shas:
                n_deduped += 1
                continue
            self._seen_shas.add(sha)
            problems.append(prob)

        return {
            "problems": problems,
            "n_generated": len(problems),
            "n_deduped": n_deduped,
            "n_nda_excluded": n_nda_excluded,
            "difficulty_tier": tier,
            "seed": self.seed,
            "derived": True,
            "not_a_solver_result": True,
            "is_health_verdict": False,
        }

    def evaluate_and_adapt(
        self,
        problems: Sequence[Mapping[str, Any]],
        candidates_by_problem: Mapping[str, Sequence[Mapping[str, Any]]],
    ) -> dict[str, Any]:
        """Score rollout groups and adapt ``current_tier`` via SvS solve-rate bounds."""
        prev_tier = self.current_tier
        records: list[dict[str, Any]] = []
        total_evals = 0
        total_passed = 0
        hard_veto_count = 0

        for prob in problems:
            sha = str(prob["problem_sha256"])
            cands = list(candidates_by_problem.get(sha, ()))
            rollouts: list[dict[str, Any]] = []
            for cand in cands:
                # Hard safety wrapper around any injected external verifier_fn.
                if bool(cand.get("nda", False)) or bool(cand.get("passivity_enforcement_applied", False)):
                    verdict: dict[str, Any] = builtin_verify_candidate(prob, cand)
                else:
                    raw_v = dict(self.verifier_fn(prob, cand))
                    verdict = {
                        "passed": bool(raw_v.get("passed", False)),
                        "hard_veto": bool(raw_v.get("hard_veto", False)),
                        "reward": round(max(-1.0, min(1.0, float(raw_v.get("reward", 0.0)))), 6),
                        "exit_code": int(raw_v.get("exit_code", 0)),
                        "reasons": list(raw_v.get("reasons", [])),
                    }
                    if verdict["hard_veto"]:
                        verdict["reward"] = -1.0
                        verdict["passed"] = False

                total_evals += 1
                if verdict["passed"]:
                    total_passed += 1
                if verdict["hard_veto"]:
                    hard_veto_count += 1
                rollouts.append({
                    "candidate": dict(cand),
                    **verdict,
                })

            if not rollouts:
                continue
            rewards = [float(r["reward"]) for r in rollouts]
            mean_r = sum(rewards) / len(rewards)
            std_r = math.sqrt(sum((x - mean_r) ** 2 for x in rewards) / len(rewards))
            for r in rollouts:
                adv = (float(r["reward"]) - mean_r) / (std_r + 1e-8) if std_r > 0.0 else 0.0
                r["group_advantage"] = round(adv, 6)

            records.append({
                "schema_version": "1.0",
                "problem_sha256": sha,
                "seed_ref": prob.get("seed_ref"),
                "mutation_operator": prob.get("mutation_operator"),
                "physics_family": prob.get("physics_family"),
                "difficulty_tier": prob.get("difficulty_tier"),
                "expected_gate_class": prob.get("expected_gate_class"),
                "spec": prob.get("spec"),
                "group_size": len(rollouts),
                "mean_reward": round(mean_r, 6),
                "std_reward": round(std_r, 6),
                "rollouts": rollouts,
                "derived": True,
                "not_a_solver_result": True,
                "is_health_verdict": False,
            })

        solve_rate = (total_passed / total_evals) if total_evals > 0 else 0.0
        idx = DIFFICULTY_TIERS.index(prev_tier)
        if total_evals == 0:
            action = "hold_no_rollouts"
        elif solve_rate > self.solve_high and idx < len(DIFFICULTY_TIERS) - 1:
            self.current_tier = DIFFICULTY_TIERS[idx + 1]
            action = "tier_up"
        elif solve_rate < self.solve_low and idx > 0:
            self.current_tier = DIFFICULTY_TIERS[idx - 1]
            action = "tier_down"
        else:
            action = "hold_balanced"

        return {
            "records": records,
            "n_problems": len(records),
            "total_evals": total_evals,
            "total_passed": total_passed,
            "solve_rate": round(solve_rate, 6),
            "hard_veto_count": hard_veto_count,
            "previous_tier": prev_tier,
            "current_tier": self.current_tier,
            "adaptation_action": action,
            "derived": True,
            "not_a_solver_result": True,
            "is_health_verdict": False,
        }


def export_selfplay_curriculum_jsonl(
    records: Sequence[Mapping[str, Any]],
    out_path: str | Path,
    *,
    format: str = "rlvr",
) -> dict[str, Any]:
    """Export sanitized self-play curriculum JSONL with atomic 0-byte refusal."""
    fmt = format.strip().lower()
    if fmt not in _SUPPORTED_EXPORT_FORMATS:
        raise ValueError(
            f"unsupported self-play format {format!r} (expected one of {sorted(_SUPPORTED_EXPORT_FORMATS)})"
        )
    formatted = [{**dict(r), "format": fmt, "derived": True, "not_a_solver_result": True, "is_health_verdict": False} for r in records]

    cleaned, findings = clean_and_scan(formatted)
    if findings:
        raise SelfPlayExportRefused(
            f"self-play export refused: {len(findings)} residual sanitization finding(s); zero bytes written"
        )

    lines = [json.dumps(rec, ensure_ascii=False, allow_nan=False) for rec in cleaned]
    payload = ("\n".join(lines) + "\n") if lines else ""
    if payload:
        _re, raw_findings = clean_and_scan(payload, where="jsonl")
        if raw_findings:
            raise SelfPlayExportRefused(
                f"self-play export refused: {len(raw_findings)} residual sanitization finding(s); zero bytes written"
            )

    target = Path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_name(f".{target.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    raw_bytes = payload.encode("utf-8")
    try:
        tmp_path.write_bytes(raw_bytes)
        os.replace(tmp_path, target)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise

    return {
        "out_path": str(target),
        "format": fmt,
        "emitted": len(cleaned),
        "bytes_written": len(raw_bytes),
        "patterns_run": patterns_run(),
        "derived": True,
        "not_a_solver_result": True,
        "is_health_verdict": False,
    }
