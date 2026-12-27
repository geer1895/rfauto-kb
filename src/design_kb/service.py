"""What the command line, the MCP server and the JSON service all call.

Everything here takes a :class:`Store` and returns plain JSON-safe data: no
printing, no exit codes, no knowledge of who is asking. That is what lets one
search answer a terminal command and an agent's tool call alike.
"""

from __future__ import annotations

import json
import math
import statistics
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .search import SearchQuery, hybrid_search, related_hits, run_stats
from .store import Store

# Field names that make a hit heavy without helping anyone choose it. They stay
# on the asset and come back with ``get``.
_BULKY = (
    "files", "members", "siblings", "curves", "calibration", "recorded", "teaching",
    "diagnosis", "meta_keys_present", "data", "outline",
)
_MAX_LIST = 12
_TIER_ORDER = {"hfss": 0.0, "openems": 0.0, "ads": 0.0, "comsol": 0.0, "elmer": 0.0,
               "helm": 0.0, "rfauto-helm": 0.0, "mixed": 0.5, "unknown": 1.0}


def _trim(value: Any, depth: int = 0) -> Any:
    if isinstance(value, dict):
        if depth >= 3:
            return "{...}" if value else {}
        return {str(key): _trim(item, depth + 1) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        if len(value) > _MAX_LIST:
            head = [_trim(item, depth + 1) for item in value[:_MAX_LIST]]
            return [*head, f"... {len(value) - _MAX_LIST} more"]
        return [_trim(item, depth + 1) for item in value]
    if isinstance(value, str) and len(value) > 600:
        return value[:600] + "…"
    return value


def summarize(hit: dict[str, Any]) -> dict[str, Any]:
    """A search hit as handed to a caller: enough to judge it, not all of it."""
    files = [
        {"root": item["root"], "path": item["rel_path"]}
        for item in hit.get("files", [])[:5]
    ]
    if len(hit.get("files", [])) > 5:
        files.append({"more": len(hit["files"]) - 5})
    fields = {key: _trim(value) for key, value in hit["fields"].items() if key not in _BULKY}
    return {
        "asset_id": hit["asset_id"],
        "kind": hit["kind"],
        "title": hit["title"],
        "level": hit["level"],
        "method": hit["method"],
        "locator": hit["locator"],
        "snippet": hit["snippet"],
        "score": round(hit["score"], 4) if isinstance(hit["score"], float) and math.isfinite(hit["score"]) else hit["score"],
        "coverage": hit.get("coverage"),  # the share of the query's words the asset holds; None without a text
        **({"similarity": hit["similarity"]} if "similarity" in hit else {}),
        **({"rerank_score": hit["rerank_score"]} if "rerank_score" in hit else {}),
        **({"retrieval_mode": hit["retrieval_mode"]} if "retrieval_mode" in hit else {}),
        **({"graph": hit["graph"]} if "graph" in hit else {}),  # how the relations led to it
        # Other assets the near-duplicate pass found to be copies of this one, folded behind it.
        **({"copies": hit["copies"], "copy_count": hit["copy_count"]} if "copy_count" in hit else {}),
        **(
            {"duplicate_archive_copies_folded": hit["duplicate_archive_copies_folded"]}
            if "duplicate_archive_copies_folded" in hit
            else {}
        ),
        **({"evidence": hit["evidence"]} if hit["kind"] == "design_note" else {}),
        "files": files,
        "fields": fields,
    }


def search_assets(
    store: Store,
    *,
    text: str | None = None,
    kinds: list[str] | None = None,
    roots: list[str] | None = None,
    exts: list[str] | None = None,
    where: list[tuple[str, str, str]] | None = None,
    limit: int = 20,
    offset: int = 0,
    full: bool = False,
    min_coverage: float = 0.0,
    encoder: Any = None,
    reranker: Any = None,
    mode: str = "auto",
    expand: bool = True,
    extra_synonyms: tuple[tuple[str, ...], ...] = (),
    graph_expand: bool = False,
) -> dict[str, Any]:
    hits, total = hybrid_search(
        store,
        SearchQuery(
            text=text, kinds=list(kinds or []), roots=list(roots or []),
            exts=list(exts or []), where=list(where or []), limit=limit, offset=offset,
            min_coverage=min_coverage,
        ),
        encoder=encoder,
        reranker=reranker,
        mode=mode,
        expand=expand,
        extra_synonyms=extra_synonyms,
    )
    linked = related_hits(store, hits, text, kinds=kinds or None, roots=roots or None) if graph_expand else []
    return {
        "total": total,
        "offset": offset,
        "hits": hits if full else [summarize(hit) for hit in hits],
        # What the relations lead to from the hits: alongside them, never in their place.
        "linked": linked if full else [summarize(hit) for hit in linked],
    }


def group_stats(store: Store, by: str, query: SearchQuery) -> list[dict[str, Any]]:
    return run_stats(store, query, by)


def library_coverage(store: Store, root: str | None = None) -> dict[str, Any]:
    """How far each family of files was understood, and what still has no connector."""
    per_ext: dict[str, dict[str, Any]] = {}
    if root is None:
        for row in store.list_roots():
            for ext, stat in store.coverage(row["id"])["per_ext"].items():
                merged = per_ext.setdefault(
                    ext, {"ext": ext, "count": 0, "max_level": 0, "by_status": {}, "by_level": {}},
                )
                merged["count"] += stat["count"]
                merged["max_level"] = max(merged["max_level"], stat["max_level"])
                for key in ("by_status", "by_level"):
                    for name, count in stat[key].items():
                        merged[key][name] = merged[key].get(name, 0) + count
    else:
        record = store.get_root(root)
        if record is None:
            known = [r["name"] for r in store.list_roots()]
            hint = (
                f" (registered roots: {', '.join(known)})"
                if known
                else " (no roots registered yet; run: dkb root add <name> <path>)"
            )
            raise ValueError(f"unknown root: {root}{hint}")
        per_ext = store.coverage(record["id"])["per_ext"]

    from .formats import FAMILY_ORDER, family_of

    families: dict[str, dict[str, Any]] = {}
    for ext, stat in per_ext.items():
        family = family_of(ext)
        bucket = families.setdefault(family, {"files": 0, "by_level": {}, "by_status": {}})
        bucket["files"] += stat["count"]
        for key in ("by_level", "by_status"):
            for name, count in stat[key].items():
                bucket[key][name] = bucket[key].get(name, 0) + count
    waiting = sorted(
        (
            {"ext": ext or "(none)", "count": stat["count"]}
            for ext, stat in per_ext.items()
            if stat["max_level"] == 0 and stat["count"]
        ),
        key=lambda item: -item["count"],
    )
    order = (*FAMILY_ORDER, *(name for name in families if name not in FAMILY_ORDER))
    return {
        "families": {
            name: {
                "files": families[name]["files"],
                "by_level": dict(families[name]["by_level"]),
                "by_status": dict(families[name]["by_status"]),
            }
            for name in order if name in families
        },
        "no_connector_yet": waiting[:50],
        "no_connector_total_exts": len(waiting),
        "per_extension": per_ext,
    }


# ------------------------------------------------------------------ prior pack
_POINT_KEYS = (
    "template_family", "params", "cost", "trial_number", "sample_number", "point_kind", "study",
    "campaign", "channel", "fidelity_tier", "source_file", "run_id", "design_id", "verdict",
    "band_ghz", "substrate", "objectives", "contract_audit",
)
_RUN_KEYS = (
    "run_id", "template_family", "band_ghz", "freq_range_ghz", "substrate", "bounds", "campaign",
    "study", "objectives", "channel", "fidelity_tier", "integrity", "commit", "contract_audit",
)


def _has_design_facets(store: Store) -> bool:
    """Return True when ``design_facets`` exists and contains at least one row."""
    table = store.conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'design_facets'"
    ).fetchone()
    if table is None:
        return False
    return store.conn.execute("SELECT 1 FROM design_facets LIMIT 1").fetchone() is not None


