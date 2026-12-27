"""Structured engineering diagnosis combining rules, sensitivities, and prior bounds."""

from __future__ import annotations

import json
import re
from typing import Any

from .context import _REAL, Facets, parse_query
from .priors import derive_prior_bounds, enrich_pack_metrics
from .search import SearchQuery, hybrid_search
from .store import Store
from .synonyms import SynonymGroup


def _known_templates(store: Store) -> list[str]:
    from .nda import nda_asset_ids

    blocked = nda_asset_ids(store)
    try:
        has_facet = store.conn.execute(
            "SELECT 1 FROM design_facets WHERE kind IN ('design_run', 'sensitivity_ranking') LIMIT 1"
        ).fetchone()
    except Exception:
        has_facet = None
    if has_facet is not None:
        return sorted({
            str(row[1]).strip()
            for row in store.conn.execute(
                "SELECT asset_id, template FROM design_facets "
                "WHERE kind IN ('design_run', 'sensitivity_ranking') AND template != ''"
            )
            if str(row[0]) not in blocked and row[1] and str(row[1]).strip()
        })
    names: set[str] = set()
    for row in store.conn.execute(
        "SELECT asset_id, fields_json FROM assets WHERE kind IN ('design_run', 'sensitivity_ranking')"
    ):
        if str(row["asset_id"]) in blocked:
            continue
        fields = json.loads(row["fields_json"] or "{}")
        for key in ("template_family", "template"):
            val = fields.get(key)
            if isinstance(val, str) and val.strip():
                names.add(val.strip())
    return sorted(names)


def _verbatim_line(text: str, *, max_len: int = 160) -> str:
    for line in (text or "").splitlines():
        stripped = line.strip()
        if len(stripped) >= 4:
            return stripped[:max_len].rstrip()
    compact = " ".join((text or "").split())
    return compact[:max_len].rstrip()


def _pick_quote(asset: dict[str, Any] | None, preferred: str | None = None) -> str:
    if asset is None:
        return ""
    text = asset.get("text") or ""
    if preferred:
        pref = preferred.strip()
        if pref and " ".join(pref.split()).casefold() in " ".join(text.split()).casefold():
            return pref
    line = _verbatim_line(text)
    if line:
        return line
    fields = asset.get("fields") or {}
    for key in ("description", "target_quantity", "template_family", "template", "cost", "run_id"):
        if fields.get(key) is not None and fields.get(key) != "":
            return f"{key}: {fields[key]}"
    return asset.get("title") or asset["asset_id"]


def _template_matches_rule(resolved_template: str | None, applicable_models: Any) -> bool:
    if not resolved_template or not applicable_models:
        return True
    if isinstance(applicable_models, str):
        items = [part.strip() for part in re.split(r"[,;/]", applicable_models) if part.strip()]
    elif isinstance(applicable_models, list):
        items = [str(item).strip() for item in applicable_models if str(item).strip()]
    else:
        return True
    lowered = {item.lower() for item in items}
    if not lowered or "all" in lowered or "*" in lowered or "any" in lowered:
        return True
    tpl = resolved_template.lower()
    short = tpl.split("_", 1)[0]
    return tpl in lowered or short in lowered or any(m in tpl or tpl in m for m in lowered)


def _find_rules(
    store: Store,
    *,
    query_text: str,
    resolved_template: str | None,
    encoder: Any,
    reranker: Any,
    expand: bool,
    extra_synonyms: tuple[SynonymGroup, ...],
    limit: int = 5,
) -> list[dict[str, Any]]:
    search_q = query_text or resolved_template or ""
    if not search_q:
        return []
    hits, _ = hybrid_search(
        store,
        SearchQuery(text=search_q, kinds=["rule"], limit=max(limit * 3, 12)),
        encoder=encoder,
        reranker=reranker,
        mode="auto",
        expand=expand,
        extra_synonyms=extra_synonyms,
    )
    matched: list[dict[str, Any]] = []
    fallback: list[dict[str, Any]] = []
    seen: set[str] = set()
    for hit in hits:
        fields = hit.get("fields") or {}
        rule_id = str(fields.get("id") or hit.get("locator") or hit["asset_id"])
        if rule_id in seen:
            continue
        seen.add(rule_id)
        asset = store.get_asset(hit["asset_id"])
        files = [{"root": f["root"], "path": f["rel_path"]} for f in hit.get("files", [])[:3]]
        entry = {
            "asset_id": hit["asset_id"],
            "id": fields.get("id") or hit.get("locator"),
            "category": fields.get("category"),
            "description": fields.get("description") or hit.get("title"),
            "formula": fields.get("formula"),
            "example": fields.get("example"),
            "applicable_models": fields.get("applicable_models") or [],
            "score": hit.get("score"),
            "files": files,
            "quote": _pick_quote(asset, fields.get("description")),
        }
        if _template_matches_rule(resolved_template, entry["applicable_models"]):
            matched.append(entry)
        else:
            fallback.append(entry)
    return (matched or fallback)[:limit]


