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
import sys
import threading
from pathlib import Path
from typing import Any

INSTRUCTIONS_FULL = (
    "design-kb is a local knowledge base of engineering design files: simulation runs, "
    "measurements, netlists, datasheets, papers. Use dkb_search for free text (hybrid word + "
    "vector ranking when local vectors exist) or structured filters, dkb_get to read one asset "
    "in full (supports max_chars/offset pagination), dkb_context to gather runs/points/passages "
    "for one question, dkb_find_design to filter by RF specs, dkb_compare to compare assets side "
    "by side, dkb_verify_citations to verify verbatim quotes before citing them, dkb_status, dkb_stats, "
    "and dkb_coverage to inspect library counts and connector coverage, dkb_scan to index folders, "
    "dkb_read_file to ingest a single file on demand, dkb_wave_search for S-parameter mask/curve "
    "search, dkb_waveform_features for derived RF features, dkb_compare_curves for curve diffs inside "
    "registered roots, dkb_antenna_patterns for radiation patterns, dkb_prior_pack and dkb_prior_spec "
    "for historical design points and optimizer priors, dkb_transfer_prior for guided-wavelength "
    "scaling, dkb_pareto_front for recorded trade-offs, dkb_diagnose for rules/sensitivities/"
    "bounds, dkb_record_note for evidence-checked pending notes, dkb_graph and dkb_graph_neighbors "
    "for asset relations, dkb_hygiene_audit for library health checks, dkb_convergence for solver "
    "convergence telemetry, dkb_inspect_rfpack for read-only .rfpack.zip validation, and "
    "dkb_solver_hints / dkb_export_targets for neutral JSON exports, and dkb_analyze to list or run "
    "read-only RF memory analyzer plugins (design_kb.analyzers: fidelity_bias, failure_radar, "
    "datasheet_compare, dimensionless, plot_digitizer, worked_case). "
    "Every result names the file it came from; quote that path when you cite it. "
    "The library reports what files record and never computes physics."
)

INSTRUCTIONS_COMPACT = (
    "design-kb is a local knowledge base of engineering design files. This compact profile exposes "
    "7 core tools: dkb_search, dkb_get, dkb_context, dkb_find_design, dkb_wave_search, "
    "dkb_read_file, and dkb_verify_citations. Every result names the file it came from; "
    "quote that path when you cite it. The library reports what files record and never computes physics."
)

INSTRUCTIONS = INSTRUCTIONS_FULL