def _hydrate_assets(
    store: Store,
    asset_ids: list[str],
    keys: tuple[str, ...],
) -> dict[str, dict[str, Any]]:
    """Batch-hydrate selected JSON fields from ``assets`` for known ``asset_id``s."""
    out: dict[str, dict[str, Any]] = {}
    if not asset_ids:
        return out
    unique_keys = tuple(dict.fromkeys(keys))
    columns = ", ".join(
        f"json_extract(a.fields_json, '$.{key}') AS \"{key}\"" for key in unique_keys
    )
    for start in range(0, len(asset_ids), 400):
        chunk = asset_ids[start : start + 400]
        marks = ",".join("?" * len(chunk))
        rows = store.conn.execute(
            f"SELECT a.asset_id, {columns} FROM assets a WHERE a.asset_id IN ({marks})",
            chunk,
        ).fetchall()
        for row in rows:
            record: dict[str, Any] = {"asset_id": row["asset_id"]}
            for key in unique_keys:
                value = row[key]
                if isinstance(value, str) and value[:1] in "[{":
                    try:
                        value = json.loads(value)
                    except ValueError:
                        pass
                record[key] = value
            out[str(row["asset_id"])] = record
    return out


def _hydrate_runs_by_id(store: Store, run_ids: list[str]) -> dict[str, dict[str, Any]]:
    """Look up ``design_run`` records via the indexed ``design_facets.run_id`` column."""
    if not run_ids:
        return {}
    run_aids: list[str] = []
    for start in range(0, len(run_ids), 400):
        chunk = run_ids[start : start + 400]
        marks = ",".join("?" * len(chunk))
        for row in store.conn.execute(
            f"SELECT asset_id FROM design_facets WHERE kind = 'design_run' AND run_id IN ({marks})",
            chunk,
        ):
            run_aids.append(str(row[0]))
    hydrated = _hydrate_assets(store, run_aids, _RUN_KEYS)
    return {
        rec["run_id"]: rec
        for rec in hydrated.values()
        if rec.get("run_id") is not None
    }


def _select(store: Store, kind: str, keys: tuple[str, ...], extra_where: str = "") -> list[dict[str, Any]]:
    # Field names are quoted: one of them, "commit", is also an SQL keyword.
    columns = ", ".join(
        f"json_extract(a.fields_json, '$.{key}') AS \"{key}\"" for key in keys
    )
    rows = store.conn.execute(
        f"SELECT a.asset_id, {columns} FROM assets a WHERE a.kind = ? {extra_where}", (kind,)
    ).fetchall()
    out = []
    for row in rows:
        record: dict[str, Any] = {"asset_id": row["asset_id"]}
        for key in keys:
            value = row[key]
            if isinstance(value, str) and value[:1] in "[{":
                try:
                    value = json.loads(value)
                except ValueError:
                    pass
            record[key] = value
        out.append(record)
    return out


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def _span(center: float | None, band: list | None, sweep: list | None) -> tuple[float, float] | None:
    """(center, width) in GHz from whatever the record states, in order of precision."""
    for span in (band, sweep):
        if isinstance(span, list) and len(span) == 2 and all(_number(item) is not None for item in span):
            low, high = sorted(float(item) for item in span)
            if high > low:
                return (low + high) / 2, high - low
    if center is not None:
        return center, 0.0
    return None


