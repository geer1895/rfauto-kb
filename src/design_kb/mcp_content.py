"""The MCP surface beyond tools: read-only resources, workflow prompts, tool contracts.

Tools answer one call; an agent reading a design also wants to browse: the
asset behind a search hit, the capability card of a template family, the
priors recorded for it, the rules on a symptom. Those are resources here,
read lazily over ``dkb://`` URIs, so a big library is fetched piece by piece
instead of arriving as one huge tool result. The prompts wrap the three
workflows that recur in RF assistance -- starting a design, debugging an
S-parameter, recording what a simulation taught -- so every client walks
them the same way, citing what it states.

``TOOL_META`` is the contract half: annotations for every tool (which tools
only read, which one writes, and where it writes), and strict output schemas
for the tools an agent calls most, so the client can validate
``structuredContent`` on its side (:func:`validate_result` does the same here).
"""

from __future__ import annotations

import contextlib
import json
import re
import threading
from typing import Any

from .store import Store

# ------------------------------------------------------------------ contracts
# Hints only, but stated: every tool but two only reads. dkb_scan writes into the library
# folder, never into the folders it indexes. dkb_record_note writes a note, and a note a model
# stated waits for a person's approval before it takes part.
_READ = {"read_only_hint": True, "destructive_hint": False, "idempotent_hint": True}
_WRITE = {"read_only_hint": False, "destructive_hint": False, "idempotent_hint": True}

# The top-level shapes of the four most used read tools: strict about which
# keys must be there, permissive about everything a record may add inside.
# Optional keys are nullable: the schema is published next to a validating
# model, and a model renders an absent optional key as null.
_STR = {"type": "string"}
_INT = {"type": "integer"}
_BOOL = {"type": "boolean"}
_OBJ = {"type": "object", "additionalProperties": True}
_ARR = {"type": "array"}
_ARR_STR = {"type": "array", "items": {"type": "string"}}
_ARR_OBJ = {"type": "array", "items": {"type": "object", "additionalProperties": True}}
_STR_NULL = {"type": ["string", "null"]}
_INT_NULL = {"type": ["integer", "null"]}
_BOOL_NULL = {"type": ["boolean", "null"]}
_OBJ_NULL = {"type": ["object", "null"], "additionalProperties": True}
_ARR_NULL = {"type": ["array", "null"]}
_EVIDENCE = {"anyOf": [_OBJ, _ARR_OBJ, {"type": "null"}]}

