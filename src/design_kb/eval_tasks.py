"""A design-assist task set: the tools an engineer calls, scored end to end.

A retrieval set measures search. But the tools an engineer actually calls —
find a design by metric, diagnose a symptom, export a prior, compare runs —
have their own answers, and this is their regression benchmark:

    - id: find-branchline-at-2g4
      tool: find_designs_by_spec
      inputs: {band_ghz: [2.3, 2.5], s11_max_db: -15}
      expect:
        min_matches: 1
        template_family: branchline_coupler
        fields_present: [params.series_w_mm]
        numeric_bounds: {params.series_w_mm: [1.0, 3.0]}

Five tools are covered, by the same names as their service functions:
``find_designs_by_spec``, ``diagnose_design_issue``, ``export_prior_spec``,
``prior_bounds``, ``compare_design_assets``. A task names the tool, its
``inputs`` (exactly the keyword arguments the service function takes), and
what a good answer must contain:

- ``min_matches`` — at least this many matches (hits, points, entries:
  whatever the tool's own count is called);
- ``template_family`` — the answer names this template family;
- ``fields_present`` — each dotted path (``params.arm_len_mm``) exists
  somewhere in the answer and is not null;
- ``numeric_bounds`` — some number found at the path lies within
  ``[low, high]``;
- ``bounds_contain`` — some recorded value at the first path lies within the
  ``{low, high}`` span found at the second (a prior's ``low`` must not
  exclude what was actually built);
- ``bounds_method`` / ``fallback`` — the bounds say which method produced
  them, and whether they fell back to outer bounds (too few or too scattered
  points): the answer must carry its warning;
- ``notes_contain`` / ``notes_free_of`` — a warning text the answer's notes
  must or must not carry.

Wherever an answer carries ``citations`` (each with ``asset_id`` and
``quote``), every one is verified with ``verify_answer_citations`` and all of
them must verify for the task to pass; the counts are reported.

    dkb eval --tasks tasks.yaml

prints one pass/fail line per task and the summary (``tasks``, ``passed``,
``recall``, ``citations_verified``, ``citations_total``), exiting 1 when any
task failed. The same format works for a private set written against a real
library.
"""

from __future__ import annotations

import math
import time
from pathlib import Path
from typing import Any

import yaml

from .store import Store

_TOOLS = (
    "find_designs_by_spec", "diagnose_design_issue",
    "export_prior_spec", "prior_bounds", "compare_design_assets",
    "worked_case", "acceleration_plan", "nearest_eval", "waveform_search",
    "search_assets", "context_pack", "compare_parts", "wave_fingerprint",
)

# Keys whose values echo caller-supplied request parameters and must never
# satisfy answer expectations (anti-false-positive guard).
_ECHO_WRAPPER_KEYS = frozenset({"query", "request", "inputs", "filters", "target_bounds", "specs", "facets"})
_SPEC_ECHO_KEYS = frozenset({"template", "template_family", "band", "substrate", "real_solver_only", "allow_fake"})
_NEGATIVE_SECTIONS = frozenset({"anti_patterns", "caution_zones", "excluded", "excluded_sources"})


def load_tasks(path: Path) -> list[dict[str, Any]]:
    """Read a task set: a YAML list of tasks, or a mapping with a ``tasks`` list."""
    from .textutil import read_text_auto

    data = yaml.safe_load(read_text_auto(Path(path)))
    items = data.get("tasks") if isinstance(data, dict) else data
    if not isinstance(items, list):
        raise ValueError("a task set is a YAML list of tasks (or a mapping with a tasks list)")
    tasks = []
    for number, item in enumerate(items, start=1):
        if not isinstance(item, dict) or not item.get("tool"):
            raise ValueError(f"task {number} needs a tool")
        if item["tool"] not in _TOOLS:
            raise ValueError(f"task {number}: unknown tool {item['tool']!r}; expected one of: {', '.join(_TOOLS)}")
        tasks.append({
            "number": number,
            "id": str(item.get("id") or f"task-{number}"),
            "tool": item["tool"],
            "query_class": str(item.get("query_class") or item.get("class") or "default").strip() or "default",
            "inputs": item.get("inputs") or {},
            "expect": item.get("expect") or {},
        })
    return tasks


