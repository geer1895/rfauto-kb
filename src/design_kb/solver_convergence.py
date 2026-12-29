"""Pure-stdlib solver convergence telemetry parser.

Parses recorded Ansys HFSS adaptive pass logs/tables and openEMS FDTD
energy-decay logs into deterministic factual summaries. Never fabricates
missing solver values or physical health verdicts.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from typing import Any

from .store import Store

_FLOAT_STR = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"
_INT_COMMA_STR = r"\d{1,3}(?:,\d{3})+|\d+"

# --- HFSS adaptive pass regexes ---

_HFSS_HINT_RE = re.compile(
    r"adaptive\s+pass|max\.?\s*(?:mag\.?\s*)?delta\s*s|tetrahedra|#\s*tet\b|"
    r"target\s+delta\s*s|convergence\s+criteria|converged\s+criteria|"
    r"adaptive\s+solution\s+converged|adaptive\s+passes\s+converged",
    re.I,
)

_HFSS_TARGET_RE = re.compile(
    r"(?:target\s+(?:max\.?\s*(?:mag\.?\s*)?)?delta\s*s|"
    r"maximum\s+(?:mag\.?\s*)?delta\s*s|"
    r"converg(?:ed|ence)\s+criteria(?:\s*[:=]\s*delta\s*s)?|"
    r"max\.?\s*(?:mag\.?\s*)?delta\s*s\s+target|"
    r"delta\s*s\s+target)"
    rf"\s*[:=]\s*({_FLOAT_STR})",
    re.I,
)

_HFSS_CONV_POS_RE = re.compile(
    r"adaptive\s+solution\s+converged|"
    r"adaptive\s+passes\s+converged|"
    r"solution\s+(?:has\s+)?converged|"
    r"convergence\s+achieved|"
    r"normal\s+completion",
    re.I,
)

_HFSS_CONV_NEG_RE = re.compile(
    r"did\s+not\s+converge|"
    r"not\s+converged|"
    r"failed\s+to\s+converge|"
    r"non[\s_-]?converg(?:ed|ence)|"
    r"maximum\s+number\s+of\s+(?:adaptive\s+)?passes\s+reached|"
    r"max\.?\s+(?:adaptive\s+)?passes\s+reached|"
    r"adaptive\s+passes\s+exhausted|"
    r"adaptive\s+passes\s+exceeded",
    re.I,
)

_HFSS_MAX_PASSES_RE = re.compile(
    r"maximum\s+number\s+of\s+(?:adaptive\s+)?passes\s+reached|"
    r"max\.?\s+(?:number\s+of\s+)?(?:adaptive\s+)?passes\s+reached|"
    r"adaptive\s+passes\s+exhausted|"
    r"adaptive\s+passes\s+exceeded",
    re.I,
)

_HFSS_DIVERGED_RE = re.compile(r"\bdiverg(?:ed|ence|ing)\b", re.I)

_HFSS_HEADER_RE = re.compile(
    r"\bpass\b.*\b(?:tet|tetrahedra|solved\s+elements)\b|\bpass\b.*\bdelta\s*s\b",
    re.I,
)

_HFSS_TIME_COL_RE = re.compile(r"^\d{1,3}:\d{2}(?::\d{2})?(?:\.\d+)?$")
_HFSS_DURATION_UNIT_RE = re.compile(r"^\d+(?:\.\d+)?\s*(?:s|sec|ms|min|h)$", re.I)
_HFSS_NA_RE = re.compile(r"^(?:n/a|na|-+|--|none|\*)$", re.I)

_HFSS_SUMMARY_PASS_RE = re.compile(
    r"(?:adaptive\s+)?pass\s*#?\s*(\d+)\b(.*)",
    re.I,
)
_HFSS_KV_TET_RE = re.compile(
    rf"(?:#\s*tet(?:rahedra)?|tetrahedra|solved\s+elements)\s*[:=]\s*({_INT_COMMA_STR})",
    re.I,
)
_HFSS_KV_DELTA_RE = re.compile(
    rf"(?:max\.?\s*(?:mag\.?\s*)?delta\s*s|delta\s*s)\s*[:=]\s*({_FLOAT_STR})",
    re.I,
)
_HFSS_STANDALONE_DELTA_RE = re.compile(
    rf"\bmax\.?\s*(?:mag\.?\s*)?delta\s*s\s*[:=]\s*({_FLOAT_STR})",
    re.I,
)
_HFSS_SEP_LINE_RE = re.compile(r"^[\s|+\-=]+$")

# --- openEMS FDTD regexes ---

_OPENEMS_HINT_RE = re.compile(
    r"\btimestep\s*[:=]|mc/s\b|s/ts\b|end\s*[\s_]*criteri(?:a|on)|"
    r"max\.?\s+number\s+of\s+timesteps|energy\s+decay\s+criterion|"
    r"\bopenems\b|\bfd\s*td\b|"
    r"energy\s*[:=]\s*~?\s*(?:nan|inf|" + _FLOAT_STR + r")\s*(?:\(|db\b)",
    re.I,
)

_OPENEMS_TIME_PREFIX_RE = re.compile(
    rf"\[\s*@\s*({_FLOAT_STR})\s*(s|sec|ms|m|min|h)?\s*\]",
    re.I,
)
_OPENEMS_ITER_TIME_RE = re.compile(
    rf"\btime\s+for\s+\d+\s+iterations.*?:\s*({_FLOAT_STR})\s*(s|sec|ms|min|h)?",
    re.I,
)
_OPENEMS_TIMESTEP_RE = re.compile(
    rf"\btimestep\s*[:=]\s*({_INT_COMMA_STR})",
    re.I,
)
_OPENEMS_ITERATIONS_RE = re.compile(
    rf"\bfor\s+({_INT_COMMA_STR})\s+iterations\b",
    re.I,
)
_OPENEMS_ENERGY_PAIR_RE = re.compile(
    rf"\benergy\s*[:=]\s*~?\s*({_FLOAT_STR})\s*\(\s*({_FLOAT_STR})\s*dB\s*\)",
    re.I,
)
_OPENEMS_ENERGY_DB_RE = re.compile(
    rf"\benergy\s*[:=]\s*~?\s*({_FLOAT_STR})\s*dB\b",
    re.I,
)
_OPENEMS_ENERGY_LIN_RE = re.compile(
    rf"\benergy\s*[:=]\s*~?\s*({_FLOAT_STR})(?!\s*dB\b)",
    re.I,
)
_OPENEMS_ENERGY_NEG_INF_PAIR_RE = re.compile(
    rf"\benergy\s*[:=]\s*~?\s*({_FLOAT_STR})\s*\(\s*-\s*inf\s*dB\s*\)",
    re.I,
)
_OPENEMS_ENERGY_NEG_INF_DB_RE = re.compile(
    r"\benergy\s*[:=]\s*~?\s*-\s*inf\s*dB\b",
    re.I,
)
_OPENEMS_UNDERFLOW_DB_RE = re.compile(
    r"\(\s*-\s*inf\s*dB\s*\)|(?<=\s)-\s*inf\s*dB\b",
    re.I,
)
_OPENEMS_ENERGY_NONFINITE_RE = re.compile(
    r"\benergy\s*[:=]\s*~?\s*(?:[+-]?(?:nan|inf)|\(\s*[+-]?(?:nan|inf)\s*dB\s*\))",
    re.I,
)
_OPENEMS_MAX_ENERGY_RE = re.compile(
    rf"\bmax\.?\s+energy\s*[:=]\s*({_FLOAT_STR})",
    re.I,
)
_OPENEMS_END_CRITERIA_DB_RE = re.compile(
    rf"\bend[\s_-]*criteri(?:a|on)\s*[:=]?\s*(?:is\s*)?({_FLOAT_STR})\s*dB\b",
    re.I,
)
_OPENEMS_END_CRITERIA_LIN_RE = re.compile(
    rf"\bend[\s_-]*criteri(?:a|on)\s*[:=]\s*({_FLOAT_STR})(?!\s*dB\b)",
    re.I,
)
_OPENEMS_CRIT_REACHED_RE = re.compile(
    r"energy\s+(?:decay\s+)?criteri(?:a|on)\s+reached|"
    r"end[\s_-]*criteri(?:a|on)\s+reached",
    re.I,
)
_OPENEMS_MAX_TS_RE = re.compile(
    r"max\.?\s+number\s+of\s+timesteps\s+(?:was\s+)?reached|"
    r"maximum\s+number\s+of\s+timesteps|"
    r"max[\s_-]*timesteps\s+reached",
    re.I,
)
_OPENEMS_UNSTABLE_RE = re.compile(
    r"\bunstable\b|\bdiverg(?:ed|ence|ing)\b|\b(?:nan|inf)\b",
    re.I,
)
_OPENEMS_NONFINITE_TOKEN_RE = re.compile(r"\b(?:nan|inf)\b", re.I)

_CANDIDATE_KINDS = ("log", "report", "document", "design_run", "chunk")
_CANDIDATE_EXTS = ("log", "conv", "txt", "out")
_CANDIDATE_TERMS = (
    ".log",
    ".conv",
    "adaptive",
    "openems",
    "hfss",
    "fdtd",
    "converg",
    "timestep",
    "energy",
)


def _finite_float(raw: str | float | None) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    return val if math.isfinite(val) else None


def _parse_int_comma(raw: str | None) -> int | None:
    if not raw:
        return None
    cleaned = raw.replace(",", "").strip()
    if not cleaned.isdigit():
        return None
    try:
        return int(cleaned)
    except ValueError:
        return None


def _time_to_seconds(value: float, unit: str | None) -> float:
    if not unit:
        return value
    u = unit.lower()
    if u == "ms":
        return value / 1000.0
    if u in ("m", "min"):
        return value * 60.0
    if u == "h":
        return value * 3600.0
    return value


def _table_exists(store: Store, name: str) -> bool:
    row = store.conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (name,),
    ).fetchone()
    return row is not None


def _split_hfss_header_columns(line: str) -> list[str]:
    if "|" in line:
        return [c.strip().lower() for c in line.strip().strip("|").split("|")]
    if "\t" in line:
        return [c.strip().lower() for c in line.strip().split("\t") if c.strip()]
    if "," in line and line.count(",") >= 2:
        return [c.strip().lower() for c in line.strip().split(",") if c.strip()]
    return [c.strip().lower() for c in re.split(r"\s{2,}", line.strip()) if c.strip()]


def _infer_header_indices(cols: list[str]) -> tuple[int | None, int | None, int | None]:
    pass_idx: int | None = None
    tet_idx: int | None = None
    delta_idx: int | None = None
    for idx, col in enumerate(cols):
        if pass_idx is None and re.search(r"\bpass\b", col):
            pass_idx = idx
        elif tet_idx is None and re.search(r"tet(?:rahedra)?|solved\s+elements", col):
            tet_idx = idx
        elif delta_idx is None and re.search(r"max\.?\s*(?:mag\.?\s*)?delta\s*s|\bdelta\s*s\b", col):
            if "min" not in col:
                delta_idx = idx
    return pass_idx, tet_idx, delta_idx


def _parse_hfss_table_row(
    line: str,
    col_map: tuple[int | None, int | None, int | None] | None,
) -> dict[str, Any] | None:
    stripped = line.strip()
    if not stripped or _HFSS_SEP_LINE_RE.match(stripped):
        return None
    if "|" in stripped:
        cells = [c.strip() for c in stripped.strip("|").split("|")]
    elif "\t" in stripped:
        cells = [c.strip() for c in stripped.split("\t") if c.strip()]
    elif "," in stripped and not re.search(r"\d,\d{3}", stripped) and stripped.count(",") >= 2:
        cells = [c.strip() for c in stripped.split(",") if c.strip()]
    else:
        cells = stripped.split()

    if len(cells) < 2:
        return None

    # First try mapped header column indices when available.
    if col_map is not None:
        pass_idx, tet_idx, delta_idx = col_map
        if pass_idx is not None and pass_idx < len(cells):
            p_raw = cells[pass_idx]
            if re.fullmatch(r"\d+", p_raw):
                pass_num = int(p_raw)
                if 1 <= pass_num <= 500:
                    tet_val: int | None = None
                    if tet_idx is not None and tet_idx < len(cells):
                        tet_val = _parse_int_comma(cells[tet_idx])
                    delta_val: float | None = None
                    if delta_idx is not None and delta_idx < len(cells):
                        d_raw = cells[delta_idx]
                        if not _HFSS_NA_RE.match(d_raw):
                            delta_val = _finite_float(d_raw.replace(",", ""))
                    if tet_val is not None or delta_val is not None:
                        return {
                            "pass": pass_num,
                            "tetrahedra": tet_val,
                            "max_delta_s": delta_val,
                        }

    # Heuristic positional fallback for pipe/whitespace table rows:
    # <pass:int> <tet:int> [optional time/status] <max_delta_s:float|N/A>
    if not re.fullmatch(r"\d+", cells[0]):
        return None
    pass_num = int(cells[0])
    if not (1 <= pass_num <= 500):
        return None

    tet_val = _parse_int_comma(cells[1])
    if tet_val is None or tet_val < 10:
        return None

    delta_val = None
    for cell in cells[2:]:
        if _HFSS_TIME_COL_RE.match(cell) or _HFSS_DURATION_UNIT_RE.match(cell):
            continue
        if cell.lower() in ("yes", "no", "true", "false", "solved", "converged", "failed", "ok"):
            continue
        if _HFSS_NA_RE.match(cell):
            break
        num = _finite_float(cell.replace(",", ""))
        if num is not None and 0.0 <= num <= 10.0:
            delta_val = num
            break

    return {
        "pass": pass_num,
        "tetrahedra": tet_val,
        "max_delta_s": delta_val,
    }


def parse_hfss_adaptive_passes(text: str) -> dict[str, Any]:
    """Parse Ansys HFSS adaptive pass convergence logs/tables.

    Returns a JSON-safe summary dictionary marked as derived telemetry.
    """
    src = text or ""
    lines = src.splitlines()

    passes_by_num: dict[int, dict[str, Any]] = {}
    target_delta_s: float | None = None
    standalone_delta_s: float | None = None
    col_map: tuple[int | None, int | None, int | None] | None = None
    in_table = False

    for line in lines:
        stripped = line.strip()
        if not stripped:
            if in_table:
                in_table = False
            continue

        # Target Delta S criterion (skip pass-specific lines).
        if not _HFSS_SUMMARY_PASS_RE.search(stripped):
            m_target = _HFSS_TARGET_RE.search(stripped)
            if m_target:
                val = _finite_float(m_target.group(1))
                if val is not None and val >= 0.0:
                    target_delta_s = val

        # Detect table header line.
        if _HFSS_HEADER_RE.search(stripped) and not re.search(r"[:=]\s*\d", stripped):
            cols = _split_hfss_header_columns(stripped)
            inferred = _infer_header_indices(cols)
            if inferred[0] is not None and (inferred[1] is not None or inferred[2] is not None):
                col_map = inferred
                in_table = True
                continue

        if _HFSS_SEP_LINE_RE.match(stripped):
            continue

        # Single-pass summary line: "Adaptive Pass 4 ... Max Mag. Delta S = 0.0182"
        m_sum = _HFSS_SUMMARY_PASS_RE.search(stripped)
        if m_sum and ("=" in stripped or ":" in stripped):
            pass_num = int(m_sum.group(1))
            tail = m_sum.group(2)
            m_tet = _HFSS_KV_TET_RE.search(tail)
            m_del = _HFSS_KV_DELTA_RE.search(tail)
            tet_val = _parse_int_comma(m_tet.group(1)) if m_tet else None
            delta_val = _finite_float(m_del.group(1)) if m_del else None
            if 1 <= pass_num <= 500 and (tet_val is not None or delta_val is not None):
                entry = passes_by_num.setdefault(
                    pass_num,
                    {"pass": pass_num, "tetrahedra": None, "max_delta_s": None},
                )
                if tet_val is not None:
                    entry["tetrahedra"] = tet_val
                if delta_val is not None:
                    entry["max_delta_s"] = delta_val
                continue

        # Tabular row inside header-introduced table (or pipe-delimited table row).
        if in_table or ("|" in stripped and stripped.count("|") >= 2):
            parsed_row = _parse_hfss_table_row(stripped, col_map if in_table else None)
            if parsed_row is not None:
                pnum = parsed_row["pass"]
                entry = passes_by_num.setdefault(
                    pnum,
                    {"pass": pnum, "tetrahedra": None, "max_delta_s": None},
                )
                if parsed_row["tetrahedra"] is not None:
                    entry["tetrahedra"] = parsed_row["tetrahedra"]
                if parsed_row["max_delta_s"] is not None:
                    entry["max_delta_s"] = parsed_row["max_delta_s"]
                continue

        # Standalone "Max Mag. Delta S = 0.0085" (skip target/maximum criteria lines).
        if not _HFSS_TARGET_RE.search(stripped):
            m_sd = _HFSS_STANDALONE_DELTA_RE.search(stripped)
            if m_sd and not re.search(r"\b(?:target|criteria|criterion)\b", stripped, re.I):
                val = _finite_float(m_sd.group(1))
                if val is not None and val >= 0.0:
                    standalone_delta_s = val

    passes = [passes_by_num[k] for k in sorted(passes_by_num)]
    delta_series = [p["max_delta_s"] for p in passes if p["max_delta_s"] is not None]
    tet_series = [p["tetrahedra"] for p in passes if p["tetrahedra"] is not None and p["tetrahedra"] > 0]

    final_delta_s = delta_series[-1] if delta_series else standalone_delta_s
    final_tetrahedra = tet_series[-1] if tet_series else None

    mesh_growth_ratio: float | None = None
    if len(tet_series) >= 2 and tet_series[0] > 0:
        mesh_growth_ratio = round(tet_series[-1] / tet_series[0], 4)

    has_hfss_hint = bool(_HFSS_HINT_RE.search(src))
    explicit_neg = bool(_HFSS_CONV_NEG_RE.search(src))
    max_passes_reached = bool(_HFSS_MAX_PASSES_RE.search(src))
    diverged = bool(_HFSS_DIVERGED_RE.search(src)) and has_hfss_hint
    explicit_pos = bool(_HFSS_CONV_POS_RE.search(src)) and (has_hfss_hint or bool(passes) or final_delta_s is not None)

    converged: bool | None = None
    # Negative explicit cues take precedence (HFSS can print "Normal completion" after max passes).
    if explicit_neg or diverged:
        converged = False
    elif explicit_pos:
        converged = True
    elif final_delta_s is not None and target_delta_s is not None:
        converged = final_delta_s <= target_delta_s

    stalled = False
    if len(delta_series) >= 3:
        d1, d2, d3 = delta_series[-3], delta_series[-2], delta_series[-1]
        above_target = True if target_delta_s is None else (d3 > target_delta_s)
        if above_target and converged is not True and d3 > 0.0:
            total_flat_or_rising = d1 > 0.0 and (d3 >= d1 * 0.90)
            two_step_stall = (d2 >= d1 * 0.95) and (d3 >= d2 * 0.95)
            stalled = bool(total_flat_or_rising or two_step_stall)

    flags: list[str] = []
    if converged is False or (stalled and converged is not True):
        flags.append("mesh_non_convergence")
    if stalled:
        flags.append("delta_s_stalled")
    if max_passes_reached:
        flags.append("max_passes_reached")
    if diverged:
        flags.append("hfss_diverged")
    if mesh_growth_ratio is not None and mesh_growth_ratio >= 5.0:
        flags.append("high_mesh_growth")

    has_convergence_data = bool(
        passes
        or target_delta_s is not None
        or final_delta_s is not None
        or explicit_neg
        or max_passes_reached
        or diverged
        or (explicit_pos and has_hfss_hint)
    )

    return {
        "passes": passes,
        "target_delta_s": target_delta_s,
        "final_delta_s": final_delta_s,
        "final_tetrahedra": final_tetrahedra,
        "converged": converged,
        "mesh_growth_ratio": mesh_growth_ratio,
        "stalled": stalled,
        "flags": sorted(set(flags)),
        "has_convergence_data": has_convergence_data,
        "is_health_verdict": False,
        "derived": True,
        "not_a_solver_result": True,
    }


def parse_openems_energy_decay(text: str) -> dict[str, Any]:
    """Parse openEMS FDTD energy-decay stdout/log lines.

    Returns a JSON-safe summary dictionary marked as derived telemetry.
    """
    src = text or ""
    lines = src.splitlines()

    samples: list[dict[str, Any]] = []
    end_criteria_db: float | None = None
    max_energy_linear: float | None = None
    has_non_finite_energy = False
    explicit_crit_reached = False
    max_timesteps_reached = False
    explicit_unstable = False

    # Pass 1: extract global criteria & peak energy if present.
    for line in lines:
        m_max_e = _OPENEMS_MAX_ENERGY_RE.search(line)
        if m_max_e:
            val = _finite_float(m_max_e.group(1))
            if val is not None and val > 0.0:
                max_energy_linear = val

        m_ec_db = _OPENEMS_END_CRITERIA_DB_RE.search(line)
        if m_ec_db:
            val = _finite_float(m_ec_db.group(1))
            if val is not None:
                end_criteria_db = round(val, 4)
        else:
            m_ec_lin = _OPENEMS_END_CRITERIA_LIN_RE.search(line)
            if m_ec_lin:
                val = _finite_float(m_ec_lin.group(1))
                if val is not None and val > 0.0:
                    end_criteria_db = round(10.0 * math.log10(val), 4)

        if _OPENEMS_CRIT_REACHED_RE.search(line):
            explicit_crit_reached = True
        if _OPENEMS_MAX_TS_RE.search(line):
            max_timesteps_reached = True
        if _OPENEMS_UNSTABLE_RE.search(line):
            # Only set explicit_unstable when paired with openEMS/FDTD/energy context.
            if re.search(r"\b(?:unstable|diverg(?:ed|ence|ing))\b", line, re.I):
                explicit_unstable = True
            elif _OPENEMS_NONFINITE_TOKEN_RE.search(
                _OPENEMS_UNDERFLOW_DB_RE.sub("", line)
            ) and re.search(
                r"energy|timestep|fdtd|openems|field|voltage|current|simulation",
                line,
                re.I,
            ):
                has_non_finite_energy = True

    # Pass 2: extract energy samples.
    for line in lines:
        if _OPENEMS_MAX_ENERGY_RE.search(line) and not re.search(r"\btimestep\b", line, re.I):
            continue

        timestep: int | None = None
        m_ts = _OPENEMS_TIMESTEP_RE.search(line)
        if m_ts:
            timestep = _parse_int_comma(m_ts.group(1))
        else:
            m_it = _OPENEMS_ITERATIONS_RE.search(line)
            if m_it:
                timestep = _parse_int_comma(m_it.group(1))

        time_s: float | None = None
        m_tp = _OPENEMS_TIME_PREFIX_RE.search(line)
        if m_tp:
            tv = _finite_float(m_tp.group(1))
            if tv is not None:
                time_s = round(_time_to_seconds(tv, m_tp.group(2)), 4)
        else:
            m_it_t = _OPENEMS_ITER_TIME_RE.search(line)
            if m_it_t:
                tv = _finite_float(m_it_t.group(1))
                if tv is not None:
                    time_s = round(_time_to_seconds(tv, m_it_t.group(2)), 4)

        m_neg_inf_pair = _OPENEMS_ENERGY_NEG_INF_PAIR_RE.search(line)
        if m_neg_inf_pair:
            lin_val = _finite_float(m_neg_inf_pair.group(1))
            if lin_val is None or lin_val < 0.0:
                has_non_finite_energy = True
                samples.append({
                    "timestep": timestep,
                    "time_s": time_s,
                    "energy_db": None,
                    "energy_linear": None,
                })
            else:
                # Zero-energy 10*log10(0) = -inf dB underflow (e.g. timestep 0).
                samples.append({
                    "timestep": timestep,
                    "time_s": time_s,
                    "energy_db": None,
                    "energy_linear": lin_val,
                })
            continue

        if _OPENEMS_ENERGY_NEG_INF_DB_RE.search(line):
            samples.append({
                "timestep": timestep,
                "time_s": time_s,
                "energy_db": None,
                "energy_linear": None,
            })
            continue

        if _OPENEMS_ENERGY_NONFINITE_RE.search(line):
            has_non_finite_energy = True
            samples.append({
                "timestep": timestep,
                "time_s": time_s,
                "energy_db": None,
                "energy_linear": None,
            })
            continue

        energy_db: float | None = None
        energy_linear: float | None = None
        matched_energy = False

        m_pair = _OPENEMS_ENERGY_PAIR_RE.search(line)
        if m_pair:
            energy_linear = _finite_float(m_pair.group(1))
            energy_db = _finite_float(m_pair.group(2))
            matched_energy = True
        else:
            m_db = _OPENEMS_ENERGY_DB_RE.search(line)
            if m_db:
                energy_db = _finite_float(m_db.group(1))
                matched_energy = True
            else:
                m_lin = _OPENEMS_ENERGY_LIN_RE.search(line)
                if m_lin:
                    energy_linear = _finite_float(m_lin.group(1))
                    if energy_linear is not None and energy_linear > 0.0:
                        if max_energy_linear is not None and max_energy_linear > 0.0:
                            energy_db = round(10.0 * math.log10(energy_linear / max_energy_linear), 4)
                        elif energy_linear <= 10.0:
                            energy_db = round(10.0 * math.log10(energy_linear), 4)
                    matched_energy = True

        if matched_energy:
            samples.append({
                "timestep": timestep,
                "time_s": time_s,
                "energy_db": energy_db,
                "energy_linear": energy_linear,
            })

    finite_db_samples = [s for s in samples if s["energy_db"] is not None]
    db_values = [float(s["energy_db"]) for s in finite_db_samples]

    min_energy_db = min(db_values) if db_values else None
    final_energy_db = db_values[-1] if db_values else None

    decay_rate_db_per_1k_steps: float | None = None
    stepped_samples = [
        s for s in finite_db_samples if s["timestep"] is not None
    ]
    if len(stepped_samples) >= 2:
        first_s = stepped_samples[0]
        last_s = stepped_samples[-1]
        dt_steps = int(last_s["timestep"]) - int(first_s["timestep"])
        if dt_steps > 0:
            slope = (float(last_s["energy_db"]) - float(first_s["energy_db"])) / (dt_steps / 1000.0)
            if math.isfinite(slope):
                decay_rate_db_per_1k_steps = round(slope, 4)

    energy_surge = False
    if min_energy_db is not None and final_energy_db is not None:
        if final_energy_db - min_energy_db > 6.0:
            energy_surge = True
    if len(db_values) >= 2:
        max_step_jump = max(db_values[i] - db_values[i - 1] for i in range(1, len(db_values)))
        if max_step_jump > 10.0:
            energy_surge = True

    has_openems_hint = bool(_OPENEMS_HINT_RE.search(src))
    diverged = bool(
        has_non_finite_energy
        or (explicit_unstable and (has_openems_hint or bool(samples)))
        or energy_surge
    )

    # Energy trapped heuristic: stays elevated with flat/positive tail or max timesteps hit.
    energy_trapped = False
    if not diverged and final_energy_db is not None:
        trap_threshold_db = (end_criteria_db + 3.0) if end_criteria_db is not None else -30.0
        if final_energy_db > trap_threshold_db:
            tail_flat_or_rising = False
            if decay_rate_db_per_1k_steps is not None and decay_rate_db_per_1k_steps >= -0.5:
                tail_flat_or_rising = True
            elif len(db_values) >= 3 and (db_values[-1] - db_values[-3]) > -1.5:
                tail_flat_or_rising = True
            if max_timesteps_reached or tail_flat_or_rising:
                energy_trapped = True

    converged: bool | None = None
    if diverged:
        converged = False
    elif explicit_crit_reached:
        converged = True
    elif max_timesteps_reached:
        converged = False
    elif final_energy_db is not None and end_criteria_db is not None:
        converged = final_energy_db <= end_criteria_db

    flags: list[str] = []
    if diverged:
        flags.append("fdtd_diverged")
    if energy_trapped:
        flags.append("fdtd_energy_trapped")
    if max_timesteps_reached:
        flags.append("fdtd_max_timesteps_reached")

    has_convergence_data = bool(
        samples
        or end_criteria_db is not None
        or explicit_crit_reached
        or max_timesteps_reached
        or has_non_finite_energy
        or (explicit_unstable and has_openems_hint)
    )

    return {
        "samples": samples,
        "min_energy_db": min_energy_db,
        "final_energy_db": final_energy_db,
        "decay_rate_db_per_1k_steps": decay_rate_db_per_1k_steps,
        "end_criteria_db": end_criteria_db,
        "converged": converged,
        "energy_trapped": energy_trapped,
        "diverged": diverged,
        "flags": sorted(set(flags)),
        "has_convergence_data": has_convergence_data,
        "is_health_verdict": False,
        "derived": True,
        "not_a_solver_result": True,
    }


def parse_solver_convergence(text: str, *, solver: str = "auto") -> dict[str, Any]:
    """Auto-detect solver format (or run requested parser) and return unified telemetry."""
    req = (solver or "auto").strip().lower()
    if req not in ("auto", "hfss", "openems"):
        raise ValueError(f"Unsupported solver mode: {solver!r}")

    hfss_res: dict[str, Any] | None = None
    openems_res: dict[str, Any] | None = None

    if req in ("auto", "hfss"):
        hfss_res = parse_hfss_adaptive_passes(text)
    if req in ("auto", "openems"):
        openems_res = parse_openems_energy_decay(text)

    has_hfss = bool(hfss_res and hfss_res["has_convergence_data"])
    has_openems = bool(openems_res and openems_res["has_convergence_data"])

    if req == "hfss":
        solver_detected = "hfss" if has_hfss else "unknown"
        has_data = has_hfss
        converged = hfss_res["converged"] if (hfss_res and has_hfss) else None
        flags = list(hfss_res["flags"]) if (hfss_res and has_hfss) else []
    elif req == "openems":
        solver_detected = "openems" if has_openems else "unknown"
        has_data = has_openems
        converged = openems_res["converged"] if (openems_res and has_openems) else None
        flags = list(openems_res["flags"]) if (openems_res and has_openems) else []
    else:
        if has_hfss and has_openems:
            solver_detected = "both"
            has_data = True
            h_conv = hfss_res["converged"] if hfss_res else None
            o_conv = openems_res["converged"] if openems_res else None
            if h_conv is False or o_conv is False:
                converged = False
            elif h_conv is True and o_conv is True:
                converged = True
            else:
                converged = None
            flags = sorted(
                set((hfss_res["flags"] if hfss_res else []) + (openems_res["flags"] if openems_res else []))
            )
        elif has_hfss and hfss_res is not None:
            solver_detected = "hfss"
            has_data = True
            converged = hfss_res["converged"]
            flags = list(hfss_res["flags"])
        elif has_openems and openems_res is not None:
            solver_detected = "openems"
            has_data = True
            converged = openems_res["converged"]
            flags = list(openems_res["flags"])
        else:
            solver_detected = "unknown"
            has_data = False
            converged = None
            flags = []

    return {
        "solver_detected": solver_detected,
        "has_convergence_data": has_data,
        "converged": converged,
        "flags": flags,
        "hfss": hfss_res,
        "openems": openems_res,
        "is_health_verdict": False,
        "derived": True,
        "not_a_solver_result": True,
    }


def analyze_library_convergence(
    store: Store,
    *,
    limit: int = 200,
    solver: str = "auto",
) -> dict[str, Any]:
    """Scan candidate assets in a Store and summarize parsed convergence telemetry."""
    req_solver = (solver or "auto").strip().lower()
    if req_solver not in ("auto", "hfss", "openems"):
        raise ValueError(f"Unsupported solver mode: {solver!r}")
    max_rows = max(1, int(limit))
    empty_result: dict[str, Any] = {
        "total_candidates_scanned": 0,
        "total_parsed": 0,
        "converged_count": 0,
        "non_converged_count": 0,
        "unknown_convergence_count": 0,
        "energy_trapped_count": 0,
        "diverged_count": 0,
        "flag_counts": {},
        "records": [],
        "is_health_verdict": False,
        "derived": True,
        "not_a_solver_result": True,
    }
    if not _table_exists(store, "assets"):
        return empty_result

    has_files = _table_exists(store, "file_assets") and _table_exists(store, "files")
    kind_placeholders = ",".join("?" for _ in _CANDIDATE_KINDS)
    ext_placeholders = ",".join("?" for _ in _CANDIDATE_EXTS)

    term_clauses: list[str] = []
    params: list[Any] = list(_CANDIDATE_KINDS)

    if has_files:
        params.extend(_CANDIDATE_EXTS)
        for term in _CANDIDATE_TERMS:
            pattern = f"%{term}%"
            term_clauses.append("lower(coalesce(a.title, '')) LIKE ?")
            params.append(pattern)
            term_clauses.append("lower(coalesce(f.rel_path, '')) LIKE ?")
            params.append(pattern)
        sql = (
            "SELECT a.asset_id, a.title, a.text, coalesce(f.rel_path, '') AS rel_path "
            "FROM assets a "
            "LEFT JOIN file_assets fa ON fa.asset_id = a.asset_id "
            "LEFT JOIN files f ON f.file_id = fa.file_id "
            "WHERE trim(coalesce(a.text, '')) != '' "
            "  AND coalesce(f.status, '') != 'missing' "
            f"  AND (lower(coalesce(a.kind, '')) IN ({kind_placeholders}) "
            f"       OR ltrim(lower(coalesce(f.ext, '')), '.') IN ({ext_placeholders}) "
            f"       OR {' OR '.join(term_clauses)}) "
            "GROUP BY a.asset_id "
            "ORDER BY a.asset_id "
            "LIMIT ?"
        )
    else:
        for term in _CANDIDATE_TERMS:
            term_clauses.append("lower(coalesce(a.title, '')) LIKE ?")
            params.append(f"%{term}%")
        sql = (
            "SELECT a.asset_id, a.title, a.text, '' AS rel_path "
            "FROM assets a "
            "WHERE trim(coalesce(a.text, '')) != '' "
            f"  AND (lower(coalesce(a.kind, '')) IN ({kind_placeholders}) "
            f"       OR {' OR '.join(term_clauses)}) "
            "ORDER BY a.asset_id "
            "LIMIT ?"
        )

    from .nda import nda_asset_ids

    nda_blocked = nda_asset_ids(store)
    if nda_blocked:
        blocked_ids = sorted(nda_blocked)
        clauses = []
        block_params: list[Any] = []
        for start in range(0, len(blocked_ids), 400):
            chunk = blocked_ids[start : start + 400]
            marks = ",".join("?" * len(chunk))
            clauses.append(f"a.asset_id NOT IN ({marks})")
            block_params.extend(chunk)
        sql = sql.replace("ORDER BY a.asset_id ", f"AND {' AND '.join(clauses)} ORDER BY a.asset_id ")
        params.extend(block_params)
    params.append(max_rows)
    rows = store.conn.execute(sql, params).fetchall()

    records: list[dict[str, Any]] = []
    flag_counter: Counter[str] = Counter()
    converged_count = 0
    non_converged_count = 0
    unknown_count = 0
    energy_trapped_count = 0
    diverged_count = 0

    for row in rows:
        asset_id = str(row[0] or "")
        title = str(row[1] or "")
        text = str(row[2] or "")
        rel_path = str(row[3] or "")

        parsed = parse_solver_convergence(text, solver=req_solver)
        if not parsed["has_convergence_data"]:
            continue

        conv = parsed["converged"]
        if conv is True:
            converged_count += 1
        elif conv is False:
            non_converged_count += 1
        else:
            unknown_count += 1

        flags = list(parsed["flags"])
        for flag in flags:
            flag_counter[flag] += 1
        if "fdtd_energy_trapped" in flags:
            energy_trapped_count += 1
        if "fdtd_diverged" in flags or "hfss_diverged" in flags:
            diverged_count += 1

        hfss_part = parsed["hfss"]
        openems_part = parsed["openems"]
        records.append({
            "asset_id": asset_id,
            "title": title,
            "rel_path": rel_path,
            "solver_detected": parsed["solver_detected"],
            "converged": conv,
            "final_delta_s": hfss_part["final_delta_s"] if hfss_part else None,
            "final_energy_db": openems_part["final_energy_db"] if openems_part else None,
            "flags": flags,
            "is_health_verdict": False,
            "derived": True,
            "not_a_solver_result": True,
        })

    return {
        "total_candidates_scanned": len(rows),
        "total_parsed": len(records),
        "converged_count": converged_count,
        "non_converged_count": non_converged_count,
        "unknown_convergence_count": unknown_count,
        "energy_trapped_count": energy_trapped_count,
        "diverged_count": diverged_count,
        "flag_counts": dict(sorted(flag_counter.items())),
        "records": records,
        "is_health_verdict": False,
        "derived": True,
        "not_a_solver_result": True,
    }