# tool -> {key: (json-schema fragment, python annotation, required)}
_OUTPUT_SHAPES: dict[str, dict[str, tuple[dict[str, Any], Any, bool]]] = {
    "dkb_search": {
        "total": (_INT, int, True),
        "hits": (_ARR_OBJ, list, True),
        "offset": (_INT_NULL, int, False),
        "where": (_ARR_NULL, list, False),
        "resource_links": (_ARR_NULL, list, False),
        "error": (_STR_NULL, str, False),
    },
    "dkb_get": {
        "asset_id": (_STR, str, True),
        "kind": (_STR_NULL, str, False),
        "title": (_STR_NULL, str, False),
        "text": (_STR_NULL, str, False),
        "text_total_chars": (_INT_NULL, int, False),
        "text_offset": (_INT_NULL, int, False),
        "text_truncated": (_BOOL_NULL, bool, False),
        "text_next_offset": (_INT_NULL, int, False),
        "locator": (_STR_NULL, str, False),
        "level": (_INT_NULL, int, False),
        "method": (_STR_NULL, str, False),
        "created_at": (_STR_NULL, str, False),
        "fields": (_OBJ_NULL, dict, False),
        "tags": (_ARR_NULL, list, False),
        # An asset records its evidence as an object; a design note as a list of quotes.
        "evidence": (_EVIDENCE, dict | list, False),
        "files": (_ARR_NULL, list, False),
        "error": (_STR_NULL, str, False),
    },
    "dkb_context": {
        "query": (_STR, str, True),
        "facets": (_OBJ, dict, True),
        "items": (_ARR_OBJ, list, True),
        "budget_chars": (_INT, int, True),
        "candidates": (_INT, int, True),
        "omitted": (_INT, int, True),
        "notes": (_ARR_STR, list, True),
    },
    "dkb_prior_pack": {
        "request": (_OBJ, dict, True),
        "points": (_ARR_OBJ, list, True),
        "n_candidates": (_INT, int, True),
        "tool_commits": (_OBJ, dict, True),
        "param_names": (_ARR_STR, list, True),
        "distribution": (_OBJ, dict, True),
        "recorded_bounds": (_OBJ_NULL, dict, True),
        "recorded_substrates": (_ARR, list, True),
        "fidelity_tiers": (_OBJ, dict, True),
        "reference_designs": (_ARR_OBJ, list, True),
        "excluded": (_OBJ, dict, True),
        "notes": (_ARR_STR, list, True),
    },
    "dkb_read_file": {
        "ok": (_BOOL, bool, True),
        "root": (_STR_NULL, str, False),
        "rel_path": (_STR_NULL, str, False),
        "status": (_STR_NULL, str, False),
        "level": (_INT_NULL, int, False),
        "cached": (_BOOL_NULL, bool, False),
        "assets": (_ARR_NULL, list, False),
        "report": (_OBJ_NULL, dict, False),
        "aedt_mode": (_STR_NULL, str, False),
        "l2_allowed": (_BOOL_NULL, bool, False),
        "l2_hint": (_STR_NULL, str, False),
        "error": (_STR_NULL, str, False),
    },
    "dkb_case": {
        "ok": (_BOOL, bool, True),
        "schema": (_STR_NULL, str, False),
        "spec": (_OBJ_NULL, dict, False),
        "best_examples": (_ARR_NULL, list, False),
        "anti_patterns": (_ARR_NULL, list, False),
        "rules": (_ARR_NULL, list, False),
        "sensitivities": (_ARR_NULL, list, False),
        "tuning_trajectories": (_ARR_NULL, list, False),
        "citations": (_ARR_NULL, list, False),
        "notes": (_ARR_NULL, list, False),
        "derived": (_BOOL_NULL, bool, False),
        "not_a_solver_result": (_BOOL_NULL, bool, False),
        "error": (_STR_NULL, str, False),
    },
    "dkb_accelerate": {
        "ok": (_BOOL, bool, True),
        "schema": (_STR_NULL, str, False),
        "template": (_STR_NULL, str, False),
        "n_total_facets": (_INT_NULL, int, False),
        "n_good_facets": (_INT_NULL, int, False),
        "n_bad_facets": (_INT_NULL, int, False),
        "parameter_ranges": (_OBJ_NULL, dict, False),
        "basins": (_ARR_NULL, list, False),
        "dimension_hints": (_ARR_NULL, list, False),
        "caution_zones": (_ARR_NULL, list, False),
        "multifidelity_map": (_OBJ_NULL, dict, False),
        "derived": (_BOOL_NULL, bool, False),
        "not_a_solver_result": (_BOOL_NULL, bool, False),
        "error": (_STR_NULL, str, False),
    },
    "dkb_nearest_eval": {
        "ok": (_BOOL, bool, True),
        "schema": (_STR_NULL, str, False),
        "template": (_STR_NULL, str, False),
        "query": (_OBJ_NULL, dict, False),
        "shared_dims": (_ARR_NULL, list, False),
        "n_candidates": (_INT_NULL, int, False),
        "neighbors": (_ARR_NULL, list, False),
        "estimate": (_OBJ_NULL, dict, False),
        "derived": (_BOOL_NULL, bool, False),
        "not_a_solver_result": (_BOOL_NULL, bool, False),
        "error": (_STR_NULL, str, False),
    },
    "dkb_wave_search": {
        "ok": (_BOOL, bool, True),
        "mode": (_STR_NULL, str, False),
        "kind": (_STR_NULL, str, False),
        "total": (_INT, int, True),
        "hits": (_ARR_OBJ, list, True),
        "error": (_STR_NULL, str, False),
    },
    "dkb_jacobian": {
        "ok": (_BOOL, bool, True),
        "schema": (_STR_NULL, str, False),
        "template": (_STR_NULL, str, False),
        "n_eval_points": (_INT_NULL, int, False),
        "n_groups": (_INT_NULL, int, False),
        "entries": (_ARR_NULL, list, False),
        "by_metric": (_OBJ_NULL, dict, False),
        "derived": (_BOOL_NULL, bool, False),
        "not_a_solver_result": (_BOOL_NULL, bool, False),
        "error": (_STR_NULL, str, False),
    },
    "dkb_waveform_features": {
        "ok": (_BOOL, bool, True),
        "asset_id": (_STR_NULL, str, False),
        "derived": (_BOOL_NULL, bool, False),
        "not_a_solver_result": (_BOOL_NULL, bool, False),
        "error": (_STR_NULL, str, False),
    },
    "dkb_consolidate_summary": {
        "ok": (_BOOL, bool, True),
        "schema": (_STR_NULL, str, False),
        "template": (_STR_NULL, str, False),
        "n_templates": (_INT_NULL, int, False),
        "templates": (_ARR_NULL, list, False),
        "n_facets": (_INT_NULL, int, False),
        "derived": (_BOOL_NULL, bool, False),
        "not_a_solver_result": (_BOOL_NULL, bool, False),
        "error": (_STR_NULL, str, False),
    },
    "dkb_compare_curves": {
        "ok": (_BOOL, bool, True),
        "overlap_band_ghz": (_ARR_NULL, list, False),
        "grid_points": (_INT_NULL, int, False),
        "s11_db_rmse": ({"type": ["number", "null"]}, float, False),
        "s11_db_mae": ({"type": ["number", "null"]}, float, False),
        "s11_db_corr": ({"type": ["number", "null"]}, float, False),
        "delta": (_OBJ_NULL, dict, False),
        "derived": (_BOOL_NULL, bool, False),
        "not_a_solver_result": (_BOOL_NULL, bool, False),
        "error": (_STR_NULL, str, False),
    },
    "dkb_dimensionless_analogs": {
        "ok": (_BOOL, bool, True),
        "schema": (_STR_NULL, str, False),
        "derived": (_BOOL_NULL, bool, False),
        "not_a_solver_result": (_BOOL_NULL, bool, False),
        "derived_method": (_STR_NULL, str, False),
        "solver_check_required": (_BOOL_NULL, bool, False),
        "warning": (_STR_NULL, str, False),
        "query": (_OBJ_NULL, dict, False),
        "analogs": (_ARR_NULL, list, False),
        "projected_starting_ranges": (_OBJ_NULL, dict, False),
        "citations": (_ARR_NULL, list, False),
        "candidate_count": (_INT_NULL, int, False),
        "returned_count": (_INT_NULL, int, False),
        "error": (_STR_NULL, str, False),
    },
    "dkb_fidelity_bias": {
        "ok": (_BOOL, bool, True),
        "schema": (_STR_NULL, str, False),
        "derived": (_BOOL_NULL, bool, False),
        "not_a_solver_result": (_BOOL_NULL, bool, False),
        "derived_method": (_STR_NULL, str, False),
        "template": (_STR_NULL, str, False),
        "allow_fake": (_BOOL_NULL, bool, False),
        "include_unverified": (_BOOL_NULL, bool, False),
        "facets_considered": (_INT_NULL, int, False),
        "excluded_fake": (_INT_NULL, int, False),
        "tier_summaries": (_OBJ_NULL, dict, False),
        "pairs": (_ARR_NULL, list, False),
        "error": (_STR_NULL, str, False),
    },
    "dkb_hypergraph_impact": {
        "ok": (_BOOL, bool, True),
        "schema": (_STR_NULL, str, False),
        "derived": (_BOOL_NULL, bool, False),
        "not_a_solver_result": (_BOOL_NULL, bool, False),
        "derived_method": (_STR_NULL, str, False),
        "solver_check_required": (_BOOL_NULL, bool, False),
        "template": (_STR_NULL, str, False),
        "allow_fake": (_BOOL_NULL, bool, False),
        "filters": (_OBJ_NULL, dict, False),
        "cohort_a": (_OBJ_NULL, dict, False),
        "cohort_b": (_OBJ_NULL, dict, False),
        "metric_deltas": (_OBJ_NULL, dict, False),
        "failure_cluster_deltas": (_ARR_NULL, list, False),
        "newly_triggered_rules": (_ARR_NULL, list, False),
        "resolved_rules": (_ARR_NULL, list, False),
        "contested_notes": (_ARR_NULL, list, False),
        "validated_notes": (_ARR_NULL, list, False),
        "citations": (_OBJ_NULL, dict, False),
        "error": (_STR_NULL, str, False),
    },
    "dkb_antenna_patterns": {
        "ok": (_BOOL, bool, True),
        "total": (_INT_NULL, int, False),
        "limit": (_INT_NULL, int, False),
        "found": (_BOOL_NULL, bool, False),
        "asset_id": (_STR_NULL, str, False),
        "fields": (_OBJ_NULL, dict, False),
        "patterns": (_ARR_NULL, list, False),
        "error": (_STR_NULL, str, False),
    },
    "dkb_robustness": {
        "ok": (_BOOL, bool, True),
        "template": (_STR_NULL, str, False),
        "metric": (_STR_NULL, str, False),
        "derived": (_BOOL_NULL, bool, False),
        "not_a_solver_result": (_BOOL_NULL, bool, False),
        "error": (_STR_NULL, str, False),
    },
    "dkb_sparam_hygiene": {
        "ok": (_BOOL, bool, True),
        "asset_id": (_STR_NULL, str, False),
        "derived": (_BOOL_NULL, bool, False),
        "not_a_solver_result": (_BOOL_NULL, bool, False),
        "error": (_STR_NULL, str, False),
    },
    "dkb_compat": {
        "ok": (_BOOL, bool, True),
        "folder": (_STR_NULL, str, False),
        "total_files": (_INT_NULL, int, False),
        "total_bytes": (_INT_NULL, int, False),
        "truncated": (_BOOL_NULL, bool, False),
        "by_connector": (_OBJ_NULL, dict, False),
        "by_extension": (_OBJ_NULL, dict, False),
        "catalog_only_exts": (_ARR_NULL, list, False),
        "recommended_extras": (_ARR_NULL, list, False),
        "error": (_STR_NULL, str, False),
    },
    "dkb_manifest": {
        "ok": (_BOOL, bool, True),
        "schema_version": (_STR_NULL, str, False),
        "name": (_STR_NULL, str, False),
        "package": (_STR_NULL, str, False),
        "version": (_STR_NULL, str, False),
        "local_first": (_BOOL_NULL, bool, False),
        "zero_external_rfauto_import": (_BOOL_NULL, bool, False),
        "entry_points": (_OBJ_NULL, dict, False),
        "features": (_OBJ_NULL, dict, False),
        "mcp": (_OBJ_NULL, dict, False),
        "connectors": (_OBJ_NULL, dict, False),
        "library": (_OBJ_NULL, dict, False),
        "derived": (_BOOL_NULL, bool, False),
        "not_a_solver_result": (_BOOL_NULL, bool, False),
        "error": (_STR_NULL, str, False),
    },
    "dkb_discover_tools": {
        "ok": (_BOOL, bool, True),
        "query": (_STR_NULL, str, False),
        "category": (_STR_NULL, str, False),
        "total_available": (_INT_NULL, int, False),
        "matched": (_INT_NULL, int, False),
        "tools": (_ARR_NULL, list, False),
        "derived": (_BOOL_NULL, bool, False),
        "not_a_solver_result": (_BOOL_NULL, bool, False),
        "error": (_STR_NULL, str, False),
    },
    "dkb_design_brief": {
        "ok": (_BOOL, bool, True),
        "template": (_STR_NULL, str, False),
        "band": (_STR_NULL, str, False),
        "substrate": (_STR_NULL, str, False),
        "sections": (_OBJ_NULL, dict, False),
        "warnings": (_ARR_NULL, list, False),
        "citations": (_ARR_NULL, list, False),
        "derived": (_BOOL_NULL, bool, False),
        "is_health_verdict": (_BOOL_NULL, bool, False),
        "not_a_solver_result": (_BOOL_NULL, bool, False),
        "error": (_STR_NULL, str, False),
    },
    "dkb_convergence": {
        "ok": (_BOOL, bool, True),
        "total_candidates_scanned": (_INT_NULL, int, False),
        "total_parsed": (_INT_NULL, int, False),
        "converged_count": (_INT_NULL, int, False),
        "non_converged_count": (_INT_NULL, int, False),
        "unknown_convergence_count": (_INT_NULL, int, False),
        "energy_trapped_count": (_INT_NULL, int, False),
        "diverged_count": (_INT_NULL, int, False),
        "flag_counts": (_OBJ_NULL, dict, False),
        "records": (_ARR_NULL, list, False),
        "is_health_verdict": (_BOOL_NULL, bool, False),
        "derived": (_BOOL_NULL, bool, False),
        "not_a_solver_result": (_BOOL_NULL, bool, False),
        "error": (_STR_NULL, str, False),
    },
    "dkb_compare_parts": {
        "ok": (_BOOL, bool, True),
        "parts": (_ARR_NULL, list, False),
        "metrics": (_ARR_NULL, list, False),
        "matrix": (_OBJ_NULL, dict, False),
        "coverage": (_OBJ_NULL, dict, False),
        "conflicts": (_ARR_NULL, list, False),
        "derived": (_BOOL_NULL, bool, False),
        "not_a_solver_result": (_BOOL_NULL, bool, False),
        "error": (_STR_NULL, str, False),
    },
    "dkb_solver_hints": {
        "ok": (_BOOL, bool, True),
        "schema_version": (_STR_NULL, str, False),
        "derived": (_BOOL_NULL, bool, False),
        "not_a_solver_result": (_BOOL_NULL, bool, False),
        "template": (_STR_NULL, str, False),
        "recommended_plugins": (_ARR_NULL, list, False),
        "seed_anchors_hz": (_ARR_NULL, list, False),
        "source_asset_ids": (_ARR_NULL, list, False),
        "error": (_STR_NULL, str, False),
    },
    "dkb_export_targets": {
        "ok": (_BOOL, bool, True),
        "schema_version": (_STR_NULL, str, False),
        "derived": (_BOOL_NULL, bool, False),
        "not_a_solver_result": (_BOOL_NULL, bool, False),
        "template": (_STR_NULL, str, False),
        "band_ghz": (_ARR_NULL, list, False),
        "prior_points": (_ARR_NULL, list, False),
        "error": (_STR_NULL, str, False),
    },
    "dkb_diagnose_symptom": {
        "ok": (_BOOL, bool, True),
        "schema_version": (_STR_NULL, str, False),
        "derived": (_BOOL_NULL, bool, False),
        "not_a_solver_result": (_BOOL_NULL, bool, False),
        "is_health_verdict": (_BOOL_NULL, bool, False),
        "matched_archetypes": (_ARR_NULL, list, False),
        "matching_assets": (_ARR_NULL, list, False),
        "refuted_edges": (_ARR_NULL, list, False),
        "error": (_STR_NULL, str, False),
    },
    "dkb_hygiene_audit": {
        "ok": (_BOOL, bool, True),
        "schema_version": (_STR_NULL, str, False),
        "derived": (_BOOL_NULL, bool, False),
        "not_a_solver_result": (_BOOL_NULL, bool, False),
        "physics_audit_status": (_STR_NULL, str, False),
        "missing_or_corrupt": (_ARR_NULL, list, False),
        "convergence_failures": (_ARR_NULL, list, False),
        "coverage_gaps": (_ARR_NULL, list, False),
        "poison_samples": (_ARR_NULL, list, False),
        "quarantined_asset_ids": (_ARR_NULL, list, False),
        "error": (_STR_NULL, str, False),
    },
    "dkb_inspect_rfpack": {
        "ok": (_BOOL, bool, True),
        "schema_version": (_STR_NULL, str, False),
        "bundle_type": (_STR_NULL, str, False),
        "integrity_status": (_STR_NULL, str, False),
        "touchstone": (_STR_NULL, str, False),
        "touchstone_sha256": (_STR_NULL, str, False),
        "present_files": (_ARR_NULL, list, False),
        "error": (_STR_NULL, str, False),
    },
    "dkb_export_trajectories": {
        "ok": (_BOOL, bool, True),
        "out_path": (_STR_NULL, str, False),
        "format": (_STR_NULL, str, False),
        "verified_only": (_BOOL_NULL, bool, False),
        "emitted": (_INT_NULL, int, False),
        "bytes_written": (_INT_NULL, int, False),
        "deduped_count": (_INT_NULL, int, False),
        "failure_mode_counts": (_OBJ_NULL, dict, False),
        "excluded_nda": (_INT_NULL, int, False),
        "excluded_unverified": (_INT_NULL, int, False),
        "excluded_refuted": (_INT_NULL, int, False),
        "derived": (_BOOL_NULL, bool, False),
        "not_a_solver_result": (_BOOL_NULL, bool, False),
        "error": (_STR_NULL, str, False),
    },
    "dkb_wave_fingerprint": {
        "ok": (_BOOL, bool, True),
        "has_features": (_BOOL_NULL, bool, False),
        "detected_mode": (_STR_NULL, str, False),
        "poles": (_ARR_NULL, list, False),
        "zeros": (_ARR_NULL, list, False),
        "fingerprint_summary": (_OBJ_NULL, dict, False),
        "derived": (_BOOL_NULL, bool, False),
        "not_a_solver_result": (_BOOL_NULL, bool, False),
        "is_health_verdict": (_BOOL_NULL, bool, False),
        "error": (_STR_NULL, str, False),
    },
}

