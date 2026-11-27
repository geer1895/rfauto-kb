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

INSTRUCTIONS = (
    "design-kb is a local knowledge base of engineering design files: simulation runs, "
    "measurements, netlists, datasheets, papers. Use dkb_search for free text (with automatic "
    "hybrid word + vector ranking when local vectors are embedded) or structured filters, "
    "dkb_get to read one result in full, dkb_stats and dkb_coverage to see what the "
    "library holds, dkb_context to gather the runs, points and passages for one question in plain "
    "words, dkb_prior_pack for historical design points of one template family, "
    "dkb_prior_spec for PiBO/Optuna prior distributions with drift checks and diverse seeds, "
    "dkb_compare for side-by-side comparison and empirical deltas across recorded runs or points, "
    "dkb_find_design to filter recorded designs matching target frequency, S11/S21, port count or substrate, "
    "dkb_diagnose for troubleshooting rules, sensitivity rankings and bounded prior ranges, and "
    "dkb_verify_citations to check verbatim quotes and parameter provenance before citing them, "
    "dkb_graph_neighbors for what the relations lead to from an asset (a rule to the runs it fired "
    "on, a run to its template, curve and points), dkb_pareto_front for the trade-offs between "
    "recorded metrics, and dkb_transfer_prior for a band or substrate with no exact match. Record "
    "what was learned with dkb_record_note, citing verbatim quotes: a note whose evidence does not "
    "check out is refused, and one that is written waits for a person's approval. "
    "Every result names the file it came from; quote that path when you cite it. The library "
    "reports what files record and never computes physics."
)

_LOCK = threading.RLock()


def _load_mcp():
    try:
        from mcp.server.mcpserver import MCPServer
    except ImportError as exc:  # the core does not depend on the MCP SDK
        raise SystemExit(
            "the MCP SDK is not installed. Run: pip install 'design-kb[mcp]'"
        ) from exc
    return MCPServer


