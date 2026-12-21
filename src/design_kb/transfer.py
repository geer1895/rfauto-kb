"""Cross-task transfer priors: source-task matching, RGPE weights, wavelength scaling.

For a target that has no exact match in the library (a new band, a new
substrate) this module does three things, in the order an engineer would:

1. :func:`match_source_tasks` ranks the recorded ``design_run`` tasks by how
   well they agree with the request: same template family first, then centre
   frequency, then substrate. Every candidate states its distances and the
   asset ids it rests on.
2. :func:`compute_rgpe_weights` weights the source tasks by how consistently
   they order the target's own few trials (the RGPE idea from BoTorch, MIT:
   weight proportional to ``exp(-gamma * mean ranking loss)``). Pure function.
3. :func:`suggest_scaled_bounds` gives a first-order guided-wavelength scaling
   of the source designs' lengths to the target band and substrate.

What scales with wavelength and what does not
---------------------------------------------
The guided wavelength of a quasi-TEM line goes as ``lambda_g ~ 1 / (f *
sqrt(eps_eff))``, so any physical length that is cut to be a fraction of the
guided wavelength scales the same way:

- lengths along the direction of propagation: resonant arm lengths, coupling
  section lengths, transformer section lengths (they are fractions of
  ``lambda_g`` by construction);

What does not scale by ``lambda_g``:

- trace widths and gaps (``w_mm``, ``width``, ``series_w``, ``shunt_w``,
  ``gap``): a line width is set by the characteristic impedance constraint,
  not by ``lambda_g``. On the same substrate and thickness, changing frequency
  leaves the width unchanged to first order; across substrates or thicknesses,
  it must be computed by an impedance synthesizer or full-wave solver;
- substrate thickness ``h``: it is a chosen laminate property, not a fraction
  of a wavelength; changing the band does not ask ``h`` to change, and scaling
  it would silently change ``eps_eff`` and every impedance on the board;
- metal thickness: set by skin depth and fabrication, not by ``lambda_g``;
- lumped element values: their reactances scale with frequency (``X = 1/(2 pi
  f C)`` and so on), which is a different law, not a wavelength scaling.

Why this is first order only: ``eps_eff`` is not the laminate ``er`` — it lies
between ``(er + 1) / 2`` and ``er`` for microstrip and depends on the
width-to-height ratio and, weakly, on frequency (dispersion). Discontinuities
(corners, T-junctions, steps), parasitic coupling and enclosure effects do not
scale linearly with wavelength either. The factors here use the recorded
``er`` in place of ``eps_eff``; for a band change with everything else kept,
that mostly cancels in the ratio, but a substrate change carries real error.
So the output is a starting range for a solver to check, never a truth, and
every return says so.
"""

from __future__ import annotations

import json
import math
import re
from typing import Any

from .context import substrate_key
from .finder import _extract_band_ghz
from .priors import _is_num, outcome_points_pack
from .store import Store

_H_IN_NAME = re.compile(r"_h(\d+(?:\.\d+)?)$")
_THICK_LIKE = re.compile(r"(?:^|_)h_mm$|thick|substrate|sub_", re.IGNORECASE)
_WIDTH_OR_GAP_LIKE = re.compile(
    r"(?:^|_)(?:w|width|series_w|shunt_w|gap|slot_w|feed_w|trace_w)(?:_|$)",
    re.IGNORECASE,
)
_ELEC_LEN_LIKE = re.compile(
    r"(?:len|length|^l_|_l_|_l$|stub_l|radius|pitch|spacing)",
    re.IGNORECASE,
)
_MAX_SOURCE_POINTS = 200
_SCALING_METHOD = "first_order_guided_wavelength_scaling"
_SOLVER_WARNING = (
    "Suggested dimensions are first-order guided-wavelength estimates, not a full-wave result; "
    "every suggested dimension must be checked with a solver before it is trusted."
)
_ER_PROXY_WARNING = (
    "The factor uses the recorded substrate er in place of the effective permittivity; for "
    "microstrip eps_eff is lower than er and depends on line width, so the factor is approximate."
)


# --------------------------------------------------------------- substrate maps
def _template_substrate_map(store: Store) -> dict[str, dict[str, Any]]:
    """Family name -> the substrate record its ``template`` assets carry (er, h_mm)."""
    out: dict[str, dict[str, Any]] = {}
    rows = store.conn.execute("SELECT asset_id, fields_json FROM assets WHERE kind = 'template'").fetchall()
    for row in rows:
        fields = json.loads(row["fields_json"] or "{}")
        name = fields.get("template") or fields.get("template_family") or fields.get("family")
        sub = fields.get("substrate")
        if not name or not isinstance(sub, dict):
            continue
        er, h = sub.get("er"), sub.get("h_mm")
        entry = {
            "family": str(name),
            "name": str(sub["name"]) if sub.get("name") else None,
            "er": float(er) if _is_num(er) else None,
            "h_mm": float(h) if _is_num(h) else None,
            "template_asset_id": row["asset_id"],
        }
        current = out.get(str(name))
        score = sum(1 for key in ("er", "h_mm") if entry[key] is not None)
        best = sum(1 for key in ("er", "h_mm") if (current or {}).get(key) is not None)
        if current is None or score > best:
            out[str(name)] = entry
    return out


def _name_without_thickness(name: str) -> str:
    """``ro4350b_h0.508`` -> ``ro4350b``: the material part of a recorded substrate name."""
    return _H_IN_NAME.sub("", name)