_OUTPUT_MODELS: dict[str, Any] = {}


def output_schema_for(tool_name: str) -> dict[str, Any] | None:
    """The JSON Schema a tool's ``structuredContent`` satisfies, or None for the rest."""
    shape = _OUTPUT_SHAPES.get(tool_name)
    if shape is None:
        return None
    return {
        "title": f"{tool_name} result",
        "type": "object",
        "required": [key for key, (_fragment, _py, required) in shape.items() if required],
        "properties": {key: fragment for key, (fragment, _py, _required) in shape.items()},
        "additionalProperties": True,
    }


_WRITERS = ("dkb_scan", "dkb_record_note", "dkb_read_file", "dkb_hygiene_audit", "dkb_export_trajectories")
# A scan or single-file read repeated changes nothing; a note recorded twice is two notes.
TOOL_META: dict[str, dict[str, Any]] = {
    name: {
        "annotations": _WRITE if name in _WRITERS else _READ,
        "output_schema": output_schema_for(name),
    }
    for name in (
        "dkb_status", "dkb_coverage", "dkb_search", "dkb_get", "dkb_stats",
        "dkb_prior_pack", "dkb_prior_spec", "dkb_compare", "dkb_find_design",
        "dkb_context", "dkb_graph", "dkb_graph_neighbors", "dkb_scan", "dkb_diagnose", "dkb_verify_citations",
        "dkb_pareto_front", "dkb_transfer_prior", "dkb_record_note",
        "dkb_read_file", "dkb_case", "dkb_accelerate", "dkb_nearest_eval", "dkb_wave_search",
        "dkb_jacobian", "dkb_waveform_features", "dkb_consolidate_summary", "dkb_compare_curves",
        "dkb_dimensionless_analogs", "dkb_fidelity_bias", "dkb_hypergraph_impact", "dkb_antenna_patterns",
        "dkb_features", "dkb_search_explain", "dkb_browse_tree", "dkb_note_conflicts",
        "dkb_failure_radar", "dkb_em_manifold", "dkb_knowledge_gap", "dkb_design_lineage",
        "dkb_auto_dossier", "dkb_bench_diagnose",
        "dkb_robustness", "dkb_sparam_hygiene", "dkb_compat",
        "dkb_manifest", "dkb_discover_tools", "dkb_design_brief",
        "dkb_convergence", "dkb_compare_parts",
        "dkb_solver_hints", "dkb_export_targets", "dkb_diagnose_symptom",
        "dkb_hygiene_audit", "dkb_inspect_rfpack", "dkb_export_trajectories", "dkb_wave_fingerprint",
    )
}
TOOL_META["dkb_record_note"]["annotations"] = {**_WRITE, "idempotent_hint": False}