def build_server(home: str | Path | None = None) -> Any:
    """Build the server. Split out from ``main`` so tests can drive it directly."""
    from . import __version__
    from .config import LibraryConfig
    from .connectors import default_registry
    from .context import context_pack, neighborhood
    from .pipeline import Ingestor
    from .search import SearchQuery
    from .service import (
        compare_design_assets,
        diagnose_design_issue,
        export_prior_spec,
        find_designs_by_spec,
        group_stats,
        library_coverage,
        prior_pack,
        search_assets,
        verify_answer_citations,
    )
    from .store import Store

    config = LibraryConfig.load(home)
    store = Store.open(config.home / "dkb.sqlite3", threaded=True)
    server = _load_mcp()(name="design-kb", version=__version__, instructions=INSTRUCTIONS)

    def get_encoder():
        spec = config.models.vector_encoder
        if not spec:
            return None
        from .vectors import encoder_cached

        return encoder_cached(spec)

    def get_reranker():
        spec = config.models.reranker
        if not spec:
            return None
        from .vectors import reranker_cached

        return reranker_cached(spec)

    def parse(conditions: list[str] | None) -> list[tuple[str, str, str]]:
        from .search import parse_where

        return [parse_where(item) for item in (conditions or [])]

    @server.tool()
    def dkb_status() -> dict[str, Any]:
        """Counts of what the library holds: files, assets by kind, by level, by status.

        Level 0 means a file is only cataloged (findable, contents unread); level 3
        means headings, tables and figures were understood. Call this first to
        learn which roots exist and what is worth searching for."""
        with _LOCK:
            return store.status()

    @server.tool()
    def dkb_coverage() -> dict[str, Any]:
        """Which families of files were understood how far, and which file types
        still have no connector (level 0). Use it to see whether a kind of file
        you are about to ask about was actually read."""
        with _LOCK:
            return library_coverage(store)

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

        Returns total count and hits. Each hit has an asset_id for dkb_get, the
        file path and root it came from, a snippet, its coverage, and its main fields.
        With graph_expand an empty-or-not "linked" list comes besides them.
        """
        with _LOCK:
            try:
                from .synonyms import load_library_synonyms

                conditions = parse(where)
                encoder = get_encoder() if mode != "word" else None
                reranker = get_reranker() if mode != "word" else None
                use_expand = config.search.query_expansion if expand is None else expand
                extra = load_library_synonyms(config) if use_expand else ()
                return search_assets(
                    store, text=query or None, kinds=kinds, roots=root, where=conditions,
                    limit=limit, offset=offset, min_coverage=min_coverage,
                    encoder=encoder, reranker=reranker, mode=mode,
                    expand=use_expand, extra_synonyms=extra, graph_expand=graph_expand,
                )
            except (ValueError, RuntimeError, OSError) as exc:
                return {"error": str(exc), "total": 0, "hits": [], "where": where}

    @server.tool()
    def dkb_get(asset_id: str) -> dict[str, Any]:
        """One asset in full, by the asset_id a search returned.

        Includes every field, the complete text, and every file that holds it.
        The path is relative to its root; the root's absolute folder is in
        dkb_status. A design note (id starting with "note:") is returned with
        its claim, status and evidence in the same shape."""
        with _LOCK:
            if asset_id.startswith("note:"):
                note = store.get_note(asset_id[len("note:"):])
                if note is None:
                    return {"error": f"no such note: {asset_id}", "asset_id": asset_id}
                return {"asset_id": asset_id, "kind": "design_note", **note}
            asset = store.get_asset(asset_id)
            if asset is None:
                return {"error": f"no such asset: {asset_id}", "asset_id": asset_id}
            for item in asset.get("files", []):
                record = store.get_root(item["root"])
                if record is not None:
                    item["absolute_path"] = str(Path(record["path"]) / item["rel_path"])
            return asset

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
        with _LOCK:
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
        with _LOCK:
            return prior_pack(
                store, template_family, band_ghz=band_ghz, f0_ghz=f0_ghz, substrate=substrate,
                top_k=top_k, fidelity=fidelity, allow_fake=allow_fake,
            )

    @server.tool()
    def dkb_context(query: str, budget_chars: int = 6000, max_items: int = 14,
                    allow_fake: bool = False) -> dict[str, Any]:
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
        with _LOCK:
            return context_pack(store, query, budget_chars=budget_chars, max_items=max_items,
                                allow_fake=allow_fake, encoder=get_encoder(), reranker=get_reranker())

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
        with _LOCK:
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
        with _LOCK:
            if root is not None and config.root(root) is None:
                return {"error": f"unknown root: {root}", "roots": [r.name for r in config.roots]}
            targets = [config.root(root)] if root else config.roots
            ingestor = Ingestor(store, default_registry(config.connectors_disabled), config.home,
                                config.ingest, guard=not dry_run)
            scans = [
                {"root": target.name, **ingestor.scan(target, dry_run=dry_run).to_dict()}
                for target in targets
            ]
            # Structured output has to be an object, so never return a bare list.
            return scans[0] if root else {"scans": scans}

    @server.tool()
    def dkb_verify_citations(citations: list[dict[str, Any]]) -> dict[str, Any]:
        """Verify answer-level quotes and numeric claims against recorded assets.

        Each entry in ``citations`` should provide ``asset_id`` and ``quote``,
        plus optional ``claim`` and ``expected_path``. Every quote is checked
        verbatim (case- and whitespace-normalized) against the asset's text or
        structured fields. Use this before stating design recommendations or values."""
        with _LOCK:
            return verify_answer_citations(store, citations)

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
        with _LOCK:
            from .synonyms import load_library_synonyms

            extra = load_library_synonyms(config) if config.search.query_expansion else ()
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
                encoder=get_encoder(),
                reranker=get_reranker(),
                expand=config.search.query_expansion,
                extra_synonyms=extra,
            )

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
        with _LOCK:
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
        with _LOCK:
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
        with _LOCK:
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
        with _LOCK:
            from .graph import neighbors

            return neighbors(store, asset_ids, hops=max(1, min(hops, 3)), limit=max(1, limit))

    @server.tool()
    def dkb_pareto_front(
        template_family: str,
        objectives: list[dict[str, Any]],
        allow_fake: bool = False,
        limit: int | None = None,
    ) -> dict[str, Any]:
        """The Pareto front of a template family's recorded points over several metrics.

        Args:
            template_family: The model name runs record, e.g. wilkinson_power_divider.
            objectives: At least two, each {"metric": "<recorded metric name>",
                "direction": "min" | "max"}, e.g. s11_db_max_in_band:min.
            allow_fake: Include points from the analytic stand-in channel.
            limit: At most this many points.

        Returns "front" (the points no other beats on one metric without being
        worse on another; each keeps its asset_id, params and recorded values),
        "ranks" for every point, and a "summary" of the trade-offs. Derived from
        the records (derived=true): a description of what was tried, not a design verdict."""
        with _LOCK:
            from .pareto import compute_pareto_front

            try:
                return compute_pareto_front(store, template_family, objectives, real_only=not allow_fake, limit=limit)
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
        with _LOCK:
            from .transfer import compute_rgpe_weights, match_source_tasks, suggest_scaled_bounds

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
        with _LOCK:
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

    # What an agent reads between tool calls: assets in full, capability cards, priors, rules.
    from .mcp_content import apply_tool_meta, register

    register(server, store)
    apply_tool_meta(server)  # before the first tools/list: the SDK caches what a tool publishes

    @server.resource("dkb://status")
    def status_resource() -> str:
        with _LOCK:
            return json.dumps(store.status(), ensure_ascii=False, indent=2, default=str)

    @server.resource("dkb://coverage")
    def coverage_resource() -> str:
        with _LOCK:
            return json.dumps(library_coverage(store)["families"], ensure_ascii=False, indent=2)

    return server


def client_config(home: str | Path | None = None, transport: str = "stdio", port: int = 8765) -> dict[str, Any]:
    """A ready-made client registration for this library."""
    entry: dict[str, Any] = {"command": "dkb", "args": ["mcp"]}
    if home:
        entry["args"] += ["--home", str(home)]
    if transport == "http":
        entry = {"url": f"http://127.0.0.1:{port}/mcp"}
    return {"mcpServers": {"design-kb": entry}}


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="dkb mcp", description="Serve the library over MCP.")
    parser.add_argument("--home", help="Library folder.")
    parser.add_argument("--transport", choices=("stdio", "http"), default="stdio")
    parser.add_argument("--host", default="127.0.0.1", help="http only. Loopback by default.")
    parser.add_argument("--port", type=int, default=8765, help="http only.")
    parser.add_argument("--print-config", action="store_true",
                        help="Print a client registration snippet and exit.")
    args = parser.parse_args(argv)
    if args.print_config:
        print(json.dumps(client_config(args.home, args.transport, args.port), indent=2))
        return
    server = build_server(args.home)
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
