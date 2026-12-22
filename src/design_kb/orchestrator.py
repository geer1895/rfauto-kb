"""Orchestrator-facing manifest, progressive MCP tool discovery, and design briefs.

Pure standard library at import time with lazy imports for optional modules and
graceful degradation when optional extras (such as ``mcp``) or sibling analysis
modules are absent. Zero external ``rfauto`` imports. Every synthesized output
carries ``derived=True`` and ``not_a_solver_result=True``.
"""

from __future__ import annotations

import ast
import importlib
import importlib.metadata
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .store import Store

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_BAND_RANGE_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*[-–~to]+\s*(\d+(?:\.\d+)?)\s*(ghz|mhz|hz)?",
    re.IGNORECASE,
)

# Tool metadata cache keyed by (path, mtime_ns, size) so updates to mcp_server.py
# are reflected without hardcoding stale counts.
_MCP_CATALOG_CACHE: dict[tuple[str, int, int], list[dict[str, Any]]] = {}

_EXPLICIT_TOOL_CATEGORIES: dict[str, str] = {
    # search & verification
    "dkb_search": "search",
    "dkb_search_explain": "search",
    "dkb_get": "search",
    "dkb_context": "search",
    "dkb_browse_tree": "search",
    "dkb_find_design": "search",
    "dkb_compare": "search",
    "dkb_verify_citations": "search",
    # library & ingestion
    "dkb_status": "library",
    "dkb_coverage": "library",
    "dkb_stats": "library",
    "dkb_scan": "library",
    "dkb_read_file": "library",
    "dkb_features": "library",
    "dkb_compat": "library",
    # priors & optimization
    "dkb_prior_pack": "priors",
    "dkb_prior_spec": "priors",
    "dkb_accelerate": "priors",
    "dkb_nearest_eval": "priors",
    "dkb_pareto_front": "priors",
    "dkb_transfer_prior": "priors",
    "dkb_dimensionless_analogs": "priors",
    "dkb_jacobian": "priors",
    "dkb_fidelity_bias": "priors",
    # RF brain & diagnostics
    "dkb_case": "rf_brain",
    "dkb_diagnose": "rf_brain",
    "dkb_failure_radar": "rf_brain",
    "dkb_em_manifold": "rf_brain",
    "dkb_robustness": "rf_brain",
    "dkb_sparam_hygiene": "rf_brain",
    "dkb_hypergraph_impact": "rf_brain",
    "dkb_bench_diagnose": "rf_brain",
    "dkb_auto_dossier": "rf_brain",
    "dkb_antenna_patterns": "rf_brain",
    "dkb_convergence": "rf_brain",
    "dkb_compare_parts": "rf_brain",
    # waveform & curves
    "dkb_wave_search": "waveform",
    "dkb_waveform_features": "waveform",
    "dkb_compare_curves": "waveform",
    # memory, notes & graph
    "dkb_graph": "memory",
    "dkb_graph_neighbors": "memory",
    "dkb_record_note": "memory",
    "dkb_note_conflicts": "memory",
    "dkb_knowledge_gap": "memory",
    "dkb_design_lineage": "memory",
    "dkb_consolidate_summary": "memory",
    # orchestration & benchmarking
    "dkb_manifest": "orchestration",
    "dkb_discover_tools": "orchestration",
    "dkb_design_brief": "orchestration",
    "dkb_solver_hints": "priors",
    "dkb_export_targets": "priors",
    "dkb_diagnose_symptom": "rf_brain",
    "dkb_hygiene_audit": "library",
    "dkb_inspect_rfpack": "orchestration",
    "dkb_export_trajectories": "orchestration",
    "dkb_wave_fingerprint": "waveform",
}

_CATEGORY_TAGS: dict[str, tuple[str, ...]] = {
    "search": ("query", "retrieve", "lookup", "citation", "evidence", "tree"),
    "library": ("index", "ingest", "scan", "status", "stats", "compat", "flags"),
    "priors": ("optimization", "bounds", "optuna", "pibo", "pareto", "sensitivity", "bias"),
    "rf_brain": ("rf", "em", "microwave", "hfss", "openems", "diagnosis", "robustness", "hygiene"),
    "waveform": ("sparam", "s-parameter", "curve", "touchstone", "mask", "resonance"),
    "memory": ("note", "conflict", "gap", "lineage", "graph", "provenance"),
    "orchestration": ("agent", "orchestrator", "manifest", "discover", "brief", "benchmark"),
}