def _output_model(tool_name: str) -> Any:
    """A pydantic model for the same shape: what the SDK validates tool results against."""
    if tool_name in _OUTPUT_MODELS:
        return _OUTPUT_MODELS[tool_name]
    shape = _OUTPUT_SHAPES.get(tool_name)
    if shape is None:
        return None
    from pydantic import BaseModel, ConfigDict, Field, create_model

    fields: dict[str, Any] = {}
    for key, (_fragment, annotation, required) in shape.items():
        pytype = annotation | None if annotation is not None else Any
        default = ... if required else None
        if hasattr(BaseModel, key):
            fields[f"{key}_field"] = (pytype, Field(default=default, alias=key))
        else:
            fields[key] = (pytype, default)
    model = create_model(
        f"{tool_name}_output",
        __config__=ConfigDict(extra="allow", populate_by_name=True),
        **fields,
    )
    _OUTPUT_MODELS[tool_name] = model
    return model


def annotations_for(tool_name: str) -> Any:
    """The ``ToolAnnotations`` for one tool, or None when the tool is unknown here."""
    entry = TOOL_META.get(tool_name)
    if entry is None:
        return None
    from mcp_types import ToolAnnotations

    return ToolAnnotations(**entry["annotations"])


def apply_tool_meta(server: Any) -> list[str]:
    """Put the annotations and output schemas onto an ``MCPServer``'s tools.

    Call once, after the tools are registered and before the first
    ``tools/list`` reaches a client. Annotations are only set when the tool
    was registered without any. For the four tools with an output schema,
    the schema is published and results are validated against a matching
    pydantic model from then on. Returns the tool names that were touched.
    """
    touched: list[str] = []
    for name, entry in TOOL_META.items():
        tool = server._tool_manager.get_tool(name)  # the seam this SDK version offers for this
        if tool is None:
            continue
        if entry.get("annotations") and tool.annotations is None:
            tool.annotations = annotations_for(name)
        schema = output_schema_for(name) if entry.get("output_schema") else None
        if schema is not None:
            tool.fn_metadata.output_schema = schema
            model = _output_model(name)
            if model is not None:
                tool.fn_metadata.output_model = model
        touched.append(name)
    return touched