def run_tasks(
    store: Store,
    tasks: list[dict[str, Any]],
    *,
    encoder: Any = None,
    reranker: Any = None,
    expand: bool = True,
    extra_synonyms: tuple[tuple[str, ...], ...] = (),
) -> dict[str, Any]:
    """Call every task's tool and check its expectations. One pass/fail line per task.

    ``recall`` is the share of tasks that passed; ``citations_verified`` and
    ``citations_total`` count the answer citations checked across all tasks.
    """
    results = [run_task(store, task, encoder=encoder, reranker=reranker, expand=expand,
                        extra_synonyms=extra_synonyms) for task in tasks]
    passed = sum(1 for item in results if item["status"] == "passed")
    by_query_class: dict[str, dict[str, Any]] = {}
    for cname in sorted({str(item.get("query_class") or "default") for item in results}):
        subset = [item for item in results if str(item.get("query_class") or "default") == cname]
        sub_passed = sum(1 for item in subset if item["status"] == "passed")
        by_query_class[cname] = {
            "tasks": len(subset),
            "passed": sub_passed,
            "recall": round(sub_passed / len(subset), 4) if subset else None,
        }
    return {
        "tasks": len(results),
        "passed": passed,
        "recall": round(passed / len(results), 4) if results else None,
        "by_query_class": by_query_class,
        "citations_verified": sum(item["citations_verified"] for item in results),
        "citations_total": sum(item["citations_total"] for item in results),
        "results": results,
    }


def run_task(
    store: Store,
    task: dict[str, Any],
    *,
    encoder: Any = None,
    reranker: Any = None,
    expand: bool = True,
    extra_synonyms: tuple[tuple[str, ...], ...] = (),
) -> dict[str, Any]:
    """One task: call the tool with the given inputs, verify its citations, check every expectation."""
    from . import service

    tool, inputs = task["tool"], dict(task.get("inputs") or {})
    started = time.perf_counter()
    try:
        outcome = _call(store, tool, inputs, encoder=encoder, reranker=reranker,
                        expand=expand, extra_synonyms=extra_synonyms)
    except (TypeError, ValueError) as exc:
        # A task naming an input the tool does not take is a broken task, not a crash.
        return {"number": task["number"], "id": task["id"], "tool": tool, "status": "failed",
                "checks_failed": [f"call failed: {exc}"], "citations_verified": 0, "citations_total": 0, "ms": 0.0}
    elapsed_ms = (time.perf_counter() - started) * 1000.0

    citations = outcome.get("citations") if isinstance(outcome, dict) else None
    verified, total = 0, 0
    checks: list[str] = []
    if isinstance(citations, list) and citations:
        quote_citations = [c for c in citations if isinstance(c, dict) and "quote" in c]
        ref_citations = [c for c in citations if isinstance(c, dict) and "quote" not in c]
        bad_entries = [c for c in citations if not isinstance(c, dict)]
        echoed_strings = _echoed_strings(inputs)
        if quote_citations:
            verdict = service.verify_answer_citations(store, quote_citations)
            for item in verdict.get("items", ()):
                total += 1
                q_norm = " ".join(str(item.get("quote") or "").split()).casefold()
                if item.get("ok") and q_norm and q_norm in echoed_strings:
                    checks.append(f"citation quote echoes input parameter {item.get('quote')!r}")
                elif item.get("ok"):
                    verified += 1
            failed_quotes = total - verified
            if failed_quotes and not any("echoes input" in c for c in checks):
                checks.append(f"{failed_quotes} of {total} citations did not verify")
        if ref_citations:
            missing_refs = 0
            for entry in ref_citations:
                total += 1
                aid = str(entry.get("asset_id") or "").strip()
                if aid and service.get_asset_or_note(store, aid) is not None:
                    verified += 1
                else:
                    missing_refs += 1
            if missing_refs:
                checks.append(f"{missing_refs} of {len(ref_citations)} citation references do not exist")
        if bad_entries:
            total += len(bad_entries)
            checks.append(f"{len(bad_entries)} citation entries are malformed")
    checks.extend(_failed_checks(outcome, task.get("expect") or {}, inputs=inputs))
    ms_out = round(elapsed_ms, 2) if math.isfinite(elapsed_ms) else 0.0
    q_class = str(task.get("query_class") or task.get("class") or "default").strip() or "default"
    return {"number": task["number"], "id": task["id"], "tool": tool, "query_class": q_class,
            "status": "failed" if checks else "passed", "checks_failed": checks,
            "citations_verified": verified, "citations_total": total, "ms": ms_out}