def prior_pack(
    store: Store,
    template_family: str,
    *,
    band_ghz: list[float] | None = None,
    f0_ghz: float | None = None,
    substrate: str | None = None,
    top_k: int = 5,
    allow_fake: bool = False,
    fidelity: str | None = None,
    include_unverified: bool = False,
) -> dict[str, Any]:
    """Historical design points for one template family, ranked and with provenance.

    This is retrieval and bookkeeping, nothing more. Every number in ``points``
    is a number some run recorded: the parameters that were evaluated and the
    cost that run computed under its own objective. Nothing is rescaled from
    one band or substrate to another; that would be physics, and it belongs to
    the tool that will consume the pack. What the pack does is put next to each
    point where it came from, which solver produced it, and over which band, so
    the consumer can decide what to trust.

    Three things it refuses to hide:

    - Points from the stand-in (``fake``) channel are left out unless asked for
      explicitly. They validate a pipeline, not a design. The model behind that
      channel changes between versions of the tool, so every point carries the
      commit of the tool that produced it.
    - A recorded cost is only comparable within one objective. Points are not
      filtered by the caller's target here; the pack says so, and lists each
      point's objective band.
    - Records with no recorded cost cannot be ranked and are not in ``points``;
      verified designs among them are listed separately.
    """
    request_span = _span(f0_ghz, band_ghz, None)
    excluded = {"nda": 0, "other_fidelity": 0, "fake_channel": 0, "no_params": 0, "no_cost": 0, "duplicates": 0}
    candidates: list[dict[str, Any]] = []

    from .causal_graph import nda_asset_ids
    from .contract_bridge import is_contract_verified

    nda_blocked = nda_asset_ids(store)
    seen_nda_ids: set[str] = set()

    def _is_nda(aid: Any) -> bool:
        key = str(aid or "")
        if key and key in nda_blocked:
            if key not in seen_nda_ids:
                seen_nda_ids.add(key)
                excluded["nda"] += 1
            return True
        return False

    def consider(record: dict[str, Any], run: dict[str, Any] | None) -> None:
        if _is_nda(record.get("asset_id")):
            return
        if not include_unverified and is_contract_verified(record) is False:
            excluded["contract_unverified"] = excluded.get("contract_unverified", 0) + 1
            return
        params = record.get("params")
        channel, tier = record.get("channel"), record.get("fidelity_tier")
        if run is not None:
            channel = channel or run.get("channel")
            tier = tier or run.get("fidelity_tier")
        if fidelity is not None and tier != fidelity:
            excluded["other_fidelity"] += 1
            return
        if tier == "fake" and not allow_fake:
            excluded["fake_channel"] += 1
            return
        numeric = {
            str(name): value for name, value in (params or {}).items()
            if _number(value) is not None
        } if isinstance(params, dict) else {}
        if not numeric:
            excluded["no_params"] += 1
            return
        cost = _number(record.get("cost"))
        if cost is None:
            excluded["no_cost"] += 1
            if record.get("verdict") not in (None, "not_recorded"):
                # No cost to rank by, but somebody wrote down that it passed or failed.
                candidates.append({"reference": True, "params": numeric, "record": record, "run": run})
            return
        candidates.append({"reference": False, "params": numeric, "cost": cost,
                           "record": record, "run": run, "channel": channel, "tier": tier})

    if _has_design_facets(store):
        facet_rows = store.query_facets(
            kinds=("eval_point", "design_run", "verified_design"),
            template=template_family,
            template_match="family",
            exclude_nda=False,  # Counted and dropped immediately below via fail-closed _is_nda(aid).
            limit=1_000_000,
        )
        # Skip hydrating clearly fake rows when allow_fake=False (counts stay exact for exact-template matches).
        ep_ids: list[str] = []
        run_aids: list[str] = []
        vd_ids: list[str] = []
        for r in facet_rows:
            aid = str(r["asset_id"])
            if _is_nda(aid):
                continue
            tier_low = str(r.get("fidelity_tier") or "").lower()
            tpl_exact = str(r.get("template") or "") == template_family
            if not allow_fake and fidelity is None and tier_low == "fake":
                if tpl_exact:
                    excluded["fake_channel"] += 1
                continue
            k = r.get("kind")
            if k == "eval_point":
                ep_ids.append(aid)
            elif k == "design_run":
                run_aids.append(aid)
            elif k == "verified_design":
                vd_ids.append(aid)

        ep_records = _hydrate_assets(store, ep_ids, _POINT_KEYS)
        needed_run_ids = sorted({
            str(rec["run_id"])
            for rec in ep_records.values()
            if rec.get("template_family") == template_family and rec.get("run_id") is not None
        })
        runs = _hydrate_runs_by_id(store, needed_run_ids)
        for aid in ep_ids:
            point = ep_records.get(aid)
            if point is not None and point.get("template_family") == template_family:
                consider(point, runs.get(point.get("run_id")))

        run_records = _hydrate_assets(store, run_aids, (*_RUN_KEYS, "params", "cost", "verdict"))
        for aid in run_aids:
            run = run_records.get(aid)
            if run is not None and run.get("template_family") == template_family:
                consider(run, run)

        vd_records = _hydrate_assets(store, vd_ids, (*_POINT_KEYS, "template_family"))
        for aid in vd_ids:
            design = vd_records.get(aid)
            if design is not None and design.get("template_family") == template_family:
                consider(design, None)
    else:
        runs = {run["run_id"]: run for run in _select(store, "design_run", _RUN_KEYS)}
        for point in _select(store, "eval_point", _POINT_KEYS):
            if point.get("template_family") == template_family:
                consider(point, runs.get(point.get("run_id")))
        for run in _select(store, "design_run", (*_RUN_KEYS, "params", "cost", "verdict")):
            if run.get("template_family") == template_family:
                consider(run, run)
        for design in _select(store, "verified_design", (*_POINT_KEYS, "template_family")):
            if design.get("template_family") == template_family:
                consider(design, None)

    # Rank, then keep one entry per distinct parameter vector. A design a person promoted comes
    # before everything else: that is a judgement the library was given, not one it made.
    promotions = store.promotions()
    for item in candidates:
        item["promoted"] = item["record"]["asset_id"] in promotions
    ranked = sorted(
        (item for item in candidates if not item["reference"]),
        key=lambda item: (not item["promoted"], _rank_key(item, request_span, substrate)),
    )
    points: list[dict[str, Any]] = []
    seen_vectors: set[tuple[float, ...]] = set()
    for item in ranked:
        vector = tuple(round(item["params"][name], 12) for name in sorted(item["params"]))
        if vector in seen_vectors:
            excluded["duplicates"] += 1
            continue
        seen_vectors.add(vector)
        if len(points) < top_k:
            points.append(_pack_point(item))

    # The bounds the matched runs recorded, widened to contain all of them.
    bounds: dict[str, dict[str, float]] = {}
    for item in ranked:
        recorded = (item["run"] or {}).get("bounds")
        if not isinstance(recorded, dict):
            continue
        for name, span in recorded.items():
            low = _number(span.get("low")) if isinstance(span, dict) else None
            high = _number(span.get("high")) if isinstance(span, dict) else None
            if low is None or high is None:
                continue
            known = bounds.get(str(name))
            bounds[str(name)] = (
                {"low": min(known["low"], low), "high": max(known["high"], high)}
                if known else {"low": low, "high": high}
            )

    names = sorted({name for item in ranked for name in item["params"]})
    summary = {}
    for name in names:
        values = [item["params"][name] for item in ranked if name in item["params"]]
        summary[name] = {
            "n": len(values), "min": min(values), "max": max(values),
            "mean": statistics.fmean(values),
            "std": statistics.pstdev(values) if len(values) > 1 else 0.0,
        }
    notes = [
        "Values are copied from the records; nothing was rescaled between bands or substrates.",
        "Each cost was computed by its own run under its own objective and is comparable only "
        "within one objective. Filter by your target before injecting any of these points.",
    ]
    substrates = sorted({
        str((item["run"] or {}).get("substrate") or item["record"].get("substrate"))
        for item in ranked if (item["run"] or item["record"]).get("substrate")
    })
    if substrate and substrates and substrate.lower() not in {s.lower() for s in substrates}:
        notes.append(
            f"No record names the substrate {substrate!r}; recorded substrates are {substrates}. "
            "Points are ordered with that mismatch last."
        )
    if not substrates:
        notes.append("No matching record states a substrate.")
    unknown_band = sum(1 for item in ranked if _point_span(item) is None)
    if request_span and unknown_band:
        notes.append(f"{unknown_band} candidate(s) state no frequency band; they are ordered last.")
    if excluded["fake_channel"]:
        notes.append(
            f"{excluded['fake_channel']} point(s) from the stand-in channel were left out. "
            "They validate a pipeline, not a design; ask for allow_fake only for a smoke test."
        )
    # Which revision of the producing tool each point comes from. On the stand-in channel the
    # model itself changes between revisions, so a cost recorded there is tied to its commit.
    commits: dict[str, int] = {}
    stand_in_commits: set[str] = set()
    for item in ranked:
        commit = (item["run"] or item["record"]).get("commit")
        if commit:
            commits[str(commit)] = commits.get(str(commit), 0) + 1
            if item["tier"] == "fake":
                stand_in_commits.add(str(commit))
    if stand_in_commits:
        notes.append(
            "Points from the stand-in channel come from tool commit(s) "
            f"{', '.join(sorted(stand_in_commits))}. The model behind that channel changes between "
            "versions of the tool, so a cost recorded there means nothing under another commit: "
            "compare tool_commit with the tool that will evaluate these points."
        )
    return {
        "request": {"template_family": template_family, "band_ghz": band_ghz, "f0_ghz": f0_ghz,
                    "substrate": substrate, "fidelity": fidelity, "allow_fake": allow_fake, "top_k": top_k},
        "points": points,
        "n_candidates": len(ranked),
        "tool_commits": dict(sorted(commits.items())),
        "param_names": names,
        "distribution": {
            name: {**stats, "method": "summary statistics of recorded values"}
            for name, stats in summary.items()
        },
        "recorded_bounds": bounds or None,
        "recorded_substrates": substrates,
        "fidelity_tiers": dict(sorted(
            (str(tier or "unknown"), sum(1 for item in ranked if (item["tier"] or "unknown") == tier))
            for tier in {(item["tier"] or "unknown") for item in ranked}
        )),
        "reference_designs": [
            {"verdict": item["record"].get("verdict"), "params": item["params"],
             "design_id": item["record"].get("design_id"),
             "fidelity_tier": item["record"].get("fidelity_tier"),
             "asset_id": item["record"]["asset_id"]}
            for item in candidates if item["reference"]
        ][:top_k],
        "excluded": excluded,
        "notes": notes,
    }


def _point_span(item: dict[str, Any]) -> tuple[float, float] | None:
    run = item["run"] or {}
    params = item["params"]
    return _span(params.get("f0_ghz"), run.get("band_ghz"), run.get("freq_range_ghz")) or _span(
        params.get("f0_ghz"), item["record"].get("band_ghz"), item["record"].get("freq_range_ghz")
    )


def _rank_key(
    item: dict[str, Any], request_span: tuple[float, float] | None, substrate: str | None
) -> tuple[float, float, float, float, str]:
    """Order: band closeness, substrate agreement, solver fidelity, recorded cost."""
    span = _point_span(item)
    if request_span is None:
        band_score = 0.0 if span else 1.0
    elif span is None:
        band_score = 1e6
    else:
        center, width = span
        scale = max(request_span[1], width, 1e-9)
        band_score = abs(center - request_span[0]) / scale
    recorded = (item["run"] or item["record"]).get("substrate")
    recorded = str(recorded).lower() if recorded else None
    wanted = substrate.lower() if substrate else None
    if wanted is None or recorded == wanted:
        substrate_score = 0.0
    elif recorded is None:
        substrate_score = 1.0
    else:
        substrate_score = 2.0
    tier = item["tier"] if item["tier"] in _TIER_ORDER else "unknown"
    return (band_score, substrate_score, _TIER_ORDER[tier], item["cost"], item["record"]["asset_id"])


def _pack_point(item: dict[str, Any]) -> dict[str, Any]:
    record, run = item["record"], item["run"] or {}
    span = _point_span(item)
    return {
        "params": item["params"],
        "cost": item["cost"],
        "channel": item["channel"],
        "fidelity_tier": item["tier"],
        "band_ghz": run.get("band_ghz") or record.get("band_ghz"),
        "band_center_ghz": round(span[0], 6) if span else None,
        "substrate": run.get("substrate") or record.get("substrate"),
        "objectives": run.get("objectives") or record.get("objectives"),
        "campaign": record.get("campaign") or run.get("campaign"),
        "study": record.get("study") or run.get("study"),
        "run_id": record.get("run_id"),
        "trial_number": record.get("trial_number", record.get("sample_number")),
        "source_file": record.get("source_file"),
        "tool_commit": run.get("commit") or record.get("commit"),
        "promoted": bool(item.get("promoted")),
        "integrity": run.get("integrity"),
        "asset_id": record["asset_id"],
    }