def _normalize_tpl(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (name or "").lower())


def _find_sensitivities(
    store: Store,
    *,
    resolved_template: str | None,
    query_text: str,
    encoder: Any,
    reranker: Any,
    expand: bool,
    extra_synonyms: tuple[SynonymGroup, ...],
    limit: int = 3,
) -> list[dict[str, Any]]:
    from .nda import nda_asset_ids

    blocked = nda_asset_ids(store)
    out: list[dict[str, Any]] = []
    if resolved_template:
        norm_target = _normalize_tpl(resolved_template)
        prefix_target = resolved_template.lower().split("_", 1)[0]
        scored_rows: list[tuple[int, str, dict[str, Any]]] = []
        for row in store.conn.execute("SELECT asset_id, title, fields_json FROM assets WHERE kind = 'sensitivity_ranking'"):
            if str(row["asset_id"]) in blocked:
                continue
            fields = json.loads(row["fields_json"] or "{}")
            tpl = str(fields.get("template") or "")
            norm_tpl = _normalize_tpl(tpl)
            if not tpl:
                continue
            rank_tier = 99
            if tpl.lower() == resolved_template.lower() or norm_tpl == norm_target:
                rank_tier = 0
            elif norm_target.startswith(norm_tpl) or norm_tpl.startswith(norm_target) or tpl.lower() == prefix_target:
                rank_tier = 1
            elif prefix_target and len(prefix_target) >= 3 and prefix_target in tpl.lower():
                rank_tier = 2
            if rank_tier < 99:
                scored_rows.append((rank_tier, row["asset_id"], fields))
        scored_rows.sort(key=lambda item: (item[0], item[1]))
        for _tier, aid, fields in scored_rows[:limit]:
            asset = store.get_asset(aid)
            files = [{"root": f["root"], "path": f["rel_path"]} for f in (asset or {}).get("files", [])[:3]]
            out.append({
                "asset_id": aid,
                "template": fields.get("template"),
                "method": fields.get("method"),
                "target_quantity": fields.get("target_quantity"),
                "ranking": fields.get("ranking") or [],
                "files": files,
                "quote": _pick_quote(asset, fields.get("target_quantity") or fields.get("template")),
            })
        if out:
            return out

    if query_text:
        hits, _ = hybrid_search(
            store,
            SearchQuery(text=query_text, kinds=["sensitivity_ranking"], limit=limit),
            encoder=encoder,
            reranker=reranker,
            mode="auto",
            expand=expand,
            extra_synonyms=extra_synonyms,
        )
        for hit in hits:
            fields = hit.get("fields") or {}
            asset = store.get_asset(hit["asset_id"])
            files = [{"root": f["root"], "path": f["rel_path"]} for f in hit.get("files", [])[:3]]
            out.append({
                "asset_id": hit["asset_id"],
                "template": fields.get("template"),
                "method": fields.get("method"),
                "target_quantity": fields.get("target_quantity"),
                "ranking": fields.get("ranking") or [],
                "files": files,
                "quote": _pick_quote(asset, fields.get("target_quantity") or fields.get("template")),
            })
    return out


def _design_notes(
    store: Store, *, resolved_template: str | None, resolved_f0: float | None, band_ghz: list[float] | None,
    search_text: str,
) -> list[dict[str, Any]]:
    """The design notes that take part for this template and band, best first for the symptom."""
    from .memory import notes_for

    band: tuple[float, float] | None = None
    if isinstance(band_ghz, list) and len(band_ghz) == 2:
        band = (float(band_ghz[0]), float(band_ghz[1]))
    elif resolved_f0 is not None:
        band = (float(resolved_f0), float(resolved_f0))
    return notes_for(store, template=resolved_template, band=band, query=search_text or None, limit=5)