def _call(store: Store, tool: str, inputs: dict[str, Any], **shared: Any) -> dict[str, Any]:
    from . import service

    if tool == "compare_design_assets" and "asset_ids" not in inputs and "asset_ids_from" in inputs:
        spec = inputs.pop("asset_ids_from")  # ``inputs`` is the runner's own copy, popping it is safe
        inputs = {**inputs, "asset_ids": _resolve_ids(store, spec)}
    if tool in ("diagnose_design_issue", "search_assets", "context_pack"):
        merged = {**shared, **inputs}
        if tool == "context_pack":
            merged.pop("expand", None)
            merged.pop("extra_synonyms", None)
        inputs = merged
    if tool == "context_pack":
        from .context import context_pack as fn

        outcome = fn(store, **inputs)
    elif tool == "compare_parts":
        from .datasheet_compare import compare_parts as fn

        outcome = fn(store, **inputs)
    else:
        function = getattr(service, tool)
        outcome = function(store, **inputs)
    if not isinstance(outcome, dict):
        raise ValueError(f"{tool} did not answer with a report")
    return outcome


def _resolve_ids(store: Store, spec: dict[str, Any]) -> list[str]:
    """Find the assets a compare task speaks of: a small search, so a task set need not pin hash ids."""
    from .search import SearchQuery, hybrid_search

    hits, _total = hybrid_search(store, SearchQuery(
        text=spec.get("text"), kinds=list(spec.get("kinds") or []), limit=int(spec.get("limit") or 5),
    ), mode="word")
    return [hit["asset_id"] for hit in hits]


def _echoed_strings(inputs: dict[str, Any]) -> set[str]:
    """Collect normalized string forms of caller inputs (excluding short generic tokens)."""
    found: set[str] = set()

    def walk(value: Any) -> None:
        if isinstance(value, str):
            norm = " ".join(value.split()).casefold()
            if len(norm) >= 4:
                found.add(norm)
        elif isinstance(value, dict):
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(inputs)
    return found


def _strip_echoed_inputs(outcome: dict[str, Any], inputs: dict[str, Any] | None) -> dict[str, Any]:
    """Return a shallowly filtered copy of ``outcome`` with echoed input sections removed."""
    cleaned: dict[str, Any] = {}
    inp = inputs or {}
    for key, value in outcome.items():
        if key in _ECHO_WRAPPER_KEYS:
            continue
        if key == "spec" and isinstance(value, dict):
            cleaned[key] = {
                sk: sv for sk, sv in value.items() if sk not in _SPEC_ECHO_KEYS
            }
            continue
        if key in ("template", "template_family", "band", "substrate", "real_solver_only", "allow_fake") and key in inp:
            if value == inp[key] or (inp[key] is None and value == ""):
                continue
        cleaned[key] = value
    return cleaned