def validate_result(tool_name: str, result: Any) -> list[str]:
    """Problems of a tool result against its output schema; empty when it is fine."""
    schema = output_schema_for(tool_name)
    if schema is None:
        return []
    from jsonschema import Draft202012Validator

    validator = Draft202012Validator(schema)
    problems = []
    for error in sorted(validator.iter_errors(result), key=lambda item: [str(p) for p in item.absolute_path]):
        where = ".".join(str(part) for part in error.absolute_path) or "result"
        problems.append(f"{where}: {error.message}")
    return problems


def resource_links(store: Store, hits: list[dict[str, Any]], limit: int = 5) -> list[dict[str, Any]]:
    """Lightweight link objects for search hits, instead of their full text.

    Each dict is shaped like the SDK's ``ResourceLink`` content block (the
    MCP ``resource_link`` type): build one with
    ``mcp_types.ResourceLink.model_validate(link)`` to put it into
    unstructured content, or carry the dicts inside a structured result.
    Reading the link fetches ``dkb://asset/{asset_id}``.
    """
    links: list[dict[str, Any]] = []
    for hit in hits:
        if len(links) >= max(1, int(limit)):
            break
        asset_id = str(hit.get("asset_id") or "").strip()
        if not asset_id or store.get_asset(asset_id) is None:
            continue
        snippet = " ".join(str(hit.get("snippet") or "").split())
        links.append({
            "type": "resource_link",
            "uri": f"dkb://asset/{asset_id}",
            "name": str(hit.get("title") or asset_id),
            "description": snippet[:200],
            "mimeType": "application/json",
        })
    return links


# ------------------------------------------------------------------ resources
def asset_resource(store: Store, asset_id: str) -> str:
    """``dkb://asset/{asset_id}``: the asset in full, with the files it came from."""
    asset = store.get_asset(asset_id)
    if asset is None:
        return json.dumps(
            {"error": f"no such asset: {asset_id}", "asset_id": asset_id}, ensure_ascii=False
        )
    return json.dumps(asset, ensure_ascii=False, indent=2, default=str)


def template_summary(store: Store, name: str) -> str:
    """``dkb://template/{name}/summary``: the capability card of a template family."""
    resolved = _resolve_template(store, name)
    if resolved is None:
        known = sorted(_known_templates(store))
        shown = ", ".join(known[:20]) + (f" (+{len(known) - 20} more)" if len(known) > 20 else "")
        return (
            f"No template family matching {name!r} is recorded in this library.\n\n"
            f"Template families on record: {shown or 'none'}."
        )

    lines = [f"# {resolved}", ""]
    asset = _template_asset(store, resolved)
    if asset is not None:
        fields = asset.get("fields") or {}
        files = _file_lines(asset)
        lines += [
            f"## Capability card ({asset['asset_id']})",
            "",
            f"Title: {asset['title']}",
        ]
        for key in ("f0_ghz", "n_ports", "topology", "params", "nominal_params", "substrate"):
            if fields.get(key) is not None:
                lines.append(f"- {key}: {json.dumps(fields[key], ensure_ascii=False, default=str)}")
        lines += [f"- source: {files or 'no file on record'}", ""]
    else:
        lines += ["## Capability card", "", "No template card asset is recorded for this family.", ""]

    rankings = _sensitivity_rankings(store, resolved)
    if rankings:
        lines += ["## Recorded sensitivity", ""]
        for item in rankings:
            ranking = ", ".join(
                f"{entry.get('param')}" for entry in (item["fields"].get("ranking") or [])[:8]
                if isinstance(entry, dict)
            )
            lines += [
                f"- {item['asset_id']} (method {item['fields'].get('method') or 'not recorded'}): "
                f"{ranking or 'no parameters ranked'}",
                f"  source: {_file_lines(item)}",
            ]
        lines.append("")
    else:
        lines += ["## Recorded sensitivity", "", "None recorded for this family.", ""]

    lines += ["## Priors (from recorded points)", ""]
    from .service import prior_pack

    pack = prior_pack(store, resolved)
    lines.append(f"- candidate points recorded: {pack['n_candidates']}")
    if pack["recorded_bounds"]:
        spans = ", ".join(
            f"{key} {span['low']:g}..{span['high']:g}" for key, span in pack["recorded_bounds"].items()
        )
        lines.append(f"- recorded search bounds: {spans}")
    where = store.asset_files([point["asset_id"] for point in pack["points"][:3]])
    for point in pack["points"][:3]:
        source = "; ".join(
            f"{item['root']}:{item['rel_path']}" for item in where.get(point["asset_id"], [])[:2]
        )
        lines.append(
            f"- point {point['asset_id']}: params {json.dumps(point['params'])}, "
            f"cost {point['cost']} ({point['fidelity_tier']})"
            + (f", source: {source}" if source else "")
        )
    if pack["notes"]:
        lines.append(f"- {'; '.join(pack['notes'][:3])}")
    lines.append("")

    from .priors import outcome_points_pack

    outcomes = outcome_points_pack(store, resolved, metric_key=None)  # any recorded outcome counts
    if outcomes["points"]:
        lines += [
            f"{len(outcomes['points'])} run(s) also record an outcome metric "
            f"(asset ids: {', '.join(item['asset_id'] for item in outcomes['points'][:5])}).",
            "",
        ]

    rules = _rules_for_template(store, resolved)
    if rules:
        lines += ["## Rules that apply", ""]
        for rule in rules:
            lines += [
                f"- {rule['fields'].get('id') or rule['asset_id']}: "
                f"{rule['fields'].get('description') or rule['title']}",
                f"  source: {_file_lines(rule)}",
            ]
        lines.append("")
    else:
        lines += ["## Rules that apply", "", "None on record for this family.", ""]

    from .memory import notes_for

    notes = notes_for(store, template=resolved)
    if notes:
        lines += ["## Approved design notes", ""]
        for note in notes:
            lines.append(f"- note {note['note_id']}: {note['claim']}")
            for item in note["evidence"]:
                owner = item.get("asset") or {}
                lines.append(
                    f"  evidence: {item['quote']!r} in asset {item['asset_id']} "
                    f"({owner.get('kind')}, {_file_lines(owner) or 'no file on record'})"
                )
        lines.append("")
    else:
        lines += ["## Approved design notes", "", "None approved yet.", ""]
    return "\n".join(lines)