def _infer_category(tool_name: str) -> str:
    explicit = _EXPLICIT_TOOL_CATEGORIES.get(tool_name)
    if explicit is not None:
        return explicit
    low = tool_name.lower()
    if any(k in low for k in ("wave", "curve", "sparam")):
        return "waveform"
    if any(k in low for k in ("orchestr", "manifest", "discover", "brief", "bench_run", "library_bench")):
        return "orchestration"
    if any(k in low for k in ("prior", "pareto", "jacobian", "nearest", "accelerate", "fidelity")):
        return "priors"
    if any(k in low for k in ("note", "gap", "lineage", "graph", "conflict", "consolidat")):
        return "memory"
    if any(k in low for k in ("search", "find", "browse", "context", "verify")):
        return "search"
    if any(k in low for k in ("status", "coverage", "stats", "scan", "compat", "feature", "read_file")):
        return "library"
    return "rf_brain"


def _first_summary_line(doc: str) -> str:
    if not doc:
        return ""
    for line in doc.strip().splitlines():
        cleaned = " ".join(line.split())
        if cleaned:
            return cleaned
    return ""


def _read_mcp_tool_catalog() -> tuple[list[dict[str, Any]], int]:
    """Read live MCP tool names, docstrings, and compact set without requiring ``mcp``."""
    compact_tools: frozenset[str] = frozenset()
    mcp_path: Path | None = None
    try:
        from . import mcp_server

        compact_tools = frozenset(getattr(mcp_server, "COMPACT_TOOLS", ()))
        raw_file = getattr(mcp_server, "__file__", None)
        if raw_file:
            mcp_path = Path(raw_file)
    except Exception:
        mcp_path = Path(__file__).with_name("mcp_server.py")

    if mcp_path is not None and mcp_path.is_file():
        st = mcp_path.stat()
        cache_key = (str(mcp_path), st.st_mtime_ns, st.st_size)
        cached = _MCP_CATALOG_CACHE.get(cache_key)
        if cached is not None:
            compact_count = len(compact_tools) if compact_tools else sum(1 for t in cached if t["compact"])
            return [dict(item) for item in cached], compact_count

        try:
            tree = ast.parse(mcp_path.read_text(encoding="utf-8"))
            tools: list[dict[str, Any]] = []
            seen: set[str] = set()
            for node in ast.walk(tree):
                if not isinstance(node, ast.FunctionDef):
                    continue
                is_tool = any("server.tool" in ast.unparse(dec) for dec in node.decorator_list)
                if not is_tool or node.name in seen:
                    continue
                seen.add(node.name)
                doc = ast.get_docstring(node) or ""
                summary = _first_summary_line(doc)
                tools.append({
                    "name": node.name,
                    "category": _infer_category(node.name),
                    "description": summary,
                    "compact": node.name in compact_tools,
                })
            tools.sort(key=lambda item: item["name"])
            if len(_MCP_CATALOG_CACHE) > 4:
                _MCP_CATALOG_CACHE.clear()
            _MCP_CATALOG_CACHE[cache_key] = tools
            compact_count = len(compact_tools) if compact_tools else sum(1 for t in tools if t["compact"])
            return [dict(item) for item in tools], compact_count
        except Exception:
            pass

    # Fallback: read registered tool names from mcp_content.TOOL_META (pure stdlib).
    try:
        from .mcp_content import TOOL_META

        tools = [
            {
                "name": name,
                "category": _infer_category(name),
                "description": "",
                "compact": name in compact_tools,
            }
            for name in sorted(TOOL_META)
        ]
        compact_count = len(compact_tools) if compact_tools else sum(1 for t in tools if t["compact"])
        return tools, compact_count
    except Exception:
        return [], len(compact_tools)


def _discover_entry_point_names(group: str) -> list[str]:
    try:
        entries = importlib.metadata.entry_points(group=group)
        return sorted({str(getattr(ep, "name", "")).strip() for ep in entries if getattr(ep, "name", "")})
    except Exception:
        return []