def verify_answer_citations(
    store: Store,
    claims: list[dict[str, Any]],
    *,
    include_nda: bool = False,
) -> dict[str, Any]:
    """Verify answer citations and quotes against stored assets and structured fields."""
    from .citations import verify_citations

    if not include_nda and claims:
        from .causal_graph import nda_asset_ids, nda_note_ids

        nda_blocked = nda_asset_ids(store)
        blocked_notes = nda_note_ids(store, nda_blocked)
        sanitized: list[dict[str, Any]] = []
        for c in claims:
            if not isinstance(c, dict):
                sanitized.append(c)
                continue
            aid = str(c.get("asset_id") or "")
            is_nda = (
                aid[len("note:"):] in blocked_notes
                if aid.startswith("note:")
                else aid in nda_blocked
            )
            if is_nda:
                sanitized.append({**c, "asset_id": "__nda_blocked__"})
            else:
                sanitized.append(c)
        claims = sanitized
    return verify_citations(store, claims)


def prior_bounds(
    store: Store,
    template_family: str,
    *,
    band_ghz: list[float] | None = None,
    f0_ghz: float | None = None,
    substrate: str | None = None,
    top_k: int = 15,
    fidelity: str | None = None,
    allow_fake: bool = False,
    method: str = "iqr",
    margin_ratio: float = 0.15,
    exclude_target_le: float | None = None,
) -> dict[str, Any]:
    """Compute bounded prior ranges alongside ranked historical points for a template."""
    from .priors import derive_prior_bounds, enrich_pack_metrics

    pack = prior_pack(
        store,
        template_family,
        band_ghz=band_ghz,
        f0_ghz=f0_ghz,
        substrate=substrate,
        top_k=max(top_k, 25),
        fidelity=fidelity,
        allow_fake=allow_fake,
    )
    if not pack["points"]:
        return {**pack, "recommended_bounds": {}, "bounds_meta": {"method": "fallback", "fallback": True}}
    enriched = enrich_pack_metrics(store, pack)
    derived = derive_prior_bounds(
        enriched,
        method=method,
        margin_ratio=margin_ratio,
        top_k=max(top_k, 15),
        exclude_target_le=exclude_target_le,
    )
    pack["points"] = pack["points"][:top_k]
    return {
        **pack,
        "recommended_bounds": derived["bounds"],
        "bounds_meta": {
            "method": derived["method"],
            "fallback": derived["fallback"],
            "stats": derived["stats"],
            "sources": derived["sources"],
            "provenance": derived["provenance"],
        },
    }


def diagnose_design_issue(
    store: Store,
    *,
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
    encoder: Any = None,
    reranker: Any = None,
    expand: bool = True,
    extra_synonyms: tuple[tuple[str, ...], ...] = (),
) -> dict[str, Any]:
    """Assemble troubleshooting rules, sensitivity rankings, and prior bounds with citations."""
    from .diagnose import diagnose_design

    return diagnose_design(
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
        encoder=encoder,
        reranker=reranker,
        expand=expand,
        extra_synonyms=extra_synonyms,
    )


def export_prior_spec(
    store: Store,
    template_family: str,
    *,
    target_bounds: dict[str, Any] | None = None,
    band_ghz: list[float] | None = None,
    f0_ghz: float | None = None,
    substrate: str | None = None,
    fidelity: str | None = None,
    allow_fake: bool = False,
    include_outcomes: bool = True,
    method: str = "iqr",
    margin_ratio: float = 0.15,
    top_k: int = 15,
    n_diverse_seeds: int = 3,
    metric_key: str = "s11_db_max_in_band",
    exclude_target_le: float | None = None,
) -> dict[str, Any]:
    """Export an optimizer-ready prior spec with PiBO distributions, drift guard, and diverse seeds."""
    from .prior_export import build_prior_spec

    return build_prior_spec(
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
        margin_ratio=margin_ratio,
        top_k=top_k,
        n_diverse_seeds=n_diverse_seeds,
        metric_key=metric_key,
        exclude_target_le=exclude_target_le,
    )


def compare_design_assets(
    store: Store,
    asset_ids: list[str],
    *,
    include_nda: bool = False,
) -> dict[str, Any]:
    """Compare parameters, recorded metrics, and empirical trends across multiple assets."""
    from .compare import compare_assets

    return compare_assets(store, asset_ids, include_nda=include_nda)