def prior_resource(store: Store, template: str) -> str:
    """``dkb://prior/{template}``: the prior pack summary of a template family."""
    resolved = _resolve_template(store, template)
    if resolved is None:
        known = sorted(_known_templates(store))
        return json.dumps(
            {
                "error": f"no template family matching {template!r} is recorded",
                "requested": template,
                "known_templates": known[:50],
            },
            ensure_ascii=False,
        )
    from .service import prior_pack

    return json.dumps(prior_pack(store, resolved), ensure_ascii=False, indent=2, default=str)


def rules_resource(store: Store, topic: str) -> str:
    """``dkb://rules/{topic}``: the recorded rules on a symptom, a category, or a family."""
    wanted = str(topic or "").strip()
    rules = _all_rules(store)
    if not rules:
        return "No troubleshooting rules are recorded in this library."
    if not wanted:
        scored = [(1, rule) for rule in rules[:10]]
    else:
        scored = sorted(((_rule_score(rule, wanted), rule) for rule in rules),
                        key=lambda item: -item[0])
        scored = [(score, rule) for score, rule in scored if score > 0]
    if not scored:
        categories = sorted({str(rule["fields"].get("category") or "") for rule in rules} - {""})
        return (
            f"No recorded rule matches the topic {wanted!r}. Categories on record: "
            f"{', '.join(categories[:20]) or 'none'}. A topic can be a symptom word, a "
            f"category, or a template family."
        )
    lines = [f"# Rules: {wanted}", ""]
    for _score, rule in scored[:10]:
        fields = rule["fields"]
        lines += [
            f"## {fields.get('id') or rule['asset_id']}: {fields.get('description') or rule['title']}",
            "",
        ]
        for key in ("category", "formula", "example", "hint", "applicable_models"):
            if fields.get(key) not in (None, "", []):
                lines.append(f"- {key}: {json.dumps(fields[key], ensure_ascii=False, default=str)}")
        lines += [f"- asset: {rule['asset_id']}", f"- source: {_file_lines(rule)}", ""]
    return "\n".join(lines)