def _failed_checks(
    outcome: dict[str, Any],
    expect: dict[str, Any],
    *,
    inputs: dict[str, Any] | None = None,
) -> list[str]:
    """Every expectation the answer does not meet, each as one readable sentence."""
    failed: list[str] = []
    answer = _strip_echoed_inputs(outcome, inputs)
    if "min_matches" in expect:
        if _match_count(outcome) < int(expect["min_matches"]):
            failed.append(f"found {_match_count(outcome)} match(es), wanted at least {expect['min_matches']}")
    if "template_family" in expect:
        named = _families_named(answer)
        if str(expect["template_family"]) not in named:
            failed.append(f"no mention of template family {expect['template_family']!r} (named: {sorted(named)})")
    for path in expect.get("fields_present") or []:
        if not _collect(answer, _parts(path)):
            failed.append(f"no field at {path}")
    for path, span in (expect.get("numeric_bounds") or {}).items():
        if (
            not isinstance(span, (list, tuple))
            or len(span) != 2
            or not (_num(span[0]) and _num(span[1]))
        ):
            failed.append(f"invalid numeric_bounds span for {path}: {span!r}")
            continue
        lo, hi = float(span[0]), float(span[1])
        values = _numbers(answer, _parts(path))
        if not any(lo <= value <= hi for value in values):
            failed.append(f"no value at {path} within [{span[0]}, {span[1]}] (found {values[:5]})")
    for value_path, bounds_path in (expect.get("bounds_contain") or {}).items():
        span = _collect(answer, _parts(bounds_path))
        low = min((float(item["low"]) for item in span if isinstance(item, dict) and _num(item.get("low"))
                   and _num(item.get("high"))), default=None)
        high = max((float(item["high"]) for item in span if isinstance(item, dict) and _num(item.get("low"))
                    and _num(item.get("high"))), default=None)
        values = _numbers(answer, _parts(value_path))
        if (
            low is None
            or high is None
            or not (math.isfinite(low) and math.isfinite(high))
            or not any(low <= value <= high for value in values)
        ):
            failed.append(f"no value at {value_path} within the bounds at {bounds_path}")
    if "bounds_method" in expect and _meta(outcome).get("method") != expect["bounds_method"]:
        failed.append(f"bounds method is {_meta(outcome).get('method')!r}, wanted {expect['bounds_method']!r}")
    if "fallback" in expect:
        from .config import _coerce_bool

        expected_fb = _coerce_bool("expect.fallback", expect["fallback"])
        actual_fb_raw = _meta(outcome).get("fallback", False)
        actual_fb = False if actual_fb_raw is None else _coerce_bool("bounds_meta.fallback", actual_fb_raw)
        if actual_fb is not expected_fb:
            state = "fell back" if actual_fb else "did not fall back"
            failed.append(f"bounds {state}, wanted fallback={expected_fb}")
    notes = [str(note) for note in outcome.get("notes") or [] if note]
    for piece in [expect["notes_contain"]] if isinstance(expect.get("notes_contain"), str) else expect.get("notes_contain") or []:
        if not any(str(piece).casefold() in note.casefold() for note in notes):
            failed.append(f"no note carries {piece!r}")
    for piece in [expect["notes_free_of"]] if isinstance(expect.get("notes_free_of"), str) else expect.get("notes_free_of") or []:
        if any(str(piece).casefold() in note.casefold() for note in notes):
            failed.append(f"a note carries {piece!r}, which must not appear")
    return failed


def _meta(outcome: dict[str, Any]) -> dict[str, Any]:
    """Where the bounds say how they were made: ``bounds_meta`` (or the flat keys the export spec uses)."""
    meta = outcome.get("bounds_meta")
    return meta if isinstance(meta, dict) else outcome