COMPACT_TOOLS = frozenset({
    "dkb_search",
    "dkb_get",
    "dkb_context",
    "dkb_find_design",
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
            'the MCP SDK is not installed. Install from source (pip install -e ".[mcp]") '
            'or GitHub wheel (pip install "design-kb[mcp] @ <wheel.whl>").'
        ) from exc
    return MCPServer


class _LazyStore:
    """Defer opening ``dkb.sqlite3`` until the first real tool/resource/prompt access."""

    def __init__(self, db_path: Path, lock: threading.RLock) -> None:
        self._db_path = db_path
        self._lock = lock
        self._store: Any = None

    def _get(self) -> Any:
        with self._lock:
            if self._store is None:
                from .store import Store

                self._store = Store.open(self._db_path, threaded=True)
            return self._store

    def close(self) -> None:
        with self._lock:
            if self._store is not None:
                self._store.close()
                self._store = None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._get(), name)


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
        antenna_patterns,
        compare_curves,
        compare_design_assets,
        diagnose_design_issue,
        export_prior_spec,
        find_designs_by_spec,
        group_stats,
        library_coverage,
        prior_pack,
        read_single_file,
        search_assets,
        verify_answer_citations,
        waveform_features,
        waveform_search,
    )
    from .store import Store

    config = LibraryConfig.load(home)
    db_path = config.home / "dkb.sqlite3"
    lock = threading.RLock()
    store = _LazyStore(db_path, lock)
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
            from .nda import nda_asset_ids, nda_note_ids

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
            from .nda import all_nda_root_names

            if root in all_nda_root_names(local_store, config=config):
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
    def dkb_wave_search(
        f_min_ghz: float | None = None,
        f_max_ghz: float | None = None,
        s11_max_db: float | None = None,
        s21_min_db: float | None = None,
        s21_max_db: float | None = None,
        query_freqs_hz: list[float] | None = None,
        s11_db: list[float] | None = None,
        s21_db: list[float] | None = None,
        phase_aware: bool = False,
        channels: list[str] | None = None,
        exact_rerank: bool = True,
        normalized: bool = False,
        scale_invariant: bool = False,
        reactance_sign: str | None = None,
        gamma_target: list[float] | None = None,
        gamma_radius: float | None = None,
        f0_ghz: float | None = None,
        bw_ghz: float | None = None,
        f_res_min_ghz: float | None = None,
        f_res_max_ghz: float | None = None,
        fbw_min_pct: float | None = None,
        q_min: float | None = None,
        q_max: float | None = None,
        amp_imbalance_max_db: float | None = None,
        phase_imbalance_max_deg: float | None = None,
        phase_diff_target_deg: float | None = None,
        isolation_max_db: float | None = None,
        iso_max_db: float | None = None,
        rli_max_db: float | None = None,
        rlo_max_db: float | None = None,
        excess_il_max_db: float | None = None,
        tx_phase_delta_max_deg: float | None = None,
        gd_ripple_max_ns: float | None = None,
        kind: str = "similar",
        n_ports: int | None = None,
        min_coverage: float = 0.8,
        allow_out_of_band: bool = False,
        limit: int = 20,
    ) -> dict[str, Any]:
        """Search indexed S-parameter waveform signatures by mask, curve, normalized shape, or features.

        Pass ``f_min_ghz`` + ``f_max_ghz`` (with optional ``s11_max_db``,
        ``s21_min_db``, ``s21_max_db``) for specification mask search,
        ``query_freqs_hz`` with ``s11_db``/``s21_db`` for curve similarity
        (set ``normalized=True`` for cross-band ``(f - f0) / BW`` matching),
        or derived feature bounds (``f_res_min_ghz``, ``fbw_min_pct``, ``q_min``,
        ``rli_max_db``, ``rlo_max_db``, ``excess_il_max_db``, ``iso_max_db``,
        ``amp_imbalance_max_db``, ``phase_imbalance_max_deg``,
        ``tx_phase_delta_max_deg``, ``gd_ripple_max_ns``).
        By default, zero-coverage / endpoint-touch out-of-band candidates are
        excluded unless ``allow_out_of_band=True``. NDA roots are always excluded.
        """
        from .service import search_waveforms_by_features

        feature_filters = {
            "f_res_min_ghz": f_res_min_ghz,
            "f_res_max_ghz": f_res_max_ghz,
            "fbw_min_pct": fbw_min_pct,
            "q_min": q_min,
            "q_max": q_max,
            "amp_imbalance_max_db": amp_imbalance_max_db,
            "phase_imbalance_max_deg": phase_imbalance_max_deg,
            "phase_diff_target_deg": phase_diff_target_deg,
            "isolation_max_db": isolation_max_db,
            "iso_max_db": iso_max_db,
            "rli_max_db": rli_max_db,
            "rlo_max_db": rlo_max_db,
            "excess_il_max_db": excess_il_max_db,
            "tx_phase_delta_max_deg": tx_phase_delta_max_deg,
            "gd_ripple_max_ns": gd_ripple_max_ns,
        }
        has_feature_filters = any(val is not None for val in feature_filters.values())
        has_mask_or_smith = any(
            val is not None
            for val in (f_min_ghz, f_max_ghz, s11_max_db, s21_min_db, s21_max_db, reactance_sign, gamma_target, gamma_radius)
        )
        with lock:
            try:
                if has_feature_filters and query_freqs_hz:
                    raise ValueError("cannot combine query_freqs_hz with derived waveform feature filters")
                if has_feature_filters and has_mask_or_smith:
                    raise ValueError("cannot combine mask/Smith parameters with derived waveform feature filters")
                if query_freqs_hz and has_mask_or_smith:
                    raise ValueError("cannot combine query_freqs_hz with mask/Smith parameters")
                if phase_aware:
                    raise ValueError(
                        "phase_aware=True requires phase data (s11_phase_rad/query_path), which is not supported by dkb_wave_search; use CLI `dkb wave-search --curve-file ... --phase-aware`"
                    )
                if has_feature_filters:
                    res = search_waveforms_by_features(
                        store,
                        **feature_filters,
                        n_ports=n_ports,
                        exclude_nda=True,
                        limit=limit,
                    )
                    return {"ok": True, **res}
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
                    phase_aware=phase_aware,
                    channels=channels,
                    exact_rerank=exact_rerank,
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
                    exclude_nda=True,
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
            """Bring the library up to date with non-NDA folders on disk.

            Safe to repeat: unchanged files are skipped. While a folder is scanned
            this process cannot write into it. Roots marked ``nda=true`` are
            excluded from MCP scanning (use the local CLI for NDA roots).

            Args:
                root: One root by name; omit for every non-NDA root.
                dry_run: true reports what would change and writes nothing (the
                    default). Pass false to actually update."""
            from .nda import nda_root_names

            with lock:
                db_nda = nda_root_names(store)
            public_roots = [
                r for r in config.roots
                if not getattr(r, "nda", False) and r.name not in db_nda
            ]
            public_names = [r.name for r in public_roots]
            if root is not None:
                target_cfg = config.root(root)
                if target_cfg is None or getattr(target_cfg, "nda", False) or root in db_nda:
                    return {"error": f"unknown root: {root}", "roots": public_names}
                targets = [target_cfg]
            else:
                targets = public_roots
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
        def dkb_coverage(root: str | None = None) -> dict[str, Any]:
            """Report connector parsing depth by file family (NDA roots excluded)."""
            with lock:
                try:
                    return library_coverage(store, root=root, include_nda=False)
                except ValueError as exc:
                    return {"error": str(exc)}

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
            """Export optimizer-ready PiBO/Optuna prior search space, drift guard, and diverse seeds (NDA-filtered)."""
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
        def dkb_transfer_prior(
            template_family: str,
            band_ghz: list[float],
            substrate: str | dict[str, Any] | None = None,
            allow_fake: bool = False,
        ) -> dict[str, Any]:
            """First-order guided-wavelength scaling of a family's recorded lengths (NDA-filtered, derived)."""
            from .priors import suggest_scaled_bounds

            with lock:
                try:
                    return suggest_scaled_bounds(
                        store,
                        template_family,
                        target_band_ghz=band_ghz,
                        target_substrate=substrate,
                        real_only=not allow_fake,
                        substrates=config.substrates,
                    )
                except (ValueError, RuntimeError) as exc:
                    return {"error": str(exc), "template_family": template_family}

        @server.tool()
        def dkb_graph_neighbors(
            asset_ids: list[str], hops: int = 1, limit: int = 200,
        ) -> dict[str, Any]:
            """Traverse the evidence graph around ``asset_ids`` (NDA-filtered)."""
            from .graph import neighbors

            with lock:
                return neighbors(
                    store,
                    asset_ids,
                    hops=max(1, min(hops, 3)),
                    limit=max(1, limit),
                    include_nda=False,
                )

        @server.tool()
        def dkb_hygiene_audit(
            check_physics: bool = False,
            quarantine: bool = False,
            contract_exe: str | None = None,
            limit: int = 200,
            max_tokens: int | None = None,
        ) -> dict[str, Any]:
            """Audit missing/corrupt files, convergence failures, coverage gaps, and optional physics checks (NDA-filtered)."""
            from .family_exchange import run_hygiene_audit

            with lock:
                try:
                    res = run_hygiene_audit(
                        store,
                        check_physics=check_physics,
                        quarantine=quarantine,
                        contract_exe=contract_exe,
                        limit=limit,
                        include_nda=False,
                    )
                    return _apply_budget({"ok": True, **res}, max_tokens)
                except (ValueError, FileNotFoundError, RuntimeError, OSError) as exc:
                    return {"ok": False, "error": str(exc)}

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
            from .nda import (
                all_nda_root_names,
                all_nda_root_paths,
                normalize_fs_path,
                resolve_clean_path,
            )

            nda_names = all_nda_root_names(store, config=config)
            nda_paths = all_nda_root_paths(store, config=config)
            roots: list[Path] = []
            seen: set[str] = set()
            for raw_dir in (
                *(r.path for r in config.roots if not r.nda and r.name not in nda_names),
                *(r["path"] for r in store.list_roots() if r["name"] not in nda_names),
            ):
                raw_s = str(raw_dir or "").strip()
                if not raw_s or raw_s.startswith("virtual://"):
                    continue
                resolved = resolve_clean_path(raw_s)
                key = normalize_fs_path(resolved)
                if key not in seen and key not in nda_paths:
                    seen.add(key)
                    roots.append(resolved)
            return roots

        def _assert_under_roots(candidate: Path, allowed: list[Path]) -> Path:
            from .nda import all_nda_root_paths, is_path_under, resolve_clean_path

            resolved = resolve_clean_path(candidate)
            for nda_p in all_nda_root_paths(store, config=config):
                if is_path_under(resolved, nda_p):
                    raise ValueError(f"curve path is outside registered roots: {candidate}")
            for root_dir in allowed:
                if is_path_under(resolved, root_dir):
                    return resolved
            raise ValueError(f"curve path is outside registered roots: {candidate}")

        def _resolve_curve_file(asset_id: str | None, raw_path: str | None, allowed: list[Path]) -> Path:
            if asset_id:
                from .nda import nda_asset_ids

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
        def dkb_compare_curves(
            asset_id_a: str | None = None,
            asset_id_b: str | None = None,
            path_a: str | None = None,
            path_b: str | None = None,
            band_ghz: list[float] | None = None,
            port_map: str | None = None,
            suggest_rules: bool = False,
        ) -> dict[str, Any]:
            """Compare two S-parameter curves on their overlapping frequency grid.

            Accepts ``asset_id_a``/``asset_id_b`` or ``path_a``/``path_b`` plus
            optional ``port_map`` (e.g. ``"5:1,2,3,4"``, ``"1:2,3:4"``, or
            legacy ``"1,2,3,4"``). All file paths are resolved strictly inside
            registered library roots.
            """
            with lock:
                try:
                    from .waveform_features import parse_port_map

                    allowed = _allowed_roots()
                    if not allowed:
                        raise ValueError("no registered roots available for curve comparison")
                    resolved_a = _resolve_curve_file(asset_id_a, path_a, allowed)
                    resolved_b = _resolve_curve_file(asset_id_b, path_b, allowed)
                    parsed_map = parse_port_map(port_map) if port_map else None
                    res = compare_curves(
                        resolved_a,
                        resolved_b,
                        band_ghz=band_ghz,
                        port_map=parsed_map,
                        store=(store if suggest_rules else None),
                    )
                    return {"ok": True, **res}
                except (ValueError, RuntimeError, OSError) as exc:
                    return {"ok": False, "error": str(exc)}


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
        def dkb_analyze(
            analyzer_id: str,
            params: dict[str, Any] | None = None,
            max_tokens: int | None = None,
        ) -> dict[str, Any]:
            """List or run a read-only ``design_kb.analyzers`` plugin with fail-closed NDA isolation.

            Pass ``analyzer_id="list"`` to inspect registered analyzers, or pass a
            plugin ID such as ``fidelity_bias``, ``failure_radar``,
            ``datasheet_compare``, ``dimensionless``, ``plot_digitizer``, or
            ``worked_case`` with its keyword arguments in ``params``. File writes
            (``out_path``) are disallowed; any file input path must lie inside a
            registered non-NDA root.
            """
            from .analyzers import analyzer_registry

            aid = str(analyzer_id or "").strip()
            if aid == "list":
                items = analyzer_registry.catalog()
                return _apply_budget({"ok": True, "analyzers": items, "count": len(items)}, max_tokens)
            if analyzer_registry.get(aid) is None:
                return {
                    "ok": False,
                    "error": f"unknown analyzer {aid!r}; available: {', '.join(analyzer_registry.ids)}",
                }
            kwargs = dict(params) if isinstance(params, dict) else {}
            if kwargs.get("out_path"):
                return {
                    "ok": False,
                    "error": "dkb_analyze is read-only; out_path file writes are disallowed",
                }
            if "svg_text" in kwargs and kwargs["svg_text"] is not None:
                raw_svg = kwargs["svg_text"]
                if not isinstance(raw_svg, str) or not raw_svg.lstrip("\ufeff \t\r\n").startswith("<"):
                    return {
                        "ok": False,
                        "analyzer_id": aid,
                        "error": "svg_text must be inline SVG XML starting with '<'",
                    }
            with lock:
                try:
                    from .nda import reject_file_uri

                    for key in ("input_path", "svg_path", "img_path"):
                        raw_val = kwargs.get(key)
                        if not raw_val:
                            continue
                        reject_file_uri(str(raw_val))
                        allowed = _allowed_roots()
                        if not allowed:
                            raise ValueError("no registered non-NDA roots available")
                        try:
                            safe = _assert_under_roots(Path(str(raw_val)), allowed)
                        except ValueError as exc:
                            raise ValueError("input path is outside registered non-NDA roots") from exc
                        kwargs[key] = str(safe)
                    res = analyzer_registry.run(aid, store, **kwargs)
                    return _apply_budget({"ok": True, "analyzer_id": aid, **res}, max_tokens)
                except OSError:
                    return {"ok": False, "analyzer_id": aid, "error": "analyzer file I/O failed"}
                except (ValueError, KeyError, RuntimeError, TypeError) as exc:
                    return {"ok": False, "analyzer_id": aid, "error": str(exc)}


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
            return json.dumps(library_coverage(store, include_nda=False)["families"], ensure_ascii=False, indent=2)

    return server


def client_config(
    home: str | Path | None = None,
    transport: str = "stdio",
    port: int = 8765,
    profile: str = "compact",
    host: str = "127.0.0.1",
) -> dict[str, Any]:
    """A ready-made client registration for this library."""
    entry: dict[str, Any] = {"command": "dkb", "args": ["mcp"]}
    if home:
        entry["args"] += ["--home", str(home)]
    if profile != "compact":
        entry["args"] += ["--profile", profile]
    if transport == "http":
        fmt_host = f"[{host}]" if ":" in host and not host.startswith("[") else host
        entry = {"url": f"http://{fmt_host}:{port}/mcp"}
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
        print(json.dumps(client_config(args.home, args.transport, args.port, args.profile, host=args.host), indent=2))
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