def _read_library_counts(store: Store) -> dict[str, Any]:
    status = store.status()
    vectors = 0
    notes = 0
    schema_version = 0
    try:
        row = store.conn.execute("PRAGMA user_version").fetchone()
        schema_version = int(row[0]) if row else 0
    except Exception:
        schema_version = 0
    try:
        row = store.conn.execute("SELECT COUNT(*) FROM asset_vectors").fetchone()
        vectors = int(row[0]) if row else 0
    except Exception:
        vectors = 0
    try:
        row = store.conn.execute("SELECT COUNT(*) FROM design_notes").fetchone()
        notes = int(row[0]) if row else 0
    except Exception:
        notes = 0

    return {
        "assets": int(status.get("assets", 0)),
        "files": int(status.get("files", 0)),
        "design_facets": int(status.get("design_facets", 0)),
        "vectors": vectors,
        "notes": notes,
        "schema_version": schema_version,
        "read_only_safe": True,
    }


def _connector_summary() -> dict[str, Any]:
    try:
        from .connectors import BUILTIN

        names = [str(getattr(conn, "id", type(conn).__name__)) for conn in BUILTIN]
        return {"count": len(names), "ids": names}
    except Exception:
        return {"count": 0, "ids": []}


def build_orchestrator_manifest(
    store: Store | None = None,
    *,
    config: Any = None,
    include_tools: bool = True,
) -> dict[str, Any]:
    """Build a JSON-serializable capability manifest for an orchestrator agent."""
    from . import __version__
    from .features import BUILTIN_FEATURES, list_features

    feature_items = list_features(config)
    enabled_count = sum(1 for item in feature_items if item.get("enabled"))
    default_on = sum(1 for spec in BUILTIN_FEATURES if spec.default_enabled)
    default_off = sum(1 for spec in BUILTIN_FEATURES if not spec.default_enabled)

    catalog, compact_count = _read_mcp_tool_catalog()
    mcp_info: dict[str, Any] = {
        "full_tool_count": len(catalog),
        "compact_tool_count": compact_count,
        "tools": [
            {"name": item["name"], "summary": item["description"]}
            for item in catalog
        ]
        if include_tools
        else [],
    }

    return {
        "schema_version": "1.0",
        "name": "rfauto-kb",
        "package": "design-kb",
        "version": __version__,
        "local_first": True,
        "zero_external_rfauto_import": True,
        "entry_points": {
            "rfauto.hooks": "kb",
            "rfauto.candidate_gates": "rfauto_kb",
            "design_kb.connectors": _discover_entry_point_names("design_kb.connectors"),
            "design_kb.plugins": _discover_entry_point_names("design_kb.plugins"),
        },
        "features": {
            "total": len(feature_items),
            "enabled_count": enabled_count,
            "default_on": default_on,
            "default_off": default_off,
            "items": feature_items,
        },
        "mcp": mcp_info,
        "connectors": _connector_summary(),
        "library": _read_library_counts(store) if store is not None else None,
        "derived": True,
        "not_a_solver_result": True,
    }


def _tokenize(text: str) -> list[str]:
    return _TOKEN_RE.findall((text or "").lower())


def _score_tool(
    item: dict[str, Any],
    query_low: str,
    query_tokens: list[str],
) -> float:
    if not query_low:
        return 1.0 if item["compact"] else 0.5

    name = str(item["name"]).lower()
    desc = str(item["description"]).lower()
    category = str(item["category"]).lower()
    tags = " ".join(_CATEGORY_TAGS.get(category, ()))
    name_clean = name.removeprefix("dkb_").replace("_", " ")

    score = 0.0
    if query_low == name or query_low == name.removeprefix("dkb_"):
        score += 10.0
    elif query_low in name:
        score += 6.0
    elif query_low in name_clean:
        score += 5.0

    if query_low in desc:
        score += 3.5
    if query_low in category:
        score += 2.0
    if query_low in tags:
        score += 1.5

    name_tokens = set(_tokenize(name_clean))
    desc_tokens = set(_tokenize(desc))
    tag_tokens = set(_tokenize(f"{category} {tags}"))

    for tok in query_tokens:
        if tok in name_tokens:
            score += 2.5
        elif any(tok in nt for nt in name_tokens):
            score += 1.5
        if tok in desc_tokens:
            score += 1.2
        elif tok in desc:
            score += 0.6
        if tok in tag_tokens:
            score += 0.8

    if score > 0 and item["compact"]:
        score += 0.15
    return round(score, 4)