def _table_substrate(
    name: str | None, table: dict[str, dict[str, Any]] | None
) -> tuple[float | None, float | None, list[str]]:
    """``(er, h_mm, how)`` the user attested for this substrate in ``[substrates]``.

    Looked up by the full recorded name, then by the name without its thickness
    suffix, so one entry serves every thickness of a material.
    """
    if not name or not table:
        return None, None, []
    material = _name_without_thickness(name)
    for key, how in ((name, "its full name"), (material, "its name without the thickness suffix")):
        if key and key in table:
            entry = table[key] if isinstance(table[key], dict) else {}
            er, h = entry.get("er"), entry.get("h_mm")
            return (
                float(er) if _is_num(er) else None,
                float(h) if _is_num(h) else None,
                [f"from the library configuration [substrates], matched by {how}"],
            )
    return None, None, []


def substrate_numbers(
    name: Any,
    template: dict[str, Any] | None = None,
    table: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Which ``er`` and ``h_mm`` the substrate a design recorded can be given, and where each came from.

    The record decides, in this order:

    1. the library configuration (``[substrates]``): numbers a person attested for a
       material, matched by the full recorded name or by the name without its
       thickness suffix;
    2. the family's template asset: it is the family's recipe, so its substrate is
       taken as the family's — unless it names a laminate the design does not
       record, in which case it was not written for this design;
    3. the thickness parsed from the name itself (``ro4350b_h0.508`` -> 0.508 mm).

    A number nobody stated stays ``None``: the library does not look up material
    constants. ``how`` lists, in the same order, where each number came from.
    """
    info: dict[str, Any] = {"name": None, "er": None, "h_mm": None, "how": []}
    if isinstance(name, dict):  # a design that recorded its substrate as more than a name
        if name.get("name"):
            info["name"] = str(name["name"]).strip() or None
        if _is_num(name.get("er")):
            info["er"] = float(name["er"])
            info["how"].append("er recorded with the design")
        if _is_num(name.get("h_mm")):
            info["h_mm"] = float(name["h_mm"])
            info["how"].append("h_mm recorded with the design")
    elif isinstance(name, str) and name.strip():
        info["name"] = name.strip()
    elif name:
        info["name"] = str(name)
    er, h, how = _table_substrate(info["name"], table)
    if info["er"] is None:
        info["er"] = er
    if info["h_mm"] is None:
        info["h_mm"] = h
    info["how"].extend(how)
    if template and (template.get("er") is not None or template.get("h_mm") is not None):
        own = template.get("name")
        # The template is the family's recipe, so its substrate is taken as the family's — unless it
        # names a laminate and the design records another: then it was not written for this design.
        another_laminate = bool(info["name"]) and isinstance(own, str) and bool(own) and not (
            substrate_key(own) in substrate_key(info["name"]) or substrate_key(info["name"]) in substrate_key(own)
        )
        if not another_laminate:
            why = ("taken because the design records no substrate of its own" if not info["name"]
                   else "the family's recipe; it names no laminate of its own" if not own
                   else "whose substrate carries this name")
            if info["er"] is None and template.get("er") is not None:
                info["er"] = float(template["er"])
                info["how"].append(f"er from the family's template asset, {why}")
            if info["h_mm"] is None and template.get("h_mm") is not None:
                info["h_mm"] = float(template["h_mm"])
                info["how"].append(f"h_mm from the family's template asset, {why}")
    from_name = _H_IN_NAME.search(info["name"]) if info["name"] else None
    if from_name and info["h_mm"] is None:
        info["h_mm"] = float(from_name.group(1))
        info["how"].append("h_mm parsed from the recorded name")
    return info


def _resolve_substrate(
    store: Store,
    requested: str | dict[str, Any] | None,
    tmap: dict[str, dict[str, Any]],
    table: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """er / h_mm for a requested substrate: given directly, in ``[substrates]``, or via template assets.

    A name is matched against the substrate strings recorded on ``design_run``
    assets (same matcher the finder uses); the er and h come from the matched
    family's template asset. The library configuration is asked first, and a
    name like ``ro4350b_h0.508`` also gives h by parsing; each is stated in
    the result.
    """
    info: dict[str, Any] = {
        "requested": requested,
        "name": None,
        "er": None,
        "h_mm": None,
        "er_known": False,
        "h_known": False,
        "via_asset_ids": [],
        "how": [],
    }
    if requested is None:
        return info
    if isinstance(requested, dict):
        er, h = requested.get("er"), requested.get("h_mm")
        info["name"] = str(requested.get("name")) if requested.get("name") else None
        if _is_num(er):
            info["er"], info["er_known"] = float(er), True
            info["how"].append("er given directly")
        if _is_num(h):
            info["h_mm"], info["h_known"] = float(h), True
            info["how"].append("h_mm given directly")
        return info
    name = str(requested).strip()
    info["name"] = name
    table_er, table_h, table_how = _table_substrate(name, table)
    info["how"].extend(table_how)
    if table_er is not None:
        info["er"], info["er_known"] = table_er, True
    if table_h is not None:
        info["h_mm"], info["h_known"] = table_h, True
    from_name = _H_IN_NAME.search(name)
    if from_name and not info["h_known"]:
        info["h_mm"], info["h_known"] = float(from_name.group(1)), True
        info["how"].append("h_mm parsed from the recorded name")

    want = substrate_key(name)
    families: list[str] = []
    try:
        has_facet = store.conn.execute(
            "SELECT 1 FROM design_facets WHERE kind = 'design_run' LIMIT 1"
        ).fetchone()
    except Exception:
        has_facet = None
    if has_facet is not None:
        sub_rows = store.conn.execute(
            "SELECT DISTINCT template, substrate FROM design_facets "
            "WHERE kind = 'design_run' AND substrate != '' AND template != ''"
        ).fetchall()
        for row in sub_rows:
            family, recorded = row[0], row[1]
            if family and recorded and want in substrate_key(recorded):
                families.append(str(family))
    else:
        for row in store.conn.execute(
            "SELECT fields_json FROM assets WHERE kind = 'design_run' "
            "AND json_extract(fields_json, '$.substrate') IS NOT NULL"
        ).fetchall():
            fields = json.loads(row["fields_json"] or "{}")
            family = fields.get("template_family")
            recorded = fields.get("substrate")
            if family and recorded and want in substrate_key(recorded):
                families.append(str(family))
    for family in sorted(set(families)):
        entry = tmap.get(family)
        if entry and (entry.get("er") is not None or entry.get("h_mm") is not None):
            tpl_sub = entry.get("name")
            if tpl_sub and want and want not in substrate_key(tpl_sub) and substrate_key(tpl_sub) not in want:
                continue
            # fills in what is still unknown: a number the user attested stands
            if entry.get("er") is not None and not info["er_known"]:
                info["er"], info["er_known"] = float(entry["er"]), True
            if entry.get("h_mm") is not None and not info["h_known"]:
                info["h_mm"], info["h_known"] = float(entry["h_mm"]), True
            info["via_asset_ids"].append(entry["template_asset_id"])
            info["how"].append(
                f"substrate constants from the template asset of {family}, whose runs name this substrate"
            )
            break
    return info


def _center_ghz(band: list[float] | tuple[float, float] | float | None) -> float | None:
    if band is None:
        return None
    if isinstance(band, (int, float)) and not isinstance(band, bool):
        return float(band)
    if isinstance(band, (list, tuple)) and len(band) == 2:
        lo, hi = float(band[0]), float(band[1])
        if math.isfinite(lo) and math.isfinite(hi) and hi >= lo:
            return (lo + hi) / 2.0
    return None


def _record_center_ghz(fields: dict[str, Any]) -> float | None:
    band = _extract_band_ghz(fields)
    if band is not None:
        return (band[0] + band[1]) / 2.0
    return None


def _batch_asset_fields(store: Store, asset_ids: list[str]) -> list[Any]:
    rows: list[Any] = []
    for start in range(0, len(asset_ids), 400):
        chunk = asset_ids[start : start + 400]
        marks = ",".join("?" * len(chunk))
        rows.extend(
            store.conn.execute(
                f"SELECT asset_id, fields_json FROM assets WHERE asset_id IN ({marks})",
                chunk,
            ).fetchall()
        )
    return rows


def _eval_points_by_run(
    store: Store,
    *,
    template: str | None = None,
    run_ids: list[str] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Every recorded ``eval_point`` grouped by its ``run_id`` (per-run capped).

    Uses indexed ``design_facets`` when populated, falling back to full ``assets``
    scan only when ``design_facets`` is empty for ``eval_point``.
    """
    by_run: dict[str, list[dict[str, Any]]] = {}
    rows: list[Any]
    try:
        has_facet = store.conn.execute(
            "SELECT 1 FROM design_facets WHERE kind = 'eval_point' LIMIT 1"
        ).fetchone()
    except Exception:
        has_facet = None
    if has_facet is not None:
        if run_ids is not None:
            unique_runs = list(dict.fromkeys(str(rid) for rid in run_ids if rid))
            if not unique_runs:
                return {}
            facet_ids: list[str] = []
            for start in range(0, len(unique_runs), 400):
                chunk = unique_runs[start : start + 400]
                marks = ",".join("?" * len(chunk))
                facet_ids.extend(
                    str(r[0])
                    for r in store.conn.execute(
                        f"SELECT asset_id FROM design_facets WHERE kind = 'eval_point' AND run_id IN ({marks})",
                        chunk,
                    ).fetchall()
                )
        elif template:
            facet_rows = store.query_facets(
                kinds=("eval_point",),
                template=template,
                template_match="family",
                limit=100_000,
            )
            facet_ids = [str(r["asset_id"]) for r in facet_rows]
        else:
            facet_ids = [
                str(r[0])
                for r in store.conn.execute(
                    "SELECT asset_id FROM design_facets WHERE kind = 'eval_point'"
                ).fetchall()
            ]
        rows = _batch_asset_fields(store, facet_ids)
    else:
        rows = store.conn.execute("SELECT asset_id, fields_json FROM assets WHERE kind = 'eval_point'").fetchall()
    for row in rows:
        fields = json.loads(row["fields_json"] or "{}")
        run_id = fields.get("run_id")
        if not run_id:
            continue
        if len(by_run.get(str(run_id), [])) >= _MAX_SOURCE_POINTS:
            continue
        metrics = fields.get("metrics") if isinstance(fields.get("metrics"), dict) else {}
        by_run.setdefault(str(run_id), []).append(
            {
                "asset_id": row["asset_id"],
                "params": {str(k): v for k, v in (fields.get("params") or {}).items()},
                "metrics": {str(k): v for k, v in metrics.items()},
                "cost": fields.get("cost"),
                "trial_number": fields.get("trial_number"),
            }
        )
    return by_run


# --------------------------------------------------------------- source matching
def match_source_tasks(
    store: Store,
    *,
    template: str,
    band_ghz: list[float] | float | None = None,
    substrate: str | dict[str, Any] | None = None,
    top_k: int = 5,
    allow_fake: bool = False,
    include_unverified: bool = False,
    substrates: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Candidate source tasks for a transfer, best first.

    Candidates are the recorded ``design_run`` tasks of every template family
    (the stand-in channel stays out unless ``allow_fake``). They are ranked by
    template agreement first, then centre-frequency distance, then substrate
    distance; recorded cost breaks ties. Each candidate states its distances
    (``distances``), the substrate record it rests on (``template_asset_id``)
    and the per-run evaluation points another module can rank with
    (``points``, capped per run). Nothing here is rescaled: the distances are
    bookkeeping on recorded bands, names and substrate constants.
    """
    from .contract_bridge import is_contract_verified

    tmap = _template_substrate_map(store)
    target_sub = _resolve_substrate(store, substrate, tmap, substrates)
    f_target = _center_ghz(band_ghz)

    try:
        has_run_facet = store.conn.execute(
            "SELECT 1 FROM design_facets WHERE kind = 'design_run' LIMIT 1"
        ).fetchone()
    except Exception:
        has_run_facet = None
    if has_run_facet is not None:
        primary_facets = store.query_facets(
            kinds=("design_run",),
            template=template if template else None,
            template_match="family",
            exclude_unverified=not include_unverified,
            limit=100_000,
        )
        selected_ids = [str(r["asset_id"]) for r in primary_facets]
        seen_ids = set(selected_ids)
        surviving_same = sum(
            1 for r in primary_facets if allow_fake or str(r.get("fidelity_tier") or "").lower() != "fake"
        )
        if template and surviving_same < max(top_k, 1):
            extra_facets = store.query_facets(
                kinds=("design_run",),
                exclude_unverified=not include_unverified,
                limit=100_000,
            )
            for r in extra_facets:
                aid = str(r["asset_id"])
                if aid not in seen_ids:
                    seen_ids.add(aid)
                    selected_ids.append(aid)
        rows = _batch_asset_fields(store, selected_ids)
        candidate_run_ids = [
            str(r.get("run_id"))
            for r in primary_facets
            if r.get("run_id")
        ]
        if template and surviving_same < max(top_k, 1):
            points_by_run = _eval_points_by_run(store)
        else:
            points_by_run = _eval_points_by_run(store, template=template, run_ids=candidate_run_ids)
    else:
        rows = store.conn.execute("SELECT asset_id, fields_json FROM assets WHERE kind = 'design_run'").fetchall()
        points_by_run = _eval_points_by_run(store)

    candidates: list[dict[str, Any]] = []
    for row in rows:
        fields = json.loads(row["fields_json"] or "{}")
        if not include_unverified and is_contract_verified(fields) is False:
            continue
        tier = str(fields.get("fidelity_tier") or fields.get("channel") or "")
        if not allow_fake and tier == "fake":
            continue
        family = fields.get("template_family")
        template_match = family == template
        t_score = 0.0 if template_match else 1.0
        center = _record_center_ghz(fields)
        if f_target is None or center is None:
            band_dist: float | None = None
        else:
            band_dist = abs(center - f_target)
        sub_entry = tmap.get(str(family)) if family else None
        source_sub = substrate_numbers(fields.get("substrate"), sub_entry, substrates)
        er_src, h_src = source_sub["er"], source_sub["h_mm"]

        er_dist = h_dist = None
        name_match: bool | None = None
        if target_sub["name"] is not None or isinstance(substrate, dict):
            recorded = fields.get("substrate")
            name_match = bool(recorded) and bool(target_sub["name"]) and (
                substrate_key(target_sub["name"]) in substrate_key(recorded)
            )
            if name_match:
                sub_dist = 0.0
            else:
                if er_src is not None and target_sub["er_known"]:
                    er_dist = abs(er_src - target_sub["er"]) / max(abs(target_sub["er"]), 1e-9)
                if h_src is not None and target_sub["h_known"]:
                    h_dist = abs(h_src - target_sub["h_mm"]) / max(abs(target_sub["h_mm"]), 1e-9)
                if er_dist is not None and h_dist is not None:
                    sub_dist = 0.5 * (er_dist + h_dist)
                elif er_dist is not None:
                    sub_dist = er_dist
                else:
                    sub_dist = 1.0  # a different name that cannot be quantified
        else:
            sub_dist = None

        run_id = str(fields.get("run_id")) if fields.get("run_id") else None
        cost = float(fields["cost"]) if _is_num(fields.get("cost")) else None
        candidates.append(
            {
                "asset_id": row["asset_id"],
                "run_id": fields.get("run_id"),
                "template_family": family,
                "template_match": template_match,
                "band_ghz": fields.get("band_ghz") or fields.get("freq_range_ghz"),
                "band_center_ghz": round(center, 6) if center is not None else None,
                "substrate": fields.get("substrate"),
                "substrate_er": er_src,
                "substrate_h_mm": h_src,
                "substrate_how": source_sub["how"],  # where each of the two numbers came from
                "template_asset_id": sub_entry.get("template_asset_id") if sub_entry else None,
                "cost": cost,
                "fidelity_tier": tier or None,
                "channel": fields.get("channel"),
                "real_solver": fields.get("real_solver"),
                "verdict": fields.get("verdict"),
                "n_points": len(points_by_run.get(run_id, [])) if run_id else 0,
                "points": points_by_run.get(run_id, []) if run_id else [],
                "distances": {
                    "template": t_score,
                    "band_center_ghz": round(band_dist, 6) if band_dist is not None else None,
                    "substrate": round(sub_dist, 6) if sub_dist is not None else None,
                    "substrate_name_match": name_match,
                    "er_relative": round(er_dist, 6) if er_dist is not None else None,
                    "h_relative": round(h_dist, 6) if h_dist is not None else None,
                },
                "derived": True,
                "derived_method": "distance_ranking_of_recorded_tasks; no value was rescaled",
            }
        )

    def sort_key(item: dict[str, Any]) -> tuple[Any, ...]:
        dist = item["distances"]
        band_key = (0, 0.0) if band_ghz is None else (
            (0, dist["band_center_ghz"]) if dist["band_center_ghz"] is not None else (1, 0.0)
        )
        if substrate is None:
            sub_key = (0, 0.0)
        else:
            sub_key = (0, dist["substrate"]) if dist["substrate"] is not None else (1, 0.0)
        return (
            dist["template"],
            band_key,
            sub_key,
            item["cost"] if item["cost"] is not None else math.inf,
            str(item["asset_id"]),
        )

    candidates.sort(key=sort_key)
    return candidates[: max(int(top_k), 0)]


# ------------------------------------------------------------------ RGPE weights
def _trial_record(trial: dict[str, Any]) -> dict[str, Any]:
    metrics: dict[str, Any] = {}
    for key in ("metrics", "outcome"):
        block = trial.get(key)
        if isinstance(block, dict):
            metrics.update(block)
    cost = float(trial["cost"]) if _is_num(trial.get("cost")) else None
    return {"cost": cost, "metrics": metrics}


def _trial_value(record: dict[str, Any], key: str) -> float | None:
    if key == "cost":
        return record["cost"]
    value = record["metrics"].get(key)
    return float(value) if _is_num(value) else None


def compute_rgpe_weights(
    target_trials: list[dict[str, Any]],
    source_tasks: list[dict[str, Any]],
    *,
    gamma: float = 20.0,
    metric_key: str | None = None,
) -> dict[str, Any]:
    """Rank-weighted (RGPE) weights for source tasks, from the target's few trials.

    ``target_trials`` is a short list like ``[{"params": {...}, "cost": c}, ...]``
    (or with ``"metrics"`` / ``"outcome"`` instead of ``"cost"``).
    ``source_tasks`` is what :func:`match_source_tasks` returns: each task
    carries an identity (``asset_id`` or ``run_id``) and ``points``, each point
    with its recorded parameters and values.

    The loss, plainly: smaller recorded values are assumed better (recorded
    cost is each run's own minimisation objective; ``s11_db_max_in_band``-style
    metrics are recorded so smaller is better). The target's trials are first
    ordered by their recorded value. Each source task then *predicts* a value
    for every target trial, and the predicted order is compared with the true
    one. The prediction is the stand-in for the source posterior that RGPE
    (BoTorch, MIT) ranks with, since no surrogate is fitted here:

    - when the target trials and a source's points share numeric parameter
      names, the predicted value is the mean of the ``k`` nearest source
      points (``k = min(3, source size)``) in that shared space, each dimension
      normalised by the combined range of recorded values;
    - when nothing is shared, the source is excluded with a reason instead of
      peeking at the target's recorded values.

    The loss of a source is the fraction of target-trial pairs whose order the
    source gets wrong — a Kendall-tau-style pairwise ranking loss in ``[0, 1]``
    where a tie in either order counts half. The weight is proportional to
    ``exp(-gamma * loss)`` and the weights are normalised to sum to 1.

    With fewer than two target trials no pair exists to compare, so every
    source with recorded values gets an equal weight and the result says so.
    Sources with no usable recorded values are excluded with a reason. The
    weights are a statistical judgement about ranking consistency, not physics;
    they are labelled derived.
    """
    if not math.isfinite(float(gamma)) or float(gamma) < 0:
        raise ValueError(f"gamma must be a finite non-negative number, got {gamma!r}")
    targets = [_trial_record(trial) for trial in target_trials]
    target_params = [
        {str(k): float(v) for k, v in (trial.get("params") or {}).items() if _is_num(v)}
        for trial in target_trials
    ]
    sources: list[tuple[str, dict[str, Any]]] = []
    for i, task in enumerate(source_tasks):
        key = str(task.get("asset_id") or task.get("run_id") or f"source#{i}")
        sources.append((key, task))

    key = metric_key
    if key is None:
        all_points = [_trial_record(pt) for _s, task in sources for pt in _task_points(task)]
        target_costs_ok = bool(targets) and all(rec["cost"] is not None for rec in targets)
        if target_costs_ok and all_points and all(rec["cost"] is not None for rec in all_points):
            key = "cost"
        else:
            common = None
            target_keys = {k for rec in targets for k, v in rec["metrics"].items() if _is_num(v)}
            for candidate in ("s11_db_max_in_band", *sorted(target_keys)):
                if candidate in target_keys and all_points and all(
                    _is_num(rec["metrics"].get(candidate)) for rec in all_points
                ):
                    common = candidate
                    break
            key = common

    out: dict[str, Any] = {
        "derived": True,
        "derived_method": "rgpe_rank_weighted_source_ensemble: weight proportional to "
        "exp(-gamma * pairwise ranking loss), normalised to sum 1",
        "gamma": float(gamma),
        "metric_key": key,
        "minimize": True,
        "n_target_trials": len(targets),
        "weights": {},
        "losses": {},
        "source_sizes": {},
        "source_predictions": {},
        "excluded_sources": [],
        "notes": [],
    }
    if key is None:
        out["notes"].append(
            "No ranking value is common to every target trial and every source point; "
            "pass metric_key with a key all of them record (smaller is better)."
        )
        return out

    target_values = [_trial_value(rec, key) for rec in targets]
    if not target_values or any(v is None for v in target_values):
        missing = sum(1 for v in target_values if v is None)
        out["notes"].append(f"{missing} target trial(s) do not record {key!r}; they cannot be ranked.")
        return out

    loss_definition = (
        "fraction of target-trial pairs ordered differently by the source's prediction than by "
        "their recorded values (Kendall-tau style, ties count half); the prediction is the mean "
        "of the source's k nearest recorded points in the shared numeric parameter space; sources "
        "sharing no numeric parameters with target trials are excluded; smaller recorded values "
        "are assumed better"
    )
    out["loss_definition"] = loss_definition

    def pairwise_loss(values: list[float], predicted: list[float]) -> float:
        total, pairs = 0.0, 0
        for i in range(len(values)):
            for j in range(i + 1, len(values)):
                a = (values[i] > values[j]) - (values[i] < values[j])
                b = (predicted[i] > predicted[j]) - (predicted[i] < predicted[j])
                total += 0.0 if a == b else (1.0 if a != 0 and b != 0 else 0.5)
                pairs += 1
        return total / pairs if pairs else 0.0

    usable: list[tuple[str, float]] = []
    for skey, task in sources:
        points = _task_points(task)
        kept = [
            (pt, rec, value)
            for pt in points
            for rec in [_trial_record(pt)]
            for value in [_trial_value(rec, key)]
            if value is not None
        ]
        if not kept:
            out["excluded_sources"].append({"source": skey, "reason": f"no point records {key!r}"})
            continue
        if len(kept) < len(points):
            out["excluded_sources"].append({
                "source": skey,
                "reason": f"{len(points) - len(kept)} of {len(points)} point(s) do not record {key!r}; "
                          "the rest were used",
            })
        predicted, how = _predict_from_source(target_params, kept)
        if predicted is None:
            out["excluded_sources"].append({"source": skey, "reason": how})
            continue
        out["source_sizes"][skey] = len(kept)
        out["source_predictions"][skey] = {"how": how, "values": [round(v, 6) for v in predicted]}
        losses = pairwise_loss(target_values, predicted)
        usable.append((skey, losses))

    if not usable:
        out["notes"].append("No source task has a recorded value to rank against.")
        return out
    out["losses"] = {skey: round(loss, 6) for skey, loss in usable}
    if len(target_values) < 2:
        raw = {skey: 1.0 for skey, _loss in usable}
        out["notes"].append(
            "Fewer than two target trials: no pair exists to compare orderings, so every usable "
            "source gets an equal weight."
        )
    else:
        raw = {skey: math.exp(-float(gamma) * loss) for skey, loss in usable}
    total = sum(raw.values())
    out["weights"] = {skey: round(w / total, 6) for skey, w in raw.items()}
    return out


def _predict_from_source(
    target_params: list[dict[str, float]],
    kept_points: list[tuple[dict[str, Any], dict[str, Any], float]],
) -> tuple[list[float] | None, str]:
    """Predict a value for each target trial from one source's recorded points.

    Uses nearest-neighbour mean in the shared numeric parameter space. Never
    inspects target outcomes; returns ``(None, reason)`` when no numeric
    parameters are shared.
    """
    common: set[str] | None = None
    for params in target_params:
        keys = set(params)
        common = keys if common is None else (common & keys)
    for pt, _rec, _value in kept_points:
        keys = {k for k, v in (pt.get("params") or {}).items() if _is_num(v)}
        common = (common & keys) if common is not None else keys
    if not common:
        return None, "no shared numeric parameters with target trials (excluded to avoid target leakage)"
    names = sorted(common)
    coords_t = [[params[n] for n in names] for params in target_params]
    coords_s = [[float(pt["params"][n]) for n in names] for pt, _r, _v in kept_points]
    spans = []
    for j in range(len(names)):
        col = [row[j] for row in coords_t] + [row[j] for row in coords_s]
        spans.append(max(max(col) - min(col), 1e-9))
    norm_t = [[row[j] / spans[j] for j in range(len(names))] for row in coords_t]
    norm_s = [[row[j] / spans[j] for j in range(len(names))] for row in coords_s]
    k = min(3, len(norm_s))
    predicted = []
    for row in norm_t:
        dists = sorted(
            range(len(norm_s)),
            key=lambda idx: math.sqrt(sum((row[j] - norm_s[idx][j]) ** 2 for j in range(len(names)))),
        )
        near = dists[:k]
        predicted.append(sum(kept_points[idx][2] for idx in near) / k)
    return predicted, f"mean of the {k} nearest recorded point(s) in the shared parameters {names}"


def _task_points(task: dict[str, Any]) -> list[dict[str, Any]]:
    points = task.get("points")
    return [pt for pt in points if isinstance(pt, dict)] if isinstance(points, list) else []


# ------------------------------------------------------- wavelength scaling bounds
def suggest_scaled_bounds(
    store: Store,
    template: str,
    *,
    target_band_ghz: list[float] | float,
    target_substrate: str | dict[str, Any] | None = None,
    real_only: bool = True,
    substrates: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """First-order guided-wavelength scaling of a family's recorded lengths.

    Source designs are the family's recorded ``design_run`` points (the pack
    functions gather them; the stand-in channel stays out unless
    ``real_only`` is False). A recorded parameter is treated as a length when
    its name ends with ``_mm`` and is not thickness-like (``h_mm``, ``thick``,
    ``substrate``, ``sub_``): thicknesses are chosen, not wavelength-scaled.

    Each contributing source is scaled by
    ``d_target = d_source * (f_source * sqrt(er_source)) / (f_target * sqrt(er_target))``,
    with ``f`` in GHz. When ``target_substrate`` is not given the sources keep
    their own recorded substrates and the permittivity factor cancels (the
    factor is exactly the frequency ratio). When a substrate change is
    requested, the target's ``er`` **and** ``h_mm`` must be known (given
    directly, in the library's ``[substrates]`` table, or from a template
    asset), and so must they for each source's own recorded substrate — see
    :func:`substrate_numbers` for where a number may come from. A source
    whose substrate is not fully known is left unscaled, and the result
    says which and why.

    The return always carries ``derived=True``, ``cross_task_transfer=True``,
    ``derived_method="first_order_guided_wavelength_scaling"``, the source
    asset ids, the constants of the formula, and the warning that this is not
    a full-wave truth and must be checked with a solver. See the module
    docstring for what scales, what does not, and why this is first order.
    """
    f_target = _center_ghz(target_band_ghz)
    if f_target is None or not math.isfinite(f_target) or f_target <= 0.0:
        raise ValueError("target_band_ghz must be a positive frequency or [low, high] band in GHz")
    # Any outcome will do: the scaling needs the parameters and the band, not one named metric.
    pack = outcome_points_pack(store, template, metric_key=None, allow_fake=not real_only)
    sources = pack.get("points") or []
    if not sources:
        raise ValueError(f"no recorded design points for template {template!r}")
    tmap = _template_substrate_map(store)
    family_sub = tmap.get(str(template))
    target_sub = _resolve_substrate(store, target_substrate, tmap, substrates)
    substrate_change = target_substrate is not None
    if substrate_change and target_sub["er_known"]:
        if not math.isfinite(target_sub["er"]) or target_sub["er"] <= 0.0:
            raise ValueError(f"target substrate er must be > 0, got {target_sub['er']!r}")

    # What each source recorded for its substrate, and which numbers can be had for it. Sources of
    # one family need not share a laminate, so each is resolved on its own record.
    source_subs = [substrate_numbers(pt.get("substrate"), family_sub, substrates) for pt in sources]
    recorded: dict[str, dict[str, Any]] = {}
    for info in source_subs:
        entry = recorded.setdefault(str(info["name"] or "(none)"), {"er": None, "h_mm": None, "how": [], "n_sources": 0})
        entry["n_sources"] += 1
        for key in ("er", "h_mm"):
            if info[key] is not None:
                entry[key] = info[key]
        for line in info["how"]:
            if line not in entry["how"]:
                entry["how"].append(line)
    er_src = family_sub.get("er") if family_sub else None
    h_src = family_sub.get("h_mm") if family_sub else None
    substrate_block: dict[str, Any] = {
        "change_requested": substrate_change,
        "source_family": {
            "er": er_src,
            "h_mm": h_src,
            "er_known": er_src is not None,
            "h_known": h_src is not None,
            "template_asset_id": family_sub.get("template_asset_id") if family_sub else None,
            # Per recorded substrate name: the numbers its sources are scaled with, and where they came from.
            "recorded": recorded,
        },
        "target": target_sub,
    }
    if not substrate_change:
        substrate_block["note"] = (
            "No target substrate given: each source is scaled on the assumption it keeps its own "
            "recorded substrate, so the permittivity factor cancels and the factor is the "
            "frequency ratio alone."
        )

    substrate_ready = True
    reasons: list[str] = []
    if substrate_change:
        for label, known in (("target er", target_sub["er_known"]), ("target h_mm", target_sub["h_known"])):
            if not known:
                substrate_ready = False
                reasons.append(f"{label} of the substrate is unknown, so affected dimensions are left unscaled")
        if target_sub["er_known"] and target_sub["h_known"]:
            # Each source is scaled only when both numbers are known for the substrate it recorded
            # (source_factor decides per source); the ones that are not are named here.
            for substrate_name, entry in sorted(recorded.items()):
                missing = [label for label, key in (("er", "er"), ("h_mm", "h_mm")) if entry[key] is None]
                if missing:
                    what = "the substrate" if substrate_name == "(none)" else f"substrate {substrate_name!r}"
                    reasons.append(
                        f"source {' and '.join(missing)} of {what} is unknown, so its "
                        f"{entry['n_sources']} source(s) are left unscaled: give the numbers in "
                        "[substrates] of the library configuration, or record them on the template"
                    )

    warnings: list[str] = [_SOLVER_WARNING, _ER_PROXY_WARNING]
    warnings.extend(reasons)

    scaled_params: dict[str, dict[str, Any]] = {}
    unscaled_params: dict[str, str] = {}
    source_asset_ids: list[str] = []
    factors_all: list[float] = []
    no_band_source_ids: set[str] = set()
    n_used = 0

    names: set[str] = set()
    for pt in sources:
        names.update(str(k) for k, v in (pt.get("params") or {}).items() if _is_num(v))

    def source_factor(pt: dict[str, Any], info: dict[str, Any]) -> float | None:
        band = pt.get("band_ghz")
        f_src = _center_ghz(band if isinstance(band, (list, tuple)) and len(band) == 2 else None)
        if f_src is None:
            params = pt.get("params") or {}
            f_src = float(params["f0_ghz"]) if _is_num(params.get("f0_ghz")) else None
        if f_src is None or f_src <= 0:
            no_band_source_ids.add(str(pt.get("asset_id") or pt.get("run_id")))
            return None
        if substrate_change:
            if info["er"] is None or info["h_mm"] is None:
                return None  # this source's substrate is not fully known: not scaled, and said so
            if not math.isfinite(float(info["er"])) or float(info["er"]) <= 0.0:
                raise ValueError(f"source substrate er must be > 0, got {info['er']!r}")
            return (f_src * math.sqrt(info["er"])) / (f_target * math.sqrt(target_sub["er"]))
        return f_src / f_target

    param_roles: dict[str, str] = {}
    for pt in sources:
        roles = pt.get("param_roles")
        if isinstance(roles, dict):
            for k, r in roles.items():
                if isinstance(r, str) and r.strip():
                    param_roles.setdefault(str(k), r.strip().lower())

    def _is_electrical_length(param_name: str) -> bool:
        role = param_roles.get(param_name)
        if role == "electrical_length":
            return True
        if role in ("width", "gap", "thickness", "lumped"):
            return False
        if _THICK_LIKE.search(param_name) or _WIDTH_OR_GAP_LIKE.search(param_name):
            return False
        return param_name.endswith("_mm") and bool(_ELEC_LEN_LIKE.search(param_name))

    for name in sorted(names):
        if _THICK_LIKE.search(name) or param_roles.get(name) == "thickness":
            unscaled_params[name] = (
                "thickness-like name: substrate and metal thickness are chosen, not scaled with "
                "the guided wavelength (see the module docstring)"
            )
            continue
        if _WIDTH_OR_GAP_LIKE.search(name) or param_roles.get(name) in ("width", "gap"):
            if substrate_change:
                unscaled_params[name] = (
                    "width/gap parameter across substrate or thickness change: requires impedance "
                    "synthesizer or full-wave solver, never scaled by 1/f"
                )
            else:
                unscaled_params[name] = (
                    "width/gap parameter: unchanged_first_order when shifting frequency on the same "
                    "substrate (governed by characteristic impedance, not lambda_g ~ 1/f)"
                )
            scaled_params[name] = {
                "kind": "width_or_gap_mm",
                "n_sources": 0,
                "scaled": False,
                "scaling_policy": "requires_impedance_synthesis" if substrate_change else "unchanged_first_order",
                "reason": unscaled_params[name],
                "suggested_range": None,
            }
            continue
        if not name.endswith("_mm") and param_roles.get(name) != "electrical_length":
            unscaled_params[name] = (
                "not a recorded length in mm: only names ending '_mm' are treated as lengths, "
                "and wavelength scaling does not apply to other recorded quantities"
            )
            continue
        if not _is_electrical_length(name):
            unscaled_params[name] = (
                "ambiguous physical role: only electrical-length parameters "
                "(role='electrical_length' or names matching len/length/l_/stub_l/radius/pitch/spacing) "
                "are scaled by lambda_g ~ 1/(f * sqrt(eps_eff))"
            )
            continue
        raw_vals: list[float] = []
        scaled_vals: list[float] = []
        factors: list[float] = []
        blocked = 0
        for pt, info in zip(sources, source_subs, strict=True):
            value = (pt.get("params") or {}).get(name)
            if not _is_num(value):
                continue
            factor = source_factor(pt, info) if substrate_ready else None
            if factor is None:
                blocked += 1
                continue
            aid = pt.get("asset_id")
            if aid and aid not in source_asset_ids:
                source_asset_ids.append(str(aid))
            raw_vals.append(float(value))
            factors.append(factor)
            scaled_vals.append(float(value) * factor)
            n_used += 1
        if scaled_vals:
            ordered = sorted(factors)
            scaled_params[name] = {
                "kind": "length_mm",
                "n_sources": len(scaled_vals),
                "source_range": {"low": min(raw_vals), "high": max(raw_vals)},
                "scale_factor": {
                    "low": round(ordered[0], 6),
                    "high": round(ordered[-1], 6),
                    "median": round(ordered[len(ordered) // 2] if len(ordered) % 2
                                    else 0.5 * (ordered[len(ordered) // 2 - 1] + ordered[len(ordered) // 2]), 6),
                },
                "suggested_range": {"low": round(min(scaled_vals), 6), "high": round(max(scaled_vals), 6)},
                "scaled": True,
            }
            factors_all.extend(factors)
        else:
            entry_reason = "; ".join(reasons) if reasons else (
                f"no contributing source has both the parameter and a recorded band "
                f"({blocked} source point(s) blocked)"
            )
            scaled_params[name] = {
                "kind": "length_mm",
                "n_sources": 0,
                "scaled": False,
                "reason": entry_reason,
                "suggested_range": None,
            }

    if substrate_change:
        if not factors_all:
            warnings.append("Nothing was scaled: the substrate record is incomplete (see the reasons).")
        elif reasons:
            warnings.append("Some sources were left unscaled because their substrate is not fully "
                            "known (see the reasons); the rest were scaled.")
    elif not factors_all and sources:
        warnings.append(
            "No source carries a recorded band to scale from, so no dimension was scaled."
        )

    return {
        "template": template,
        "f_target_ghz": round(f_target, 6),
        "n_sources": len(sources),
        "n_sources_used": len(source_asset_ids),
        "n_sources_without_band": len(no_band_source_ids),
        "scaled_params": scaled_params,
        "unscaled_params": unscaled_params,
        "substrate": substrate_block,
        "source_asset_ids": sorted(source_asset_ids),
        "constants": {
            "relation": "lambda_g is proportional to 1 / (f * sqrt(eps_eff)); a recorded length is "
                        "assumed proportional to lambda_g",
            "formula": "d_target = d_source * (f_source_GHz * sqrt(er_source)) / "
                       "(f_target_GHz * sqrt(er_target))",
            "eps_eff_approximation": "eps_eff is approximated by the substrate er a source or the "
                                     "target has on record (template asset, the [substrates] table, "
                                     "or given directly); for microstrip eps_eff is lower than er and "
                                     "depends on line width, so the factor is approximate",
            "length_rule": "a parameter scales only when its physical role is 'electrical_length' "
                           "(or name ends '_mm' and matches len/length/l_/stub_l/radius/pitch/spacing, "
                           "excluding thickness/width/gap parameters)",
            "units": "frequencies in GHz, lengths in mm as recorded",
        },
        "warnings": warnings,
        "derived": True,
        "cross_task_transfer": True,
        "derived_method": _SCALING_METHOD,
    }