def register(
    server: Any,
    store: Store,
    lock: threading.RLock | None = None,
    *,
    profile: str = "full",
) -> None:
    """Register the read-only resources and the workflow prompts on an ``MCPServer``."""
    guard = lock if lock is not None else contextlib.nullcontext()
    full_profile = profile == "full"

    @server.resource(
        "dkb://asset/{asset_id}",
        name="dkb_asset",
        description="One recorded asset in full: its text, its fields, and the files it came from.",
        mime_type="application/json",
    )
    def dkb_asset(asset_id: str) -> str:
        with guard:
            return asset_resource(store, asset_id)

    @server.resource(
        "dkb://template/{name}/summary",
        name="dkb_template_summary",
        description=(
            "The capability card of a template family: the template asset, the recorded "
            "sensitivity ranking, recorded bounds, a prior summary, the rules that apply, "
            "and the approved design notes."
        ),
        mime_type="text/markdown",
    )
    def dkb_template_summary(name: str) -> str:
        with guard:
            return template_summary(store, name)

    @server.resource(
        "dkb://prior/{template}",
        name="dkb_prior",
        description="The prior pack of a template family: recorded design points, ranked, with provenance.",
        mime_type="application/json",
    )
    def dkb_prior(template: str) -> str:
        with guard:
            return prior_resource(store, template)

    @server.resource(
        "dkb://rules/{topic}",
        name="dkb_rules",
        description="The recorded troubleshooting rules on a symptom, a category, or a template family.",
        mime_type="text/markdown",
    )
    def dkb_rules(topic: str) -> str:
        with guard:
            return rules_resource(store, topic)

    @server.prompt(
        name="rf-design-kickoff",
        description=(
            "The workflow for starting an RF design: what to read from the library first, which "
            "tools in which order, and what must be cited. Arguments: template (required, the "
            "template family, e.g. wilkinson_power_divider), band (optional, e.g. 2.3-2.5 GHz), "
            "substrate (optional, as recorded, e.g. rogers4350b_h0.508)."
        ),
    )
    def rf_design_kickoff(template: str, band: str = "", substrate: str = "") -> str:
        scope = f" for the template family {template}"
        if band:
            scope += f" in the band {band}"
        if substrate:
            scope += f" on substrate {substrate}"
        with guard:
            runs = _count_runs(store, template)
        known = f"The library records {runs} run(s) for this family." if runs else (
            "No run of this family is recorded yet: say so plainly and work from the closest family."
        )
        if not full_profile:
            return f"""You are starting an RF/microwave design{scope}. Work from the library; never invent a value.

1. Read the capability card first: the resource dkb://template/{template}/summary. It holds the
   recorded topology, the sensitivity ranking, the recorded bounds, the rules that apply, and the
   approved design notes. Read any asset it names with dkb://asset/{{asset_id}}.
2. Build a budgeted Worked-Case Card with dkb_case (template: "{template}") and an acceleration plan
   with dkb_accelerate (template: "{template}") to inspect best examples, anti-patterns, basins,
   parameter ranges, and dimension hints.
3. Page through dkb_search with kinds and where filters for any supporting runs, rules, or passages
   not covered by the case card, and read full records with dkb_get.
4. For S-parameter spec matching or curve similarity, run dkb_wave_search. If a specific unindexed
   file is needed, ingest it on demand with dkb_read_file.
5. Every number or claim you state must come from an asset: before presenting, verify your quotes
   with dkb_verify_citations (each entry: asset_id, quote; the quote must be verbatim). If a
   verification fails, drop the claim or read the asset again.

Current library state: {known}
"""
        return f"""You are starting an RF/microwave design{scope}. Work from the library; never invent a value.

1. Read the capability card first: the resource dkb://template/{template}/summary. It holds the
   recorded topology, the sensitivity ranking, the recorded bounds, the rules that apply, and the
   approved design notes. Read any asset it names with dkb://asset/{{asset_id}}.
2. Gather the surrounding material with dkb_context (query: "{template} {band} {substrate}"), then
   page through dkb_search with kinds and where filters for anything it missed.
3. Ask dkb_prior_pack for the historical design points of this family. Read the pack's notes: which
   points were excluded (stand-in channel, other fidelity), which substrate the points were recorded
   on, and whether a cost is comparable across objectives. Points are records, not recommendations.
4. If an optimizer will run, ask dkb_prior_spec for the ready-to-use prior distributions, the drift
   guard, and diverse seeds; check its drift_guard before tightening anything.
5. Ask dkb_find_design for recorded designs that already meet the target specs, and dkb_compare for
   the closest two.
6. Every number or claim you state must come from an asset: before presenting, verify your quotes
   with dkb_verify_citations (each entry: asset_id, quote; the quote must be verbatim). If a
   verification fails, drop the claim or read the asset again.
7. Record what you conclude as a design note with dkb_record_note: the claim, and evidence items
   with verbatim quotes from library assets. A note you write through that tool waits for a person
   to approve it; a person approves it with the library's review commands. Nothing unapproved
   reaches future searches.

Current library state: {known}
"""

    @server.prompt(
        name="rf-debug-s-param",
        description=(
            "The workflow for diagnosing an S-parameter anomaly: rules and sensitivities first, "
            "citation verification before any conclusion. Arguments: symptom (required, what is "
            "wrong, e.g. 'S11 resonance is high in band'), template (optional, the template family)."
        ),
    )
    def rf_debug_s_param(symptom: str, template: str = "") -> str:
        family = f" of the {template} family" if template else ""
        if not full_profile:
            return f"""You are debugging an S-parameter anomaly{family}: {symptom}.

1. Search recorded rules, sensitivity reports, and similar runs with dkb_search (and call dkb_case
   for the template family if known, plus dkb_accelerate for empirical parameter ranges and caution zones).
2. Read the rules that apply from dkb://rules/{template or symptom}; read any cited asset in full
   with dkb://asset/{{asset_id}} or dkb_get before you rely on it. A rule is a recorded hint, not a proof.
3. Compare the anomalous curve against indexed signatures with dkb_wave_search (mode "diagnose" or
   "similar"), or ingest a new curve file on demand with dkb_read_file before comparing.
4. Before stating any cause or fix, verify every quote you will cite with dkb_verify_citations. A
   quote that does not verify cannot back a conclusion; drop the conclusion instead of the check.
"""
        return f"""You are debugging an S-parameter anomaly{family}: {symptom}.

1. Call dkb_diagnose with this symptom (and the template family if you know it). It brings the
   recorded troubleshooting rules, the sensitivity ranking of the family, bounded prior ranges, and
   a citations list.
2. Read the rules that apply from dkb://rules/{template or symptom}; read any cited asset in full
   with dkb://asset/{{asset_id}} before you rely on it. A rule is a recorded hint, not a proof.
3. Check the recommended parameter bounds against the recorded points (dkb_prior_pack). If the best
   points sit against a bound of the recorded search box, the recorded range may cut off the
   optimum: the diagnose result says so when it does.
4. Before stating any cause or fix, verify every quote you will cite with dkb_verify_citations. A
   quote that does not verify cannot back a conclusion; drop the conclusion instead of the check.
5. When a measurement or a later run confirms or overturns what the library currently says, record
   it: dkb_record_note with the claim and evidence items quoting the assets verbatim. If the new
   finding contradicts an approved note, say so to the person reviewing it; the old note is
   superseded, not edited. People's conclusions already on record appear through the template
   summary resource under "Approved design notes" -- read them before you re-derive them.
"""

    @server.prompt(
        name="rf-post-run-review",
        description=(
            "What to record after a simulation finished: reading the run, verifying quotes, and "
            "writing a design note that cites its evidence. Argument: asset_id (required, the run "
            "id or asset id of the finished simulation)."
        ),
    )
    def rf_post_run_review(asset_id: str) -> str:
        if not full_profile:
            return f"""A simulation finished; its record is {asset_id} in the library. Summarize what it taught.

1. Read the run in full: dkb_get with the asset id (or dkb_search by run id first if you only have
   the folder name). Note the recorded params, the cost, the outcome metrics, and the recorded
   checks -- all as the run wrote them, with the file they came from.
2. Compare with what was known: build the family's Worked-Case Card with dkb_case and check
   optimization basins/ranges with dkb_accelerate (plus dkb://template/{{template}}/summary for
   approved design notes and recorded sensitivity).
3. If the run produced a new S-parameter file not yet indexed, read it with dkb_read_file and check
   closest historical curves with dkb_wave_search.
4. Decide what is genuinely new: a parameter range that worked, a rule confirmed or broken, or a
   shift compared with earlier runs.
5. Verify your final summary's quotes with dkb_verify_citations before you hand it over.
"""
        return f"""A simulation finished; its record is {asset_id} in the library. Record what it taught.

1. Read the run in full: dkb_get with the asset id (or dkb_search by run id first if you only have
   the folder name). Note the recorded params, the cost, the outcome metrics, and the recorded
   checks -- all as the run wrote them, with the file they came from.
2. Compare with what was known: dkb_context for the family, and the template summary resource for
   the approved design notes and the recorded sensitivity.
3. Decide what is genuinely new: a parameter range that worked, a rule confirmed or broken, a
   comparison with an earlier run (dkb_compare side by side).
4. Write it as a design note with dkb_record_note: one clear claim, and evidence items that quote
   the supporting assets verbatim ({asset_id} among them). The quote is checked against the asset's
   text or fields before the note is stored; a quote that is not there refuses the note.
5. If your finding overturns an existing approved note, do not argue with it in prose: write the new
   note, then tell the person reviewing that the old note (give its id) should be superseded by the
   new one. The library never edits history; it retires it with a reason.
6. Verify your final summary's quotes with dkb_verify_citations before you hand it over.
"""