def discover_mcp_tools(
    query: str = "",
    *,
    category: str | None = None,
    max_results: int = 10,
    compact_only: bool = False,
) -> dict[str, Any]:
    """Progressive MCP tool discovery (SEP-1821 style) without loading all schemas."""
    catalog, _compact_count = _read_mcp_tool_catalog()
    cat_filter = (category or "").strip().lower() or None
    q_raw = query or ""
    q_low = q_raw.strip().lower()
    q_tokens = _tokenize(q_low)
    cap = max(0, int(max_results))

    candidates: list[dict[str, Any]] = []
    for item in catalog:
        if compact_only and not item["compact"]:
            continue
        if cat_filter is not None and item["category"].lower() != cat_filter:
            continue
        score = _score_tool(item, q_low, q_tokens)
        if q_low and score <= 0.0:
            continue
        candidates.append({
            "name": item["name"],
            "category": item["category"],
            "description": item["description"],
            "compact": bool(item["compact"]),
            "score": score,
        })

    candidates.sort(key=lambda entry: (-float(entry["score"]), not entry["compact"], entry["name"]))
    return {
        "query": q_raw,
        "category": cat_filter,
        "total_available": len(catalog),
        "matched": len(candidates),
        "tools": candidates[:cap],
        "derived": True,
        "not_a_solver_result": True,
    }


def _collect_asset_ids(value: Any, sink: list[str], seen: set[str]) -> None:
    if isinstance(value, str):
        aid = value.strip()
        if aid and aid not in seen:
            seen.add(aid)
            sink.append(aid)
    elif isinstance(value, Mapping):
        if "asset_id" in value and isinstance(value["asset_id"], str):
            _collect_asset_ids(value["asset_id"], sink, seen)
        if (
            "asset_ids" in value
            and isinstance(value["asset_ids"], Sequence)
            and not isinstance(value["asset_ids"], (str, bytes))
        ):
            for item in value["asset_ids"]:
                if isinstance(item, str):
                    _collect_asset_ids(item, sink, seen)
        if (
            "representative_asset_ids" in value
            and isinstance(value["representative_asset_ids"], Sequence)
            and not isinstance(value["representative_asset_ids"], (str, bytes))
        ):
            for item in value["representative_asset_ids"]:
                if isinstance(item, str):
                    _collect_asset_ids(item, sink, seen)
    elif isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        for item in value:
            if isinstance(item, Mapping):
                _collect_asset_ids(item, sink, seen)


def _derive_band_features(band: str) -> dict[str, float]:
    """Derive pure dimensionless bandwidth/Q ratios from a band range string."""
    if not band:
        return {}
    match = _BAND_RANGE_RE.search(band)
    if not match:
        return {}
    try:
        f_lo = float(match.group(1))
        f_hi = float(match.group(2))
    except (TypeError, ValueError):
        return {}
    if f_lo <= 0 or f_hi <= f_lo:
        return {}
    fc = 0.5 * (f_lo + f_hi)
    bw = f_hi - f_lo
    return {
        "fbw_10db_pct": round(100.0 * bw / fc, 4),
        "q_loaded": round(fc / bw, 4),
    }


def _coerce_numeric_params(raw: Mapping[str, Any] | None) -> dict[str, float]:
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, float] = {}
    for key, val in raw.items():
        if isinstance(val, bool) or val is None:
            continue
        try:
            num = float(val)
        except (TypeError, ValueError):
            continue
        if num == num and abs(num) != float("inf"):
            out[str(key)] = num
    return out


