"""The MCP server: the library as a set of tools for any MCP client.

The tools are thin. Each one opens the library, calls the same function the
command line calls, and hands back JSON. The naming is prefixed ``dkb_`` so
that next to a design tool's two hundred tools these stay tellable apart.

Two transports:

- ``stdio``: the usual way. The client starts the process.
- ``streamable-http``: for clients that connect to a URL (a web front end, a
  remote agent). It binds to loopback only unless told otherwise.

Everything a tool returns is data the library holds. Results carry the root
and path they came from, so a caller can quote the original file.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
from pathlib import Path
from typing import Any

INSTRUCTIONS_FULL = (
    "design-kb is a local knowledge base of engineering design files: simulation runs, "
    "measurements, netlists, datasheets, papers. Use dkb_search for free text (with automatic "
    "hybrid word + vector ranking when local vectors are embedded) or structured filters, "
    "dkb_get to read one result in full (supports max_chars/offset pagination), dkb_case for a "
    "token-budgeted Worked-Case Card of a template family, dkb_accelerate for empirical "
    "optimization basins, parameter ranges and dimension hints, dkb_wave_search for S-parameter "
    "mask or curve similarity search, and dkb_read_file to ingest a single file on demand. "
    "Always search first before reading an .aedt/.aedtz file on demand (static L1 runs without "
    "launching vendor tools; L2 PyAEDT requires explicit server configuration and allow_aedt=true). "
    "In the full profile, dkb_stats and dkb_coverage summarize the library, dkb_context gathers "
    "runs, points and passages for one question, dkb_prior_pack and dkb_prior_spec provide "
    "historical points and PiBO/Optuna priors, dkb_nearest_eval runs k-NN lookup over recorded "
    "evaluations, dkb_compare compares recorded assets side by side, dkb_find_design filters by "
    "target specs, dkb_diagnose gathers troubleshooting rules and sensitivity rankings, "
    "dkb_graph_neighbors walks asset relations, dkb_pareto_front computes trade-offs (capped at "
    "50 points by default), dkb_transfer_prior scales across bands/substrates, dkb_jacobian computes "
    "within-run empirical sensitivities, dkb_waveform_features reads derived RF waveform features, "
    "dkb_consolidate_summary aggregates facets, notes and receipts, dkb_compare_curves compares two "
    "S-parameter curves inside registered roots, dkb_dimensionless_analogs projects first-order "
    "guided-wavelength starting ranges across bands/substrates, dkb_fidelity_bias profiles "
    "cross-fidelity systematic bias shifts, dkb_hypergraph_impact compares counterfactual cohort "
    "hyperedges, dkb_antenna_patterns inspects indexed radiation patterns, dkb_features lists "
    "feature flags and availability, dkb_search_explain returns Retrieval X-Ray timings and score "
    "breakdowns, dkb_browse_tree browses hierarchical document trees and drills down to passages, "
    "dkb_note_conflicts detects conflicting design notes, dkb_failure_radar clusters recurring "
    "failure patterns, dkb_em_manifold finds cross-topology analogs in the 9-D EM manifold, "
    "dkb_knowledge_gap highlights sparse coverage areas, dkb_design_lineage traces design "
    "evolution and empirical what-if deltas, dkb_auto_dossier exports reproducible design dossiers, "
    "dkb_bench_diagnose performs multimodal bench co-diagnosis, dkb_robustness computes "
    "empirical neighborhood robustness atlases, dkb_sparam_hygiene audits S-parameter passivity, "
    "reciprocity and sweep hygiene, dkb_compat inspects folder compatibility and optional parser "
    "recommendations read-only, dkb_manifest exposes the orchestrator capability manifest, "
    "dkb_discover_tools discovers MCP tools progressively, dkb_design_brief composes a one-shot "
    "pre-simulation brief, dkb_convergence summarizes HFSS/openEMS convergence telemetry, "
    "dkb_compare_parts builds citation-locked datasheet comparison matrices, "
    "dkb_solver_hints exports neutral solver_hints.json v1.0, dkb_export_targets exports neutral "
    "spec_targets.json v1.0, dkb_diagnose_symptom matches failure archetypes and refuted_by edges, "
    "dkb_hygiene_audit inspects library health and optional physics poison samples, "
    "dkb_inspect_rfpack validates .rfpack.zip bundles read-only, dkb_export_trajectories exports "
    "sanitized SFT/DPO verified design trajectories to JSONL, and dkb_record_note "
    "proposes an evidence-checked note for human review. Heavy read tools accept optional "
    "max_tokens to compact oversized responses within a caller budget. Use dkb_verify_citations to check verbatim "
    "quotes and parameter provenance before citing them. Clients invoking on-demand reads or large "
    "queries should set tool_timeout_sec >= 300. Every result names the file it came from; quote "
    "that path when you cite it. The library reports what files record and never computes physics."
)

INSTRUCTIONS_COMPACT = (
    "design-kb is a local knowledge base of engineering design files: simulation runs, "
    "measurements, netlists, datasheets, papers. This compact profile exposes 7 core tools: "
    "dkb_search for free text (with automatic hybrid word + vector ranking when local vectors "
    "are embedded) or structured filters, dkb_get to read one result in full (supports "
    "max_chars/offset pagination), dkb_case for a token-budgeted Worked-Case Card of a template "
    "family, dkb_accelerate for empirical optimization basins, parameter ranges and dimension hints, "
    "dkb_wave_search for S-parameter mask or curve similarity search, dkb_read_file to ingest a "
    "single file on demand, and dkb_verify_citations to check verbatim quotes and parameter "
    "provenance before citing them. Always search first before reading an .aedt/.aedtz file on "
    "demand (static L1 runs without launching vendor tools; L2 PyAEDT requires explicit server "
    "configuration and allow_aedt=true). Clients invoking on-demand reads or large queries should "
    "set tool_timeout_sec >= 300. Every result names the file it came from; quote that path when "
    "you cite it. The library reports what files record and never computes physics."
)

INSTRUCTIONS = INSTRUCTIONS_FULL

COMPACT_TOOLS = frozenset({
    "dkb_search",
    "dkb_get",
    "dkb_case",
    "dkb_accelerate",
    "dkb_wave_search",
    "dkb_read_file",
    "dkb_verify_citations",
})


def _paginate_text(full_text: str, max_chars: int | None, offset: int) -> dict[str, Any]:
    """Slice ``full_text`` safely with ``max_chars``/``offset`` (guards ``max_chars <= 0``)."""
    total_chars = len(full_text)
    start = max(0, int(offset))
    if max_chars is not None:
        window = max(0, int(max_chars))
        sliced = full_text[start : start + window]
        truncated = (start + window) < total_chars
        next_offset = (start + window) if (truncated and window > 0) else None
    else:
        sliced = full_text[start:]
        truncated = False
        next_offset = None
    return {
        "text": sliced,
        "text_total_chars": total_chars,
        "text_offset": start,
        "text_truncated": truncated,
        "text_next_offset": next_offset,
    }


def _load_mcp():
    try:
        from mcp.server.mcpserver import MCPServer
    except ImportError as exc:  # the core does not depend on the MCP SDK
        raise SystemExit(
            'the MCP SDK is not installed. Run: pip install -e ".[mcp]"'
        ) from exc
    return MCPServer


def build_server(home: str | Path | None = None, *, profile: str = "compact") -> Any:
    """Build the server. Split out from ``main`` so tests can drive it directly."""
    if profile not in ("compact", "full"):
        raise ValueError(f"unsupported MCP profile: {profile!r} (expected 'compact' or 'full')")
    full_profile = profile == "full"

    from . import __version__
    from .config import LibraryConfig
    from .connectors import default_registry
    from .context import context_pack, neighborhood
    from .mcp_content import apply_tool_meta, register, resource_links
    from .pipeline import Ingestor
    from .search import SearchQuery
    from .service import (
        acceleration_plan,
        antenna_patterns,
        auto_dossier_export,
        bench_diagnose_service,
        browse_document_tree,
        compare_curves,
        compare_design_assets,
        compat_scan_report,
        consolidate_library,
        consolidate_template,
        design_lineage_timeline,
        detect_note_conflicts_service,
        diagnose_design_issue,
        dimensionless_analogs,
        discover_tools,
        drill_down_tree,
        em_manifold_search,
        empirical_jacobian,
        explain_search_query,
        export_prior_spec,
        failure_radar_report,
        fidelity_bias_profile,
        find_designs_by_spec,
        group_stats,
        hypergraph_impact,
        knowledge_gap_report,
        library_coverage,
        list_features_status,
        nearest_eval,
        prior_pack,
        read_single_file,
        robustness_atlas_report,
        search_assets,
        sparam_hygiene_report,
        verify_answer_citations,
        waveform_features,
        waveform_search,
        what_if_preview_service,
        worked_case,
    )
    from .store import Store

    config = LibraryConfig.load(home)
    db_path = config.home / "dkb.sqlite3"
    store = Store.open(db_path, threaded=True)
    lock = threading.RLock()
    server = _load_mcp()(
        name="design-kb",
        version=__version__,
        instructions=INSTRUCTIONS_FULL if full_profile else INSTRUCTIONS_COMPACT,
    )

    def get_encoder():
        spec = config.models.vector_encoder
        if not spec:
            return None
        from .vectors import encoder_cached

        prov = config.models.onnx_provider
        return encoder_cached(spec, provider=prov) if prov else encoder_cached(spec)

    def get_reranker():
        spec = config.models.reranker
        if not spec:
            return None
        from .vectors import reranker_cached

        prov = config.models.onnx_provider
        return reranker_cached(spec, provider=prov) if prov else reranker_cached(spec)

    def parse(conditions: list[str] | None) -> list[tuple[str, str, str]]:
        from .search import parse_where

        return [parse_where(item) for item in (conditions or [])]

    def _apply_budget(result: dict[str, Any], max_tokens: int | None) -> dict[str, Any]:
        if max_tokens is None or not config.feature_enabled("mcp_token_budget"):
            return result
        from .mcp_budget import apply_token_budget

        return apply_token_budget(result, max_tokens=max_tokens)

    @server.tool()
    def dkb_search(
        query: str = "",
        kinds: list[str] | None = None,
        where: list[str] | None = None,
        root: list[str] | None = None,
        limit: int = 10,
        offset: int = 0,
        min_coverage: float = 0.0,
        mode: str = "auto",
        expand: bool | None = None,
        graph_expand: bool = False,
        max_tokens: int | None = None,
    ) -> dict[str, Any]:
        """Search the library and get ranked results with their sources.

        Results use hybrid word + vector ranking by default when vectors exist
        (pass mode="word" for strict lexical matching). Each hit states its word
        coverage under "coverage".

        Args:
            query: Free text, any language; numbers like 2.4 are matched whole.
                Omit to filter only.
            kinds: Asset kinds to keep, e.g. design_run, eval_point, s_param,
                section, table, document, template, rule, sensitivity_ranking,
                verified_design, recipe, record.
            where: Field conditions such as template_family=wilkinson_power_divider,
                fidelity_tier=hfss, real_solver=true, cost<=2, params.arm_len_mm>=18,
                outcome."s11_db_max_in_band@2.3-2.5"<=-15 (quote a key that has dots),
                heading_path:臂长 (contains).
            root: Limit to these roots by name.
            limit: Maximum results (default 10).
            offset: Skip this many results.
            min_coverage: Drop hits holding less than this share of the query's
                words (1 = every word must appear).
            mode: Retrieval mode: auto (default), word, vector, or hybrid.
            expand: Use bilingual RF synonym expansion (defaults to library config).
            graph_expand: Also list what the relations lead to from the best hits (a rule
                to the family it is written for, a run to its template, curve and points):
                returned as "linked", after the hits, never in their place, each with its
                path under "graph". Approved design notes are reached through their evidence.

        Returns total count, hits, and lightweight resource_links for the top hits.
        Each hit has an asset_id for dkb_get, the file path and root it came from,
        a snippet, its coverage, and its main fields. With graph_expand an
        empty-or-not "linked" list comes besides them.
        """
        try:
            from .synonyms import load_library_synonyms

            conditions = parse(where)
            # Load ONNX models and synonym files outside the SQLite lock.
            encoder = get_encoder() if mode != "word" else None
            reranker = get_reranker() if mode != "word" else None
            use_expand = config.search.query_expansion if expand is None else expand
            extra = load_library_synonyms(config) if use_expand else ()
            if encoder is not None or reranker is not None:
                local_store = Store.open(db_path, threaded=False)
                try:
                    result = search_assets(
                        local_store, text=query or None, kinds=kinds, roots=root, where=conditions,
                        limit=limit, offset=offset, min_coverage=min_coverage,
                        encoder=encoder, reranker=reranker, mode=mode,
                        expand=use_expand, extra_synonyms=extra, graph_expand=graph_expand,
                    )
                    result["resource_links"] = resource_links(local_store, result.get("hits", []), limit=5)
                finally:
                    local_store.close()
            else:
                with lock:
                    result = search_assets(
                        store, text=query or None, kinds=kinds, roots=root, where=conditions,
                        limit=limit, offset=offset, min_coverage=min_coverage,
                        encoder=None, reranker=None, mode=mode,
                        expand=use_expand, extra_synonyms=extra, graph_expand=graph_expand,
                    )
                    result["resource_links"] = resource_links(store, result.get("hits", []), limit=5)
            return _apply_budget(result, max_tokens)
        except (ValueError, RuntimeError, OSError) as exc:
            return {"error": str(exc), "total": 0, "hits": [], "where": where, "resource_links": []}

    @server.tool()
    def dkb_get(
        asset_id: str,
        max_chars: int | None = None,
        offset: int = 0,
    ) -> dict[str, Any]:
        """One asset in full, by the asset_id a search returned.

        Includes every field, the text (optionally paginated with ``max_chars``
        and ``offset``), and every file that holds it. The path is relative to
        its root. A design note (id starting with "note:") is returned with its
        claim, status and evidence in the same shape."""
        with lock:
            from .causal_graph import nda_asset_ids, nda_note_ids

            nda_blocked = nda_asset_ids(store)
            if asset_id.startswith("note:"):
                nid = asset_id[len("note:"):]
                if nid in nda_note_ids(store, nda_blocked):
                    return {"error": f"no such note: {asset_id}", "asset_id": asset_id}
                note = store.get_note(nid)
                if note is None:
                    return {"error": f"no such note: {asset_id}", "asset_id": asset_id}
                out = {"asset_id": asset_id, "kind": "design_note", **note}
                if max_chars is not None or offset > 0:
                    page = _paginate_text(str(note.get("claim") or ""), max_chars, offset)
                    out.update(page)
                    out["claim"] = page["text"]
                return out
            if asset_id in nda_blocked:
                return {"error": f"no such asset: {asset_id}", "asset_id": asset_id}
            asset = store.get_asset(asset_id)
            if asset is None:
                return {"error": f"no such asset: {asset_id}", "asset_id": asset_id}
            for item in asset.get("files", []):
                record = store.get_root(item["root"])
                if record is not None:
                    item["absolute_path"] = str(Path(record["path"]) / item["rel_path"])
            if max_chars is not None or offset > 0:
                asset = {**asset, **_paginate_text(asset.get("text") or "", max_chars, offset)}
            return asset

    if full_profile:
        dkb_get.__doc__ = (
            "One asset in full, by the asset_id a search returned.\n\n"
            "Includes every field, the text (optionally paginated with ``max_chars`` "
            "and ``offset``), and every file that holds it. The path is relative to "
            "its root; the root's absolute folder is in dkb_status. A design note "
            '(id starting with "note:") is returned with its claim, status and '
            "evidence in the same shape."
        )

    @server.tool()
    def dkb_verify_citations(citations: list[dict[str, Any]]) -> dict[str, Any]:
        """Verify answer-level quotes and numeric claims against recorded assets.

        Each entry in ``citations`` should provide ``asset_id`` and ``quote``,
        plus optional ``claim`` and ``expected_path``. Every quote is checked
        verbatim (case- and whitespace-normalized) against the asset's text or
        structured fields. Use this before stating design recommendations or values."""
        with lock:
            return verify_answer_citations(store, citations)

    @server.tool()
    def dkb_read_file(
        root: str,
        rel_path: str,
        force: bool = False,
        allow_aedt: bool = False,
    ) -> dict[str, Any]:
        """Read and ingest a single file on demand without scanning the whole root.

        For ``.aedt``/``.aedtz`` files, static L1 parsing runs by default without
        launching vendor software. L2 PyAEDT reads require ``[ingest] ansys_read = true``
        and either ``ansys_agent_read = true`` or explicit ``allow_aedt=true``.
        """
        local_store: Store | None = None
        try:
            # Use a dedicated SQLite connection so heavy file I/O does not hold the server lock.
            local_store = Store.open(db_path, threaded=False)
            from .causal_graph import nda_root_names

            if root in nda_root_names(local_store):
                return {"ok": False, "error": f"root is NDA-restricted: {root}", "root": root, "rel_path": rel_path}
            result = read_single_file(
                local_store,
                config,
                root,
                rel_path,
                force=force,
                allow_aedt=allow_aedt,
            )
            return {"ok": True, **result}
        except (ValueError, FileNotFoundError, PermissionError, RuntimeError, OSError) as exc:
            return {"ok": False, "error": str(exc), "root": root, "rel_path": rel_path}
        finally:
            if local_store is not None:
                local_store.close()

    @server.tool()
    def dkb_case(
        template: str,
        band: str | None = None,
        substrate: str | None = None,
        real_solver_only: bool = False,
        max_examples: int = 5,
        max_anti_patterns: int = 4,
        max_chars: int = 12_000,
    ) -> dict[str, Any]:
        """Build a token-budgeted, cited Worked-Case Card for a template family.

        Bundles best passing examples, anti-patterns, matching troubleshooting
        rules, recorded sensitivity rankings, tuning trajectories, and verbatim
        citations within ``max_chars``.
        """
        with lock:
            try:
                card = worked_case(
                    store,
                    template,
                    band=band,
                    substrate=substrate,
                    real_solver_only=real_solver_only,
                    max_examples=max_examples,
                    max_anti_patterns=max_anti_patterns,
                    max_chars=max_chars,
                )
                return {"ok": True, **card}
            except (ValueError, RuntimeError, OSError) as exc:
                return {"ok": False, "error": str(exc)}

    @server.tool()
    def dkb_accelerate(
        template: str,
        band: str | None = None,
        substrate: str | None = None,
        real_solver_only: bool = False,
        max_points: int = 5000,
        max_basins: int = 5,
    ) -> dict[str, Any]:
        """Build an empirical optimization acceleration plan for a template family.

        Derived from historical design facets: parameter quantile ranges,
        clustered basins, sensitivity/elasticity dimension hints, caution zones,
        and multi-fidelity deltas. Always verify proposals with a solver.
        """
        with lock:
            try:
                plan = acceleration_plan(
                    store,
                    template,
                    band=band,
                    substrate=substrate,
                    real_solver_only=real_solver_only,
                    max_points=max_points,
                    max_basins=max_basins,
                )
                return {"ok": True, **plan}
            except (ValueError, RuntimeError, OSError) as exc:
                return {"ok": False, "error": str(exc)}

    @server.tool()
    def dkb_wave_search(
        f_min_ghz: float | None = None,
        f_max_ghz: float | None = None,
        s11_max_db: float | None = None,
        s21_min_db: float | None = None,
        s21_max_db: float | None = None,
        query_freqs_hz: list[float] | None = None,
        s11_db: list[float] | None = None,
        s21_db: list[float] | None = None,
        normalized: bool = False,
        scale_invariant: bool = False,
        reactance_sign: str | None = None,
        gamma_target: list[float] | None = None,
        gamma_radius: float | None = None,
        f0_ghz: float | None = None,
        bw_ghz: float | None = None,
        kind: str = "similar",
        n_ports: int | None = None,
        min_coverage: float = 0.8,
        allow_out_of_band: bool = False,
        limit: int = 20,
    ) -> dict[str, Any]:
        """Search indexed S-parameter waveform signatures by mask, curve, or normalized shape.

        Pass ``f_min_ghz`` + ``f_max_ghz`` (with optional ``s11_max_db``,
        ``s21_min_db``, ``s21_max_db``) for specification mask search, or
        ``query_freqs_hz`` with ``s11_db``/``s21_db`` for curve similarity
        (set ``normalized=True`` for cross-band ``(f - f0) / BW`` matching).
        Set ``scale_invariant=True`` for wavelength-scaled ``f / f_center`` mask
        retrieval returning explicit ``scale_factor``. Optionally filter complex
        S11 fingerprints via ``reactance_sign`` (``"inductive"`` |
        ``"capacitive"``) or ``gamma_target=[re, im]`` + ``gamma_radius``.
        By default, zero-coverage / endpoint-touch out-of-band candidates are
        excluded unless ``allow_out_of_band=True``.
        """
        with lock:
            try:
                res = waveform_search(
                    store,
                    f_min_ghz=f_min_ghz,
                    f_max_ghz=f_max_ghz,
                    s11_max_db=s11_max_db,
                    s21_min_db=s21_min_db,
                    s21_max_db=s21_max_db,
                    query_freqs_hz=query_freqs_hz,
                    s11_db=s11_db,
                    s21_db=s21_db,
                    normalized=normalized,
                    scale_invariant=scale_invariant,
                    reactance_sign=reactance_sign,
                    gamma_target=gamma_target,
                    gamma_radius=gamma_radius,
                    f0_ghz=f0_ghz,
                    bw_ghz=bw_ghz,
                    kind=kind,
                    n_ports=n_ports,
                    min_coverage=min_coverage,
                    allow_out_of_band=allow_out_of_band,
                    limit=limit,
                )
                return {"ok": True, **res}
            except (ValueError, RuntimeError, OSError) as exc:
                return {"ok": False, "error": str(exc), "total": 0, "hits": []}

    if full_profile:
        @server.tool()
        def dkb_status() -> dict[str, Any]:
            """Counts of what the library holds: files, assets by kind, by level, by status.

            Level 0 means a file is only cataloged (findable, contents unread); level 3
            means headings, tables and figures were understood. Call this first to
            learn which roots exist and what is worth searching for."""
            with lock:
                return store.status(exclude_nda=True)

        @server.tool()
        def dkb_coverage() -> dict[str, Any]:
            """Which families of files were understood how far, and which file types
            still have no connector (level 0). Use it to see whether a kind of file
            you are about to ask about was actually read."""
            with lock:
                return library_coverage(store)

        @server.tool()
        def dkb_stats(
            by: str,
            kinds: list[str] | None = None,
            where: list[str] | None = None,
            root: list[str] | None = None,
        ) -> dict[str, Any]:
            """Count what a filter matches, grouped by one field.

            Args:
                by: Field name, e.g. fidelity_tier, template_family, channel,
                    integrity.status, verdict. Assets lacking the field are counted
                    under null, so the counts add up to the total.
                kinds, where, root: Same as in dkb_search.

            Use it to ask how many runs exist per solver channel or per template
            before searching in detail."""
            with lock:
                try:
                    conditions = parse(where)
                    query = SearchQuery(kinds=list(kinds or []), roots=list(root or []), where=conditions)
                    total = search_assets(store, kinds=kinds, roots=root, where=conditions, limit=1)["total"]
                    groups = group_stats(store, by, query)
                except ValueError as exc:
                    return {"error": str(exc), "by": by, "total": 0, "groups": []}
                return {"by": by, "total": total, "groups": groups}

        @server.tool()
        def dkb_prior_pack(
            template_family: str,
            band_ghz: list[float] | None = None,
            f0_ghz: float | None = None,
            substrate: str | None = None,
            top_k: int = 5,
            fidelity: str | None = None,
            allow_fake: bool = False,
            max_tokens: int | None = None,
        ) -> dict[str, Any]:
            """Historical design points for one template family, ranked, with provenance.

            For warming up an optimizer or for seeing what was already tried: which
            parameter values were evaluated, the cost each run recorded, which solver
            produced it, and over which band. Nothing is rescaled; every value is as
            a run recorded it.

            Args:
                template_family: The model name runs record, e.g. wilkinson_power_divider.
                band_ghz: Target band [low, high]. Points are ordered by closeness.
                f0_ghz: A single centre frequency instead of a band.
                substrate: Substrate name as recorded (e.g. rogers4350b_h0.508).
                top_k: Points to return (default 5).
                fidelity: Keep one tier only: hfss, openems, mixed, unknown.
                allow_fake: Include points from the analytic stand-in channel. Off by
                    default: such points validate a pipeline, not a design.

            Each cost is comparable only within one objective; read "notes" and
            each point's "objectives" before using any of them."""
            with lock:
                result = prior_pack(
                    store, template_family, band_ghz=band_ghz, f0_ghz=f0_ghz, substrate=substrate,
                    top_k=top_k, fidelity=fidelity, allow_fake=allow_fake,
                )
            return _apply_budget(result, max_tokens)

        @server.tool()
        def dkb_context(query: str, budget_chars: int = 6000, max_items: int = 14,
                        allow_fake: bool = False, max_tokens: int | None = None) -> dict[str, Any]:
            """Gather the material for one question, within a budget, each item with its origin.

            The question is read for a template family ("wilkinson", "功分器"), a
            frequency ("2.4GHz"), a substrate ("FR-4", "RO4350B") and whether
            real-solver evidence is wanted ("hfss", "measured"). The pack brings
            together the runs of that family, the best points recorded for it and
            the passages that speak to what was not recognised, and it says which
            facets it used.

            Args:
                query: The question in plain words.
                budget_chars: How much text to gather in all (default 6000).
                max_items: At most this many items.
                allow_fake: Include points from the analytic stand-in channel.

            Use this before dkb_search when the question is about a design; use
            dkb_search to page through everything that matches."""
            encoder = get_encoder()
            reranker = get_reranker()
            if encoder is not None or reranker is not None:
                local_store = Store.open(db_path, threaded=False)
                try:
                    result = context_pack(local_store, query, budget_chars=budget_chars, max_items=max_items,
                                          allow_fake=allow_fake, encoder=encoder, reranker=reranker)
                finally:
                    local_store.close()
                return _apply_budget(result, max_tokens)
            with lock:
                result = context_pack(store, query, budget_chars=budget_chars, max_items=max_items,
                                      allow_fake=allow_fake, encoder=None, reranker=None)
            return _apply_budget(result, max_tokens)

        @server.tool()
        def dkb_graph(asset_id: str, hops: int = 1) -> dict[str, Any]:
            """What one asset is linked to, from what the library states.

            A design run links to its points and curves and to its template family;
            a point links back to its run; a passage links to the document it sits
            in. With hops=2 a run also links to other runs of the same family.

            Args:
                asset_id: An asset id from dkb_search or dkb_context.
                hops: 1 for what the asset itself states, 2 to add runs of the
                    same template family."""
            with lock:
                try:
                    return neighborhood(store, asset_id, hops=max(1, min(hops, 2)))
                except ValueError as exc:
                    return {"error": str(exc), "asset_id": asset_id, "nodes": [], "edges": []}

        @server.tool()
        def dkb_scan(root: str | None = None, dry_run: bool = True) -> dict[str, Any]:
            """Bring the library up to date with the folders on disk.

            Safe to repeat: unchanged files are skipped. While a folder is scanned
            this process cannot write into it.

            Args:
                root: One root by name; omit for every root.
                dry_run: true reports what would change and writes nothing (the
                    default). Pass false to actually update."""
            if root is not None and config.root(root) is None:
                return {"error": f"unknown root: {root}", "roots": [r.name for r in config.roots]}
            targets = [config.root(root)] if root else config.roots
            # Use a dedicated SQLite connection so disk scanning does not hold the server lock.
            scan_store = Store.open(db_path, threaded=False)
            try:
                ingestor = Ingestor(scan_store, default_registry(config.connectors_disabled), config.home,
                                    config.ingest, guard=not dry_run)
                scans = [
                    {"root": target.name, **ingestor.scan(target, dry_run=dry_run).to_dict()}
                    for target in targets
                ]
            finally:
                scan_store.close()
            # Structured output has to be an object, so never return a bare list.
            return scans[0] if root else {"scans": scans}

        @server.tool()
        def dkb_diagnose(
            query: str = "",
            template_family: str | None = None,
            symptom: str = "",
            f0_ghz: float | None = None,
            band_ghz: list[float] | None = None,
            substrate: str | None = None,
            top_k: int = 5,
            fidelity: str | None = None,
            allow_fake: bool = False,
            bounds_method: str = "iqr",
        ) -> dict[str, Any]:
            """Diagnose a design issue with rules, sensitivity rankings, IQR bounds, and citations.

            Combines troubleshooting rules, sensitivity parameter rankings, bounded
            prior parameter ranges (via ``priors.derive_prior_bounds``), supporting
            passages, and a ready-to-verify ``citations`` list suitable for
            ``dkb_verify_citations``. Missing sensitivity rankings are reported
            explicitly in ``notes`` rather than fabricated.
            """
            try:
                from .synonyms import load_library_synonyms

                extra = load_library_synonyms(config) if config.search.query_expansion else ()
                encoder = get_encoder()
                reranker = get_reranker()
                if encoder is not None or reranker is not None:
                    local_store = Store.open(db_path, threaded=False)
                    try:
                        return diagnose_design_issue(
                            local_store,
                            query=query,
                            template_family=template_family,
                            symptom=symptom,
                            f0_ghz=f0_ghz,
                            band_ghz=band_ghz,
                            substrate=substrate,
                            top_k=top_k,
                            fidelity=fidelity,
                            allow_fake=allow_fake,
                            bounds_method=bounds_method,
                            encoder=encoder,
                            reranker=reranker,
                            expand=config.search.query_expansion,
                            extra_synonyms=extra,
                        )
                    finally:
                        local_store.close()
                with lock:
                    return diagnose_design_issue(
                        store,
                        query=query,
                        template_family=template_family,
                        symptom=symptom,
                        f0_ghz=f0_ghz,
                        band_ghz=band_ghz,
                        substrate=substrate,
                        top_k=top_k,
                        fidelity=fidelity,
                        allow_fake=allow_fake,
                        bounds_method=bounds_method,
                        encoder=None,
                        reranker=None,
                        expand=config.search.query_expansion,
                        extra_synonyms=extra,
                    )
            except (ValueError, RuntimeError, OSError) as exc:
                return {
                    "error": str(exc),
                    "rules": [],
                    "sensitivities": [],
                    "recommended_bounds": {},
                    "citations": [],
                    "notes": [],
                }

        @server.tool()
        def dkb_prior_spec(
            template_family: str,
            target_bounds: dict[str, Any] | None = None,
            band_ghz: list[float] | None = None,
            f0_ghz: float | None = None,
            substrate: str | None = None,
            fidelity: str | None = None,
            allow_fake: bool = False,
            include_outcomes: bool = True,
            method: str = "iqr",
            n_diverse_seeds: int = 3,
        ) -> dict[str, Any]:
            """Export optimizer-ready PiBO/Optuna prior search space, drift guard, and diverse seeds.

            Returns truncated-Gaussian ``pibo_priors``, ``optuna_search_space``,
            cross-vintage ``drift_guard`` against optional ``target_bounds``,
            farthest-point ``diverse_seeds``, and verbatim ``citations``.
            """
            with lock:
                try:
                    return export_prior_spec(
                        store,
                        template_family,
                        target_bounds=target_bounds,
                        band_ghz=band_ghz,
                        f0_ghz=f0_ghz,
                        substrate=substrate,
                        fidelity=fidelity,
                        allow_fake=allow_fake,
                        include_outcomes=include_outcomes,
                        method=method,
                        n_diverse_seeds=n_diverse_seeds,
                    )
                except ValueError as exc:
                    return {"error": str(exc), "template_family": template_family}

        @server.tool()
        def dkb_compare(asset_ids: list[str]) -> dict[str, Any]:
            """Compare 2 to 10 recorded runs, eval points, templates, or S-parameter assets side by side.

            Separates shared parameters from varying parameters, compares recorded
            metrics, computes labeled empirical deltas (``derived=True``), attaches
            recorded sensitivity rankings when available, and returns ``citations``.
            """
            with lock:
                try:
                    return compare_design_assets(store, asset_ids)
                except ValueError as exc:
                    return {"error": str(exc), "asset_ids": asset_ids}

        @server.tool()
        def dkb_find_design(
            f0_ghz: float | None = None,
            band_ghz: list[float] | None = None,
            s11_max_db: float | None = None,
            s21_min_db: float | None = None,
            n_ports: int | None = None,
            substrate: str | None = None,
            template_family: str | None = None,
            fidelity: str | None = None,
            allow_fake: bool = False,
            kinds: list[str] | None = None,
            limit: int = 20,
        ) -> dict[str, Any]:
            """Find recorded designs, eval points, or S-parameters matching explicit RF specifications.

            Filters only against recorded fields (never invents missing specs),
            computes S11/S21 pass margins, ranks real-solver hits first, and returns
            verify-ready ``citations``.
            """
            with lock:
                return find_designs_by_spec(
                    store,
                    f0_ghz=f0_ghz,
                    band_ghz=band_ghz,
                    s11_max_db=s11_max_db,
                    s21_min_db=s21_min_db,
                    n_ports=n_ports,
                    substrate=substrate,
                    template_family=template_family,
                    fidelity=fidelity,
                    allow_fake=allow_fake,
                    kinds=kinds,
                    limit=limit,
                )

        @server.tool()
        def dkb_graph_neighbors(
            asset_ids: list[str], hops: int = 1, limit: int = 200,
        ) -> dict[str, Any]:
            """What the relations between assets lead to, each with the path it was reached by.

            Relations are read out of what the assets record (no model): a run uses
            a template and fired on rules, a trial is derived from its run, a curve
            measures a run, a passage is part of its document, an approved design
            note is supported by its evidence. Use it to chain evidence: the rule
            for a symptom, the runs it fired on, their template and their curves.

            Args:
                asset_ids: Ids to start from (from dkb_search, dkb_context, dkb_diagnose).
                hops: How many relations to follow, 1 to 3.
                limit: At most this many ids (default 200).

            Returns "nodes" (id, kind, title, hops, and "why": the relation and the
            id it came from), "edges", and "notes": any design notes reached, in full."""
            with lock:
                from .graph import neighbors

                return neighbors(store, asset_ids, hops=max(1, min(hops, 3)), limit=max(1, limit))

        @server.tool()
        def dkb_pareto_front(
            template_family: str,
            objectives: list[dict[str, Any] | str],
            allow_fake: bool = False,
            limit: int | None = None,
        ) -> dict[str, Any]:
            """The Pareto front of a template family's recorded points over several metrics.

            Args:
                template_family: The model name runs record, e.g. wilkinson_power_divider.
                objectives: At least two, each {"metric": "<recorded metric name>",
                    "direction": "min" | "max"} or "<metric>:<min|max>",
                    e.g. s11_db_max_in_band:min.
                allow_fake: Include points from the analytic stand-in channel.
                limit: At most this many points (defaults to 50 when omitted).

            Returns "front" (the points no other beats on one metric without being
            worse on another; each keeps its asset_id, params and recorded values),
            "ranks" for every point, and a "summary" of the trade-offs. Derived from
            the records (derived=true): a description of what was tried, not a design verdict."""
            with lock:
                from .pareto import compute_pareto_front

                normalized_objectives: list[dict[str, Any]] = []
                for obj in objectives:
                    if isinstance(obj, str):
                        metric, sep, direction = obj.partition(":")
                        if not sep or not metric.strip() or not direction.strip():
                            return {
                                "error": f"invalid objective string {obj!r}; expected '<metric>:<min|max>'",
                                "template_family": template_family,
                            }
                        normalized_objectives.append({"metric": metric.strip(), "direction": direction.strip().lower()})
                    else:
                        normalized_objectives.append(obj)
                effective_limit = 50 if limit is None else limit
                try:
                    return compute_pareto_front(
                        store, template_family, normalized_objectives, real_only=not allow_fake, limit=effective_limit
                    )
                except ValueError as exc:
                    return {"error": str(exc), "template_family": template_family, "front": [], "ranks": []}

        @server.tool()
        def dkb_transfer_prior(
            template_family: str,
            band_ghz: list[float] | None = None,
            substrate: str | dict[str, Any] | None = None,
            target_trials: list[dict[str, Any]] | None = None,
            top_k: int = 5,
        ) -> dict[str, Any]:
            """For a target with no exact match in the library: the nearest recorded tasks and a scaling.

            For a new band or substrate. "sources" ranks recorded runs by template,
            centre-frequency and substrate agreement, each with its distances. With
            "target_trials" (the target's own trials, [{"params": {...}, "metrics" or
            "cost": ...}]) "weights" gives each source a rank-weighted weight from
            how consistently it orders them. "scaled_bounds" moves the recorded
            lengths with the guided wavelength (1 / (f sqrt(er))).

            Args:
                template_family: The model name runs record.
                band_ghz: Target band [low, high].
                substrate: As recorded by name, or {"er": 3.66, "h_mm": 0.508}.
                target_trials: Optional trials of the target already evaluated.
                top_k: How many source tasks (default 5).

            The scaling is derived (derived=true, cross_task_transfer=true): a
            first-order starting range that must be checked with a solver; every
            number says so under "warnings"."""
            with lock:
                from .transfer import (
                    compute_rgpe_weights,
                    match_source_tasks,
                    suggest_scaled_bounds,
                )

                try:
                    sources = match_source_tasks(
                        store, template=template_family, band_ghz=band_ghz, substrate=substrate, top_k=top_k,
                        substrates=config.substrates)
                    scaled = suggest_scaled_bounds(
                        store, template_family, target_band_ghz=band_ghz, target_substrate=substrate,
                        substrates=config.substrates)
                except (ValueError, RuntimeError) as exc:
                    return {"error": str(exc), "template_family": template_family, "sources": []}
                result: dict[str, Any] = {
                    "template_family": template_family, "band_ghz": band_ghz, "sources": sources,
                    "scaled_bounds": scaled,
                }
                if target_trials:
                    result["weights"] = compute_rgpe_weights(target_trials, sources)
                return result

        @server.tool()
        def dkb_record_note(
            claim: str,
            evidence: list[dict[str, Any]],
            scope_template: str = "",
            scope_band: str = "",
            model: str = "",
        ) -> dict[str, Any]:
            """Record what was learned about a design, held to its evidence. It then waits for a person.

            Every item of evidence is a quote and the asset it comes from. Each
            quote is checked word for word against that asset's text or fields; if
            one fails, nothing is written and the answer says which and why. A note
            that is written has status "pending_review" until a person approves it
            (dkb note approve at the command line); only then does it take part in
            context packs, diagnoses and the relations.

            Args:
                claim: What was learned, in one or two sentences.
                evidence: [{"asset_id": "...", "quote": "<verbatim quote>"}, ...], at
                    least one; an item may add "expected_path" for the file it must
                    come from.
                scope_template: Template family the claim is about (e.g.
                    wilkinson_power_divider); empty: any template.
                scope_band: Band it holds for, e.g. "2.3-2.5" (GHz); empty: any band.
                model: Name you go by, recorded with the note.

            Returns the note (note_id, status "pending_review", evidence with
            in_library per item), or {"error", "verification"} when refused."""
            with lock:
                from .memory import NoteRejected, record_note_from_model

                try:
                    note = record_note_from_model(
                        store, claim, evidence, scope_template=scope_template, scope_band=scope_band, model=model)
                except NoteRejected as exc:
                    return {"error": str(exc), "verification": exc.verification, "note_id": None}
                except ValueError as exc:
                    return {"error": str(exc), "note_id": None}
                store.commit()
                return note

        def _allowed_roots() -> list[Path]:
            from .causal_graph import nda_root_names

            nda_names = nda_root_names(store)
            nda_paths: set[str] = set()
            for r in store.list_roots():
                if r["name"] in nda_names:
                    nda_paths.add(os.path.normcase(str(Path(r["path"]).resolve())))
            roots: list[Path] = []
            seen: set[str] = set()
            for raw_dir in (
                *(r.path for r in config.roots if r.name not in nda_names),
                *(r["path"] for r in store.list_roots() if r["name"] not in nda_names),
            ):
                resolved = Path(raw_dir).resolve()
                key = os.path.normcase(str(resolved))
                if key not in seen and key not in nda_paths:
                    seen.add(key)
                    roots.append(resolved)
            return roots

        def _assert_under_roots(candidate: Path, allowed: list[Path]) -> Path:
            from .causal_graph import nda_root_names

            resolved = candidate.resolve()
            r_norm = os.path.normcase(str(resolved))
            nda_names = nda_root_names(store)
            for r in store.list_roots():
                if r["name"] in nda_names:
                    nda_norm = os.path.normcase(str(Path(r["path"]).resolve()))
                    try:
                        if os.path.commonpath([nda_norm, r_norm]) == nda_norm:
                            raise ValueError(f"curve path is outside registered roots: {candidate}")
                    except ValueError as exc:
                        if "outside registered roots" in str(exc):
                            raise
            for root_dir in allowed:
                root_norm = os.path.normcase(str(root_dir))
                try:
                    if os.path.commonpath([root_norm, r_norm]) == root_norm:
                        return resolved
                except ValueError:
                    continue
            raise ValueError(f"curve path is outside registered roots: {candidate}")

        def _resolve_curve_file(asset_id: str | None, raw_path: str | None, allowed: list[Path]) -> Path:
            if asset_id:
                from .causal_graph import nda_asset_ids

                if asset_id in nda_asset_ids(store):
                    raise ValueError(f"no such asset: {asset_id}")
                asset = store.get_asset(asset_id)
                if asset is None:
                    raise ValueError(f"no such asset: {asset_id}")
                for item in asset.get("files") or []:
                    rec = store.get_root(item["root"])
                    if rec is None:
                        continue
                    candidate = Path(rec["path"]) / item["rel_path"]
                    resolved = _assert_under_roots(candidate, allowed)
                    if resolved.is_file():
                        return resolved
                raise ValueError(f"asset {asset_id!r} has no accessible curve file inside registered roots")
            if raw_path:
                supplied = Path(raw_path)
                if supplied.is_absolute():
                    resolved = _assert_under_roots(supplied, allowed)
                    if not resolved.is_file():
                        raise ValueError(f"curve file does not exist: {raw_path}")
                    return resolved
                for root_dir in allowed:
                    candidate = root_dir / supplied
                    resolved = _assert_under_roots(candidate, [root_dir])
                    if resolved.is_file():
                        return resolved
                raise ValueError(f"curve file not found inside registered roots: {raw_path}")
            raise ValueError("provide asset_id_a/asset_id_b or path_a/path_b")

        @server.tool()
        def dkb_nearest_eval(
            template: str,
            params: dict[str, float],
            band: str | None = None,
            substrate: str | None = None,
            k: int = 5,
            max_points: int = 5000,
        ) -> dict[str, Any]:
            """Normalized Euclidean k-NN lookup over historical evaluations for ``template``.

            Returns the nearest recorded parameter vectors and an inverse-distance
            weighted empirical estimate (explicitly flagged ``not_a_solver_result``).
            """
            with lock:
                try:
                    res = nearest_eval(
                        store,
                        template,
                        params,
                        band=band,
                        substrate=substrate,
                        k=k,
                        max_points=max_points,
                    )
                    return {"ok": True, **res}
                except (ValueError, RuntimeError, OSError) as exc:
                    return {"ok": False, "error": str(exc)}

        @server.tool()
        def dkb_jacobian(
            template: str,
            band: str | None = None,
            substrate: str | None = None,
            real_solver_only: bool = False,
            allow_fake: bool = False,
            include_unverified: bool = False,
            max_points: int = 5000,
            adjoint_gradients: dict[str, Any] | None = None,
        ) -> dict[str, Any]:
            """Compute empirical within-run Jacobian and gradient estimates for ``template``.

            Strictly derived from recorded evaluation groups (single-parameter finite
            differences and standardized local ridge regression). Optionally calibrates
            slopes against exact ``rfauto-helm`` ``adjoint_gradients``. Always flagged
            ``derived=True`` and ``not_a_solver_result=True``.
            """
            with lock:
                try:
                    res = empirical_jacobian(
                        store,
                        template,
                        band=band,
                        substrate=substrate,
                        real_solver_only=real_solver_only,
                        allow_fake=allow_fake,
                        include_unverified=include_unverified,
                        max_points=max_points,
                    )
                    if adjoint_gradients is not None:
                        from .jacobian import calibrate_jacobian_with_adjoint

                        res["adjoint_calibration"] = calibrate_jacobian_with_adjoint(res, adjoint_gradients)
                    return {"ok": True, **res}
                except (ValueError, RuntimeError, OSError) as exc:
                    return {"ok": False, "error": str(exc), "template": template}

        @server.tool()
        def dkb_waveform_features(asset_id: str) -> dict[str, Any]:
            """Return derived RF waveform features stored for an S-parameter ``asset_id``.

            Includes resonance frequency, fractional bandwidth, loaded Q, group delay,
            imbalance, isolation, and TDR peaks when recorded. Derived from sweeps,
            never a fresh solver run.
            """
            with lock:
                try:
                    feats = waveform_features(store, asset_id)
                    if feats is None:
                        return {
                            "ok": False,
                            "error": f"no waveform features for asset: {asset_id}",
                            "asset_id": asset_id,
                        }
                    return {"ok": True, **feats}
                except (ValueError, RuntimeError, OSError) as exc:
                    return {"ok": False, "error": str(exc), "asset_id": asset_id}

        @server.tool()
        def dkb_consolidate_summary(
            template: str | None = None,
            limit_templates: int = 20,
            max_points: int = 5000,
            allow_fake: bool = False,
        ) -> dict[str, Any]:
            """Deterministic offline consolidation over facets, design notes, and receipts.

            Pass ``template`` for a single family summary, or omit to aggregate the
            top ``limit_templates`` families by facet count. Zero model/solver calls.
            """
            with lock:
                try:
                    res = (
                        consolidate_template(
                            store, template, max_points=max_points, allow_fake=allow_fake
                        )
                        if template
                        else consolidate_library(
                            store, limit_templates=limit_templates, allow_fake=allow_fake
                        )
                    )
                    return {"ok": True, **res}
                except (ValueError, RuntimeError, OSError) as exc:
                    return {"ok": False, "error": str(exc), "template": template}

        @server.tool()
        def dkb_compare_curves(
            asset_id_a: str | None = None,
            asset_id_b: str | None = None,
            path_a: str | None = None,
            path_b: str | None = None,
            band_ghz: list[float] | None = None,
            suggest_rules: bool = False,
        ) -> dict[str, Any]:
            """Compare two S-parameter curves on their overlapping frequency grid.

            Accepts ``asset_id_a``/``asset_id_b`` or ``path_a``/``path_b``. All file
            paths are resolved strictly inside registered library roots.
            """
            with lock:
                try:
                    allowed = _allowed_roots()
                    if not allowed:
                        raise ValueError("no registered roots available for curve comparison")
                    resolved_a = _resolve_curve_file(asset_id_a, path_a, allowed)
                    resolved_b = _resolve_curve_file(asset_id_b, path_b, allowed)
                    res = compare_curves(
                        resolved_a,
                        resolved_b,
                        band_ghz=band_ghz,
                        store=(store if suggest_rules else None),
                    )
                    return {"ok": True, **res}
                except (ValueError, RuntimeError, OSError) as exc:
                    return {"ok": False, "error": str(exc)}

        @server.tool()
        def dkb_dimensionless_analogs(
            target_f0_ghz: float,
            target_er: float,
            template: str | None = None,
            target_h_mm: float | None = None,
            top_k: int = 10,
            allow_fake: bool = False,
            dispersive: bool = False,
        ) -> dict[str, Any]:
            """Find prior RF designs and project dimensionless starting ranges.

            Projects length/lambda_g and width/h ratios to ``target_f0_ghz``,
            ``target_er``, and optional ``target_h_mm``. Set ``dispersive=True``
            for Hammerstad-Jensen + Kirschning-Jansen Buckingham-Pi scaling. Every
            projection is flagged ``derived=True``, ``not_a_solver_result=True``,
            and ``solver_check_required=True``.
            """
            with lock:
                try:
                    res = dimensionless_analogs(
                        store,
                        template=template,
                        target_f0_ghz=target_f0_ghz,
                        target_er=target_er,
                        target_h_mm=target_h_mm,
                        top_k=top_k,
                        allow_fake=allow_fake,
                        dispersive=dispersive,
                    )
                    return {"ok": True, **res}
                except (ValueError, RuntimeError, OSError) as exc:
                    return {"ok": False, "error": str(exc)}

        @server.tool()
        def dkb_fidelity_bias(
            template: str,
            allow_fake: bool = False,
            include_unverified: bool = False,
            max_points: int = 5000,
        ) -> dict[str, Any]:
            """Profile cross-fidelity systematic bias shifts across solver/measurement tiers.

            Summarizes recorded distributions per tier and derives median shifts
            plus pre-compensation hints with traceable ``asset_id`` citations.
            """
            with lock:
                try:
                    res = fidelity_bias_profile(
                        store,
                        template,
                        allow_fake=allow_fake,
                        include_unverified=include_unverified,
                        max_points=max_points,
                    )
                    return {"ok": True, **res}
                except (ValueError, RuntimeError, OSError) as exc:
                    return {"ok": False, "error": str(exc), "template": template}

        @server.tool()
        def dkb_hypergraph_impact(
            template: str,
            from_substrate: str | None = None,
            to_substrate: str | None = None,
            from_band: str | None = None,
            to_band: str | None = None,
            from_solver: str | None = None,
            to_solver: str | None = None,
            allow_fake: bool = False,
        ) -> dict[str, Any]:
            """Compare counterfactual RF hypergraph cohorts across substrate, band, or solver.

            Aggregates stored ``hyperedges`` rows without running any EM solver;
            reports metric deltas, failure-cluster shifts, rules, and notes.
            """
            with lock:
                try:
                    res = hypergraph_impact(
                        store,
                        template,
                        from_substrate=from_substrate,
                        to_substrate=to_substrate,
                        from_band=from_band,
                        to_band=to_band,
                        from_solver=from_solver,
                        to_solver=to_solver,
                        allow_fake=allow_fake,
                    )
                    return {"ok": True, **res}
                except (ValueError, RuntimeError, OSError) as exc:
                    return {"ok": False, "error": str(exc), "template": template}

        @server.tool()
        def dkb_antenna_patterns(
            asset_id: str | None = None,
            limit: int = 50,
        ) -> dict[str, Any]:
            """List indexed ``antenna_pattern`` summaries or fetch one pattern with full cuts.

            When ``asset_id`` is omitted, returns concise summaries (peak gain,
            HPBW, F/B, SLL, XPD, frequency). When ``asset_id`` is given, returns
            the full ``fields`` including ``e_plane_cut`` and ``h_plane_cut``.
            """
            with lock:
                try:
                    res = antenna_patterns(store, asset_id=asset_id, limit=limit)
                    return {"ok": bool(res.get("found", True)), **res}
                except (ValueError, RuntimeError, OSError) as exc:
                    return {"ok": False, "error": str(exc), "asset_id": asset_id}

        @server.tool()
        def dkb_features() -> dict[str, Any]:
            """List all design-kb feature flags with effective enabled state and availability."""
            try:
                items = list_features_status(config)
                return {"ok": True, "features": items, "total": len(items)}
            except (ValueError, RuntimeError, OSError) as exc:
                return {"ok": False, "error": str(exc), "features": [], "total": 0}

        @server.tool()
        def dkb_search_explain(
            query: str,
            kinds: list[str] | None = None,
            where: list[str] | None = None,
            root: list[str] | None = None,
            limit: int = 10,
            mode: str = "auto",
            expand: bool | None = None,
            use_sparse: bool = False,
            use_colbert: bool = False,
            max_tokens: int | None = None,
        ) -> dict[str, Any]:
            """Run search with Retrieval X-Ray stage timings and per-hit score breakdown."""
            try:
                from .synonyms import load_library_synonyms

                conditions = parse(where)
                encoder = get_encoder() if mode != "word" else None
                reranker = get_reranker() if mode != "word" else None
                use_expand = config.search.query_expansion if expand is None else expand
                extra = load_library_synonyms(config) if use_expand else ()
                sq = SearchQuery(
                    text=query,
                    kinds=list(kinds or []),
                    roots=list(root or []),
                    where=conditions,
                    limit=limit,
                )
                if encoder is not None or reranker is not None:
                    local_store = Store.open(db_path, threaded=False)
                    try:
                        res = explain_search_query(
                            local_store,
                            sq,
                            encoder=encoder,
                            reranker=reranker,
                            mode=mode,
                            expand=use_expand,
                            extra_synonyms=extra,
                            use_sparse=use_sparse,
                            use_colbert=use_colbert,
                        )
                    finally:
                        local_store.close()
                else:
                    with lock:
                        res = explain_search_query(
                            store,
                            sq,
                            encoder=None,
                            reranker=None,
                            mode=mode,
                            expand=use_expand,
                            extra_synonyms=extra,
                            use_sparse=use_sparse,
                            use_colbert=use_colbert,
                        )
                return _apply_budget({"ok": True, **res}, max_tokens)
            except (ValueError, RuntimeError, OSError) as exc:
                return {"ok": False, "error": str(exc), "hits": [], "total": 0, "xray": {}}

        @server.tool()
        def dkb_browse_tree(
            file_id: str | None = None,
            path_query: str | None = None,
            node_id: str | None = None,
            locator: str | None = None,
            max_depth: int = 3,
            limit_files: int = 10,
            max_chars: int = 4000,
        ) -> dict[str, Any]:
            """Browse hierarchical document trees or drill down into a node/locator."""
            with lock:
                try:
                    if node_id is not None or locator is not None:
                        target_fid = file_id
                        if not target_fid:
                            preview = browse_document_tree(
                                store, path_query=path_query, max_depth=1, limit_files=1
                            )
                            files = preview.get("files") or []
                            if not files:
                                raise ValueError("no matching file found to drill into")
                            target_fid = str(files[0]["file_id"])
                        res = drill_down_tree(
                            store,
                            file_id=target_fid,
                            node_id=node_id,
                            locator=locator,
                            max_chars=max_chars,
                        )
                    else:
                        res = browse_document_tree(
                            store,
                            file_id=file_id,
                            path_query=path_query,
                            max_depth=max_depth,
                            limit_files=limit_files,
                        )
                    return {"ok": True, **res}
                except (ValueError, RuntimeError, OSError) as exc:
                    return {"ok": False, "error": str(exc)}

        @server.tool()
        def dkb_note_conflicts(
            template: str = "",
            band: str = "",
            include_resolved: bool = False,
        ) -> dict[str, Any]:
            """Detect conflicting design notes across overlapping scopes and timelines."""
            with lock:
                try:
                    res = detect_note_conflicts_service(
                        store,
                        template=template,
                        band=band,
                        include_resolved=include_resolved,
                    )
                    return {"ok": True, **res}
                except (ValueError, RuntimeError, OSError) as exc:
                    return {"ok": False, "error": str(exc)}

        @server.tool()
        def dkb_failure_radar(
            template: str | None = None,
            max_clusters: int = 10,
            allow_fake: bool = False,
            max_tokens: int | None = None,
        ) -> dict[str, Any]:
            """Cluster recurring historical failure patterns and parameter caution zones."""
            with lock:
                try:
                    res = failure_radar_report(
                        store,
                        template=template,
                        max_clusters=max_clusters,
                        allow_fake=allow_fake,
                    )
                    return _apply_budget({"ok": True, **res}, max_tokens)
                except (ValueError, RuntimeError, OSError) as exc:
                    return {"ok": False, "error": str(exc)}

        @server.tool()
        def dkb_em_manifold(
            target_features: dict[str, float],
            exclude_template: str | None = None,
            top_k: int = 10,
            min_shared_dims: int = 2,
            allow_fake: bool = False,
            max_tokens: int | None = None,
        ) -> dict[str, Any]:
            """Search cross-topology analogs in the dimensionless 9-D EM manifold."""
            with lock:
                try:
                    res = em_manifold_search(
                        store,
                        target_features=target_features,
                        exclude_template=exclude_template,
                        top_k=top_k,
                        min_shared_dims=min_shared_dims,
                        allow_fake=allow_fake,
                    )
                    return _apply_budget({"ok": True, **res}, max_tokens)
                except (ValueError, RuntimeError, OSError) as exc:
                    return {"ok": False, "error": str(exc)}

        @server.tool()
        def dkb_knowledge_gap(
            template: str | None = None,
            allow_fake: bool = False,
            top_recommendations: int = 8,
            sparse_threshold: int = 5,
        ) -> dict[str, Any]:
            """Analyze sparse coverage regions and recommend follow-up experiments."""
            with lock:
                try:
                    res = knowledge_gap_report(
                        store,
                        template=template,
                        allow_fake=allow_fake,
                        top_recommendations=top_recommendations,
                        sparse_threshold=sparse_threshold,
                    )
                    return {"ok": True, **res}
                except (ValueError, RuntimeError, OSError) as exc:
                    return {"ok": False, "error": str(exc)}

        @server.tool()
        def dkb_design_lineage(
            template: str,
            run_id: str | None = None,
            limit: int = 60,
            base_params: dict[str, float] | None = None,
            what_if_deltas: dict[str, float] | None = None,
            component: str | None = None,
            allow_fake: bool = False,
        ) -> dict[str, Any]:
            """Build the design evolution timeline, optional what-if preview, and component-to-board lineage."""
            with lock:
                try:
                    res = design_lineage_timeline(
                        store,
                        template,
                        run_id=run_id,
                        limit=limit,
                        allow_fake=allow_fake,
                    )
                    if what_if_deltas:
                        res["what_if"] = what_if_preview_service(
                            store,
                            template,
                            base_params=base_params or {},
                            deltas=what_if_deltas,
                            allow_fake=allow_fake,
                        )
                    if component:
                        from .causal_graph import component_lineage

                        res["component_lineage"] = component_lineage(store, component)
                    return {"ok": True, **res}
                except (ValueError, RuntimeError, OSError) as exc:
                    return {"ok": False, "error": str(exc), "template": template}

        @server.tool()
        def dkb_auto_dossier(
            template: str,
            run_id: str | None = None,
            include_latex: bool = True,
            include_svg: bool = True,
            allow_fake: bool = False,
            max_tokens: int | None = None,
        ) -> dict[str, Any]:
            """Generate an in-memory design dossier with markdown, LaTeX tables, SVG, and citations."""
            with lock:
                try:
                    res = auto_dossier_export(
                        store,
                        template,
                        run_id=run_id,
                        out_dir=None,
                        include_latex=include_latex,
                        include_svg=include_svg,
                        allow_fake=allow_fake,
                    )
                    return _apply_budget({"ok": True, **res}, max_tokens)
                except (ValueError, RuntimeError, OSError) as exc:
                    return {"ok": False, "error": str(exc), "template": template}

        @server.tool()
        def dkb_bench_diagnose(
            template: str = "",
            symptom: str = "",
            photo_path: str | None = None,
            vna_image_path: str | None = None,
            touchstone_path: str | None = None,
            allow_fake: bool = False,
        ) -> dict[str, Any]:
            """Run multimodal bench co-diagnosis over optional photos, VNA plots, and Touchstone files.

            All supplied file paths are resolved strictly inside registered library roots.
            """
            with lock:
                try:
                    allowed = _allowed_roots()

                    def _safe_file(raw: str | None) -> Path | None:
                        if not raw:
                            return None
                        if not allowed:
                            raise ValueError("no registered roots available for bench file path")
                        return _resolve_curve_file(None, raw, allowed)

                    res = bench_diagnose_service(
                        store,
                        template=template,
                        symptom=symptom,
                        photo_path=_safe_file(photo_path),
                        vna_image_path=_safe_file(vna_image_path),
                        touchstone_path=_safe_file(touchstone_path),
                        allow_fake=allow_fake,
                    )
                    return {"ok": True, **res}
                except (ValueError, FileNotFoundError, RuntimeError, OSError, ImportError) as exc:
                    return {"ok": False, "error": str(exc)}

        @server.tool()
        def dkb_robustness(
            template: str,
            metric: str = "s11_max_db",
            radius_pct: float = 0.08,
            top_k: int = 10,
            allow_fake: bool = False,
            max_tokens: int | None = None,
        ) -> dict[str, Any]:
            """Compute empirical neighborhood robustness atlas for ``template``."""
            with lock:
                try:
                    res = robustness_atlas_report(
                        store,
                        template=template,
                        metric=metric,
                        radius_pct=radius_pct,
                        top_k=top_k,
                        allow_fake=allow_fake,
                    )
                    return _apply_budget(res, max_tokens)
                except (ValueError, RuntimeError, OSError, ImportError) as exc:
                    return {"ok": False, "error": str(exc), "template": template}

        @server.tool()
        def dkb_sparam_hygiene(asset_id: str, diff_port_map: str = "12_34") -> dict[str, Any]:
            """Audit an S-parameter asset for passivity, reciprocity, and sweep hygiene."""
            with lock:
                try:
                    return sparam_hygiene_report(store, asset_id, diff_port_map=diff_port_map)
                except (KeyError, ValueError, RuntimeError, OSError, ImportError) as exc:
                    return {"ok": False, "error": str(exc), "asset_id": asset_id}

        @server.tool()
        def dkb_compat(folder: str, max_files: int = 50_000) -> dict[str, Any]:
            """Inspect a folder read-only and report connector compatibility and extra hints."""
            with lock:
                try:
                    allowed = _allowed_roots()
                    if not allowed:
                        raise ValueError("no registered roots available for compat scan")
                    resolved = _assert_under_roots(Path(folder), allowed)
                    return compat_scan_report(resolved, max_files=max_files)
                except (ValueError, RuntimeError, OSError) as exc:
                    return {"ok": False, "error": str(exc), "folder": folder}

        @server.tool()
        def dkb_manifest(include_tools: bool = True) -> dict[str, Any]:
            """Return the orchestrator capability manifest (features, MCP tools, connectors, library)."""
            from .orchestrator import build_orchestrator_manifest

            with lock:
                try:
                    report = build_orchestrator_manifest(
                        store, config=config, include_tools=include_tools
                    )
                    return {"ok": True, **report}
                except (ValueError, RuntimeError, OSError) as exc:
                    return {"ok": False, "error": str(exc)}

        @server.tool()
        def dkb_discover_tools(
            query: str = "",
            category: str | None = None,
            max_results: int = 10,
            compact_only: bool = False,
        ) -> dict[str, Any]:
            """Discover relevant MCP tools progressively without loading all schemas."""
            try:
                return discover_tools(
                    query=query,
                    category=category,
                    max_results=max_results,
                    compact_only=compact_only,
                )
            except (ValueError, RuntimeError, OSError) as exc:
                return {"ok": False, "error": str(exc), "tools": [], "matched": 0}

        @server.tool()
        def dkb_design_brief(
            template: str,
            band: str = "",
            substrate: str = "",
            target_features: dict[str, float] | None = None,
            candidate_params: dict[str, Any] | None = None,
            parts: list[str] | None = None,
            top_k: int = 5,
            max_tokens: int | None = None,
        ) -> dict[str, Any]:
            """Compose a one-shot pre-simulation design brief with warnings and citations."""
            from .orchestrator import build_design_brief

            with lock:
                try:
                    res = build_design_brief(
                        store,
                        template=template,
                        band=band,
                        substrate=substrate,
                        target_features=target_features,
                        candidate_params=candidate_params,
                        part_names=parts or (),
                        top_k=top_k,
                    )
                    return _apply_budget({"ok": True, **res}, max_tokens)
                except (ValueError, FileNotFoundError, RuntimeError, OSError) as exc:
                    return {"ok": False, "error": str(exc), "template": template}

        @server.tool()
        def dkb_convergence(
            solver: str = "auto",
            limit: int = 200,
            max_tokens: int | None = None,
        ) -> dict[str, Any]:
            """Summarize recorded HFSS adaptive-pass and openEMS energy-decay convergence telemetry."""
            from .solver_convergence import analyze_library_convergence

            with lock:
                try:
                    res = analyze_library_convergence(store, limit=limit, solver=solver)
                    return _apply_budget({"ok": True, **res}, max_tokens)
                except (ValueError, FileNotFoundError, RuntimeError, OSError) as exc:
                    return {"ok": False, "error": str(exc)}

        @server.tool()
        def dkb_compare_parts(
            names: list[str],
            metrics: list[str] | None = None,
            limit_per_part: int = 20,
            max_tokens: int | None = None,
        ) -> dict[str, Any]:
            """Build a citation-locked side-by-side datasheet/laminate comparison matrix."""
            from .datasheet_compare import compare_parts

            with lock:
                try:
                    res = compare_parts(
                        store,
                        names,
                        metrics=metrics,
                        limit_per_part=limit_per_part,
                    )
                    return _apply_budget({"ok": True, **res}, max_tokens)
                except (ValueError, FileNotFoundError, RuntimeError, OSError) as exc:
                    return {"ok": False, "error": str(exc), "parts": names}

        @server.tool()
        def dkb_solver_hints(
            template: str,
            limit: int = 10,
            max_tokens: int | None = None,
        ) -> dict[str, Any]:
            """Export neutral solver_hints.json (v1.0) strictly from recorded assets."""
            from .family_exchange import build_solver_hints

            with lock:
                try:
                    res = build_solver_hints(store, template, limit=limit)
                    return _apply_budget({"ok": True, **res}, max_tokens)
                except (ValueError, FileNotFoundError, RuntimeError, OSError) as exc:
                    return {"ok": False, "error": str(exc), "template": template}

        @server.tool()
        def dkb_export_targets(
            template: str,
            limit: int = 50,
            max_tokens: int | None = None,
        ) -> dict[str, Any]:
            """Export neutral spec_targets.json (v1.0) strictly from recorded assets."""
            from .family_exchange import build_spec_targets

            with lock:
                try:
                    res = build_spec_targets(store, template, limit=limit)
                    return _apply_budget({"ok": True, **res}, max_tokens)
                except (ValueError, FileNotFoundError, RuntimeError, OSError) as exc:
                    return {"ok": False, "error": str(exc), "template": template}

        @server.tool()
        def dkb_diagnose_symptom(
            sparam_path: str | None = None,
            symptom: str | None = None,
            root_cause: str | None = None,
            template: str | None = None,
            adjoint_gradients: dict[str, Any] | None = None,
            limit: int = 10,
            max_tokens: int | None = None,
        ) -> dict[str, Any]:
            """Match symptoms via PPR, EM manifold, Wilson-LCB Causal Remediation Graph, and adjoint sign."""
            from .family_exchange import diagnose_symptom

            with lock:
                try:
                    res = diagnose_symptom(
                        store,
                        sparam_path=sparam_path,
                        symptom=symptom,
                        root_cause=root_cause,
                        template=template,
                        adjoint_gradients=adjoint_gradients,
                        limit=limit,
                    )
                    return _apply_budget({"ok": True, **res}, max_tokens)
                except (ValueError, FileNotFoundError, RuntimeError, OSError) as exc:
                    return {"ok": False, "error": str(exc)}

        @server.tool()
        def dkb_hygiene_audit(
            check_physics: bool = False,
            quarantine: bool = False,
            contract_exe: str | None = None,
            limit: int = 200,
            max_tokens: int | None = None,
        ) -> dict[str, Any]:
            """Audit missing/corrupt files, convergence failures, coverage gaps, and optional physics checks."""
            from .family_exchange import run_hygiene_audit

            with lock:
                try:
                    res = run_hygiene_audit(
                        store,
                        check_physics=check_physics,
                        quarantine=quarantine,
                        contract_exe=contract_exe,
                        limit=limit,
                    )
                    return _apply_budget({"ok": True, **res}, max_tokens)
                except (ValueError, FileNotFoundError, RuntimeError, OSError) as exc:
                    return {"ok": False, "error": str(exc)}

        @server.tool()
        def dkb_inspect_rfpack(
            zip_path: str,
            max_tokens: int | None = None,
        ) -> dict[str, Any]:
            """Validate and inspect a portable .rfpack.zip (v1.0) bundle without extracting it."""
            from .family_exchange import inspect_rfpack

            try:
                with lock:
                    allowed = _allowed_roots()
                    safe_path = _assert_under_roots(Path(zip_path), allowed)
                res = inspect_rfpack(safe_path)
                return _apply_budget(res, max_tokens)
            except (ValueError, FileNotFoundError, RuntimeError, OSError) as exc:
                return {"ok": False, "error": str(exc), "zip_path": zip_path}

        @server.tool()
        def dkb_export_trajectories(
            out_path: str,
            format: str = "sft",
            verified_only: bool = True,
            template: str | None = None,
            limit: int | None = None,
            include_notes: bool = True,
            dedupe: bool = True,
            stratify_dpo: bool = True,
        ) -> dict[str, Any]:
            """Export sanitized, NDA-filtered SFT/DPO RF design trajectories to JSONL."""
            from .trajectory_export import TrajectoryExportRefused, export_trajectories

            with lock:
                try:
                    res = export_trajectories(
                        store,
                        Path(out_path),
                        format=format,
                        verified_only=verified_only,
                        template=template,
                        limit=limit,
                        include_notes=include_notes,
                        dedupe=dedupe,
                        stratify_dpo=stratify_dpo,
                    )
                    return {"ok": True, **res}
                except (TrajectoryExportRefused, ValueError, OSError) as exc:
                    return {"ok": False, "error": str(exc)}

        @server.tool()
        def dkb_wave_fingerprint(
            target: str,
            port_pair: list[int] | None = None,
            mode: str = "auto",
            max_poles: int = 6,
            max_zeros: int = 6,
            max_tokens: int | None = None,
        ) -> dict[str, Any]:
            """Extract dominant poles, loaded Q, and transmission zeros from a recorded S-parameter sweep."""
            from .service import wave_fingerprint

            pair = (2, 1)
            if port_pair and len(port_pair) == 2:
                pair = (int(port_pair[0]), int(port_pair[1]))
            with lock:
                try:
                    res = wave_fingerprint(
                        store,
                        target,
                        port_pair=pair,
                        mode=mode,
                        max_poles=max_poles,
                        max_zeros=max_zeros,
                    )
                    return _apply_budget({"ok": True, **res}, max_tokens)
                except (KeyError, FileNotFoundError, ValueError, OSError) as exc:
                    return {"ok": False, "error": str(exc), "target": target}

    # What an agent reads between tool calls: assets in full, capability cards, priors, rules.
    register(server, store, lock=lock, profile=profile)
    apply_tool_meta(server)  # before the first tools/list: the SDK caches what a tool publishes

    @server.resource("dkb://status")
    def status_resource() -> str:
        with lock:
            return json.dumps(store.status(exclude_nda=True), ensure_ascii=False, indent=2, default=str)

    @server.resource("dkb://coverage")
    def coverage_resource() -> str:
        with lock:
            return json.dumps(library_coverage(store)["families"], ensure_ascii=False, indent=2)

    return server