def find_designs_by_spec(
    store: Store,
    *,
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
    """Find recorded designs, trials, and S-parameters matching explicit target specs."""
    from .finder import find_by_spec

    return find_by_spec(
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


def get_asset_or_note(
    store: Store,
    asset_id: str,
    *,
    include_nda: bool = False,
) -> dict[str, Any] | None:
    """Unified getter for both regular assets and ``note:<id>`` design notes."""
    from pathlib import Path

    if not include_nda:
        from .causal_graph import nda_asset_ids, nda_note_ids

        nda_blocked = nda_asset_ids(store)
        if asset_id.startswith("note:"):
            nid = asset_id[len("note:"):]
            if nid in nda_note_ids(store, nda_blocked):
                return None
        elif asset_id in nda_blocked:
            return None

    if asset_id.startswith("note:"):
        note = store.get_note(asset_id[len("note:"):])
        if note is None:
            return None
        return {"asset_id": asset_id, "kind": "design_note", **note}
    asset = store.get_asset(asset_id)
    if asset is None:
        return None
    for item in asset.get("files", []):
        record = store.get_root(item["root"])
        if record is not None:
            item["absolute_path"] = str(Path(record["path"]) / item["rel_path"])
    return asset


def worked_case(
    store: Store,
    template: str,
    *,
    band: str | None = None,
    substrate: str | None = None,
    real_solver_only: bool = False,
    allow_fake: bool = False,
    include_unverified: bool = False,
    max_examples: int = 5,
    max_anti_patterns: int = 4,
    max_chars: int = 12_000,
) -> dict[str, Any]:
    """Build a token-budgeted, cited Worked-Case Card for ``template``."""
    from .worked_case import build_worked_case

    return build_worked_case(
        store,
        template,
        band=band,
        substrate=substrate,
        real_solver_only=real_solver_only,
        allow_fake=allow_fake,
        include_unverified=include_unverified,
        max_examples=max_examples,
        max_anti_patterns=max_anti_patterns,
        max_chars=max_chars,
    )


def acceleration_plan(
    store: Store,
    template: str,
    *,
    band: str | None = None,
    substrate: str | None = None,
    real_solver_only: bool = False,
    allow_fake: bool = False,
    include_unverified: bool = False,
    max_points: int = 5000,
    max_basins: int = 5,
) -> dict[str, Any]:
    """Build an empirical optimization acceleration plan for ``template``."""
    from .acceleration import build_acceleration_plan

    return build_acceleration_plan(
        store,
        template,
        band=band,
        substrate=substrate,
        real_solver_only=real_solver_only,
        allow_fake=allow_fake,
        include_unverified=include_unverified,
        max_points=max_points,
        max_basins=max_basins,
    )


def nearest_eval(
    store: Store,
    template: str,
    params: dict[str, float],
    *,
    band: str | None = None,
    substrate: str | None = None,
    k: int = 5,
    max_points: int = 5000,
    real_solver_only: bool = False,
    allow_fake: bool = False,
    include_unverified: bool = False,
) -> dict[str, Any]:
    """Normalized Euclidean k-NN lookup over historical evaluations."""
    from .acceleration import nearest_eval_lookup

    return nearest_eval_lookup(
        store,
        template,
        params,
        band=band,
        substrate=substrate,
        k=k,
        max_points=max_points,
        real_solver_only=real_solver_only,
        allow_fake=allow_fake,
        include_unverified=include_unverified,
    )


def waveform_search(
    store: Store,
    *,
    f_min_ghz: float | None = None,
    f_max_ghz: float | None = None,
    s11_max_db: float | None = None,
    s21_min_db: float | None = None,
    s21_max_db: float | None = None,
    query_freqs_hz: list[float] | None = None,
    s11_db: list[float] | None = None,
    s21_db: list[float] | None = None,
    s11_phase_rad: list[float] | None = None,
    phase_aware: bool = False,
    phase_weight: float = 0.25,
    query_sha256: str | None = None,
    query_path: str | Path | None = None,
    channels: list[str] | tuple[str, ...] | None = None,
    exact_rerank: bool = True,
    normalized: bool = False,
    scale_invariant: bool = False,
    reactance_sign: str | None = None,
    gamma_target: complex | list[float] | tuple[float, float] | dict[str, float] | None = None,
    gamma_radius: float | None = None,
    f0_ghz: float | None = None,
    bw_ghz: float | None = None,
    kind: str = "similar",
    n_ports: int | None = None,
    min_coverage: float = 0.8,
    allow_out_of_band: bool = False,
    exclude_nda: bool = True,
    limit: int = 20,
) -> dict[str, Any]:
    """Search indexed S-parameter waveform signatures by mask, curve, or normalized shape."""
    from .waveforms import search_by_curve, search_by_mask, search_by_normalized_shape

    if query_freqs_hz:
        if normalized or scale_invariant:
            hits = search_by_normalized_shape(
                store,
                query_freqs_hz,
                s11_db=s11_db,
                s21_db=s21_db,
                f0_ghz=f0_ghz,
                bw_ghz=bw_ghz,
                kind=kind,
                n_ports=n_ports,
                exclude_nda=exclude_nda,
                limit=limit,
            )
            return {
                "mode": "normalized_shape",
                "kind": kind,
                "normalized": True,
                "scale_invariant": bool(scale_invariant),
                "total": len(hits),
                "hits": hits,
                "derived": True,
                "not_a_solver_result": True,
            }
        hits = search_by_curve(
            store,
            query_freqs_hz,
            s11_db=s11_db,
            s21_db=s21_db,
            s11_phase_rad=s11_phase_rad,
            phase_aware=phase_aware,
            phase_weight=phase_weight,
            kind=kind,
            n_ports=n_ports,
            exclude_nda=exclude_nda,
            query_sha256=query_sha256,
            query_path=query_path,
            channels=channels,
            exact_rerank=exact_rerank,
            limit=limit,
        )
        return {"mode": "curve", "kind": kind, "total": len(hits), "hits": hits}
    if f_min_ghz is None or f_max_ghz is None:
        if gamma_target is None and not (reactance_sign and str(reactance_sign).strip()):
            raise ValueError(
                "waveform_search requires f_min_ghz and f_max_ghz (or query_freqs_hz, gamma_target, or reactance_sign); "
                "CLI: pass --f-min/--f-max, --curve-file, feature flags, --gamma-re/--gamma-im, or --reactance-sign"
            )
    hits = search_by_mask(
        store,
        f_min_ghz=f_min_ghz,
        f_max_ghz=f_max_ghz,
        s11_max_db=s11_max_db,
        s21_min_db=s21_min_db,
        s21_max_db=s21_max_db,
        n_ports=n_ports,
        min_coverage=min_coverage,
        allow_out_of_band=allow_out_of_band,
        scale_invariant=scale_invariant,
        reactance_sign=reactance_sign,
        gamma_target=gamma_target,
        gamma_radius=gamma_radius,
        exclude_nda=exclude_nda,
        limit=limit,
    )
    return {
        "mode": "mask",
        "scale_invariant": bool(scale_invariant),
        "total": len(hits),
        "hits": hits,
    }


def wave_fingerprint(
    store: Store | None,
    target: str,
    *,
    port_pair: tuple[int, int] = (2, 1),
    mode: str = "auto",
    max_poles: int = 6,
    max_zeros: int = 6,
    include_nda: bool = False,
) -> dict[str, Any]:
    """Extract or retrieve a dominant pole/Q/zero rational fingerprint."""
    from .rational_fingerprint import (
        extract_rational_fingerprint,
        extract_rational_from_touchstone,
    )

    candidate = Path(target)
    if candidate.is_file():
        if store is not None and not include_nda:
            from .causal_graph import nda_root_names

            resolved = candidate.resolve()
            for rname in nda_root_names(store):
                rec = store.get_root(rname)
                if rec is not None and rec["path"]:
                    rpath = Path(rec["path"]).resolve()
                    try:
                        resolved.relative_to(rpath)
                        raise KeyError(f"no Touchstone file or indexed waveform for {target!r}")
                    except ValueError:
                        pass
        return extract_rational_from_touchstone(
            candidate,
            port_pair=port_pair,
            mode=mode,
            max_poles=max_poles,
            max_zeros=max_zeros,
        )
    if store is None:
        raise FileNotFoundError(f"Touchstone file not found: {target}")
    if not include_nda:
        from .causal_graph import nda_asset_ids

        if str(target) in nda_asset_ids(store):
            raise KeyError(f"no Touchstone file or indexed waveform for {target!r}")

    # Check stored waveform_features.features_json first when port_pair and mode match.
    row = store.conn.execute(
        "SELECT features_json FROM waveform_features WHERE asset_id = ?",
        (str(target),),
    ).fetchone()
    if row is not None and row["features_json"]:
        try:
            feats = json.loads(row["features_json"])
            stored_fp = feats.get("rational_fingerprint") if isinstance(feats, dict) else None
            if (
                isinstance(stored_fp, dict)
                and port_pair == (2, 1)
                and mode in ("auto", stored_fp.get("detected_mode"))
            ):
                out_fp = dict(stored_fp)
                if isinstance(out_fp.get("poles"), list):
                    out_fp["poles"] = out_fp["poles"][: max(0, max_poles)]
                if isinstance(out_fp.get("zeros"), list):
                    out_fp["zeros"] = out_fp["zeros"][: max(0, max_zeros)]
                if isinstance(out_fp.get("fingerprint_summary"), dict):
                    summary = dict(out_fp["fingerprint_summary"])
                    if isinstance(out_fp.get("poles"), list):
                        poles_list = out_fp["poles"]
                        summary["n_poles"] = len(poles_list)
                        summary["dominant_f0_hz"] = poles_list[0]["f0_hz"] if poles_list else None
                        summary["dominant_q"] = poles_list[0]["q_loaded"] if poles_list else None
                        summary["bandwidth_hz"] = poles_list[0]["bw_hz"] if poles_list else None
                    if isinstance(out_fp.get("zeros"), list):
                        zeros_list = out_fp["zeros"]
                        summary["n_zeros"] = len(zeros_list)
                        summary["lowest_zero_hz"] = min(
                            (z["f_zero_hz"] for z in zeros_list), default=None
                        )
                        summary["highest_zero_hz"] = max(
                            (z["f_zero_hz"] for z in zeros_list), default=None
                        )
                    out_fp["fingerprint_summary"] = summary
                return {"asset_id": str(target), "source": "stored_features", **out_fp}
        except (TypeError, ValueError):
            pass

    # If cached features cannot satisfy explicit port_pair/mode, try recomputing from source file.
    if port_pair != (2, 1) or mode != "auto":
        file_row = store.conn.execute(
            "SELECT r.path AS root_path, f.rel_path, f.ext, a.locator, a.fields_json "
            "FROM assets a "
            "JOIN file_assets fa ON fa.asset_id = a.asset_id "
            "JOIN files f ON f.file_id = fa.file_id "
            "JOIN roots r ON r.id = f.root_id "
            "WHERE a.asset_id = ? AND f.status != 'missing' AND f.container IS NULL "
            "LIMIT 1",
            (str(target),),
        ).fetchone()
        if file_row is not None:
            from .waveforms import _resolve_sparam_target, is_touchstone_ext

            resolved_path, resolved_ext = _resolve_sparam_target(file_row)
            if resolved_path is not None and is_touchstone_ext(resolved_ext):
                fp = extract_rational_from_touchstone(
                    resolved_path,
                    port_pair=port_pair,
                    mode=mode,
                    max_poles=max_poles,
                    max_zeros=max_zeros,
                )
                return {"asset_id": str(target), "source": "source_file", **fp}

    # Fall back to waveform_signatures magnitude curve if indexed without raw file.
    sig_row = store.conn.execute(
        "SELECT n_ports, f_min_ghz, f_max_ghz, n_bins, s11_db, s21_db "
        "FROM waveform_signatures WHERE asset_id = ?",
        (str(target),),
    ).fetchone()
    if sig_row is None:
        raise KeyError(f"no Touchstone file or indexed waveform for {target!r}")
    from .waveforms import _linspace, decode_f32

    f_lo = float(sig_row["f_min_ghz"]) * 1e9
    f_hi = float(sig_row["f_max_ghz"]) * 1e9
    if port_pair == (1, 1) and mode == "auto":
        use_s21 = False
    else:
        use_s21 = mode == "s21" or (mode == "auto" and sig_row["s21_db"] is not None)
    blob = sig_row["s21_db"] if (use_s21 and sig_row["s21_db"] is not None) else sig_row["s11_db"]
    eff_mode = "s21" if (use_s21 and sig_row["s21_db"] is not None) else "s11"
    vals_db = decode_f32(blob)
    if not vals_db or len(vals_db) < 5:
        raise ValueError(f"insufficient waveform points for {target!r}")
    freqs_hz = _linspace(f_lo, f_hi, len(vals_db))
    s_mag = [complex(10.0 ** (v / 20.0), 0.0) if math.isfinite(v) else complex(0.0, 0.0) for v in vals_db]
    fp = extract_rational_fingerprint(
        freqs_hz,
        s_mag,
        mode=eff_mode,
        max_poles=max_poles,
        max_zeros=max_zeros,
    )
    fp["asset_id"] = str(target)
    fp["source"] = "waveform_signature_magnitude"
    return fp


def read_single_file(
    store: Store,
    config: Any,
    root_name: str,
    rel_path: str,
    *,
    force: bool = False,
    allow_aedt: bool = False,
    guard: bool = True,
) -> dict[str, Any]:
    """On-demand single-file ingestion wrapper."""
    from .on_demand import read_file

    return read_file(
        store,
        config,
        root_name,
        rel_path,
        force=force,
        allow_aedt=allow_aedt,
        guard=guard,
    )


def waveform_features(
    store: Store,
    asset_id: str,
    *,
    include_nda: bool = False,
) -> dict[str, Any] | None:
    """Return derived RF waveform features for ``asset_id``, or ``None`` if absent."""
    if not include_nda:
        from .causal_graph import nda_asset_ids

        if str(asset_id) in nda_asset_ids(store):
            return None
    from .waveform_features import get_waveform_features

    return get_waveform_features(store, asset_id)


def search_waveforms_by_features(store: Store, **kwargs: Any) -> dict[str, Any]:
    """Search indexed S-parameter assets by derived RF waveform features."""
    from .waveform_features import search_by_features

    hits = search_by_features(store, **kwargs)
    return {"mode": "features", "total": len(hits), "hits": hits}


def compare_curves(
    path_a: str | Path,
    path_b: str | Path,
    *,
    band_ghz: list[float] | None = None,
    port_map: tuple[int, int, int, int] | None = None,
    store: Store | None = None,
) -> dict[str, Any]:
    """Compare two Touchstone or S-parameter CSV curves on their overlapping frequency grid."""
    from .finder import compare_s_param_curves

    return compare_s_param_curves(
        Path(path_a), Path(path_b), band_ghz=band_ghz, port_map=port_map, store=store
    )


def empirical_jacobian(store: Store, template: str, **kwargs: Any) -> dict[str, Any]:
    """Compute within-run empirical Jacobian & gradient estimates for ``template``."""
    from .jacobian import build_empirical_jacobian

    return build_empirical_jacobian(store, template, **kwargs)


def candidate_ood_score(plan: Mapping[str, Any], params: Mapping[str, float]) -> dict[str, Any]:
    """Score a candidate parameter vector for out-of-distribution drift against ``plan``."""
    from .acceleration import score_candidate_ood

    return score_candidate_ood(plan, params)


def consolidate_template(store: Store, template: str, **kwargs: Any) -> dict[str, Any]:
    """Deterministic offline consolidation report for one ``template`` family."""
    from .consolidate import consolidate_template as _consolidate_template

    return _consolidate_template(store, template, **kwargs)


def consolidate_library(store: Store, **kwargs: Any) -> dict[str, Any]:
    """Deterministic offline consolidation report across top templates in the library."""
    from .consolidate import consolidate_library as _consolidate_library

    return _consolidate_library(store, **kwargs)


def explain_asset_path(store: Store, src_id: str, dst_id: str, **kwargs: Any) -> dict[str, Any]:
    """Find and explain the shortest relation path between ``src_id`` and ``dst_id``."""
    from .graph import explain_path

    return explain_path(store, src_id, dst_id, **kwargs)


def record_note_outcome(store: Store, note_id: str, **kwargs: Any) -> dict[str, Any]:
    """Record a validation/contradiction outcome receipt against a design note."""
    from .memory import record_note_outcome as _record_note_outcome

    return _record_note_outcome(store, note_id, **kwargs)


def supersede_note(store: Store, old_note_id: str, new_note_id: str, **kwargs: Any) -> dict[str, Any]:
    """Mark ``old_note_id`` as superseded by ``new_note_id``."""
    from .memory import supersede_note as _supersede_note

    return _supersede_note(store, old_note_id, new_note_id, **kwargs)


def dimensionless_analogs(store: Store, *, dispersive: bool = False, **kwargs: Any) -> dict[str, Any]:
    """Find prior RF designs and project dimensionless starting ranges."""
    if dispersive:
        from .dimensionless import search_buckingham_pi_analogs

        return search_buckingham_pi_analogs(store, **kwargs)
    from .dimensionless import search_dimensionless_analogs

    return search_dimensionless_analogs(store, **kwargs)


def rebuild_dimensionless(store: Store, **kwargs: Any) -> dict[str, Any]:
    """Compute and persist ``design_facets.dimensionless_json`` invariants."""
    from .dimensionless import rebuild_dimensionless_invariants

    return rebuild_dimensionless_invariants(store, **kwargs)


def fidelity_bias_profile(store: Store, template: str, **kwargs: Any) -> dict[str, Any]:
    """Build a cross-fidelity systematic bias profile for ``template``."""
    from .fidelity_bias import build_fidelity_bias_profile

    return build_fidelity_bias_profile(store, template, **kwargs)


def rebuild_hypergraph(store: Store) -> dict[str, Any]:
    """Clear and deterministically rebuild ``hyperedges`` from stored facets and edges."""
    from .hypergraph import rebuild_hypergraph as _rebuild_hypergraph

    return _rebuild_hypergraph(store)


def hypergraph_impact(store: Store, template: str, **kwargs: Any) -> dict[str, Any]:
    """Compare counterfactual cohort hyperedges for ``template``."""
    from .hypergraph import counterfactual_impact

    return counterfactual_impact(store, template, **kwargs)


def export_knowledge_pack(store: Store, out_path: str | Path, **kwargs: Any) -> dict[str, Any]:
    """Export an anonymized, leak-checked ``.dkbpack`` archive."""
    from .pack import export_pack

    return export_pack(store, out_path, **kwargs)


def inspect_knowledge_pack(pack_path: str | Path) -> dict[str, Any]:
    """Validate structure, schema, safety, and checksums of a ``.dkbpack`` archive."""
    from .pack import inspect_pack

    return inspect_pack(pack_path)


def import_knowledge_pack(store: Store, pack_path: str | Path, **kwargs: Any) -> dict[str, Any]:
    """Idempotently import redacted rules and design notes from a ``.dkbpack`` archive."""
    from .pack import import_pack

    return import_pack(store, pack_path, **kwargs)


def backfill_context(store: Store, **kwargs: Any) -> dict[str, Any]:
    """Backfill same-file overview context preambles for short section/table assets."""
    from .context_backfill import backfill_short_asset_context

    return backfill_short_asset_context(store, **kwargs)


_ANTENNA_SUMMARY_KEYS = (
    "format",
    "frequency_hz",
    "n_points",
    "peak_gain_dbi",
    "peak_relative_db",
    "hpbw_e_deg",
    "hpbw_h_deg",
    "front_to_back_db",
    "sll_db",
    "xpd_db",
    "derived",
    "not_a_solver_result",
)


def antenna_patterns(
    store: Store,
    asset_id: str | None = None,
    *,
    limit: int = 50,
    include_nda: bool = False,
) -> dict[str, Any]:
    """List indexed ``antenna_pattern`` summaries or fetch one pattern with full fields."""
    from .causal_graph import nda_asset_ids

    nda_blocked = set() if include_nda else nda_asset_ids(store)
    if asset_id:
        asset = None if str(asset_id) in nda_blocked else store.get_asset(asset_id)
        if asset is None or asset.get("kind") != "antenna_pattern":
            return {
                "found": False,
                "total": 0,
                "asset_id": asset_id,
                "error": f"no antenna_pattern asset: {asset_id}",
                "patterns": [],
            }
        fields = asset.get("fields") if isinstance(asset.get("fields"), dict) else {}
        files = asset.get("files") or []
        entry: dict[str, Any] = {
            "asset_id": str(asset["asset_id"]),
            "title": str(asset.get("title") or ""),
            "locator": str(asset.get("locator") or ""),
            "level": asset.get("level"),
            "method": asset.get("method"),
            "tags": list(asset.get("tags") or []),
            "files": files,
            "fields": fields,
        }
        return {
            "found": True,
            "total": 1,
            "asset_id": entry["asset_id"],
            "title": entry["title"],
            "locator": entry["locator"],
            "files": files,
            "fields": fields,
            "patterns": [entry],
        }

    capped = max(1, int(limit))
    all_rows = [
        row
        for row in store.conn.execute(
            "SELECT asset_id, title, locator, fields_json "
            "FROM assets WHERE kind = 'antenna_pattern' "
            "ORDER BY created_at DESC, asset_id"
        ).fetchall()
        if str(row["asset_id"]) not in nda_blocked
    ]
    total = len(all_rows)
    rows = all_rows[:capped]
    ids = [str(row["asset_id"]) for row in rows]
    files_map = store.asset_files(ids) if ids else {}
    patterns: list[dict[str, Any]] = []
    for row in rows:
        aid = str(row["asset_id"])
        try:
            fields = json.loads(row["fields_json"] or "{}")
        except (TypeError, ValueError):
            fields = {}
        if not isinstance(fields, dict):
            fields = {}
        summary: dict[str, Any] = {
            "asset_id": aid,
            "title": str(row["title"] or ""),
            "locator": str(row["locator"] or ""),
            "files": files_map.get(aid, []),
        }
        for key in _ANTENNA_SUMMARY_KEYS:
            if key in fields:
                summary[key] = fields[key]
        patterns.append(summary)
    return {
        "total": total,
        "limit": capped,
        "patterns": patterns,
    }


# ------------------------------------------------------------------ Wave 20-22 facades


def list_features_status(
    config: Any = None,
    *,
    env: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Return all registered feature flags with effective enabled/availability status."""
    from .features import list_features

    return list_features(config, env=env)


def explain_search_query(
    store: Store,
    query: SearchQuery | str,
    **kwargs: Any,
) -> dict[str, Any]:
    """Run hybrid search with Retrieval X-Ray stage timings and score breakdown."""
    from .search import explain_search

    q = SearchQuery(text=query) if isinstance(query, str) else query
    return explain_search(store, q, **kwargs)


def browse_document_tree(store: Store, **kwargs: Any) -> dict[str, Any]:
    """Return a compact hierarchical document tree over ingested files."""
    from .tree_index import browse_tree

    return browse_tree(store, **kwargs)


def drill_down_tree(store: Store, **kwargs: Any) -> dict[str, Any]:
    """Drill down into a document tree node or locator with verbatim passages."""
    from .tree_index import drill_down

    return drill_down(store, **kwargs)


def detect_note_conflicts_service(store: Store, **kwargs: Any) -> dict[str, Any]:
    """Detect conflicting design notes using bitemporal scope/event metadata."""
    from .bitemporal import detect_note_conflicts

    return detect_note_conflicts(store, **kwargs)


def failure_radar_report(store: Store, **kwargs: Any) -> dict[str, Any]:
    """Cluster recurring failure patterns and cautions across recorded design runs."""
    from .failure_radar import build_failure_radar

    return build_failure_radar(store, **kwargs)


def check_candidate_risk_service(store: Store, **kwargs: Any) -> dict[str, Any]:
    """Check a candidate parameter vector or waveform against historical failure clusters."""
    from .failure_radar import check_candidate_risk

    return check_candidate_risk(store, **kwargs)


def em_manifold_search(store: Store, **kwargs: Any) -> dict[str, Any]:
    """Search cross-topology analogs in the dimensionless 9-D EM manifold."""
    from .em_manifold import search_em_manifold

    return search_em_manifold(store, **kwargs)


def knowledge_gap_report(store: Store, **kwargs: Any) -> dict[str, Any]:
    """Identify sparse coverage regions and recommended next simulations/reads."""
    from .knowledge_gap import analyze_knowledge_gaps

    return analyze_knowledge_gaps(store, **kwargs)


def design_lineage_timeline(store: Store, template: str, **kwargs: Any) -> dict[str, Any]:
    """Build the recorded design evolution timeline for ``template``."""
    from .lineage import build_design_lineage

    return build_design_lineage(store, template, **kwargs)


def what_if_preview_service(store: Store, template: str, **kwargs: Any) -> dict[str, Any]:
    """Estimate first-order empirical what-if deltas around a base parameter vector."""
    from .lineage import what_if_preview

    return what_if_preview(store, template, **kwargs)


def auto_dossier_export(store: Store, template: str, **kwargs: Any) -> dict[str, Any]:
    """Generate a reproducible design dossier with citations, LaTeX tables, and SVG summary."""
    from .dossier import build_auto_dossier

    return build_auto_dossier(store, template, **kwargs)


def bench_diagnose_service(store: Store, **kwargs: Any) -> dict[str, Any]:
    """Run multimodal bench co-diagnosis over photos, VNA plots, and Touchstone sweeps."""
    from .bench_diag import bench_diagnose

    return bench_diagnose(store, **kwargs)


def digitize_plot_and_search(
    store: Store,
    path: str | Path,
    *,
    f_min_ghz: float,
    f_max_ghz: float,
    y_min_db: float,
    y_max_db: float,
    param: str = "S11",
    trace_color: str = "auto",
    limit: int = 10,
    n_points: int = 101,
    n_ports: int | None = None,
    kind: str = "similar",
) -> dict[str, Any]:
    """Digitize an SVG or raster S-parameter plot and search matching stored waveforms."""
    from .plot_digitizer import digitize_image_plot, digitize_svg_plot, search_by_digitized_plot

    plot_path = Path(path)
    if not plot_path.is_file():
        raise FileNotFoundError(f"plot file not found: {plot_path}")
    if plot_path.suffix.lower() == ".svg":
        digitized = digitize_svg_plot(
            plot_path,
            f_min_ghz=f_min_ghz,
            f_max_ghz=f_max_ghz,
            y_min_db=y_min_db,
            y_max_db=y_max_db,
            param=param,
            n_points=n_points,
        )
    else:
        digitized = digitize_image_plot(
            plot_path,
            f_min_ghz=f_min_ghz,
            f_max_ghz=f_max_ghz,
            y_min_db=y_min_db,
            y_max_db=y_max_db,
            param=param,
            trace_color=trace_color,
            n_points=n_points,
        )
    matches = search_by_digitized_plot(
        store,
        digitized,
        limit=limit,
        n_ports=n_ports,
        kind=kind,
    )
    return {
        "digitized": digitized,
        "search": matches,
        "derived": True,
        "not_a_solver_result": True,
    }


def visual_page_search(store: Store, query_text: str, **kwargs: Any) -> dict[str, Any]:
    """Search indexed visual document pages using ColBERT MaxSim patch scoring."""
    from .visual_index import search_visual_pages

    return search_visual_pages(store, query_text, **kwargs)


def late_chunk_embed(store: Store, encoder: Any, **kwargs: Any) -> dict[str, Any]:
    """Run late chunking over library files into a dedicated vector namespace."""
    from .late_chunking import late_chunk_library

    return late_chunk_library(store, encoder, **kwargs)


def sparse_embed(store: Store, encoder: Any, **kwargs: Any) -> dict[str, int]:
    """Compute and persist sparse lexical weights for library assets."""
    from .multi_head import embed_sparse

    return embed_sparse(store, encoder, **kwargs)


def robustness_atlas_report(
    store: Store,
    *,
    template: str,
    metric: str = "s11_max_db",
    radius_pct: float = 0.08,
    top_k: int = 10,
    allow_fake: bool = False,
) -> dict[str, Any]:
    """Compute empirical neighborhood robustness rankings for ``template``."""
    from .robustness import compute_robustness_atlas

    report = compute_robustness_atlas(
        store,
        template=template,
        metric=metric,
        radius_pct=radius_pct,
        top_k=top_k,
        allow_fake=allow_fake,
    )
    return {"ok": True, **report}


def sparam_hygiene_report(
    store: Store | None,
    target: str | None = None,
    *,
    path: Path | str | None = None,
    use_numpy: bool = True,
    diff_port_map: str = "12_34",
    include_nda: bool = False,
) -> dict[str, Any]:
    """Audit S-parameter passivity, reciprocity, and sweep hygiene for an asset or file."""
    from .sparam_hygiene import inspect_sparam_asset, inspect_sparam_file

    if path is not None:
        report = inspect_sparam_file(path, use_numpy=use_numpy, diff_port_map=diff_port_map)
    elif target:
        if store is None:
            raise ValueError("store is required when inspecting by asset_id")
        if not include_nda:
            from .causal_graph import nda_asset_ids

            if str(target) in nda_asset_ids(store):
                raise KeyError(f"no such s_param asset: {target}")
        report = inspect_sparam_asset(store, target, use_numpy=use_numpy, diff_port_map=diff_port_map)
    else:
        raise ValueError("either target asset_id or path must be provided")
    return {"ok": True, **report}


def federated_search_assets(
    store: Store,
    query: SearchQuery | str,
    attached_specs: Any,
    *,
    mode: str = "auto",
    limit: int = 20,
    rrf_k: int = 60,
    encoder: Any = None,
    reranker: Any = None,
    expand: bool = True,
) -> dict[str, Any]:
    """Run read-only federated search across the primary library and attached libraries."""
    from .federation import federated_search

    sq = SearchQuery(text=query, limit=limit) if isinstance(query, str) else query
    res = federated_search(
        store,
        sq,
        attached_specs,
        mode=mode,
        limit=limit,
        rrf_k=rrf_k,
        encoder=encoder,
        reranker=reranker,
        expand=expand,
    )
    return {"ok": True, **res}


def compat_scan_report(folder: Path | str, *, max_files: int = 50_000) -> dict[str, Any]:
    """Inspect a folder read-only and report connector compatibility and extra hints."""
    from .compat import inspect_folder_compat

    report = inspect_folder_compat(Path(folder), max_files=max_files)
    ok = "error" not in report
    return {"ok": ok, **report}


def models_doctor_report(config: Any) -> dict[str, Any]:
    """Inspect ONNX Runtime providers, local model folders, and optional parsers offline."""
    from .compat import models_doctor

    report = models_doctor(config)
    return {"ok": True, **report}


# ------------------------------------------------------------------ Wave 34 facades


def _open_home_readonly(home: Path | str | None) -> tuple[Any, Store | None, Path]:
    """Load config for ``home`` and open ``dkb.sqlite3`` strictly read-only if present."""
    from .config import LibraryConfig
    from .federation import _open_readonly_store

    cfg = LibraryConfig.load(home)
    db_path = cfg.home / "dkb.sqlite3"
    if not db_path.is_file():
        return cfg, None, db_path
    return cfg, _open_readonly_store(db_path), db_path


def get_orchestrator_manifest(
    home: Path | str | None = None,
    *,
    include_tools: bool = True,
) -> dict[str, Any]:
    """Build the orchestrator capability manifest read-only (works before DB exists)."""
    from .orchestrator import build_orchestrator_manifest

    cfg, store, _db_path = _open_home_readonly(home)
    try:
        report = build_orchestrator_manifest(store, config=cfg, include_tools=include_tools)
    finally:
        if store is not None:
            store.close()
    return {"ok": True, **report}


def discover_tools(
    query: str = "",
    *,
    category: str | None = None,
    max_results: int = 10,
    compact_only: bool = False,
) -> dict[str, Any]:
    """Progressive MCP tool discovery without loading all tool schemas."""
    from .orchestrator import discover_mcp_tools

    report = discover_mcp_tools(
        query=query,
        category=category,
        max_results=max_results,
        compact_only=compact_only,
    )
    return {"ok": True, **report}


def get_design_brief(
    home: Path | str | None,
    *,
    template: str,
    band: str = "",
    substrate: str = "",
    target_features: Mapping[str, float] | None = None,
    candidate_params: Mapping[str, Any] | None = None,
    part_names: tuple[str, ...] | list[str] = (),
    top_k: int = 5,
) -> dict[str, Any]:
    """Compose a one-shot pre-simulation design brief read-only."""
    from .orchestrator import build_design_brief

    _cfg, store, db_path = _open_home_readonly(home)
    if store is None:
        raise FileNotFoundError(f"library database not found: {db_path}")
    try:
        report = build_design_brief(
            store,
            template=template,
            band=band,
            substrate=substrate,
            target_features=target_features,
            candidate_params=candidate_params,
            part_names=part_names,
            top_k=top_k,
        )
    finally:
        store.close()
    return {"ok": True, **report}


def get_solver_convergence(
    home: Path | str | None,
    *,
    limit: int = 200,
    solver: str = "auto",
) -> dict[str, Any]:
    """Analyze recorded HFSS/openEMS convergence telemetry in the library read-only."""
    from .solver_convergence import analyze_library_convergence

    _cfg, store, db_path = _open_home_readonly(home)
    if store is None:
        raise FileNotFoundError(f"library database not found: {db_path}")
    try:
        report = analyze_library_convergence(store, limit=limit, solver=solver)
    finally:
        store.close()
    return {"ok": True, **report}


def compare_library_parts(
    home: Path | str | None,
    names: tuple[str, ...] | list[str],
    *,
    metrics: tuple[str, ...] | list[str] | None = None,
    limit_per_part: int = 20,
) -> dict[str, Any]:
    """Compare recorded component/laminate datasheets side by side read-only."""
    from .datasheet_compare import compare_parts

    _cfg, store, db_path = _open_home_readonly(home)
    if store is None:
        raise FileNotFoundError(f"library database not found: {db_path}")
    try:
        report = compare_parts(
            store,
            names,
            metrics=metrics,
            limit_per_part=limit_per_part,
        )
    finally:
        store.close()
    return {"ok": True, **report}


def run_bench(
    home: Path | str | None,
    *,
    queries: tuple[str, ...] | list[str] | None = None,
    include_manifold: bool = True,
    include_knowledge_gap: bool = True,
    iterations: int = 3,
) -> dict[str, Any]:
    """Run reproducible read-only latency benchmarks on a local library."""
    from .bench import run_library_bench

    _cfg, store, db_path = _open_home_readonly(home)
    if store is None:
        raise FileNotFoundError(f"library database not found: {db_path}")
    try:
        report = run_library_bench(
            store,
            queries=queries,
            include_manifold=include_manifold,
            include_knowledge_gap=include_knowledge_gap,
            iterations=iterations,
        )
    finally:
        store.close()
    return {"ok": True, **report}