def _related(store: Store, seeds: list[str], top_k: int = 10) -> list[dict[str, Any]]:
    """What the relations lead to from the evidence already gathered, each with the path it was reached by."""
    from .graph import ppr_expand
    from .nda import nda_asset_ids

    blocked = nda_asset_ids(store)
    known = set(seeds) | blocked
    out: list[dict[str, Any]] = []
    for reached in ppr_expand(store, seeds, top_k=top_k):
        node = reached["id"]
        if node in known or node.startswith("note:"):
            continue  # a note already came through _design_notes, with its evidence
        asset = store.get_asset(node)
        if asset is None or asset["kind"] == "file":
            continue
        known.add(node)
        out.append({
            "asset_id": node, "kind": asset["kind"], "title": asset["title"], "locator": asset["locator"],
            "score": round(float(reached["score"]), 6), "hops": reached["hops"],
            "path": [{"id": step["id"], "rel": step["rel"]} for step in reached["path"]],
            "fields": {key: asset["fields"][key] for key in (
                "template_family", "fidelity_tier", "band_ghz", "substrate", "cost", "verdict", "run_id",
                "trial_number", "id", "template") if key in asset["fields"]},
        })
    return out[:8]


def diagnose_design(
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
    extra_synonyms: tuple[SynonymGroup, ...] = (),
) -> dict[str, Any]:
    """Assemble troubleshooting rules, sensitivity rankings, and bounded prior ranges with verbatim citations."""
    from .service import prior_pack

    raw_query = " ".join(part for part in (query.strip(), symptom.strip()) if part).strip()
    known = _known_templates(store)
    facets = parse_query(raw_query, known) if raw_query else Facets(None, None, None, False, False, "", ())
    resolved_template = template_family or facets.template
    resolved_f0 = f0_ghz if f0_ghz is not None else facets.f0_ghz
    resolved_substrate = substrate or facets.substrate
    # Never overwrite real_only to "hfss" (which silently drops openems/ads/cst/comsol/elmer/mixed).
    resolved_fidelity = fidelity or ("fake" if facets.fake_only else None)
    effective_allow_fake = bool(allow_fake or facets.fake_only) and not facets.real_only
    if resolved_fidelity and resolved_fidelity not in _REAL and resolved_fidelity != "fake":
        resolved_fidelity = fidelity

    search_text = symptom.strip() or facets.rest.strip() or raw_query
    notes: list[str] = []

    rules = _find_rules(
        store,
        query_text=search_text,
        resolved_template=resolved_template,
        encoder=encoder,
        reranker=reranker,
        expand=expand,
        extra_synonyms=extra_synonyms,
    )
    if not rules:
        notes.append("no matching troubleshooting rules found")

    sensitivities = _find_sensitivities(
        store,
        resolved_template=resolved_template,
        query_text=search_text,
        encoder=encoder,
        reranker=reranker,
        expand=expand,
        extra_synonyms=extra_synonyms,
    )
    if not sensitivities:
        notes.append(
            f"no sensitivity_ranking recorded for template {resolved_template!r}"
            if resolved_template
            else "no sensitivity_ranking matched the query"
        )

    recommended_bounds: dict[str, Any] = {}
    recorded_bounds: dict[str, Any] = {}
    top_points: list[dict[str, Any]] = []
    bounds_meta: dict[str, Any] = {"method": bounds_method, "fallback": True, "stats": {}}

    if resolved_template:
        # Fetch a wider pool when filtering to real solvers without a specific fidelity
        # so real-solver points beyond rank 25 are not truncated away before filtering.
        fetch_k = max(top_k, 500) if (facets.real_only and not fidelity) else max(top_k, 25)
        pack = prior_pack(
            store,
            resolved_template,
            band_ghz=band_ghz,
            f0_ghz=resolved_f0,
            substrate=resolved_substrate,
            top_k=fetch_k,
            fidelity=resolved_fidelity,
            allow_fake=effective_allow_fake,
        )
        if facets.real_only and not fidelity and pack.get("points"):
            filtered_pts = [
                pt for pt in pack["points"]
                if str(pt.get("fidelity_tier") or pt.get("channel") or "").lower() in _REAL
            ]
            pack = {
                **pack,
                "points": filtered_pts[: max(top_k, 25)],
            }
        recorded_bounds = pack.get("recorded_bounds") or {}
        notes.extend(pack.get("notes") or [])
        if pack.get("points"):
            enriched = enrich_pack_metrics(store, pack)
            bounds_info = derive_prior_bounds(
                enriched,
                method=bounds_method,
                top_k=max(top_k, 15),
                exclude_target_le=None,
            )
            recommended_bounds = bounds_info["bounds"]
            bounds_meta = {
                "method": bounds_info["method"],
                "fallback": bounds_info["fallback"],
                "stats": bounds_info["stats"],
                "sources": bounds_info["sources"],
            }
            top_points = pack["points"][:top_k]
    else:
        notes.append("no template_family resolved: prior bounds and historical design points omitted")

    passages: list[dict[str, Any]] = []
    if search_text:
        p_hits, _ = hybrid_search(
            store,
            SearchQuery(text=search_text, kinds=["section", "table", "verified_design", "template"], limit=4),
            encoder=encoder,
            reranker=reranker,
            mode="auto",
            expand=expand,
            extra_synonyms=extra_synonyms,
        )
        for hit in p_hits:
            asset = store.get_asset(hit["asset_id"])
            files = [{"root": f["root"], "path": f["rel_path"]} for f in hit.get("files", [])[:3]]
            passages.append({
                "asset_id": hit["asset_id"],
                "kind": hit["kind"],
                "title": hit["title"],
                "locator": hit["locator"],
                "files": files,
                "snippet": hit["snippet"],
                "quote": _pick_quote(asset),
            })

    citations: list[dict[str, Any]] = []
    seen_cites: set[str] = set()

    def _add_citation(claim: str, asset_id: str | None, quote: str, files: list[dict[str, Any]] | None) -> None:
        if not asset_id or not quote or asset_id in seen_cites:
            return
        seen_cites.add(asset_id)
        entry: dict[str, Any] = {"claim": claim, "asset_id": asset_id, "quote": quote}
        if files and files[0].get("path"):
            entry["expected_path"] = files[0]["path"]
        citations.append(entry)

    for rule in rules:
        _add_citation(f"Rule {rule['id']}: {rule['description']}", rule["asset_id"], rule["quote"], rule["files"])
    for sens in sensitivities:
        top_param = sens["ranking"][0]["param"] if sens.get("ranking") else sens.get("template")
        _add_citation(
            f"Sensitivity ({sens['template']}): top parameter {top_param}",
            sens["asset_id"],
            sens["quote"],
            sens["files"],
        )
    for pt in top_points[:3]:
        aid = pt.get("asset_id")
        asset = store.get_asset(aid) if aid else None
        quote = _pick_quote(asset, f"cost: {pt['cost']}" if pt.get("cost") is not None else None)
        files = [{"root": f["root"], "path": f["rel_path"]} for f in (asset or {}).get("files", [])[:1]]
        _add_citation(
            f"Historical {resolved_template} point (cost {pt.get('cost')}, tier {pt.get('fidelity_tier')})",
            aid,
            quote,
            files,
        )
    for p in passages[:2]:
        _add_citation(f"Supporting {p['kind']}: {p['title']}", p["asset_id"], p["quote"], p["files"])

    # What was learned before and still stands, and what the relations lead to from the evidence above.
    design_notes = _design_notes(
        store, resolved_template=resolved_template, resolved_f0=resolved_f0, band_ghz=band_ghz,
        search_text=search_text)
    for note in design_notes:
        for item in note["evidence"]:
            files = [{"root": f["root"], "path": f["rel_path"]} for f in (item.get("asset") or {}).get("files", [])[:1]]
            _add_citation(f"Design note: {note['claim']}", item["asset_id"], item["quote"], files)
    related = _related(
        store, [rule["asset_id"] for rule in rules] + [s["asset_id"] for s in sensitivities]
        + [pt["asset_id"] for pt in top_points[:3] if pt.get("asset_id")]
        + [p["asset_id"] for p in passages[:2]],
    )

    return {
        "query": raw_query,
        "facets": {
            "template_family": resolved_template,
            "f0_ghz": resolved_f0,
            "band_ghz": band_ghz,
            "substrate": resolved_substrate,
            "fidelity": resolved_fidelity,
            "symptom": search_text,
            "understood": list(facets.matched),
        },
        "rules": rules,
        "sensitivities": sensitivities,
        "recommended_bounds": recommended_bounds,
        "recorded_bounds": recorded_bounds,
        "bounds_meta": bounds_meta,
        "top_points": top_points,
        "passages": passages,
        "design_notes": design_notes,
        "related": related,
        "citations": citations,
        "notes": list(dict.fromkeys(notes)),
    }