# ------------------------------------------------------------------ internals
def _normalize_tpl(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(name or "").lower())


def _known_templates(store: Store) -> set[str]:
    names: set[str] = set()
    for key in ("$.template_family", "$.template"):
        for row in store.conn.execute(
            "SELECT DISTINCT json_extract(fields_json, ?) FROM assets "
            "WHERE json_extract(fields_json, ?) IS NOT NULL",
            (key, key),
        ):
            if row[0]:
                names.add(str(row[0]))
    return names


def _resolve_template(store: Store, name: str) -> str | None:
    """The recorded spelling of a family, preferring exact matches over prefix matches."""
    wanted = _normalize_tpl(name)
    if not wanted:
        return None
    candidates = sorted(_known_templates(store))
    # First pass: exact normalized match.
    for candidate in candidates:
        if _normalize_tpl(candidate) == wanted:
            return candidate
    # Second pass: unambiguous prefix match (prefer shortest candidate).
    prefix_matches = [
        candidate
        for candidate in candidates
        if (norm := _normalize_tpl(candidate)) and (norm.startswith(wanted) or wanted.startswith(norm))
    ]
    if prefix_matches:
        return min(prefix_matches, key=lambda c: (len(_normalize_tpl(c)), c))
    return None


def _rows_by_kind(store: Store, kind: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in store.conn.execute(
        "SELECT asset_id, title, text, fields_json FROM assets WHERE kind = ? ORDER BY created_at, rowid",
        (kind,),
    ):
        out.append({
            "asset_id": row["asset_id"],
            "title": row["title"],
            "text": row["text"] or "",
            "fields": json.loads(row["fields_json"] or "{}"),
            "files": store.asset_files([row["asset_id"]]).get(row["asset_id"], []),
        })
    return out


def _template_asset(store: Store, resolved: str) -> dict[str, Any] | None:
    for asset in _rows_by_kind(store, "template"):
        if str(asset["fields"].get("template") or "") == resolved:
            return asset
    wanted = _normalize_tpl(resolved)
    for asset in _rows_by_kind(store, "template"):
        if _normalize_tpl(asset["fields"].get("template")) == wanted:
            return asset
    return None


def _sensitivity_rankings(store: Store, resolved: str) -> list[dict[str, Any]]:
    wanted = _normalize_tpl(resolved)
    out = []
    for asset in _rows_by_kind(store, "sensitivity_ranking"):
        norm = _normalize_tpl(asset["fields"].get("template"))
        if norm == wanted or (norm and (norm.startswith(wanted) or wanted.startswith(norm))):
            out.append(asset)
    return out[:3]


def _rules_for_template(store: Store, resolved: str) -> list[dict[str, Any]]:
    wanted = _normalize_tpl(resolved)
    matched, everywhere = [], []
    for rule in _all_rules(store):
        models = rule["fields"].get("applicable_models")
        names = [str(item) for item in models] if isinstance(models, list) else []
        norms = [_normalize_tpl(item) for item in names if str(item).strip()]
        if not norms or "all" in [item.lower() for item in names]:
            everywhere.append(rule)
        elif any(
            norm == wanted
            or (min(len(norm), len(wanted)) >= 4 and (norm.startswith(wanted) or wanted.startswith(norm)))
            for norm in norms
            if norm
        ):
            matched.append(rule)
    return (matched or everywhere)[:8]


def _all_rules(store: Store) -> list[dict[str, Any]]:
    return _rows_by_kind(store, "rule")


def _rule_score(rule: dict[str, Any], topic: str) -> int:
    wanted = _normalize_tpl(topic)
    if not wanted:
        return 1
    score = 0
    category = _normalize_tpl(rule["fields"].get("category"))
    if category and category == wanted:
        score += 2
    models = rule["fields"].get("applicable_models")
    if isinstance(models, list):
        for item in models:
            norm = _normalize_tpl(item)
            if norm and (norm == wanted or norm in wanted or wanted in norm):
                score += 3
                break
    words = set(re.findall(r"[a-z0-9\u4e00-\u9fff]{2,}", topic.lower()))
    haystack = set(re.findall(r"[a-z0-9\u4e00-\u9fff]{2,}", rule["text"].lower()))
    score += len(words & haystack)
    return score


def _file_lines(item: dict[str, Any]) -> str:
    files = item.get("files") or []
    return "; ".join(f"{entry.get('root')}:{entry.get('rel_path')}" for entry in files[:3])


def _count_runs(store: Store, template: str) -> int:
    resolved = _resolve_template(store, template)
    if resolved is None:
        return 0
    row = store.conn.execute(
        "SELECT COUNT(*) FROM assets WHERE kind = 'design_run' "
        "AND json_extract(fields_json, '$.template_family') = ?",
        (resolved,),
    ).fetchone()
    return int(row[0])
