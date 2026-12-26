"""Context packs, and the links between assets: the smart layer that needs no model.

A search answers "where is it written". A context pack answers "what should I
read, and what was tried", for one question, within a budget: the runs of the
family the question names, the best points recorded for it, the passages that
speak to it, each with where it came from.

The question is read for what it names: a template family ("wilkinson",
"功分器"), a frequency ("2.4GHz", "@2.4 GHz"), a substrate ("FR-4", "RO4350B"),
and whether real-solver evidence is wanted ("hfss", "实测"). Anything that is
not recognised stays as free text for the full-text search. Nothing here
infers beyond matching names, and a facet that was not recognised is not
pretended: the pack says which facets it used.

The links (``neighborhood``) are the relations a library already states: a
run has points and curves, belongs to a template family, sits on a substrate,
was made in a study; a passage belongs to a document. They are computed when
asked for, from the recorded fields, never stored apart from them.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from typing import Any

from .search import SearchQuery, hybrid_search
from .service import prior_pack
from .store import Store

_FREQ = re.compile(
    r"(?:@\s*)?(\d+(?:\.\d+)?)\s*(ghz|mhz|khz|hz)\b"
    r"|(?<=@)\s*(\d+(?:\.\d+)?)\s*(g)\b"
    r"|\b(\d+\.\d+)\s*(g)\b",
    re.IGNORECASE,
)
_TO_GHZ = {"ghz": 1.0, "g": 1.0, "mhz": 1e-3, "khz": 1e-6, "hz": 1e-9}
_REAL = {"hfss", "openems", "ads", "comsol", "elmer", "cst", "helm", "rfauto-helm", "mixed"}
_SUBSTRATES = (
    ("fr4", r"\bfr[-_ ]?4\b"),
    ("ro4350b", r"\brogers\s*4350\s*b?\b|\bro4350b?\b|\b4350\s*b\b"),
    ("ro4003c", r"\brogers\s*4003\s*c?\b|\bro4003c?\b"),
    ("rt5880", r"\b(?:rt[/ -]?duroid|duroid)\s*5880\b|\brt[-_ ]?5880\b"),
    ("tlx", r"\btaconic\s*(?:tlx|tlm)[- ]?\d*\b|\btlx-\d+\b"),
)
# How families are named in libraries, and what people call them.
_ALIASES = {
    "mline": ("mline", "microstrip", "微带", "传输线"),
    "wilkinson_power_divider": ("wilkinson", "功分器", "功率分配器", "power divider", "divider"),
    "patch_antenna": ("patch", "贴片", "antenna", "天线"),
    "branchline_coupler": ("branchline", "branch-line", "分支线", "coupler", "耦合器"),
    "cpw": ("cpw", "coplanar", "共面"),
    "pifa": ("pifa",),
}
_EDGE = 0.02  # within this share of a range's width from the bound counts as against it
_ITEM_CHARS = 1200
_SHOW_FIELDS = (
    "page", "anchor", "heading_path", "caption", "n_rows", "template_family", "fidelity_tier", "channel",
    "band_ghz", "substrate", "cost", "verdict", "run_id", "trial_number", "params", "slide", "sheet",
    "text", "texts", "layers", "camera_make", "ocr", "format",
)


@dataclass(frozen=True)
class Facets:
    template: str | None
    f0_ghz: float | None
    substrate: str | None
    real_only: bool
    fake_only: bool
    rest: str
    matched: tuple[str, ...]  # the words that were understood, in the order they were read

    def summary(self) -> str:
        parts = []
        if self.template:
            parts.append(f"template {self.template}")
        if self.f0_ghz is not None:
            parts.append(f"{self.f0_ghz:g} GHz")
        if self.substrate:
            parts.append(f"substrate {self.substrate}")
        if self.real_only:
            parts.append("real solver only")
        if self.fake_only:
            parts.append("stand-in channel only")
        return ", ".join(parts) or "no facet recognised"


def _match_word(lowered: str, word: str) -> tuple[int, int] | None:
    if not word:
        return None
    w = word.lower()
    if w.isascii() and re.match(r"^[a-z0-9_.\-+ ]+$", w):
        m = re.search(rf"(?<![a-z0-9_]){re.escape(w)}(?![a-z0-9_])", lowered)
        return m.span() if m else None
    found = lowered.find(w)
    return (found, found + len(w)) if found >= 0 else None


def parse_query(text: str, templates: list[str] | tuple[str, ...] = ()) -> Facets:
    """What a question names, out of the families the library knows and a few words."""
    lowered = text.lower()
    understood: list[tuple[int, int]] = []  # spans of the question that were read as a facet

    def take(word: str) -> None:
        span = _match_word(lowered, word)
        if span is not None:
            understood.append(span)

    best: tuple[int, str, list[str]] | None = None
    for family in sorted(set(templates)):
        tokens = {piece for piece in re.split(r"[^a-z0-9\u4e00-\u9fff]+", family.lower()) if len(piece) > 2}
        words = set(_ALIASES.get(family, ())) | tokens | {family.lower()}
        hits = [word for word in words if word and _match_word(lowered, word) is not None]
        if hits and (best is None or len(hits) > best[0]):
            best = (len(hits), family, hits)
    template = best[1] if best else None
    frequency = _FREQ.search(lowered)
    f0 = None
    if frequency:
        num_str = frequency.group(1) or frequency.group(3) or frequency.group(5)
        unit_str = frequency.group(2) or frequency.group(4) or frequency.group(6)
        f0 = float(num_str) * _TO_GHZ[unit_str.lower()]
        understood.append(frequency.span())
    substrate = next((name for name, pattern in _SUBSTRATES if re.search(pattern, lowered)), None)
    if substrate:
        found = re.search(dict(_SUBSTRATES)[substrate], lowered)
        if found:
            understood.append(found.span())
    real_words = [
        word
        for word in ("hfss", "openems", "实测", "全波", "real solver", "measured")
        if _match_word(lowered, word) is not None
    ]
    fake_words = [
        word
        for word in ("fake", "替代通道", "stand-in")
        if _match_word(lowered, word) is not None
    ]
    if best:
        for word in best[2]:
            take(word)
    for word in real_words + fake_words:
        take(word)
    rest = list(text)
    for start_at, stop_at in understood:
        rest[start_at:stop_at] = [" "] * (stop_at - start_at)
    matched = [text[start_at:stop_at] for start_at, stop_at in sorted(set(understood))]
    left = [piece for piece in "".join(rest).split() if re.search(r"[\w\u4e00-\u9fff]", piece)]
    return Facets(template, round(f0, 6) if f0 is not None else None, substrate, bool(real_words), bool(fake_words),
                  " ".join(left), tuple(matched))


def substrate_key(name: Any) -> str:
    """A substrate name reduced to what tells one laminate from another: "rogers RO4350B" -> "4350b"."""
    text = re.sub(r"[\s\-_]+", "", str(name or "").lower())
    return re.sub(r"^(?:rogers|ro)(?=\d)", "", text)

def _fields(store: Store, kind: str, keys: tuple[str, ...]) -> list[dict[str, Any]]:
    columns = ", ".join(f"json_extract(a.fields_json, '$.{key}') AS \"{key}\"" for key in keys)
    rows = store.conn.execute(f"SELECT a.asset_id, a.title, a.text, {columns} FROM assets a WHERE a.kind = ?",
                              (kind,)).fetchall()
    out = []
    for row in rows:
        record: dict[str, Any] = {"asset_id": row["asset_id"], "title": row["title"], "text": row["text"]}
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


def _origin(store: Store, asset_id: str) -> dict[str, Any]:
    row = store.conn.execute(
        "SELECT r.name AS root, f.rel_path AS rel_path FROM file_assets fa "
        "JOIN files f ON f.file_id = fa.file_id JOIN roots r ON r.id = f.root_id "
        "WHERE fa.asset_id = ? ORDER BY fa.ordinal LIMIT 1", (asset_id,)
    ).fetchone()
    return {"root": row["root"], "path": row["rel_path"]} if row else {}


def _known_templates_fast(store: Store) -> list[str]:
    from .causal_graph import nda_asset_ids

    nda_blocked = nda_asset_ids(store)
    try:
        has_facet = store.conn.execute(
            "SELECT 1 FROM design_facets WHERE kind IN ('design_run', 'eval_point', 'template') LIMIT 1"
        ).fetchone()
    except Exception:
        has_facet = None
    if has_facet is not None:
        return sorted({
            str(row[1])
            for row in store.conn.execute(
                "SELECT asset_id, template FROM design_facets "
                "WHERE kind IN ('design_run', 'eval_point', 'template') AND template != ''"
            )
            if row[1] and str(row[0]) not in nda_blocked
        })
    return sorted({
        row[1]
        for row in store.conn.execute(
            "SELECT asset_id, json_extract(fields_json, '$.template_family') FROM assets "
            "WHERE kind IN ('design_run', 'eval_point', 'template') "
            "AND json_extract(fields_json, '$.template_family') IS NOT NULL"
        )
        if row[1] and str(row[0]) not in nda_blocked
    })


def context_pack(
    store: Store,
    query: str,
    *,
    budget_chars: int = 6000,
    max_items: int = 14,
    allow_fake: bool = False,
    encoder: Any = None,
    reranker: Any = None,
) -> dict[str, Any]:
    """The material for one question, ranked, each item with where it came from, within a budget."""
    templates = _known_templates_fast(store)
    facets = parse_query(query, templates)
    notes: list[str] = []
    items: list[dict[str, Any]] = []

    looked_up = bool(facets.template or facets.f0_ghz is not None or facets.substrate)
    runs = _runs(store, facets) if looked_up else []
    later: list[dict[str, Any]] = []  # more runs: after the passages, if room is left
    for run in runs[:3]:
        items.append(_run_item(store, run, 3.0 if facets.template else 2.0))
    for run in runs[3:6]:
        later.append(_run_item(store, run, 1.5))
    if facets.real_only and facets.fake_only:
        notes.append(
            "conflicting solver filters: query asked for both real solver and stand-in (fake) channel; "
            "no run can satisfy both"
        )
    if facets.template:
        # The substrate is not passed on: its spelling here and in the records rarely agree, and the
        # pack would only say so. The runs above were already filtered by it.
        if facets.real_only and facets.fake_only:
            pack = {"points": [], "recorded_bounds": {}, "notes": []}
        else:
            pack = prior_pack(
                store,
                facets.template,
                f0_ghz=facets.f0_ghz,
                top_k=5,
                allow_fake=(allow_fake or facets.fake_only) and not facets.real_only,
            )
        if pack["points"]:
            items.extend(_point_items(store, pack["points"]))
        edge = _against_the_edge(pack)
        if edge:
            notes.append(edge)
        notes.extend(f"prior pack: {note}" for note in pack["notes"])
    elif facets.f0_ghz is not None or facets.substrate:
        notes.append("no template family in the question: runs were looked up by frequency and substrate only, "
                     "points not at all")
    if facets.real_only:
        items[:] = [
            item for item in items if item["fields"].get("fidelity_tier") in _REAL
            or "fidelity_tier" not in item["fields"]
        ]
        later[:] = [
            item for item in later if item["fields"].get("fidelity_tier") in _REAL
            or "fidelity_tier" not in item["fields"]
        ]
        notes.append("real solver only: points from the stand-in channel are left out")
    if facets.template and not runs and not any(item["kind"] == "point" for item in items):
        notes.append(f"no run and no point recorded for the template family {facets.template}")
    # What was recognised is not looked up as words: "wilkinson" would only find the family's own pages again.
    # If all tokens were consumed into facets (empty rest), don't grab 24 unrelated assets.
    search_text = facets.rest if facets.matched else query
    if search_text.strip():
        for hit in _text_hits(store, search_text, encoder=encoder, reranker=reranker):
            items.append(_text_item(store, hit))
    elif facets.template:
        # When all query terms were consumed into facets, still pull matching rules/templates/
        # sensitivity rankings for that family (never unrelated assets).
        items.extend(_family_refs(store, facets.template))
    items.extend(later)
    if looked_up and not facets.real_only:
        items.extend(_design_facet_items(store, facets))
    # What was learned before and still stands, then what the relations lead to from all of the above.
    items.extend(design_note_items(store, facets=facets, query=query))
    items.extend(_linked_items(store, items, template=facets.template))

    # Surface negative priors (failed design_runs with root_causes, strictly NDA-filtered first).
    from .prior_export import collect_negative_priors

    negative_priors, n_neg_nda = collect_negative_priors(
        store,
        template_family=facets.template,
        f0_ghz=facets.f0_ghz,
        substrate=facets.substrate,
        allow_fake=(allow_fake or facets.fake_only) and not facets.real_only,
        limit=5,
    ) if looked_up else ([], 0)
    if negative_priors:
        notes.append(f"negative_priors: {len(negative_priors)} failed design_run(s) surfaced as trap warnings")
    if n_neg_nda:
        notes.append(f"negative_priors: {n_neg_nda} NDA-restricted design_run(s) excluded")

    chosen: list[dict[str, Any]] = []
    left = budget_chars
    for item in items:
        if len(chosen) >= max_items or left <= 0:
            break
        room = min(_ITEM_CHARS, left)
        orig_text = item.pop("full_text", None)
        if not orig_text:
            orig_text = item["text"]
        item["text"] = orig_text[:room]
        item["truncated"] = len(item["text"]) < len(orig_text)
        left -= len(item["text"]) + len(item["title"])
        chosen.append(item)
    return {
        "query": query,
        "facets": {**asdict(facets), "summary": facets.summary()},
        "items": chosen,
        "negative_priors": negative_priors,
        "budget_chars": budget_chars,
        "candidates": len(items),
        "omitted": max(0, len(items) - len(chosen)),
        "notes": notes,
    }


_TEXT_KINDS = ("section", "table", "figure", "document", "template", "rule", "verified_design")


def design_note_items(
    store: Store, *, notes: list[dict[str, Any]] | None = None, facets: Facets | None = None,
    query: str | None = None, limit: int = 3,
) -> list[dict[str, Any]]:
    """Pack items for the design notes that take part: what was learned, with the quotes it stands on."""
    from .causal_graph import nda_asset_ids, nda_note_ids
    from .memory import notes_for

    nda_blocked = nda_asset_ids(store)
    blocked_notes = nda_note_ids(store, nda_blocked)
    if notes is None:
        band = (facets.f0_ghz, facets.f0_ghz) if facets is not None and facets.f0_ghz is not None else None
        notes = notes_for(store, template=facets.template if facets is not None else None, band=band,
                          query=query, limit=limit + len(blocked_notes))
    out: list[dict[str, Any]] = []
    for order, note in enumerate(notes):
        if str(note.get("note_id") or "") in blocked_notes:
            continue
        out.append(_design_note_item(store, note, 2.4 - 0.05 * order))
        if len(out) >= limit:
            break
    return out


def _design_note_item(store: Store, note: dict[str, Any], score: float, reached_through: Any = None) -> dict[str, Any]:
    evidence = [
        {"asset_id": item["asset_id"], "quote": item["quote"],
         "kind": (item.get("asset") or {}).get("kind"), "title": (item.get("asset") or {}).get("title"),
         **_origin(store, item["asset_id"])}
        for item in note["evidence"]
    ]
    source: dict[str, Any] = {"asset_id": f"note:{note['note_id']}", "locator": "note",
                              **{key: value for key, value in (evidence[0] if evidence else {}).items()
                                 if key in ("root", "path")}}
    if reached_through:
        source["reached_through"] = reached_through
    claim = note["claim"]
    return {
        "kind": "design_note", "title": claim[:120], "text": claim, "full_text": claim, "score": score,
        "source": source,
        "fields": {"status": note["status"], "origin": note["origin"], "model": note["model"],
                   "valid_at": note["valid_at"], "scope_template": note["scope_template"],
                   "scope_band": note["scope_band"], "evidence": evidence},
    }


def _linked_items(
    store: Store, items: list[dict[str, Any]], *, template: str | None = None, limit: int = 4,
) -> list[dict[str, Any]]:
    """What the relations lead to from the runs and passages gathered so far, each with the path.

    Read out of what the assets record, never modelled: the rules a run fired on, the template it
    uses, the trials and curves that come from it, the notes its evidence supports. A note is
    offered only where its scope applies, however it was reached.
    """
    from .causal_graph import nda_asset_ids, nda_note_ids
    from .graph import ppr_expand
    from .memory import notes_for

    nda_blocked = nda_asset_ids(store)
    blocked_notes = nda_note_ids(store, nda_blocked)
    applicable = {
        note["note_id"]
        for note in notes_for(store, template=template, limit=500)
        if note["note_id"] not in blocked_notes
    }

    ids = {item["source"]["asset_id"] for item in items}
    seeds = [item["source"]["asset_id"] for item in items if item["kind"] in ("design_run", "rule", "sensitivity_ranking")][:5]
    seeds += [item["source"]["asset_id"] for item in items if item["kind"] in _TEXT_KINDS][:3]
    if not seeds:
        return []
    reached_all = ppr_expand(store, seeds, top_k=12)
    best = max((float(reached["score"]) for reached in reached_all), default=0.0)
    out: list[dict[str, Any]] = []
    for reached in reached_all:
        node = reached["id"]
        if node in ids or node in nda_blocked or len(out) >= limit:
            continue
        path = [{"id": step["id"], "rel": step["rel"]} for step in reached["path"]]
        if any(step["id"] in nda_blocked for step in path):
            continue
        score = 1.3 * (float(reached["score"]) / best) if best else 0.0
        if node.startswith("note:"):
            nid = node[len("note:"):]
            if nid in blocked_notes:
                continue
            note = store.get_note(nid)
            if note is None or note["note_id"] not in applicable or note["evidence_missing"]:
                continue
            out.append(_design_note_item(store, note, score, reached_through=path))
            continue
        asset = store.get_asset(node)
        if asset is None or asset["kind"] == "file":
            continue
        text = asset.get("text") or ""
        out.append({
            "kind": asset["kind"], "title": asset["title"], "text": text, "full_text": text,
            "score": round(score, 4),
            "source": {"asset_id": node, "locator": asset["locator"], "reached_through": path,
                       **_origin(store, node)},
            "fields": {key: asset["fields"][key] for key in (
                "template_family", "fidelity_tier", "band_ghz", "substrate", "cost", "verdict", "run_id",
                "trial_number", "id", "template", "heading_path") if key in asset["fields"]},
        })
    return out


def _runs(store: Store, facets: Facets) -> list[dict[str, Any]]:
    if facets.real_only and facets.fake_only:
        return []
    from .causal_graph import nda_asset_ids

    nda_blocked = nda_asset_ids(store)
    keys = ("run_id", "template_family", "band_ghz", "freq_range_ghz", "substrate", "channel", "fidelity_tier",
            "cost", "verdict", "study", "commit", "campaign", "timestamp")
    promotions = store.promotions()
    run_rows: list[dict[str, Any]]
    try:
        has_facet = store.conn.execute(
            "SELECT 1 FROM design_facets WHERE kind = 'design_run' LIMIT 1"
        ).fetchone()
    except Exception:
        has_facet = None
    if has_facet is not None:
        clauses = ["kind = 'design_run'"]
        params: list[Any] = []
        if facets.template:
            clauses.append("template = ?")
            params.append(facets.template)
        if facets.substrate:
            sub_norm = substrate_key(facets.substrate)
            if sub_norm:
                clauses.append("LOWER(REPLACE(REPLACE(REPLACE(substrate, '-', ''), '_', ''), ' ', '')) LIKE ?")
                params.append(f"%{sub_norm}%")
        if facets.f0_ghz is not None:
            clauses.append("f_min_ghz IS NOT NULL AND f_max_ghz IS NOT NULL AND f_min_ghz <= ? AND f_max_ghz >= ?")
            params.extend((facets.f0_ghz, facets.f0_ghz))
        facet_ids = [
            str(r[0])
            for r in store.conn.execute(
                f"SELECT asset_id FROM design_facets WHERE {' AND '.join(clauses)}", params
            ).fetchall()
        ]
        columns = ", ".join(f"json_extract(a.fields_json, '$.{key}') AS \"{key}\"" for key in keys)
        run_rows = []
        for start in range(0, len(facet_ids), 400):
            chunk = facet_ids[start : start + 400]
            marks = ",".join("?" * len(chunk))
            for row in store.conn.execute(
                f"SELECT a.asset_id, a.title, a.text, {columns} FROM assets a WHERE a.asset_id IN ({marks})",
                chunk,
            ):
                record: dict[str, Any] = {"asset_id": row["asset_id"], "title": row["title"], "text": row["text"]}
                for key in keys:
                    value = row[key]
                    if isinstance(value, str) and value[:1] in "[{":
                        try:
                            value = json.loads(value)
                        except ValueError:
                            pass
                    record[key] = value
                run_rows.append(record)
    else:
        run_rows = _fields(store, "design_run", keys)
    out = []
    for run in run_rows:
        if str(run["asset_id"]) in nda_blocked:
            continue
        if facets.template and run.get("template_family") != facets.template:
            continue
        if facets.substrate and substrate_key(facets.substrate) not in substrate_key(run.get("substrate")):
            continue
        if facets.f0_ghz is not None:
            band = run.get("band_ghz") or run.get("freq_range_ghz")
            if not (isinstance(band, list) and len(band) == 2 and min(band) <= facets.f0_ghz <= max(band)):
                continue
        tier = str(run.get("fidelity_tier") or "")
        if facets.real_only and tier not in _REAL:
            continue
        if facets.fake_only and tier != "fake":
            continue
        run["promoted"] = run["asset_id"] in promotions
        ts = str(run.get("timestamp") or run.get("run_id") or "")
        run["_order"] = (
            not run["promoted"],
            0 if tier in _REAL else 1 if tier else 2,
            0 if ts else 1,
            tuple(-ord(ch) for ch in ts),
        )
        out.append(run)
    out.sort(key=lambda run: run["_order"])
    return out


def _run_item(store: Store, run: dict[str, Any], score: float) -> dict[str, Any]:
    band = run.get("band_ghz") or run.get("freq_range_ghz")
    parts = [str(run.get("template_family") or ""), str(run.get("fidelity_tier") or run.get("channel") or ""),
             f"{band[0]:g}-{band[1]:g} GHz" if isinstance(band, list) and len(band) == 2 else "",
             str(run.get("substrate") or ""), f"cost {run['cost']}" if run.get("cost") is not None else "",
             f"verdict {run['verdict']}" if run.get("verdict") else ""]
    text = " · ".join(part for part in parts if part)
    return {
        "kind": "design_run", "title": run["title"], "text": text,
        "full_text": text, "source": {"asset_id": run["asset_id"], "locator": "run", **_origin(store, run["asset_id"])},
        "score": score, "fields": {key: run.get(key) for key in (
            "template_family", "fidelity_tier", "band_ghz", "substrate", "cost", "verdict", "study", "run_id",
            "promoted")},
    }


def _point_items(store: Store, points: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for order, point in enumerate(points):
        where = point.get("band_ghz") or ""
        text = f"{json.dumps(point.get('params'))} · band {where} · substrate {point.get('substrate')}"
        out.append({
            "kind": "point", "title": f"{point.get('fidelity_tier')} point, cost {point.get('cost')}",
            "text": text,
            "full_text": text, "score": 2.6 - 0.05 * order,
            "source": {"asset_id": point.get("asset_id"), "locator": f"trial {point.get('trial_number')}",
                       **_origin(store, point.get("asset_id"))},
            "fields": {key: point.get(key) for key in ("params", "cost", "fidelity_tier", "band_ghz", "substrate",
                                                       "run_id", "trial_number")},
        })
    return out


def _design_facet_items(store: Store, facets: Facets, limit: int = 3) -> list[dict[str, Any]]:
    """Retrieve matching literature/PDF ``design`` facets by substrate, band, or template."""
    try:
        has_design = store.conn.execute(
            "SELECT 1 FROM design_facets WHERE kind = 'design' LIMIT 1"
        ).fetchone()
    except Exception:
        return []
    if has_design is None:
        return []
    from .causal_graph import nda_asset_ids

    nda_blocked = nda_asset_ids(store)
    clauses = ["df.kind = 'design'"]
    params: list[Any] = []
    if facets.template:
        clauses.append("df.template = ?")
        params.append(facets.template)
    if facets.substrate:
        sub_norm = substrate_key(facets.substrate)
        if sub_norm:
            clauses.append(
                "LOWER(REPLACE(REPLACE(REPLACE(df.substrate, '-', ''), '_', ''), ' ', '')) LIKE ?"
            )
            params.append(f"%{sub_norm}%")
    if facets.f0_ghz is not None:
        clauses.append(
            "df.f_min_ghz IS NOT NULL AND df.f_max_ghz IS NOT NULL "
            "AND df.f_min_ghz <= ? AND df.f_max_ghz >= ?"
        )
        params.extend((facets.f0_ghz, facets.f0_ghz))
    sql = (
        "SELECT df.asset_id, df.substrate, df.er, df.h_mm, df.f_min_ghz, df.f_max_ghz, "
        "df.s11_max_db, df.s21_min_db, df.template, a.title, a.text, a.locator "
        "FROM design_facets df JOIN assets a ON a.asset_id = df.asset_id "
        f"WHERE {' AND '.join(clauses)} LIMIT ?"
    )
    params.append(limit * 4)
    out: list[dict[str, Any]] = []
    for row in store.conn.execute(sql, params).fetchall():
        aid = str(row["asset_id"])
        if aid in nda_blocked:
            continue
        out.append({
            "kind": "design",
            "title": row["title"],
            "text": row["text"],
            "full_text": row["text"],
            "score": 1.4,
            "source": {"asset_id": aid, "locator": row["locator"] or "pdf_spec", **_origin(store, aid)},
            "fields": {
                k: v for k, v in (
                    ("template_family", row["template"] or None),
                    ("substrate", row["substrate"] or None),
                    ("er", row["er"]),
                    ("h_mm", row["h_mm"]),
                    ("f_min_ghz", row["f_min_ghz"]),
                    ("f_max_ghz", row["f_max_ghz"]),
                    ("s11_max_db", row["s11_max_db"]),
                    ("s21_min_db", row["s21_min_db"]),
                ) if v is not None
            },
        })
        if len(out) >= limit:
            break
    return out


def _against_the_edge(pack: dict[str, Any]) -> str:
    """The best points sit against a bound of the recorded search box: the box may cut them off."""
    bounds = pack.get("recorded_bounds") or {}
    for name, span in bounds.items():
        low, high = span["low"], span["high"]
        width = high - low
        values = [point["params"].get(name) for point in pack["points"] if isinstance(point.get("params"), dict)]
        values = [value for value in values if isinstance(value, (int, float)) and not isinstance(value, bool)]
        if width > 0 and values and all(min(abs(value - low), abs(high - value)) <= _EDGE * width for value in values):
            return (f"the best points of {name} all lie against a bound of the recorded range "
                    f"({low:g} to {high:g}): that range may cut off the optimum")
    return ""


def _family_refs(store: Store, template: str, limit: int = 8) -> list[dict[str, Any]]:
    """Pull rules, templates, and sensitivity rankings explicitly linked to ``template``."""
    from .causal_graph import nda_asset_ids

    nda_blocked = nda_asset_ids(store)
    tpl_low = template.lower()
    short_tok = tpl_low.split("_")[0]
    found: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    # Direct rule matches via asset_edges from design_runs of this template
    run_ids = [
        r[0]
        for r in store.conn.execute(
            "SELECT asset_id FROM assets WHERE kind = 'design_run' "
            "AND lower(COALESCE(json_extract(fields_json, '$.template_family'), '')) = ?",
            (tpl_low,),
        ).fetchall()
        if str(r[0]) not in nda_blocked
    ]
    if run_ids:
        for edge in store.edges_from(run_ids, rel="triggered_rule"):
            aid = edge["dst_id"]
            if aid in seen_ids or aid in nda_blocked:
                continue
            asset = store.get_asset(aid)
            if asset is not None:
                seen_ids.add(aid)
                found.append(_text_item(store, {
                    "asset_id": asset["asset_id"],
                    "kind": asset["kind"],
                    "title": asset["title"],
                    "locator": asset["locator"],
                    "fields": asset["fields"],
                    "files": asset.get("files", []),
                    "score": 1.8,
                    "coverage": None,
                }))
                if len(found) >= limit:
                    return found
    for kind in ("template", "sensitivity_ranking", "rule"):
        if len(found) >= limit:
            break
        for row in store.conn.execute(
            "SELECT asset_id FROM assets WHERE kind = ? LIMIT 100", (kind,)
        ).fetchall():
            aid = row[0]
            if aid in seen_ids or aid in nda_blocked:
                continue
            asset = store.get_asset(aid)
            if asset is None:
                continue
            f = asset["fields"]
            label = str(f.get("template") or f.get("template_family") or "").lower()
            models = [str(m).lower() for m in (f.get("applicable_models") or [])] if isinstance(f.get("applicable_models"), list) else []
            matched = (
                (label and (label == tpl_low or label == short_tok))
                or any(m == tpl_low or (len(short_tok) >= 4 and short_tok in m) for m in models)
            )
            if not matched:
                continue
            seen_ids.add(aid)
            found.append(_text_item(store, {
                "asset_id": asset["asset_id"],
                "kind": asset["kind"],
                "title": asset["title"],
                "locator": asset["locator"],
                "fields": asset["fields"],
                "files": asset.get("files", []),
                "score": 1.6,
                "coverage": None,
            }))
            if len(found) >= limit:
                break
    return found


def _text_hits(store: Store, text: str, *, encoder: Any = None, reranker: Any = None) -> list[dict[str, Any]]:
    kinds = ["section", "table", "figure", "document", "template", "rule", "verified_design", "sensitivity_ranking",
             "vector", "image", "cad", "part", "record"]
    hits, _total = hybrid_search(
        store, SearchQuery(text=text or None, kinds=kinds, limit=24), encoder=encoder, reranker=reranker
    )
    return hits


def _text_item(store: Store, hit: dict[str, Any]) -> dict[str, Any]:
    files = hit.get("files") or []
    fields = {key: hit["fields"][key] for key in _SHOW_FIELDS if key in hit["fields"]}
    row = store.conn.execute("SELECT text FROM assets WHERE asset_id = ?", (hit["asset_id"],)).fetchone()
    text = row["text"] if row else hit.get("snippet", "")
    return {
        "kind": hit["kind"], "title": hit["title"], "text": text, "full_text": text,
        "score": round(float(hit["score"]), 4) if isinstance(hit["score"], (int, float)) else 0.0,
        "coverage": hit.get("coverage"),  # the share of the question's words this passage holds
        "source": {"asset_id": hit["asset_id"], "locator": hit["locator"],
                   "root": files[0]["root"] if files else None, "path": files[0]["rel_path"] if files else None},
        "fields": fields,
    }


# ------------------------------------------------------------------ the links
def neighborhood(
    store: Store,
    asset_id: str,
    *,
    hops: int = 1,
    include_nda: bool = False,
) -> dict[str, Any]:
    """What an asset is linked to, from the relations the library states."""
    nda_blocked: set[str] = set()
    if not include_nda:
        from .causal_graph import nda_asset_ids

        nda_blocked = nda_asset_ids(store)
        if asset_id in nda_blocked:
            raise ValueError(f"no such asset: {asset_id}")
    center = store.get_asset(asset_id)
    if center is None:
        raise ValueError(f"no such asset: {asset_id}")
    fields = center["fields"]
    kind = center["kind"]
    nodes: dict[str, dict[str, Any]] = {}
    edges: list[dict[str, str]] = []

    def add(other: dict[str, Any], relation: str, forward: bool = True) -> None:
        if other["asset_id"] in nda_blocked:
            return
        nodes[other["asset_id"]] = _node(other)
        edges.append({"from": asset_id if forward else other["asset_id"],
                      "to": other["asset_id"] if forward else asset_id, "relation": relation})

    files = center.get("files") or []
    if files:
        same_file = store.conn.execute(
            "SELECT a.asset_id FROM file_assets fa JOIN assets a ON a.asset_id = fa.asset_id "
            "WHERE fa.file_id = ? AND a.asset_id != ? ORDER BY fa.ordinal LIMIT 40",
            (files[0]["file_id"] if "file_id" in files[0] else _file_id(store, files), asset_id)).fetchall()
        for row in same_file:
            other = store.get_asset(row["asset_id"])
            if other is not None:
                add(other, "same_file")
    family = fields.get("template_family")
    if family:
        node = f"template:{family}"
        nodes[node] = {"id": node, "kind": "template_family", "title": str(family), "fields": {}}
        edges.append({"from": asset_id, "to": node, "relation": "of_family"})
    if kind == "eval_point" and fields.get("run_id"):
        for run in _fields(store, "design_run", ("run_id", "template_family", "fidelity_tier", "cost", "verdict")):
            if run.get("run_id") == fields["run_id"]:
                other = store.get_asset(run["asset_id"])
                if other is not None:
                    add(other, "point_of", forward=False)
    if kind == "design_run" and fields.get("run_id"):
        for point in _fields(store, "eval_point", ("run_id", "cost", "trial_number", "params")):
            if point.get("run_id") == fields["run_id"]:
                other = store.get_asset(point["asset_id"])
                if other is not None:
                    add(other, "has_point")
    if hops >= 2 and kind in ("design_run", "eval_point", "template") and family:
        shown = 0
        for other_row in _fields(store, "design_run", ("run_id", "template_family", "fidelity_tier", "cost")):
            if other_row.get("template_family") == family and other_row["asset_id"] != asset_id and shown < 12:
                other = store.get_asset(other_row["asset_id"])
                if other is not None:
                    add(other, "same_family")
                    shown += 1
    return {
        "center": {**_node(center), "fields": {key: fields[key] for key in _SHOW_FIELDS if key in fields}},
        "nodes": list(nodes.values()),
        "edges": edges,
        "relations": sorted({edge["relation"] for edge in edges}),
        "hops": hops,
    }


def _file_id(store: Store, files: list[dict[str, Any]]) -> str:
    row = store.conn.execute(
        "SELECT f.file_id FROM files f JOIN roots r ON r.id = f.root_id WHERE r.name = ? AND f.rel_path = ?",
        (files[0]["root"], files[0]["rel_path"])).fetchone()
    return row["file_id"] if row else ""


def _node(asset: dict[str, Any]) -> dict[str, Any]:
    return {"id": asset["asset_id"], "kind": asset["kind"], "title": asset["title"],
            "fields": {key: asset["fields"][key] for key in _SHOW_FIELDS if key in asset["fields"]}}