def _match_count(outcome: dict[str, Any]) -> int:
    """How many answers the tool found, by its own count or by the length of its main list."""
    for key in ("total_matches", "total", "n_good_facets"):
        count = outcome.get(key)
        if isinstance(count, int) and not isinstance(count, bool):
            return count
    for name in ("hits", "points", "items", "diverse_seeds", "best_examples", "neighbors", "basins"):
        found = outcome.get(name)
        if isinstance(found, list):
            return len(found)
    diag_lists = [
        outcome.get(k)
        for k in ("rules", "top_points", "passages", "sensitivities")
        if isinstance(outcome.get(k), list)
    ]
    if diag_lists:
        return sum(len(lst) for lst in diag_lists)
    return 0


def _families_named(outcome: Any) -> set[str]:
    """Every template family the answer names, wherever it names it."""
    names: set[str] = set()
    for key in ("template_family", "template"):
        for value in _collect(outcome, [key]):
            if isinstance(value, str) and value.strip():
                names.add(value.strip())
            elif isinstance(value, list):
                names.update(str(item).strip() for item in value if isinstance(item, str) and item.strip())
    return names


def _numbers(outcome: Any, parts: list[str]) -> list[float]:
    return [float(value) for value in _collect(outcome, parts) if _num(value)]


def _num(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _collect(value: Any, parts: list[str], *, anchor: bool = True) -> list[Any]:
    """Everything found at a dotted path in the answer.

    When ``anchor=True`` (the default at the top level) and ``parts[0]`` matches
    a top-level section key present in ``value`` (e.g. ``best_examples.params.x``
    or ``recommended_bounds.arm_len_mm``), search stays anchored inside that
    section so ``anti_patterns`` / ``caution_zones`` / ``excluded`` cannot
    falsely satisfy positive checks. For unanchored paths (e.g. ``params.x``),
    negative/excluded sections are skipped at the top level.
    """
    if not parts:
        return []
    found: list[Any] = []
    key = parts[0]
    if isinstance(value, dict):
        if anchor and len(parts) > 1 and key in value:
            if value[key] is None:
                return []
            return _collect(value[key], parts[1:], anchor=False)
        if key in value and value[key] is not None:
            if len(parts) == 1:
                found.append(value[key])
            else:
                found.extend(_collect(value[key], parts[1:], anchor=False))
        for item_key, item in value.items():
            if anchor and item_key in _NEGATIVE_SECTIONS:
                continue
            if isinstance(item, (dict, list)):
                found.extend(_collect(item, parts, anchor=False))
    elif isinstance(value, list):
        for item in value:
            if isinstance(item, (dict, list)):
                found.extend(_collect(item, parts, anchor=False))
    return found


def _parts(path: str) -> list[str]:
    return [part for part in str(path).split(".") if part]


def evaluate_lobo_analogs(
    store: Store,
    *,
    template: str | None = None,
    top_k: int = 10,
    allow_fake: bool = False,
    dispersive: bool = True,
) -> dict[str, Any]:
    """Leave-one-band-out (LOBO) cross-band analog projection evaluation.

    For each recorded design asset whose frequency band is distinct from at least
    one other design of the same template family, holds out that asset's band
    and projects parameters from remaining out-of-band analogs using
    :func:`design_kb.dimensionless.search_buckingham_pi_analogs` (or first-order
    :func:`design_kb.dimensionless.search_dimensionless_analogs`). Reports
    mean/median relative parameter projection error honestly without modifying
    the store.
    """
    import statistics

    from .causal_graph import nda_asset_ids
    from .dimensionless import (
        _extract_row_inputs,
        search_buckingham_pi_analogs,
        search_dimensionless_analogs,
    )

    nda_blocked = nda_asset_ids(store)
    where_clauses = [
        "df.params_json IS NOT NULL",
        "df.params_json != ''",
        "df.params_json != '{}'",
    ]
    sql_params: list[Any] = []
    if not allow_fake:
        where_clauses.append("LOWER(COALESCE(df.fidelity_tier, '')) != 'fake'")
        where_clauses.append("LOWER(COALESCE(df.solver, '')) != 'fake'")
    if template:
        where_clauses.append("LOWER(COALESCE(df.template, '')) = ?")
        sql_params.append(template.strip().lower())

    rows = store.conn.execute(
        "SELECT df.asset_id, df.template, df.band, df.substrate, df.er, df.h_mm, "
        "df.f_min_ghz, df.f_max_ghz, df.params_json, a.fields_json "
        "FROM design_facets df LEFT JOIN assets a ON a.asset_id = df.asset_id "
        f"WHERE {' AND '.join(where_clauses)} ORDER BY df.asset_id",
        sql_params,
    ).fetchall()

    records: list[dict[str, Any]] = []
    for row in rows:
        data = dict(row)
        aid = str(data["asset_id"])
        if aid in nda_blocked:
            continue
        params, f0, er, h_mm, _src = _extract_row_inputs(data)
        tpl = str(data.get("template") or "").strip()
        if not tpl or f0 is None or er is None or not params:
            continue
        band_bucket = f"{f0:.1f}GHz"
        records.append({
            "asset_id": aid,
            "template": tpl,
            "f0_ghz": float(f0),
            "er": float(er),
            "h_mm": float(h_mm) if h_mm is not None else None,
            "band_bucket": band_bucket,
            "params": params,
        })

    by_tpl_bands: dict[str, set[str]] = {}
    for rec in records:
        by_tpl_bands.setdefault(rec["template"], set()).add(rec["band_bucket"])

    search_fn = search_buckingham_pi_analogs if dispersive else search_dimensionless_analogs
    item_results: list[dict[str, Any]] = []
    all_rel_errors: list[float] = []
    covered_count = 0
    skipped_count = 0

    for rec in records:
        if len(by_tpl_bands.get(rec["template"], set())) < 2:
            skipped_count += 1
            continue
        res = search_fn(
            store,
            template=rec["template"],
            target_f0_ghz=rec["f0_ghz"],
            target_er=rec["er"],
            target_h_mm=rec["h_mm"],
            top_k=max(int(top_k) + 5, 10),
            allow_fake=allow_fake,
        )
        # Strictly exclude held-out asset and same-band neighbors (LOBO).
        oob_analogs = [
            a for a in (res.get("analogs") or [])
            if str(a.get("asset_id") or "") != rec["asset_id"]
            and f"{float(a.get('src_f0_ghz') or 0.0):.1f}GHz" != rec["band_bucket"]
        ][: max(1, int(top_k))]
        if not oob_analogs:
            skipped_count += 1
            continue
        covered_count += 1
        param_errors: dict[str, float] = {}
        for pk, actual_raw in rec["params"].items():
            if not _num(actual_raw) or float(actual_raw) <= 0.0:
                continue
            preds = [
                float(a["projected_params"][pk]["value_mm"])
                for a in oob_analogs
                if pk in (a.get("projected_params") or {})
                and _num(a["projected_params"][pk].get("value_mm"))
            ]
            if not preds:
                continue
            pred_med = float(statistics.median(preds))
            rel_err = abs(pred_med - float(actual_raw)) / float(actual_raw)
            param_errors[pk] = round(rel_err, 6)
            all_rel_errors.append(rel_err)
        item_results.append({
            "asset_id": rec["asset_id"],
            "template": rec["template"],
            "held_out_band": rec["band_bucket"],
            "n_oob_analogs": len(oob_analogs),
            "param_rel_errors": param_errors,
            "mean_rel_error": (
                round(statistics.mean(param_errors.values()), 6) if param_errors else None
            ),
        })

    return {
        "protocol": "leave_one_band_out",
        "dispersive": bool(dispersive),
        "n_candidates": len(records),
        "n_evaluated": covered_count,
        "n_skipped": skipped_count,
        "mean_rel_error": round(statistics.mean(all_rel_errors), 6) if all_rel_errors else None,
        "median_rel_error": round(statistics.median(all_rel_errors), 6) if all_rel_errors else None,
        "derived": True,
        "not_a_solver_result": True,
        "results": item_results,
    }