def build_design_brief(
    store: Store,
    *,
    template: str,
    band: str = "",
    substrate: str = "",
    target_features: Mapping[str, float] | None = None,
    candidate_params: Mapping[str, Any] | None = None,
    part_names: Sequence[str] = (),
    top_k: int = 5,
) -> dict[str, Any]:
    """Compose a one-shot pre-simulation design brief from pure-core modules.

    Each section degrades gracefully with a factual ``status`` entry if a table
    or optional module is absent. No physical quantities or health verdicts are
    invented.
    """
    tpl = (template or "").strip()
    band_clean = (band or "").strip()
    sub_clean = (substrate or "").strip()
    k = max(1, int(top_k))

    sections: dict[str, Any] = {}
    warnings: list[str] = []
    citations: list[str] = []
    seen_citations: set[str] = set()

    # 1. Failure Radar
    try:
        from .failure_radar import build_failure_radar, check_candidate_risk

        radar = build_failure_radar(store, template=tpl or None, max_clusters=k)
        sec: dict[str, Any] = {
            "status": "ok",
            "n_failures_scanned": radar.get("n_failures_scanned", 0),
            "n_archetypes": radar.get("n_archetypes", 0),
            "archetypes": radar.get("archetypes", []),
        }
        radar_archetypes = radar.get("archetypes", [])
        _collect_asset_ids(radar_archetypes, citations, seen_citations)
        for arch in radar_archetypes:
            if isinstance(arch, Mapping):
                _collect_asset_ids(arch.get("citations", []), citations, seen_citations)
                _collect_asset_ids(arch.get("linked_rules", []), citations, seen_citations)

        num_params = _coerce_numeric_params(candidate_params)
        if num_params:
            risk = check_candidate_risk(store, template=tpl, params=num_params)
            sec["candidate_risk"] = risk
            risk_warnings = risk.get("warnings", [])
            if isinstance(risk_warnings, Sequence) and not isinstance(risk_warnings, (str, bytes)):
                for warning in risk_warnings:
                    if not isinstance(warning, Mapping):
                        continue
                    _collect_asset_ids(warning.get("citations", []), citations, seen_citations)
                    _collect_asset_ids(warning.get("linked_rules", []), citations, seen_citations)
            overall = risk.get("overall_risk", "none")
            if overall in ("low", "moderate", "high"):
                warnings.append(
                    f"failure_radar: candidate risk rated '{overall}' against {len(risk.get('warnings', []))} historical archetype(s)"
                )
        elif radar.get("n_archetypes", 0) > 0:
            warnings.append(
                f"failure_radar: {radar['n_archetypes']} recurring failure archetype(s) recorded for template '{tpl}'"
            )
        sections["failure_radar"] = sec
    except Exception as exc:
        sections["failure_radar"] = {"status": "unavailable", "reason": f"{type(exc).__name__}: {exc}"}

    # 2. EM Manifold
    try:
        from .em_manifold import search_em_manifold

        feats: dict[str, float] = {}
        query_source = "caller_target_features"
        if isinstance(target_features, Mapping) and target_features:
            feats = _coerce_numeric_params(target_features)
        if not feats and band_clean:
            feats = _derive_band_features(band_clean)
            query_source = "synthesized_from_band"

        if len(feats) < 2:
            sections["em_manifold"] = {
                "status": "skipped",
                "reason": "fewer than 2 dimensionless target features supplied or derivable from band",
            }
        else:
            manifold = search_em_manifold(store, target_features=feats, top_k=k)
            analogs = manifold.get("analogs", [])
            _collect_asset_ids(analogs, citations, seen_citations)
            sections["em_manifold"] = {
                "status": "ok",
                "query_source": query_source,
                "target_features": feats,
                "n_candidates_scanned": manifold.get("n_candidates_scanned", 0),
                "analogs": analogs,
            }
    except Exception as exc:
        sections["em_manifold"] = {"status": "unavailable", "reason": f"{type(exc).__name__}: {exc}"}

    # 3. Knowledge Gap
    try:
        from .knowledge_gap import analyze_knowledge_gaps

        gap = analyze_knowledge_gaps(store, template=tpl or None, top_recommendations=k)
        anchors = gap.get("recommended_anchors", [])
        gaps = gap.get("gaps", [])
        _collect_asset_ids(anchors, citations, seen_citations)
        _collect_asset_ids(gaps[:k], citations, seen_citations)
        cross_fid = sum(1 for g in gaps if g.get("gap_type") == "cross_fidelity_gap")
        if cross_fid > 0:
            warnings.append(
                f"knowledge_gap: {cross_fid} cross-fidelity gap(s) lack high-fidelity EM or measured anchors"
            )
        sections["knowledge_gap"] = {
            "status": "ok",
            "n_real_facets": gap.get("n_real_facets", 0),
            "n_excluded_fake": gap.get("n_excluded_fake", 0),
            "n_gaps": len(gaps),
            "recommended_anchors": anchors,
        }
    except Exception as exc:
        sections["knowledge_gap"] = {"status": "unavailable", "reason": f"{type(exc).__name__}: {exc}"}

    # 4. Robustness Atlas
    try:
        from .robustness import compute_robustness_atlas

        rob = compute_robustness_atlas(store, template=tpl, top_k=k)
        designs = rob.get("designs", [])
        _collect_asset_ids(designs, citations, seen_citations)
        for design in designs:
            if isinstance(design, Mapping):
                _collect_asset_ids(design.get("neighbor_citations", []), citations, seen_citations)
        sections["robustness"] = {
            "status": "ok",
            "metric": rob.get("metric"),
            "n_total_template_evals": rob.get("n_total_template_evals", 0),
            "n_ranked": rob.get("n_ranked", 0),
            "tier_counts": rob.get("tier_counts", {}),
            "designs": designs,
        }
    except Exception as exc:
        sections["robustness"] = {"status": "unavailable", "reason": f"{type(exc).__name__}: {exc}"}

    # 5. Solver Convergence
    try:
        from .solver_convergence import analyze_library_convergence

        conv = analyze_library_convergence(store, limit=50)
        records = conv.get("records", [])
        _collect_asset_ids(records[:k], citations, seen_citations)
        if conv.get("non_converged_count", 0) > 0:
            warnings.append(
                f"solver_convergence: {conv['non_converged_count']} parsed log(s) reported non-convergence"
            )
        if conv.get("energy_trapped_count", 0) > 0:
            warnings.append(
                f"solver_convergence: {conv['energy_trapped_count']} FDTD log(s) flagged trapped energy"
            )
        if conv.get("diverged_count", 0) > 0:
            warnings.append(
                f"solver_convergence: {conv['diverged_count']} log(s) flagged divergence"
            )
        sections["solver_convergence"] = {
            "status": "ok",
            "total_candidates_scanned": conv.get("total_candidates_scanned", 0),
            "total_parsed": conv.get("total_parsed", 0),
            "converged_count": conv.get("converged_count", 0),
            "non_converged_count": conv.get("non_converged_count", 0),
            "energy_trapped_count": conv.get("energy_trapped_count", 0),
            "diverged_count": conv.get("diverged_count", 0),
            "flag_counts": conv.get("flag_counts", {}),
            "sample_records": records[:k],
        }
    except Exception as exc:
        sections["solver_convergence"] = {"status": "unavailable", "reason": f"{type(exc).__name__}: {exc}"}

    # 6. Datasheet Compare (optional sibling module)
    cleaned_parts = [str(p).strip() for p in (part_names or ()) if str(p).strip()]
    if not cleaned_parts:
        sections["datasheet_compare"] = {
            "status": "skipped",
            "reason": "no part_names provided",
        }
    else:
        try:
            ds_mod = importlib.import_module("design_kb.datasheet_compare")
            compare_fn = ds_mod.compare_parts
            try:
                ds_res = compare_fn(store, cleaned_parts)
            except TypeError:
                ds_res = compare_fn(store, part_names=cleaned_parts)
            if isinstance(ds_res, Mapping):
                matrix = ds_res.get("matrix")
                if isinstance(matrix, Mapping):
                    for metric_row in matrix.values():
                        if not isinstance(metric_row, Mapping):
                            continue
                        for cell in metric_row.values():
                            if not isinstance(cell, Mapping):
                                continue
                            _collect_asset_ids(cell.get("asset_id"), citations, seen_citations)
                            all_vals = cell.get("all_values")
                            if isinstance(all_vals, Sequence) and not isinstance(all_vals, (str, bytes)):
                                for val_entry in all_vals:
                                    if isinstance(val_entry, Mapping):
                                        _collect_asset_ids(
                                            val_entry.get("asset_id"), citations, seen_citations
                                        )
                ds_conflicts = ds_res.get("conflicts")
                if isinstance(ds_conflicts, Sequence) and not isinstance(ds_conflicts, (str, bytes)):
                    for conflict in ds_conflicts:
                        if not isinstance(conflict, Mapping):
                            continue
                        conflict_aids = conflict.get("asset_ids")
                        if isinstance(conflict_aids, Sequence) and not isinstance(
                            conflict_aids, (str, bytes)
                        ):
                            for aid in conflict_aids:
                                if isinstance(aid, str):
                                    _collect_asset_ids(aid, citations, seen_citations)
            sections["datasheet_compare"] = {
                "status": "ok",
                "part_names": cleaned_parts,
                "result": ds_res,
            }
        except Exception as exc:
            sections["datasheet_compare"] = {
                "status": "unavailable",
                "part_names": cleaned_parts,
                "reason": f"{type(exc).__name__}: {exc}",
            }

    return {
        "template": tpl,
        "band": band_clean,
        "substrate": sub_clean,
        "sections": sections,
        "warnings": warnings,
        "citations": citations,
        "derived": True,
        "is_health_verdict": False,
        "not_a_solver_result": True,
    }


__all__ = [
    "build_design_brief",
    "build_orchestrator_manifest",
    "discover_mcp_tools",
]