def client_config(
    home: str | Path | None = None,
    transport: str = "stdio",
    port: int = 8765,
    profile: str = "compact",
) -> dict[str, Any]:
    """A ready-made client registration for this library."""
    entry: dict[str, Any] = {"command": "dkb", "args": ["mcp"]}
    if home:
        entry["args"] += ["--home", str(home)]
    if profile != "compact":
        entry["args"] += ["--profile", profile]
    if transport == "http":
        entry = {"url": f"http://127.0.0.1:{port}/mcp"}
    return {"mcpServers": {"design-kb": entry}}


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="dkb mcp", description="Serve the library over MCP.")
    parser.add_argument("--home", help="Library folder.")
    parser.add_argument("--transport", choices=("stdio", "http"), default="stdio")
    parser.add_argument("--host", default="127.0.0.1", help="http only. Loopback by default.")
    parser.add_argument("--port", type=int, default=8765, help="http only.")
    parser.add_argument("--profile", choices=("compact", "full"), default="compact",
                        help="Tool profile: compact (7 core tools, default) or full (all tools).")
    parser.add_argument("--print-config", action="store_true",
                        help="Print a client registration snippet and exit.")
    args = parser.parse_args(argv)
    if args.print_config:
        print(json.dumps(client_config(args.home, args.transport, args.port, args.profile), indent=2))
        return
    server = build_server(args.home, profile=args.profile)
    if args.transport == "http":
        if args.host not in ("127.0.0.1", "localhost", "::1"):
            print(
                "warning: binding to a non-loopback address exposes every indexed file "
                "to the network.",
                file=sys.stderr,
            )
        server.run(transport="streamable-http", host=args.host, port=args.port)
    else:
        server.run(transport="stdio")


if __name__ == "__main__":
    main()
